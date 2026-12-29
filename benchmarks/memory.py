"""合成语料评测。默认离线，加 --live 由开发模型生成摘要。"""

import argparse
import asyncio
import json
import logging

from langchain_core.messages import AIMessage, HumanMessage

from app.agent.compaction.policy import rough_tokens
from app.agent.turn import Turn, current_turn
from app.plugins.builtin.store.runs import Runs
from app.plugins.presets.context_manager import context_manage, project
from app.plugins.presets.memory_search import memory_search

FACTS = (
    ("蓝鲸 发布窗口", "WHALE-831"),
    ("蓝鲸 回滚分支", "UNDO-924"),
    ("白鹭 发布窗口", "EGRET-225"),
    ("白鹭 回滚分支", "REV-616"),
    ("saturn cache region", "EAST-077"),
    ("saturn audit region", "WEST-409"),
    ("atlas cache region", "NORTH-191"),
    ("atlas audit region", "SOUTH-946"),
)


async def recall(refs):
    ranks = []
    for (query, _), ref in zip(FACTS, refs, strict=True):
        hits = json.loads(await memory_search.ainvoke({"query": query}))
        positions = [h["ref"] for h in hits]
        ranks.append(positions.index(ref) + 1 if ref in positions else 0)
    return {"top1": ranks.count(1), "top3": sum(0 < r <= 3 for r in ranks)}


async def summarize(texts):
    from app.common import config
    from app.plugins.builtin.model import ModelSettings, build_model
    from app.plugins.builtin.model.profile import development

    settings = ModelSettings.from_app_config()
    profile = development(config)
    if not profile or (settings.base_url, settings.api_key, settings.model) != (
        profile["base_url"],
        profile["api_key"],
        profile["model"],
    ):
        raise ValueError("profile")
    answer = await build_model(settings).ainvoke(
        '按原顺序提取每段的项目、用途和完整编号，去掉重复句。只输出 JSON 对象 {"summaries":["每段一条简短摘要"]}。\n'
        + json.dumps(texts, ensure_ascii=False)
    )
    rows = json.loads(answer.content)["summaries"]
    if (
        answer.response_metadata.get("finish_reason") != "stop"
        or not isinstance(rows, list)
        or len(rows) != len(texts)
        or not all(isinstance(r, str) and 0 < len(r.strip()) <= 2000 for r in rows)
    ):
        raise ValueError("summary")
    usage = answer.usage_metadata or {}
    return rows, {k: usage[k] for k in ("input_tokens", "output_tokens")}


async def measure(live=False, vectors=False):
    db = Runs(":memory:")
    if vectors:
        from app.plugins.presets.memory_vectors import Vectors

        db.services = lambda name: Vectors() if name == "memory_vectors" else None
    await db.open()
    turn = Turn("sample", journal=db)
    token = current_turn.set(turn)
    try:
        texts = [f"{name} {code}。" + "Routine note. " * 40 for name, code in FACTS]
        messages = [
            HumanMessage(content="store"),
            *[AIMessage(content=t) for t in texts],
            HumanMessage(content="query"),
        ]
        groups = await db.capture(turn, messages)
        refs = [r for r, _, _ in groups[1:-1]]
        before = await recall(refs)
        summaries, usage = (
            await summarize(texts) if live else ([f"{q} {code}" for q, code in FACTS], {})
        )
        for ref, summary in zip(refs, summaries, strict=True):
            await context_manage.ainvoke(dict(action="compress", ref=ref, summary=summary))
        view, _ = await project(turn, messages)
        exact = 0
        for ref, text in zip(refs, texts, strict=True):
            raw = await context_manage.ainvoke(dict(action="read", ref=ref))
            exact += json.loads(raw)[0]["content"] == text

        def tokens(items):
            return sum(rough_tokens(m.content) for m in items)

        return dict(
            samples=len(refs),
            before=before,
            after=await recall(refs),
            missing_codes=sum(
                code not in row for (_, code), row in zip(FACTS, summaries, strict=True)
            ),
            exact_reads=exact,
            estimated_before=tokens(messages),
            estimated_after=tokens(view),
            usage=usage,
        )
    finally:
        current_turn.reset(token)
        await db.db.close()


async def main(live, vectors):
    logging.disable(logging.CRITICAL)
    try:
        async with asyncio.timeout(120):
            data = await measure(live, vectors)
        print(json.dumps(data))
        return int(
            data["exact_reads"] != data["samples"]
            or data["estimated_after"] >= data["estimated_before"]
        )
    except Exception as exc:
        print("评测失败", type(exc).__name__)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--vectors", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.live, args.vectors)))
