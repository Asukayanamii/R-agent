"""
工具执行：人工审批、并行调用、失败与中断的收口。

不用 LangGraph 自带的 `ToolNode`，原因见 `make_tools_node` 的说明。执行语义都在这一个文件里：

- 工具"没做成"（`common.fail()` 抛 `ToolException`）→ 带 `status=error` 的回执，模型照旧收到原话
- 中断（工具内部的沙箱授权询问）→ **原样往上抛**，让节点停下来等人工确认
- 同一轮的多个调用并行跑，第一个中断/异常出现就取消其余

**依赖从服务注入**（阶段 D）：注册表（服务 `tools`，`builtin/toolbox` 提供）与审批策略
（服务 `approvals`，可选）都不是模块级状态——**每次调用现查**，所以运行时增删工具/改审批
不需要重建图（§4.1）。
"""

import asyncio
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from langgraph.config import get_config
from langgraph.errors import GraphBubbleUp
from langgraph.graph import MessagesState
from langgraph.types import interrupt

from app.agent.messages import error_message, text_of
from app.agent.runtime import current_workspace
from app.agent.tools.common import redact_secrets

logger = logging.getLogger(__name__)

REJECT_MESSAGE = "用户拒绝执行该操作。"


def _workspace_token(config: dict):
    """
    把本次运行的工作区放进 ContextVar，供沙箱判定信任边界。

    RunnableConfig 是 LangGraph 给"每次调用的参数"准备的位置，不自造 state 字段。
    """
    workspace = (config.get("configurable") or {}).get("workspace")
    if not workspace:
        return None
    return current_workspace.set(Path(workspace))


READ_ONLY = frozenset({"read", "read_many", "ls", "find", "grep", "get_current_time",
                       "git_inspect", "get_symbol", "explore_code", "project_map", "find_definition",
                       "find_references", "call_hierarchy", "impact_analysis", "related_tests"})


def remaining_calls(messages):
    """只认最近一次模型输出之后的回执。不同轮次允许复用工具 ID。"""
    answered = set()
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            answered.add(message.tool_call_id)
        else:
            return [c for c in getattr(message, "tool_calls", ()) if c["id"] not in answered]
    return []


def next_tool_step(state):
    return "more" if remaining_calls(state["messages"]) else "done"


def make_tools_node(registry: Any):
    """
    构造 `tools` 节点（抽象节点的实现：由工具箱服务给出）。

    逐个征求人工确认，然后并行执行通过的调用。

    不用 ToolNode 的原因：它会执行 AIMessage 里的全部调用（含已被回绝的），
    并产生重复 tool_call_id 的 ToolMessage，审批拒绝因此形同虚设。
    这里统一承担审批与执行，单一执行路径。

    审批仍然一个一个来：interrupt 的恢复值是按发生顺序回填的，一次只弹一张卡
    才谈得上"回答的是哪一个"。执行阶段则并行，见 run_calls。
    审批名单每次现取（`registry.approvals()`）：收紧类变更即时生效（§4.3）。
    """

    async def run_tools(state: MessagesState):
        config = get_config()
        from app.agent.turn import wait_if_paused
        await wait_if_paused()
        calls = remaining_calls(state["messages"])
        if not calls:
            raise ValueError("工具节点缺少待执行的调用")
        if len({c['id'] for c in calls}) != len(calls):
            raise ValueError("同一批次出现重复的工具调用 ID")
        # 每个可能改变外部状态的调用单独落检查点，已完成的调用不会随下一个中断重跑。
        if not all(c["name"] in READ_ONLY for c in calls):
            calls = calls[:1]

        approved: dict[str, bool] = {}
        for call in calls:
            if (registry.requires_approval(call["name"]) or
                    (call["name"] == "run_workflow" and call["args"].get("check") not in (None, False))):
                decision = interrupt(
                    {
                        "prompt": f"请求调用 {call['name']}，参数 {call['args']}",
                        "options": ["确认", "取消"],
                    }
                )
                approved[call["id"]] = decision == "确认"
                logger.info("工具审批 name=%s 决定=%s", call["name"], decision)

        token = _workspace_token(config)
        try:
            results = await run_calls(calls, config, approved, registry)
            for result in results:
                result.id = result.id or uuid4().hex
        finally:
            if token is not None:
                current_workspace.reset(token)

        return {"messages": results}

    return run_tools


async def invoke_call(
    call: dict, config: dict, approved: dict[str, bool], registry: Any
) -> ToolMessage:
    """
    跑一次调用，把"没做成"收成带 error 标记的回执。

    除了中断，什么异常都在这里结束：模型照旧收到那句话，而失败由 status 标出来。
    """
    from app.agent.turn import current_turn
    if (turn := current_turn.get()) and turn.review:
        return error_message(call["id"], "独立审查不能调用工具")
    if not approved.get(call["id"], True):
        logger.warning("工具被拒绝 name=%s", call["name"])
        return ToolMessage(content=REJECT_MESSAGE, tool_call_id=call["id"], status="error")

    # 执行前广播一次（观测/审计的挂点；拦截类策略走审批名单或服务事件）
    registry.pre_execute(call)

    tool = registry.get(call["name"])
    if tool is None:
        logger.warning("模型要调未知工具 name=%s", call["name"])
        return error_message(call["id"], f"未知工具：{call['name']}")

    try:
        async def invoke():
            return await tool.ainvoke(
                {"name": call["name"], "args": call["args"], "id": call["id"], "type": "tool_call"},
                config=config,
            )

        services = getattr(turn.journal, "services", None) if turn else None
        log = services("operations") if services else None
        if log and call["name"] not in READ_ONLY:
            step = config.get("metadata", {}).get("langgraph_step", turn.calls)
            owner = (turn.thread_id, turn.task_id, step, call["id"])
            output = await log.execute(turn.workspace, owner, call["name"], invoke)
        else:
            output = await invoke()
    except GraphBubbleUp:
        # 这句不能删，也不能挪到 except Exception 后面：GraphBubbleUp 继承 Exception，
        # interrupt() 抛的就是它。被当成工具失败的话，工具内部的沙箱授权询问会静默
        # 退化成一条"工具执行失败"，很难查。
        raise
    except ToolException as exc:
        # 工具自己判定"没做成"（文件不存在、沙箱拒绝、命令非零退出……）。
        # 这句话模型照旧收到，但打上 error 标记，界面与历史才显示"失败"。
        # 不用 LangChain 的 handle_tool_error：它要靠运行时能取到 tool_call_id
        # 才会把 status 包进 ToolMessage，而这里是手写的执行路径。
        logger.warning("工具失败 name=%s：%s", call["name"], exc)
        return error_message(call["id"], redact_secrets(str(exc)))
    except Exception as exc:
        # 其余异常（参数校验失败、工具内部 bug）：同样是失败，标出是异常
        logger.warning("工具异常 name=%s：%s", call["name"], exc)
        return error_message(call["id"], redact_secrets(f"工具执行失败：{exc}"))
    # 按完整 tool_call 调用（带上 name / id / type）时，LangChain 会把正文、artifact、
    # tool_call_id 一起包进 ToolMessage——artifact 是工具留给界面的结构化数据
    # （`content_and_artifact`，目前只有 edit 的结构化差异用它），正文进提示词、artifact 不进。
    # 注意：只传参数 dict 调用的形态**会把 artifact 悄悄丢掉**（实测），所以这里必须给整条调用。
    if isinstance(output, ToolMessage):
        # `@tool` 自己造的 ToolMessage 也要过遮蔽：`env` / `echo $KEY` 这条路没有沙箱兜底
        if isinstance(output.content, str):
            output.content = redact_secrets(output.content)
        return output
    return ToolMessage(content=redact_secrets(text_of(output)), tool_call_id=call["id"])


async def run_calls(
    calls: list[dict], config: dict, approved: dict[str, bool], registry: Any
) -> list[ToolMessage]:
    """
    同一轮的多个调用并行执行。

    并发的含义要看清：工具都是 async 的，重叠的是它们的**等待**（子进程、文件 IO），
    同步段照样只有一份——这是事件循环上的并发，不是把工具丢进线程池。

    第一个中断（或异常）冒头就取消其余调用：节点马上会被中断掀翻、整轮重跑，
    留着它们跑完只会产生没人认领的副作用（命令还在后台改工作区）。被取消的一方
    不会留下"失败"卡片——它没有结果，前端在收到确认卡片时把运行中的卡片收成未完成。

    不用 TaskGroup：它会把异常包进异常组，LangGraph 就认不出那个中断了。
    """
    happened: list[BaseException] = []

    async def run(call: dict) -> ToolMessage:
        try:
            return await invoke_call(call, config, approved, registry)
        except BaseException as exc:
            # 记"实际发生"的先后，run_calls 结尾要用（为什么见那里）
            happened.append(exc)
            raise

    tasks = [asyncio.create_task(run(call)) for call in calls]
    try:
        _, running = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    except BaseException:
        # 本轮自己被取消（用户停止、连接断开）：连子任务一起收干净，别留下还在跑的进程
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)

    results: list[ToolMessage] = []
    for task in tasks:
        if task.cancelled():
            continue
        # 每个任务的异常都要取一次：不取 asyncio 会在回收时报 "never retrieved"
        if task.exception() is None:
            results.append(task.result())

    if happened:
        # 抛**最早发生**的那个，不能按调用顺序挑：LangGraph 给一个 task 里的多次
        # interrupt 编号，就是按发生先后，恢复值也按这个编号回填。抛错一个，
        # 用户对这张卡片的回答就会落到另一个调用手里（实测见 LESSONS）。
        raise happened[0]
    return results
