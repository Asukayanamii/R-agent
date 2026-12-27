"""只缓存符号位置，不缓存文件正文。Python 用 AST，其他语言用声明和词法引用。"""

import ast
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.agent.tools.common import rel, walk_files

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


@lru_cache(maxsize=1024)
def parse_file(path: Path, mtime: int, size: int):
    text = path.read_text(encoding="utf8", errors="replace")
    symbols, imports, refs = [], [], {}
    if path.suffix in (".py", ".pyi"):
        tree = ast.parse(text, filename=str(path))
        for item in ast.walk(tree):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.append((item.name, item.lineno, item.end_lineno or item.lineno))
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
    return Entry(sorted(symbols, key=lambda x: x[1]), imports, refs)


def explore(root, symbol="", limit=25):
    """输出相对路径、定义片段和候选调用点。重名跨模块引用需由调用方核实。"""
    entries, snippets, usages, dependencies = [], [], [], []
    skipped = 0
    candidates = [root] if root.is_file() else walk_files(root)
    for path in candidates:
        if path.suffix not in EXTENSIONS:
            continue
        try:
            stat = path.stat()
            if stat.st_size > 512 * 1024:
                skipped += 1
                continue
            item = parse_file(path, stat.st_mtime_ns, stat.st_size)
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
            if locations := item.references.get(symbol):
                usages.append(f"{name}:" + ",".join(map(str, sorted(set(locations))[:12])))
        except (OSError, ValueError, SyntaxError, RecursionError):
            skipped += 1
    if not symbol:
        return {"files": entries, "limit": limit, "skipped": skipped}
    return {
        "definitions": entries[:limit],
        "imports": sorted(set(dependencies))[:limit],
        "references": usages[:limit],
        "related_tests": [s for s in usages if "test" in s.lower()][:limit],
        "snippets": snippets,
        "skipped": skipped,
    }
