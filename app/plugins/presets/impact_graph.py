"""收集静态调用点。不推断动态分派或别名。"""

import asyncio
import json
from collections import defaultdict, deque

from langchain_core.tools import tool

from app.agent.runtime import current_workspace
from app.agent.tools.common import redact_secrets
from app.agent.turn import current_turn
from app.plugins.builtin.project.index import source_entries

MAX_CALLS = 50000
MAX_EDGES = 48


def impact(root, db_path, symbol, depth):
    if not symbol.isidentifier() or len(symbol) > 160:
        raise ValueError("请填写一个简单符号名")
    reverse = defaultdict(list)
    definitions = defaultdict(list)
    stats = dict(skipped=0, truncated=False)
    count = 0
    with source_entries(root, db_path, stats) as rows:
        for path, item in rows:
            if path.suffix not in (".py", ".pyi"):
                continue
            name = path.relative_to(root).as_posix()
            test = (
                path.stem.startswith("test_")
                or path.stem.endswith("_test")
                or "tests" in path.relative_to(root).parts
            )
            if count + len(item.calls) + len(item.symbols) > MAX_CALLS:
                stats["truncated"] = True
                break
            count += len(item.calls) + len(item.symbols)
            for key, start, _ in item.symbols:
                definitions[key].append(f"{name}:{start}")
            for caller, target, line in item.calls:
                reverse[target].append((caller, f"{name}:{line}", test))
    queue = deque([(symbol, 0)])
    seen = {symbol}
    edges = []
    tests = []
    while queue:
        target, level = queue.popleft()
        if level >= max(1, min(4, depth)):
            continue
        for caller, site, test in reverse[target]:
            if len(edges) >= MAX_EDGES:
                stats["truncated"] = True
                queue.clear()
                break
            edges.append(
                dict(
                    caller=caller,
                    target=target,
                    site=site,
                    depth=level + 1,
                    ambiguous=len(definitions[target]) != 1,
                )
            )
            if test:
                tests.append(site)
            if caller != "<module>" and caller not in seen:
                seen.add(caller)
                queue.append((caller, level + 1))
    if len(definitions[symbol]) > 12:
        stats["truncated"] = True
    return dict(definitions=definitions[symbol][:12], edges=edges, related_tests=tests, stats=stats)


@tool
async def impact_chain(symbol: str, depth: int = 3) -> str:
    """按简单符号名查找 Python 跨文件调用者和相关测试，最多四层。仅为候选，同名、别名与动态分派需核实。"""
    data = await asyncio.to_thread(
        impact,
        current_workspace.get(),
        getattr(current_turn.get(), "index_path", ""),
        symbol,
        depth,
    )
    return redact_secrets(json.dumps(data, ensure_ascii=False))


def apply(ctx):
    ctx.tools.register(impact_chain)


plugin = dict(name="preset/impact_graph", apply=apply, inject=["tools"])
