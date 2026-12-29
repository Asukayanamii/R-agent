import sqlite3

import pytest

from app.harness.events import HistoryMessage, HistoryView
from app.plugins.builtin.store.runs import Runs

pytestmark = pytest.mark.anyio


async def test_projection_restart_and_interrupted_update(tmp_path):
    path = str(tmp_path / "test.db")
    store = Runs(path)
    await store.open()
    view = HistoryView(
        messages=[HistoryMessage(role="user", content="x" * 5000, id=str(i)) for i in range(10)]
    )
    try:
        await store.db.execute("CREATE TABLE checkpoints(thread_id,checkpoint_ns,checkpoint_id)")
        await store.db.execute("INSERT INTO checkpoints VALUES('t','','a')")
        await store.db.commit()
        assert await store.cache_history("t", "a", view) == 10
        view.messages[0].content = "changed"
        view.messages.append(HistoryMessage(role="assistant", content="next"))
        await store.db.executescript("""
            INSERT INTO checkpoints VALUES('t','','b');
            CREATE TRIGGER interrupt BEFORE INSERT ON history_rows WHEN new.pos=10
            BEGIN SELECT RAISE(ABORT,'interrupted'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            await store.cache_history("t", "b", view)
        await store.db.execute("DROP TRIGGER interrupt")
    finally:
        await store.db.close()
    store = Runs(path)
    await store.open()
    try:
        old = await store.history_page("t", "a", 20, None, False)
        assert len(old.messages) == 10 and old.messages[0].content == "x" * 5000
        assert await store.cache_history("t", "b", view) == 2
        assert await store.cache_history("t", "b", view) == 0
        assert (await store.history_page("t", "b", 20, None, True)).messages[-1].content == "next"
        await store.db.execute("UPDATE history_rows SET full='bad' WHERE pos=0")
        await store.db.commit()
        assert await store.history_page("t", "b", 20, None, False) is None
        assert await store.cache_history("t", "b", view) == 11
        view.messages.pop()
        await store.cache_history("t", "b", view)
        assert await store.db.execute_fetchall("SELECT count(*) FROM history_rows") == [(10,)]
    finally:
        await store.db.close()
