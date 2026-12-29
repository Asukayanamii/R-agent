"""显式授权的开发流程驱动。授权仅在内存中有效，停止时不重放外部操作。"""

import asyncio
import json
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.development import authorized, command, origin, remote


class Permission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["review", "publish", "merge", "integrate", "stop"]
    confirm: bool
    root: str
    repo: str
    base: str
    branch: str
    start: str
    job: str | None = None
    upstream: list[str] = Field(default_factory=list, max_length=4)
    attempts: int = Field(default=2, ge=0, le=3)
    minutes: int = Field(default=30, ge=1, le=120)
    files: int = Field(default=20, ge=1, le=100)
    lines: int = Field(default=1500, ge=1, le=10000)


async def load(center, key):
    rows = await center.rows("SELECT payload FROM flows WHERE id=?", key)
    if not rows:
        raise InvalidInput("找不到流程")
    return json.loads(rows[0]["payload"])


async def scope(flow, permit):
    path = flow["path"]
    await command(path, "add", "-A", "--", ".")
    raw = await command(path, "diff", "--cached", "--no-renames", "--numstat", "-z", flow["start"])
    files = raw.rstrip("\0").split("\0")
    total = 0
    for entry in files:
        columns = entry.split("\t", 2)
        if len(columns) != 3 or not all(x.isdecimal() for x in columns[:2]):
            raise InvalidInput("变更为空或含无法核对的文件")
        if columns[2].casefold().startswith((".github/workflows/", ".r-agent/")):
            raise InvalidInput("自动流程不修改工作流或项目授权配置")
        total += int(columns[0]) + int(columns[1])
    if len(files) > permit.files or total > permit.lines:
        raise InvalidInput("变更规模超过本次授权")


class Driver:
    def __init__(self):
        self.active = {}
        self.messages = {}

    def state(self, key):
        return dict(running=key in self.active, detail=self.messages.get(key, ""))

    async def close(self):
        tasks = list(self.active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.active.clear()

    async def configure(self, center, key, body):
        try:
            permit = Permission.model_validate(body)
        except ValidationError as exc:
            raise InvalidInput("请核对自动流程的授权范围和限额") from exc
        flow = await load(center, key)
        if not permit.confirm or any(
            flow.get(k) != getattr(permit, k)
            for k in ("root", "repo", "base", "branch", "start", "job")
        ):
            raise InvalidInput("流程已变化或未明确确认")
        if permit.mode == "stop":
            task = self.active.get(key)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.active.pop(key, None)
            self.messages[key] = "已停止推进，请核对当前任务与远端状态"
        else:
            if flow["phase"] == "waiting":
                expected = flow.get("plan", {}).get("depends", [])
                if (
                    not expected
                    or expected != permit.upstream
                    or flow["repo"]
                    or not center.services("team_planner")
                ):
                    raise InvalidInput("请确认上游依赖并启用协作插件")
            if key in self.active or flow["phase"] not in {
                "develop",
                "failed",
                "review",
                "waiting",
            }:
                raise InvalidInput("该阶段不支持启动自动流程")
            if permit.mode == "integrate":
                if flow["repo"]:
                    raise InvalidInput("本地集成只适用于本地工作树")
            elif permit.mode != "review":
                if not flow["repo"]:
                    raise InvalidInput("本地工作树不能自动发布远程变更")
                authorized()
            self.messages[key] = "已授权，等待当前阶段结束"
            self.active[key] = asyncio.create_task(self.run(center, flow, permit))
        center.notify()
        return self.state(key)

    async def wait_for_parents(self, center, flow, end):
        key = flow["id"]

        async def validate(current):
            if current != flow or center.closed or monotonic() >= end:
                raise InvalidInput("下游任务发生变化或授权已过期")

        while True:
            event = center.changed
            await validate(await load(center, key))
            waiting = []
            for parent_id in flow["plan"]["depends"]:
                parent = await load(center, parent_id)
                if (
                    parent["root"] != flow["root"]
                    or parent["base"] != flow["base"]
                    or parent["repo"]
                ):
                    raise InvalidInput("上游工作区或分支已变化")
                if parent["phase"] != "merged":
                    waiting.append(parent_id)
            if not waiting:
                return await center.dev.advance(key, "activate", validate=validate)
            self.messages[key] = f"等待 {len(waiting)} 个上游任务完成本地集成"
            try:
                await asyncio.wait_for(event.wait(), max(0, min(15, end - monotonic())))
            except TimeoutError:
                pass

    async def run(self, center, flow, permit):
        key = flow["id"]
        end = monotonic() + permit.minutes * 60
        attempts = 0
        try:
            if flow["phase"] == "waiting":
                flow = await self.wait_for_parents(center, flow, end)
                self.messages[key] = "已核验上游，等待下游开发完成"
                center.notify()
            while not center.closed:
                event = center.changed
                if monotonic() >= end:
                    raise InvalidInput("授权期限已过")
                status = await center.dev.status(flow)
                if status in {"queued", "paused", "held", "running", "pending"}:
                    try:
                        await asyncio.wait_for(event.wait(), min(15, end - monotonic()))
                    except TimeoutError:
                        pass
                    continue
                if status != "done":
                    raise InvalidInput("当前任务未正常结束")
                phase = flow["phase"]
                if phase == "develop":
                    action = "verify"
                elif phase == "failed":
                    action = "repair"
                elif phase == "review":
                    rows = await center.rows("SELECT verdict FROM reviews WHERE job=?", flow["job"])
                    if not rows or rows[0]["verdict"] not in ("PASS", "FIX"):
                        raise InvalidInput("审查结果缺失")
                    if rows[0]["verdict"] == "FIX":
                        action = "repair"
                    elif permit.mode == "review":
                        self.messages[key] = "验证和审查已通过，等待人工确认"
                        return
                    else:
                        action = "integrate" if permit.mode == "integrate" else "publish"
                elif phase == "pr" and permit.mode == "merge":
                    action = "merge"
                else:
                    self.messages[key] = "已到达本次授权的终点"
                    return
                if action == "repair":
                    attempts += 1
                    if attempts > permit.attempts:
                        raise InvalidInput("自动修复次数已用完")

                async def validate(current):
                    if flow != current or monotonic() >= end:
                        raise InvalidInput("流程发生变化或授权到期")
                    if action in ("verify", "publish", "integrate"):
                        await scope(current, permit)
                    if action in ("publish", "merge"):
                        if await origin(current["root"]) != permit.repo:
                            raise InvalidInput("项目远端已变更")
                        base = await remote(
                            current["root"], permit.repo, "git/ref/heads/" + permit.base
                        )
                        if base["object"]["sha"] != permit.start:
                            raise InvalidInput("目标分支已前移，请重新核验")
                    if monotonic() >= end:
                        raise InvalidInput("授权期限已过")

                self.messages[key] = f"正在执行 {action} · 修复 {attempts}/{permit.attempts}"
                center.notify()

                async def check_deadline():
                    if monotonic() >= end or center.closed:
                        raise InvalidInput("授权已失效")

                flow = await center.dev.advance(
                    key, action, validate=validate, guard=check_deadline
                )
                if action == "integrate":
                    self.messages[key] = (
                        "已在本地集成"
                        if flow["phase"] == "merged"
                        else "集成验证未通过，请人工核对"
                    )
                    return
        except asyncio.CancelledError:
            raise
        except InvalidInput as exc:
            self.messages[key] = "已停止 · " + str(exc)[:200]
        except Exception as exc:
            self.messages[key] = f"已停止，请核对状态（{type(exc).__name__}）"
        finally:
            self.active.pop(key, None)
            center.notify()


def apply(ctx):
    driver = Driver()
    ctx.provide("flow_driver", driver)
    ctx.cleanup(driver.close, "automation.stop")


plugin = dict(name="preset/automation", apply=apply)
