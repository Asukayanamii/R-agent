"""按先后依赖延迟创建工作树，预报并行路径冲突。"""

import json
from pathlib import PurePosixPath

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
    return parents, paths, overlaps


class Planner:
    async def create(self, dev, root, goals, depends, scopes, contract):
        parents, paths, overlaps = prepare(len(goals), depends, scopes)
        result = []
        for i, goal in enumerate(goals):
            plan = dict(
                index=i + 1,
                depends=[result[n - 1]["id"] for n in parents[i]],
                upstream=parents[i],
                scope=paths[i],
                contract=contract,
                overlaps=sorted(overlaps[i]),
            )
            result.append(await dev.create(root, goal, local=True, plan=plan))
        return result

    async def activate(self, dev, f):
        root = f["root"]
        if await command(root, "branch", "--show-current") != f["base"] or await command(
            root, "status", "--porcelain"
        ):
            raise InvalidInput("请回到干净的原目标分支")
        head = await command(root, "rev-parse", "HEAD")
        await command(root, "merge-base", "--is-ancestor", f["start"], head)
        for key in f["plan"]["depends"]:
            rows = await dev.center.rows(
                "SELECT payload FROM flows WHERE id=? AND root=?", key, root
            )
            parent = json.loads(rows[0]["payload"]) if rows else {}
            if parent.get("phase") != "merged" or parent["base"] != f["base"]:
                raise InvalidInput("上游尚未合并到目标分支")
            await command(root, "merge-base", "--is-ancestor", parent["merged"], head)
        f.update(phase="issue", start=head)
        return await dev.develop(f)


def apply(ctx):
    ctx.provide("team_planner", Planner())


plugin = dict(name="preset/team_planner", apply=apply)
