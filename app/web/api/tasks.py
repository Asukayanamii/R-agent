from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.web.result.result import Result
from app.web.service.task_center import root_of


class Note(BaseModel):
    workspace: str
    id: str = ""
    category: Literal["架构", "约定", "决策", "经验"]
    body: str = Field(min_length=1, max_length=1200)
    enabled: bool = True


class Job(BaseModel):
    workspace: str
    goal: str = Field(min_length=1, max_length=16000)
    due: datetime | None = None
    route: Literal["auto", "fast", "main", "deep"] = "auto"


class Goal(BaseModel):
    workspace: str
    goal: str = Field(min_length=1, max_length=2000)
    confirm: Literal[True]


class Team(BaseModel):
    workspace: str
    goals: list[str] = Field(min_length=1, max_length=4)
    confirm: Literal[True]


class Approval(BaseModel):
    confirm: Literal[True]


def task_routes(get_service):
    router = APIRouter(prefix="/tasks")

    @router.get("")
    async def overview(workspace: str):
        return Result.success(data=await get_service().center.overview(workspace))

    @router.post("/notes")
    async def remember(data: Note):
        return Result.success(
            data=await get_service().center.remember(
                data.workspace, data.category, data.body, data.enabled, data.id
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
        return Result.success(
            data=await get_service().center.enqueue(
                data.workspace, data.goal, data.due.timestamp() if data.due else 0, data.route
            )
        )

    @router.post("/flows/team")
    async def team(data: Team):
        root = root_of(data.workspace)
        goals = [g.strip() for g in data.goals]
        if len(set(goals)) != len(goals) or any(not g or len(g) > 2000 for g in goals):
            from app.common.exceptions import InvalidInput

            raise InvalidInput("每个独立目标不超过 2000 字，不能留空或重复")
        return Result.success(
            data=[await get_service().center.dev.create(root, g, local=True) for g in goals]
        )

    @router.post("/flows/new")
    async def develop(data: Goal):
        return Result.success(
            data=await get_service().center.dev.create(root_of(data.workspace), data.goal)
        )

    @router.post("/flows/{key}/{action}")
    async def advance(
        key: str,
        action: Literal["verify", "repair", "publish", "merge", "integrate"],
        data: Approval,
    ):
        return Result.success(data=await get_service().center.dev.advance(key, action))

    @router.post("/{key}/{action}")
    async def change(key: str, action: Literal["pause", "resume", "cancel"]):
        return Result.success(data=await get_service().center.action(key, action))

    return router
