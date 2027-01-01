"""项目内受控任务图。只派发普通任务，不解释命令，不继承旧授权。"""

import asyncio
import json
import logging
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import root_of

logger = logging.getLogger(__name__)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=1500)
    after: list[int] = Field(default_factory=list, max_length=12)
    when: Literal["success", "failure", "always"] = "success"
    approval: bool = False
    retries: int = Field(default=0, ge=0, le=2)
    route: Literal["auto", "main", "fast", "deep"] = "auto"


class Recipe(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    steps: list[Step] = Field(min_length=1, max_length=12)
    delay_minutes: int = Field(default=0, ge=0, le=1440)
    watch: str = Field(default="", max_length=256)
    minutes: int = Field(default=30, ge=1, le=1440)
    repeat: int = Field(default=1, ge=1, le=5)
    max_cost: float = Field(default=0, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_graph(self):
        for i, s in enumerate(self.steps):
            if any(n < 1 or n > i for n in s.after) or (s.when == "failure" and not s.after):
                raise ValueError("依赖只能引用前序步骤")
        if sum(1 + s.retries for s in self.steps) * self.repeat > 30:
            raise ValueError("任务总数超过限制")
        return self


def ready(step, states):
    parents = [states[n - 1] for n in step.after]
    if any(p not in ("done", "failed", "skipped") for p in parents):
        return "waiting"
    if (
        step.when == "always"
        or (step.when == "failure" and "failed" in parents)
        or (step.when == "success" and all(p == "done" for p in parents))
    ):
        return "ready"
    return "skipped"


class Workflows:
    def portable(self, spec):
        return Recipe.model_validate(spec).model_dump()

    def __init__(self):
        self.live = {}
        self.lock = asyncio.Lock()
        self.initialized = None
        self.next_check = 0

    async def setup(self, c):
        if self.initialized is c:
            return
        await c.db.executescript("""
        CREATE TABLE IF NOT EXISTS recipes(id TEXT PRIMARY KEY,root TEXT,body TEXT);
        CREATE INDEX IF NOT EXISTS recipe_root ON recipes(root);
        CREATE TEMP VIEW IF NOT EXISTS recipe_dispatch(id,owner,root,goal,route,stamp,cap,body)
          AS SELECT NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL WHERE 0;
        CREATE TEMP TRIGGER IF NOT EXISTS dispatch_once INSTEAD OF INSERT ON recipe_dispatch BEGIN
          UPDATE recipes SET body=new.body WHERE id=new.owner AND root=new.root;
          SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'missing recipe') END;
          INSERT INTO workflow_jobs VALUES(new.id,new.owner,new.cap);
          INSERT INTO jobs VALUES(new.id,new.root,new.goal,new.stamp,'queued',new.route,new.stamp);
        END;
        """)
        self.initialized = c

    async def save(self, c, r):
        await c.db.execute(
            "INSERT OR REPLACE INTO recipes VALUES(?,?,?)",
            (r["id"], r["root"], json.dumps(r, ensure_ascii=False)),
        )
        c.notify()

    async def list(self, c, root):
        async with self.lock:
            await self.setup(c)
            rows = await c.rows(
                "SELECT body FROM recipes WHERE root=? ORDER BY rowid DESC LIMIT 50", root
            )
            data = []
            for row in rows:
                r = json.loads(row["body"])
                r["active"] = r["id"] in self.live and self.live[r["id"]] > time()
                r.pop("stamp", None)
                data.append(r)
            return data

    async def action(self, c, root, key, action, body):
        async with self.lock:
            await self.setup(c)
            if action == "start":
                try:
                    spec = Recipe.model_validate(body)
                except ValidationError as exc:
                    raise InvalidInput("请核对工作流格式、前序编号和总次数") from exc
                key = uuid4().hex
                stamp = await c.fingerprint(root, spec.watch) if spec.watch else ""
                if spec.watch and not stamp:
                    raise InvalidInput("需要可验证的项目内监听文件")
                r = dict(
                    id=key,
                    root=root,
                    spec=spec.model_dump(),
                    due=time() + spec.delay_minutes * 60,
                    stamp=stamp,
                    iteration=1,
                    report=[],
                    states=["waiting"] * len(spec.steps),
                    phase="waiting",
                )
            else:
                rows = await c.rows("SELECT body FROM recipes WHERE id=? AND root=?", key, root)
                if not rows:
                    raise InvalidInput("工作流不存在")
                r = json.loads(rows[0]["body"])
                spec = Recipe.model_validate(r["spec"])
                if r["phase"] in ("done", "failed", "cancelled"):
                    raise InvalidInput("工作流已结束")
                if action in ("pause", "cancel"):
                    self.live.pop(key, None)
                    if action == "cancel":
                        r["phase"] = "cancelled"
                        await c.db.execute(
                            "UPDATE jobs SET status='cancelled' WHERE status IN ('queued','held') AND id IN (SELECT job FROM workflow_jobs WHERE owner=?)",
                            (key,),
                        )
                    await self.save(c, r)
                    return key
                if action == "approve":
                    if (
                        r["phase"] != "approval"
                        or body.get("index") != r["index"]
                        or body.get("iteration") != r["iteration"]
                    ):
                        raise InvalidInput("请核对当前审批步骤")
                    r["states"][r["index"] - 1] = "approved"
                    r["phase"] = "waiting"
                elif action == "retry":
                    if r["phase"] != "retry" or body.get("job") != r["report"][-1]["job"]:
                        raise InvalidInput("请核对失败任务")
                    r["states"][r["index"] - 1] = "approved"
                    r["phase"] = "waiting"
                elif action != "resume" or r["phase"] in ("approval", "retry"):
                    raise InvalidInput("请确认当前步骤")
            await self.save(c, r)
            self.live[key] = max(time(), r["due"]) + spec.minutes * 60
            c.wake.set()
            return key

    def authorized(self):
        return [key for key, end in self.live.items() if end > time()]

    async def tick(self, c):
        if not self.live or time() < self.next_check:
            return
        self.next_check = time() + 1
        async with self.lock:
            for key, end in list(self.live.items()):
                try:
                    if time() >= end:
                        self.live.pop(key, None)
                        c.notify()
                        continue
                    rows = await c.rows("SELECT body FROM recipes WHERE id=?", key)
                    await self.advance(c, json.loads(rows[0]["body"]), end)
                except Exception:
                    self.live.pop(key, None)
                    logger.exception("工作流暂停，请核对任务")
                    c.notify()

    async def advance(self, c, r, end):
        key = r["id"]
        root = r["root"]
        if time() < r["due"]:
            return
        if root_of(root) != root:
            raise InvalidInput("工作区已变化")
        spec = Recipe.model_validate(r["spec"])
        if r["stamp"]:
            now = await c.fingerprint(root, spec.watch)
            if not now:
                raise InvalidInput("无法核验监听文件")
            if now == r["stamp"]:
                return
            r["stamp"] = ""
            await self.save(c, r)
        states = r["states"]
        for i, step in enumerate(spec.steps):
            if states[i] == "running":
                record = r["report"][-1]
                rows = await c.rows(
                    "SELECT status FROM jobs WHERE id=? AND root=?", record["job"], root
                )
                if not rows:
                    raise InvalidInput("需核对派发记录")
                status = rows[0]["status"]
                if status in ("held", "queued", "paused", "running", "pending"):
                    return
                record["status"] = status
                attempts = sum(
                    x["index"] == i + 1 and x["iteration"] == r["iteration"] for x in r["report"]
                )
                states[i] = "done" if status == "done" else "failed"
                if status in ("cancelled", "interrupted", "timeout", "limited"):
                    self.live.pop(key, None)
                    r["phase"] = "failed"
                    return await self.save(c, r)
                if status != "done" and attempts <= step.retries:
                    r["phase"] = "retry"
                    self.live.pop(key, None)
                    return await self.save(c, r)
                await self.save(c, r)
            if states[i] not in ("waiting", "approved"):
                continue
            decision = ready(step, states)
            if decision == "skipped":
                states[i] = "skipped"
                continue
            if decision != "ready":
                return
            r["index"] = i + 1
            if step.approval and states[i] != "approved":
                r["phase"] = "approval"
                self.live.pop(key, None)
                return await self.save(c, r)
            if time() >= end or c.services("workflows") is not self:
                return
            job = uuid4().hex
            states[i] = "running"
            r["phase"] = "running"
            r["report"].append(
                dict(index=i + 1, iteration=r["iteration"], job=job, status="queued")
            )
            # 同一条语句提交派发记录、预算归属和任务，失败时整体回滚。
            await c.db.execute(
                "INSERT INTO recipe_dispatch VALUES(?,?,?,?,?,?,?,?)",
                (
                    job,
                    key,
                    root,
                    step.goal,
                    step.route,
                    time(),
                    spec.max_cost,
                    json.dumps(r, ensure_ascii=False),
                ),
            )
            c.notify()
            c.wake.set()
            return
        if "failed" in states:
            r["phase"] = "failed"
        elif r["iteration"] < spec.repeat:
            r.update(
                iteration=r["iteration"] + 1, states=["waiting"] * len(states), phase="waiting"
            )
            return await self.save(c, r)
        else:
            r["phase"] = "done"
        self.live.pop(key, None)
        await self.save(c, r)


def apply(ctx):
    service = Workflows()
    ctx.provide("workflows", service)
    ctx.cleanup(service.live.clear, "workflows:permissions")


plugin = dict(name="preset/workflows", apply=apply)
