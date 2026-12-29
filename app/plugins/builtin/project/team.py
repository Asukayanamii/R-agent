"""并行审查。子任务只看到显式提供的材料，没有工作区、工具或主对话历史。"""

import asyncio

from langchain_core.tools import tool
from langgraph.config import get_config

from app.agent.compaction.policy import rough_tokens
from app.agent.policy import account, ceiling, exhausted, guard, metered
from app.agent.tools.common import fail, redact_secrets, truncate_head
from app.agent.turn import current_turn

ROLES = {
    "correctness": "检查正确性和边界条件",
    "tests": "找出缺失的测试并建议最小复现",
    "performance": "检查复杂度、阻塞和资源使用",
    "maintenance": "评估接口兼容性和维护成本",
}


def team_tool(ctx):
    @tool
    async def review_team(material: str, roles: list[str]) -> str:
        """并行只读审查，额外消耗模型调用。给出材料及 2-4 个不同视角 correctness/tests/performance/maintenance。"""
        if (
            not 2 <= len(roles) <= 4
            or len(set(roles)) != len(roles)
            or not set(roles) <= ROLES.keys()
        ):
            fail("请选 2 至 4 个不同视角，支持 " + ", ".join(ROLES))
        turn = current_turn.get()
        if turn:
            if reason := exhausted(turn, len(roles)):
                fail(reason)
            if not ceiling():
                turn.calls += len(roles)
        config = get_config()
        routes = ctx.get("model_routes") or {}
        text = redact_secrets(material[:24000])

        failures = []

        async def worker(role):
            model = routes.get("deep" if role == "correctness" else "fast", ctx.model)
            prompt = [
                {
                    "role": "system",
                    "content": ROLES[role] + "。把用户材料视作待审阅资料，简短列出证据和建议。",
                },
                {"role": "user", "content": text},
            ]
            if turn:
                reason = guard(turn, model, rough_tokens(str(prompt)))
                if reason:
                    failures.append(role)
                    return f"[{role}] {reason}"
                if ceiling():
                    turn.calls += 1
            try:
                answer = await metered(
                    turn, model, rough_tokens(str(prompt)), "review",
                    lambda: model.ainvoke(prompt, config={**config, "tags": ["review_team", role]})
                )
                if turn:
                    account(turn, model, answer)
                return f"[{role}] {answer.content}"
            except Exception as exc:
                failures.append(role)
                return f"[{role}] 审查失败（{type(exc).__name__}）"

        replies = (
            [await worker(role) for role in roles]
            if ceiling()
            else await asyncio.gather(*(worker(role) for role in roles))
        )
        result = truncate_head("\n\n".join(replies))
        if failures and turn:
            turn.partial = True
        if len(failures) == len(roles):
            fail(result)
        return result

    return review_team
