"""本地规则路由和跨审批任务预算。"""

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


def model_id(model):
    return (
        model
        if isinstance(model, str)
        else getattr(model, "model_name", None) or type(model).__name__
    )


def window(model):
    try:
        n = int(json.loads(os.getenv("AGENT_WINDOWS", "{}"))[model_id(model)])
        if n > 0:
            return n
    except (TypeError, KeyError, ValueError, OverflowError):
        pass
    return config.LLM_CONTEXT_WINDOW


def ceiling():
    try:
        limit = float(os.getenv("AGENT_MAX_COST", "0"))
        if math.isfinite(limit) and limit >= 0:
            return limit
    except ValueError:
        pass
    return -1


def quote(model, inputs, outputs=512, cached=0):
    return estimate_cost(
        [
            dict(
                kind="model",
                name=model_id(model),
                ok=True,
                input_tokens=inputs,
                output_tokens=outputs,
                cached_tokens=cached,
            )
        ]
    )


def guard(turn, model, size, output=512):
    if size + output > window(model):
        return f"{model_id(model)} 可用上下文不足，请压缩会话或切换模型。"
    limit = ceiling()
    if limit < 0:
        return "AGENT_MAX_COST 配置无效，已暂停调用。"
    if limit:
        price = quote(model, size, output)
        if price is None or turn.unpriced:
            return "费用预算已开启，但缺少有效报价或用量，已暂停调用。"
        if turn.spent + price > limit:
            return "预计费用超过任务剩余预算，已暂停调用。"
    return ""


class BudgetDenied(Exception):
    """计量服务在调用前拒绝了预留。"""


async def metered(turn, model, size, stage, invoke, output=512):
    budget = getattr(turn, "budget", None)
    if budget is None:
        return await invoke()
    return await budget.call(turn, model, size, stage, output, invoke)


def account(turn, model, response):
    from app.agent.usage import cache_read_tokens

    meta = getattr(response, "usage_metadata", None) or {}
    inp, out = meta.get("input_tokens", 0), meta.get("output_tokens", 0)
    turn.tokens += meta.get("total_tokens") or inp + out
    cost = quote(model, inp, out, min(inp, cache_read_tokens(response)))
    if cost is None:
        turn.unpriced = True
    else:
        turn.spent += cost


def choose(models, base, turn, messages, size=0):
    if not turn:
        return base
    choices = {"main": base, **(models or {})}
    if turn.route != "auto":
        turn.routing = (
            "手动选择 " + turn.route if turn.route in choices else "未配置指定模型，使用主模型"
        )
        return choices.get(turn.route, base)
    text = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
    preferred, why = "main", "一般任务"
    if turn.tool_errors >= 2:
        preferred, why = "deep", "多次工具失败"
    elif len(text) > 1000 or re.search(
        r"架构|重构|调试|疑难|debug|refactor|architecture", text, re.I
    ):
        preferred, why = "deep", "复杂任务"
    elif (
        len(text) <= 200
        and size < 16000
        and re.match(r"^(列出|查找|定位|搜索|翻译|list |find |locate )", text, re.I)
    ):
        preferred, why = "fast", "短查询"
    if preferred not in choices:
        preferred = "main"

    def score(item):
        route, model = item
        if guard(turn, model, size):
            return -100
        observations = turn.performance.get(model_id(model), [])
        value = 2 if route == preferred else 0.2 if route == "main" else 0
        if len(observations) >= 3:
            value += sum(
                (1 if ok else -5) + hit - min(2, ms / 5000) for ok, ms, hit in observations
            ) / len(observations)
        price = quote(model, size)
        if price is not None:
            if ceiling() > 0:
                value -= 4 * price / max(0.000001, ceiling() - turn.spent)
            else:
                value -= min(1, price)
        return value - size / max(1, window(model))

    scores={route:score((route,m)) for route,m in choices.items()}
    route=max(scores,key=scores.get)
    if getattr(turn,"router",None) and not turn.review and len(choices)>1:
        try:
            adjusted=turn.router.select(turn,choices,scores,size,preferred)
            if adjusted in choices and not guard(turn,choices[adjusted],size):
                route=adjusted
                why+=" · 历史终态和报价"
        except Exception:
            why+=" · 自适应不可用"
    selected=choices[route]
    turn.routing = f"{route} · {why}" + (
        " · 根据窗口、历史表现或预算调整" if route != preferred else ""
    )
    return selected


def exhausted(turn, extra=1):
    if ceiling() > 0 and turn.spent >= ceiling():
        return "任务费用已达到预算，已暂停。"
    if turn.calls + extra > MAX_CALLS:
        return f"本次任务达到 {MAX_CALLS} 次模型调用预算，已暂停。可以发消息继续。"
    if MAX_TOKENS and turn.tokens >= MAX_TOKENS:
        return f"本次任务已用 {turn.tokens} tokens，达到预算，已暂停。"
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

    completed = [r for r in runs if r["status"] in ("done", "limited", "error", "partial")]
    before = [r for r in completed if not r["guidance"]]
    after = [r for r in completed if r["guidance"]]
    tools = [s for r in before for s in r["spans"] if s["kind"] == "tool"]
    git = sum(bool(s.get("git")) for s in tools)
    reads = sum(s["name"] == "read" for s in tools)
    repeats = sum(r["repeats"] for r in before)
    from collections import Counter

    failures = Counter()
    for record in completed:
        if record["status"] == "limited":
            failures["预算或重复限制"] += 1
        failed = {s["kind"] for s in record["spans"] if s.get("ok") is False}
        for kind, title in (
            ("tool", "工具未完成"),
            ("model", "模型请求失败"),
            ("summary", "摘要失败"),
            ("review", "审查失败"),
        ):
            if kind in failed:
                failures[title] += 1
        if record["status"] in {"error", "partial"} and not failed:
            failures["其他异常"] += 1
    suggestions = []
    if (
        sum(any(s["kind"] == "tool" and s.get("ok") is False for s in r["spans"]) for r in before)
        >= 2
    ):
        suggestions.append("调用失败时先检查路径、参数和审批结果，再决定是否重试。")
    if sum(r["status"] == "limited" for r in before) >= 2:
        suggestions.append("开始前拆分目标，优先验证关键步骤，并在预算临近时汇报未完成项。")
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
            tokens=median(
                sum((r.get("usage") or {}).get(k, 0) for k in ("input_tokens", "output_tokens"))
                for r in group
            ),
        )

    return dict(
        failures=dict(failures),
        cohorts=[
            dict(advice=a, metrics=stats([r for r in after if r["guidance"] == a]))
            for a in dict.fromkeys(r["guidance"] for r in after)
        ],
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
        return round(total / 1_000_000, 10) if priced and math.isfinite(total) else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
