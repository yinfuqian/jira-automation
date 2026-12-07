"""集中构造故障分析模型的请求参数。

项目同时兼容 Chat Completions 与 Responses 两种 OpenAI 风格接口。本模块确保
文本、日志和图片分析使用相同模型，并统一启用可配置的深度推理强度。
"""


DEFAULT_AI_MODEL = "gpt-5.6-sol"
DEFAULT_REASONING_EFFORT = "high"
# 图片识别单独一套参数：OCR 不需要深度推理，独立配置后才能与文本模型解耦。
DEFAULT_IMAGE_API_STYLE = "chat"


def build_ai_request_options(config, api_style):
    """根据接口风格返回模型与深度推理参数。

    推理强度配置为空时不发送额外字段，便于对接不支持推理参数的兼容接口。
    """
    options = {"model": config.get("OPENAI_MODEL", DEFAULT_AI_MODEL)}
    effort = str(
        config.get("OPENAI_REASONING_EFFORT", DEFAULT_REASONING_EFFORT) or ""
    ).strip().lower()
    if not effort:
        return options
    if str(api_style or "chat").lower() in ("response", "responses"):
        options["reasoning"] = {"effort": effort}
    else:
        options["reasoning_effort"] = effort
    return options


def build_image_request_options(config, default_style=None):
    """返回图片识别专用的 (请求参数, 接口风格)。

    图片识别只做「认字 + 结构化提取」，用文本模型的推理强度跑视觉请求既慢又
    没有收益。未配置 IMAGE_MODEL 时回落到 OPENAI_MODEL，保持既有部署行为。
    """
    style = str(
        config.get("IMAGE_API_STYLE")
        or default_style
        or config.get("OPENAI_API_STYLE")
        or DEFAULT_IMAGE_API_STYLE
    ).strip().lower()
    options = {
        "model": config.get("IMAGE_MODEL")
        or config.get("OPENAI_MODEL", DEFAULT_AI_MODEL)
    }
    effort = str(config.get("IMAGE_REASONING_EFFORT") or "").strip().lower()
    if not effort:
        # 未单独配置时不继承文本分析的推理强度，避免视觉请求被拖到分钟级。
        return options, style
    if style in ("response", "responses"):
        options["reasoning"] = {"effort": effort}
    else:
        options["reasoning_effort"] = effort
    return options, style
