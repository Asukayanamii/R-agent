"""builtin/atomic_tools：把"一次调用做一批原子操作"的工具补上。

**为什么要有它**：工具调用是**一次一轮模型往返**——一处一改的接口，模型就会一处一返回。
真跑记录（改一份 2400 行的前端单文件）：65 次工具调用 ≈ 65 次模型往返，31.6 分钟里 91%
的时间花在往返之间；其中 `edit` 16 次、`read` 34 次，大多还是"改一处、再读一眼"。
同一个任务里，一次输出带多个动作的形态（人/上层 agent 的做法）只要个位数往返。

三个工具是同一批原语的**批量组合**（`edit` / `read` 的本体都已抽成可复用函数，不复制逻辑）：

- `apply_patch(edits)` 先校验全部替换再提交，写入失败时逆序尝试恢复。
- `edit_many(edits)`：一次改多处，可跨文件。**失败即停**，并说清"第几条、为什么、
  前面几条已应用"——批量工具最怕的是"默默只改了一半"。单文件时照样给界面画差异。
- `read_many(reads)`：一次读多段/多文件。单个失败不影响其它（读是幂等的），
  每段仍带行号与续读位置。

生效时机：能力类，**装载即生效**——下一次模型调用就能看到这些工具，不用等回合边界。
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.tools import ToolException, tool

from app.agent.tools.common import MAX_BYTES, clip_bytes, fail
from app.agent.tools.changes import commit
from app.agent.tools.edit import file_diff, stage_edit
from app.agent.tools.read import read_target, windows

PLUGIN_ID = 'builtin/atomic_tools'

MAX_BATCH = 40
"""一次最多几条：几百条的批量是"写个脚本"的活，不该塞进一次工具调用。"""


@tool(response_format="content_and_artifact")
async def apply_patch(edits: list[dict]) -> tuple[str, dict | None]:
    """跨文件精确替换。先验证全部 {path, old_string, new_string, replace_all?}，任一匹配失败都不写入。"""
    from app.agent.tools.changes import write_job
    return await write_job(edit_batch, edits, atomic=True)


@tool(response_format="content_and_artifact")
async def edit_many(edits: list[dict]) -> tuple[str, dict | None]:
    """
    一次在文件里做多处精确替换（可跨文件）——**要改多处就用这个，别一处一次调 edit**。

    `edits` 是列表，每项 `{path, old_string, new_string, replace_all?}`；按顺序应用，
    **任何一条失败就停在那里**，返回里写明"第几条、为什么、前面几条已应用"。
    匹配规则与 `edit` 完全一致（唯一性要求、行尾空白的宽松匹配、保留原换行风格）。
    """
    from app.agent.tools.changes import write_job
    return await write_job(edit_batch, edits, atomic=False)


def edit_batch(edits, *, atomic):
    if not edits:
        fail("edits 不能为空")
    if len(edits) > MAX_BATCH:
        fail(f"一次最多 {MAX_BATCH} 条（收到 {len(edits)} 条）；再多请写脚本用 bash")

    paths: list[str] = []
    for item in edits:
        if not isinstance(item, dict) or not str(item.get('path') or '').strip():
            fail("每一条都要有 path；请把 edits 写成 [{path, old_string, new_string}, ...]")
        path = str(item['path']).strip()
        if path not in paths:
            paths.append(path)

    pending = {}
    applied: list[str] = []
    for index, item in enumerate(edits, 1):
        path = str(item['path']).strip()
        try:
            message = stage_edit(
                pending,
                path,
                str(item.get('old_string') or ''),
                str(item.get('new_string') or ''),
                bool(item.get('replace_all', False)),
            )
        except ToolException as exc:
            if atomic:
                fail(f"第 {index} 条（{path}）失败，未写入任何文件。{exc}")
            commit(pending)
            fail(
                f"第 {index} 条（{path}）失败：{exc}\n"
                f"前面 {len(applied)} 条已应用：{applied}。改完剩下的可以再调一次 edit_many。"
            )
        applied.append(f"{index}. {message}")

    commit(pending)
    detail = "\n".join(applied)
    if len(paths) == 1:
        diff = file_diff(*next(iter(pending.values())))
        return f"已修改 {len(applied)} 处（{paths[0]}）：\n{detail}", diff
    return f"已修改 {len(applied)} 处，涉及 {len(paths)} 个文件：\n{detail}", None


@tool
async def read_many(reads: list[dict]) -> str:
    """
    一次读多段/多个文件——**要读好几处就用这个，别一段一次调 read**。

    `reads` 是列表，每项 `{path, offset?, limit?}`（默认从第 1 行读到上限，
    与 `read` 同一套行号与续读规则）。**单个读失败不影响其它**：那一项就地写成失败原因，
    其余照常返回——读是只读操作，没必要因为一个路径写错就整批作废。
    """
    if not reads:
        fail("reads 不能为空")
    if len(reads) > MAX_BATCH:
        fail(f"一次最多 {MAX_BATCH} 段（收到 {len(reads)} 段）")

    blocks = [''] * len(reads)
    groups = {}
    for index, item in enumerate(reads):
        if not isinstance(item, dict) or not str(item.get('path') or '').strip():
            blocks[index] = f"── 第 {index + 1} 段：缺少 path ──"
            continue
        path = str(item['path']).strip()
        try:
            request = int(item.get('offset') or 1), int(item.get('limit') or 2000)
            groups.setdefault(path, []).append((index, request))
        except (TypeError, ValueError):
            blocks[index] = f"{path} 行号或行数无效"
    for path, group in groups.items():
        try:
            target = read_target(path)
            parts = await asyncio.to_thread(windows, target, [r for _, r in group], tolerant=True)
            for (index, _), part in zip(group, parts):
                blocks[index] = part
        except ToolException as exc:
            for index, _ in group:
                blocks[index] = f"── {path}：{exc} ──"

    joined = "\n\n".join(blocks)
    clipped, dropped = clip_bytes(joined, MAX_BYTES)
    tail = f"\n（总体超出上限，后面 {dropped} 字节没给；分几次读或缩小 limit）" if dropped else ""
    return f"读了 {len(reads)} 段：\n\n{clipped}{tail}"


def apply(ctx: Any) -> None:
    ctx.tools.register(edit_many)
    ctx.tools.register(apply_patch)
    ctx.tools.register(read_many)
    ctx.logger.info(
        '批量工具已注册：edit_many / read_many / apply_patch（一次最多 %d 条）——'
        '工具调用是一轮一次模型往返，批量版把「改多处」压成一次调用',
        MAX_BATCH,
    )


plugin = {
    'apply': apply,
    'name': PLUGIN_ID,
    'inject': ['tools'],
}
