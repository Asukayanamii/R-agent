"""python -m benchmarks.turns [--samples 7] [--compare]，仅用本地假模型与临时数据库。"""

import argparse
import asyncio
import json
import statistics
import tempfile
from dataclasses import replace
from pathlib import Path

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.langgraph_runner import LangGraphRunner
from app.harness.composer import compose
from app.harness.runtime import HarnessRuntime
from app.kernel import Context
from app.plugins.builtin import compaction, loop, protocol, store, toolbox
from app.web.service.chat_service import ChatService


class LocalModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "bench"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, *args, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, **kwargs):
        calls = []
        if messages[-1].content == "tool":
            calls.append(dict(name="read", args={"path": "fixture.txt"}, id="c" + messages[-1].id))
        answer = AIMessage(
            content="ok",
            tool_calls=calls,
            usage_metadata=dict(input_tokens=100, output_tokens=5, total_tokens=105),
        )
        return ChatResult(generations=[ChatGeneration(message=answer)])


def baseline(rt):
    """除空锚点和消息存储方式外，两个用例共享同一套代码。"""
    base = rt.structure.base()
    old = replace(
        base,
        channels=tuple(replace(c, storage=None) for c in base.channels),
        nodes=tuple(replace(n, passthrough=False) for n in base.nodes),
    )
    return compose(
        [old],
        version_id=rt.versions.current.id + 1,
        checkpointer=rt.checkpointer,
        resolve_interface=rt._resolve_interface,
        failures=rt.failures,
        capabilities=rt.capabilities,
    )


async def setup(ctx, root, legacy=False):
    (root / "fixture.txt").write_text("x" * 4096, encoding="utf8")
    await ctx.plugin(store.plugin, {"sqlite_path": str(root / "temp.db")}, essential=True)
    await ctx.plugin(toolbox.plugin, essential=True)
    await ctx.plugin(protocol.plugin, essential=True)
    model = LocalModel()
    ctx.provide("model", model)
    ctx.provide("summary_model", model)
    await ctx.plugin(compaction.plugin, {"enabled": True})
    rt = HarnessRuntime(ctx, checkpointer=ctx.get("checkpointer"), base=loop.plugin)
    await rt.setup()
    if legacy:
        rt.versions.stage(baseline(rt))
        rt.versions.apply_pending()
    runner = LangGraphRunner(rt, ctx.get("protocol"))
    return ChatService(
        runner, ctx.get("index"), ctx.get("workspaces"), ctx.get("protocol"), runs=ctx.get("runs")
    )


async def seed(service, root, thread, count):
    await service.set_workspace(thread, str(root))
    if not count:
        return
    msgs = []
    for j in range(count // 4):
        key = f"p{j}"
        msgs.extend(
            [
                HumanMessage(content="hey", id="u" + key),
                AIMessage(
                    content="",
                    id="a" + key,
                    tool_calls=[dict(name="read", args={"path": "fixture.txt"}, id=key)],
                ),
                ToolMessage(content="x" * 12000, tool_call_id=key, id="r" + key),
                AIMessage(content="done", id="d" + key),
            ]
        )
    runner = service._runner
    await runner.runtime.versions.current.graph.aupdate_state(
        runner._config(thread, str(root)),
        {
            "messages": msgs,
            "usage_anchor": {"tokens": 100, "upto": count},
            "compaction": {"summary": "prior", "from_index": count - 8, "count": 1},
        },
        as_node="agent",
    )


async def benchmark(samples, legacy=False):
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Context()
        root = Path(tmp).resolve()
        try:
            service = await setup(ctx, root, legacy)
            for count in (0, 400):
                for mode in ("plain", "tool"):
                    tid = f"{mode}{count}"
                    await seed(service, root, tid, count)
                    for _ in range(samples + 1):
                        events = [e.type async for e in service.stream(tid, mode)]
                        assert "message_end" in events and (mode != "tool" or "tool_end" in events)
                    runs = (await service.runs.list(tid))[:samples]
                    print(
                        json.dumps(
                            dict(
                                graph="baseline" if legacy else "optimized",
                                case=tid,
                                samples=len(runs),
                                **{
                                    k: statistics.median(r[k] for r in runs)
                                    for k in (
                                        "duration_ms",
                                        "checkpoint_bytes",
                                        "checkpoints",
                                        "model_calls",
                                    )
                                },
                            )
                        ),
                        flush=True,
                    )
        finally:
            await ctx.fiber.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=7, choices=range(1, 100))
    parser.add_argument(
        "--compare", action="store_true", help="同时测量未折叠空锚点、全量保存消息的执行图"
    )
    args = parser.parse_args()
    if args.compare:
        asyncio.run(benchmark(args.samples, legacy=True))
    asyncio.run(benchmark(args.samples))
