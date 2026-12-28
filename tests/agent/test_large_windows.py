import asyncio

import pytest

from app.agent.runtime import current_workspace
from app.agent.tools.changes import write_job
from app.agent.tools.read import windows


def test_early_exit_and_exact_eof(tmp_path):
    p = tmp_path / "sample"
    p.write_bytes(b"123456789\n"*110000)
    a,b = windows(p,[(1,5),(50,1)])
    assert "总行数未统计" in a and "offset=6" in a and "offset=51" in b
    assert "共 110000 行" in windows(p,[(110000,1)])[0]


@pytest.mark.anyio
async def test_cancellation_holds_workspace_lock(tmp_path):
    import threading
    token = current_workspace.set(tmp_path)
    entered, leave = threading.Event(), threading.Event()
    writes = []
    def first():
        entered.set()
        leave.wait(3)
        writes.append(1)
    try:
        job = asyncio.create_task(write_job(first))
        assert await asyncio.to_thread(entered.wait, 2)
        job.cancel()
        second = asyncio.create_task(write_job(writes.append,2))
        await asyncio.sleep(0.02)
        assert not writes
        leave.set()
        await asyncio.gather(job, second, return_exceptions=True)
        assert writes == [1,2]
    finally:
        leave.set()
        current_workspace.reset(token)
