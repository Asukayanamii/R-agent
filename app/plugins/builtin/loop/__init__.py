"""builtin/loop：骨架插件（``role="base"``）——"现在的图"本身。

    START → stamp → [entry] → compact → [pre_model] → agent → [post_model]
                                                                ├─（有 tool_calls）→ tools → [post_tools] → compact
                                                                └─（无 tool_calls）→ [finish] → END

方括号里是 5 个入站锚点：空着就是透传节点，挂上片段就把锚点的出边改接到链尾（合成器做）；
`post_model` 在路由之前，条件边的源就是它（或它上面那条链的链尾）——**每次模型输出后**都经过。

它承诺 `output_seams`（出站接缝表），协议插件依赖的是那张表，不是整张图。
**必需插件**：可替换、不可停用——换一种 loop 就是换一个插件，缺了启动就失败。
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.channels import DeltaChannel
from langgraph.graph import END as GRAPH_END
from langgraph.graph import add_messages
from langgraph.prebuilt import tools_condition

from app.agent.compaction.runtime import COMPACT_NODE
from app.agent.nodes import make_model_node
from app.agent.tool_calls import next_tool_step
from app.agent.turn import current_turn
from app.harness.circuit import append_failures
from app.harness.fragment import (
    COMPACTION,
    END_NODE,
    HARNESS,
    MESSAGES,
    OUTPUT_SEAMS,
    PLUGIN_FAILURES,
    ROLE_BASE,
    STAMP_INTERFACE,
    START_NODE,
    USAGE_ANCHOR,
    ChannelSpec,
    EdgeSpec,
    Fragment,
    NodeSpec,
)

PLUGIN_ID = 'builtin/loop'

ANCHORS = ('entry', 'pre_model', 'post_model', 'post_tools', 'finish')
"""入站锚点表（各锚点的触发频率见设计稿 §2.4）：换一种 loop = 换一张锚点表。"""


def _merge_messages(state, writes):
    """把增量重放为与逐次 add_messages 相同的结果，包括替换和删除。"""
    if len(writes) > 1 and all(isinstance(w, list) for w in writes):
        batch = [message for update in writes for message in update]
        simple = (AIMessage, HumanMessage, ToolMessage, SystemMessage)
        if (all(type(m) in simple and m.id for m in batch)
                and len({m.id for m in batch}) == len(batch)):
            return add_messages(state, batch)
    for update in writes:
        state = add_messages(state, update)
    return state


class MessageChannel(DeltaChannel):
    """仅调整本次图运行的通道实例，不修改其他会话的快照频率。"""

    def update(self, values):
        turn = current_turn.get()
        track = values and turn and turn.before and turn.appended is not None
        if track:
            previous = len(self.get()) if self.is_available() else 0
        changed = super().update(values)
        if track:
            simple = all(
                isinstance(batch, list)
                and all(type(m) in (HumanMessage, AIMessage, ToolMessage) for m in batch)
                for batch in values
            )
            if simple and changed and len(self.get()) == previous + sum(map(len, values)):
                # 最终快照可能重放末次更新。相同位置、相同 ID 只记一次。
                for index, message in enumerate(self.get()[previous:], previous):
                    if not message.id or turn.appended.setdefault(index, message.id) != message.id:
                        turn.appended = None
                        break
            else:
                turn.appended = None
        if changed:
            messages = self.get()
            sample = messages[-32:]
            chars = sum(len(getattr(m, 'content', '') or '') for m in sample)
            volume = len(messages) * chars // max(1, len(sample))
            self.snapshot_frequency = 96 if volume >= 2_000_000 else 64 if volume >= 500_000 else 32
        return changed


async def _passthrough(state: dict) -> dict:
    """空锚点的实现：透传（什么都不写）。要产出就挂片段，别改骨架。"""
    return {}


def apply(ctx: Any) -> None:
    """按注入的服务组装骨架片段，贡献给结构接缝。"""
    # 可选依赖：压缩插件没装 → `compact` 退化成透传（与 COMPACT_ENABLED=0 同一语义）
    if ctx.get('compaction') is not None:
        compact_node = NodeSpec(
            COMPACT_NODE,
            interface='compaction',
            reads=(MESSAGES, USAGE_ANCHOR),
            writes=(COMPACTION, USAGE_ANCHOR),
        )
    else:
        compact_node = NodeSpec(COMPACT_NODE, run=_passthrough, reads=(MESSAGES,), writes=())

    fragment = Fragment(
        id=PLUGIN_ID,
        role=ROLE_BASE,
        anchors=ANCHORS,
        output_seams=OUTPUT_SEAMS,
        nodes=(
            # stamp 只声明位置，实现由装配器注入（结构戳要带本版本的 id 与哈希）
            NodeSpec('stamp', interface=STAMP_INTERFACE, writes=(HARNESS,)),
            NodeSpec('entry', run=_passthrough, passthrough=True),
            compact_node,
            NodeSpec('pre_model', run=_passthrough, passthrough=True),
            NodeSpec(
                'agent',
                run=make_model_node(ctx.model, ctx.tools, ctx.get('context'), ctx.get('retry'),
                                    ctx.get('model_routes')),
                reads=(MESSAGES, COMPACTION),
                writes=(MESSAGES, USAGE_ANCHOR),
            ),
            NodeSpec('post_model', run=_passthrough, passthrough=True),
            # tools 是抽象节点：实现由服务 tools（builtin/toolbox）给出——
            # 注册表与审批名单都在执行时现取，能力集变化不需要重建图
            NodeSpec('tools', interface='tools', reads=(MESSAGES,), writes=(MESSAGES,)),
            NodeSpec('post_tools', run=_passthrough, passthrough=True),
            NodeSpec('finish', run=_passthrough, passthrough=True),
        ),
        edges=(
            EdgeSpec(START_NODE, 'stamp'),
            EdgeSpec('stamp', 'entry'),
            EdgeSpec('entry', COMPACT_NODE),
            EdgeSpec(COMPACT_NODE, 'pre_model'),
            EdgeSpec('pre_model', 'agent'),
            EdgeSpec('agent', 'post_model'),
            # 路由源是 post_model（挂了链就是链尾）——路由函数一个字不动（tools_condition）；
            # 终结轮经 finish（它保证"每轮 1 次"的锚点不被漏掉）
            EdgeSpec(
                'post_model',
                router=tools_condition,
                targets={'tools': 'tools', GRAPH_END: 'finish'},
            ),
            EdgeSpec('tools', router=next_tool_step, targets={'more': 'tools', 'done': 'post_tools'}),
            EdgeSpec('post_tools', COMPACT_NODE),
            EdgeSpec('finish', END_NODE),
        ),
        channels=(
            ChannelSpec(MESSAGES, reducer=add_messages,
                        storage=MessageChannel(_merge_messages, snapshot_frequency=32)),
            ChannelSpec(COMPACTION),
            ChannelSpec(USAGE_ANCHOR),
            ChannelSpec(HARNESS),
            # 节点壳的失败留痕（§4.2）：追加并只留最近若干条
            ChannelSpec(PLUGIN_FAILURES, reducer=append_failures),
        ),
    )
    ctx.structure.contribute(fragment)
    ctx.logger.info(
        '骨架已贡献：%d 个节点，锚点 %s', len(fragment.nodes), '、'.join(ANCHORS)
    )


plugin = {
    'apply': apply,
    'name': PLUGIN_ID,
    'inject': ['model', 'summary_model', 'tools'],
}
"""模块级导出（约定式发现认 ``plugin`` 或 ``apply``）：带名字与依赖声明。"""
