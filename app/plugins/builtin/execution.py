"""工程验证运行策略。受限模式不执行宿主工程脚本。"""

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from app.agent.tools.common import walk_files
from app.common.exceptions import InvalidInput

logger = logging.getLogger(__name__)


def grant(source, workspace, tool=None):
    raw = os.environ.get("R_AGENT_STDIO_GRANTS")
    if raw is None:
        return
    try:
        item = json.loads(raw)[source]
        if (
            item["expires"] > time.time()
            and Path(item["root"]).is_absolute()
            and Path(workspace).resolve() == Path(item["root"]).resolve()
            and isinstance(item["tools"], list)
            and (tool is None or tool in item["tools"])
        ):
            return
    except (KeyError, ValueError, TypeError, OSError):
        pass
    logger.warning("外部工具授权缺失或过期")
    raise InvalidInput("请核对外部工具的来源、工作区、名称和授权期限")


def stage(root, target):
    total = 0
    for i, path in enumerate(walk_files(root, limit=sys.maxsize)):
        if i >= 20000 or not path.is_file():
            raise InvalidInput("工程文件数量或类型不支持隔离复制")
        total += path.stat().st_size
        if total > 256 * 1024 * 1024:
            raise InvalidInput("工程快照超过 256 MiB")
        dest = target / path.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)


class Execution:
    def __init__(self):
        self.mode = os.getenv("R_AGENT_VERIFY_MODE", "host")
        self.image = os.getenv("R_AGENT_VERIFY_IMAGE", "")

    async def check(self, run, root, args):
        logger.info("工程验证模式 %s", self.mode)
        if self.mode == "host":
            return await run(root, args, 180)
        if (
            self.mode != "container"
            or not re.fullmatch(r"[a-z0-9./_-]+@sha256:[a-f0-9]{64}", self.image)
            or self.image.startswith("-")
        ):
            raise InvalidInput("验证模式无效或缺少固定摘要的本地镜像")
        docker = shutil.which("docker")
        if not docker:
            raise InvalidInput("隔离运行时不可用，未执行工程命令")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            if "," in str(path) or path.is_relative_to(root.resolve()):
                raise InvalidInput("临时目录不适合隔离复制")
            await asyncio.to_thread(stage, root, path)
            name = "ragent-" + uuid4().hex
            program = "python" if args[0] == sys.executable else Path(args[0]).stem
            command = [
                docker,
                "run",
                "--rm",
                "--pull=never",
                "--name",
                name,
                "--network=none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--memory=1g",
                "--cpus=2",
                "--pids-limit=128",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,size=128m",
                "--mount",
                f"type=bind,src={path},dst=/project",
                "--workdir",
                "/project",
                "--entrypoint",
                program,
                self.image,
                *args[1:],
            ]
            try:
                return await run(path, command, 180)
            except BaseException:
                try:
                    await run(path, [docker, "rm", "-f", name], 10)
                except Exception:
                    logger.warning("请核对隔离容器是否已退出 %s", name)
                raise


def apply(ctx):
    ctx.provide("execution", Execution())


plugin = dict(name="builtin/execution", apply=apply)
