import pytest

from app.agent.turn import Turn, current_turn
from app.plugins.builtin.store.runs import Runs

pytestmark = pytest.mark.anyio


async def test_cold_search_restart(tmp_path):
    path = str(tmp_path / "journal.db")
    store = Runs(path)
    await store.open()
    body = "记忆原文" + "🌍" * 8000 + "中文片段"
    try:
        await store.append_shards("t", [("a", "human", body, []), ("b", "ai", "短文本", [])])
        await store.append_shards("other", [("c", "human", "第三段", [])])
        assert await store.db.execute_fetchall("SELECT typeof(raw) FROM shards WHERE ref='a'") == [
            ("blob",)
        ]
        assert not await store.link("t", "a", "c")
        assert await store.link("t", "b", "a")
        assert not await store.link("t", "a", "b")
    finally:
        await store.db.close()
    store = Runs(path)
    await store.open()
    try:
        assert await store.read_shard("t", "a", 6000) == body[6000:]
        assert (await store.list_shards("t", "中文片段"))[0]["chars"] == len(body)
        assert (await store.list_shards("t", "中文"))[0]["ref"] == "a"
        assert await store.related("t", "a") == ["b"]
        assert await store.related("other", "a") == []
        assert await store.link("t", "a", "b", True)
        assert not await store.related("t", "b")
    finally:
        await store.db.close()


async def test_association():
    search = pytest.importorskip("app.plugins.presets.memory_search").memory_search
    db = Runs(":memory:")
    await db.open()
    token = current_turn.set(Turn("t", journal=db))
    try:
        await db.append_shards(
            "t",
            [
                ("a", "human", "latency queue", []),
                ("b", "ai", "queue backlog", []),
                ("c", "ai", "unrelated", []),
            ],
        )
        hits = await search.ainvoke(dict(query="latency"))
        assert "backlog" in hits and "unrelated" not in hits
        assert "更新" in await search.ainvoke(dict(action="link", ref="a", target="c"))
        assert "unrelated" in await search.ainvoke(dict(ref="a"))
    finally:
        current_turn.reset(token)
        await db.db.close()


async def test_incremental_shard_lookup():
    store = Runs(":memory:")
    await store.open()
    try:
        await store.append_shards("t", [(str(i), "ai", "old", []) for i in range(1100)])
        await store.append_shards("t", [("1", "ai", "overwritten", []), ("1100", "ai", "new", [])])
        assert await store.read_shard("t", "1") == "old"
        assert await store.read_shard("t", "1100") == "new"
    finally:
        await store.db.close()
