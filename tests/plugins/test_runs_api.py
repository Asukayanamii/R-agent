"""串起应用装配、SSE、运行记录、文件决策和会话分支。测试只使用临时工作区与假模型。"""

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app import main
from app.common import config
from app.plugins.builtin import model
from benchmarks.turns import LocalModel


@pytest.mark.parametrize("disabled", ["", "*"])
def test_run_api_end_to_end(tmp_path, monkeypatch, disabled):
    monkeypatch.setenv("R_AGENT_DISABLE_PRESETS", disabled)
    monkeypatch.setattr(config, "SQLITE_PATH", str(tmp_path / "session.db"))
    monkeypatch.setattr(config, "STUB_ENABLED", False)
    monkeypatch.setattr(config, "PLUGINS_ENABLED", False)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)
    monkeypatch.setattr(model, "build_model", lambda *a, **kw: LocalModel())
    monkeypatch.setenv("AGENT_FILE_HISTORY", "1")
    target = tmp_path / "test.txt"

    async def write(self, messages, **kwargs):
        calls = []
        if messages[-1].content == "write":
            calls = [dict(id="write1", name="write", args={"path": "test.txt", "content": "hello"})]
        answer = AIMessage(content="" if calls else "done", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=answer)])

    monkeypatch.setattr(LocalModel, "_agenerate", write)
    with TestClient(main.app) as client:
        from app.container import get_context
        from importlib.util import find_spec

        present = find_spec("app.plugins.presets") and find_spec("app.plugins.presets.context_manager")
        assert bool(get_context().get("context_projector")) == bool(present and not disabled)
        thread = {"thread_id": "demo"}
        assert (
            client.put("/chat/workspace", json={**thread, "path": str(tmp_path)}).json()["code"]
            == 0
        )
        result = client.post("/chat/stream", json={**thread, "message": "write", "route": "fast"})
        assert "message_end" in result.text and target.read_bytes() == b"hello"
        shards = client.get("/chat/runs/shards", params=thread).json()["data"]
        assert len(shards) >= 3
        run = client.get("/chat/runs", params=thread).json()["data"]["runs"][0]
        assert run["status"] == "done" and run["route"] == "fast"
        def history(**opts):
            return client.get("/chat/history", params={**thread, **opts}).json()["data"]

        all_rows = history()["messages"]
        recent = history(limit=1)
        assert recent["messages"] == all_rows[-1:]
        prev = history(before=recent["next_before"], limit=40)
        assert prev["messages"] == all_rows[:-1] and prev["next_before"] is None
        index = next(i for i,m in enumerate(all_rows) if m["tool_calls"])
        assert history(brief=True)["messages"][index]["tool_calls"][0]["args"] == {}
        assert history(limit=1,before=index+1)["messages"][0]["tool_calls"][0]["args"]["content"] == "hello"
        query = {**thread, "run_id": run["id"]}
        assert client.get("/chat/runs/detail",params=query).json()["data"]["spans"] == run["spans"]
        changes = client.get("/chat/runs/diff", params=query).json()["data"]
        assert len(changes) == 1 and changes[0]["created"]
        assert (
            client.get("/chat/runs/diff", params={**query, "thread_id": "other"}).json()["data"]
            == []
        )
        assert client.post("/chat/runs/skill", json=thread).status_code == 400
        response = client.get("/chat/runs/replay", params=query)
        if disabled:
            assert response.status_code == 400
        else:
            replay = response.json()["data"]
            assert replay["messages"] and replay["files"][0]["path"] == changes[0]["path"]
        assert client.get("/chat/runs/replay", params={**query, "thread_id":"other"}).status_code == 400
        assert history()["messages"] == all_rows
        child = client.post("/chat/runs/branch", json=query).json()["data"]["thread_id"]
        assert child != "demo"
        links = client.get("/chat/runs/branches", params=thread).json()["data"]
        assert links == [dict(source="demo", child=child, run=run["id"], isolated=0)]
        assert client.get("/chat/runs/branches", params={"thread_id":child}).json()["data"] == links
        assert not client.get("/chat/runs/branches", params={"thread_id":"other"}).json()["data"]
        assert client.get("/chat/history",params={"thread_id":child}).json()["data"]["messages"]
        assert client.post("/chat/runs/files", json={**query, "action": "undo"}).json()["data"] == 1
        assert not target.exists()
        assert client.post("/chat/runs/files", json={**query, "action": "undo"}).status_code == 400
        assert client.get("/ui/runs.js").status_code == 200
        assert client.get("/ui/runs.css").status_code == 200
