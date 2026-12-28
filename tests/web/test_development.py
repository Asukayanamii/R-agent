import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.common.exceptions import InvalidInput
from app.web.service import development as dev
from app.web.service.task_center import TaskCenter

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
        from app.web.service.task_center import root_of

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
    from app.web.service.task_center import root_of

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
