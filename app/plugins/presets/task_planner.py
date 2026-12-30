"""回合内计划是模型的工作记录，不分配权限或自行执行命令。"""

import json

from langchain_core.tools import ToolException, tool

from app.agent.tools.common import redact_secrets
from app.agent.turn import current_turn


def change(plan, action, index, goal, accept, parents, evidence):
    rows = plan["steps"]
    if action == "show":
        return
    if action == "add":
        if (
            len(rows) >= 16
            or not goal.strip()
            or not accept.strip()
            or any(i < 1 or i > len(rows) for i in parents)
        ):
            raise ToolException("最多 16 步，需填写目标、验收条件，仅依赖已有编号")
        rows.append(
            dict(
                id=len(rows) + 1,
                goal=goal,
                accept=accept,
                parents=sorted(set(parents)),
                state="open",
                evidence="",
            )
        )
        return
    if not 1 <= index <= len(rows) or not evidence.strip():
        raise ToolException("指定步骤和证据或改动原因")
    item = rows[index - 1]
    if item["state"] == "done":
        raise ToolException("完成项保留，需要变更请新增步骤")
    if action == "replan":
        if (
            len(plan["revisions"]) >= 3
            or not goal.strip()
            or not accept.strip()
            or any(i < 1 or i >= index for i in parents)
        ):
            raise ToolException(
                "最多重规划三次，请补全方案和验收条件，仅可引用前序步骤。超限请请求人工介入"
            )
        if (goal, accept, sorted(set(parents))) == (item["goal"], item["accept"], item["parents"]):
            raise ToolException("重复方案，请改变策略或请求人工帮助")
        plan["revisions"].append(dict(previous=item.copy(), reason=evidence))
        item.update(
            goal=goal, accept=accept, parents=sorted(set(parents)), state="open", evidence=""
        )
    elif action == "block":
        item.update(state="blocked", evidence=evidence)
    elif (
        action == "complete"
        and item["state"] == "open"
        and all(rows[i - 1]["state"] == "done" for i in item["parents"])
    ):
        item.update(state="done", evidence=evidence)
    else:
        raise ToolException("未知动作或存在阻塞，请先检查依赖")


@tool
async def plan_tasks(
    action: str = "show",
    index: int = 0,
    goal: str = "",
    accept: str = "",
    parents: list[int] | None = None,
    evidence: str = "",
) -> str:
    """复杂任务先 add 步骤，goal 目标、accept 验收条件、parents 依赖编号。show 查看。complete 附 evidence，block 标记阻塞，replan 携替代方案和证据调整，最多三次。不执行动作或授予权限。"""
    turn = current_turn.get()
    if (
        not turn
        or turn.review
        or max(map(len, (goal, accept, evidence))) > 400
        or len(parents or []) > 16
    ):
        raise ToolException("计划不可用或字段超过限制")
    plan = turn.work_plan
    change(
        plan,
        action,
        index,
        redact_secrets(goal),
        redact_secrets(accept),
        parents or [],
        redact_secrets(evidence),
    )
    done = {s["id"] for s in plan["steps"] if s["state"] == "done"}
    ready = [
        s["id"] for s in plan["steps"] if s["state"] == "open" and done.issuperset(s["parents"])
    ]
    return json.dumps(
        dict(ready=ready, replans=len(plan["revisions"]), steps=plan["steps"]), ensure_ascii=False
    )


def apply(ctx):
    ctx.tools.register(plan_tasks)


plugin = dict(name="preset/task_planner", apply=apply, inject=["tools"])
