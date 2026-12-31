import asyncio
from types import SimpleNamespace

import pytest

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import TaskCenter, root_of
from app.plugins.presets.workflows import Recipe, Workflows


@pytest.mark.anyio
async def test_sequence(tmp_path):
    engine = Workflows()
    services = {"workflows": engine}
    center = TaskCenter(
        SimpleNamespace(runs=SimpleNamespace(path=tmp_path / "test.db"), services=services.get)
    )
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    root = root_of(tmp_path)

    async def advance():
        engine.next_check = 0
        await engine.tick(center)
        return (await engine.list(center, root))[0]

    try:
        spec = dict(
            name="sample",
            max_cost=3,
            steps=[
                dict(goal="one"),
                dict(goal="two", after=[1], approval=True, retries=1),
                dict(goal="failure", after=[2], when="failure"),
            ],
        )
        with pytest.raises(InvalidInput):
            await engine.action(
                center, root, "", "start", dict(spec, repeat=5, steps=spec["steps"] * 3)
            )
        key = await engine.action(center, root, "", "start", spec)
        r = await advance()
        assert len(r["report"]) == 1
        engine = services["workflows"] = Workflows()
        assert not (await advance())["active"]
        await engine.action(center, root, key, "resume", {})
        await center.db.execute("UPDATE jobs SET status='done'")
        r = await advance()
        assert r["phase"] == "approval"
        await engine.action(center, root, key, "approve", {"index": 2, "iteration": 1})
        r = await advance()
        assert len(r["report"]) == 2
        await center.db.execute("UPDATE jobs SET status='error' WHERE status='queued'")
        r = await advance()
        assert r["phase"] == "retry"
        await engine.action(center, root, key, "retry", {"job": r["report"][-1]["job"]})
        r = await advance()
        await center.db.execute("UPDATE jobs SET status='done'")
        r = await advance()
        assert r["phase"] == "done" and r["states"] == ["done", "done", "skipped"]
        assert (
            len(await center.rows("SELECT * FROM workflow_jobs WHERE owner=? AND cap=3", key)) == 3
        )
    finally:
        await center.stop()


def test_cycle():
    with pytest.raises(ValueError):
        Recipe.model_validate(dict(name="x", steps=[dict(goal="a", after=[1])]))


@pytest.mark.anyio
async def test_watch_and_dispatch_rollback(tmp_path):
    engine = Workflows()
    services = {
        "workflows": engine,
        "note_evidence": lambda root, source: (tmp_path / source).read_text(),
    }
    center = TaskCenter(
        SimpleNamespace(runs=SimpleNamespace(path=":memory:"), services=services.get)
    )
    await center.start()
    center.worker.cancel()
    await asyncio.gather(center.worker, return_exceptions=True)
    root = root_of(tmp_path)

    async def tick():
        engine.next_check = 0
        await engine.tick(center)
        return (await engine.list(center, root))[0]

    try:
        path = tmp_path / "sample"
        path.write_text("one")
        key = await engine.action(
            center,
            root,
            "",
            "start",
            dict(name="watch", watch=path.name, steps=[dict(goal="inspect")]),
        )
        assert not (await tick())["report"]
        await engine.action(center, root, key, "pause", {})
        path.write_text("two")
        assert not (await tick())["report"]
        await engine.action(center, root, key, "resume", {})
        engine.live[key] = 1
        assert not (await tick())["active"]
        await center.db.execute(
            "CREATE TEMP TRIGGER block_job BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT,'test'); END"
        )
        await engine.action(center, root, key, "resume", {})
        item = await tick()
        assert not item["active"] and not item["report"]
        assert not await center.rows("SELECT * FROM workflow_jobs")
        await center.db.execute("DROP TRIGGER block_job")
        await engine.action(center, root, key, "resume", {})
        assert len((await tick())["report"]) == 1
        await engine.action(center, root, key, "cancel", {})
        assert (await center.rows("SELECT status FROM jobs"))[0]["status"] == "cancelled"
    finally:
        await center.stop()
