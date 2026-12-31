import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks import development as dev
from app.plugins.builtin.tasks.task_center import TaskCenter

pytestmark = pytest.mark.anyio


def repo(path):
    path.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(path), *args], text=True, env=dev.local_git_env()
        ).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Tester")
    git("config", "user.email", "test@example.test")
    git("remote", "add", "origin", "https://github.com/example/project.git")
    (path / "file.py").write_text("x=1\n")
    git("add", "file.py")
    git("-c", "core.hooksPath=/dev/null", "commit", "-m", "initial")
    return git


async def test_develop(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    git = repo(root)
    service = SimpleNamespace(runs=SimpleNamespace(path=":memory:"))
    center = TaskCenter(service)
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    devs = center.dev
    calls = []

    async def fake_remote(path, name, rest, method="GET", **values):
        calls.append(rest)
        if rest == "issues":
            return {"number": 2}
        if rest.startswith("git/ref"):
            return {"object": {"sha": git("rev-parse", "HEAD")}}
        if rest.startswith("pulls?"):
            return []
        if rest == "pulls":
            return {"number": 3}
        if rest.startswith("commits/"):
            return {"total_count": 0, "check_runs": []}
        if rest == "pulls/3":
            return dict(
                state="open",
                head=dict(sha=head[0], repo=dict(full_name=name)),
                base=dict(ref="main", sha=git("rev-parse", "HEAD")),
                mergeable_state="clean",
            )
        if rest.endswith("/merge"):
            return {"sha": "new", "merged": True}
        return {}

    async def push(f):
        calls.append("push")

    async def verify(p):
        return [dict(command=["pytest"])]

    monkeypatch.setattr(dev, "remote", fake_remote)
    monkeypatch.setattr(dev, "push", push)
    monkeypatch.setattr(dev, "verify", verify)
    try:
        from app.plugins.builtin.tasks.task_center import root_of

        monkeypatch.setenv("AGENT_GITHUB", "0")
        with pytest.raises(InvalidInput):
            await devs.create(root_of(root), "test")
        monkeypatch.setenv("AGENT_GITHUB", "1")
        f = await devs.create(root_of(root), "test")
        key = f["id"]
        work = Path(f["path"]) / "file.py"
        work.write_text("x=2\n")

        async def done():
            await center.db.execute("UPDATE jobs SET status='done'")

        await done()
        f = await devs.advance(key, "verify")
        await done()
        with pytest.raises(InvalidInput, match="审查未通过"):
            await devs.advance(key, "publish")
        await center.db.execute("UPDATE reviews SET verdict='PASS'")
        work.write_text("x=3\n")
        with pytest.raises(InvalidInput, match="已改变"):
            await devs.advance(key, "publish")
        assert "push" not in calls
        work.write_text("x=2\n")
        f = await devs.advance(key, "publish")
        head = ["other"]
        with pytest.raises(InvalidInput, match="未合并"):
            await devs.advance(key, "merge")
        head[0] = f["sha"]
        assert (await devs.advance(key, "merge"))["phase"] == "merged"
        assert calls[-2:] == ["pulls/3/reviews", "pulls/3/merge"]
        assert (root / "file.py").read_text() == "x=1\n"
    finally:
        await center.stop()


async def test_parallel_branches_and_conflicts(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    git = repo(root)
    from app.plugins.builtin.tasks.task_center import root_of

    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    devs = center.dev
    checked = []

    async def verify(p):
        checked.append(((p / "file.py").read_text(), (p / "other.py").exists()))
        return [dict(command=["pytest"])]

    monkeypatch.setattr(dev, "verify", verify)
    monkeypatch.setenv("AGENT_GITHUB", "0")
    try:
        tasks = []
        for goal, filename, value in [
            ("first", "file.py", "x=2"),
            ("second", "other.py", "y=1"),
            ("conflict", "file.py", "x=3"),
        ]:
            f = await devs.create(root_of(root), goal, local=True)
            (Path(f["path"]) / filename).write_text(value + "\n")
            await center.db.execute("UPDATE jobs SET status='done'")
            await devs.advance(f["id"], "verify")
            tasks.append(f["id"])
        await center.db.execute("UPDATE jobs SET status='done'")
        await center.db.execute("UPDATE reviews SET verdict='PASS'")
        assert len(checked) == 3 and (root / "file.py").read_text() == "x=1\n"
        for key in tasks[:2]:
            assert (await devs.advance(key, "integrate"))["phase"] == "merged"
        assert len(checked) == 4 and checked[-1] == ("x=2\n", True)
        before = git("rev-parse", "HEAD")
        with pytest.raises(InvalidInput):
            await devs.advance(tasks[2], "integrate")
        assert git("rev-parse", "HEAD") == before and not git("status", "--porcelain")
        assert (root / "file.py").read_text() == "x=2\n"
    finally:
        await center.stop()


def test_real_queue_review_and_local_merge(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from app import main
    from app.common import config
    from app.plugins.builtin import model
    from benchmarks.turns import LocalModel

    root = tmp_path / "project"
    git = repo(root)
    (root / "tests").mkdir()
    (root / "tests" / "test_file.py").write_text(
        "from pathlib import Path\ndef test_content():\n    assert Path('file.py').read_text().strip() == 'x=2'\n"
    )
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    git("add", ".")
    git("-c", "core.hooksPath=/dev/null", "commit", "-m", "add check")
    monkeypatch.setattr(config, "SQLITE_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(config, "STUB_ENABLED", False)
    monkeypatch.setattr(config, "PLUGINS_ENABLED", False)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)
    monkeypatch.setattr(model, "build_model", lambda *a, **kw: LocalModel())
    monkeypatch.setenv("AGENT_GITHUB", "0")

    async def reply(self, messages, **kwargs):
        last = messages[-1]
        if last.content.startswith("独立审查"):
            answer = AIMessage(
                content='{"verdict":"PASS","summary":"tests are adequate","findings":[]}',
                response_metadata={"finish_reason": "stop"},
            )
        elif last.type == "human":
            answer = AIMessage(
                content="",
                tool_calls=[
                    dict(name="write", args={"path": "file.py", "content": "x=2\n"}, id="write1")
                ],
            )
        else:
            answer = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=answer)])

    monkeypatch.setattr(LocalModel, "_agenerate", reply)
    with TestClient(main.app) as client:
        path = "/chat/tasks/flows/"
        info = {"workspace": str(root)}

        def state():
            for _ in range(150):
                row = client.get("/chat/tasks", params=info).json()["data"]["flows"][0]
                if row["status"] not in {"queued", "running"}:
                    return row
                time.sleep(0.04)
            raise AssertionError(row)

        start = client.post(
            path + "team", json={**info, "goals": ["write file.py"], "confirm": True}
        )
        assert start.status_code == 200, start.text
        row = state()
        assert row["status"] == "done", row
        key = row["id"]
        prefix = path + key + "/"
        assert client.post(prefix + "verify", json={"confirm": True}).status_code == 200
        row = state()
        assert row.get("verdict") == "PASS", row
        result = client.post(prefix + "integrate", json={"confirm": True})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["phase"] == "merged"
        assert (root / "file.py").read_text() == "x=2\n"


async def test_team_dependencies_and_query_count(tmp_path, monkeypatch):
    from app.plugins.builtin.tasks.task_center import root_of

    module = pytest.importorskip("app.plugins.presets.team_planner")
    with pytest.raises(InvalidInput):
        module.prepare(2, [[2], [1]], [])
    assert module.prepare(2, [], [["app"], ["app/x"]])[-1] == [{2}, {1}]
    planner = module.Planner()
    root = tmp_path / "team"
    git = repo(root)
    center = TaskCenter(
        SimpleNamespace(
            runs=SimpleNamespace(path=":memory:"),
            services=lambda name: planner if name == "team_planner" else None,
        )
    )
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    try:
        events = center.events()
        first = await anext(events)
        top, bottom = await planner.create(
            center.dev, root_of(root), ["one", "two"], [[], [1]], [], "shared contract"
        )
        assert first != await asyncio.wait_for(anext(events), 2)
        await events.aclose()
        assert bottom["phase"] == "waiting" and not Path(bottom["path"]).exists()
        with pytest.raises(InvalidInput, match="上游"):
            await center.dev.advance(bottom["id"], "activate")
        top.update(phase="merged", merged=git("rev-parse", "HEAD"))
        await center.dev.save(top)
        child = await center.dev.advance(bottom["id"], "activate")
        assert child["phase"] == "develop" and Path(child["path"]).is_dir()
        for i in range(60):
            await center.dev.save(dict(child, id=str(i)))
        queries = []
        await center.db.set_trace_callback(queries.append)
        data = await center.overview(root, "flows")
        assert len(data["flows"]) == 50 and "jobs" not in data
        assert len([q for q in queries if "SELECT" in q]) == 1
    finally:
        await center.stop()


async def test_scoped_automation(tmp_path, monkeypatch):
    from app.agent.tools.common import execution_env
    from app.plugins.builtin.tasks.task_center import root_of

    module = pytest.importorskip("app.plugins.presets.automation")
    assert execution_env({"LLM_API_KEY": "example", "DEEPSEEK_API_KEY": "val", "TERM": "dumb"}) == {
        "TERM": "dumb"
    }
    driver = module.Driver()
    root = tmp_path / "auto"
    repo(root)
    center = TaskCenter(
        SimpleNamespace(
            runs=SimpleNamespace(path=":memory:"),
            services=lambda name: driver if name == "flow_driver" else None,
        )
    )
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    seen = []

    async def verify(path):
        seen.append(path)
        if len(seen) == 1:
            raise RuntimeError("synthetic failure")
        return [dict(command=["pytest"])]

    monkeypatch.setattr(dev, "verify", verify)
    try:
        flow = await center.dev.create(root_of(root), "sample", local=True)
        key = flow["id"]
        permission = {k: flow[k] for k in ("root", "base", "branch", "repo", "start", "job")}
        permission.update(mode="review", confirm=True)
        with pytest.raises(InvalidInput):
            await driver.configure(center, key, dict(permission, base="new"))
        with pytest.raises(InvalidInput):
            await driver.configure(center, key, dict(permission, mode="merge"))
        (Path(flow["path"]) / "file.py").write_text("x=2\n")
        await driver.configure(center, key, permission)
        await center.db.execute("UPDATE jobs SET status='pending'")
        await asyncio.sleep(0.15)
        assert not seen
        async with asyncio.timeout(20):
            while driver.state(key)["running"]:
                await center.db.execute("UPDATE reviews SET verdict='PASS' WHERE verdict=''")
                await center.db.execute("UPDATE jobs SET status='done' WHERE status!='done'")
                await asyncio.sleep(0.05)
        done = await module.load(center, key)
        assert (
            len(seen) == 2 and done["phase"] == "review" and "已通过" in driver.state(key)["detail"]
        )
        assert (root / "file.py").read_text() == "x=1\n"
        with pytest.raises(InvalidInput, match="超过"):
            await module.scope(done, module.Permission(**permission, lines=1))
    finally:
        await center.stop()


async def test_parallel_local_integrations(tmp_path, monkeypatch):
    from app.plugins.builtin.tasks.task_center import root_of

    module = pytest.importorskip("app.plugins.presets.automation")
    root = tmp_path / "parallel"
    git = repo(root)
    driver = module.Driver()
    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    checks = []

    async def verify(path):
        checks.append(path)
        return [dict(command=["pytest"])]

    monkeypatch.setattr(dev, "verify", verify)
    try:
        keys = []
        for filename in ("one.py", "two.py", "one.py"):
            flow = await center.dev.create(root_of(root), filename, local=True)
            (Path(flow["path"]) / filename).write_text(f"n={len(keys)}\n")
            await center.db.execute("UPDATE jobs SET status='done'")
            keys.append(flow["id"])
            await center.dev.advance(flow["id"], "verify")
        await center.db.execute("UPDATE jobs SET status='done'")
        await center.db.execute("UPDATE reviews SET verdict='PASS'")

        async def start(key):
            flow = await module.load(center, key)
            permit = {k: flow[k] for k in ("root", "repo", "branch", "base", "start", "job")}
            await driver.configure(center, key, dict(permit, mode="integrate", confirm=True))

        await asyncio.gather(*(start(k) for k in keys[:2]))
        await asyncio.gather(*list(driver.active.values()))
        for key in keys[:2]:
            assert (await module.load(center, key))["phase"] == "merged", driver.state(key)
        assert len(checks) == 4
        head = git("rev-parse", "HEAD")
        await start(keys[2])
        await asyncio.gather(*list(driver.active.values()))
        assert (await module.load(center, keys[2]))["phase"] == "committed"
        assert git("rev-parse", "HEAD") == head and not git("status", "--porcelain")
    finally:
        await driver.close()
        await center.stop()


async def test_authorized_downstream(tmp_path):
    from app.plugins.builtin.tasks.task_center import root_of

    planner = pytest.importorskip("app.plugins.presets.team_planner").Planner()
    automation = pytest.importorskip("app.plugins.presets.automation")
    driver = automation.Driver()
    root = tmp_path / "chain"
    git = repo(root)
    center = TaskCenter(
        SimpleNamespace(
            runs=SimpleNamespace(path=":memory:"),
            services=lambda name: {"team_planner": planner, "flow_driver": driver}.get(name),
        )
    )
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    try:
        first, second = await planner.create(
            center.dev, root_of(root), ["first", "second"], [[], [1]], [], ""
        )
        key = second["id"]
        options = {k: second[k] for k in ("root", "base", "repo", "start", "branch")}
        options.update(mode="review", confirm=True)
        with pytest.raises(InvalidInput, match="上游"):
            await driver.configure(center, key, options)
        options.update(upstream=[first["id"]])
        await driver.configure(center, key, options)
        await asyncio.sleep(0.1)
        assert not Path(second["path"]).exists()
        await driver.configure(center, key, dict(options, mode="stop"))
        assert not driver.state(key)["running"]
        await driver.configure(center, key, options)
        first.update(phase="merged", merged=git("rev-parse", "HEAD"))
        await center.dev.save(first)
        async with asyncio.timeout(15):
            while (await automation.load(center, key))["phase"] == "waiting":
                await asyncio.sleep(0.05)
        assert (await automation.load(center, key))["phase"] == "develop"
        assert Path(second["path"]).is_dir()
    finally:
        await center.stop()


async def test_resume_checkpoint(tmp_path, monkeypatch):
    driver = pytest.importorskip("app.plugins.presets.automation").Driver()
    root = tmp_path / "repo"
    repo(root)
    service = SimpleNamespace(
        runs=SimpleNamespace(path=tmp_path / "state.db"), services={"flow_driver": driver}.get
    )

    async def start():
        center = TaskCenter(service)
        await center.start()
        center.worker.cancel()
        await asyncio.gather(center.worker, return_exceptions=True)
        return center

    center = await start()
    try:
        f = await center.dev.create(str(root), "local", local=True)
        file = Path(f["path"]) / "file.py"
        file.write_text("x=2")
        await center.db.execute("UPDATE jobs SET status='running'")
    finally:
        await center.stop()
    center = await start()
    called = []

    async def verify(path):
        called.append(path)
        return [dict(command=["pytest"])]

    monkeypatch.setattr(dev, "verify", verify)
    try:

        async def resume(job):
            return await center.dev.advance(f["id"], "resume", job=job)

        with pytest.raises(InvalidInput):
            await resume("different")
        (root / "extra").touch()
        with pytest.raises(InvalidInput):
            await resume(f["job"])
        (root / "extra").unlink()
        result = await resume(f["job"])
        assert result["phase"] == "review" and result["checkpoint"]["job"] == f["job"]
        assert result["job"] != f["job"] and not driver.active
        await center.db.execute("UPDATE jobs SET status='interrupted'")
        file.write_text("x=3")
        with pytest.raises(InvalidInput):
            await resume(result["job"])
        assert called == [file.parent]
    finally:
        await center.stop()


async def test_parallel_options(tmp_path):
    from app.plugins.presets.alternatives import Alternatives

    root = tmp_path / "compare"
    repo(root)
    c = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await c.start()
    c.worker.cancel()
    await asyncio.gather(c.worker, return_exceptions=True)
    try:
        a = Alternatives()
        x, y = await a.create(c.dev, str(root), ["first", "second"], "test")
        assert x["start"] == y["start"] and x["path"] != y["path"]
        x.update(phase="merged")
        y.update(phase="committed")
        await c.db.execute("UPDATE jobs SET status='done'")
        await c.dev.save(x)
        await c.dev.save(y)
        a.compare([x, y])
        assert x["comparison"]["count"] == 2
        with pytest.raises(InvalidInput, match="同组"):
            await c.dev.advance(y["id"], "integrate")
    finally:
        await c.stop()
