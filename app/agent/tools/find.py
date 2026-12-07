"""按 glob 匹配查找文件。"""

import asyncio
import fnmatch
from pathlib import Path

from langchain_core.tools import tool

from app.agent.sandbox import READ, guard_path
from app.agent.tools.common import fail, rel, walk_files
from app.common.exceptions import SandboxDenied


@tool
async def find(pattern: str, path: str = ".", max_results: int = 200) -> str:
    """
    按 glob 匹配查找文件，返回相对工作区的路径。

    - pattern 里的 * 可以跨目录，所以 "*.py" 会匹配任意层级的 py 文件
    - path 限定搜索起点
    - 结果按路径排序，超过 max_results 时截断
    - **按名字找文件就用这个**，别用 bash 的 find：这里会自动跳过 .git/node_modules
      这类噪音目录，结果也按路径排好
    """
    try:
        target = guard_path(path, READ)
    except SandboxDenied as exc:
        fail(str(exc))
    if not target.exists():
        fail(f"路径不存在：{rel(target)}")

    if target.is_file():
        found = [rel(target)] if fnmatch.fnmatch(target.name, pattern) else []
        return (
            "\n".join(found) if found else f"{rel(target)} 不匹配 {pattern}"
        )

    return await asyncio.to_thread(_find_sync, target, pattern, max_results)


def _find_sync(target: Path, pattern: str, max_results: int) -> str:
    """在工作线程里执行同步目录遍历，避免阻塞 asyncio 事件循环。"""
    matches: list[str] = []
    for item in walk_files(target):
        relative = item.relative_to(target).as_posix()
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(item.name, pattern):
            matches.append(rel(item))
            if len(matches) >= max_results:
                break

    if not matches:
        return f"在 {rel(target)} 下没有匹配 {pattern} 的文件"
    reached = "（已达上限，可能还有更多）" if len(matches) >= max_results else ""
    return f"匹配 {pattern}：{len(matches)} 个{reached}\n" + "\n".join(matches)
