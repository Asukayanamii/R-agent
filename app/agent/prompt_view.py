"""构建仅发给模型的视图。原始消息始终由检查点保存。"""

import json
import os
import re
from functools import lru_cache

from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.compaction.policy import rough_tokens
from app.agent.messages import text_of
from app.agent.turn import current_turn

CORE = {"read", "ls", "grep", "discover_tools", "recall_result", "get_current_time"}
GROUPS = [
    (
        r"定位|代码|项目|查找|搜索|分析|理解|引用|函数|架构|code|find|search",
        "read_many find project_map get_symbol explore_code find_definition find_references impact_analysis call_hierarchy related_tests",
    ),
    (
        r"修|写|改|建|开发|实现|重构|补丁|测试|命令|edit|write|fix|test|implement|run",
        "find read_many explore_code edit edit_many apply_patch write bash verify_changes run_workflow related_tests",
    ),
    (r"仓库|分支|提交|git|commit|diff|审查|review", "git_inspect bash review_team"),
    (r"插件|工作流|plugin|graph|mcp", "inspect_graph install_plugin add_fragment"),
]


@tool
async def discover_tools(query: str = "") -> str:
    """按名称或描述搜索当前工作区允许的工具，匹配项在下一次请求中可用。空查询列出工具名，* 启用全部。"""
    turn = current_turn.get()
    if not turn:
        return "当前没有任务"
    if not query:
        return ", ".join(turn.inventory)[:4000]
    key = query.casefold()
    found = [
        name
        for name, desc in turn.inventory.items()
        if key == "*" or key in (name + " " + desc).casefold()
    ]
    turn.extra_tools = sorted(set(turn.extra_tools).union(found if key == "*" else found[:16]))
    return "\n".join(f"{n} {turn.inventory[n][:100]}" for n in found[:32]) or "没有匹配工具"


@tool
async def recall_result(ref: str, offset: int = 0) -> str:
    """按引用回读当前上下文中的历史工具输出，每页最多 6000 字符，offset 从零开始。"""
    turn = current_turn.get()
    raw = turn.outputs.get(ref) if turn else None
    if raw is None and turn and turn.journal and not turn.review:
        raw = await turn.journal.recall_tool(turn.thread_id, ref)
    if raw is None:
        return "引用已失效，请重新查询"
    start = max(0, offset)
    return raw[start : start + 6000] + (
        f"\n下一页 offset={start + 6000}" if len(raw) > start + 6000 else ""
    )


def select(turn, tools, messages):
    if not turn:
        return tools
    turn.inventory = {t.name: getattr(t, "description", "") or "" for t in tools}
    if "discover_tools" not in turn.inventory or os.getenv("AGENT_DYNAMIC_TOOLS", "1") == "0":
        return tools
    text = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
    names = set(CORE).union(turn.extra_tools)
    known = set(CORE)
    for pattern, group in GROUPS:
        known.update(group.split())
        if re.search(pattern, text, re.I):
            names.update(group.split())
    for t in tools:
        external = (getattr(t, "metadata", None) or {}).get("external")
        if t.name in text or (
            t.name not in known and (not external or re.search("mcp|外部", text, re.I))
        ):
            names.add(t.name)
    return [t for t in tools if t.name in names]


def slim(turn, messages):
    calls = {}
    stale = set()
    seen = {}
    out = []
    turn.outputs = {}
    for m in messages:
        for c in getattr(m, "tool_calls", []):
            calls[c["id"]] = c
    for m in reversed(messages):
        if m.type == "tool" and isinstance(m.content, str) and getattr(m, "status", "") != "error":
            call = calls.get(m.tool_call_id, {})
            name, args = call.get("name"), call.get("args") or {}
            if name in {"edit", "write", "edit_many", "apply_patch"}:
                for edit in [args, *(args.get("edits") or [])]:
                    if isinstance(edit, dict) and edit.get("path"):
                        stale.add(str(edit["path"]))
            raw = m.content
            ref = m.tool_call_id
            note = ""
            if name == "read" and str(args.get("path")) in stale:
                note = "此文件随后已修改，请重新读取。"
            elif len(raw) > 512 and raw in seen:
                note = "相同结果见后续调用 " + seen[raw]
            elif len(raw) > 8000 and name != "recall_result":
                note = raw[:1800] + "\n…\n" + raw[-400:]
            if note and ref not in turn.restored:
                turn.outputs[ref] = raw
                m = m.model_copy(update={"content": note + "\n历史原文 recall_result 引用 " + ref})
            seen[raw] = ref
        out.append(m)
    return list(reversed(out))


@lru_cache(maxsize=4)
def _encoding(name):
    if not name:
        return None
    try:
        import tiktoken

        return tiktoken.get_encoding(name)
    except Exception:
        return None


def measure(turn, tools, prompt, summary, messages):
    name = os.getenv("AGENT_TOKEN_ENCODING", "").strip()
    encoding = _encoding(name)
    count = (lambda s: len(encoding.encode_ordinary(s))) if encoding else rough_tokens

    def count_text(text):
        if len(text) < 256:
            return count(text)
        key = (name, text)
        cached = turn.text_counts.get(key)
        if cached is not None:
            return cached
        value = count(text)
        if turn.counted_chars + len(text) <= 1_000_000:
            turn.text_counts[key] = value
            turn.counted_chars += len(text)
        return value

    key = (name, tuple(id(t) for t in tools))
    if key not in turn.schemas:
        total = 0
        for t in tools:
            try:
                schema = convert_to_openai_tool(t)
            except (TypeError, ValueError, AttributeError):
                schema = turn.inventory[t.name]
            total += count(json.dumps(schema, ensure_ascii=False, default=str))
        turn.schemas[key] = total
    summary_tokens = count_text(summary)
    counts = dict(
        system=max(0, count_text(prompt) - summary_tokens),
        summary=summary_tokens,
        tools=turn.schemas[key],
        messages=0,
        results=0,
    )
    for m in messages:
        counts["results" if m.type == "tool" else "messages"] += count_text(text_of(m))
        for call in getattr(m, "tool_calls", None) or []:
            counts["messages"] += count(call.get("name", "")) + count(
                json.dumps(call.get("args", {}), ensure_ascii=False, default=str)
            )
    turn.context_usage.append(
        dict(
            estimated=counts,
            encoding=name if encoding else "",
            selected=len(tools),
            available=len(turn.inventory),
        )
    )
    return sum(counts.values())
