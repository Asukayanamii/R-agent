"""真实模型策略对照，仅使用合成案例。"""

import asyncio

from app.common import config
from app.plugins.builtin.model import ModelSettings, build_model
from app.plugins.builtin.model.profile import development
from app.plugins.presets.experiments import Experiments, candidate


async def run():
    profile = development(config)
    settings = ModelSettings.from_app_config()
    if not profile or any(
        getattr(settings, k) != profile[k] for k in ("api_key", "base_url", "model")
    ):
        raise ValueError("本地开发配置不一致")
    spans = [dict(kind="tool", name=name, ok=True) for name in ("read", "edit", "verify_changes")]
    rule = candidate([dict(task_id=str(i), spans=spans, status="done") for i in range(3)])
    report = await Experiments(build_model(settings)).run(
        rule["advice"], "synthetic", None, baseline="参考步骤：read → edit"
    )
    for name in ("baseline", "candidate"):
        item = report[name]
        print(name, item["passed"], "/", report["total"], "tokens", item["tokens"])


if __name__ == "__main__":
    asyncio.run(run())
