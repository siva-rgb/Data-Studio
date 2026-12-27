"""The hosted studio's sandboxes, on Vercel Sandbox. Each upload and each question gets a small machine
of its own with no network, deleted when it is done, so nothing idles on the free allowance and no two
questions share variables.

Those machines are copies of a base: Python with the analysis packages, prepared once with network access
and before any user's data exists. Its name follows its contents, so a change here makes a new one."""

from __future__ import annotations

import asyncio
import hashlib
import io
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

import httpx2
from agentsdk.workspace import CommandOutcome
from vercel import sandbox as vercel
from vercel.sandbox import NetworkPolicy, SandboxApiError, SandboxQueryByName, SandboxResources, SandboxStatus
from vercel.sandbox import SandboxError as VercelSandboxError

from .sandbox import Output, SandboxError, parse

FILES = Path(__file__).with_name("sandbox_image")
PREFIX = "studio-base-"
IMAGE = "vcr.vercel.com/vercel/sandbox/python:3.14"  # for its uv, which installs the Python below
PYTHON = "/opt/studio/env/bin/python"
PREPARE = """set -e
export UV_PYTHON_INSTALL_DIR=/opt/studio/python UV_NO_CACHE=1 UV_LINK_MODE=copy
uv venv --python 3.12 /opt/studio/env
uv pip install --python /opt/studio/env/bin/python -r /opt/studio/requirements.txt
cp /opt/studio/studio_kernel.py "$(/opt/studio/env/bin/python -c 'import site; print(site.getsitepackages()[0])')"
cd /workspace && /opt/studio/env/bin/python -c 'import studio_kernel, plotly.express, sklearn, statsmodels'
"""
COMMAND_SECONDS = 120
LIFE_SECONDS = 330  # a machine whose server was killed ends by itself soon after Vercel's 300 s limit
PREPARE_SECONDS = 270
MAX_OUTPUT = 16 * 2**20
FAILED = (VercelSandboxError, httpx2.HTTPError)


class Kept(io.BytesIO):
    """Keeps the start of a stream, so code that prints without end cannot fill this server's memory."""

    produced = 0

    def write(self, data) -> int:
        self.produced += len(data)
        super().write(bytes(data)[:max(0, MAX_OUTPUT - self.tell())])
        return len(data)


def refusal(exc: Exception) -> SandboxError:
    status = getattr(exc, "status_code", None)
    if status == 402:
        return SandboxError("This month's free Vercel Sandbox allowance is used up.")
    return SandboxError(f"The sandbox could not be used: {str(exc)[:300] or type(exc).__name__}")


class VercelSandboxes:
    def __init__(self, read: Callable[[str], bytes]) -> None:
        self._read = read  # dataset id -> the upload's bytes
        self._open: dict[str, vercel.Sandbox] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._base_lock = asyncio.Lock()
        self._base: str | None = None

    async def _get(self, name: str) -> vercel.Sandbox | None:
        try:
            return await vercel.get_sandbox(name=name)
        except SandboxApiError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def _prepared(self) -> str:
        """The base's name, once it is ready to be copied."""
        async with self._base_lock:
            if self._base:
                return self._base
            contents = b"".join((FILES / f).read_bytes().replace(b"\r\n", b"\n") for f in ("requirements.txt", "studio_kernel.py"))
            name = PREFIX + hashlib.sha256(contents + (IMAGE + PREPARE).encode()).hexdigest()[:12]
            found = await self._get(name)
            if found and not found.current_snapshot_id:
                # Another server is preparing it, unless that one was killed on the way.
                if time.time() - float((found.tags or {}).get("started", 0)) < PREPARE_SECONDS + 60:
                    raise SandboxError("The sandbox is being prepared for its first use. Try again in two minutes.")
                await found.destroy()
                found = None
            if not found:
                await self._prepare(name)
            self._base = name
            return name

    async def _prepare(self, name: str) -> None:
        async for old in vercel.query_sandboxes(query=SandboxQueryByName(sort_order="desc", name_prefix=PREFIX)):
            if old.name != name:  # free storage is limited, and nothing uses an earlier base again
                await old.destroy(delete_orphan_snapshots=True)
        # Persistent: stopping it saves its files, which is what the copies start from.
        box = await vercel.create_sandbox(name=name, image=IMAGE, persistent=True, snapshot_expiration=0,
                                          execution_time_limit=PREPARE_SECONDS + 60, tags={"started": str(int(time.time()))},
                                          resources=SandboxResources(vcpus=2, memory=4096))
        try:
            await box.run_command("install", ["-d", "-m", "0777", "/opt/studio", "/workspace"], sudo=True, check=True,
                                  capture_output=True)
            for file in ("requirements.txt", "studio_kernel.py"):
                await box.fs.write_bytes(f"/opt/studio/{file}", (FILES / file).read_bytes())
            done = await box.run_command("sh", ["-c", PREPARE], kill_after=PREPARE_SECONDS, capture_output=True)
            if done.returncode != 0:
                raise SandboxError(f"The sandbox could not be prepared: {done.stderr.decode(errors='replace')[-500:]}")
            await box.stop()
            for _ in range(30):
                box = await vercel.get_sandbox(name=name)
                if box.current_snapshot_id and box.status is SandboxStatus.STOPPED:
                    return
                await asyncio.sleep(1)
            raise SandboxError("The prepared sandbox was not saved. Try again.")
        except BaseException:
            await asyncio.shield(self._remove(box))
            raise

    @staticmethod
    async def _remove(box: vercel.Sandbox) -> None:
        try:
            await box.destroy(delete_orphan_snapshots=True)
        except FAILED:
            pass  # it ends by itself at its time limit

    async def _run(self, box: vercel.Sandbox, args: list[str], stdin: bytes | None = None) -> Output:
        out, err, started, commands = Kept(), Kept(), time.monotonic(), []
        try:
            done = await box.run_command(PYTHON, ["-m", "studio_kernel", *args], cwd="/workspace", input=stdin,
                                         kill_after=COMMAND_SECONDS, stdout=out, stderr=err, on_start=commands.append)
        except asyncio.CancelledError:
            for command in commands:
                try:
                    await asyncio.shield(command.kill())
                except FAILED:
                    pass
            raise
        took, killed, limit = time.monotonic() - started, None, None
        if done.returncode in (None, 137, -9, 9):
            killed, limit = ("timeout", None) if took >= COMMAND_SECONDS - 1 else ("limit", "memory_bytes")
        return parse(CommandOutcome(exit_code=None if killed else done.returncode, stdout=out.getvalue(),
                                    stderr=err.getvalue(), stdout_cut=out.produced > MAX_OUTPUT,
                                    stderr_cut=err.produced > MAX_OUTPUT, stdout_bytes=out.produced,
                                    stderr_bytes=err.produced, duration=took, killed=killed, limit=limit))

    async def _start(self, dataset_id: str, kind: str) -> tuple[vercel.Sandbox, dict]:
        """A new machine that has read the upload, and the upload's profile."""
        base = await self._prepared()
        try:
            box = await vercel.fork_sandbox(source_sandbox=base, persistent=False, network_policy=NetworkPolicy.deny_all(),
                                            execution_time_limit=LIFE_SECONDS, resources=SandboxResources(vcpus=2, memory=4096),
                                            tags={"for": "studio-data"})
        except FAILED:
            self._base = None  # looked up again next time, in case it was deleted
            raise
        try:
            await box.fs.write_bytes("/workspace/upload.part00000", await asyncio.to_thread(self._read, dataset_id))
            output = await self._run(box, ["ingest", kind])
            profile = next((b for b in output.blocks if b.get("kind") == "profile"), None)
            if not output.ok or profile is None:
                raise SandboxError(output.text[-600:] or "The file could not be read.")
            return box, profile
        except BaseException:
            await asyncio.shield(self._remove(box))
            raise

    async def ingest(self, dataset_id: str, kind: str) -> dict:
        try:
            box, profile = await self._start(dataset_id, kind)
        except FAILED as exc:
            raise refusal(exc) from exc
        await self._remove(box)
        return profile

    async def run(self, dataset_id: str, kind: str, code: str, first: bool = True) -> Output:
        """`first` starts from the table alone; otherwise the variables of the step before are kept."""
        async with self._locks[dataset_id]:
            try:
                if dataset_id not in self._open:
                    self._open[dataset_id], _ = await self._start(dataset_id, kind)
                return await self._run(self._open[dataset_id], ["run", "first" if first else "next"], code.encode("utf-8"))
            except FAILED as exc:
                if (box := self._open.pop(dataset_id, None)) is not None:
                    await self._remove(box)
                raise refusal(exc) from exc

    async def finish(self, dataset_id: str) -> None:
        """The question is answered: its machine is deleted."""
        async with self._locks[dataset_id]:
            if (box := self._open.pop(dataset_id, None)) is not None:
                await self._remove(box)
        self._locks.pop(dataset_id, None)

    discard = finish

    async def sweep(self) -> None:
        """Nothing to do: a machine left behind ends at its time limit."""

    async def close(self) -> None:
        await asyncio.gather(*(self.finish(d) for d in list(self._open)))
