import json

import pytest

from app.agent.turn import Turn, current_turn
from app.plugins.builtin.capabilities import capability_check


@pytest.mark.anyio
async def test_capabilities():
    turn = Turn("test", inventory={"get_time": "获取时间", "time": "time"})
    token = current_turn.set(turn)
    try:
        results = json.loads(
            await capability_check.ainvoke({"needs": ["TIME", "时间 获取", "absent"]})
        )
        assert results[0]["candidates"][0]["name"] == "time"
        assert [x["gap"] for x in results] == [False, False, True]
        assert turn.extra_tools == ["get_time", "time"]
        turn.inventory.clear()
        assert json.loads(await capability_check.ainvoke({"needs": ["time"]}))[0]["gap"]
    finally:
        current_turn.reset(token)
