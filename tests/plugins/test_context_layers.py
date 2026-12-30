import json

import pytest

from app.agent.turn import Turn, current_turn
from app.plugins.builtin.store.runs import Runs
from app.plugins.presets.context_manager import context_manage


@pytest.mark.anyio
async def test_layers(tmp_path):
    db = Runs(str(tmp_path / "index.db"))
    await db.open()
    turn = Turn("t", journal=db)
    token = current_turn.set(turn)

    async def act(action, ref="a"):
        return await context_manage.ainvoke(dict(action=action, ref=ref, summary="combined"))

    try:
        await db.append_shards(
            "t", [("a", "human", "needle" + "x" * 8000, []), ("b", "ai", "test", [])]
        )
        assert json.loads(await act("split"))["offsets"] == [0, 6000]
        await act("pin")
        assert json.loads(await act("trace"))["mode"] == "restore"
        await act("merge", "a,other")
        assert "restore" in await act("trace")
        await act("merge", "a,b")
        assert (await db.references("t"))["b"][0] == "drop"
        await db.db.close()
        await db.open()
        for _ in range(2):
            assert len(await db.list_shards("t", "needle")) == 1
        assert "needle" in await act("read")
    finally:
        current_turn.reset(token)
        await db.db.close()
