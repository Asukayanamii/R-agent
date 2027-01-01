"""
Agent 执行器（LangGraph 实现）。

**这个文件只是门面**：把 `AgentRunner` 协议的每个方法接到具体模块上——事件翻译在 `stream`、
历史重建在 `messages`、压缩在 `compaction/`、工具执行在 `tool_calls`。

图不归它所有：结构由 `HarnessRuntime` 从片段合成、按版本管理；每个入口先取一份**租约**
（回合边界：应用 pending 版本），进行中的回合钉在它开始时的那版图上。

上层路由与前端不感知 LangGraph 的存在。
"""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import BaseModel

from app.agent.compaction.policy import CompactionSettings
from app.agent.compaction.runtime import COMPACT_NODE, compact_once
from app.agent.messages import (
    ABANDON_MESSAGE,
    INTERRUPTED_MESSAGE,
    build_history,
    title_of,
    to_interrupt_data,
    unanswered_calls,
)
from app.agent.nodes import RECURSION_LIMIT
from app.agent.turn import current_turn
from app.harness.runtime import HarnessRuntime
from app.common.models.entities import ThreadRecord
from app.harness.events import (
    CompactionInfo,
    ErrorData,
    ErrorEvent,
    HistoryView,
    InterruptData,
)

logger = logging.getLogger(__name__)


class LangGraphRunner:
    """把 LangGraph 事件流翻译成统一事件协议。

    图不归它所有：结构由 `HarnessRuntime` 从片段合成、按版本管理；每个入口先取一份**租约**
    （回合边界：应用 pending 版本），进行中的回合钉在它开始时的那版图上。
    出站接缝 → wire 形状的翻译也**不在这里**——那是协议服务（`ctx.protocol`）的事，
    由装配根注进来；它只负责把翻译流原样递出去。
    """

    def __init__(
        self, runtime: HarnessRuntime, protocol: Any, compaction_settings: Any = None
    ) -> None:
        self.runtime = runtime
        self.protocol = protocol
        self.checkpointer = runtime.checkpointer
        self._snapshots = OrderedDict()
        # 压缩的全部旋钮（由 builtin/compaction 插件的配置提供；不传则引用总体配置）——
        # 手动 /chat/compact 与图内的 compact 节点用同一份设置，口径才不会分叉。
        self.compaction_settings = compaction_settings or CompactionSettings.from_app_config()

    @property
    def summary_model(self) -> Any:
        """摘要模型**现取**（`builtin/model` 插件提供的服务）：手动压缩与图内压缩同一个。"""
        return self.runtime.ctx.get('summary_model')

    @staticmethod
    def _config(thread_id: str, workspace: str | None = None) -> dict:
        configurable: dict = {"thread_id": thread_id}
        if workspace:
            configurable["workspace"] = workspace
        # 图的 superstep 上限：LangGraph 默认 25 步，而一个工具回合要花 3 步
        # （tools → compact → agent），默认值只够 7 个回合。取值理由见 nodes.RECURSION_LIMIT。
        return {"configurable": configurable, "recursion_limit": RECURSION_LIMIT}

    def _remember(self, thread_id, version, snapshot):
        self._snapshots.pop(thread_id, None)
        if not snapshot or snapshot.next or snapshot.interrupts or not snapshot.config:
            return
        key = snapshot.config["configurable"].get("checkpoint_id")
        messages = snapshot.values.get("messages", [])
        if key and sum(len(m.content or "") for m in messages) <= 8_000_000:
            self._snapshots[thread_id] = (version.id, key, snapshot)
            if len(self._snapshots) > 3:
                self._snapshots.popitem(last=False)

    async def _snapshot(self, thread_id, workspace, version):
        cached = self._snapshots.get(thread_id)
        store = self.runtime.ctx.get("runs")
        if cached and version.id == cached[0] and hasattr(store, "latest_checkpoint"):
            if cached[1] == await store.latest_checkpoint(thread_id):
                if self._snapshots.get(thread_id) is cached:
                    self._snapshots.move_to_end(thread_id)
                return cached[2]
        snapshot = await version.graph.aget_state(self._config(thread_id, workspace))
        self._remember(thread_id, version, snapshot)
        return snapshot

    async def history_page(self, thread_id, workspace, limit, before, brief):
        store = self.runtime.ctx.get("runs")
        if not hasattr(store, "history_page"):
            return None
        version = await store.latest_checkpoint(thread_id)
        if not version:
            return None
        page = await store.history_page(thread_id, version, limit, before, brief)
        if page is not None:
            return page
        async with self.runtime.lease(thread_id, scope=workspace) as graph:
            snapshot = await self._snapshot(thread_id, workspace, graph)
        # 中断和待执行节点可以在相同检查点下发生变化。
        if (snapshot.next or snapshot.interrupts or
                (snapshot.config or {}).get("configurable", {}).get("checkpoint_id") != version):
            return None
        view = await asyncio.to_thread(build_history, snapshot.values)
        await store.cache_history(thread_id, version, view)
        return await store.history_page(thread_id, version, limit, before, brief)

    async def history_and_pending(self, thread_id, workspace):
        async with self.runtime.lease(thread_id, scope=workspace) as version:
            snapshot = await self._snapshot(thread_id, workspace, version)
        return build_history(snapshot.values), [to_interrupt_data(i) for i in snapshot.interrupts]

    async def stream(
        self, thread_id: str, message: str, workspace: str | None = None
    ) -> AsyncIterator[BaseModel]:
        inputs = {"messages": [HumanMessage(content=message, id=uuid4().hex)]}
        config = self._config(thread_id, workspace)
        # workspace 同时是**插件作用域**：租约按它取对应那套图（工作区插件库，见 §5.1）
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            turn = current_turn.get()
            if turn and turn.initial and turn.initial[0] is version.graph:
                snapshot = turn.initial[1]
                turn.initial = None
            else:
                snapshot = await version.graph.aget_state(config)
            if turn:
                turn.graph = version.structure_hash
                turn.before = ((snapshot.config or {}).get('configurable') or {}).get('checkpoint_id', '')
            for notice in self._change_notices(version, snapshot.values or {}):
                yield notice
            async for event in self.protocol.translate(
                version.graph,
                thread_id=thread_id,
                config=config,
                inputs=inputs,
            ):
                yield event
            if turn:
                self._remember(thread_id, version, turn.final)

    def _change_notices(self, version: Any, values: dict) -> list[BaseModel]:
        """本轮开始时的"结构/能力变了"提示——相对这个会话上次落下的结构戳（§4.1 / §4.4）。

        新会话没有戳（没有"变了"可言）；旧会话的戳里没有 capabilities 字段，
        会补发一条 toolset_updated，正好把当前能力集告诉前端。
        """
        stamp = values.get("harness") or {}
        if not stamp:
            return []
        notices: list[BaseModel] = []
        if stamp.get("structure_hash") != version.structure_hash:
            notices.append(
                self.protocol.graph_updated_event(
                    version, mermaid=self.runtime.mermaid_of(version)
                )
            )
        if stamp.get("capabilities") != self.runtime.capabilities():
            notices.append(self.protocol.toolset_updated_event(self.runtime.tool_names()))
        return notices

    async def resume(
        self, thread_id: str, value: str, workspace: str | None = None
    ) -> AsyncIterator[BaseModel]:
        config = self._config(thread_id, workspace)
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await version.graph.aget_state(config)
            if turn := current_turn.get():
                turn.graph = version.structure_hash
                turn.before = ((snapshot.config or {}).get("configurable") or {}).get("checkpoint_id", "")
            if not snapshot.interrupts:
                # 图读不出中断有两种情况：真的没有；或者**有，但当前结构重建不出来**——
                # 任务列表按读取图自己的节点表重建（见 runtime.checkpoint_has_interrupt 的
                # 说明），中断所在节点被结构变更摘掉后，任何图都会把它读成"没有"。
                # 去检查点里看真相，把两种"没有"分开报。
                if await self.runtime.checkpoint_has_interrupt(thread_id):
                    yield ErrorEvent(
                        data=ErrorData(
                            message=(
                                "结构已变更：待确认的操作所在节点不在当前运行图里，无法继续。"
                                "请放弃这次待确认后重新提问。"
                            )
                        )
                    )
                    return
                yield ErrorEvent(
                    data=ErrorData(message="该会话没有待确认的操作，无需 resume")
                )
                return
            # 兼容判定：待确认中断所在节点必须在**即将 resume 进去的那版图**里。结构换过以后，
            # 把一个已经不在图里的位置接着跑只会得到含糊的报错——这里停下来把话说明白。
            #
            # 判定必须对着 `version`（租约已经做完作用域规范化并应用了 pending），**不能**拿原始
            # 工作区字符串去查账本：工作区还没有自己的插件库时，lease 里的作用域是全局 `''`，
            # 而按原始字符串查会命中一个刚建的空账本，任何节点都会被判成"不在图里"。
            interrupted = [task.name for task in snapshot.tasks if task.interrupts]
            missing = sorted(set(interrupted) - set(version.node_names))
            if missing:
                yield ErrorEvent(
                    data=ErrorData(
                        message=(
                            f"结构已变更：待确认的操作所在节点（{'、'.join(missing)}）"
                            "不在当前运行图里，无法继续。请放弃这次待确认后重新提问。"
                        )
                    )
                )
                return
            async for event in self.protocol.translate(
                version.graph,
                thread_id=thread_id,
                config=config,
                inputs=Command(resume=value),
            ):
                yield event
            if turn:
                self._remember(thread_id, version, turn.final)

    async def compact(self, thread_id: str) -> CompactionInfo | None:
        """
        用户主动压缩一次（等价 Claude Code 的 `/compact`）。

        与自动压缩共用 `compact_once`，区别只有 force：跳过阈值、开关与冷却——用户点了
        就是要压。压完就结束，不顺带调主模型（回答留给下一次提问），省一次没必要的开销。

        状态写回用 `as_node=COMPACT_NODE`：图的"下一步"因此是 agent，与自动压缩跑完时一致。
        返回的 `before` 由 `history()` 现算，保证与重开会话时的分隔线位置同一套规则。

        没得压（会话还短、中段不足两条）返回 None，由上层说明原因，不静默通过。
        """
        config = self._config(thread_id)
        async with self.runtime.lease(thread_id) as version:
            snapshot = await version.graph.aget_state(config)
            if not snapshot.values:
                return None

            update = await compact_once(
                snapshot.values,
                summary_model=self.summary_model,
                thread_id=thread_id,
                settings=self.compaction_settings,
                force=True,
            )
            if not update:
                return None

            await version.graph.aupdate_state(config, update, as_node=COMPACT_NODE)
        record = update["compaction"]
        view = await self.history(thread_id)
        return CompactionInfo(
            before=view.compaction.before if view.compaction else 0,
            summary=record["summary"],
            tokens_before=int(record["tokens_before"]),
            tokens_after=int(record["tokens_after"]),
            count=int(record["count"]),
            at=record["at"],
        )

    async def history(self, thread_id: str) -> HistoryView:
        """
        读取既有会话的消息与压缩分界（重建逻辑在 messages.build_history）。

        压缩只改"发给模型的视图"，所以这里的消息一条不少——用户看得到被摘要掉的原文。
        """
        async with self.runtime.lease(thread_id) as version:
            snapshot = await version.graph.aget_state(self._config(thread_id))
        view = build_history(snapshot.values)
        logger.debug("读取历史 thread=%s 消息=%d", thread_id, len(view.messages))
        return view

    async def history_at(self, thread_id: str, checkpoint: str, workspace: str):
        """只按指定的检查点读取。不可用时不回退到最新状态。"""
        from app.common.exceptions import InvalidInput

        config = self._config(thread_id, workspace)
        config['configurable']['checkpoint_id'] = checkpoint
        async with self.runtime.lease(thread_id, scope=workspace) as version:
            snapshot = await version.graph.aget_state(config)
        if (not snapshot.values or not snapshot.config or
                snapshot.config["configurable"].get("checkpoint_id") != checkpoint):
            raise InvalidInput("历史检查点不可用")
        return build_history(snapshot.values)

    async def fork(self, source: str, dest: str, checkpoint: str, workspace: str):
        """仅复制已结束步骤的对话和摘要，拒绝重放待执行的副作用。"""
        from app.common.exceptions import InvalidInput

        config = self._config(source, workspace)
        config['configurable']['checkpoint_id'] = checkpoint
        async with self.runtime.lease(source, scope=workspace) as version:
            snapshot = await version.graph.aget_state(config)
            if (not snapshot.values or snapshot.next or snapshot.interrupts
                    or unanswered_calls(snapshot.values.get('messages', []))):
                raise InvalidInput('只能从已完成的回合创建分支')
            data = {key: snapshot.values[key] for key in ('messages', 'compaction', 'usage_anchor')
                    if key in snapshot.values}
            await version.graph.aupdate_state(self._config(dest, workspace), data, as_node='agent')

    async def delete_thread(self, thread_id: str) -> None:
        """
        删掉该会话的检查点。

        用 checkpointer 自带的 `adelete_thread`，它会同时清 `checkpoints` 与 `writes`
        两张表（实测确认）。自己写 SQL 很容易漏掉 writes。
        """
        self._snapshots.pop(thread_id, None)
        await self.checkpointer.adelete_thread(thread_id)
        logger.debug("已删除检查点 thread=%s", thread_id)

    async def is_interrupted(self, thread_id: str, workspace: str | None = None) -> bool:
        """该会话是否停在待人工确认处。

        `workspace` 决定读**哪张图**：任务列表（`snapshot.tasks/interrupts`）是 LangGraph
        用读取方自己的节点表重建的——中断落在某工作区的片段节点上时，只有那个作用域的图
        能把它读出来，全局图会读成"没有"。调用方（`chat_service`）一律把工作区带上。
        """
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await version.graph.aget_state(self._config(thread_id, workspace))
        return bool(snapshot.interrupts)

    async def pending_interrupts(
        self, thread_id: str, workspace: str | None = None
    ) -> list[InterruptData]:
        """该会话挂着的待确认项（`workspace` 同 `is_interrupted`）。"""
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await version.graph.aget_state(self._config(thread_id, workspace))
        return [to_interrupt_data(item) for item in snapshot.interrupts]

    async def has_dangling_tool_calls(self, thread_id: str) -> bool:
        async with self.runtime.lease(thread_id) as version:
            snapshot = await version.graph.aget_state(self._config(thread_id))
        return bool(unanswered_calls(snapshot.values.get("messages", [])))

    async def inspect_state(
        self, thread_id: str, workspace: str | None = None
    ) -> tuple[list[InterruptData], bool]:
        """一次读取待确认项与悬空调用，避免同一入口重复反序列化检查点。"""
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await self._snapshot(thread_id, workspace, version)
        if (turn := current_turn.get()) and turn.thread_id == thread_id:
            turn.initial = version.graph, snapshot
        pending = [to_interrupt_data(item) for item in snapshot.interrupts]
        dangling = bool(unanswered_calls(snapshot.values.get("messages", [])))
        return pending, dangling

    async def repair_after_abort(self, thread_id: str, workspace: str | None = None) -> int:
        """
        一轮被中断后把状态修回"可继续"。

        用 `aupdate_state(..., as_node="tools")` 补上"已中断"的 ToolMessage，等于告诉
        LangGraph 这些调用有结果了：消息链重新合法，下一次发消息照常从 agent 走。
        `workspace` 决定读**哪张图**（同 `is_interrupted`）：读错图会把"停在片段节点上"
        误判成"可以修"。

        停在待确认（interrupt）上的会话**不动**——那是合法状态，点确认就能继续。
        """
        config = self._config(thread_id, workspace)
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await version.graph.aget_state(config)
            if snapshot.interrupts:
                return 0

            calls = unanswered_calls(snapshot.values.get("messages", []))
            if not calls:
                return 0

            await version.graph.aupdate_state(
                config,
                {
                    "messages": [
                        ToolMessage(
                            id=uuid4().hex,
                            content=INTERRUPTED_MESSAGE,
                            tool_call_id=call["id"],
                            status="error",
                        )
                        for call in calls
                    ]
                },
                as_node="tools",
            )
        logger.info("补齐被中断的调用 thread=%s 条数=%d", thread_id, len(calls))
        return len(calls)

    async def abandon(self, thread_id: str, workspace: str | None = None) -> int:
        """把一个卡住的会话救回可用状态：清掉待确认 + 补掉悬空调用。

        用在"确认卡点过、但那次继续失败"或"一轮被错误掀翻、留下悬空 tool_calls"之后：
        服务端还认为它卡着（`_stuck_reason`），前端就会把之后每条消息都判成"待确认未处理"
        而只排队（`threadPending`），看起来整条会话死了——报错里那句"请放弃这次待确认"
        原本没有对应的动作。

        两支都做（`_stuck_reason` 的那两种卡法各一支）：停在 interrupt 上就补 error 回执消化它
        （与 `repair_after_abort` 同一招，区别是允许动 interrupt）；有悬空调用就补"已中断"回执。
        返回处理掉的条数（0 = 本来就不卡）。
        """
        config = self._config(thread_id, workspace)
        handled = 0
        async with self.runtime.lease(thread_id, scope=workspace or '') as version:
            snapshot = await version.graph.aget_state(config)
            calls = unanswered_calls(snapshot.values.get("messages", []))
            if not snapshot.interrupts and not calls:
                return 0
            content = ABANDON_MESSAGE if snapshot.interrupts else INTERRUPTED_MESSAGE
            await version.graph.aupdate_state(
                config,
                {
                    "messages": [
                        ToolMessage(
                            id=uuid4().hex,
                            content=content,
                            tool_call_id=call["id"],
                            status="error",
                        )
                        for call in calls
                    ]
                },
                as_node="tools",
            )
            handled = len(calls)
        logger.info(
            "已放弃/修复 thread=%s 条数=%d（%s）",
            thread_id,
            handled,
            "待确认" if snapshot.interrupts else "悬空调用",
        )
        return handled

    async def scan_threads(self, limit: int = 200) -> list[ThreadRecord]:
        """
        从 checkpointer 枚举会话，成本是 N+1 次查询，只供索引重建使用。

        checkpointer 没有"列出全部 thread_id"的正式接口，alist(None) 是可行入口；
        其返回顺序即最近更新在前，因此同一 thread_id 首次出现时拿到的就是最新时间戳。
        """
        latest: dict[str, str] = {}
        async for checkpoint in self.checkpointer.alist(None):
            thread_id = checkpoint.config["configurable"]["thread_id"]
            if thread_id not in latest:
                latest[thread_id] = checkpoint.checkpoint.get("ts", "")
                if len(latest) >= limit:
                    break
        logger.debug("扫描到 %d 个会话，逐个取状态中", len(latest))

        result = []
        for thread_id, timestamp in latest.items():
            async with self.runtime.lease(thread_id) as version:
                snapshot = await version.graph.aget_state(self._config(thread_id))
            result.append(
                ThreadRecord(
                    thread_id=thread_id,
                    title=title_of(snapshot.values),
                    updated_at=timestamp,
                    pending=bool(snapshot.interrupts),
                )
            )
        logger.debug("扫描完成：%d 条记录", len(result))
        return result
