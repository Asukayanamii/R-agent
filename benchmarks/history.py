"""python -m benchmarks.history [消息数]。临时 SQLite，仅测历史投影和热读。"""

import asyncio
import statistics
import sys
import tempfile
import tracemalloc
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.turn import Turn
from app.plugins.builtin.store.runs import Runs


async def run(count):
    with tempfile.TemporaryDirectory() as root:
        store = Runs(str(Path(root) / "bench.db"))
        await store.open()
        try:
            await store.db.execute(
                "CREATE TABLE checkpoints(thread_id,checkpoint_ns,checkpoint_id)"
            )
            messages = [HumanMessage(content=str(i) + "a" * 4500, id=str(i)) for i in range(count)]
            turn = Turn("t", final=SimpleNamespace(values={"messages": messages}))
            cases = {
                "cold": [],
                "text": [AIMessage(content="answer", id="answer")],
                "tool": [
                    AIMessage(
                        content="",
                        id="calling",
                        tool_calls=[dict(name="read", args={}, id="read1")],
                    ),
                    ToolMessage(content="x" * 12000, id="receipt", tool_call_id="read1"),
                    AIMessage(content="done", id="done"),
                ],
            }
            for version, batch in cases.items():
                turn.appended = {i: m.id for i, m in enumerate(batch, len(messages))}
                messages.extend(batch)
                await store.db.execute("INSERT INTO checkpoints VALUES('t','',?)", (version,))
                await store.db.commit()
                tracemalloc.start()
                start = perf_counter()
                turn.after = version
                writes = await store.warm_history(turn)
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
                assert writes == (count if version == "cold" else 1)
                turn.before = version
            times = []
            for _ in range(100):
                start = perf_counter()
                page = await store.history_page("t", "tool", 20, None, True)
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
