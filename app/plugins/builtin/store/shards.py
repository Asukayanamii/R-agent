"""会话内可逆的上下文投影。整个工具交换始终属于同一片。"""

import asyncio
import hashlib
import json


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


def _groups(messages, cache):
    groups = []
    fresh = []
    start = 0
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


async def capture(turn, messages):
    groups, fresh = await asyncio.to_thread(_groups, messages, turn.shards)
    if fresh:
        try:
            await turn.journal.append_shards(turn.thread_id, fresh)
        except BaseException:
            turn.shards.clear()
            raise
    return groups
