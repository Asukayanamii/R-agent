"""本地耐久测试，python -m benchmarks.soak --seconds 7200。只写临时库。"""

import argparse
import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace

from app.harness.events import HistoryMessage, HistoryView
from app.plugins.builtin.store.runs import Runs
from app.plugins.builtin.tasks.task_center import TaskCenter


def require(condition, label):
    if not condition:
        raise RuntimeError(label)


async def cycle(path, index):
    db = Runs(str(path))
    await db.open()
    service = SimpleNamespace(runs=db)
    center = TaskCenter(service)
    await center.start()
    key = str(index)
    version = f"{index:012d}"
    raw = key + " repeated text" * 600
    view = HistoryView(messages=[HistoryMessage(role="user", content=raw)])
    try:
        await db.db.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints(thread_id,checkpoint_ns,checkpoint_id)"
        )
        await db.db.execute("INSERT INTO checkpoints VALUES('t','',?)", (version,))
        await db.db.commit()
        await db.append_shards("t", [(key, "human", raw, [])])
        job = await center.enqueue(path.parent, key, time() + 86400)
        await center.db.execute("UPDATE jobs SET status='running' WHERE id=?", (job,))
        await db.db.executescript("""
            CREATE TEMP TRIGGER injected BEFORE INSERT ON history_heads
            BEGIN SELECT RAISE(ABORT,'soak-fault'); END;
        """)
        try:
            await db.cache_history("t", version, view)
        except sqlite3.IntegrityError as exc:
            require(str(exc) == "soak-fault", "unexpected integrity failure")
        else:
            raise RuntimeError("injection did not fire")
    finally:
        await center.stop()
        await db.db.close()

    await db.open()
    center = TaskCenter(service)
    await center.start()
    try:
        jobs = await center.rows("SELECT status FROM jobs WHERE id=?", job)
        require(jobs == [{"status": "interrupted"}], "job replay")
        require(await db.history_page("t", version, 1, None, False) is None, "dirty head")
        if index:
            old = await db.history_page("t", f"{index - 1:012d}", 1, None, False)
            require(
                old and old.messages[0].content == str(index - 1) + " repeated text" * 600,
                "partial write",
            )
        require(await db.cache_history("t", version, view) == 1, "retry")
        require(await db.read_shard("t", key, 6000) == raw[6000:], "cold tail")
        require((await db.read_shard("t", "0")).startswith("0 repeated text"), "oldest shard")
        require(await db.db.execute_fetchall("PRAGMA quick_check") == [("ok",)], "database")
        require(not await db.db.execute_fetchall("PRAGMA foreign_key_check"), "references")
    finally:
        await center.stop()
        await db.db.close()


async def run(seconds, interval):
    start = monotonic()
    count = 0
    with tempfile.TemporaryDirectory(prefix="r-agent-soak-") as folder:
        path = Path(folder) / "soak.db"
        while True:
            async with asyncio.timeout(60):
                await cycle(path, count)
            count += 1
            elapsed = monotonic() - start
            done = elapsed >= seconds
            print(
                json.dumps(
                    dict(
                        cycles=count,
                        seconds=round(elapsed, 2),
                        bytes=path.stat().st_size,
                        done=done,
                    )
                ),
                flush=True,
            )
            if done:
                return
            await asyncio.sleep(min(interval, seconds - elapsed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--interval", type=int, default=10)
    args = parser.parse_args()
    if not 0 <= args.seconds <= 86400 or not 1 <= args.interval <= 600:
        parser.error("时长 0 至 86400 秒，间隔 1 至 600 秒")
    asyncio.run(run(args.seconds, args.interval))
