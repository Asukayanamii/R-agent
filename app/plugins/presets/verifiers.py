"""验证器扩展。自定义命令只从宿主配置读取。"""

import json
import os
import re
import shutil
import sys
from pathlib import Path

from langchain_core.tools import ToolException, tool

from app.agent.runtime import current_workspace
from app.agent.sandbox import READ, guard_path
from app.agent.turn import current_turn
from app.plugins.builtin.execution import Execution
from app.plugins.builtin.project import run


def failures(output):
    return set(re.findall(r"^(?:FAILED|ERROR) (\S+)", output, re.M))


class Verifiers:
    def __init__(self):
        self.baselines = {}
        self.custom = json.loads(os.getenv("R_AGENT_VERIFY_COMMANDS", "{}"))
        if not isinstance(self.custom, dict) or not all(
            Path(root).is_absolute()
            and isinstance(args, list)
            and 1 <= len(args) <= 30
            and all(isinstance(x, str) and x for x in args)
            for root, args in self.custom.items()
        ):
            raise ValueError("本机验证命令需要绝对项目路径和参数数组")

    def commands(self, root, original):
        checks = list(original)
        if (root / "pnpm-lock.yaml").is_file():
            checks = [
                [shutil.which("pnpm") or "pnpm", *cmd[1:]] if Path(cmd[0]).stem == "npm" else cmd
                for cmd in checks
            ]
        if (root / "go.mod").is_file():
            checks.extend([["go", "test", "./..."], ["go", "vet", "./..."]])
        if (root / "pom.xml").is_file():
            checks.append(["mvn", "test"])
        if any((root / name).is_file() for name in ("build.gradle", "build.gradle.kts")):
            checks.append(["gradle", "test"])
        for folder, cmd in self.custom.items():
            if Path(folder).resolve() == root.resolve():
                checks.append(cmd)
        return checks

    async def compare(self, execution, root, task, action, path):
        if action not in ("baseline", "compare", "focus"):
            raise ToolException("未知验证动作")
        key = (str(root), task)
        if action == "compare" and key not in self.baselines:
            raise ToolException("请在修改前记录基线")
        args = [
            "python" if getattr(sys, "frozen", False) else sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
        ]
        if action == "focus":
            candidate = guard_path(path, READ)
            if (
                not candidate.is_relative_to(root)
                or candidate.suffix != ".py"
                or not candidate.is_file()
            ):
                raise ToolException("仅接受工作区内 Python 测试文件")
            args.extend(["--", candidate.relative_to(root).as_posix()])
        result = await execution.check(run, root, args)
        failed = failures(result["output"])
        if result["code"] not in (0, 1) or (result["code"] and not failed):
            raise ToolException("无法可靠提取失败测试，请检查验证输出")
        before = self.baselines.get(key, set())
        if action == "baseline":
            self.baselines[key] = failed
            if len(self.baselines) > 64:
                self.baselines.pop(next(iter(self.baselines)))
        return dict(
            action=action,
            passed=result["code"] == 0,
            failures=sorted(failed)[:50],
            new=sorted(failed - before)[:50] if action == "compare" else [],
            resolved=sorted(before - failed)[:50] if action == "compare" else [],
        )


def apply(ctx):
    verifier = Verifiers()

    @tool
    async def regression_check(action: str, path: str = "") -> str:
        """经审批运行 pytest。修改前 baseline，修改后 compare，focus 指定测试文件。对照仅供诊断，最终仍需全面验证。"""
        turn = current_turn.get()
        if not turn or turn.review:
            raise ToolException("任务不可用")
        report = await verifier.compare(
            ctx.get("execution") or Execution(), current_workspace.get(), turn.task_id, action, path
        )
        return json.dumps(report, ensure_ascii=False)

    ctx.cleanup(ctx.get("approvals").require(regression_check.name), "verification:approval")
    ctx.provide("verifiers", verifier)
    ctx.tools.register(regression_check)


plugin = dict(name="preset/verifiers", apply=apply, inject=["tools", "approvals"])
