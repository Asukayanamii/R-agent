"""
路径沙箱：工具执行前检查目标路径，必要时用 interrupt 征求用户授权。

分层与 Pi 的社区沙箱 pi-sandbox 一致——**进程内能拦的用检查加提示，拦不住的交给 OS**：

- `read` / `write` / `edit` / `ls` / `find` / `grep` 走这套检查
- `bash` **不在覆盖范围内**：一条 `cd /` 就出去了。真隔离只能来自 OS 或容器，
  进程内检查做不到。别把这里的限制误当成安全边界。

**信任边界是工作区**（`app.agent.runtime.current_workspace`），不是会话。
同一个工作区的所有对话共享同一份授权；换工作区就是换了一层边界。

四种结果：

1. 工作区内且未命中禁区  → 直接放行
2. 命中 deny 列表        → **硬阻断，永不提示**。绝对禁区不能靠"点允许"绕过
3. 受信只读根内、且是读  → 直接放行（应用自己配的库，见 `_trusted_read_roots`）
4. 工作区外              → **interrupt 询问**，四个选项见 `OPTIONS`

授权有三层来源，逐层查找：

| 层 | 存哪 | 生效范围 |
| --- | --- | --- |
| 本次运行 | 内存 | 本工作区，进程重启即失效 |
| 工作区 | `<工作区>/.r-agent/sandbox.json` | 本工作区，持久 |
| 全局 | `~/.r-agent/sandbox.json` | 所有工作区，持久 |

授权只存在内存与上述文件里，**agent 读不到也改不了**——边界必须对 agent 不透明，
否则它会学着去探测它。
"""

import json
import logging
import os
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from langgraph.types import interrupt

from app.agent.runtime import current_workspace, workspace_relative
from app.common.config import CONFIG_DIR, PROJECT_ROOT, SKILLS_DIR, SKILLS_ENABLED
from app.common.exceptions import SandboxDenied

logger = logging.getLogger(__name__)

READ = "read"
WRITE = "write"

CONFIG_FILE = "sandbox.json"

# 绝对禁区：命中即硬阻断，永不提示。规则按"最坏情况"设，宁可多拦。
#
# 读写列表刻意不完全相同：
# - 读没有 `.env.*`，因为 `.env.example` 这类模板是给人看和抄的
# - 写多了 `.env.*`，因为 `.env.production` 之类的真实配置不该被改
#
# `data/` 同时进两个列表：那里面是应用自己的会话库，能读就能 grep 出别的会话内容。
# `.git/` 同理——`config` 里的 remote URL 可能带 token。
_SECRETS = (".env", "*.pem", "*.key", "*id_rsa*")
DENY_READ = _SECRETS + (".git", ".git/*", "data", "data/*")
DENY_WRITE = _SECRETS + (".env.*", ".git", ".git/*", "data", "data/*")


@dataclass(frozen=True)
class SandboxPolicy:
    """沙箱**策略**（可换的那一半）：禁区名单、受信只读根、工作区外是否询问。

    机制（判定顺序、授权文件与硬阻断、`interrupt` 通道）留在这个模块里，不随策略变；
    策略由 `builtin/sandbox` 插件装载时安装（`use_policy`）、卸载时还原——
    **默认值就是改造前的行为**（禁区取自 `.env` 无关的常量，受信根 = `SKILLS_DIR`）。
    """

    deny_read: tuple[str, ...] = DENY_READ
    deny_write: tuple[str, ...] = DENY_WRITE
    trusted_read_roots: tuple[str, ...] = ()
    ask: bool = True
    """工作区外是弹卡片询问；`False` = 直接拒绝（收紧类，适合无人值守部署）。"""

    @classmethod
    def from_mapping(cls, mapping: dict | None) -> 'SandboxPolicy':
        """把插件配置（已过 schema 校验）归一化成策略对象。"""
        options = dict(mapping or {})
        return cls(
            deny_read=tuple(str(item) for item in options.get('deny_read') or DENY_READ),
            deny_write=tuple(str(item) for item in options.get('deny_write') or DENY_WRITE),
            trusted_read_roots=tuple(
                str(item) for item in options.get('trusted_read_roots') or ()
            ),
            ask=bool(options.get('ask', True)),
        )


_policy = SandboxPolicy()
"""当前策略。默认 = 改造前行为；`builtin/sandbox` 插件在装载时替换它。"""


def current_policy() -> SandboxPolicy:
    return _policy


def use_policy(policy: SandboxPolicy) -> SandboxPolicy:
    """安装一份策略，返回**旧的那份**（调用方据此在卸载时还原）。"""
    global _policy
    previous = _policy
    _policy = policy
    logger.info(
        "沙箱策略已更新：禁区 %d/%d 条，受信根 %d 个，工作区外%s",
        len(policy.deny_read),
        len(policy.deny_write),
        len(policy.trusted_read_roots),
        "询问" if policy.ask else "直接拒绝",
    )
    return previous

REFUSE = "拒绝"
ALLOW_ONCE = "允许（本次运行有效）"
REMEMBER_WORKSPACE = "记住（仅此工作区）"
REMEMBER_GLOBAL = "记住（所有工作区）"
OPTIONS = (REFUSE, ALLOW_ONCE, REMEMBER_WORKSPACE, REMEMBER_GLOBAL)

MODE_TEXT = {READ: "读取", WRITE: "写入"}


@dataclass
class _Grant:
    """一组已授权的路径。"""

    read_paths: set[Path] = field(default_factory=set)
    write_paths: set[Path] = field(default_factory=set)

    def covers(self, path: Path, mode: str) -> bool:
        # 写权限隐含读权限，与 pi-sandbox 一致
        roots = self.write_paths if mode == WRITE else self.read_paths | self.write_paths
        return any(path == root or root in path.parents for root in roots)


def _workspace() -> Path:
    return current_workspace.get()


def _label(path: Path) -> str:
    return workspace_relative(path)


def _definition_file() -> Path:
    return Path.home() / CONFIG_DIR / CONFIG_FILE


def _workspace_file() -> Path:
    return _workspace() / CONFIG_DIR / CONFIG_FILE


def _trust_file() -> Path:
    """工作区插件授权清单（§5.1 / 与 `app/plugins/discover.py` 的 TRUST_FILE 同一份约定）。"""
    return _workspace() / CONFIG_DIR / "plugins.json"


def _auth_files() -> tuple[Path, ...]:
    """授权文件的绝对路径（全局 + 当前工作区的沙箱授权 + 插件授权），供 `_denied` 精确命中。"""
    return (
        _definition_file().resolve(),
        _workspace_file().resolve(),
        _trust_file().resolve(),
    )


def _load(path: Path) -> _Grant:
    """从配置文件读取已记住的授权。文件不存在或损坏都不该让工具崩掉。"""
    grant = _Grant()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return grant
    if not isinstance(raw, dict):
        return grant
    for key, target in (("allow_read", grant.read_paths), ("allow_write", grant.write_paths)):
        for item in raw.get(key) or []:
            if isinstance(item, str) and item.strip():
                target.add(Path(item).expanduser().resolve())
    return grant


def _save(path: Path, grant: _Grant) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "allow_read": sorted(item.as_posix() for item in grant.read_paths),
        "allow_write": sorted(item.as_posix() for item in grant.write_paths),
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


_memory: dict[Path, _Grant] = {}
_global: _Grant | None = None


def _global_grant() -> _Grant:
    global _global
    if _global is None:
        _global = _load(_definition_file())
    return _global


def _workspace_grant(workspace: Path) -> _Grant:
    """工作区授权 = 内存里本次运行加的 + 文件里记住的。"""
    grant = _memory.get(workspace)
    if grant is None:
        grant = _load(workspace / CONFIG_DIR / CONFIG_FILE)
        _memory[workspace] = grant
    return grant


def _covers(path: Path, mode: str) -> bool:
    return _workspace_grant(_workspace()).covers(path, mode) or _global_grant().covers(
        path, mode
    )


def _denied(path: Path, mode: str, protected=None) -> bool:
    # 授权文件是"禁区中的禁区"，按绝对路径精确命中，不走名字模式：
    # - 读：边界必须对 agent 不透明——它能读到自己的授权文件，就会学着去探测/绕过；
    # - 写：写进去**当场不生效**（内存缓存优先），重启后却被采纳——一条真实的
    #   持久化越权路径，比"读"更危险；插件授权清单同理（写它 = 自己批准自己的插件）。
    if path in (protected if protected is not None else _auth_files()):
        return True
    policy = current_policy()
    patterns = policy.deny_write if mode == WRITE else policy.deny_read
    relative = _label(path)
    return any(
        fnmatch(relative, pattern) or fnmatch(path.name, pattern)
        for pattern in patterns
    )


def _remember(path: Path, mode: str, scope: str) -> None:
    """把授权写进对应层的配置文件。"""
    if scope == REMEMBER_GLOBAL:
        grant = _global_grant()
    else:
        grant = _workspace_grant(_workspace())
    (grant.write_paths if mode == WRITE else grant.read_paths).add(path)
    target = _definition_file() if scope == REMEMBER_GLOBAL else _workspace_file()
    _save(target, grant)


def absolute(raw: str) -> Path:
    """把参数路径绝对化。相对路径按**工作区**解析，不是按应用所在目录。"""
    candidate = Path(raw.strip() or ".").expanduser()
    workspace = _workspace()
    return (candidate if candidate.is_absolute() else workspace / candidate).resolve()


def _trusted_read_roots() -> tuple[Path, ...]:
    """
    受信只读根：应用自己配置的、**读**不需要授权的目录——全局技能库（`.env` 的 `SKILLS_DIR`）
    加上策略里补的那些（例如 `builtin/skillbook` 随包带的教学技能库）。

    技能是应用自己的库，不是用户临时授予的权限；模型照索引去读技能正文时每读一个就弹一次
    卡片，等于把技能功能做成不可用。写入仍然要授权，禁区优先级也仍高于它（见
    `guard_path` 的判断顺序）。
    """
    roots: list[Path] = []
    if SKILLS_ENABLED and SKILLS_DIR:
        try:
            roots.append(Path(SKILLS_DIR).resolve())
        except OSError:
            pass
    for raw in current_policy().trusted_read_roots:
        try:
            roots.append(Path(raw).expanduser().resolve())
        except OSError:
            continue
    return tuple(dict.fromkeys(roots))


def _in_trusted_read_root(path: Path) -> bool:
    return any(path == root or root in path.parents for root in _trusted_read_roots())


def scan_policy(root: Path):
    protected = _auth_files()
    return lambda candidate: can_scan(root, candidate, protected)


def can_scan(root: Path, path: Path, protected=None) -> bool:
    """递归工具逐项复核，不跟随指向搜索根之外的链接，也不在工作线程弹审批卡。"""
    try:
        if path.is_symlink() or path.is_junction():
            return False
        return path.is_relative_to(root) and not _denied(path, READ, protected)
    except OSError:
        return False


def guard_path(raw: str, mode: str) -> Path:
    """
    解析并检查路径。允许则返回绝对路径，否则抛 SandboxDenied。

    只有在**工作区之外**才会询问用户；工作区内的受保护路径是硬阻断。
    """
    target = absolute(raw)
    workspace = _workspace()

    if _denied(target, mode):
        logger.warning("沙箱硬阻断：%s %s", MODE_TEXT[mode], _label(target))
        raise SandboxDenied(
            f"{_label(target)} 是受保护路径，不允许{MODE_TEXT[mode]}。"
            "该限制是硬性的，无法通过授权绕过。"
        )

    if target == workspace or workspace in target.parents:
        # 工作区内：沙箱的常规路径，不打 INFO，免得把日志淹掉
        logger.debug("工作区内放行：%s %s", MODE_TEXT[mode], _label(target))
        return target

    if mode == READ and _in_trusted_read_root(target):
        logger.debug("受信只读根放行：%s", target.as_posix())
        return target

    if _covers(target, mode):
        logger.debug("命中已有授权：%s %s", MODE_TEXT[mode], _label(target))
        return target

    if not current_policy().ask:
        # 收紧类策略（无人值守部署）：工作区外一律拒绝，不弹卡片
        logger.warning("沙箱拒绝（策略不询问）：%s %s", MODE_TEXT[mode], _label(target))
        raise SandboxDenied(
            f"{_label(target)} 在工作区之外，而当前沙箱策略设置为不询问（ask=false），"
            f"不允许{MODE_TEXT[mode]}。"
        )

    logger.info(
        "请求授权：%s %s（工作区 %s）",
        MODE_TEXT[mode],
        target.as_posix(),
        workspace.as_posix(),
    )
    try:
        choice = interrupt(
            {
                "prompt": (
                    f"Agent 想{MODE_TEXT[mode]}工作区之外的路径：\n{target.as_posix()}\n"
                    f"当前工作区：{workspace.as_posix()}"
                ),
                "options": list(OPTIONS),
            }
        )
    except RuntimeError as exc:
        # 不在图的执行上下文里（直接调工具、跑测试、将来的 CLI），没地方弹卡片。
        # 这种情况下只能拒绝，并且要把原因说清楚，而不是漏一个 RuntimeError 出去。
        logger.warning("不在会话中，无法征求授权，直接拒绝：%s", target.as_posix())
        raise SandboxDenied(
            f"{target.as_posix()} 在当前工作区之外，"
            "且当前不在会话中，无法征求授权，已拒绝。"
        ) from exc

    if choice == REFUSE:
        logger.info("用户拒绝：%s %s", MODE_TEXT[mode], target.as_posix())
        raise SandboxDenied(f"用户拒绝了{MODE_TEXT[mode]} {target.as_posix()}")

    if choice == REMEMBER_GLOBAL:
        _remember(target, mode, REMEMBER_GLOBAL)
        logger.info("用户授权并记住（所有工作区）：%s %s", MODE_TEXT[mode], target.as_posix())
    elif choice == REMEMBER_WORKSPACE:
        _remember(target, mode, REMEMBER_WORKSPACE)
        logger.info("用户授权并记住（本工作区）：%s %s", MODE_TEXT[mode], target.as_posix())
    else:
        # 允许（本次运行有效）：只放进内存，不落盘
        entry = _workspace_grant(workspace)
        (entry.write_paths if mode == WRITE else entry.read_paths).add(target)
        logger.info("用户授权（本次运行有效）：%s %s", MODE_TEXT[mode], target.as_posix())

    return target
