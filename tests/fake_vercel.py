"""Vercel Sandbox acted out with the studio's Docker image. Every call is checked against the real SDK's
signature, so a wrong argument fails here; how the real service behaves is not covered."""

import asyncio
import inspect
import subprocess
import types
import uuid

import httpx2
from vercel import sandbox as real

from studio import vercel_sandbox
from studio.sandbox import IMAGE_TAG


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, **kw)


def checked(original, *args, **kw):
    inspect.signature(original).bind(*args, **kw)


class Box:
    def __init__(self, fake, name, tags):
        self.fake, self.name, self.tags, self.container = fake, name, tags, None
        self.current_snapshot_id, self.status = None, real.SandboxStatus.RUNNING
        self.fs = types.SimpleNamespace(write_bytes=self.write_bytes)

    async def start(self):
        self.container = f"studio-fake-{uuid.uuid4().hex[:12]}"
        done = await asyncio.to_thread(docker, "run", "-d", "--rm", "--name", self.container, "--network",
                                       "none", "--memory", "2g", IMAGE_TAG, "sh", "-c", "mkdir -p /workspace; sleep 300")
        assert done.returncode == 0, done.stderr

    async def write_bytes(self, path, data, mode=None):
        if self.container:
            done = await asyncio.to_thread(docker, "exec", "-i", self.container, "sh", "-c", f"mkdir -p /workspace; cat > {path}", input=data)
            assert done.returncode == 0, done.stderr

    async def run_command(self, command, args=None, **kw):
        checked(real.Sandbox.run_command, self, command, args, **kw)
        if not self.container:  # the base: what it would install is in the image already
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        assert command == vercel_sandbox.PYTHON and kw["cwd"] == "/workspace"
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "-w", kw["cwd"], self.container, "python", *args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

        async def kill():
            self.fake.killed += 1
            process.kill()

        kw["on_start"](types.SimpleNamespace(kill=kill))
        out, err = await process.communicate(kw.get("input"))
        kw["stdout"].write(out)
        kw["stderr"].write(err)
        return types.SimpleNamespace(returncode=process.returncode)

    async def stop(self):
        self.status, self.current_snapshot_id = real.SandboxStatus.STOPPED, "snap"
        return self

    async def destroy(self, **kw):
        checked(real.Sandbox.destroy, self, **kw)
        if self.container:
            await asyncio.to_thread(docker, "rm", "-f", self.container)
        self.fake.boxes.remove(self)
        return self


class Fake:
    def __init__(self):
        self.boxes, self.forks, self.base, self.bases, self.killed = [], [], None, 0, 0

    def running(self):
        return [b.name for b in self.boxes if b.container]

    async def create_sandbox(self, **kw):
        checked(real.create_sandbox, **kw)
        self.base = Box(self, kw["name"], kw["tags"])
        self.bases += 1
        self.boxes.append(self.base)
        return self.base

    async def fork_sandbox(self, **kw):
        checked(real.fork_sandbox, **kw)
        assert kw["source_sandbox"] == self.base.name and self.base.current_snapshot_id
        self.forks.append(kw)
        box = Box(self, uuid.uuid4().hex, kw["tags"])
        self.boxes.append(box)
        await box.start()
        return box

    async def get_sandbox(self, **kw):
        checked(real.get_sandbox, **kw)
        for box in self.boxes:
            if box.name == kw["name"]:
                return box
        raise real.SandboxApiError(httpx2.Response(404, request=httpx2.Request("GET", "https://vercel.test")), "not found")

    async def query_sandboxes(self, **kw):
        checked(real.query_sandboxes, **kw)
        for box in [b for b in self.boxes if b.name.startswith(kw["query"].name_prefix)]:
            yield box


def install(monkeypatch):
    fake = Fake()
    for name in ("create_sandbox", "fork_sandbox", "get_sandbox", "query_sandboxes"):
        monkeypatch.setattr(vercel_sandbox.vercel, name, getattr(fake, name))
    return fake
