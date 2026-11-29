"""Server-owned model choices for a single streaming chat request."""

from dataclasses import dataclass, replace
from typing import Literal

from app.config import config

ThinkingLevel = Literal["off", "low", "medium", "high", "xhigh", "max"]
THINKING_LABELS = {"off": "关闭", "low": "低", "medium": "中", "high": "高", "xhigh": "最高", "max": "最高"}


@dataclass(frozen=True)
class ChatGeneration:
    model: str
    label: str
    vendor: Literal["qwen", "deepseek"]
    levels: tuple[ThinkingLevel, ...]
    default_level: ThinkingLevel = "high"
    level: ThinkingLevel = "high"

    @property
    def provider(self) -> str:
        return f"oncall-{self.vendor}"


def _models() -> tuple[ChatGeneration, ...]:
    qwen = config.qwen_chat_model
    if qwen == "qwen4-max":
        model = ChatGeneration(qwen, "Qwen4 Max", "qwen", ("off", "low", "high", "xhigh"))
    elif qwen in {"qwen3.8-max", "qwen3.8-max-0902", "qwen3.8-flash"}:
        model = ChatGeneration(qwen, qwen, "qwen", ("off", "low", "medium", "high"))
    else:
        model = ChatGeneration("qwen3.8-flash", "Qwen3.8 Flash", "qwen", ("off", "low", "medium", "high"))
    return model, ChatGeneration("deepseek-flash", "DeepSeek Flash", "deepseek", ("off", "low", "high", "max"))


def generation_catalog() -> dict:
    return {"models": [
        {"id": model.model, "name": model.label, "available": bool(config.get_provider_api_config(model.provider)[1]),
         "default_effort": model.default_level, "efforts": [
             {"id": level, "name": THINKING_LABELS[level]} for level in model.levels
         ]}
        for model in _models()
    ]}


def resolve_generation(model_id: str | None, effort: ThinkingLevel | None) -> ChatGeneration | None:
    if model_id is None:
        if effort is not None:
            raise ValueError("请先选择模型，再设置思考强度")
        return None
    model = next((entry for entry in _models() if entry.model == model_id), None)
    if model is None:
        raise ValueError("所选模型不在可用列表中")
    level = effort or model.default_level
    if level not in model.levels:
        raise ValueError("该模型不支持所选思考强度")
    if not config.get_provider_api_config(model.provider)[1]:
        raise ValueError("所选模型尚未配置凭据")
    return replace(model, level=level)
