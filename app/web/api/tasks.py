from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import root_of
from app.web.result.result import Result


class Note(BaseModel):
    workspace: str
    id: str = ""
    source: str | None = Field(default=None, max_length=512)
    category: Literal["架构", "约定", "决策", "经验"]
    body: str = Field(min_length=1, max_length=1200)
    enabled: bool = True


class Job(BaseModel):
    workspace: str
    goal: str = Field(min_length=1, max_length=16000)
    due: datetime | None = None
    total: int = Field(1, ge=1, le=30)
    delay: int = Field(60, ge=1, le=10080)
    minutes: int = Field(0, ge=0, le=1440)
    confirm_repeat: bool = False
    route: Literal["auto", "fast", "main", "deep"] = "auto"


class Goal(BaseModel):
    workspace: str
    goal: str = Field(min_length=1, max_length=2000)
    confirm: Literal[True]


class StudioAction(BaseModel):
    workspace: str
    key: str
    action: Literal["trial", "install", "disable", "remove", "save"]
    value: str = Field(default="", max_length=24000)
    confirm: Literal[True]


class Workflow(BaseModel):
    workspace: str
    confirm: Literal[True]
    action: Literal["start", "resume", "approve", "pause", "cancel", "retry"]
    key: str = ""
    body: dict = Field(default_factory=dict)


class Reassign(BaseModel):
    confirm: Literal[True]
    role: str
    expected: str


class Team(BaseModel):
    alternatives: bool = False
    roles: list[str] = Field(default_factory=list, max_length=4)
    workspace: str
    goals: list[str] = Field(min_length=1, max_length=4)
    depends: list[list[int]] = Field(default_factory=list, max_length=4)
    scopes: list[list[str]] = Field(default_factory=list, max_length=4)
    contract: str = Field("", max_length=1200)
    confirm: Literal[True]


class Approval(BaseModel):
    job: str | None = None
    confirm: Literal[True]


def task_routes(get_service):
    from .extensions import routes

    router = APIRouter(prefix="/tasks")
    router.include_router(routes(get_service))

    @router.get("")
    async def overview(
        workspace: str,
        view: Literal["", "jobs", "flows", "notes", "board", "recipes", "studio"] = "",
        thread: str = "",
    ):
        if view == "studio":
            items = await get_service().services("studio").list(root_of(workspace), thread)
            return Result.success(data={"studio": items})
        return Result.success(data=await get_service().center.overview(workspace, view))

    @router.post("/studio")
    async def studio(data: StudioAction):
        result = (
            await get_service()
            .services("studio")
            .action(root_of(data.workspace), data.key, data.action, data.value)
        )
        return Result.success(data=result)

    @router.post("/recipes")
    async def recipe(data: Workflow):
        center = get_service().center
        engine = center.services("workflows")
        if not engine:
            raise InvalidInput("请启用工作流插件")
        return Result.success(
            data=await engine.action(
                center, root_of(data.workspace), data.key, data.action, data.body
            )
        )

    @router.get("/operations")
    async def operations(workspace: str):
        ops = get_service().center.services("operations")
        return Result.success(data=await ops.pending(root_of(workspace)) if ops else [])

    @router.post("/operations/{key}")
    async def reconcile(key: str, workspace: str, done: bool, data: Approval):
        ops = get_service().center.services("operations")
        if not ops:
            raise InvalidInput("未启用操作日志")
        await ops.resolve(root_of(workspace), key, done)
        return Result.success(data=True)

    @router.get("/events")
    async def events():
        return StreamingResponse(
            get_service().center.events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/notes")
    async def remember(data: Note):
        return Result.success(
            data=await get_service().center.remember(
                data.workspace, data.category, data.body, data.enabled, data.id, data.source
            )
        )

    @router.delete("/notes/{key}")
    async def forget(key: str, workspace: str):
        await get_service().center.db.execute(
            "DELETE FROM project_notes WHERE id=? AND root=?", (key, root_of(workspace))
        )
        return Result.success(data=True)

    @router.post("")
    async def enqueue(data: Job):
        if data.total > 1 and not data.confirm_repeat:
            raise InvalidInput("请确认重复执行次数与间隔")
        return Result.success(
            data=await get_service().center.enqueue(
                data.workspace,
                data.goal,
                data.due.timestamp() if data.due else 0,
                data.route,
                total=data.total,
                delay=data.delay,
                minutes=data.minutes,
            )
        )

    @router.post("/flows/plan")
    async def plan(data: Goal):
        center = get_service().center
        planner = center.services("team_planner")
        if not hasattr(planner, "suggest"):
            raise InvalidInput("未启用协作规划")
        return Result.success(
            data=await planner.suggest(
                center.services("model"),
                center.services("budget"),
                root_of(data.workspace),
                data.goal,
            )
        )

    @router.post("/flows/team")
    async def team(data: Team):
        root = root_of(data.workspace)
        goals = [g.strip() for g in data.goals]
        if len(set(goals)) != len(goals) or any(not g or len(g) > 2000 for g in goals):
            raise InvalidInput("每个独立目标不超过 2000 字，不能留空或重复")
        center = get_service().center
        if data.alternatives:
            service = center.services("alternatives")
            if not service or data.roles or data.depends or data.scopes:
                raise InvalidInput("请启用方案比较并独立填写各方案")
            return Result.success(data=await service.create(center.dev, root, goals, data.contract))
        if data.roles or data.depends or data.scopes or data.contract:
            planner = center.services("team_planner")
            if not planner:
                raise InvalidInput("未启用工作树依赖插件")
            return Result.success(
                data=await planner.create(
                    center.dev,
                    root,
                    goals,
                    data.depends,
                    data.scopes,
                    data.contract,
                    **({"roles": data.roles} if data.roles else {}),
                )
            )
        return Result.success(data=[await center.dev.create(root, g, local=True) for g in goals])

    @router.post("/flows/{key}/role")
    async def reassign(key: str, data: Reassign):
        center = get_service().center
        planner = center.services("team_planner")
        if not hasattr(planner, "reassign"):
            raise InvalidInput("角色协作未启用")
        return Result.success(
            data=await planner.reassign(center.dev, key, data.role, data.expected)
        )

    @router.post("/flows/new")
    async def develop(data: Goal):
        return Result.success(
            data=await get_service().center.dev.create(root_of(data.workspace), data.goal)
        )

    @router.post("/flows/{key}/automation")
    async def automate(key: str, data: dict):
        center = get_service().center
        driver = center.services("flow_driver")
        if driver is None:
            raise InvalidInput("自动流程插件未启用")
        return Result.success(data=await driver.configure(center, key, data))

    @router.post("/flows/{key}/{action}")
    async def advance(
        key: str,
        action: Literal["verify", "repair", "publish", "merge", "integrate", "activate", "resume"],
        data: Approval,
    ):
        return Result.success(
            data=await get_service().center.dev.advance(key, action, job=data.job)
        )

    @router.post("/{key}/{action}")
    async def change(key: str, action: Literal["pause", "resume", "cancel"]):
        return Result.success(data=await get_service().center.action(key, action))

    return router
