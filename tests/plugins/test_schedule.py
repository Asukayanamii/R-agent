import asyncio
from time import time
from types import SimpleNamespace

import pytest

from app.agent.turn import Turn
from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import TaskCenter

pytestmark = pytest.mark.anyio


async def test_sequence(tmp_path):
    follow = pytest.importorskip("app.plugins.presets.schedule").follow
    service = SimpleNamespace(
        runs=SimpleNamespace(path=":memory:"),
        services=lambda name: follow if name == "follow_job" else None,
    )
    center = TaskCenter(service)
    await center.start()
    try:
        job = await center.enqueue(tmp_path, "sample", time() + 500, total=3, delay=12, minutes=7)
        await center.db.execute("UPDATE jobs SET status='running'")
        await center.finish(Turn(job, status="pending"))
        assert len((await center.overview(tmp_path, "jobs"))["jobs"]) == 1
        for _ in range(2):
            await center.finish(Turn(job, status="done"))
        rows = (await center.overview(tmp_path, "jobs"))["jobs"]
        assert len(rows) == 2 and rows[0]["step"] == 2 and rows[0]["minutes"] == 7
        assert rows[0]["due"] > time() + 710
        await center.action(rows[0]["id"], "cancel")
        await center.finish(Turn(rows[0]["id"], status="done"))
        assert len((await center.overview(tmp_path, "jobs"))["jobs"]) == 2
    finally:
        await center.stop()


async def test_deadline(tmp_path):
    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    try:
        with pytest.raises(InvalidInput):
            await center.enqueue(tmp_path, "must reject", total=3)
        job = await center.enqueue(tmp_path, "example", time() + 300)
        await center.db.execute("UPDATE jobs SET status='running'")
        center.execute = lambda row: asyncio.sleep(30)
        await center.bounded(dict(id=job, minutes=0.0001))
        assert (await center.overview(tmp_path, "jobs"))["jobs"][0]["status"] == "timeout"
    finally:
        await center.stop()


async def test_restart_does_not_resume_interrupted_series(tmp_path):
    follow = pytest.importorskip("app.plugins.presets.schedule").follow
    service = SimpleNamespace(
        runs=SimpleNamespace(path=str(tmp_path / "jobs.db")),
        services=lambda name: follow if name == "follow_job" else None,
    )
    center = TaskCenter(service)
    await center.start()
    try:
        key = await center.enqueue(tmp_path, "sample", time() + 500, total=3)
        await center.db.execute("UPDATE jobs SET status='running' WHERE id=?", (key,))
    finally:
        await center.stop()

    center = TaskCenter(service)
    await center.start()
    try:
        await center.finish(Turn(key, status="done"))
        jobs = (await center.overview(tmp_path, "jobs"))["jobs"]
        assert [job["status"] for job in jobs] == ["interrupted"]
        assert jobs[0]["total"] == 3
    finally:
        await center.stop()
