"""收集静态调用点。不推断动态分派或别名。"""

import ast
import asyncio
import json
from collections import defaultdict, deque
from functools import lru_cache
from pathlib import Path

from langchain_core.tools import tool

from app.agent.runtime import current_workspace
from app.agent.tools.common import redact_secrets
from app.agent.turn import current_turn
from app.plugins.builtin.project.index import source_entries

MAX_CALLS = 50000
MAX_EDGES = 48


@lru_cache(maxsize=256)
def enrich(path, stamp, reader):
    aliases = {}
    definitions = []
    calls = []
    if path.suffix in (".py", ".pyi"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.asname:
                        aliases[alias.asname] = alias.name
            elif isinstance(node, ast.ClassDef):
                for base in node.bases:
                    target = getattr(base, "id", None) or getattr(base, "attr", None)
                    if target:
                        calls.append((node.name, target, node.lineno))
    elif reader:
        for kind, line, name in reader(path.suffix, path.read_bytes()):
            if kind == "symbol":
                definitions.append((name, line, line))
            if kind == "call":
                owner, _, target = name.partition(" -> ")
                calls.append((owner, target, line))
    return aliases, definitions, calls


def impact(root, db_path, symbol, depth, reader=None):
    if not symbol.isidentifier() or len(symbol) > 160:
        raise ValueError("请填写一个简单符号名")
    reverse = defaultdict(list)
    definitions = defaultdict(list)
    stats = dict(skipped=0, truncated=False)
    count = 0
    with source_entries(root, db_path, stats) as rows:
        for path, item in rows:
            python = path.suffix in (".py", ".pyi")
            if not python and (not reader or path.suffix not in (".js", ".ts", ".tsx", ".jsx")):
                continue
            try:
                st = path.stat()
                if st.st_size > 512 * 1024:
                    continue
                aliases, defs, calls = enrich(
                    path, (st.st_mtime_ns, st.st_size, st.st_ctime_ns), reader
                )
            except (OSError, ValueError, ImportError, TypeError, SyntaxError, RecursionError):
                stats["skipped"] += 1
                continue
            if python:
                defs = item.symbols
                calls = [*item.calls, *calls]
            name = path.relative_to(root).as_posix()
            test = (
                path.stem.startswith("test_")
                or path.stem.endswith(("_test", ".spec", ".test"))
                or "tests" in path.relative_to(root).parts
            )
            if count + len(calls) + len(defs) > MAX_CALLS:
                stats["truncated"] = True
                break
            count += len(calls) + len(defs)
            for key, start, _ in defs:
                definitions[key].append(f"{name}:{start}")
            for caller, target, line in calls:
                resolved = aliases.get(target, target)
                reverse[resolved].append((caller, f"{name}:{line}", test, target))
    queue = deque([(symbol, 0)])
    seen = {symbol}
    edges = []
    tests = []
    while queue:
        target, level = queue.popleft()
        if level >= max(1, min(4, depth)):
            continue
        for caller, site, test, local in reverse[target]:
            if len(edges) >= MAX_EDGES:
                stats["truncated"] = True
                queue.clear()
                break
            edges.append(
                dict(
                    caller=caller,
                    target=target,
                    site=site,
                    local=local,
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
    """按简单符号名查找 Python 和可选 JS/TS 引用、继承及相关测试，最多四层。仅为候选，同名、别名与动态分派需核实。"""
    turn = current_turn.get()
    services = getattr(getattr(turn, "journal", None), "services", lambda name: None)
    data = await asyncio.to_thread(
        impact,
        current_workspace.get(),
        getattr(current_turn.get(), "index_path", ""),
        symbol,
        depth,
        services("syntax_reader"),
    )
    if lsp := services("language_server"):
        data["language_symbols"] = await symbols(lsp, current_workspace.get(), symbol)
    return redact_secrets(json.dumps(data, ensure_ascii=False))


async def symbols(client, root, symbol):
    """可选 LSP 客户端由可信插件提供。只返回允许读取的工作区位置。"""
    from app.agent.sandbox import scan_policy

    allowed = scan_policy(root)
    hits = []
    try:
        async with asyncio.timeout(3):
            rows = await client.request("workspace/symbol", {"query": symbol})
        for row in (rows or [])[:100]:
            if row["name"] != symbol:
                continue
            loc = row["location"]
            path = Path.from_uri(loc["uri"])
            if (
                path.is_relative_to(root)
                and ".." not in path.parts
                and all(
                    allowed(p)
                    for p in (
                        path,
                        *[p for p in path.parents if p.is_relative_to(root) and p != root],
                    )
                )
            ):
                hits.append(
                    f"{path.relative_to(root).as_posix()}:{int(loc['range']['start']['line']) + 1}"
                )
    except Exception:
        return []
    return hits[:12]


def apply(ctx):
    ctx.tools.register(impact_chain)


plugin = dict(name="preset/impact_graph", apply=apply, inject=["tools"])
