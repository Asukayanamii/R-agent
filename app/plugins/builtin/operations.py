"""单实例副作用日志。只记录标识与阶段，不记录工具参数或输出。"""

import hashlib
import json
import os
from uuid import uuid4

from langgraph.errors import GraphBubbleUp

from app.common.exceptions import InvalidInput


class Operations:
    def __init__(self, runs):
        self.runs = runs
        self.live = set()

    async def setup(self):
        async with self.runs.lock:
            await self.runs.db.executescript("""
            CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY,root TEXT,token TEXT,kind TEXT,state TEXT,stamp TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE UNIQUE INDEX IF NOT EXISTS effect_once ON effects(token) WHERE state IN ('started','unknown','done');
            CREATE INDEX IF NOT EXISTS effect_root ON effects(root,state);
            UPDATE effects SET state='unknown' WHERE state='started';
            """)

    async def write(self, sql, *args):
        async with self.runs.lock:
            try:
                cursor = await self.runs.db.execute(sql, args)
                await self.runs.db.commit()
                return cursor.rowcount
            except BaseException:
                await self.runs.db.rollback()
                raise

    async def pending(self, root):
        async with self.runs.lock:
            rows = await self.runs.db.execute_fetchall(
                "SELECT id,kind,stamp FROM effects WHERE root=? AND state='unknown' ORDER BY rowid DESC LIMIT 50",
                (os.path.normcase(str(root)),),
            )
        return [dict(id=k, kind=kind, stamp=t) for k, kind, t in rows]

    async def resolve(self, root, key, done):
        if key in self.live or not await self.write(
            "UPDATE effects SET state=? WHERE id=? AND root=? AND state='unknown'",
            "done" if done else "cleared",
            key,
            os.path.normcase(str(root)),
        ):
            raise InvalidInput("操作状态已改变")

    async def execute(self, root, owner, kind, fn):
        root = os.path.normcase(str(root))
        token = hashlib.sha256(json.dumps([root, owner, kind], default=str).encode()).hexdigest()
        key = uuid4().hex
        if not await self.write(
            "INSERT OR IGNORE INTO effects(id,root,token,kind,state) VALUES(?,?,?,?,'started')",
            key,
            root,
            token,
            kind,
        ):
            raise InvalidInput("操作正在执行、已完成或结果不明，请核对记录，禁止重复执行")
        self.live.add(key)
        state = "unknown"
        try:
            result = await fn()
            state = "done"
            return result
        except GraphBubbleUp:
            state = "paused"
            raise
        finally:
            try:
                await self.write("UPDATE effects SET state=? WHERE id=?", state, key)
            finally:
                self.live.discard(key)


async def apply(ctx):
    runs = ctx.get("runs")
    service = Operations(runs)
    await service.setup()
    ctx.provide("operations", service)


plugin = dict(name="builtin/operations", apply=apply, inject=["runs"])
