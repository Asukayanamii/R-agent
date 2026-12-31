"""单实例预算台账。先持久化预留，得到用量后按用户报价结算。"""

import asyncio
import json
import math
import os
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.agent.policy import BudgetDenied, ceiling, model_id, quote
from app.agent.usage import cache_read_tokens

_active = ContextVar("reservation", default=None)


def limits(stage):
    try:
        values = json.loads(os.getenv("AGENT_PROJECT_BUDGETS", "{}"))
        if set(values) - {"day", "month", "flow", "stages"}:
            raise ValueError
        rates = dict(
            day=values.get("day", 0),
            month=values.get("month", 0),
            flow=values.get("flow", 0),
            stage=values.get("stages", {}).get(stage, 0),
            task=ceiling(),
        )
        result = {key: float(n) for key, n in rates.items()}
        if all(math.isfinite(n) and n >= 0 for n in result.values()):
            return result
    except (ValueError, TypeError, OverflowError, AttributeError):
        pass
    raise BudgetDenied("预算配置无效，已暂停调用。")


class Ledger:
    def __init__(self, center):
        self.center = center
        self.lock = asyncio.Lock()

    async def setup(self):
        await self.center.db.executescript("""
        CREATE TABLE IF NOT EXISTS workflow_jobs(job TEXT PRIMARY KEY,owner TEXT,cap REAL);
        CREATE TABLE IF NOT EXISTS charges(
            id TEXT PRIMARY KEY,root TEXT,flow TEXT,task TEXT,day TEXT,stage TEXT,
            model TEXT,amount REAL,state TEXT,tokens INTEGER);
        CREATE INDEX IF NOT EXISTS charges_root_day ON charges(root,day);
        CREATE INDEX IF NOT EXISTS charges_flow ON charges(flow,stage);
        CREATE INDEX IF NOT EXISTS charges_task ON charges(task);
        CREATE INDEX IF NOT EXISTS flows_job ON flows(json_extract(payload,'$.job'));
        CREATE INDEX IF NOT EXISTS flows_worktree ON flows(json_extract(payload,'$.path'));
        """)

    async def scope(self, turn):
        root = os.path.normcase(str(Path(turn.workspace or ".").resolve()))
        rows = await self.center.rows(
            """SELECT coalesce(json_extract(payload,'$.plan.team'),id) AS id,root FROM flows
            WHERE json_extract(payload,'$.path')=? OR json_extract(payload,'$.job')=?
            LIMIT 1""",
            root,
            turn.thread_id,
        )
        return (rows[0]["root"], rows[0]["id"]) if rows else (root, turn.task_id)

    async def reserve(self, turn, model, size, stage, output):
        ceiling_by = limits(stage)
        amount = quote(model, size, output)
        day = datetime.now(timezone.utc).date().isoformat()
        root, flow = await self.scope(turn)
        workflow = await self.center.rows(
            "SELECT owner,cap FROM workflow_jobs WHERE job=?", turn.thread_id
        )
        if workflow:
            flow = workflow[0]["owner"]
            if workflow[0]["cap"]:
                ceiling_by["flow"] = min(
                    x for x in (workflow[0]["cap"], ceiling_by["flow"]) if x > 0
                )
        groups = {
            "day": ("root=? AND day=?", (root, day)),
            "month": ("root=? AND day>=? AND day<?", (root, day[:7], day[:7] + "~")),
            "flow": ("flow=?", (flow,)),
            "stage": ("flow=? AND stage=?", (flow, stage)),
            "task": ("task=?", (turn.task_id,)),
        }
        async with self.lock:
            for key, limit in ceiling_by.items():
                if not limit:
                    continue
                where, args = groups[key]
                row = (
                    await self.center.rows(
                        "SELECT sum(amount) AS spent,count(*)-count(amount) AS unknown FROM charges WHERE "
                        + where,
                        *args,
                    )
                )[0]
                if amount is None or row["unknown"]:
                    raise BudgetDenied("项目预算缺少报价或历史用量，已暂停调用。")
                if (row["spent"] or 0) + amount > limit:
                    raise BudgetDenied(f"预计超出 {key} 预算，已暂停调用。")
            ticket = uuid4().hex
            await self.center.db.execute(
                "INSERT INTO charges VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    ticket,
                    root,
                    flow,
                    turn.task_id,
                    day,
                    stage,
                    model_id(model),
                    amount,
                    "reserved",
                    0,
                ),
            )
            return ticket

    async def settle(self, ticket, model, response):
        meta = getattr(response, "usage_metadata", None) or {}
        inp, out = meta.get("input_tokens", 0), meta.get("output_tokens", 0)
        amount = (
            quote(model, inp, out, min(inp, cache_read_tokens(response))) if inp or out else None
        )
        await self.center.db.execute(
            "UPDATE charges SET state=?,amount=coalesce(?,amount),tokens=? WHERE id=?",
            ("settled" if amount is not None else "estimated", amount, inp + out, ticket),
        )

    async def call(self, turn, model, size, stage, output, invoke):
        args = (turn, model, size, stage, output)
        reservation = [await self.reserve(*args), args]
        token = _active.set(reservation)
        response = None
        try:
            response = await invoke()
            return response
        finally:
            _active.reset(token)
            await self.settle(reservation[0], model, response)

    async def retry(self):
        active = _active.get()
        if active:
            next_ticket = await self.reserve(*active[1])
            await self.settle(active[0], active[1][1], None)
            active[0] = next_ticket

    async def report(self, root):
        day = datetime.now(timezone.utc).date().isoformat()
        return await self.center.rows(
            """SELECT stage,count(*) AS calls,sum(tokens) AS tokens,
            sum(amount) AS month,sum(CASE WHEN day=? THEN amount ELSE 0 END) AS today,
            sum(state!='settled') AS uncertain FROM charges WHERE root=? AND day>=? AND day<?
            GROUP BY stage ORDER BY stage""",
            day,
            root,
            day[:7],
            day[:7] + "~",
        )
