"""读取文本文件，带行号，超长时保留开头并给出续读位置。"""

import asyncio

from langchain_core.tools import tool

from app.agent.sandbox import READ, guard_path
from app.agent.tools.common import (
    MAX_BYTES,
    MAX_LINES,
    fail,
    looks_binary,
    rel,
    truncate_head,
)
from app.common.exceptions import SandboxDenied


@tool
async def read(path: str, offset: int = 1, limit: int = MAX_LINES) -> str:
    """
    读取工作区内的文本文件，返回带行号的内容。

    - offset 是起始行号（从 1 开始），limit 是最多读取的行数
    - 内容过长时只保留开头，并在末尾提示下次该用哪个 offset
    - 二进制文件会被拒绝，那种情况请改用 bash
    - 返回的行号前缀仅供定位，不要写进 edit 的匹配文本里
    - **要读好几段/好几个文件用 `read_many`**：一次调用全带回，别一段一次
    - **要读文件就用这个**，别用 bash 的 cat / head / tail / sed -n：这里带行号、
      支持分页续读，超长时还会告诉你下次从哪一行接着读
    """
    target = read_target(path)
    return (await asyncio.to_thread(windows, target, [(offset, limit)]))[0]


def read_text(path: str, offset: int = 1, limit: int = MAX_LINES) -> str:
    """读取本体（与 `@tool` 壳分开）：批量工具要一次读好几段，直接复用这里。"""
    target = read_target(path)
    return windows(target, [(offset, limit)])[0]


def read_target(path):
    try:
        target = guard_path(path, READ)
    except SandboxDenied as exc:
        fail(str(exc))

    if not target.exists():
        fail(f"文件不存在：{rel(target)}")
    if target.is_dir():
        fail(f"{rel(target)} 是目录，请用 ls 查看")
    if looks_binary(target):
        fail(f"{rel(target)} 看起来是二进制文件，read 只处理文本")

    return target


def windows(target, requests, *, tolerant=False):
    """分段读取，同一批的全部区间共享一次扫描，只保留窗口中的行。"""
    ranges = [(max(1, start), min(MAX_LINES, max(1, count))) for start, count in requests]
    selected = [dict(lines=[], size=0) for _ in ranges]
    total = 0
    starts = {}
    for span, block in zip(ranges, selected):
        starts.setdefault(span[0], []).append((sum(span), block))
    active = []
    partial = False
    try:
        large = target.stat().st_size > 1024 * 1024
        with target.open(encoding='utf8', errors='replace') as stream:
            for total, line in enumerate(stream, 1):
                if large and not active and not starts:
                    partial = True
                    break
                active.extend(starts.pop(total, ()))
                if not active:
                    continue
                for stop, block in active:
                    block['lines'].append(line.rstrip('\n')[:MAX_BYTES + 1])
                    block['size'] += len(line) + 1
                active = [(end, b) for end, b in active if end > total + 1 and b['size'] < MAX_BYTES]
    except OSError as exc:
        fail(f"读取失败：{exc}")
    out = []
    for (start, _), block in zip(ranges, selected):
        if start > total:
            error = f"{rel(target)} 共 {total} 行，起始行 {start} 超出范围"
            if not tolerant:
                fail(error)
            out.append(error)
        else:
            out.append(format_window(target, start, total, block['lines'], partial))
    return out


def format_window(target, start, total, window, partial=False):
    width = len(str(start + len(window) - 1))
    numbered = []
    used = 0
    for i, line in enumerate(window):
        entry = f"{start+i:>{width}}\t{line}"
        size = len(entry.encode('utf8')) + bool(numbered)
        if numbered and used + size > MAX_BYTES:
            break
        numbered.append(entry)
        used += size
    consumed = start - 1 + len(numbered)
    numbered = "\n".join(numbered)
    more = f"续读用 offset={consumed + 1}" if consumed < total else ""
    header = f"{rel(target)}（共 {total} 行，显示 {start}-{consumed}）"
    if partial:
        header = f"{rel(target)}（显示 {start}-{consumed}，总行数未统计）"
    text = truncate_head(numbered, more)
    if more and text == numbered:
        text += f"\n[{more}]"
    return f"{header}\n{text}"
