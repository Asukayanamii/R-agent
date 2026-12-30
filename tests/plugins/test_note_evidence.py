import sqlite3
from types import SimpleNamespace

import pytest

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import TaskCenter
from app.plugins.presets.note_evidence import stamp


@pytest.mark.anyio
async def test_source_binding(tmp_path):
    db = tmp_path / "x.db"
    with sqlite3.connect(db) as con:
        con.execute(
            "create table project_notes(id text primary key,root text,category text,body text,enabled integer)"
        )
    services = {"note_evidence": stamp}
    c = TaskCenter(SimpleNamespace(runs=SimpleNamespace(path=db), services=services.get))
    await c.start()
    try:
        f = tmp_path / "a.txt"
        f.write_text("private")
        await c.remember(tmp_path, "架构", "legacy", True)
        args = (tmp_path, "约定", "rule", True)
        key = await c.remember(*args, source=f.name)
        assert await c.prompt(tmp_path) == "[约定] rule\n[架构] legacy"
        f.write_text("updated")
        await c.remember(*args, key)
        item = (await c.overview(tmp_path, "notes"))["notes"][0]
        assert item["stale"] and "fingerprint" not in item
        assert "rule" not in await c.prompt(tmp_path)
        await c.remember(*args, key, f.name)
        assert "rule" in await c.prompt(tmp_path)
        for src in ("../a.txt", str(f), ".env", "absent", "a.txt:stream"):
            with pytest.raises(InvalidInput):
                await c.remember(*args, source=src)
        services.clear()
        assert await c.prompt(tmp_path) == "[架构] legacy"
    finally:
        await c.stop()
