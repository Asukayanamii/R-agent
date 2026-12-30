"""python -m benchmarks.context。合成检查点消息到模型输入，不含网络、图重放和生成。"""

import argparse
import asyncio
import json
import statistics
import tempfile
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import prompt_view
from app.agent.compaction.policy import with_summary
from app.agent.prompts import build_system_prompt
from app.agent.turn import Turn
from app.plugins.builtin.store.runs import Runs
from app.plugins.presets.context_manager import context_manage, project


def fixture(count):
    messages = []
    for i in range(count):
        key = str(i)
        messages.extend(
            [
                HumanMessage(content="inspect", id="u" + key),
                AIMessage(
                    content="",
                    id="a" + key,
                    tool_calls=[dict(name="read", args={"path": key}, id=key)],
                ),
                ToolMessage(content=key + " text" * 2000, id="r" + key, tool_call_id=key),
                AIMessage(content="done", id="d" + key),
            ]
        )
    return messages


async def prepare(turn, messages, cut):
    summary = "prior context" if cut else ""
    prompt = build_system_prompt(".", static="")
    if summary:
        prompt = with_summary(prompt, summary)
    view, hint = await project(turn, messages, cut)
    tools = prompt_view.select(
        turn, [prompt_view.discover_tools, prompt_view.recall_result, context_manage], view
    )
    view = prompt_view.slim(turn, view)
    size = await asyncio.to_thread(
        prompt_view.measure, turn, tools, prompt + "\n" + hint, summary, view
    )
    return len(view), size


def regressions(values, baseline, tolerance):
    return [key for key, value in values.items() if value > baseline[key] * (1 + tolerance)]


async def run(cold=False):
    with tempfile.TemporaryDirectory() as root:
        db = Runs(str(Path(root) / "sample.db"))
        await db.open()
        try:
            messages = fixture(500)
            prev = ""
            samples = {"new_turn": [], "same_turn": []}
            for i in range(8):
                if cold and i:
                    await db.db.close()
                    await db.open()
                tail = HumanMessage(content="new request", id="goal" + str(i))
                messages = [*messages, tail]
                turn = Turn("t", journal=db, before=prev, appended={len(messages) - 1: tail.id})
                for label in samples:
                    start = perf_counter()
                    result = await prepare(turn, messages, 1960)
                    if i:
                        samples[label].append((perf_counter() - start) * 1000)
                    if label == "new_turn":
                        first = result
                    elif first != result:
                        raise RuntimeError("inconsistent input")
                turn.final = SimpleNamespace(values={"messages": messages})
                turn.after = prev = str(i + 1)
                await db.capture(turn, messages)
            return {k: round(statistics.median(v), 2) for k, v in samples.items()}
        finally:
            await db.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--tolerance", type=float, default=0.3)
    parser.add_argument("--cold", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.tolerance <= 10:
        parser.error("tolerance 超出范围")
    values = asyncio.run(run(args.cold))
    print(json.dumps(values))
    if args.baseline:
        failed = regressions(
            values, json.loads(args.baseline.read_text(encoding="utf-8-sig")), args.tolerance
        )
        if failed:
            raise SystemExit("耗时退化 " + ", ".join(failed))
