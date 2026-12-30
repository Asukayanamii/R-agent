"""按时间区间并集计算阶段实际占用，不留正文或工具参数。"""


def occupied(intervals):
    end = total = 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(stop, end)
    return total


class Profiler:
    def summarize(self, report, archive=None):
        duration = report["duration_ms"]
        phases = {name: [] for name in ("model", "tool", "context", "storage")}
        if archive:
            phases["storage"].append(archive)
        for usage in report.get("context_usage", []):
            if "prepare_ms" in usage:
                start = usage["prepare_start_ms"]
                phases["context"].append((start, start + usage["prepare_ms"]))
        for span in report["spans"]:
            if span["kind"] in phases:
                start = max(0, span["start_ms"])
                phases[span["kind"]].append((start, min(duration, start + span["duration_ms"])))
        covered = occupied(pair for rows in phases.values() for pair in rows)
        return dict(
            first_text_ms=report.get("first_text_ms"),
            phases_ms={k: occupied(rows) for k, rows in phases.items()},
            other_ms=max(0, duration - covered),
        )


def apply(ctx):
    ctx.provide("run_profiler", Profiler())


plugin = dict(name="preset/profiler", apply=apply)
