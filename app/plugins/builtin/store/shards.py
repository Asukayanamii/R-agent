"""会话内可逆的上下文投影。整个工具交换始终属于同一片。"""

import asyncio
import hashlib
import json
import logging
import sqlite3


def _pack(group):
    data = []
    calls = []
    for m in group:
        item = {"type": m.type, "id": m.id, "content": m.content}
        if getattr(m, "tool_calls", None):
            item["tool_calls"] = m.tool_calls
        if m.type == "tool":
            item.update(tool_call_id=m.tool_call_id, name=m.name, status=m.status)
            calls.append((m.tool_call_id, len(data)))
        data.append(item)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    ref = hashlib.sha256(raw.encode()).hexdigest()[:24]
    return ref, group[0].type, raw, calls


def _groups(messages, cache, start=0):
    groups = []
    fresh = []
    while start < len(messages):
        end = start + 1
        while end < len(messages) and messages[end].type == "tool":
            end += 1
        group = messages[start:end]
        key = tuple(map(id, group))
        if key not in cache:
            row = _pack(group)
            fresh.append(row)
            # 在本轮保留对象，避免 Python 复用 id。
            cache[key] = (row[0], group)
        groups.append((cache[key][0], start, end))
        start = end
    return groups, fresh


# 仅保存引用和位置，原文由 SQLite 保管。限制活跃线程数与单会话条数。
MAX_THREADS = 12
MAX_GROUPS = 8192


def _prefix(turn, messages, recent):
    if not turn.before or not turn.appended:
        return ()
    item = recent.get(turn.thread_id)
    if not item or item[0] != turn.before:
        return ()
    groups = item[1]
    start = len(messages) - len(turn.appended)
    if groups[-1][2] != start or messages[start].type == "tool":
        return ()
    if any(
        not messages[i].id or turn.appended.get(i) != messages[i].id
        for i in range(start, len(messages))
    ):
        return ()
    return groups


async def capture(turn, messages):
    recent = getattr(turn.journal, "shard_prefixes", {})
    if (
        turn.before
        and turn.appended
        and turn.thread_id not in recent
        and hasattr(turn.journal, "restore_prefix")
    ):
        try:
            groups = await turn.journal.restore_prefix(turn.thread_id, turn.before, MAX_GROUPS)
            if groups:
                recent[turn.thread_id] = (turn.before, groups)
                if len(recent) > MAX_THREADS:
                    recent.popitem(last=False)
        except sqlite3.Error:
            logging.getLogger(__name__).exception("分片目录不可读，重新归档")
    prefix = _prefix(turn, messages, recent)
    start = prefix[-1][2] if prefix else 0
    groups, fresh = await asyncio.to_thread(_groups, messages, turn.shards, start)
    if fresh:
        try:
            await turn.journal.append_shards(turn.thread_id, fresh)
        except BaseException:
            turn.shards.clear()
            raise
    if prefix:
        groups = [*prefix, *groups]
    final = turn.final
    if (
        turn.after
        and final
        and final.values.get("messages") is messages
        and not turn.pending
        and not getattr(final, "interrupts", ())
        and not getattr(final, "next", ())
        and hasattr(recent, "move_to_end")
    ):
        recent.pop(turn.thread_id, None)
        if 0 < len(groups) <= MAX_GROUPS:
            if hasattr(turn.journal, "save_prefix"):
                try:
                    await turn.journal.save_prefix(turn, groups, len(prefix))
                except sqlite3.Error:
                    logging.getLogger(__name__).exception("分片目录写入失败，保留内存索引")
            recent[turn.thread_id] = (turn.after, tuple(groups))
            if len(recent) > MAX_THREADS:
                recent.popitem(last=False)
    return groups
