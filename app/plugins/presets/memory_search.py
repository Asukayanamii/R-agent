"""本地词项共现扩展。检索只返回候选，仍需按编号核对原文。"""

import asyncio
import json
import logging
import math
import re
from collections import Counter

from langchain_core.tools import tool

from app.agent.turn import current_turn


def terms(text):
    result = set()
    for word in re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]+", text.casefold()):
        if word[0].isascii():
            if word not in {
                "content",
                "type",
                "human",
                "tool",
                "ai",
                "id",
                "null",
                "tool_calls",
                "name",
                "tool_call_id",
                "args",
                "status",
                "success",
            }:
                result.add(word)
        else:
            result.update(word[i : i + 2] for i in range(max(1, len(word) - 1)))
    return result


def rank(rows, query, links, vectors=None):
    scores = {}
    if vectors and query:
        try:
            scores = {
                k: v
                for k, v in vectors.similarities(tuple(rows), query).items()
                if isinstance(v, (int, float)) and 0 < v <= 1
            }
        except Exception:
            logging.getLogger(__name__).warning("向量服务不可用，使用词项召回")
    docs = [(ref, terms(raw + " " + summary), summary or raw) for ref, raw, summary in rows]
    freq = Counter(t for _, words, _ in docs for t in words)
    seed = terms(query)
    expansion = Counter()
    for _, words, _ in docs:
        if words & seed:
            expansion.update(t for t in words - seed if 1 < freq[t] <= max(2, len(docs) // 2))
    related = set(t for t, _ in expansion.most_common(24))
    hits = []
    for ref, words, excerpt in docs:
        match = words & seed
        bridge = words & related
        cosine = scores.get(ref, 0)
        if not match and not bridge and ref not in links and not cosine:
            continue
        score = (6 if ref in links else 0) + sum(
            2 + math.log((len(docs) + 1) / freq[t]) for t in match
        )
        score += 3 * cosine
        score += min(1.5, sum(1 / freq[t] for t in bridge))
        hits.append(
            dict(
                ref=ref,
                score=round(score, 3),
                linked=ref in links,
                cosine=round(cosine, 4),
                evidence=sorted(match or bridge)[:5],
                preview=excerpt[:180],
            )
        )
    return sorted(hits, key=lambda h: -h["score"])[:8]


@tool
async def memory_search(
    query: str = "", ref: str = "", action: str = "search", target: str = ""
) -> str:
    """按同一会话词项共现或关联找历史。search 可给 query 和 ref。link/unlink 用 ref 和 target 增删双向引用，related 列出关联编号。用 context_manage read 回读。"""
    turn = current_turn.get()
    if not turn or turn.review or not hasattr(turn.journal, "candidates"):
        return "记忆服务不可用"
    db, thread = turn.journal, turn.thread_id
    if action in ("link", "unlink"):
        return (
            "已更新"
            if await db.link(thread, ref, target, action == "unlink")
            else "引用无效或未变化"
        )
    links = await db.related(thread, ref) if ref else []
    if action == "related":
        return json.dumps(links)
    if action != "search":
        return "未知操作"
    vectors = getattr(db, "services", lambda name: None)("memory_vectors")
    rows = await db.candidates(thread)
    hits = await asyncio.to_thread(rank, rows, query[:256], links, vectors)
    if query and hasattr(db, "list_shards"):
        exact = await db.list_shards(thread, query[:256])
        known = {h["ref"] for h in hits}
        for item in exact:
            if item["ref"] not in known:
                hits.append(
                    dict(
                        ref=item["ref"],
                        score=0,
                        linked=item["ref"] in links,
                        cosine=0,
                        evidence=["全文匹配"],
                        preview=item["summary"] or item["preview"],
                    )
                )
        hits = hits[:12]
    return json.dumps(hits, ensure_ascii=False)


def apply(ctx):
    ctx.tools.register(memory_search)


plugin = dict(name="preset/memory_search", apply=apply, inject=["tools", "runs"])
