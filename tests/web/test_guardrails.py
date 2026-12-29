from types import SimpleNamespace

import pytest

from app.plugins.builtin.tasks.review import verdict
from app.plugins.builtin.tasks.task_center import TaskCenter


def test_review_must_be_complete():
    data = '{"verdict":"PASS","summary":"checked","findings":[]}'
    assert verdict(data, "stop") == "PASS"
    for reason in ("length", "error", "content_filter", ""):
        assert verdict(data, reason) == "FIX"
    assert verdict("PASS", "stop") == "FIX"
    assert (
        verdict(data.replace("[]", '[{"severity":"blocking","detail":"error"}]'), "stop") == "FIX"
    )


@pytest.mark.anyio
async def test_stale_workers():
    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    try:
        await center.db.execute("INSERT INTO jobs VALUES('stale','p','x',0,'running','auto',0)")
        await center.heartbeat()
        assert (await center.rows("SELECT status FROM jobs WHERE id='stale'"))[0][
            "status"
        ] == "interrupted"
    finally:
        await center.stop()
