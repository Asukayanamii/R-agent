"""仅指纹参与比对。禁止从受保护路径、链接和设备读取。"""

import hashlib
from pathlib import Path

from app.agent.sandbox import scan_policy

LIMIT = 1024 * 1024


def stamp(root, source):
    base = Path(root).resolve()
    rel = Path(source)
    if rel.anchor or not rel.parts or ":" in source:
        return ""
    allowed = scan_policy(base)
    path = base
    for part in rel.parts:
        path /= part
        if part.startswith(".") or part.rstrip(" .") != part or not allowed(path):
            return ""
    if not path.is_file() or path.stat().st_size > LIMIT:
        return ""
    with path.open("rb") as file:
        data = file.read(LIMIT + 1)
    return hashlib.sha256(data).hexdigest() if len(data) <= LIMIT else ""


def apply(ctx):
    ctx.provide("note_evidence", stamp)


plugin = dict(name="preset/note_evidence", apply=apply)
