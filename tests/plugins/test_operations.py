import asyncio

import pytest

from app.common.exceptions import InvalidInput
from app.plugins.builtin.operations import Operations
from app.plugins.builtin.store.runs import Runs


@pytest.mark.anyio
async def test_effects(tmp_path):
    store = Runs(str(tmp_path / "test.db"))
    await store.open()
    try:
        log = Operations(store)
        await log.setup()

        async def fail():
            raise asyncio.CancelledError

        async def success():
            return "result"

        args = (tmp_path, "a", "commit")
        with pytest.raises(asyncio.CancelledError):
            await log.execute(*args, fail)
        await log.setup()
        with pytest.raises(InvalidInput):
            await log.execute(*args, success)
        item = (await log.pending(tmp_path))[0]
        with pytest.raises(InvalidInput):
            await log.resolve(tmp_path.parent, item["id"], False)
        await log.resolve(tmp_path, item["id"], False)
        assert await log.execute(*args, success) == "result"
        with pytest.raises(InvalidInput):
            await log.execute(*args, success)
        assert not await log.pending(tmp_path)
    finally:
        await store.db.close()
