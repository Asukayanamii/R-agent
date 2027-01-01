"""只从工具名称抽取可解释的操作顺序，不复制参数或输出。"""

import json
import os
from collections import defaultdict

from app.agent.turn import signature_of
from app.common.exceptions import InvalidInput

ALLOWED = set(
    "ls find grep read read_many edit edit_many write apply_patch git_inspect verify_changes project_map get_symbol related_tests impact_chain regression_check".split()
)


def discover(records):
    groups = defaultdict(list)
    seen = set()
    for r in records:
        task = r.get("task_id")
        if not task or task in seen:
            continue
        seen.add(task)
        if (
            r["status"] != "done"
            or r.get("guidance")
            or any(f["decision"] == "undo" for f in r.get("files", []))
        ):
            continue
        steps = []
        for span in r["spans"]:
            if span.get("kind") != "tool":
                continue
            name = span.get("name")
            if not span.get("ok") or name not in ALLOWED:
                break
            if not steps or steps[-1] != name:
                steps.append(name)
        else:
            if 2 <= len(steps) <= 8:
                groups[tuple(steps)].append(r["id"])
    return [
        dict(
            id=signature_of(seq),
            steps=seq,
            sources=ids[:10],
            support=len(ids),
            advice="类似任务可参考以下工具顺序，按需选择并遵守审批要求：" + " → ".join(seq),
        )
        for seq, ids in groups.items()
        if len(ids) >= 3
    ]


class Experience:
    async def setup(self, c):
        await c.db.execute("""CREATE TABLE IF NOT EXISTS learned(
            root TEXT, id TEXT, body TEXT, active INTEGER, PRIMARY KEY(root,id))""")

    async def items(self, c, root, thread):
        await self.setup(c)
        stored = await c.rows(
            "SELECT * FROM learned WHERE root=? ORDER BY active DESC,rowid DESC", root
        )
        rows = {
            r["id"]: dict(json.loads(r["body"]), active=bool(r["active"]), saved=True)
            for r in stored
        }
        if thread:
            records = await c.service.runs.list(thread)
            for item in discover(
                [
                    r
                    for r in records
                    if r.get("workspace") and os.path.normcase(r["workspace"]) == root
                ]
            ):
                rows.setdefault(item["id"], dict(item, source=thread))
        return list(rows.values())

    async def change(self, c, root, thread, verb, body):
        key = body["id"]
        if verb == "save":
            item = next(
                (
                    x
                    for x in await self.items(c, root, thread)
                    if x["id"] == key and not x.get("saved")
                ),
                None,
            )
            if not item:
                raise InvalidInput("请重新检查来源")
            await c.db.execute(
                "INSERT OR IGNORE INTO learned VALUES(?,?,?,0)",
                (root, key, json.dumps(item, ensure_ascii=False)),
            )
            return
        query = {
            "enable": "UPDATE learned SET active=1",
            "disable": "UPDATE learned SET active=0",
            "remove": "DELETE FROM learned",
        }[verb]
        changed = await c.db.execute(query + " WHERE root=? AND id=?", (root, key))
        if not changed.rowcount:
            raise InvalidInput("先保存技能")

    async def prompt(self, c, root):
        await self.setup(c)
        rows = await c.rows(
            "SELECT body FROM learned WHERE root=? AND active=1 ORDER BY rowid DESC LIMIT 5", root
        )
        return "\n".join(json.loads(r["body"])["advice"] for r in rows)


def apply(ctx):
    ctx.provide("experience", Experience())


plugin = dict(name="preset/experience", apply=apply)
