"""本地规则路由和请求预算。每个请求的计数仅存在该请求的 Turn 内。"""

import json
import math
import os
import re
from pathlib import Path

from app.agent.turn import signature_of
from app.common import config
from app.common.exceptions import InvalidInput

MAX_CALLS = config._int_or(os.getenv("AGENT_MAX_CALLS"), 48)
MAX_TOKENS = config._int_or(os.getenv("AGENT_MAX_TOKENS", "").strip().lstrip("0"), 0)
MAX_REPEAT = config._int_or(os.getenv("AGENT_REPEAT_LIMIT"), 3)


def choose(models, base, turn, messages):
    if not turn or not models:
        return base
    route = turn.route
    if route == "auto":
        last = messages[-1]
        text = str(last.content)
        route = "main"
        if last.type == "human":
            if re.search(r"架构|重构|调试|疑难|debug|refactor|architecture", text, re.I):
                route = "deep"
            elif len(text) <= 200 and re.match(
                r"^(列出|查找|定位|搜索|翻译|list |find |locate )", text, re.I
            ):
                route = "fast"
    return models.get(route, base)


def exhausted(turn, extra=1):
    if turn.calls + extra > MAX_CALLS:
        return f"本次请求达到 {MAX_CALLS} 次模型调用预算，已暂停。可以发消息继续。"
    if MAX_TOKENS and turn.tokens >= MAX_TOKENS:
        return f"本次请求已用 {turn.tokens} tokens，达到预算，已暂停。"
    return ""


def repeated(turn, calls):
    if not calls:
        return False
    key = signature_of([(c["name"], c.get("args")) for c in calls])
    turn.consecutive = turn.consecutive + 1 if key == turn.last_batch else 1
    turn.last_batch = key
    return turn.consecutive >= MAX_REPEAT


def evaluate(runs):
    """只统计同会话可观测的结果，不把模型回复成功当作任务正确。"""
    from statistics import median

    completed = [r for r in runs if r["status"] in ("done", "limited", "error")]
    before = [r for r in completed if not r["guidance"]]
    after = [r for r in completed if r["guidance"]]
    tools = [s for r in before for s in r["spans"] if s["kind"] == "tool"]
    git = sum(bool(s.get("git")) for s in tools)
    reads = sum(s["name"] == "read" for s in tools)
    repeats = sum(r["repeats"] for r in before)
    suggestions = []
    if git >= 3:
        suggestions.append("Git 摸底先用 git_inspect，根据摘要只展开相关文件的差异。")
    if reads >= 4:
        suggestions.append("先用 explore_code 定位符号，合并独立区间后用 read_many。")
    if repeats:
        suggestions.append("重复查询前检查已有结果，只有文件变化或上次结果缺失时才重查。")

    def stats(group):
        if not group:
            return None
        return dict(
            count=len(group),
            calls=median(r["model_calls"] for r in group),
            ms=median(r["duration_ms"] for r in group),
            errors=sum(r["status"] != "done" for r in group),
        )

    return dict(
        before=stats(before),
        after=stats(after),
        git=git,
        reads=reads,
        repeats=repeats,
        proposal="".join(suggestions),
    )


def save_skill(workspace, proposal):
    """只接收本地规则生成的建议，不向技能写入聊天文本或模型生成的脚本。"""
    from app.agent.runtime import current_workspace
    from app.agent.sandbox import WRITE, guard_path

    root = Path(workspace).resolve()
    name = "review-" + signature_of(proposal)[:10]
    path = root / config.CONFIG_DIR / "skills" / name / "SKILL.md"
    token = current_workspace.set(root)
    try:
        if path.resolve() != path or not path.is_relative_to(root):
            raise InvalidInput("技能目录已重定向，无法写入")
        guard_path(str(path), WRITE)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf8", newline="\n") as stream:
            stream.write(
                f"---\nname: {name}\ndescription: 按已确认的项目建议检查代码\n"
                f"disable-model-invocation: true\n---\n\n{proposal}\n"
            )
    except FileExistsError as exc:
        raise InvalidInput(f"技能 {name} 已存在，保留原文件") from exc
    except OSError as exc:
        raise InvalidInput(f"保存技能失败，{exc}") from exc
    finally:
        current_workspace.reset(token)
    return dict(name=name, path=path.relative_to(root).as_posix())


def estimate_cost(spans):
    """按用户配置的每百万 token 单价估算，缺报价时不猜金额。"""
    try:
        rates = json.loads(os.environ.get("AGENT_PRICES", "{}"))
        total = 0
        priced = False
        for item in spans:
            if item["kind"] not in {"model", "summary", "review"} or not item.get("ok"):
                continue
            if not (item.get("input_tokens") or item.get("output_tokens")):
                return None
            prices = rates[item["name"]]
            if not isinstance(prices, list) or len(prices) != 3:
                return None
            inp, cached, out = map(float, prices)
            if not all(math.isfinite(price) and price >= 0 for price in (inp, cached, out)):
                return None
            total += (item["input_tokens"] - item["cached_tokens"]) * inp
            total += item["cached_tokens"] * cached + item["output_tokens"] * out
            priced = True
        return round(total / 1_000_000, 6) if priced and math.isfinite(total) else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
