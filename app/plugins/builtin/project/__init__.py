"""工作区组合工具。查询不执行仓库脚本，运行项目测试前单独确认。"""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from uuid import uuid4

from langchain_core.tools import tool

from app.agent.runtime import current_workspace
from app.agent.sandbox import READ, guard_path
from app.agent.tools.bash import drain, kill_tree
from app.agent.tools.common import fail, redact_secrets, truncate_head, truncate_tail
from app.common.exceptions import InvalidInput, SandboxDenied

from .index import explore
from .team import team_tool

PLUGIN_ID = "builtin/project"


async def run(root, args, timeout=25, env=None):
    from app.agent.tools.common import execution_env

    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=root,
        env=execution_env(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=sys.platform != "win32",
    )
    chunks, stats = [], {"total": 0, "dropped": 0}
    try:
        async with asyncio.timeout(timeout):
            await drain(proc, chunks, stats)
            await proc.wait()
    except BaseException:
        kill_tree(proc)
        await proc.wait()
        raise
    text = truncate_tail(b"".join(chunks).decode("utf8", "replace"), stats["dropped"])
    return {"code": proc.returncode, "output": redact_secrets(text)}


def local_git_env():
    # 只对本地查询/工作树操作去掉父进程注入的仓库位置和临时配置。
    # Windows 子进程可能丢失值为空的 GIT_CONFIG_VALUE_n。
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    return env


async def git(root, *args):
    return await run(
        root,
        [
            "git",
            "--no-pager",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        env=local_git_env(),
    )


async def inspect_repo(root, count=6):
    if not (root / ".git").exists():
        fail("请选择 Git 仓库根目录")
    commands = {
        "status": ("status", "--short", "--branch"),
        "log": ("log", "-n", str(min(30, max(1, count))), "--oneline"),
        "unstaged": ("diff", "--no-ext-diff", "--stat"),
        "staged": ("diff", "--no-ext-diff", "--cached", "--stat"),
    }
    results = await asyncio.gather(*(git(root, *args) for args in commands.values()))
    return {name: value["output"][:9000] for name, value in zip(commands, results)}


async def create_worktree(workspace):
    root = Path(workspace).resolve()
    if not (root / ".git").exists():
        raise InvalidInput("工作区需要是 Git 仓库根目录")
    destination = root.with_name(f"{root.name}-task-{uuid4().hex[:10]}")
    result = await git(root, "worktree", "add", "--detach", str(destination), "HEAD")
    if result["code"]:
        raise InvalidInput(result["output"])
    return str(destination)


def render(result):
    return truncate_head(json.dumps(result, ensure_ascii=False, indent=2))


@tool
async def git_inspect(count: int = 6) -> str:
    """一次查询 Git 分支、状态、暂存与未暂存差异统计及最近提交，不修改仓库。"""
    return render(await inspect_repo(current_workspace.get(), count))


async def lookup(symbol, path, limit):
    try:
        root = guard_path(path, READ)
    except SandboxDenied as exc:
        fail(str(exc))
    if not root.exists():
        fail("找不到索引路径")
    return await asyncio.to_thread(explore, root, symbol.strip(), min(max(1, limit), 100))


@tool
async def explore_code(symbol: str = "", path: str = ".", limit: int = 25) -> str:
    """项目地图。按符号查定义片段、导入、同名引用和相关测试。Python 用 AST，其他语言近似匹配。"""
    return render(await lookup(symbol, path, limit))


@tool
async def get_symbol(symbol: str, path: str = ".") -> str:
    """给定类名或函数名，一次返回定义位置、源码片段与候选调用处。"""
    return render(await lookup(symbol, path, 40))


def query_tool(name, description, keys):
    @tool(name, description=description)
    async def query(symbol: str, path: str = ".", limit: int = 25) -> str:
        if not symbol.strip():
            fail("请提供符号名")
        data = await lookup(symbol, path, limit)
        return render({key: data[key] for key in keys})

    return query


@tool
async def project_map(path: str = ".", limit: int = 40) -> str:
    """列出源文件及顶层符号，按需更新项目索引。"""
    return render(await lookup("", path, limit))


QUERIES = [
    project_map,
    query_tool("find_definition", "按名称查找可能的定义和源码片段。", ["definitions", "snippets"]),
    query_tool("find_references", "按名称定位候选引用。", ["references"]),
    query_tool(
        "call_hierarchy",
        "列出 Python 函数的直接调用者和被调用者，按名称匹配。",
        ["callers", "callees"],
    ),
    query_tool(
        "impact_analysis",
        "列出符号变更可能触及的文件、直接调用与相关测试。",
        ["affected_files", "callers", "related_tests"],
    ),
    query_tool("related_tests", "按符号的同名引用关联测试。", ["related_tests"]),
]


async def verify(root, *, execution=None, verifiers=None):
    from app.plugins.builtin.execution import Execution
    from app.agent.turn import current_turn
    turn = current_turn.get()
    services = getattr(getattr(turn, "journal", None), "services", None)
    execution = execution or (services("execution") if services else None) or Execution()
    checks = []
    if (
        (root / "pytest.ini").exists()
        or (root / "tests").is_dir()
        and any((root / "tests").glob("*.py"))
    ):
        checks.append(
            [
                sys.executable if not getattr(sys, "frozen", False) else "python",
                "-m",
                "pytest",
                "-q",
            ]
        )
    if (root / "package.json").is_file():
        scripts = json.loads((root / "package.json").read_text(encoding="utf8")).get("scripts", {})
        checks.extend(
            [
                [shutil.which("npm") or "npm", "run", name]
                for name in ("test", "build")
                if name in scripts
            ]
        )
    if (root / "Cargo.toml").is_file():
        checks.append(["cargo", "test"])
    verifiers = verifiers or (services("verifiers") if services else None)
    if verifiers:
        checks = verifiers.commands(root, checks)
    if not checks:
        fail("未识别测试或构建脚本")
    reports = []
    for args in checks:
        report = await execution.check(run, root, args)
        reports.append({"command": args, **report})
        if report["code"]:
            fail(truncate_tail(render(reports)))
    return reports


@tool
async def verify_changes() -> str:
    """识别 pytest、npm test/build、cargo test。确认后按顺序运行，失败即停。"""
    return render(await verify(current_workspace.get()))


@tool
async def run_workflow(symbol: str = "", check: bool = False) -> str:
    """代码审查流程。查询 Git 状态、定位符号和测试，可选 check 在用户确认后运行项目验证。"""
    root = current_workspace.get()
    result = {"git": await inspect_repo(root)}
    result["code"] = await lookup(symbol, ".", 25)
    if check:
        result["verification"] = await verify(root)
    return render(result)


def apply(ctx):
    from app.agent.prompt_view import discover_tools, recall_result
    ctx.tools.register(discover_tools)
    ctx.tools.register(recall_result)
    ctx.tools.register(team_tool(ctx))
    for fn in (git_inspect, explore_code, get_symbol, verify_changes, run_workflow, *QUERIES):
        ctx.tools.register(fn)


plugin = dict(name=PLUGIN_ID, apply=apply, inject=["tools", "model"])
