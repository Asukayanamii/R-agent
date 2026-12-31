import pytest

from app.plugins.builtin.store.runs import Runs
from app.plugins.presets.shared_memory import Shared


@pytest.mark.anyio
async def test_sharing(tmp_path):
    class Spaces:
        async def for_thread(self, t):
            return tmp_path.parent if t == "alien" else tmp_path

    db = Runs(":memory:")
    await db.open()
    try:
        s = Shared(db, Spaces())
        await s.setup()
        await db.append_shards("one", [("r", "human", "fact", []), ("s", "human", "other", [])])
        await s.change("one", "r", "API")
        assert not await s.search("alien", "", "r", 0)
        assert (await s.search("two", "api", "", 0))[0]["excerpt"] == "fact"
        await s.change("one", "s", "api")
        assert (await s.search("two", "api", "", 0))[0]["possible_conflict"]
        await s.change("one", "s", "")
        assert await s.topics("one") == {"r": "API"}
        await db.delete("one")
        assert not await s.search("two", "", "", 0)
    finally:
        await db.db.close()
