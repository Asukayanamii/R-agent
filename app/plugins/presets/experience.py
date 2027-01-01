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


def wins(report):
    a, b = report["baseline"], report["candidate"]
    if any(ok and not b["cases"].get(key) for key, ok in a["cases"].items()):
        return False
    return b["passed"] > a["passed"] or (
        b["passed"] == a["passed"]
        and bool(a["tokens"] and b["tokens"] and b["tokens"] < a["tokens"])
    )


class Experience:
    def portable(self, spec):
        steps = spec.get("steps")
        if (
            set(spec) != {"steps"}
            or not isinstance(steps, list)
            or not 2 <= len(steps) <= 8
            or not all(isinstance(x, str) and x in ALLOWED for x in steps)
        ):
            raise InvalidInput("只允许已知的工具顺序")
        return spec

    async def receive(self, c, root, spec):
        await self.setup(c)
        steps = self.portable(spec)["steps"]
        key = signature_of(steps)
        item = dict(
            id=key,
            steps=steps,
            support=0,
            sources=[],
            source="",
            advice="导入的参考步骤，按需选择并遵守审批要求：" + " → ".join(steps),
        )
        result = await c.db.execute(
            "INSERT OR IGNORE INTO learned VALUES(?,?,?,0)",
            (root, key, json.dumps(item, ensure_ascii=False)),
        )
        if not result.rowcount:
            raise InvalidInput("本项目已有该技能")
        return key

    async def duel(self, c, root, key, prior):
        trials = c.services("policy_trials")
        if not trials or prior == key:
            raise InvalidInput("请启用 experiments 并选择不同技能")
        rows = await c.rows("SELECT * FROM learned WHERE root=? AND id IN (?,?)", root, key, prior)
        versions = {
            r["id"]: json.loads(r["body"])["advice"]
            for r in rows
            if bool(r["active"]) == (r["id"] == prior)
        }
        if len(versions) != 2:
            raise InvalidInput("请检查使用中与待选技能")
        report = await trials.run(versions[key], root, c.ledger, baseline=versions[prior])
        report.update(prior=prior, win=wins(report))
        await c.db.execute(
            "INSERT OR REPLACE INTO duels VALUES(?,?,?,?)", (root, key, prior, json.dumps(report))
        )
        return report

    async def swap(self, c, root, key, version, undo):
        rows = await c.rows("SELECT * FROM duels WHERE root=? AND id=?", root, key)
        report = json.loads(rows[0]["body"]) if rows else {}
        if not report.get("win") or version != report["version"]:
            raise InvalidInput("未胜出或结果已失效")
        before, after = report["prior"], key
        if undo:
            before, after = after, before
        cur = await c.db.execute(
            """UPDATE learned SET active=(id=?) WHERE root=? AND id IN (?,?)
            AND (SELECT count(*) FROM learned WHERE root=? AND ((id=? AND active=1) OR (id=? AND active=0)))=2""",
            (after, root, before, after, root, before, after),
        )
        if cur.rowcount != 2:
            raise InvalidInput("技能状态已变化")

    async def setup(self, c):
        await c.db.execute("""CREATE TABLE IF NOT EXISTS learned(
            root TEXT, id TEXT, body TEXT, active INTEGER, PRIMARY KEY(root,id))""")

        await c.db.execute(
            "CREATE TABLE IF NOT EXISTS duels(root TEXT,id TEXT,prior TEXT,body TEXT,PRIMARY KEY(root,id))"
        )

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
        for duel in await c.rows("SELECT * FROM duels WHERE root=?", root):
            if duel["id"] in rows and duel["prior"] in rows:
                rows[duel["id"]]["duel"] = json.loads(duel["body"])
        return list(rows.values())

    async def change(self, c, root, thread, verb, body):
        key = body["id"]
        if verb == "duel":
            return await self.duel(c, root, key, body["prior"])
        if verb in ("promote", "rollback"):
            return await self.swap(c, root, key, body["version"], verb == "rollback")
        if verb == "remove":
            await c.db.execute(
                "DELETE FROM duels WHERE root=? AND (id=? OR prior=?)", (root, key, key)
            )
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
