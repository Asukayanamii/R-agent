"""python -m benchmarks.history [消息数]。临时 SQLite，仅测历史投影和热读。"""

import asyncio
import statistics
import sys
import tempfile
import tracemalloc
from pathlib import Path
from time import perf_counter

from app.harness.events import HistoryMessage, HistoryView
from app.plugins.builtin.store.runs import Runs


async def run(count):
    with tempfile.TemporaryDirectory() as root:
        store = Runs(str(Path(root) / "bench.db"))
        await store.open()
        try:
            await store.db.execute(
                "CREATE TABLE checkpoints(thread_id,checkpoint_ns,checkpoint_id)"
            )
            view = HistoryView(
                messages=[
                    HistoryMessage(role="user", content=str(i) + "a" * 4500, id=str(i))
                    for i in range(count)
                ]
            )
            for version in ("a", "b"):
                await store.db.execute("INSERT INTO checkpoints VALUES('t','',?)", (version,))
                await store.db.commit()
                tracemalloc.start()
                start = perf_counter()
                writes = await store.cache_history("t", version, view)
                print(
                    version,
                    "rows",
                    writes,
                    "ms",
                    round((perf_counter() - start) * 1000, 2),
                    "peak KiB",
                    tracemalloc.get_traced_memory()[1] // 1024,
                )
                tracemalloc.stop()
                assert writes == (count if version == "a" else 1)
                view.messages.append(HistoryMessage(role="assistant", content="answer"))
            times = []
            for _ in range(100):
                start = perf_counter()
                page = await store.history_page("t", "b", 20, None, True)
                page.model_dump_json()
                times.append((perf_counter() - start) * 1000)
            print(
                "page20 ms median",
                round(statistics.median(times), 2),
                "p95",
                round(sorted(times)[94], 2),
            )
        finally:
            await store.db.close()


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1]) if len(sys.argv) > 1 else 2000))
