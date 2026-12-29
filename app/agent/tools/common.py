"""
工具共用的路径展示、文件遍历、输出截断与**密钥遮蔽**。

**路径检查不在这里**——越界与受保护路径的判定在 `app.agent.sandbox`，
因为那需要触发 interrupt 征求授权，属于会话级行为。
"""

import os
import re
from pathlib import Path
from typing import NoReturn

from langchain_core.tools import ToolException

from app.agent.runtime import workspace_relative

MAX_BYTES = 50 * 1024
MAX_LINES = 2000

SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH)", re.IGNORECASE)
"""按名字认密钥：`LLM_API_KEY` / `GITHUB_TOKEN` / `AWS_SECRET_ACCESS_KEY` …。"""

SECRET_MIN_LEN = 8
"""太短的值不当密钥——否则 `AUTH=1` 会把正文里所有 "1" 都抹掉。"""


def execution_env(source=None):
    """项目脚本不需要继承本机模型提供方的凭据。"""
    source = os.environ if source is None else source
    return {k:v for k,v in source.items() if not (
        k.upper().startswith(("LLM_", "R_AGENT_DEV_", "DEEPSEEK_", "OPENAI_", "ANTHROPIC_"))
        and SECRET_NAME.search(k)
    )}


def redact_secrets(text: str) -> str:
    """
    把"看起来是密钥"的环境变量值从工具输出里抹掉。

    动机是真实的：模型一句 `env | grep …` 就能把 `LLM_API_KEY` 打进对话——密钥进了会话记录、
    也随每次请求发给模型服务（实测还会被网关以 400 拒掉，整轮对话当场断）。
    `read`/`grep` 对 `.env` 有硬阻断，`env`、`echo $X`、`set` 这些没有；在**出口**兜一次最省事，
    覆盖所有工具，也不用去枚举绕法。
    """
    if not text:
        return text
    out = text
    for name, value in os.environ.items():
        if len(value) < SECRET_MIN_LEN or not SECRET_NAME.search(name):
            continue
        if value in out:
            out = out.replace(value, f"«已隐去 {name}»")
    return out


def fail(message: str) -> NoReturn:
    """
    工具"没做成"时抛这个：文件不存在、沙箱拒绝、命令非零退出、参数不合法……

    返回值表示**做成了**，结果就是这个（包括"没有匹配"这类空结果）。
    分开之后：模型收到的那句话不变，而 ToolMessage 会带上 `status=error`——
    前端把卡片标成"失败"，历史恢复出来也还是"失败"。
    """
    raise ToolException(message)


SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".idea",
    ".vscode",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}


def rel(path: Path) -> str:
    """展示用：相对当前工作区的路径。实现见 runtime.workspace_relative。"""
    return workspace_relative(path)


def looks_binary(path: Path, sniff: int = 8192) -> bool:
    try:
        with path.open("rb") as handle:
            return b"\x00" in handle.read(sniff)
    except OSError:
        return True


def walk_files(root: Path, limit: int = 20000):
    """遍历文件，跳过噪音目录，目录名与文件名都排序以保证结果稳定。"""
    seen = 0
    from app.agent.sandbox import scan_policy
    can_scan = scan_policy(root)

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS and can_scan(Path(dirpath) / name))
        for name in sorted(filenames):
            seen += 1
            if seen > limit:
                return
            candidate = Path(dirpath) / name
            if can_scan(candidate):
                yield candidate


def clip_bytes(text: str, limit: int = MAX_BYTES) -> tuple[str, int]:
    """按字节裁到上限，返回 (文本, 丢弃的字节数)。"""
    encoded = text.encode("utf-8", "ignore")
    if len(encoded) <= limit:
        return text, 0
    return encoded[:limit].decode("utf-8", "ignore"), len(encoded) - limit


def truncate_head(text: str, more: str = "") -> str:
    """保留开头（读文件用），并说明后面还有内容。"""
    lines = text.split("\n")
    dropped_lines = 0
    if len(lines) > MAX_LINES:
        dropped_lines = len(lines) - MAX_LINES
        lines = lines[:MAX_LINES]
    out = "\n".join(lines)

    out, dropped_bytes = clip_bytes(out)

    if not (dropped_lines or dropped_bytes):
        return out

    tail = f" {more}" if more else ""
    return f"{out}\n[已截断，后面还有内容。{tail}]"


def truncate_tail(text: str, already_dropped: int = 0) -> str:
    """保留结尾（命令输出用）——排错时最近的输出更有用。"""
    lines = text.split("\n")
    dropped_lines = 0
    if len(lines) > MAX_LINES:
        dropped_lines = len(lines) - MAX_LINES
        lines = lines[-MAX_LINES:]
    out = "\n".join(lines)

    dropped_total = already_dropped
    encoded = out.encode("utf-8", "ignore")
    if len(encoded) > MAX_BYTES:
        dropped_total += len(encoded) - MAX_BYTES
        out = encoded[-MAX_BYTES:].decode("utf-8", "ignore")

    if not (dropped_lines or dropped_total):
        return out

    dropped = " 与 ".join(
        part
        for part in (
            f"{dropped_lines} 行" if dropped_lines else "",
            f"{dropped_total} 字节" if dropped_total else "",
        )
        if part
    )
    return (
        f"[输出过大，已丢弃开头的 {dropped}，以下仅为末尾部分。"
        f"需要完整内容请把命令输出重定向到文件后再分段读取]\n{out}"
    )
