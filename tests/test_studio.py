"""Fast tests: no Docker and no model. Run: .venv\\Scripts\\python -m pytest tests"""

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from agentsdk import Message, Role
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import ToolCall
from studio import agent, server, settings
from studio.sandbox import MARK, Output, SandboxError, parse
from agentsdk.workspace import CommandOutcome

PROFILE = {"rows": 2, "columns": [{"name": "a", "kind": "number", "missing": 0, "unique": 2, "min": 1, "max": 2}],
           "duplicates": 0, "missing": 0, "preview": [[1], [2]], "questions": ["?"], "charts": []}
CHART = {"kind": "chart", "title": "T", "figure": {"data": [], "layout": {}}}
MODEL = settings.ModelSettings("https://models.test", "sk-secret", "m", "test")


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in ("BASE_URL", "MODEL_API_KEY", "DEFAULT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "ROOT", tmp_path / "project")
    settings.forget()
    app = server.create_app(tmp_path / "data")
    boxes = app.state.sandboxes

    async def ingest(dataset_id, kind):
        if b"broken" in boxes._stored_file(dataset_id).read_bytes():
            raise SandboxError("This file could not be read")
        return PROFILE

    async def run(dataset_id, kind, code, first):
        return Output(True, "42", [CHART])

    monkeypatch.setattr(boxes, "ingest", ingest)
    monkeypatch.setattr(boxes, "run", run)
    with TestClient(app, base_url="http://127.0.0.1:8000") as http:
        http.folder = tmp_path / "data"
        yield http
    settings.forget()


def script(monkeypatch, *replies):
    """Makes the model answer with `replies`: a string answers, a dict calls run_python."""
    left, seen = list(replies), []

    class Model:
        def __init__(self, **_):
            pass

        async def send(self, request):
            seen.append(request)
            reply = left.pop(0)
            if isinstance(reply, str):
                return ModelResponse(Message(Role.ASSISTANT, content=reply), StopReason.END_TURN, Usage(1, 1, 0))
            call = ToolCall(id=f"c{len(seen)}", name="run_python", arguments=reply)
            return ModelResponse(Message(Role.ASSISTANT, tool_calls=(call,)), StopReason.TOOL_CALLS, Usage(1, 1, 0))

        async def aclose(self):
            pass

    monkeypatch.setattr(agent, "OpenAICompatibleModelClient", Model)
    return seen


def upload(client, name="sales.csv", data=b"a\n1\n2\n"):
    dataset = uuid.uuid4().hex
    for number, start in enumerate(range(0, len(data), server.PART)):
        sent = client.put(f"/api/uploads/{dataset}/{number}", content=data[start:start + server.PART])
        if sent.status_code != 200:
            return sent
    return client.post("/api/datasets", json={"id": dataset, "name": name})


def test_a_question_is_answered_with_its_chart_and_kept(client, monkeypatch):
    settings.enter("https://models.test/v1/", "sk-secret", "m")
    seen = script(monkeypatch, {"purpose": "count", "code": "print(42)"}, "It is **42**.", "Still 42.")
    dataset = upload(client).json()["id"]
    events = [json.loads(x) for x in client.post(f"/api/datasets/{dataset}/ask", json={"question": "How many?"}).text.splitlines()]
    assert [e["type"] for e in events] == ["step", "step_done", "block", "done"]
    kept = client.get(f"/api/datasets/{dataset}").json()["messages"]
    assert kept[0]["answer"] == "It is **42**." and kept[0]["blocks"] == [CHART] and kept[0]["meta"]["ok"]
    client.post(f"/api/datasets/{dataset}/ask", json={"question": "Sure?"})
    follow_up = next(m.content for m in seen[-1].messages if m.role is Role.USER)
    assert "How many?" in follow_up and "print(42)" in follow_up


def test_the_same_code_is_not_run_twice():
    ran = []

    async def execute(code, first):
        ran.append(code)
        return Output(True, "42")

    async def go():
        dataset = {"name": "x", "profile": PROFILE}
        return [e async for e in agent.ask(MODEL, dataset, [], "q", execute)]

    with pytest.MonkeyPatch.context() as patch:
        script(patch, {"purpose": "p", "code": "x"}, {"purpose": "p", "code": "x "}, "done")
        events = asyncio.run(go())
    assert ran == ["x"] and events[-1]["answer"] == "done"


def test_closing_the_stream_stops_the_run():
    stopped = []

    async def execute(code, first):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.append(code)
            raise

    async def go():
        run = agent.ask(MODEL, {"name": "x", "profile": PROFILE}, [], "q", execute)
        await anext(run)
        await asyncio.sleep(0.05)
        await asyncio.wait_for(run.aclose(), 10)

    with pytest.MonkeyPatch.context() as patch:
        script(patch, {"purpose": "p", "code": "slow"}, "never")
        asyncio.run(go())
    assert stopped == ["slow"]


def test_the_key_is_never_returned_nor_sent_to_a_new_address(client):
    assert client.get("/api/settings").json()["configured"] is False
    reply = client.post("/api/settings", json={"base_url": "https://a.test", "api_key": "sk-secret", "model": "m"})
    assert reply.status_code == 200 and "sk-secret" not in reply.text and "sk-secret" not in repr(settings.current())
    assert client.post("/api/settings", json={"base_url": "https://a.test", "model": "n"}).status_code == 200
    assert client.post("/api/settings", json={"base_url": "https://b.test", "model": "n"}).status_code == 400


def test_a_question_without_a_key_is_refused(client):
    dataset = upload(client).json()["id"]
    assert client.post(f"/api/datasets/{dataset}/ask", json={"question": "q"}).status_code == 400


def test_uploads_are_checked_and_failures_leave_nothing(client):
    assert upload(client, "a.exe").status_code == 400
    assert upload(client, data=b"").status_code == 400
    assert upload(client, data=b"broken").status_code == 503
    assert client.get("/api/datasets").json() == [] and list((client.folder / "files").iterdir()) == []
    assert upload(client, "..\\..\\evil.csv").status_code == 200
    assert client.get("/api/datasets").json()[0]["name"] == "evil.csv"


def test_a_file_in_parts_is_joined_and_cannot_be_changed_later(client):
    data = b"a\n" + b"12345\n" * 1_000_000
    dataset = upload(client, data=data).json()["id"]
    assert (client.folder / "files" / dataset).read_bytes() == data
    assert client.put(f"/api/uploads/{dataset}/0", content=b"x").status_code == 409
    assert client.post("/api/datasets", json={"id": dataset, "name": "a.csv"}).status_code == 409
    assert (client.folder / "files" / dataset).read_bytes() == data


def test_uploads_have_a_limit_and_a_safe_id(client, monkeypatch):
    dataset = uuid.uuid4().hex
    assert client.put(f"/api/uploads/{dataset}/0", content=b"x" * (server.PART + 1)).status_code == 413
    assert client.put("/api/uploads/..%5C..%5Cevil/0", content=b"x").status_code == 422
    for number in range(25):
        assert client.put(f"/api/uploads/{dataset}/{number}", content=b"x" * server.PART).status_code == 200
    assert client.put(f"/api/uploads/{dataset}/25", content=b"x").status_code == 413
    assert list((client.folder / "files").iterdir()) == []


def test_pins_and_delete(client):
    dataset = upload(client).json()["id"]
    pin = client.post(f"/api/datasets/{dataset}/pins", json={"block": CHART}).json()
    assert client.get(f"/api/datasets/{dataset}").json()["pins"] == [pin]
    client.delete(f"/api/datasets/{dataset}/pins/{pin['id']}")
    assert client.get(f"/api/datasets/{dataset}").json()["pins"] == []
    client.delete(f"/api/datasets/{dataset}")
    assert client.get(f"/api/datasets/{dataset}").status_code == 404
    assert list((client.folder / "files").iterdir()) == []


def test_other_sites_are_refused(client):
    assert client.get("/api/datasets", headers={"Host": "evil.test"}).status_code == 403
    assert client.post("/api/settings/test", headers={"Origin": "https://evil.test"}).status_code == 403
    assert client.get("/", headers={"Origin": "http://127.0.0.1:8000"}).status_code == 200


def test_sandbox_output_is_split_into_text_and_blocks():
    out = f"hello\n{MARK}{json.dumps(CHART)}\n{MARK}{{cut".encode()
    done = parse(CommandOutcome(exit_code=1, stdout=out, stderr=b"KeyError: 'x'", stdout_cut=False, stderr_cut=False,
                                stdout_bytes=len(out), stderr_bytes=1, duration=1.0))
    assert done.blocks == [CHART] and not done.ok and "hello" in done.text and "KeyError" in done.text


def test_the_model_reads_each_charted_value_beside_its_name():
    figure = {"data": [{"type": "bar", "x": ["Dock", "Headset"], "y": [0.05, 0.19]}], "layout": {}}
    text = agent.tool_text(Output(True, "", [{"kind": "chart", "title": "Returns", "figure": figure}]))
    assert "Dock=0.05, Headset=0.19" in text
