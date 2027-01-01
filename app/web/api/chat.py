from collections.abc import AsyncIterator
from uuid import uuid4
from typing import Literal

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.container import get_protocol, get_service
from app.common.exceptions import InvalidInput
from app.plugins.builtin.protocol.encoding import SSE_MEDIA_TYPE
from app.harness.events import (
    BrowseResponse,
    CompactionInfo,
    HistoryResponse,
    SkillListResponse,
    ThreadListResponse,
    WorkspaceInfo,
    WorkspaceResponse,
)
from app.web.result.result import Result

from app.web.api.tasks import task_routes

router = APIRouter(prefix="/chat", tags=["chat"])
router.include_router(task_routes(get_service))

EVENT_DOC = """
每帧 data 形如 {"type": ..., "data": {...}}。

- thread：会话握手，携带 thread_id，必为第一帧
- text_delta：增量文本，累加即得完整回复
- tool_start / tool_end：工具调用开始与结束，通过 id 配对
- interrupt：需要人工确认，前端渲染确认 UI 后调 POST /chat/resume
- compact：上下文已压缩。消息一条没删，只是"发给模型的那份"从这里开始变短了
- message_end：本条消息结束，携带 message_id 与 usage
- error：出错，code 与 Result 语义一致
- done：流结束，必为最后一帧

未知 type 请静默忽略，以便后端新增事件时旧前端不受影响。
"""

STREAM_DOC = f"""
发起一轮对话。{EVENT_DOC}
"""

RESUME_DOC = f"""
带着用户的选择，从上次中断处继续执行。

`thread_id` 与 value 均无待确认操作时返回 error 事件。{EVENT_DOC}
"""


class ChatRequest(BaseModel):
    route: Literal["auto", "main", "fast", "deep"] = "auto"
    message: str = Field(..., min_length=1, description="用户输入")
    thread_id: str | None = Field(
        None, description="会话 ID，不传则新建并通过首帧 thread 事件返回"
    )


class RunRequest(BaseModel):
    thread_id: str
    run_id: str


class FileDecision(RunRequest):
    path: str | None = None
    action: Literal['accept', 'undo', 'undo_task', 'pin', 'unpin']


class BranchRequest(RunRequest):
    worktree: bool = False


class GuidanceRequest(BaseModel):
    thread_id: str
    enable: bool
    restore: bool = False
    version: str = Field(default="", max_length=12)
    expected: str | None = None


@router.get('/runs')
async def timeline(thread_id: str, brief: bool = False, selected: str = ""):
    data = await get_service().timeline(thread_id)
    if brief and data["runs"]:
        runs = data["runs"]
        keep = next((r for r in runs if r["id"] == selected), runs[0])
        data["runs"] = [r if r is keep else {k:r[k] for k in ("id","at","status","duration_ms")} for r in runs]
    return Result.success(data=data)


@router.get("/runs/shards")
async def shards(thread_id: str, query: str = Query("", max_length=256),
                 offset: int = Query(0, ge=0, le=2**31), ref: str = ""):
    store = get_service().runs
    if ref:
        return Result.success(data=await store.read_shard(thread_id, ref, offset))
    rows = await store.list_shards(thread_id, query, offset)
    if shared := get_service().services("shared_memory"):
        topics = await shared.topics(thread_id)
        for row in rows:
            row["shared_topic"] = topics.get(row["ref"], "")
    return Result.success(data=rows)


class ShareRequest(BaseModel):
    thread_id: str
    ref: str = Field(min_length=1, max_length=64)
    topic: str = Field(max_length=80)
    confirm: Literal[True]


@router.post("/runs/share")
async def share(payload: ShareRequest):
    service = get_service()
    shared = service.services("shared_memory")
    if not shared:
        raise InvalidInput("共享记忆未启用")
    await shared.change(payload.thread_id, payload.ref, payload.topic)
    return Result.success(data=True)


@router.get('/runs/detail')
async def run_detail(thread_id: str, run_id: str):
    return Result.success(data=await get_service().runs.detail(thread_id, run_id))


@router.get('/runs/storage')
async def storage(thread_id: str):
    return Result.success(data=await get_service().runs.storage(thread_id))


@router.delete('/runs/storage')
async def clear_storage(thread_id: str):
    return Result.success(data=await get_service().runs.storage(thread_id,clear=True))


@router.get('/runs/archive')
async def archive(thread_id: str):
    handle=await get_service().runs.archive(thread_id)
    def chunks():
        with handle:
            while block := handle.read(65536):
                yield block
    return StreamingResponse(chunks(),media_type="application/zip",headers={
        "Content-Disposition": "attachment; filename=snapshots.zip", "Cache-Control":"no-store"})


@router.get('/runs/diff')
async def changes(thread_id: str, run_id: str):
    return Result.success(data=await get_service().runs.diff(thread_id, run_id))


@router.post('/runs/files')
async def decide(payload: FileDecision):
    return Result.success(data=await get_service().decide(
        payload.thread_id, payload.run_id, payload.path, payload.action))


@router.get('/runs/replay')
async def replay(thread_id: str, run_id: str, offset: int = 0):
    chat = get_service()
    reader = chat.services("replay")
    if not reader or offset < 0:
        raise InvalidInput("请启用回放插件并核对页码")
    return Result.success(data=await reader.read(chat, thread_id, run_id, offset))


@router.get('/runs/branches')
async def branches(thread_id: str):
    return Result.success(data=await get_service().services("lineage").relatives(thread_id))


@router.post('/runs/branch')
async def branch(payload: BranchRequest):
    return Result.success(data=await get_service().branch(
        payload.thread_id, payload.run_id, payload.worktree))


@router.post('/runs/guidance')
async def guidance(payload: GuidanceRequest):
    return Result.success(data=await get_service().tune(payload.thread_id, payload.enable, payload.restore, payload.expected, payload.version))


class ExportSkillRequest(BaseModel):
    thread_id: str


class TrialRequest(ExportSkillRequest):
    confirm: Literal[True]


@router.post("/runs/trial")
async def trial(payload: TrialRequest):
    return Result.success(data=await get_service().trial(payload.thread_id))


@router.post('/runs/skill')
async def export_skill(payload: ExportSkillRequest):
    return Result.success(data=await get_service().export_skill(payload.thread_id))


class ResumeRequest(BaseModel):
    thread_id: str = Field(..., description="会话 ID，来自 interrupt 所在的同一次会话")
    value: str = Field(..., min_length=1, description="用户对 interrupt 的选择")


class AbandonRequest(BaseModel):
    thread_id: str = Field(..., description="会话 ID")


class WorkspaceRequest(BaseModel):
    thread_id: str = Field(..., description="会话 ID")
    path: str = Field(
        ..., min_length=1, description="工作区目录。绝对路径，或相对应用目录的路径"
    )


class CompactRequest(BaseModel):
    thread_id: str = Field(..., description="会话 ID")


class SkillRequest(BaseModel):
    thread_id: str = Field(..., description="会话 ID")
    name: str = Field(..., min_length=1, description="技能名，取自 GET /chat/skills")
    args: str = Field("", description="可选参数，会以 User: <args> 追加在技能正文之后")


def _sse(thread_id: str, events: AsyncIterator[BaseModel]) -> StreamingResponse:
    """两种入口共用同一套流外壳：先发 thread 握手，再透传数据面事件。

    握手事件的构造与整条流的编码都走**协议服务**（`ctx.protocol`）——
    换一份协议实现，这层一个字不用改；形状类只为 OpenAPI 的返回注解而静态引用。
    """
    protocol = get_protocol()

    async def frames() -> AsyncIterator[BaseModel]:
        yield protocol.thread_event(thread_id)
        async for event in events:
            yield event

    return StreamingResponse(
        protocol.sse_stream(frames()),
        media_type=protocol.media_type,
        headers=protocol.headers,
    )


@router.post(
    "/stream",
    summary="流式对话（SSE）",
    description=STREAM_DOC,
    responses={200: {"content": {SSE_MEDIA_TYPE: {}}, "description": "SSE 事件流"}},
)
async def chat_stream(payload: ChatRequest) -> StreamingResponse:
    thread_id = payload.thread_id or uuid4().hex
    return _sse(
        thread_id,
        get_service().stream(thread_id=thread_id, message=payload.message, route=payload.route),
    )


@router.post(
    "/resume",
    summary="继续被中断的对话（SSE）",
    description=RESUME_DOC,
    responses={200: {"content": {SSE_MEDIA_TYPE: {}}, "description": "SSE 事件流"}},
)
async def chat_resume(payload: ResumeRequest) -> StreamingResponse:
    return _sse(
        payload.thread_id,
        get_service().resume(thread_id=payload.thread_id, value=payload.value),
    )


ABANDON_DOC = """
放弃当前的待确认，让这个会话重新能发消息。

用在"确认卡点过一次、但那次继续失败（网关 400 / 断网）"之后：服务端 interrupt 还挂着，
前端会把之后每条消息都判成"待确认未处理"而只排队（`threadPending`）——看起来整条会话死了，
而报错提示里那句"请放弃这次待确认"原本没有对应的动作。

放弃 = 替用户回答"这轮作罢"：补一条带 error 的回执，会话随即可以继续。返回消化掉的调用数
（0 = 本来就没有待确认）。
"""


@router.post("/abandon", summary="放弃当前的待确认", description=ABANDON_DOC)
async def chat_abandon(payload: AbandonRequest) -> Result[dict]:
    count = await get_service().abandon(payload.thread_id)
    return Result.success(data={'abandoned': count}, message=f'已放弃 {count} 个待确认')


@router.post(
    "/compact",
    summary="主动压缩上下文",
    description=(
        "把会话中段摘要掉，等价 Claude Code 的 `/compact`。\n\n"
        "与自动压缩共用同一套逻辑，区别是**跳过阈值与冷却**——用户点了就是要压。"
        "消息一条不删：变的只是「发给模型的那份」，历史照旧完整。\n\n"
        "没得压（会话还短、中段不足两条，或压完并不更省）时返回失败并说明原因，"
        "而不是静默成功。`COMPACT_ENABLED=0` 只关自动压缩，这个接口照常可用"
        "（与 Pi 的取舍一致）。"
    ),
)
async def chat_compact(payload: CompactRequest) -> Result[CompactionInfo]:
    info = await get_service().compact(payload.thread_id)
    if info is None:
        return Result.fail(
            message="这次没有可压的内容：中段太短（不足两条），或者压完并不比现在更省"
        )
    return Result.success(data=info)


@router.post(
    "/skill",
    summary="调用一个技能（SSE）",
    description=(
        "把技能的 `SKILL.md` 正文作为这一轮的指令发出去（Pi 的 `/skill:<name>` 语义），"
        "可选参数以 `User: <args>` 追加在末尾。\n\n"
        "与 `/chat/stream` 的唯一区别是消息从哪来：正文由服务端按该会话的工作区解析、渲染，"
        "之后走同一条流式管线——**它会进历史**（技能正文必须成为这一轮的指令），"
        "中断、压缩、排队的表现也完全一致。\n\n"
        "技能名不存在或正文读不了时，流里带回一条 error 事件。"
    ),
    responses={200: {"content": {SSE_MEDIA_TYPE: {}}, "description": "SSE 事件流"}},
)
async def chat_skill(payload: SkillRequest) -> StreamingResponse:
    return _sse(
        payload.thread_id,
        get_service().stream_skill(
            thread_id=payload.thread_id, name=payload.name, args=payload.args
        ),
    )


@router.get(
    "/skills",
    summary="列出可用技能",
    description=(
        "列出该工作区能用的技能（只有索引里的元数据，正文由模型按需读取）。\n\n"
        "**不依赖模型**：技能来自磁盘扫描，没配 LLM_API_KEY 也能列——"
        "和会话列表、历史一样，属于「读」的那半边。\n\n"
        "`workspace` 留空用默认工作区（应用所在目录）。"
    ),
)
async def chat_skills(
    workspace: str = Query("", description="按哪个工作区列举；留空用默认工作区"),
) -> Result[SkillListResponse]:
    try:
        data = get_service().skills(workspace)
    except InvalidInput as exc:
        return Result.fail(message=str(exc))
    return Result.success(data=data)


@router.get(
    "/history",
    summary="读取会话历史",
    description="从 checkpointer 读取指定会话的消息，供前端恢复既有对话。会话不存在时返回空列表。",
)
async def chat_history(
    thread_id: str = Query(..., description="会话 ID"),
    limit: int | None = Query(None, ge=1, le=200),
    before: int | None = Query(None, ge=0),
    brief: bool = False,
) -> Result[HistoryResponse]:
    service = get_service()
    if limit and hasattr(service, "history_page"):
        page = await service.history_page(thread_id, limit, before, brief)
        if page is not None:
            return Result.success(data=page)
    view, pending = await service.history_and_pending(thread_id)
    end = len(view.messages) if before is None else min(len(view.messages), before)
    start = max(0, end-limit) if limit else 0
    rows = view.messages[start:end]
    if brief:
        rows = [m.model_copy(update={"content": m.content[:4000], "truncated": len(m.content)>4000, "tool_calls": [
            t.model_copy(update=dict(args={}, result=None, error=None, diff=None))
            for t in m.tool_calls
        ]}) if m.tool_calls or len(m.content)>4000 else m for m in rows]
    return Result.success(
        data=HistoryResponse(
            thread_id=thread_id, start=start, next_before=start or None,
            messages=rows,
            pending=pending,
            compaction=view.compaction,
        )
    )


@router.put(
    "/workspace",
    summary="把会话绑定到工作区",
    description=(
        "工作区是沙箱的信任边界：工具能自由访问工作区内的路径，越界会弹确认卡片。"
        "同一工作区下的所有对话共享同一份沙箱授权。\n\n"
        "**只有用户能改它**——agent 若能改自己的边界，边界就不存在了。"
        "前端只在会话诞生时调用它（新对话先选目录、发第一条消息前绑定），"
        "不会用它把既有会话搬来搬去——归属一旦定下，只有删除会话才会清掉。"
    ),
)
async def chat_set_workspace(payload: WorkspaceRequest) -> Result[WorkspaceResponse]:
    try:
        resolved = await get_service().set_workspace(payload.thread_id, payload.path)
    except InvalidInput as exc:
        return Result.fail(message=str(exc))
    return Result.success(
        data=WorkspaceResponse(thread_id=payload.thread_id, workspace=resolved)
    )


@router.get(
    "/browse",
    summary="列出目录（供挑选工作区）",
    description=(
        "**刻意不受沙箱约束**——沙箱限制的是 agent，不是用户；"
        "用户本来就能在自己机器上任意选目录。\n\n"
        "代价是它成为一个可列举任意目录的接口。本地单用户部署没问题，"
        "若要把 API 暴露出去，必须先加鉴权或去掉它。"
    ),
)
async def chat_browse(
    path: str = Query("", description="要列出的目录；留空则返回用户目录与各盘符"),
) -> Result[BrowseResponse]:
    try:
        data = get_service().browse(path)
    except InvalidInput as exc:
        return Result.fail(message=str(exc))
    return Result.success(data=data)


@router.get(
    "/threads",
    summary="列出既有会话",
    description=(
        "从 checkpointer 推导会话列表，按最近更新倒序。"
        "这是会话列表的唯一来源：localStorage 按 origin 隔离，"
        "而桌面端每次启动端口不同，靠前端自持清单必然丢。\n\n"
        "顺带给出 `default_workspace`：没选过工作区时新会话落在应用所在目录，"
        "它和用户自己挑的工作区是同一类东西，前端不需要为它单开一个分组。"
    ),
)
async def chat_threads(
    limit: int = Query(50, ge=1, le=200, description="最多返回多少条"),
) -> Result[ThreadListResponse]:
    service = get_service()
    threads = await service.threads(limit)
    default = await service.default_workspace()
    return Result.success(
        data=ThreadListResponse(
            threads=threads,
            default_workspace=WorkspaceInfo(path=default.path, name=default.name),
        )
    )


@router.delete(
    "/threads/{thread_id}",
    summary="删除会话",
    description=(
        "删除该会话的检查点与索引行，**不可恢复**。不存在的会话静默通过。\n\n"
        "该会话在沙箱里获得过的授权**不会**跟着删——授权按工作区归属，"
        "同工作区的其他会话还在用。"
    ),
)
async def delete_thread(thread_id: str) -> Result[None]:
    await get_service().delete_thread(thread_id)
    return Result.success(message="已删除")
