import asyncio
import json
from time import monotonic
from types import SimpleNamespace

import pytest

from app.common.exceptions import InvalidInput

mod = pytest.importorskip("app.plugins.presets.automation")


def test_replan_and_stop():
    driver = mod.Driver()
    f = {"phase": "failed", "log": "FAILED assert x"}
    f["recovery"] = driver.replan(f)
    assert f["recovery"]["kind"] == "断言"
    f["recovery"] = driver.replan(f)
    assert "换一个" in f["recovery"]["steps"]
    with pytest.raises(InvalidInput):
        driver.replan(f)
    f["log"] = "ModuleNotFoundError"
    assert driver.replan(f)["repeat"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", list(mod.BLOCKED))
async def test_blocked_parent(status):
    base = dict(base="main", root="r", repo="")
    flow = dict(base, id="child", plan={"depends": ["p"]})

    async def rows(sql, key):
        return [{"payload": json.dumps(flow if key == "child" else dict(base, phase="develop"))}]

    async def state(f):
        return status

    center = SimpleNamespace(
        rows=rows, dev=SimpleNamespace(status=state), closed=False, changed=asyncio.Event()
    )
    with pytest.raises(InvalidInput, match="上游"):
        await mod.Driver().wait_for_parents(center, flow, monotonic() + 10)
