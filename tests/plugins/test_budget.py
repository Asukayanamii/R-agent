import asyncio
from types import SimpleNamespace

import pytest

from app.agent.policy import BudgetDenied, metered
from app.agent.turn import Turn
from app.plugins.builtin.tasks.task_center import TaskCenter, root_of

pytestmark = pytest.mark.anyio


async def test_shared_stage_reservations(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PRICES", '{"m":[1,0,2]}')
    monkeypatch.setenv("AGENT_PROJECT_BUDGETS", '{"stages":{"review":0.0012},"day":0.01}')
    center = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=":memory:")))
    await center.start()
    root = root_of(tmp_path)
    work = root_of(tmp_path.parent)
    await center.dev.save(dict(root=root, id="f", path=work, phase="develop", job="t"))
    ledger = center.ledger
    first = Turn("t", budget=ledger, workspace=work)
    second = Turn("other", budget=ledger, workspace=work)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def invoke():
        entered.set()
        await release.wait()
        return SimpleNamespace(usage_metadata={"input_tokens": 80, "output_tokens": 5})

    try:
        task = asyncio.create_task(metered(first, "m", 100, "review", invoke))
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(BudgetDenied, match="stage"):
            await metered(second, "m", 100, "review", invoke)
        release.set()
        await task
        await metered(second, "m", 20, "review", invoke)
        row = (await ledger.report(root))[0]
        assert row["tokens"] == 170 and row["calls"] == 2 and row["today"] == pytest.approx(0.00018)
        with pytest.raises(BudgetDenied):
            await metered(first, "absent", 10, "summary", invoke)

        async def retry():
            await ledger.retry()
            raise RuntimeError()

        with pytest.raises(RuntimeError):
            await metered(first, "m", 100, "main", retry)
        assert (await ledger.report(root))[0]["uncertain"] == 2
        monkeypatch.setenv("AGENT_PROJECT_BUDGETS", '{"day":0.001}')
        with pytest.raises(BudgetDenied, match="day"):
            await metered(second, "m", 10, "main", invoke)
    finally:
        release.set()
        await center.stop()


async def test_fallback_policy(monkeypatch):
    fallback = pytest.importorskip("app.plugins.presets.failover").fallback
    turn = Turn("t")
    routes = {"fast": "b"}
    monkeypatch.setenv("AGENT_MODEL_FALLBACK", "fast")
    assert fallback(turn, "a", routes, 30) is None
    turn.can_fallback = True
    assert fallback(turn, "a", routes, 30) == "b"
    turn.review = True
    assert fallback(turn, "a", routes, 30) is None
