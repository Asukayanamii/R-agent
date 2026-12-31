from langchain_core.tools import ToolException, tool

from app.agent.turn import current_turn
from app.plugins.builtin.panels import Panel


@tool
async def create_sheet(spec: Panel) -> str:
    """创建交互式表格应用。name 用英文小写标识，首列为标签，metric 是从零开始的数值列下标。支持筛选、汇总、排序与编辑。提醒用户在本会话的任务中心 → 创作室打开。"""
    turn = current_turn.get()
    if not turn or turn.review:
        raise ToolException("仅普通会话可创建应用")
    studio = turn.journal.services("studio")
    key = await studio.draft(turn.workspace, turn.thread_id, "app", spec)
    return f"会话应用 {key} 已生成，在任务中心 → 创作室打开。"


def apply(ctx):
    ctx.tools.register(create_sheet)


plugin = dict(name="preset/worksheets", apply=apply, inject=["tools"])
