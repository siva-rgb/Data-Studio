"""The web server. On your own computer it answers that computer only.

  python -m studio            # http://127.0.0.1:8000

Hosted (app.py) it is open to anyone. Each browser gets a random cookie and sees only its own uploads; records and
uploads are kept for a few days in the PostgreSQL database at DATABASE_URL; the agent's code runs on Vercel Sandbox
instead of Docker; and visitors use their own model keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi import Path as InPath
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agentsdk import AgentSDKError

from . import agent, settings
from .sandbox import Sandboxes, SandboxError
from .store import PostgresStore, Store

STATIC = Path(__file__).with_name("static")
MAX_UPLOAD = 100 * 2**20
MAX_UPLOAD_HOSTED = 25 * 2**20  # a free database holds about 1 GB
MAX_STORED = 600 * 2**20  # all visitors' files together
KEPT_DAYS = 3
VISITOR = "studio_visitor"  # the cookie
ANSWER_SECONDS = 270  # Vercel ends a request at 300 s; this leaves time to say so and tidy up
PART = 4 * 2**20  # Vercel refuses a request over 4.5 MB
KINDS = {".csv": "csv", ".txt": "csv", ".tsv": "tsv", ".xlsx": "xlsx"}
LOCAL = {"127.0.0.1", "localhost", "::1"}
# Nothing on the page may load from, or send to, another site: a table's text could otherwise talk the
# model into a chart or link image that carries data away.
POLICY = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; object-src 'none'; "
          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def visitor(request: Request) -> str | None:
    """Whose datasets a request may touch. Kept hashed, so the database cannot be used to become someone."""
    return request.state.visitor


Id = Annotated[str, InPath(pattern="^[0-9a-f]{32}$")]
Visitor = Annotated[str | None, Depends(visitor)]


class Uploaded(BaseModel):
    id: str = Field(pattern="^[0-9a-f]{32}$")
    name: str = Field(max_length=1000)


class SettingsIn(BaseModel):
    base_url: str = Field(max_length=500)
    api_key: str = Field(default="", max_length=1000)
    model: str = Field(max_length=200)


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    model: SettingsIn | None = None  # hosted: the visitor's own


class Pin(BaseModel):
    block: dict


def create_app(folder: Path = settings.ROOT / "data", hosted: bool = False) -> FastAPI:
    if hosted and not os.environ.get("DATABASE_URL"):
        raise RuntimeError("A hosted studio needs DATABASE_URL to name a PostgreSQL database.")
    store = PostgresStore(os.environ["DATABASE_URL"]) if hosted else Store(folder)
    max_upload = MAX_UPLOAD_HOSTED if hosted else MAX_UPLOAD
    if hosted:
        from .vercel_sandbox import VercelSandboxes
        sandboxes = VercelSandboxes(store.read)
    else:
        sandboxes = Sandboxes(store.file, str(folder.resolve()))
    busy: set[str] = set()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await sandboxes.sweep()
        yield
        await sandboxes.close()
        if hosted:
            store.close()

    app = FastAPI(title="Data Studio", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.sandboxes = sandboxes

    @app.middleware("http")
    async def guarded(request: Request, call_next):
        # Other sites open in the user's browser must not reach this server, by name or by request.
        origin, path = request.headers.get("origin"), request.url.path
        if (not hosted and urlsplit(f"//{request.headers.get('host', '')}").hostname not in LOCAL) or (
                origin is not None and urlsplit(origin).netloc != request.headers.get("host")):
            return JSONResponse({"detail": "This server answers only its own page."}, 403)
        # The page itself holds no data, and gives a new browser its cookie. Everything else needs that cookie.
        token = request.cookies.get(VISITOR, "")
        known_browser = re.fullmatch(r"[\w-]{43}", token, re.ASCII) is not None
        if hosted and not known_browser and path != "/" and not path.startswith("/static/"):
            return JSONResponse({"detail": "Reload this page. If that does not help, allow cookies for this site."}, 401)
        request.state.visitor = hashlib.sha256(token.encode()).hexdigest() if hosted else None
        response = await call_next(request)
        if hosted and path == "/":
            # Lax, not strict: a strict cookie is not sent when arriving by a link from another site, and
            # the visitor would be given a new one and lose their files.
            response.set_cookie(VISITOR, token if known_browser else secrets.token_urlsafe(32), httponly=True, samesite="lax",
                                max_age=(KEPT_DAYS + 1) * 86400, secure=request.url.hostname not in LOCAL)
        response.headers.update({"Content-Security-Policy": POLICY, "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"})
        return response

    @app.exception_handler(SandboxError)
    async def sandbox_failed(_: Request, exc: SandboxError):
        return JSONResponse({"detail": str(exc)}, 503)

    @app.exception_handler(settings.SettingsError)
    async def settings_refused(_: Request, exc: settings.SettingsError):
        return JSONResponse({"detail": str(exc)}, 400)

    def known(dataset_id: str, owner: str | None) -> dict:
        found = store.dataset(dataset_id, owner)
        if found is None:
            raise HTTPException(404, "This dataset no longer exists.")
        return found

    async def chosen(sent: SettingsIn | None) -> settings.ModelSettings:
        if not hosted:
            found = settings.current()
        else:
            found = await asyncio.to_thread(settings.visitor, sent.base_url, sent.api_key, sent.model) if sent else None
        if found is None:
            raise HTTPException(400, "Add an API key in Settings first.")
        return found

    # --- settings ----------------------------------------------------------------------------------

    @app.get("/api/settings")
    async def get_settings():
        found = None if hosted else settings.current()
        return {**(found.public() if found else {"configured": False, **(settings.suggested() if hosted else {})}), "hosted": hosted,
                "max_upload": max_upload, "part": PART}

    @app.post("/api/settings")
    async def set_settings(body: SettingsIn):
        if hosted:  # one visitor's key must never serve another
            raise HTTPException(400, "A hosted studio does not store keys. Send yours with each question.")
        settings.enter(body.base_url, body.api_key, body.model)
        return await get_settings()

    @app.delete("/api/settings")
    async def reset_settings():
        settings.forget()
        return await get_settings()

    @app.post("/api/settings/test")
    async def test_settings(body: SettingsIn | None = None):
        """One tiny real question, since some services refuse their model list to a key that works."""
        found = await chosen(body)
        models: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                reply = await http.get(f"{found.base_url}/v1/models", headers={"Authorization": f"Bearer {found.api_key}"})
            models = sorted(str(m["id"]) for m in reply.json()["data"]) if reply.is_success else []
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass  # only suggestions for the model field
        problem = await agent.check(found)
        return {"ok": problem is None, "message": problem or f"Connected: {found.model} answered.", "models": models}

    # --- datasets ----------------------------------------------------------------------------------

    @app.get("/api/datasets")
    async def list_datasets(owner: Visitor):
        return store.datasets(owner)

    @app.put("/api/uploads/{dataset_id}/{number}")
    async def upload_part(dataset_id: Id, number: Annotated[int, InPath(ge=0, le=1000)], request: Request):
        """One part of a file, in order. The page picks the id; POST /api/datasets finishes the upload."""
        if store.dataset(dataset_id):
            raise HTTPException(409, "This file is already uploaded.")
        if hosted and number == 0:  # each new upload clears out the old ones, so no scheduled job is needed
            store.expire(KEPT_DAYS * 86400)
            if store.total() > MAX_STORED:
                raise HTTPException(507, "This demo's free storage is full. Files are deleted after "
                                         f"{KEPT_DAYS} days, so try again later.")
        data = bytearray()
        async for piece in request.stream():
            data += piece
            if len(data) > PART:
                raise HTTPException(413, "This part of the file is too large.")
        if (store.size(dataset_id) if number else 0) + len(data) > max_upload:
            store.drop_file(dataset_id)
            raise HTTPException(413, f"The file is over {max_upload // 2**20} MB.")
        store.add_part(dataset_id, number, bytes(data))
        return {"ok": True}

    @app.post("/api/datasets")
    async def add_dataset(body: Uploaded, owner: Visitor):
        if store.dataset(body.id):
            raise HTTPException(409, "This file is already uploaded.")
        try:
            name = re.split(r"[\\/]", body.name)[-1][:200] or "table.csv"
            kind = KINDS.get(Path(name).suffix.lower())
            if kind is None:
                raise HTTPException(400, "Upload a .csv, .tsv or .xlsx file.")
            if not store.size(body.id):
                raise HTTPException(400, "The file is empty.")
            profile = await sandboxes.ingest(body.id, kind)
            store.add_dataset(body.id, name, kind, profile, owner)
        except AgentSDKError as exc:
            store.drop_file(body.id)
            raise SandboxError(f"The sandbox could not start: {exc}") from exc
        except BaseException:
            store.drop_file(body.id)
            raise
        return {"id": body.id}

    @app.get("/api/datasets/{dataset_id}")
    async def get_dataset(dataset_id: str, owner: Visitor):
        found = known(dataset_id, owner)
        body = json.dumps({"id": found["id"], "name": found["name"], "profile": found["profile"],
                           "messages": store.messages(dataset_id), "pins": store.pins(dataset_id)}).encode()
        # Streamed, since Vercel refuses a longer conversation's reply in one piece (4.5 MB).
        return StreamingResponse((body[i:i + 2**20] for i in range(0, len(body), 2**20)), media_type="application/json")

    @app.delete("/api/datasets/{dataset_id}")
    async def delete_dataset(dataset_id: str, owner: Visitor):
        known(dataset_id, owner)
        if dataset_id in busy:
            raise HTTPException(409, "Stop the running question first.")
        await sandboxes.discard(dataset_id)
        store.delete_dataset(dataset_id)
        return {"ok": True}

    # --- questions ---------------------------------------------------------------------------------

    @app.post("/api/datasets/{dataset_id}/ask")
    async def ask(dataset_id: str, body: Question, owner: Visitor):
        dataset, model = known(dataset_id, owner), await chosen(body.model)
        if dataset_id in busy:
            raise HTTPException(409, "A question about this dataset is still running.")
        busy.add(dataset_id)

        async def stream():
            # The page stops a question by closing this response.
            run = agent.ask(model, dataset, store.messages(dataset_id), body.question,
                            lambda code, first: sandboxes.run(dataset_id, dataset["kind"], code, first))
            ends = time.monotonic() + ANSWER_SECONDS if hosted else None
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(anext(run), ends and max(0, ends - time.monotonic()))
                    except StopAsyncIteration:
                        break
                    if event["type"] == "done":
                        event = {"type": "done", "message": store.add_message(
                            dataset_id, body.question, event["answer"], event["steps"], event["blocks"], event["meta"])}
                    yield agent.line(event)
            except TimeoutError:
                yield agent.line({"type": "error", "message": "This took too long to answer. Try a narrower question."})
            except (AgentSDKError, SandboxError) as exc:
                yield agent.line({"type": "error", "message": str(exc)[:500]})
            finally:
                try:
                    await run.aclose()
                finally:
                    busy.discard(dataset_id)
                    await sandboxes.finish(dataset_id)

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    @app.delete("/api/datasets/{dataset_id}/messages")
    async def clear(dataset_id: str, owner: Visitor):
        known(dataset_id, owner)
        store.clear_messages(dataset_id)
        return {"ok": True}

    # --- dashboard ---------------------------------------------------------------------------------

    @app.post("/api/datasets/{dataset_id}/pins")
    async def pin(dataset_id: str, body: Pin, owner: Visitor):
        known(dataset_id, owner)
        if body.block.get("kind") not in ("chart", "table"):
            raise HTTPException(400, "Only charts and tables can be pinned.")
        return store.add_pin(dataset_id, body.block)

    @app.delete("/api/datasets/{dataset_id}/pins/{pin_id}")
    async def unpin(dataset_id: str, pin_id: str, owner: Visitor):
        known(dataset_id, owner)
        store.delete_pin(dataset_id, pin_id)
        return {"ok": True}

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
