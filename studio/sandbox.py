"""One Docker workspace per dataset, through agentsdk's DockerProvider: no network, bounded memory,
CPU and time. The uploaded file is read only in there, never on the host. A workspace is made when
first needed and made again from the stored upload after a restart."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from agentsdk.workspace import CommandOutcome, DockerProvider, WorkspaceHandle, WorkspaceSpec
from agentsdk.workspace.tools import files_tar

IMAGE_TAG = "agentsdk-demo/studio:1"
BUILD = f"docker build -t {IMAGE_TAG} studio/sandbox_image"
OWNER = "agentsdk-demo.studio"
MARK = "\x1eSTUDIO "
PART_BYTES = 8 * 2**20  # the provider moves at most 16 MiB at a time


class SandboxError(RuntimeError):
    """The sandbox could not be used; the message is shown to the user."""


@dataclass
class Output:
    ok: bool
    text: str
    blocks: list[dict] = field(default_factory=list)


def image() -> str:
    try:
        out = subprocess.run(["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", IMAGE_TAG],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise SandboxError("Docker is not responding. Start Docker Desktop and try again.") from None
    if out.returncode != 0:
        if "No such image" in out.stderr or "not found" in out.stderr.lower():
            raise SandboxError(f"The sandbox is not built yet. Run: {BUILD}")
        raise SandboxError("Docker is not running. Start Docker Desktop and try again.")
    return out.stdout.strip()


def parse(outcome: CommandOutcome) -> Output:
    text, blocks = [], []
    for line in outcome.stdout.decode("utf-8", errors="replace").split("\n"):
        if line.startswith(MARK):
            try:
                blocks.append(json.loads(line[len(MARK):]))
            except ValueError:
                text.append("[an output was too large to show]")
        else:
            text.append(line)
    problems = outcome.stderr.decode("utf-8", errors="replace").strip()
    if outcome.killed:
        reason = "it ran out of memory" if outcome.limit == "memory_bytes" else f"it hit the {outcome.killed} limit"
        problems = f"{problems}\nThe code was stopped: {reason}.".strip()
    body = "\n".join(text).strip()
    return Output(outcome.exit_code == 0, "\n".join(p for p in (body, problems) if p), blocks)


class Sandboxes:
    def __init__(self, stored_file, owner: str = "test") -> None:
        self._provider = DockerProvider()
        # Workspaces are labelled by the data folder they serve, so a sweep takes only this studio's own.
        self._labels = {OWNER: hashlib.sha256(owner.encode()).hexdigest()[:16]}
        self._stored_file = stored_file  # dataset id -> Path of its upload
        self._open: dict[str, WorkspaceHandle] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def ingest(self, dataset_id: str, kind: str) -> dict:
        """Reads the stored upload into a new workspace and returns its profile."""
        async with self._locks[dataset_id]:
            return await self._ingest(dataset_id, kind)

    async def _ingest(self, dataset_id: str, kind: str) -> dict:
        spec = WorkspaceSpec(image=await asyncio.to_thread(image), memory_bytes=2 * 2**30, cpus=2.0,
                             tmp_bytes=256 * 2**20, max_command_seconds=120, max_output_bytes=16 * 2**20)
        handle = await self._provider.create(spec, self._labels)
        try:
            path: Path = self._stored_file(dataset_id)
            with path.open("rb") as source:
                number = 0
                while part := source.read(PART_BYTES):
                    await self._provider.import_(handle, files_tar({f"upload.part{number:05d}": part}))
                    number += 1
            outcome = await self._provider.run(handle, ["python", "-m", "studio_kernel", "ingest", kind], timeout=120)
            output = parse(outcome)
            profile = next((b for b in output.blocks if b.get("kind") == "profile"), None)
            if not output.ok or profile is None:
                raise SandboxError(output.text[-600:] or "The file could not be read.")
        except BaseException:
            await self._provider.remove(handle)
            raise
        self._open[dataset_id] = handle
        return profile

    async def run(self, dataset_id: str, kind: str, code: str, first: bool = True) -> Output:
        """`first` starts from the table alone; otherwise the variables of the step before are kept."""
        async with self._locks[dataset_id]:
            if dataset_id not in self._open:
                await self._ingest(dataset_id, kind)
            handle, command = self._open[dataset_id], str(uuid.uuid4())
            try:
                return parse(await self._provider.run(handle, ["python", "-m", "studio_kernel", "run", "first" if first else "next"],
                                                      timeout=120, stdin=code.encode("utf-8"), command_id=command))
            except asyncio.CancelledError:
                await asyncio.shield(self._provider.kill(handle, command))
                raise

    async def discard(self, dataset_id: str) -> None:
        async with self._locks[dataset_id]:
            handle = self._open.pop(dataset_id, None)
            if handle is not None:
                await self._provider.remove(handle)
        self._locks.pop(dataset_id, None)

    async def finish(self, dataset_id: str) -> None:
        """A question is answered. Its workspace stays, so the next one starts at once."""

    async def sweep(self) -> None:
        """Removes what a server that was killed left behind. Uploads are kept elsewhere."""
        try:
            left = await self._provider.list_owned(self._labels)
        except Exception:  # noqa: BLE001 - Docker may not be running yet; the first upload says so
            return
        await asyncio.gather(*(self._provider.remove(h) for h in left), return_exceptions=True)

    async def close(self) -> None:
        handles, self._open = list(self._open.values()), {}
        await asyncio.gather(*(self._provider.remove(h) for h in handles), return_exceptions=True)
