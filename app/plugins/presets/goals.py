"""跟踪项目新增失败任务，在限定窗口内最多派发一次。"""

import asyncio
from time import time
from uuid import uuid4

from pydantic import Field

from app.common.exceptions import InvalidInput
from app.plugins.tool_spec import Spec


class Goal(Spec):
    goal: str = Field(min_length=2, max_length=800)
    threshold: int = Field(ge=1, le=10)
    minutes: int = Field(ge=1, le=1440)
    cap: float = Field(ge=0, allow_inf_nan=False)


class Goals:
    def __init__(self):
        self.grants = {}
        self.lock = asyncio.Lock()
        self.ready = None

    async def setup(self, c):
        if self.ready is not c:
            await c.db.executescript("""
                CREATE TABLE IF NOT EXISTS objectives(
                    id TEXT PRIMARY KEY,root TEXT,goal TEXT,threshold INTEGER,minutes INTEGER,
                    cap REAL,since REAL,state TEXT,recipe TEXT);
                CREATE INDEX IF NOT EXISTS objectives_root ON objectives(root,state);
                CREATE INDEX IF NOT EXISTS job_events ON jobs(root,status,created);
            """)
            self.ready = c

    async def items(self, c, root, thread):
        await self.setup(c)
        rows = await c.rows(
            """SELECT o.*,(SELECT count(*) FROM jobs WHERE root=o.root
          AND created>=o.since AND status IN ('error','timeout','partial','interrupted')) AS failures
          FROM objectives o WHERE root=? ORDER BY rowid DESC LIMIT 100""",
            root,
        )
        for r in rows:
            r["authorized"] = self.grants.get(r["id"], 0) > time()
        return rows

    async def change(self, c, root, thread, verb, body):
        async with self.lock:
            await self.setup(c)
            if verb == "add":
                spec = Goal.model_validate(body)
                key = uuid4().hex
                await c.db.execute(
                    "INSERT INTO objectives VALUES(?,?,?,?,?,?,?,'watch','')",
                    (key, root, spec.goal, spec.threshold, spec.minutes, spec.cap, time()),
                )
                return key
            key = body["id"]
            rows = await c.rows("SELECT * FROM objectives WHERE id=? AND root=?", key, root)
            if not rows:
                raise InvalidInput("目标不存在")
            r = rows[0]
            if verb == "arm" and r["state"] == "watch" and r["cap"] > 0 and c.services("workflows"):
                self.grants[key] = time() + 60 * r["minutes"]
            elif verb in ("pause", "reset", "remove"):
                self.grants.pop(key, None)
                sql = {
                    "remove": "DELETE FROM objectives WHERE id=?",
                    "pause": "UPDATE objectives SET state='paused' WHERE id=?",
                    "reset": "UPDATE objectives SET state='watch',since=?,recipe='' WHERE id=?",
                }
                await c.db.execute(sql[verb], (time(), key) if verb == "reset" else (key,))
            else:
                raise InvalidInput("自动分析需要监听中、正预算并启用 workflows")

    async def tick(self, c):
        async with self.lock:
            await self.setup(c)
            matches = await c.rows("""SELECT * FROM objectives o WHERE state='watch' AND
              threshold<=(SELECT count(*) FROM jobs WHERE root=o.root AND created>=o.since
              AND status IN ('error','timeout','partial','interrupted')) LIMIT 20""")
            for r in matches:
                key = r["id"]
                end = self.grants.pop(key, 0)
                await c.db.execute("UPDATE objectives SET state='alert' WHERE id=?", (key,))
                c.notify()
                engine = c.services("workflows")
                if engine and time() < end and c.services("goals") is self:
                    counts = await c.rows(
                        """SELECT status,count(*) AS total FROM jobs
                        WHERE root=? AND created>=? AND status IN ('error','timeout','partial','interrupted')
                        GROUP BY status""",
                        r["root"],
                        r["since"],
                    )
                    evidence = ", ".join(f"{x['status']}={x['total']}" for x in counts)
                    if time() >= end or c.services("goals") is not self:
                        continue
                    recipe = await engine.action(
                        c,
                        r["root"],
                        "",
                        "start",
                        dict(
                            name="目标诊断 " + key[:8],
                            minutes=r["minutes"],
                            max_cost=r["cap"],
                            steps=[
                                dict(
                                    goal="围绕目标分析近期失败原因，只提供诊断和下一步建议，不改文件、不执行外部动作。目标为 "
                                    + r["goal"]
                                    + "\n已观测的任务终态统计 "
                                    + evidence
                                    + "。区分假设与证据，不编造原因。"
                                )
                            ],
                        ),
                    )
                    await c.db.execute(
                        "UPDATE objectives SET state='sent',recipe=? WHERE id=?", (recipe, key)
                    )
                    c.notify()


def apply(ctx):
    service = Goals()
    ctx.provide("goals", service)
    ctx.cleanup(service.grants.clear, "goals:permissions")


plugin = dict(name="preset/goals", apply=apply)
