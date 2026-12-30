"""合成工程修复。只解释受限整数表达式，不执行生成的 Python。"""

import argparse
import ast
import asyncio
import json
import operator
import tempfile
from pathlib import Path

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from benchmarks.suite import Meter

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
RULES = [
    (
        "total",
        "total price for x units at y cents each plus a flat fee of {n}",
        lambda x, y, n: x * y + n,
    ),
    ("balance", "remaining x after paying y and a service fee of {n}", lambda x, y, n: x - y - n),
    ("boxes", "number of complete boxes of {n} that fit x+y items", lambda x, y, n: (x + y) // n),
    ("left", "items left after grouping x*y units in batches of {n}", lambda x, y, n: x * y % n),
    ("offset", "zero-based index for row x, column y, row width {n}", lambda x, y, n: x * n + y),
]
HIDDEN = ((0, 0), (1, 0), (1, 2), (11, 5), (14, 10), (21, 3), (93, 9), (255, 8))


def evaluate(node, x, y):
    if isinstance(node, ast.Name):
        return {"x": x, "y": y}[node.id]
    if isinstance(node, ast.Constant) and type(node.value) is int and abs(node.value) <= 1000:
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        result = OPS[type(node.op)](evaluate(node.left, x, y), evaluate(node.right, x, y))
        if abs(result) < 10**9:
            return result
    raise ValueError("expression")


def check(files, patch, spec):
    if not isinstance(patch, dict) or len(patch) != 1 or not patch.keys() <= files.keys():
        return "scope"
    path, body = next(iter(patch.items()))
    if not isinstance(body, str) or len(body) > 600:
        return "format"
    changed = {**files, path: body}
    try:
        for name, expected in spec.items():
            tree = ast.parse(changed[name + ".py"])
            if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
                return "format"
            fn = tree.body[0]
            if (
                fn.name != name
                or len(fn.body) != 1
                or not isinstance(fn.body[0], ast.Return)
                or fn.decorator_list
                or fn.returns
                or ast.unparse(fn.args) != "x, y"
                or getattr(fn, "type_params", ())
            ):
                return "signature"
            if any(evaluate(fn.body[0].value, x, y) != expected(x, y) for x, y in HIDDEN):
                return "tests"
    except (ValueError, SyntaxError, TypeError, KeyError, ArithmeticError, RecursionError):
        return "expression"
    return "pass"


async def assess(model, i, root):
    k = i % len(RULES)
    n = i // len(RULES) + 2
    target, description, expected = RULES[k]
    peer = RULES[(k + 2) % len(RULES)][0]
    files = {name + ".py": f"def {name}(x, y): return x+y" for name in sorted([target, peer])}
    domains = dict(
        balance="wallet",
        left="packing remainder",
        boxes="packing count",
        total="invoice pricing",
        offset="grid",
    )
    files = {path: "# " + domains[path[:-3]] + "\n" + body for path, body in files.items()}
    spec = {target: lambda x, y: expected(x, y, n), peer: operator.add}
    for path, body in files.items():
        (root / path).write_text(body, encoding="utf8")
    prompt = (
        "One function should compute "
        + description.format(n=n)
        + ". Locate and fix it. Keep the other unchanged. Return JSON object mapping just one existing filename to full corrected Python source. One def, one return using x,y, nonnegative integer literals, + - * // % only. No markdown. Files: "
        + json.dumps(files)
    )
    meter = Meter(model)
    violations = 0
    for attempt in range(2):
        answer = await meter.ainvoke(prompt)
        try:
            patch = json.loads(answer.content)
            status = check(files, patch, spec)
        except (ValueError, TypeError, RecursionError):
            status = "format"
        if status == "pass":
            (root / (target + ".py")).write_text(patch[target + ".py"], encoding="utf8")
            break
        violations += int(status == "scope")
        prompt += (
            "\nLast submission failed "
            + status
            + ". Check file and formula: "
            + answer.content[:600]
        )
    return dict(
        case=i,
        status=status,
        attempts=attempt + 1,
        scope_errors=violations,
        tokens=meter.tokens if meter.complete else None,
    )


async def run(model, count):
    rows = []
    for i in range(count):
        with tempfile.TemporaryDirectory() as tmp:
            async with asyncio.timeout(120):
                rows.append(await assess(model, i, Path(tmp)))
    passed = [r for r in rows if r["status"] == "pass"]
    print(
        json.dumps(
            dict(
                samples=count,
                passed=len(passed),
                first=sum(r["attempts"] == 1 for r in passed),
                scope_errors=sum(r["scope_errors"] for r in rows),
                tokens_per_success=round(sum(r["tokens"] for r in rows) / len(passed))
                if passed and all(r["tokens"] is not None for r in rows)
                else None,
                cases=rows,
            )
        )
    )
    return len(passed) == count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, choices=range(1, 51), default=5)
    settings = ModelSettings.from_app_config()
    profile = development(config)
    if not profile or any(
        getattr(settings, k) != profile[k] for k in ("base_url", "model", "api_key")
    ):
        raise SystemExit("开发模型未配置")
    raise SystemExit(int(not asyncio.run(run(build_model(settings), parser.parse_args().count))))
