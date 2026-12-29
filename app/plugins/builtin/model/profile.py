"""源码开发专用的模型连接，禁止将开发密钥拼接到其他配置中的端点。"""

from dotenv import dotenv_values

OFFICIAL = {"https://api.deepseek.com", "https://api.deepseek.com/v1"}


def development(config):
    if config.FROZEN or config.ENVIRONMENT_KEYS.intersection(
        {"LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"}
    ):
        return None
    values = dotenv_values(config.APP_ENV, interpolate=False)

    def value(key):
        return (values.get("R_AGENT_DEV_" + key) or "").strip()

    model = value("MODEL")
    url = value("BASE_URL").rstrip("/")
    secret = value("API_KEY")
    if model and url in OFFICIAL and secret:
        return dict(model=model, base_url=url, api_key=secret)
    return None
