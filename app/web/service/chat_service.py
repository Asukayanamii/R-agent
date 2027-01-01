"""
业务层：编排 Agent 执行与会话索引维护。

自己不碰 SQL（dao 的职责），也不碰图与 checkpointer（agent 的职责），
只负责"一轮对话之后要记录什么"这类业务规则。
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from app.agent.runner import AgentRunner
from app.agent.turn import Turn, current_turn
from app.agent.skills import find_skill, load_skills, render_skill_invocation
from app.common.config import PROJECT_ROOT
from app.common.exceptions import InvalidInput
from app.common.models.entities import ThreadRecord, WorkspaceRecord
from app.harness.events import (
    BrowseEntry,
    BrowseResponse,
    CompactionInfo,
    HistoryView,
    InterruptData,
    SkillInfo,
    SkillListResponse,
    ThreadSummary,
)

logger = logging.getLogger(__name__)

# 中断收尾任务的强引用：fire-and-forget 的任务可能被 GC 掉，得自己拿着
_settle_tasks: set[asyncio.Task] = set()


class ChatService:
    def __init__(
        self,
        runner: AgentRunner,
        index: Any,
        workspaces: Any,
        protocol: Any,
        skill_extra_roots: Any = None,
        runs: Any = None,
        services: Any = None,
    ) -> None:
        """`index` / `workspaces` 是 `builtin/store` 插件提供的服务（鸭子类型：不 import 插件）；
        `skill_extra_roots` 是**现取**插件技能库的可调用对象（`builtin/skillbook` 那类），
        这样 `/skills` 与 `/skill:<名字>` 与提示词里的索引看到的是同一批技能。"""
        self.runs = runs
        self.services = services or (lambda name: None)
        self.active: dict[str, Turn] = {}
        self.maintenance = set()
        self.center = None
        self._runner = runner
        self._index = index
        self._workspaces = workspaces
        # 事件构造走协议服务（`ctx.protocol`）：换 wire 形状时这层不改
        self._protocol = protocol
        self._skill_extra_roots = skill_extra_roots

    def _extra_skill_dirs(self) -> tuple[str, ...]:
        if self._skill_extra_roots is None:
            return ()
        try:
            return tuple(self._skill_extra_roots() or ())
        except Exception as error:  # noqa: BLE001 - 现取失败不该挡住技能列表
            logger.warning("技能库现取失败，按没有内置库处理：%s", error)
            return ()

    async def _stuck_reason(self, thread_id: str, workspace: str | None = None) -> str | None:
        """会话是否卡着（用于索引里的 pending 标记）。"""
        pending, dangling = await self._runner.inspect_state(thread_id, workspace)
        if pending:
            return "待确认"
        if dangling:
            return "有悬空工具调用"
        return None

    def _require_idle(self, thread_id):
        manager = self.services("preset_manager")
        if manager and manager.lock.locked():
            raise InvalidInput("正在切换插件，请稍后再试")
        if thread_id in self.active or thread_id in self.maintenance:
            raise InvalidInput('该会话仍在运行，请稍后再试')

    async def _observe(self, thread_id, stream, route='auto', *, resume=False):
        self._require_idle(thread_id)
        turn = Turn(thread_id, route)
        turn.projector = self.services("context_projector")
        turn.budget = self.services("budget")
        turn.fallback = self.services("model_fallback")
        if hasattr(self.runs, "append_shards"):
            turn.journal = self.runs
        db = getattr(self.runs, "path", None)
        if db and str(db) != ":memory:":
            turn.index_path = str(db) + ".symbols.db"
        self.active[thread_id] = turn
        try:
            if self.center:
                turn.gate = self.center.gates.get(thread_id)
                turn.review = bool(await self.center.rows("SELECT job FROM reviews WHERE job=?", thread_id))
                turn.memory = await self.center.prompt(await self._scope_workspace(thread_id))
            if self.runs is not None:
                try:
                    turn.guidance = await self.runs.guidance(thread_id)
                    if hasattr(self.runs, "performance"):
                        turn.router = self.services("adaptive_router")
                        turn.performance = await self.runs.performance(thread_id, **({"turn": turn} if turn.router else {}))
                except Exception:
                    logger.exception("读取建议失败，继续使用默认策略 thread=%s", thread_id)
                if resume:
                    turn.restore(await self.runs.continuation(thread_id))
            # ContextVar 只在驱动业务流时设置。SSE 的消费者可能交给另一个任务收尾。
            async with aclosing(stream):
                while True:
                    token = current_turn.set(turn)
                    try:
                        event = await anext(stream, None)
                    finally:
                        current_turn.reset(token)
                    if event is None:
                        break
                    turn.observe(event)
                    yield event
        except (asyncio.CancelledError, GeneratorExit):
            turn.status = 'cancelled'
            raise
        except Exception:
            turn.status = 'error'
            raise
        finally:
            try:
                if self.runs is not None:
                    try:
                        await self.runs.save(turn)
                    except Exception:
                        logger.exception("记录运行指标失败 thread=%s", thread_id)
                if self.center:
                    await self.center.finish(turn)
            except Exception:
                logger.exception("任务终态保存失败 thread=%s", thread_id)
            finally:
                self.active.pop(thread_id, None)

    async def stream(self, thread_id: str, message: str, route: str = 'auto') -> AsyncIterator[BaseModel]:
        """跑一轮普通对话：标题就用这条消息。"""
        stream = self._stream(thread_id, message=message, title=message)
        async with aclosing(self._observe(thread_id, stream, route)) as events:
            async for event in events:
                yield event

    async def stream_skill(
        self, thread_id: str, name: str, args: str = ""
    ) -> AsyncIterator[BaseModel]:
        """
        跑一轮"技能调用"（等价 `/skill:<name>`）。

        技能正文由服务端按该会话的工作区解析、渲染成一条用户消息，再走与普通消息**完全相同**
        的管线——所以它会进历史（正文必须成为这一轮的指令），中断、压缩、排队的行为也一致。
        索引标题用的是命令本身：正文可能几百行，当标题会把侧边栏撑爆。
        """
        workspace = await self._workspace(thread_id)
        skill = find_skill(
            workspace or PROJECT_ROOT, name, extra_dirs=self._extra_skill_dirs()
        )
        if skill is None:
            raise InvalidInput(
                f"没有名为 {name} 的技能（输入 /skills 看可用的）。技能放在 "
                f"<工作区>/.r-agent/skills/<名字>/SKILL.md，或全局库 ~/.r-agent/skills 里。"
            )
        args = args.strip()
        title = f"/skill:{skill.name}" + (f" {args}" if args else "")
        logger.info("技能调用 thread=%s 技能=%s（%s）", thread_id, skill.name, skill.scope)
        stream = self._stream(thread_id, message=render_skill_invocation(skill, args), title=title)
        async with aclosing(self._observe(thread_id, stream)) as events:
            async for event in events:
                yield event

    async def _stream(
        self, thread_id: str, *, message: str, title: str
    ) -> AsyncIterator[BaseModel]:
        """
        一轮对话的公共路径。两个入口（普通消息 / 技能调用）只差消息与标题从哪来。

        标题单独传而不是从消息推：技能调用的消息是整份 `SKILL.md`。
        """
        # 先解析工作区：读"有没有待确认"要按它选图——中断可能落在某工作区的片段节点上，
        # 全局图读不出那些任务（见 `LangGraphRunner.is_interrupted` 的说明）。
        workspace = await self._scope_workspace(thread_id)
        if turn := current_turn.get():
            turn.workspace = workspace
        pending, dangling = await self._runner.inspect_state(thread_id, workspace)
        if pending:
            # 用户绕过了确认、直接又发了一条消息。这里不能只回一句"请先调用
            # /chat/resume"——他面对的是界面，没法自己构造请求，只会卡住。
            # 把待确认项重新推回去，前端会再渲染一张卡片，点一下即可。
            for item in pending:
                yield self._protocol.interrupt_event(
                    item.model_copy(
                        update={"prompt": f"上一条消息未处理，请先确认：{item.prompt}"}
                    )
                )
            yield self._protocol.message_end_event(uuid4().hex[:8])
            return

        if dangling:
            # 上一轮被中断（用户停止、连接断开、进程被关）会留下没人回应的工具调用，
            # provider 会直接拒掉下一次请求。先补一条"已中断"的结果，会话就还能接着用——
            # **中断之后不追究是谁导致的**，手动停止与意外断开是同一种状态、同一套修复。
            fixed = await self._runner.repair_after_abort(thread_id, workspace)
            if turn := current_turn.get():
                turn.initial = None
            logger.info("会话有悬空调用，补 %d 条后继续 thread=%s", fixed, thread_id)
        logger.info(
            "对话开始 thread=%s 消息=%d 字 工作区=%s",
            thread_id,
            len(message),
            workspace,
        )
        try:
            async for event in self._runner.stream(
                thread_id=thread_id, message=message, workspace=workspace
            ):
                yield event
        except asyncio.CancelledError:
            self._schedule_settle(thread_id, title=title, workspace=workspace)
            raise
        await self._record(thread_id, title=title, workspace=workspace)

    async def resume(self, thread_id: str, value: str) -> AsyncIterator[BaseModel]:
        async with aclosing(self._observe(thread_id, self._resume(thread_id, value), resume=True)) as events:
            async for event in events:
                yield event

    async def _resume(self, thread_id: str, value: str) -> AsyncIterator[BaseModel]:
        workspace = await self._scope_workspace(thread_id)
        if turn := current_turn.get():
            turn.workspace = workspace
        logger.info(
            "继续对话 thread=%s 选择=%s 工作区=%s",
            thread_id,
            value,
            workspace,
        )
        try:
            async for event in self._runner.resume(
                thread_id=thread_id, value=value, workspace=workspace
            ):
                yield event
        except asyncio.CancelledError:
            self._schedule_settle(thread_id, title="", workspace=workspace)
            raise
        await self._record(thread_id, title="", workspace=workspace)

    def _schedule_settle(self, thread_id: str, title: str, workspace: str) -> None:
        """
        一轮被中断后的收尾：补索引行 + 修掉悬空调用。

        **丢进独立任务，不在取消路径上 await**：取消已经落在当前任务上了，原地 await
        可能被第二次取消打断；独立任务能跑完。手动停止、连接断开、进程被关都走这里。
        """
        task = asyncio.create_task(self._settle_aborted(thread_id, title, workspace))
        _settle_tasks.add(task)
        task.add_done_callback(_settle_tasks.discard)

    async def _settle_aborted(self, thread_id: str, title: str, workspace: str) -> None:
        try:
            repaired = await self._runner.repair_after_abort(thread_id, workspace)
            # 标题照常记：首轮就被中断的新会话也要以那句话出现在列表里
            await self._record(thread_id, title=title, workspace=workspace)
            logger.info("本轮被中断 thread=%s 已修复悬空调用 %d 个", thread_id, repaired)
        except Exception:
            logger.exception("中断后的收尾失败 thread=%s", thread_id)

    async def _workspace(self, thread_id: str) -> str | None:
        """该会话绑定的工作区；没绑过返回 None（调用方按"应用目录"处理）。"""
        return await self._workspaces.for_thread(thread_id) or None

    async def _scope_workspace(self, thread_id: str) -> str:
        """交给 runner 的工作区：**没绑过就退回应用所在目录**（与沙箱、索引同一条规则）。

        不留 None：'没有工作区'在别处本来就不存在（沙箱按应用目录兜底），显式化之后
        插件作用域与工具落点才是同一个地方——否则 agent 往应用目录写插件、自己的会话却看不见。
        """
        return await self._workspaces.for_thread(thread_id) or str(PROJECT_ROOT)

    def browse(self, path: str) -> BrowseResponse:
        """
        列出目录，供前端挑选工作区。

        **这一步刻意不受沙箱约束**：沙箱限制的是 agent，不是用户。
        用户本来就能在自己机器上任意选目录，拦它没有意义。

        代价是它成为一个可以列举任意目录的接口。本地单用户部署没问题，
        但要是把 API 暴露出去，这个接口必须先加鉴权或去掉。
        """
        if not path.strip():
            return BrowseResponse(path="", parent=None, dirs=self._start_points())

        target = Path(path.strip()).expanduser()
        try:
            target = target.resolve()
        except OSError as exc:
            raise InvalidInput(f"无法解析路径：{exc}") from exc

        if not target.is_dir():
            raise InvalidInput(f"不是目录：{target.as_posix()}")

        entries = []
        try:
            for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                try:
                    if item.is_dir():
                        entries.append(BrowseEntry(name=item.name, path=item.as_posix()))
                except OSError:
                    continue
        except PermissionError as exc:
            raise InvalidInput(f"没有权限读取：{target.as_posix()}") from exc

        parent = target.parent
        return BrowseResponse(
            path=target.as_posix(),
            parent=None if parent == target else parent.as_posix(),
            dirs=entries,
        )

    @staticmethod
    def _start_points() -> list[BrowseEntry]:
        """没给路径时给出的起点：用户目录 + 各盘符（Windows）。"""
        points = [BrowseEntry(name=f"~ {Path.home().name}", path=Path.home().as_posix())]
        if sys.platform == "win32":
            for letter in "CDEFGH":
                drive = Path(f"{letter}:/")
                if drive.exists():
                    points.append(BrowseEntry(name=drive.as_posix(), path=drive.as_posix()))
        else:
            points.append(BrowseEntry(name="/", path="/"))
        return points

    async def set_workspace(self, thread_id: str, path: str) -> str:
        """
        把会话绑定到工作区——这是会话与工作区建立关系的唯一入口。

        工作区就是沙箱的信任边界，**只能由用户指定**——agent 若能改自己的边界，
        边界就不存在了。所以这个方法只应该被用户触发的接口调用，且只作用于刚诞生的会话：
        既有会话的归属不允许被别的动作顺手改掉（界面上选目录 = 开一条新对话，不是搬走手上这条）。
        """
        self._require_idle(thread_id)
        target = Path(path.strip() or ".").expanduser()
        if not target.is_absolute():
            target = PROJECT_ROOT / target
        target = target.resolve()

        if not target.exists():
            raise InvalidInput(f"路径不存在：{target.as_posix()}")
        if not target.is_dir():
            raise InvalidInput(f"不是目录：{target.as_posix()}")

        bound = await self._workspaces.bind(
            thread_id, target.as_posix(), datetime.now(timezone.utc).isoformat()
        )
        logger.info("绑定工作区 thread=%s -> %s", thread_id, bound)
        return bound

    async def _record(self, thread_id: str, title: str, workspace: str) -> None:
        """
        一轮对话结束后刷新索引。

        pending 取"是否还卡着"：正常中断时它等同于 is_interrupted，但也能覆盖
        "中断态被新消息破坏、留下悬空 tool_calls"的坏死会话——那种会话同样需要
        用户注意，只是不能再 resume，只能新建。
        """
        turn = current_turn.get()
        pending = turn.pending if turn and turn.thread_id == thread_id else None
        if pending is None:
            pending = await self._stuck_reason(thread_id, workspace) is not None
        logger.debug(
            "刷新索引 thread=%s 标题=%s pending=%s",
            thread_id,
            " ".join(title.split())[:60] or "-",
            pending,
        )
        await self._index.upsert(
            ThreadRecord(
                thread_id=thread_id,
                title=title,
                updated_at=datetime.now(timezone.utc).isoformat(),
                pending=pending,
            )
        )

    async def timeline(self, thread_id):
        from app.agent.policy import evaluate
        records = await self.runs.list(thread_id)
        enabled = await self.runs.guidance(thread_id)
        evaluation = evaluate(records)
        if trials := self.services("policy_trials"):
            evaluation["outcomes"] = trials.outcomes(records)
            if candidate := evaluation["outcomes"].get("candidate"):
                evaluation["proposal"] += candidate["advice"]
            evaluation["previous"] = await self.runs.prior_guidance(thread_id)
            if hasattr(self.runs,"trial_versions"):
                evaluation["versions"] = await self.runs.trial_versions(thread_id)
        return dict(runs=records, guidance=enabled, evaluation=evaluation, replay=bool(self.services("replay")))

    async def trial(self, thread_id):
        self._require_idle(thread_id)
        trials = self.services("policy_trials")
        if not trials:
            raise InvalidInput("对照实验插件未启用")
        self.maintenance.add(thread_id)
        try:
            data = await self.timeline(thread_id)
            if hasattr(trials,"assess"):
                return await trials.assess(self.runs, thread_id, data["evaluation"],
                                           await self._scope_workspace(thread_id), self.services("budget"))
            return await trials.run(data["evaluation"]["proposal"],
                                    await self._scope_workspace(thread_id), self.services("budget"))
        finally:
            self.maintenance.discard(thread_id)

    async def tune(self, thread_id, enable, restore=False, expected=None, version=""):
        self._require_idle(thread_id)
        result = await self.timeline(thread_id)
        advice = result['evaluation']['proposal'] if enable else ''
        versions = result["evaluation"].get("versions", [])
        if version:
            match = next((v for v in versions if v["version"] == version), None)
            if not enable or restore or not match or match["advice"] != expected:
                raise InvalidInput("请重新确认已验证的建议版本")
            advice = match["advice"]
        if restore:
            advice = result["evaluation"].get("previous")
            if not enable or not advice or advice != expected:
                raise InvalidInput("请重新核对可恢复的建议")
        if enable and expected is not None and advice != expected:
            raise InvalidInput("建议已改变，请刷新后再确认")
        if enable and not advice:
            raise InvalidInput('没有可应用的改进建议')
        latest = next((v for v in versions if v["advice"] == advice), None)
        if enable and latest and latest["candidate"] < latest["baseline"]:
            raise InvalidInput("最近对照有退化，已阻止该版本启用")
        await self.runs.set_guidance(thread_id, advice)
        return advice

    async def export_skill(self, thread_id):
        from app.agent.policy import save_skill
        self._require_idle(thread_id)
        result = await self.timeline(thread_id)
        advice = result['evaluation']['proposal']
        if not advice or result['guidance'] != advice:
            raise InvalidInput('请先在本会话采用当前的改进建议')
        workspace = await self._scope_workspace(thread_id)
        return await asyncio.to_thread(save_skill, workspace, advice)

    async def decide(self, thread_id, key, path, action):
        if thread_id in self.active or thread_id in self.maintenance:
            raise InvalidInput('请等待会话结束后再处理文件')
        self.maintenance.add(thread_id)
        try:
            return await self.runs.decide(thread_id, key, path, action,
                                          await self._scope_workspace(thread_id))
        finally:
            self.maintenance.discard(thread_id)

    async def branch(self, thread_id, key, worktree=False):
        from app.plugins.builtin.project import create_worktree
        if thread_id in self.active or thread_id in self.maintenance:
            raise InvalidInput('请等待会话结束后再创建分支')
        workspace = await self._scope_workspace(thread_id)
        runs = await self.runs.list(thread_id)
        run = next((r for r in runs if r['id'] == key), None)
        if not run or run['status'] != 'done' or not run['checkpoint'] or run['workspace'] != workspace:
            raise InvalidInput('请选择当前工作区已完成的回合')
        dest = uuid4().hex
        await self._runner.fork(thread_id, dest, run['checkpoint'], workspace)
        try:
            if worktree:
                workspace = await create_worktree(workspace)
            await self.set_workspace(dest, workspace)
            if lineage := self.services("lineage"):
                await lineage.link(thread_id, dest, key, worktree)
            await self._record(dest, '分支 · ' + datetime.fromisoformat(run['at']).astimezone().strftime('%m-%d %H:%M'), workspace)
        except BaseException:
            if lineage := self.services("lineage"):
                await lineage.forget(dest)
            await self._runner.delete_thread(dest)
            await self._workspaces.unbind(dest)
            raise
        return dict(thread_id=dest, workspace=workspace)

    async def compact(self, thread_id: str) -> CompactionInfo | None:
        """主动压缩上下文。返回 None 表示没得压（会话还短、中段不足两条）。"""
        self._require_idle(thread_id)
        self.maintenance.add(thread_id)
        try:
            turn = Turn(thread_id, workspace=await self._scope_workspace(thread_id))
            turn.budget = self.services("budget")
            token = current_turn.set(turn)
            try:
                return await self._runner.compact(thread_id)
            finally:
                current_turn.reset(token)
        finally:
            self.maintenance.discard(thread_id)

    async def abandon(self, thread_id: str) -> int:
        """放弃当前的待确认，让卡住的会话重新可发消息（见 `LangGraphRunner.abandon`）。

        收尾必须**重算索引里的 pending 标记**（`_record` 按 `_stuck_reason` 重写那一行）：
        前端判断"还要不要排队"读的就是它——只清图状态不刷索引，界面照样把新消息判成待确认、
        只往待发送里塞（真跑里就是这么漏的）。
        """
        self._require_idle(thread_id)
        workspace = await self._scope_workspace(thread_id)
        count = await self._runner.abandon(thread_id, workspace)
        await self._record(thread_id, title="", workspace=workspace)   # title 空串不会覆盖已有标题（见 DAO）
        logger.info("放弃待确认 thread=%s 条数=%d", thread_id, count)
        return count

    async def history_page(self, thread_id, limit, before, brief):
        if thread_id not in self.active and hasattr(self._runner, "history_page"):
            return await self._runner.history_page(
                thread_id, await self._scope_workspace(thread_id), limit, before, brief
            )
        return None

    async def history_and_pending(self, thread_id):
        if hasattr(self._runner, "history_and_pending"):
            return await self._runner.history_and_pending(thread_id, await self._scope_workspace(thread_id))
        return await self.history(thread_id), await self.pending_interrupts(thread_id)

    async def history(self, thread_id: str) -> HistoryView:
        return await self._runner.history(thread_id)

    def skills(self, workspace: str = "") -> SkillListResponse:
        """
        列出该工作区可用的技能。

        与 `browse` 一样**不受沙箱约束**：这是用户在问"我这儿有哪些技能"，沙箱限制的是
        agent，不是用户。也**不依赖模型**——技能是磁盘扫描的结果，没配 key 照样能列。
        """
        target = PROJECT_ROOT
        if workspace.strip():
            candidate = Path(workspace.strip()).expanduser()
            if not candidate.is_absolute():
                candidate = PROJECT_ROOT / candidate
            target = candidate.resolve()
            if not target.is_dir():
                raise InvalidInput(f"不是目录：{target.as_posix()}")

        found = load_skills(target, extra_dirs=self._extra_skill_dirs())
        logger.debug("列出技能 workspace=%s 共%d个", target.as_posix(), len(found))
        return SkillListResponse(
            workspace=target.as_posix(),
            skills=[
                SkillInfo(
                    name=skill.name,
                    description=skill.description,
                    scope=skill.scope,
                    path=skill.path.as_posix(),
                    manual_only=skill.manual_only,
                )
                for skill in found
            ],
        )

    async def pending_interrupts(self, thread_id: str) -> list[InterruptData]:
        """
        该会话挂着的待确认项。

        前端打开历史会话时要拿到它才能渲染确认卡片——否则一个卡住的会话
        虽然侧边栏有红点，用户进去却无处可点。
        """
        workspace = await self._scope_workspace(thread_id)
        return await self._runner.pending_interrupts(thread_id, workspace)

    async def threads(self, limit: int = 50) -> list[ThreadSummary]:
        records = await self._index.list_threads(limit)
        bound = await self._workspaces.paths_for(
            [record.thread_id for record in records]
        )
        logger.debug("列出会话 %d 条（其中 %d 条有归属）", len(records), len(bound))
        items = []
        for record in records:
            found = bound.get(record.thread_id)
            items.append(
                ThreadSummary(
                    thread_id=record.thread_id,
                    title=record.title or record.thread_id[:12],
                    updated_at=record.updated_at,
                    pending=record.pending,
                    workspace=found.path if found else "",
                    workspace_name=found.name if found else "",
                )
            )
        return items

    async def delete_thread(self, thread_id: str) -> None:
        """
        删除一个会话。不存在的会话静默通过。

        **顺序不能反**：先删 checkpoints，再删索引行。反过来的话，中间失败会留下
        "索引没了但检查点还在"的会话，下次索引重建又把它枚举回来。

        绑定行最后删：链接离开索引行不可见，中途失败也只会剩一条谁都不会读的孤立记录。
        工作区行本身留着——同工作区的其他会话还在用它。

        沙箱授权**不在这里清**——它按工作区归属，同工作区的其他会话还在用。
        跟着会话删授权，会把别的对话一起连坐。
        """
        logger.info("删除会话 thread=%s", thread_id)
        if thread_id in self.active or thread_id in self.maintenance:
            raise InvalidInput("运行中的会话不能删除")
        await self._runner.delete_thread(thread_id)
        if self.runs is not None:
            await self.runs.delete(thread_id)
            if studio := self.services("studio"):
                await studio.forget(thread_id)
        if lineage := self.services("lineage"):
            await lineage.forget(thread_id)
        await self._index.delete(thread_id)
        if self.center:
            await self.center.db.execute("DELETE FROM jobs WHERE id=?", (thread_id,))
        await self._workspaces.unbind(thread_id)

    async def ensure_index(self) -> int:
        """
        索引为空而存储里有会话时回填一次，用于首次启用索引或索引被删。

        工作区归属在 thread_workspace 那张表里，不参与这个回填，所以重建会话列表不丢归类。
        """
        if await self._index.count() > 0:
            return 0
        logger.debug("索引为空，从存储回填")
        records = await self._runner.scan_threads()
        for record in records:
            await self._index.upsert(record)
        return len(records)

    async def adopt_workspaces(self) -> tuple[int, bool]:
        """
        把历史工作区字符串收进工作区表，然后删掉那个已迁出的列（启动时跑一次，幂等）。

        老库里同一目录可能因为大小写写法不同留下多条字符串，经归一化后合并成同一行。
        **顺序不能反**：先迁后删，直接删列会把还没读出来的归属一起带走。
        返回 (迁入的会话数, 是否删掉了历史列)。
        """
        legacy = await self._index.rows_with_legacy_workspace()
        now = datetime.now(timezone.utc).isoformat()
        for thread_id, path in legacy:
            await self._workspaces.bind_if_absent(thread_id, path, now)
        dropped = await self._index.drop_legacy_workspace()
        return len(legacy), dropped

    async def default_workspace(self) -> WorkspaceRecord:
        """
        没选过工作区时新会话落在哪：应用所在目录。

        它和用户自己挑的工作区**一视同仁**——同一个实体、同一种分组、同一条绑定路径。
        沙箱在没有绑定时的兜底值也是这里，所以显式绑上它不改变任何权限行为。
        """
        path = PROJECT_ROOT.as_posix()
        found = await self._workspaces.for_path(path)
        if found is not None:
            return found
        return await self._workspaces.ensure(
            path, datetime.now(timezone.utc).isoformat()
        )

    async def adopt_default_workspace(self) -> int:
        """
        把还没有归属的会话统一绑到默认工作区（应用所在目录），启动时跑一次。

        归属是"每个会话都有且只有一个"，这样 UI 侧不必再为"没设工作区"单开一个分组。
        索引重建出来的会话也走这条路；已经绑过的绝不动（bind_many 是 INSERT OR IGNORE）。
        """
        now = datetime.now(timezone.utc).isoformat()
        default = await self._workspaces.ensure(PROJECT_ROOT.as_posix(), now)
        ids = await self._index.thread_ids()
        bound = await self._workspaces.paths_for(ids)
        missing = [thread_id for thread_id in ids if thread_id not in bound]
        await self._workspaces.bind_many(missing, default.path, now)
        return len(missing)

    async def purge_placeholders(self) -> int:
        """
        清理"只设过工作区、从没说过话"的空索引行。

        旧版 set_workspace 会提前物化这种行，在侧边栏表现为一条十六进制标题的空会话。
        存储里仍有状态的会话一律保留——宁可留着空行，也不能删掉有用的索引。
        """
        ghosts = await self._index.placeholder_ids()
        if not ghosts:
            return 0
        logger.debug("占位行候选 %d 条，逐个核对存储里是否还有状态", len(ghosts))
        alive = {record.thread_id for record in await self._runner.scan_threads()}
        victims = [thread_id for thread_id in ghosts if thread_id not in alive]
        if not victims:
            return 0
        # 绑定是迁到工作区表之后才写上的，索引行删掉后它就成了谁都不会读的孤立记录
        await self._workspaces.unbind_many(victims)
        return await self._index.delete_many(victims)
