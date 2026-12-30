"""只缓存符号位置，不缓存文件正文。Python 用 AST，其他语言用声明和词法引用。"""

import ast
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

from app.agent.sandbox import scan_policy
from app.agent.tools.common import rel, walk_files
from app.agent.turn import current_turn
from app.common.directory_signal import DirectorySignal

EXTENSIONS = {
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".java",
    ".go",
    ".rs",
    ".cpp",
    ".c",
    ".h",
}
DECL = re.compile(
    r"^\s*(?:(?:export|public|private|static|async|default|pub|abstract)\s+)*"
    r"(?:function|class|interface|enum|struct|type|func|fn|const|let)\s+(\w+)"
)
IDENT = re.compile(r"[^\W\d]\w*")


@dataclass
class Entry:
    symbols: list[tuple[str, int, int]]
    imports: list[str]
    references: dict[str, list[int]]
    calls: list[tuple[str, str, int]]


@lru_cache(maxsize=1024)
def parse_file(path: Path, mtime: int, size: int, change: int = 0):
    text = path.read_text(encoding="utf8", errors="replace")
    symbols, imports, refs, calls = [], [], {}, []
    if path.suffix in (".py", ".pyi"):
        tree = ast.parse(text, filename=str(path))
        for item in ast.walk(tree):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.append((item.name, item.lineno, item.end_lineno or item.lineno))
            elif isinstance(item, ast.Call):
                name = getattr(item.func, "id", None) or getattr(item.func, "attr", None)
                if name:
                    calls.append((name, item.lineno))
            elif isinstance(item, ast.Import):
                imports.extend(alias.name for alias in item.names)
            elif isinstance(item, ast.ImportFrom):
                imports.append("." * item.level + (item.module or ""))
            elif isinstance(item, (ast.Name, ast.Attribute)):
                key = item.id if isinstance(item, ast.Name) else item.attr
                refs.setdefault(key, []).append(item.lineno)
    else:
        for i, line in enumerate(text.splitlines(), 1):
            if match := DECL.match(line):
                symbols.append((match[1], i, i))
            for key in set(IDENT.findall(line)):
                refs.setdefault(key, []).append(i)
    owners = []
    ordered = sorted(symbols, key=lambda x: (x[1], -x[2]))
    edges = []
    pos = 0
    for target, line in sorted(calls, key=lambda x: x[1]):
        while pos < len(ordered) and ordered[pos][1] <= line:
            owners.append(ordered[pos])
            pos += 1
        while owners and owners[-1][2] < line:
            owners.pop()
        edges.append((owners[-1][0] if owners else "<module>", target, line))
    return Entry(ordered, imports, refs, edges)


def indexed(root, candidates, symbol, db_path, stats):
    """轮询候选路径，仅对新增或修改的文件解析。查询始终与本次沙箱允许的路径取交集。"""
    stamps = {}
    for path in candidates:
        if path.suffix not in EXTENSIONS:
            continue
        try:
            stat = path.stat()
            if stat.st_size > 512 * 1024:
                stats["skipped"] += 1
                continue
            stamps[path] = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
        except OSError:
            stats["skipped"] += 1
    stats["scanned"] = len(stamps)
    if not db_path:
        for path, stamp in stamps.items():
            try:
                yield path, parse_file(path, *stamp)
            except (OSError, ValueError, SyntaxError, RecursionError):
                stats["skipped"] += 1
        return
    scope = str(root)
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source(id INTEGER PRIMARY KEY,root TEXT,path TEXT,
        modified INTEGER,size INTEGER,changed INTEGER,entry TEXT, UNIQUE(root,path));
        CREATE TABLE IF NOT EXISTS posting(symbol TEXT,source_id INTEGER,
        PRIMARY KEY(symbol,source_id), FOREIGN KEY(source_id) REFERENCES source(id) ON DELETE CASCADE);
        CREATE INDEX IF NOT EXISTS post_source ON posting(source_id);
        PRAGMA foreign_keys=ON;
        """)
        old = {
            Path(p): (i, (m, s, c))
            for i, p, m, s, c in db.execute(
                "SELECT id,path,modified,size,changed FROM source WHERE root=?", (scope,)
            )
        }
        updates = []
        for path, stamp in stamps.items():
            if path in old and old[path][1] == stamp:
                continue
            try:
                entry = parse_file(path, *stamp)
                updates.append((path, stamp, entry))
            except (OSError, ValueError, SyntaxError, RecursionError):
                stats["skipped"] += 1
        removed = [(i,) for path, (i, st) in old.items() if stamps.get(path) != st]
        stats.update(reparsed=len(updates), removed=len(set(old) - set(stamps)))
        with db:
            db.executemany(
                "DELETE FROM source WHERE id=? AND root=?", ((i, scope) for (i,) in removed)
            )
            for path, stamp, item in updates:
                cur = db.execute(
                    "INSERT OR REPLACE INTO source(root,path,modified,size,changed,entry) VALUES(?,?,?,?,?,?)",
                    (scope, str(path), *stamp, json.dumps(asdict(item), ensure_ascii=False)),
                )
                names = set(item.references) | {s for s, a, b in item.symbols}
                db.executemany(
                    "INSERT INTO posting VALUES(?,?)", ((n, cur.lastrowid) for n in names)
                )
        sql = "SELECT path,entry FROM source WHERE root=?"
        args = [scope]
        if symbol:
            sql += " AND id IN (SELECT source_id FROM posting WHERE symbol=?)"
            args.append(symbol)
        for p, data in db.execute(sql + " ORDER BY path", args):
            path = Path(p)
            if path in stamps:
                yield path, Entry(**json.loads(data))


@lru_cache(maxsize=6)
def _paths(root):
    return DirectorySignal(root), []


def source_paths(root):
    """仅复用源文件路径。每次都按当前沙箱复核父目录、链接和文件。"""
    signal, paths = _paths(root)
    if signal.changed() or not paths:
        paths[:] = [p for p in walk_files(root) if p.suffix in EXTENSIONS]
        return paths
    can_scan = scan_policy(root)
    checked = {root: True}

    def allowed(folder):
        if folder not in checked:
            checked[folder] = allowed(folder.parent) and can_scan(folder)
        return checked[folder]

    return (p for p in paths if allowed(p.parent) and can_scan(p))


_locks = [Lock() for _ in range(32)]


@contextmanager
def source_entries(root, db_path, stats):
    """在同一把工作区锁内消费全量索引，提前停止也会关闭游标。"""
    with _locks[hash(root) % len(_locks)]:
        with closing(indexed(root, source_paths(root), "", db_path, stats)) as rows:
            yield rows


def explore(root, symbol="", limit=25, db_path=None):
    # 避免同一工作区并发预热时重复解析、交错写入失效条目。
    with _locks[hash(root) % len(_locks)]:
        return _query(root, symbol, limit, db_path)


def _query(root, symbol="", limit=25, db_path=None):
    """输出相对路径、定义片段和候选调用点。重名跨模块引用需由调用方核实。"""
    entries, snippets, usages, dependencies = [], [], [], []
    stats = {"skipped": 0}
    callers, callees, affected = [], [], set()
    candidates = [root] if root.is_file() else source_paths(root)
    if db_path is None:
        db_path = getattr(current_turn.get(), "index_path", "")
    for path, item in indexed(root, candidates, symbol, db_path, stats):
        try:
            name = rel(path)
            if not symbol:
                entries.append(f"{name} " + ", ".join(f"{s}@{a}" for s, a, _ in item.symbols[:18]))
                if len(entries) >= limit:
                    break
                continue
            matches = [(s, a, b) for s, a, b in item.symbols if symbol == s]
            if matches:
                lines = path.read_text(encoding="utf8", errors="replace").splitlines()
                for s, a, b in matches[:limit]:
                    entries.append(f"{name}:{a}-{b} {s}")
                    if len(snippets) < 4:
                        excerpt = "\n".join(
                            f"{n} {lines[n - 1][:260]}"
                            for n in range(a, min(b, a + 29, len(lines)) + 1)
                        )
                        snippets.append(f"{name}:{a}\n{excerpt}")
                dependencies.extend(item.imports)
            for caller, callee, line in item.calls:
                if callee == symbol:
                    callers.append(f"{name}:{line} {caller}")
                if caller == symbol:
                    callees.append(f"{name}:{line} {callee}")
            if matches or symbol in item.references:
                affected.add(name)
            if locations := item.references.get(symbol):
                usages.append(f"{name}:" + ",".join(map(str, sorted(set(locations))[:12])))
        except (OSError, ValueError, SyntaxError, RecursionError):
            stats["skipped"] += 1
    if not symbol:
        return {"files": entries, "limit": limit, **stats}
    return {
        "definitions": entries[:limit],
        "imports": sorted(set(dependencies))[:limit],
        "references": usages[:limit],
        "related_tests": [s for s in usages if "test" in s.lower()][:limit],
        "snippets": snippets,
        "callers": callers[:limit],
        "callees": callees[:limit],
        "affected_files": sorted(affected)[:limit],
        **stats,
    }
