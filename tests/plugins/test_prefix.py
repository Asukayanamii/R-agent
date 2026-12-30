from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from app.agent.turn import Turn
from app.plugins.builtin.store import shards
from app.plugins.builtin.store.runs import Runs


@pytest.mark.anyio
async def test_cold_reuse_rebuild_and_forget(tmp_path, monkeypatch):
    db = Runs(str(tmp_path / "db"))
    messages = []
    seen = []
    pack = shards._pack

    def track(group):
        seen.append(group[0].id)
        return pack(group)

    monkeypatch.setattr(shards, "_pack", track)
    for i in range(4):
        await db.open()
        try:
            messages.append(HumanMessage("text", id=str(i)))
            turn = Turn(
                "thread",
                before=str(i),
                after=str(i + 1),
                appended={i: str(i)},
                journal=db,
                final=SimpleNamespace(values={"messages": messages}),
            )
            seen.clear()
            if i == 2:
                await db.db.execute("DELETE FROM prefix_slots WHERE pos=0")
                await db.db.commit()
            groups = await db.capture(turn, messages)
            assert len(seen) == (3 if i == 2 else 1)
            assert tuple(groups) == await db.restore_prefix("thread", str(i + 1), 8192)
            assert not await db.restore_prefix("other", str(i + 1), 8192)
            if i == 3:
                await db.forget_thread("thread")
                assert not await db.db.execute_fetchall("SELECT * FROM prefix_slots")
        finally:
            await db.db.close()
