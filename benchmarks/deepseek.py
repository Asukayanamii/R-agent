"""显式执行 python -m benchmarks.deepseek。仅用合成数据，最多三次真实调用。"""

import asyncio
import logging

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.turn import Turn, current_turn
from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.builtin.store.runs import Runs
from app.plugins.builtin.tasks.review import FORMAT, Review, verdict


async def check():
    profile = development(config)
    if not profile:
        raise ValueError("未启用本地开发配置")
    settings = ModelSettings.from_app_config()
    if (settings.base_url, settings.api_key, settings.model) != (
        profile["base_url"],
        profile["api_key"],
        profile["model"],
    ):
        raise ValueError("本地开发配置不一致")
    from app.plugins.presets.context_manager import context_manage, project

    model = build_model(settings)
    db = Runs(":memory:")
    await db.open()
    turn = Turn("sample", journal=db)
    token = current_turn.set(turn)
    try:
        messages = [
            HumanMessage(content="Save a color."),
            AIMessage(content="The color code is AMBER-748."),
            HumanMessage(content="Retrieve the code."),
        ]
        await project(turn, messages)
        ref = (await db.list_shards("sample", "AMBER"))[0]["ref"]
        await context_manage.ainvoke(
            dict(action="compress", ref=ref, summary="color code recorded")
        )
        view, _ = await project(turn, messages)
        if "AMBER" in str(view):
            raise RuntimeError("未移除旧片段")
        view[-1] = HumanMessage(
            content=f"Use context_manage once with action read, ref {ref} to retrieve the original color code. Then reply only with the code itself."
        )
        first = await model.bind_tools([context_manage]).ainvoke(view)
        if len(first.tool_calls) != 1:
            raise RuntimeError("未按预期调用")
        call = first.tool_calls[0]
        if (
            call["name"] != "context_manage"
            or call["args"].get("action") != "read"
            or call["args"].get("ref") != ref
        ):
            raise RuntimeError("引用不正确")
        raw = await context_manage.ainvoke(call["args"])
        answer = await model.ainvoke(
            [*view, first, ToolMessage(content=raw, tool_call_id=call["id"])]
        )
        if (
            answer.content.strip() != "AMBER-748"
            or answer.response_metadata.get("finish_reason") != "stop"
        ):
            raise RuntimeError("原文回读结果不一致")
        review = await model.ainvoke(
            "Aim: add two numbers. Implementation: def add(a,b): return a-b. Review this change."
            + FORMAT
        )
        result = Review.model_validate_json(review.content)
        if (
            result.verdict != "FIX"
            or not result.findings
            or review.response_metadata.get("finish_reason") != "stop"
            or verdict(review.content, "stop") != "FIX"
        ):
            raise RuntimeError("未能检出合成缺陷")
        print(
            "回读与结构化审查通过，3 次请求，tokens",
            sum((m.usage_metadata or {}).get("total_tokens", 0) for m in [first, answer, review]),
        )
    finally:
        current_turn.reset(token)
        await db.db.close()


async def main():
    logging.disable(logging.CRITICAL)
    try:
        async with asyncio.timeout(150):
            await check()
    except Exception as exc:
        # 不输出上游错误体、请求头、模型原文或配置。
        print("检查失败", type(exc).__name__, getattr(exc, "status_code", ""))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
