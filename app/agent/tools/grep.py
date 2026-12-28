"""按正则搜索文件内容。"""

import asyncio
import fnmatch
import re
import itertools
from collections import deque
import os
import shutil
import subprocess
from pathlib import Path

from langchain_core.tools import tool

from app.agent.sandbox import READ, guard_path
from app.agent.tools.common import fail, looks_binary, rel, walk_files
from app.common.exceptions import SandboxDenied


@tool
async def grep(
    pattern: str,
    path: str = ".",
    glob: str = "",
    ignore_case: bool = False,
    before: int = 0,
    after: int = 0,
    max_results: int = 200,
) -> str:
    """
    在文件内容里按正则搜索，返回 `文件:行号: 内容`。

    - pattern 是正则表达式
    - path 限定搜索起点（可以是单个文件）
    - glob 可按文件名过滤，例如 "*.py"
    - ignore_case 忽略大小写；命中行数超过 max_results 时截断
    - before/after 各多给几行上下文（默认 0）——**要看清"这行在什么函数里/后面跟着什么"就用它**，
      别为了几句话再 read 一遍整个文件
    - 跳过 .git、__pycache__、node_modules 等目录与二进制文件
    - **按内容搜就用这个**，别用 bash 的 grep/rg：这里结果带文件与行号、自动跳过噪音目录、
      超限会告诉你截断了，也不会把几段搜索的输出混成一片
    """
    return await grep_text(
        pattern,
        path=path,
        glob=glob,
        ignore_case=ignore_case,
        before=before,
        after=after,
        max_results=max_results,
    )


async def grep_text(
    pattern: str,
    *,
    path: str = ".",
    glob: str = "",
    ignore_case: bool = False,
    before: int = 0,
    after: int = 0,
    max_results: int = 200,
) -> str:
    """搜索本体（与 `@tool` 壳分开）：插件要在同一套语义上加参数时直接复用这里。"""
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        fail(f"正则无效：{exc}")

    try:
        target = guard_path(path, READ)
    except SandboxDenied as exc:
        fail(str(exc))
    if not target.exists():
        fail(f"路径不存在：{rel(target)}")

    return await asyncio.to_thread(
        _grep_sync,
        target,
        regex,
        pattern,
        glob=glob,
        before=before,
        after=after,
        max_results=max_results,
    )


def _prefilter(files, pattern, regex):
    """rg 只用于大量文件的纯文本预筛；精确语义、排序与上下文仍由 Python 决定。"""
    binary = shutil.which('rg') if os.getenv('AGENT_GREP_RG') == '1' else None
    if not binary or regex.flags & re.I or not re.fullmatch(r'[\w /:-]+', pattern):
        yield from files
        return
    for group in itertools.batched(files, 128):
        if len(group) < 32:
            yield from group
            continue
        try:
            result = subprocess.run([binary, '--no-config', '-0', '-l', '-F', '--text',
                                     '--', pattern, *map(str, group)], timeout=10,
                                    stdin=subprocess.DEVNULL, capture_output=True)
            if result.returncode not in (0, 1):
                yield from group
                continue
            hits = {Path(item.decode('utf8')) for item in result.stdout.split(b'\0') if item}
            yield from (path for path in group if path in hits)
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            yield from group


def _grep_sync(
    target: Path,
    regex: re.Pattern[str],
    pattern: str,
    *,
    glob: str,
    before: int,
    after: int,
    max_results: int,
) -> str:
    """在工作线程里执行同步扫盘与正则匹配，避免阻塞 asyncio 事件循环。"""
    candidates = [target] if target.is_file() else walk_files(target)
    max_results = max(1, min(2000, max_results))
    lead, trail = (min(max_results, max(0, int(n))) for n in (before, after))

    hits: list[str] = []
    reached_limit = False
    matches = (p for p in candidates if not glob or fnmatch.fnmatch(p.name, glob))
    for item in _prefilter(matches, pattern, regex):
        if looks_binary(item):
            continue
        try:
            with item.open(encoding="utf-8", errors="replace") as stream:
                previous = deque(maxlen=lead)
                until = 0
                name = rel(item)
                for number, raw in enumerate(stream, 1):
                    line = raw.rstrip("\n")
                    matched = regex.search(line)
                    short = line.strip()[:200]
                    if matched:
                        hits.extend(previous)
                        previous.clear()
                        hits.append(f"{name}:{number}: {short}")
                        until = number + trail
                    elif number <= until:
                        hits.append(f"{name}:{number}- {short}")
                    elif lead:
                        previous.append(f"{name}:{number}- {short}")
                    if len(hits) >= max_results:
                        reached_limit = True
                        break
        except OSError:
            continue
        if reached_limit:
            break

    if not hits:
        return f"没有匹配 {pattern} 的内容"
    reached = "（已达上限，可能还有更多）" if reached_limit else ""
    return f"匹配 {pattern}：{len(hits)} 行{reached}\n" + "\n".join(hits)
