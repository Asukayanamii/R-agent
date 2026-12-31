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
            client.put("/chat/workspace", json={**session, "path": str(root)})
            client.post("/chat/stream", json={**session, "message": "hi"})
        assert [note["body"] in s for s in observed] == [True, False, False]


@pytest.mark.anyio
async def test_two_background_slots_and_serial_roots(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from app.plugins.builtin.tasks.task_center import TaskCenter

    service = SimpleNamespace(runs=SimpleNamespace(path=":memory:"))
    center = TaskCenter(service)
    done = asyncio.Event()
    entered = asyncio.Event()
    started = []

    async def run(row):
        started.append(row["goal"])
        if len(started) == 2:
            entered.set()
        await done.wait()

    center.execute = run
    await center.start()
    try:
        await center.enqueue(tmp_path, "A")
        await center.enqueue(tmp_path, "B")
        await center.enqueue(tmp_path.parent, "C")
        await asyncio.wait_for(entered.wait(), 3)
        assert started == ["A", "C"]
        done.set()
        for _ in range(100):
            if len(started) == 3:
                break
            await asyncio.sleep(0.02)
        assert started == ["A", "C", "B"]
    finally:
        await center.stop()


def test_failure_analysis():
    from app.agent.policy import evaluate
    from app.agent.turn import Turn

    a = Turn("x", status="partial", spans=[{"kind": "tool", "name": "read", "ok": False}])
    data = evaluate(
        [
            a.report(),
            a.report(),
            Turn("x", status="done", guidance="a").report(),
            Turn("x", status="done", guidance="b").report(),
        ]
    )
    assert data["failures"]["工具未完成"] == 2 and "审批" in data["proposal"]
    assert len(data["cohorts"]) == 2


def test_board(app, tmp_path):
    root = {"workspace": str(tmp_path)}
    with TestClient(app) as client:
        for asset in ("plugins.js", "board.js"):
            assert client.get("/ui/" + asset).status_code == 200
        job = client.post(
            "/chat/tasks",
            json=dict(
                root,
                goal="dashboard",
                due=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            ),
        ).json()["data"]
        report = client.get("/chat/tasks", params=dict(root, view="board")).json()["data"]
        assert report["board"][0]["job"] == job
        assert not report["pending"]
        assert not client.get(
            "/chat/tasks", params=dict(workspace=str(tmp_path.parent), view="board")
        ).json()["data"]["board"]


def test_recipe_queue_and_approval(app, tmp_path):
    root = {"workspace": str(tmp_path)}

    def wait_for(phase):
        for _ in range(120):
            data = client.get("/chat/tasks", params=dict(root, view="recipes")).json()["data"]
            item = data["recipes"][0]
            if item["phase"] == phase:
                return item
            time.sleep(0.1)
        pytest.fail(f"Expected {phase}, got {item}")

    with TestClient(app) as client:
        assert client.get("/ui/recipes.js").status_code == 200
        spec = dict(
            name="run", steps=[dict(goal="check"), dict(goal="follow", after=[1], approval=True)]
        )
        url = "/chat/tasks/recipes"
        key = client.post(url, json=dict(root, confirm=True, action="start", body=spec)).json()[
            "data"
        ]
        first = wait_for("approval")
        assert not first["active"] and len(first["report"]) == 1
        approval = dict(
            root, key=key, confirm=True, action="approve", body=dict(iteration=1, index=2)
        )
        assert client.post(url, json=approval).json()["data"] == key
        final = wait_for("done")
        assert [r["status"] for r in final["report"]] == ["done", "done"]
        assert len({r["job"] for r in final["report"]}) == 2


@pytest.mark.anyio
async def test_studio_scope_and_revision(tmp_path):
    from types import SimpleNamespace

    from langchain_core.tools import ToolException

    from app.common.exceptions import InvalidInput
    from app.plugins.builtin.studio import Studio
    from app.plugins.builtin.tasks.task_center import TaskCenter, root_of
    from app.plugins.tool_spec import ToolSpec

    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    try:
        s = Studio(center)
        await s.setup()
        root = root_of(tmp_path)
        spec = ToolSpec(
            name="clean", title="clean", steps=["upper"], examples=[dict(source="x", expected="X")]
        )
        a, b = [await s.draft(root, "t", "tool", spec) for _ in range(2)]
        assert await s.action(root, a, "trial", "abc") == "ABC"
        with pytest.raises(ToolException):
            await s.invoke(root, "clean", "abc")
        await s.action(root, a, "install", "")
        assert await s.invoke(root, "clean", "abc") == "ABC"
        with pytest.raises(InvalidInput):
            await s.action(root, b, "install", "")
        with pytest.raises(InvalidInput):
            await s.action(root_of(tmp_path.parent), a, "remove", "")
        await s.action(root, a, "disable", "")
        await s.action(root, b, "install", "")
        await s.action(root, b, "remove", "")
        assert not (await s.list(root))[0]["active"]
    finally:
        await center.stop()


def test_studio_view(app, tmp_path):
    with TestClient(app) as client:
        assert client.get(
            "/chat/tasks", params=dict(view="studio", workspace=str(tmp_path))
        ).json()["data"] == {"studio": []}
        assert client.get("/ui/studio.js").status_code == 200


def test_studio_agent_flow(app, tmp_path):
    from app.agent.turn import Turn, current_turn
    from app.container import get_service
    from app.plugins.presets.forge import forge_tool

    async def create():
        token = current_turn.set(
            Turn("sample", workspace=str(tmp_path), journal=get_service().runs)
        )
        try:
            await forge_tool.ainvoke(
                {
                    "spec": dict(
                        name="test",
                        title="test",
                        steps=["count"],
                        examples=[dict(source="one", expected="3")],
                    )
                }
            )
        finally:
            current_turn.reset(token)

    with TestClient(app) as client:
        client.portal.call(create)
        item = client.get(
            "/chat/tasks", params=dict(view="studio", workspace=str(tmp_path))
        ).json()["data"]["studio"][0]
        assert not item["active"]
        args = dict(workspace=str(tmp_path), key=item["id"], action="install")
        assert client.post("/chat/tasks/studio", json=args).status_code == 422
        assert (
            client.post("/chat/tasks/studio", json=dict(args, confirm=True)).json()["data"]
            == item["id"]
        )


def test_sheet_flow(app, tmp_path):
    from app.agent.turn import Turn, current_turn
    from app.container import get_service
    from app.plugins.presets.worksheets import create_sheet

    async def create():
        token = current_turn.set(Turn("sheet", workspace=str(tmp_path), journal=get_service().runs))
        try:
            await create_sheet.ainvoke(
                {
                    "spec": dict(
                        name="prices",
                        title="prices",
                        columns=["Item", "USD"],
                        rows=[["Tea", 2]],
                        metric=1,
                    )
                }
            )
        finally:
            current_turn.reset(token)

    with TestClient(app) as client:
        client.portal.call(create)

        def view(thread):
            return client.get(
                "/chat/tasks", params=dict(view="studio", thread=thread, workspace=str(tmp_path))
            ).json()["data"]["studio"]

        assert not view("other")
        item = view("sheet")[0]
        assert item["kind"] == "app" and item["spec"]["rows"] == [["Tea", 2]]
        import json

        def operate(key, action, value=""):
            return client.post(
                "/chat/tasks/studio",
                json=dict(
                    workspace=str(tmp_path), key=key, action=action, value=value, confirm=True
                ),
            ).json()

        version = operate(item["id"], "save", json.dumps(item["spec"] | {"rows": [["Tea", 7]]}))[
            "data"
        ]
        assert version != item["id"] and not view("other")
        assert operate(version, "install")["data"] == version
        assert view("other")[0]["spec"]["rows"] == [["Tea", 7]]
        client.portal.call(get_service().services("studio").forget, "sheet")
        assert len(view("sheet")) == 1
        assert operate(version, "disable")["code"] == 0
        assert not view("other")[0]["active"]
        operate(version, "remove")
        assert not view("sheet")
