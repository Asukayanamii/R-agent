import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import main
from app.common import config
from app.plugins.builtin import model
from benchmarks.turns import LocalModel


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SQLITE_PATH", str(tmp_path / "session.db"))
    monkeypatch.setattr(config, "STUB_ENABLED", False)
    monkeypatch.setattr(config, "PLUGINS_ENABLED", False)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)
    monkeypatch.setattr(model, "build_model", lambda *a, **kw: LocalModel())
    return main.app


def test_notes_and_scheduling(tmp_path, app):
    root = {"workspace": str(tmp_path)}

    def state():
        return client.get("/chat/tasks", params=root).json()["data"]

    with TestClient(app) as client:
        assert client.get("/ui/tasks.js").status_code == 200
        note = {**root, "body": "prefer precise edits", "category": "约定"}
        key = client.post("/chat/tasks/notes", json=note).json()["data"]
        assert state()["notes"][0]["id"] == key
        assert not client.get("/chat/tasks", params={"workspace": str(tmp_path.parent)}).json()[
            "data"
        ]["notes"]
        job = client.post(
            "/chat/tasks",
            json={
                **root,
                "goal": "later",
                "due": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            },
        ).json()["data"]
        assert client.post(f"/chat/tasks/{job}/pause").json()["data"] == "held"
    with TestClient(app) as client:
        assert state()["jobs"][0]["status"] == "held"
        assert client.post(f"/chat/tasks/{job}/resume").json()["data"] == "queued"
        assert client.post(f"/chat/tasks/{job}/cancel").json()["data"] == "cancelled"
        assert client.delete(f"/chat/tasks/notes/{key}", params=root).status_code == 200
        assert not state()["notes"]
        key = client.post("/chat/tasks", json={**root, "goal": "hello"}).json()["data"]
        for _ in range(120):
            status = next(j["status"] for j in state()["jobs"] if j["id"] == key)
            if status not in {"running", "queued"}:
                break
            time.sleep(0.05)
        assert status == "done"
        assert client.get("/chat/history", params={"thread_id": key}).json()["data"]["messages"]


def test_memory_is_opt_in_and_scoped(app, tmp_path, monkeypatch):
    observed = []
    generate = LocalModel._agenerate
    async def record(self, messages, **kwargs):
        observed.append(messages[0].content)
        return await generate(self, messages, **kwargs)
    monkeypatch.setattr(LocalModel, "_agenerate", record)
    with TestClient(app) as client:
        note = dict(workspace=str(tmp_path), category="架构", body="sample-memory-unique")
        key = client.post("/chat/tasks/notes", json=note).json()["data"]
        for i, root in enumerate([tmp_path, tmp_path.parent, tmp_path]):
            if i == 2:
                client.post("/chat/tasks/notes", json={**note, "id": key, "enabled": False})
            session = {"thread_id": str(i)}
            client.put("/chat/workspace", json={**session, "path":str(root)})
            client.post("/chat/stream",json={**session,"message":"hi"})
        assert [note["body"] in s for s in observed] == [True, False, False]
