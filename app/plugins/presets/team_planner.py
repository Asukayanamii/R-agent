"""按先后依赖延迟创建工作树，预报并行路径冲突。"""

import asyncio
import json
from pathlib import PurePosixPath
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.agent.compaction.policy import rough_tokens
from app.agent.policy import BudgetDenied, guard, metered
from app.agent.turn import Turn
from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.development import command


def prepare(count, depends, scopes):
    if (depends and len(depends) != count) or (scopes and len(scopes) != count):
        raise InvalidInput("依赖和路径应逐行对应目标")
    parents = depends or [[] for _ in range(count)]
    paths = scopes or [[] for _ in range(count)]
    ancestors = []
    for i, items in enumerate(parents):
        if len(items) > i or any(j < 1 or j > i for j in items):
            raise InvalidInput("只能依赖前面目标的序号，从 1 开始")
        ancestors.append(set(items).union(*(ancestors[j - 1] for j in items)))
    normalized = []
    for group in paths:
        if len(group) > 20 or any(not p.strip() or len(p) > 240 for p in group):
            raise InvalidInput("每个目标最多填写 20 个路径，每个不超过 240 字符")
        if any(any(c in p for c in ",|\n\r") for p in group):
            raise InvalidInput("路径不能含分隔符")
        row = [PurePosixPath(p.strip().replace("\\", "/").casefold()) for p in group]
        if any(".." in p.parts or p.is_absolute() or ":" in str(p) for p in row):
            raise InvalidInput("请使用工作区内的相对路径")
        normalized.append(row)
    overlaps = [set() for _ in range(count)]
    for i, row in enumerate(normalized):
        for j in range(i):
            if j + 1 not in ancestors[i] and any(
                a.is_relative_to(b) or b.is_relative_to(a) for a in row for b in normalized[j]
            ):
                overlaps[i].add(j + 1)
                overlaps[j].add(i + 1)
    # 从最近的冲突任务开始补边，保留手动依赖，不再重复添加已间接覆盖的目标。
    scheduled = []
    covered = []
    for i, items in enumerate(parents):
        direct = set(items)
        prior = direct.union(*(covered[n - 1] for n in direct))
        for n in sorted(overlaps[i], reverse=True):
            if n <= i and n not in prior:
                direct.add(n)
                prior.add(n)
                prior.update(covered[n - 1])
        scheduled.append(sorted(direct))
        covered.append(prior)
    return scheduled, paths, overlaps


ROLES = {
    "planner": "梳理接口和可验证的交付条件，输出计划文档",
    "researcher": "收集代码证据并形成可核对的调查记录",
    "developer": "实现目标并补充回归测试",
    "tester": "优先补齐测试与边界样例",
    "reviewer": "检查上游差异，提交可复现的审查证据",
    "integrator": "核对依赖兼容性并执行集成测试",
}


def assignment(role):
    if role not in ROLES:
        raise InvalidInput("未知协作角色")
    return dict(role=role, responsibility=ROLES[role])


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: str = Field(min_length=1, max_length=40)
    goal: str = Field(min_length=1, max_length=400)
    depends: list[int] = Field(max_length=3)
    paths: list[str] = Field(max_length=8)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[Assignment] = Field(min_length=1, max_length=4)
    contract: str = Field(min_length=1, max_length=1200)

    def preview(self):
        goals = [f"[{t.role}] {t.goal}" for t in self.tasks]
        if len(set(goals)) != len(goals) or any("\n" in x or "\r" in x for x in goals):
            raise InvalidInput("目标重复或含换行")
        deps, paths, _ = prepare(
            len(goals), [t.depends for t in self.tasks], [t.paths for t in self.tasks]
        )
        return dict(goals=goals, depends=deps, scopes=paths, contract=self.contract)


class Planner:
    async def suggest(self, model, budget, root, goal):
        request = [
            (
                "system",
                '你只制定本地代码协作计划，不执行。只输出 JSON 对象，示例 {"tasks":[{"role":"实现","goal":"单行目标","depends":[],"paths":["src"]},{"role":"测试","goal":"单行目标","depends":[1],"paths":["tests"]}],"contract":"共享接口及验收条件"}。1 至 4 个目标，依赖编号从 1 开始且只能引用前项。路径用相对路径，不含逗号和竖线。',
            ),
            ("human", goal),
        ]
        turn = Turn(uuid4().hex, workspace=root)
        turn.budget = budget
        size = rough_tokens(str(request))
        reason = guard(turn, model, size)
        if reason:
            raise InvalidInput(reason)
        try:
            async with asyncio.timeout(75):
                answer = await metered(
                    turn, model, size, "planning", lambda: model.ainvoke(request)
                )
            if answer.response_metadata.get("finish_reason") != "stop":
                raise InvalidInput("规划未正常完成")
            return Plan.model_validate_json(answer.content).preview()
        except BudgetDenied as exc:
            raise InvalidInput(str(exc)) from exc
        except (ValueError, TimeoutError) as exc:
            raise InvalidInput("模型未生成有效计划，请检查目标或手动拆分") from exc

    async def create(self, dev, root, goals, depends, scopes, contract, roles=None):
        parents, paths, overlaps = prepare(len(goals), depends, scopes)
        if roles and len(roles) != len(goals):
            raise InvalidInput("角色数量应对应每个目标")
        assigned = [assignment(role) for role in (roles or ["developer"] * len(goals))]
        team = uuid4().hex
        result = []
        for i, goal in enumerate(goals):
            plan = dict(
                **assigned[i],
                team=team,
                index=i + 1,
                depends=[result[n - 1]["id"] for n in parents[i]],
                upstream=parents[i],
                scope=paths[i],
                contract=contract,
                overlaps=sorted(overlaps[i]),
            )
            result.append(await dev.create(root, goal, local=True, plan=plan))
        return result

    async def reassign(self, dev, key, role, expected):
        async with dev.locks.setdefault(key, asyncio.Lock()):
            rows = await dev.center.rows("SELECT payload FROM flows WHERE id=?", key)
            f = json.loads(rows[0]["payload"]) if rows else {}
            driver = dev.center.services("flow_driver")
            if (
                f.get("phase") != "waiting"
                or f.get("repo")
                or f.get("plan", {}).get("role") != expected
                or (driver and driver.state(key)["running"])
            ):
                raise InvalidInput("仅可调整已停止自动推进且仍在等待的目标")
            f["plan"].update(assignment(role))
            return await dev.save(f)

    async def activate(self, dev, f):
        root = f["root"]
        if await command(root, "branch", "--show-current") != f["base"] or await command(
            root, "status", "--porcelain"
        ):
            raise InvalidInput("请回到干净的原目标分支")
        head = await command(root, "rev-parse", "HEAD")
        await command(root, "merge-base", "--is-ancestor", f["start"], head)
        handoff = []
        for key in f["plan"]["depends"]:
            rows = await dev.center.rows(
                "SELECT payload FROM flows WHERE id=? AND root=?", key, root
            )
            parent = json.loads(rows[0]["payload"]) if rows else {}
            if parent.get("phase") != "merged" or parent["base"] != f["base"]:
                raise InvalidInput("上游尚未合并到目标分支")
            await command(root, "merge-base", "--is-ancestor", parent["merged"], head)
            upstream = parent.get("plan", {})
            if f["plan"].get("team") and upstream.get("team") != f["plan"]["team"]:
                raise InvalidInput("上游协作批次已变更")
            handoff.append(
                dict(
                    index=upstream.get("index"), role=upstream.get("role"), commit=parent["merged"]
                )
            )
        f["plan"]["handoff"] = handoff
        f.update(phase="issue", start=head)
        return await dev.develop(f)


def apply(ctx):
    ctx.provide("team_planner", Planner())


plugin = dict(name="preset/team_planner", apply=apply)
