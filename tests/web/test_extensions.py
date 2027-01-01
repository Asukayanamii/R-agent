from fastapi.testclient import TestClient

from app.container import get_service
from app.plugins.builtin.tasks.task_center import root_of


def test_preferences(app, tmp_path):
    with TestClient(app) as client:
        c = get_service().center
        root = root_of(tmp_path)
        api = "/chat/tasks/extensions/preferences"

        def action(verb, **data):
            return client.post(
                api, json=dict(workspace=root, confirm=True, verb=verb, body=data)
            ).status_code

        client.portal.call(c.services("preferences").add, c, root, "thread", "first")
        assert "first" not in client.portal.call(c.prompt, root)
        key = client.get(api, params=dict(workspace=root)).json()["data"]["lab"][0]["id"]
        assert action("allow", id=key) == 200
        assert "first" in client.portal.call(c.prompt, root)
        assert "first" not in client.portal.call(c.prompt, str(tmp_path.parent))
        assert action("freeze", id=key) == 200
        assert action("edit", id=key, value="new") == 400
        assert action("thaw", id=key) == 200
        assert action("edit", id=key, value="new") == 200
        assert "new" not in client.portal.call(c.prompt, root)


def test_experience(app, tmp_path, monkeypatch):
    from app.plugins.presets.experience import discover

    root = root_of(tmp_path)
    steps = [
        dict(kind="tool", name=n, ok=True, args="private")
        for n in ("read", "read", "edit", "verify_changes")
    ]
    records = [
        dict(task_id=str(i), id=str(i), status="done", spans=steps, workspace=root)
        for i in range(3)
    ]
    assert not discover(records[1:] + records[1:])
    assert not discover(records[1:] + [dict(records[0], files=[dict(decision="undo")])])

    async def runs(thread):
        return records

    with TestClient(app) as client:
        c = get_service().center
        monkeypatch.setattr(c.service.runs, "list", runs)
        url = "/chat/tasks/extensions/experience"
        args = dict(workspace=root, thread="a")
        item = client.get(url, params=args).json()["data"]["lab"][0]
        assert item["steps"] == ["read", "edit", "verify_changes"] and "private" not in str(item)
        for verb in ["save", "enable", "disable"]:
            assert (
                client.post(
                    url, json=dict(args, verb=verb, confirm=True, body=dict(id=item["id"]))
                ).status_code
                == 200
            )
            assert ("verify_changes" in client.portal.call(c.prompt, root)) == (verb == "enable")


def test_duel(app, tmp_path):
    import json

    from app.plugins.presets.experience import wins

    root = root_of(tmp_path)
    a = dict(passed=2, tokens=50, cases={"a": True, "b": True})
    report = dict(baseline=a, candidate=dict(a, tokens=40), version="v", win=True, prior="a")
    assert wins(report)
    assert not wins(dict(report, candidate=a))
    assert not wins(dict(report, candidate=dict(a, tokens=5, cases={"b": True})))

    async def exercise():
        c = get_service().center
        service = c.services("experience")
        await service.setup(c)
        await c.db.executemany(
            "INSERT INTO learned VALUES(?,?,?,?)", [(root, "a", "{}", 1), (root, "b", "{}", 0)]
        )
        await c.db.execute(
            "INSERT INTO duels VALUES(?,?,?,?)", (root, "b", "a", json.dumps(report))
        )
        for undo, expected in [(False, "b"), (True, "a")]:
            await service.swap(c, root, "b", "v", undo)
            assert await c.rows("SELECT id FROM learned WHERE active=1") == [dict(id=expected)]

    with TestClient(app) as client:
        client.portal.call(exercise)


def test_goals(app, tmp_path):
    async def check():
        c = get_service().center
        g = c.services("goals")
        root = root_of(tmp_path)
        spec = dict(goal="test workflow", cap=1, threshold=1, minutes=1)
        first = await g.change(c, root, "", "add", spec)
        second = await g.change(c, root, "", "add", spec)
        await g.change(c, root, "", "arm", {"id": second})
        job = await c.enqueue(root, "later", due=9999999999)
        await c.db.execute("UPDATE jobs SET status='error' WHERE id=?", (job,))
        await g.tick(c)
        await g.tick(c)
        rows = {r["id"]: r for r in await g.items(c, root, "")}
        assert rows[first]["state"] == "alert" and rows[second]["state"] == "sent"
        recipes = await c.services("workflows").list(c, root)
        assert len(recipes) == 1 and "error=1" in recipes[0]["spec"]["steps"][0]["goal"]
        await g.change(c, root, "", "reset", {"id": first})
        assert not (await g.items(c, root, ""))[0]["authorized"]

    with TestClient(app) as client:
        client.portal.call(check)


def test_memory_map(app, tmp_path):
    with TestClient(app) as client:
        root = root_of(tmp_path)
        note = dict(workspace=root, category="约定", body="remember")
        key = client.post("/chat/tasks/notes", json=note).json()["data"]
        url = "/chat/tasks/extensions/memory_map"

        def view():
            return client.get(url, params={"workspace": root}).json()["data"]["lab"][0]["nodes"][0]

        assert view()["id"] == key
        payload = dict(
            workspace=root,
            verb="correct",
            confirm=True,
            body=dict(id=key, value="corrected", original="remember"),
        )
        assert client.post(url, json=payload).status_code == 200
        assert not view()["active"] and view()["label"] == "corrected"
        assert client.post(url, json=payload).status_code == 400
        assert not client.get(url, params={"workspace": str(tmp_path.parent)}).json()["data"]["lab"]
