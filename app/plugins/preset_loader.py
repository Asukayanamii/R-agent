"""随包插件白名单和 v1 服务契约。"""

from app.plugins.builtin.preset_manager import Contract, plugin_for

CONTRACTS = {
    "packs": Contract("packs", ("items", "change")),
    "council": Contract("council", ("items", "change")),
    "memory_map": Contract("memory_map", ("items", "change")),
    "goals": Contract("goals", ("items", "change")),
    "experience": Contract("experience", ("items", "change")),
    "preferences": Contract("preferences", ("items", "change", "prompt"), ("suggest_preference",)),
    "replay": Contract("replay", ("read",)),
    "alternatives": Contract("alternatives", ("create", "compare")),
    "worksheets": Contract(tools=("create_sheet",)),
    "forge": Contract(tools=("forge_tool",)),
    "workflows": Contract("workflows", ("tick", "action", "list", "authorized")),
    "adaptive_router": Contract("adaptive_router", ("outcomes", "select")),
    "shared_memory": Contract("shared_memory", ("change", "topics", "search"), ("project_memory",)),
    "verifiers": Contract("verifiers", ("commands", "compare"), ("regression_check",)),
    "task_planner": Contract(tools=("plan_tasks",)),
    "impact_graph": Contract(tools=("impact_chain",)),
    "note_evidence": Contract("note_evidence", ("__call__",)),
    "context_budget": Contract(
        "input_policy",
        (
            "prepare",
            "metrics",
        ),
    ),
    "profiler": Contract("run_profiler", ("summarize",)),
    "context_manager": Contract("context_projector", ("__call__",), ("context_manage",)),
    "memory_vectors": Contract("memory_vectors", ("similarities",)),
    "memory_search": Contract(tools=("memory_search",)),
    "team_planner": Contract("team_planner", ("create", "activate")),
    "failover": Contract("model_fallback", ("__call__",)),
    "automation": Contract("flow_driver", ("configure", "state", "close")),
    "syntax": Contract("syntax_reader", ("__call__",)),
    "schedule": Contract("follow_job", ("__call__",)),
    "wasm_tools": Contract("wasm_runtime", ("execute",)),
    "catalog": Contract("lookup_catalog", ("rows", "change")),
    "knowledge": Contract(tools=("project_knowledge",)),
    "experiments": Contract("policy_trials", ("run", "outcomes", "workflows")),
}
PRESETS = tuple(CONTRACTS)


async def install(ctx):
    contracts = {n: CONTRACTS.get(n, Contract()) for n in PRESETS}
    await ctx.plugin(plugin_for(contracts), essential=True)
