"""按当前回合已过滤的清单匹配需求，不绕过工具策略。"""

import json

from langchain_core.tools import ToolException, tool

from app.agent.turn import current_turn


def assess(inventory, needs):
    results = []
    for need in dict.fromkeys(n.strip() for n in needs if n.strip()):
        tokens = need.casefold().split()
        matches = []
        for name, description in inventory.items():
            if name == "capability_check":
                continue
            text = (name + " " + description).casefold()
            if all(t in text for t in tokens):
                matches.append(dict(name=name, description=description[:120]))
        matches.sort(key=lambda item: (item["name"].casefold() != need.casefold(), item["name"]))
        results.append(dict(need=need, candidates=matches[:4], gap=not matches))
    return results


@tool
async def capability_check(needs: list[str]) -> str:
    """规划时逐项核对能力。每项用工具名或空格分隔的关键词，返回候选与缺口并加载匹配工具。gap 仅表示无词面匹配。"""
    turn = current_turn.get()
    if not turn or not 1 <= len(needs) <= 12 or any(not n.strip() or len(n) > 100 for n in needs):
        raise ToolException("需要当前任务与 1 至 12 个简短需求")
    results = assess(turn.inventory, needs)
    names = {c["name"] for item in results for c in item["candidates"]}
    turn.extra_tools = sorted(names.union(turn.extra_tools))
    return json.dumps(results, ensure_ascii=False)


def apply(ctx):
    ctx.tools.register(capability_check)


plugin = dict(name="builtin/capabilities", apply=apply, inject=["tools"])
