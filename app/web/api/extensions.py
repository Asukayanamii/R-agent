"""仅允许预置插件声明的面板操作，禁止按 URL 反射其他宿主服务。"""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.common.exceptions import InvalidInput
from app.plugins.builtin.tasks.task_center import root_of
from app.web.result.result import Result

PANELS = {"packs", "council", "memory_map", "goals", "experience", "preferences"}


class Action(BaseModel):
    workspace: str
    thread: str = ""
    verb: str = Field(max_length=40)
    body: dict = Field(default_factory=dict)
    confirm: Literal[True]


def routes(get_service):
    router = APIRouter()

    def resolve(name):
        center = get_service().center
        return center, center.services(name) if name in PANELS else None

    @router.get("/extensions/{name}")
    async def read(name: str, workspace: str, thread: str = ""):
        c, plugin = resolve(name)
        rows = await plugin.items(c, root_of(workspace), thread) if plugin else []
        return Result.success(data=dict(lab=rows, available=bool(plugin)))

    @router.post("/extensions/{name}")
    async def change(name: str, data: Action):
        c, plugin = resolve(name)
        if not plugin:
            raise InvalidInput("插件未启用")
        try:
            result = await plugin.change(
                c, root_of(data.workspace), data.thread, data.verb, data.body
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidInput("面板参数无效") from exc
        c.notify()
        return Result.success(data=result)

    return router
