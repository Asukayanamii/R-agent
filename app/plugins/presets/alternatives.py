"""在同一基线上比较候选。评分只表达验证进度，不替代业务判断。"""

import asyncio
from uuid import uuid4

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.development import command


class Alternatives:
    async def create(self, dev, root, goals, contract):
        if not contract.strip() or not 2 <= len(goals) <= 4:
            raise InvalidInput("请提供共同目标与验收条件，以及 2 至 4 个方案")
        team = uuid4().hex
        async with dev.roots.setdefault(root, asyncio.Lock()):
            start = await command(root, "rev-parse", "HEAD")
            items = []
            for index, goal in enumerate(goals, 1):
                plan = dict(
                    team=team,
                    index=index,
                    upstream=[],
                    depends=[],
                    alternative=start,
                    contract=contract,
                )
                items.append(await dev.create(root, goal, local=True, plan=plan))
            return items

    def compare(self, flows):
        groups = {}
        for f in flows:
            p = f.get("plan") or {}
            if not p.get("alternative"):
                continue
            score = (
                3
                if f["phase"] in ("committed", "merged")
                or (f.get("verdict") == "PASS" and f.get("status") == "done")
                else 2
                if f["phase"] == "review"
                else 1
                if f["phase"] == "develop" and f.get("status") == "done"
                else 0
            )
            groups.setdefault(p["team"], []).append((f, score))
        for items in groups.values():
            for f, score in items:
                f["comparison"] = dict(score=score, best=max(s for _, s in items), count=len(items))


def apply(ctx):
    ctx.provide("alternatives", Alternatives())


plugin = dict(name="preset/alternatives", apply=apply)
