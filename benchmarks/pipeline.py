"""本地完整回合。只在独立基准进程内记录方法耗时，退出时还原。"""

import argparse
import asyncio
import json
import math
import tempfile
import tracemalloc
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.kernel import Context
from app.plugins.presets import context_budget, context_manager, profiler
from benchmarks.turns import seed, setup


def instrument(stack, counts, name):
    original = getattr(AsyncSqliteSaver, name)

    async def timed(*args, **kwargs):
        start = perf_counter()
        try:
            return await original(*args, **kwargs)
        finally:
            counts[name + "_ms"] += (perf_counter() - start) * 1000
            counts[name + "_calls"] += 1

    stack.enter_context(patch.object(AsyncSqliteSaver, name, timed))


def summarize(rows):
    def percentile(key, p):
        values = sorted(r.get(key, 0) for r in rows)
        return round(values[math.ceil(p * len(rows)) - 1], 2)

    return {
        key: {"p50": percentile(key, 0.5), "p95": percentile(key, 0.95)}
        for key in sorted(set().union(*rows))
    }


async def run(count, samples, memory=False):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp).resolve()
        ctx = Context()
        counts = Counter()
        for name in ("aget_tuple", "aget_delta_channel_history", "aput", "aput_writes"):
            instrument(stack, counts, name)
        if memory and not tracemalloc.is_tracing():
            tracemalloc.start()
            stack.callback(tracemalloc.stop)
        try:
            service = await setup(ctx, root)
            for module in (context_manager, profiler, context_budget):
                await ctx.plugin(module.plugin, essential=True)
            service.services = service.runs.services = ctx.get
            await seed(service, root, "probe", count)
            rows = []
            for _ in range(samples + 1):
                counts.clear()
                start = perf_counter()
                events = [e.type async for e in service.stream("probe", "tool")]
                wall = (perf_counter() - start) * 1000
                if not {"tool_end", "message_end"} <= set(events):
                    raise RuntimeError("工具回合未完成")
                record = (await service.runs.list("probe"))[0]
                if record["status"] != "done":
                    raise RuntimeError("回合状态异常")
                rows.append(
                    dict(
                        counts,
                        wall_ms=wall,
                        first_text_ms=record["first_text_ms"] or 0,
                        **{k + "_ms": v for k, v in record["profile"]["phases_ms"].items()},
                        db_bytes=sum(f.stat().st_size for f in root.glob("temp.db*")),
                        checkpoint_bytes=record["checkpoint_bytes"],
                    )
                )
            return dict(
                count=count,
                samples=samples,
                first=rows[0],
                warm=summarize(rows[1:]),
                peak_python_bytes=tracemalloc.get_traced_memory()[1] if memory else None,
            )
        finally:
            await ctx.fiber.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--count", type=int, default=400)
    parser.add_argument("--memory", action="store_true")
    parser.add_argument("--max-p95", type=float)
    args = parser.parse_args()
    if args.samples < 1 or args.count < 0 or args.count % 4:
        parser.error("样本数需为正，历史数为四的非负倍数")
    result = asyncio.run(run(args.count, args.samples, args.memory))
    print(json.dumps(result))
    if args.max_p95 and result["warm"]["wall_ms"]["p95"] > args.max_p95:
        raise SystemExit("完整回合超出门限")
