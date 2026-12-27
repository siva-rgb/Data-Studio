"""The hosted studio: private spaces and PostgreSQL. Needs an empty database that may be written to:

  docker run --rm -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test --name studio-test-db postgres:17-alpine
  $env:STUDIO_TEST_DATABASE_URL = "postgresql://postgres:test@127.0.0.1:55432/postgres"
"""

import asyncio
import os
import socket
import time

import pytest
from fastapi.testclient import TestClient

from studio import agent, server, settings
from studio.sandbox import Output
from test_studio import CHART, PROFILE, script, upload

OWN = {"base_url": "https://models.test/v1", "api_key": "sk-visitor", "model": "mine"}
URL = os.environ.get("STUDIO_TEST_DATABASE_URL")
needs_database = pytest.mark.skipif(not URL, reason="STUDIO_TEST_DATABASE_URL is not set")


real_lookup = socket.getaddrinfo


def lookup(host, *args, **kw):
    """Names ending in .test: inside.test is on a private network, the others are public."""
    if str(host).endswith(".test"):
        return [(0, 0, 0, "", ("10.0.0.5" if host == "inside.test" else "8.8.8.8", 443))]
    return real_lookup(host, *args, **kw)


def hosted(monkeypatch, folder):
    monkeypatch.setenv("DATABASE_URL", URL)
    for name, value in (("BASE_URL", "https://models.test"), ("MODEL_API_KEY", "sk-secret"), ("DEFAULT_MODEL", "m")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    settings.forget()
    app = server.create_app(folder, hosted=True)  # its own folder, so a running studio's sandboxes are left alone
    boxes, app.state.read = app.state.sandboxes, []

    async def ingest(dataset_id, kind):
        app.state.read.append(boxes._read(dataset_id))
        return PROFILE

    async def run(dataset_id, kind, code, first):
        return Output(True, "42", [CHART])

    monkeypatch.setattr(boxes, "ingest", ingest)
    monkeypatch.setattr(boxes, "run", run)
    return TestClient(app, base_url="https://studio.test")


@pytest.fixture
def client(monkeypatch, tmp_path):
    with hosted(monkeypatch, tmp_path) as http:
        yield http


@needs_database
def test_each_browser_sees_only_its_own_files(client):
    cookie = client.get("/").headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    mine = client.cookies[server.VISITOR]
    client.get("/")
    assert client.cookies[server.VISITOR] == mine  # kept on the next visit
    dataset = upload(client).json()["id"]
    pin = client.post(f"/api/datasets/{dataset}/pins", json={"block": CHART}).json()["id"]
    assert client.get("/api/datasets", headers={"Origin": "https://evil.test"}).status_code == 403

    client.cookies.clear()
    client.get("/")
    assert client.cookies[server.VISITOR] != mine and client.get("/api/datasets").json() == []
    # Every route about a dataset, so one added later is covered too.
    bodies, checked = {"ask": {"question": "q", "model": OWN}, "pins": {"block": CHART}}, 0
    for route in client.app.routes:
        if "/datasets/{dataset_id}" in route.path:
            for method in route.methods:
                path = route.path.format(dataset_id=dataset, pin_id=pin)
                assert client.request(method, path, json=bodies.get(path.split("/")[-1])).status_code == 404, (method, path)
                checked += 1
    assert checked >= 6

    for bad in (None, "short", "é" * 43, "a" * 44):  # no cookie, or one this server never made
        client.cookies.clear()
        sent = {"Cookie": f"{server.VISITOR}={bad}".encode()} if bad else {}
        for path in ("/api/datasets", "/api/settings", f"/api/datasets/{dataset}"):
            assert client.get(path, headers=sent).status_code == 401
    client.cookies.set(server.VISITOR, mine)
    found = client.get(f"/api/datasets/{dataset}").json()
    assert [p["id"] for p in found["pins"]] == [pin]
    assert mine not in str(client.app.state.sandboxes._read.__self__._read("SELECT * FROM owners"))
    client.delete(f"/api/datasets/{dataset}")


@needs_database
def test_old_files_are_deleted_and_storage_has_a_limit(client, monkeypatch):
    client.get("/")
    old = upload(client).json()["id"]
    store = client.app.state.sandboxes._read.__self__
    store._write("UPDATE datasets SET created=? WHERE id=?", time.time() - server.KEPT_DAYS * 86400 - 1, old)
    new = upload(client).json()["id"]
    assert [d["id"] for d in client.get("/api/datasets").json()] == [new] and store.read(old) == b""
    assert not store._read("SELECT * FROM owners WHERE dataset_id=?", old)
    monkeypatch.setattr(server, "MAX_STORED", 0)
    refused = client.put(f"/api/uploads/{'1' * 32}/0", content=b"a")
    assert refused.status_code == 507 and "full" in refused.text
    client.delete(f"/api/datasets/{new}")


@needs_database
def test_records_and_files_outlive_the_server(client, monkeypatch, tmp_path):
    client.get("/")
    data = bytes(range(256)) * 40_000  # over two parts, with every byte value
    dataset = upload(client, data=data).json()["id"]
    assert client.app.state.read == [data]
    script(monkeypatch, {"purpose": "count", "code": "print(42)"}, "It is 42.")
    asked = client.post(f"/api/datasets/{dataset}/ask", json={"question": "How\0 many?", "model": OWN})
    assert '"done"' in asked.text
    pin = client.post(f"/api/datasets/{dataset}/pins", json={"block": CHART}).json()
    with hosted(monkeypatch, tmp_path) as other:
        other.cookies = client.cookies
        found = other.get(f"/api/datasets/{dataset}").json()
        assert found["messages"][0]["question"] == "How many?" and found["pins"] == [pin]
        assert other.app.state.sandboxes._read(dataset) == data
        other.delete(f"/api/datasets/{dataset}")
        assert dataset not in [d["id"] for d in other.get("/api/datasets").json()]
        assert other.app.state.sandboxes._read(dataset) == b""


@needs_database
def test_each_visitor_uses_their_own_key_and_it_is_not_kept(client, monkeypatch):
    client.get("/")
    used = []

    async def check(model):
        used.append((model.base_url, model.api_key, model.model))

    async def answer(model, *_):
        used.append((model.base_url, model.api_key, model.model))
        yield {"type": "done", "answer": "a", "steps": [], "blocks": [], "meta": {"ok": True}}

    monkeypatch.setattr(agent, "check", check)
    monkeypatch.setattr(agent, "ask", answer)
    dataset = upload(client).json()["id"]
    found = client.get("/api/settings").json()
    assert found["hosted"] and not found["configured"] and "sk-" not in str(found)
    assert found["base_url"] == "https://models.test" and found["max_upload"] == server.MAX_UPLOAD_HOSTED
    # The owner's key is never used in place of a missing one, nor is one visitor's kept for the next.
    assert client.post("/api/settings", json=OWN).status_code == 400
    assert client.post("/api/settings/test", json=OWN).json()["ok"]
    assert '"done"' in client.post(f"/api/datasets/{dataset}/ask", json={"question": "q", "model": OWN}).text
    assert used == [("https://models.test", "sk-visitor", "mine")] * 2
    for sent in ({"question": "q"}, {"question": "q", "model": {**OWN, "api_key": " "}}):
        assert client.post(f"/api/datasets/{dataset}/ask", json=sent).status_code == 400
    assert client.post("/api/settings/test").status_code == 400
    for address in ("http://models.test", "https://inside.test", "https://127.0.0.1", "https://[::1]", "https://169.254.169.254"):
        assert client.post("/api/settings/test", json={**OWN, "base_url": address}).status_code == 400, address
    assert len(used) == 2 and "sk-visitor" not in client.get(f"/api/datasets/{dataset}").text
    client.delete(f"/api/datasets/{dataset}")


def test_a_hosted_studio_does_not_start_without_a_database(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        server.create_app(tmp_path, hosted=True)


@needs_database
def test_an_answer_that_takes_too_long_is_ended_and_tidied(client, monkeypatch):
    client.get("/")
    dataset, ended, finished = upload(client).json()["id"], [], []

    async def slow(*_):
        try:
            yield {"type": "text", "part": "1", "text": "Thinking"}
            await asyncio.sleep(60)
        finally:
            ended.append(True)

    async def finish(dataset_id):
        finished.append(dataset_id)

    monkeypatch.setattr(agent, "ask", slow)
    monkeypatch.setattr(client.app.state.sandboxes, "finish", finish)
    monkeypatch.setattr(server, "ANSWER_SECONDS", 0.5)
    reply = client.post(f"/api/datasets/{dataset}/ask", json={"question": "q", "model": OWN}).text
    assert "Thinking" in reply and "took too long" in reply and ended and finished == [dataset]
    client.delete(f"/api/datasets/{dataset}")
