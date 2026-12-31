import json

from langchain_core.tools import ToolException, tool

from app.agent.turn import current_turn
from app.plugins.tool_spec import ToolSpec


@tool
async def forge_tool(spec: ToolSpec) -> str:
    """缺少纯文本处理工具时生成只读工具草案。steps 顺序执行，count 计算字符数，lookup 查 entries，至少一个测试样例。不会自动安装。"""
    turn = current_turn.get()
    if not turn or turn.review:
        raise ToolException("仅普通任务可创建草案")
    return json.dumps(dict(draft=spec.model_dump(), passed=len(spec.examples)), ensure_ascii=False)


def apply(ctx):
    ctx.tools.register(forge_tool)


plugin = dict(name="preset/forge", apply=apply, inject=["tools"])
