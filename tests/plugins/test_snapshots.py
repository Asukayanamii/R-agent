import os
import zipfile

import pytest

from app.agent.turn import Turn
from app.plugins.builtin.store.runs import Runs

pytestmark = pytest.mark.anyio


async def test_archive_and_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SNAPSHOT_MB", "0")
    db = Runs(str(tmp_path / "s.db"))
    await db.open()
    try:
        old = os.urandom(700000)
        for i in range(4):
            new = old[:-1] + bytes([i])
            run = Turn("t", changes={"a": (old, new)}, workspace="ws")
            await db.save(run)
            old = new
        usage = await db.storage("t")
        assert usage["stored"] < 1000000 and usage["raw"] == 5600000
        with await db.archive("t") as handle, zipfile.ZipFile(handle) as z:
            assert z.read("4/after") == old
        await db.decide("t", run.id, None, "accept", "ws")
        assert (await db.storage("t", True))["files"] == 3
        assert (await db.storage("other"))["files"] == 0
        monkeypatch.setenv("AGENT_SNAPSHOT_MB", "1")
        await db.save(Turn("t", changes={"b": (None, os.urandom(750000))}))
        assert (await db.storage("t"))["files"] == 1
        await db.delete("t")
        assert await db.db.execute_fetchall("SELECT COUNT(*) FROM snapshot_blocks") == [(0,)]
    finally:
        await db.db.close()
