"""通过千问平台的 OpenAI 兼容接口创建聊天模型。"""

from typing import Any

from langchain_openai import ChatOpenAI
from openai import APIStatusError
from app.config import config
from app.models.chat_generation import ChatGeneration


def model_quota_exhausted(error: Exception) -> bool:
    return isinstance(error, APIStatusError) and error.code == "insufficient_quota"


def model_error_message(error: Exception) -> str:
    if model_quota_exhausted(error):
        return "千问 API 可用额度已用尽，请检查当前 API Key 对应账号的额度和计费设置。"
    return str(error)


class DeepSeekThinkingChat(ChatOpenAI):
    """Keep DeepSeek's reasoning field across tool calls within the agent loop."""

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        result = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        choices = chunk.get("choices") or []
        reasoning = (choices[0].get("delta") or {}).get("reasoning_content") if choices else None
        if result is not None and reasoning:
            result.message.additional_kwargs["reasoning_content"] = reasoning
        return result

    def _get_request_payload(self, input_, **kwargs):
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(messages, **kwargs)
        for message, payload_message in zip(messages, payload["messages"]):
            if payload_message.get("tool_calls"):
                payload_message["reasoning_content"] = message.additional_kwargs.get("reasoning_content", "")
        return payload


def create_generation_model(generation: ChatGeneration) -> ChatOpenAI:
    base, key = config.get_provider_api_config(generation.provider)
    thinking = generation.level != "off"
    if generation.vendor == "deepseek":
        model_cls = DeepSeekThinkingChat if thinking else ChatOpenAI
        options = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    else:
        model_cls = ChatOpenAI
        options = {"enable_thinking": thinking}
    if thinking:
        options["reasoning_effort"] = generation.level
    return model_cls(
        model=generation.model, base_url=base, api_key=key, streaming=True,
        use_responses_api=False, extra_body=options, temperature=0.7,
    )


class LLMFactory:
    """千问聊天模型工厂。"""

    @staticmethod
    def create_chat_model(
        model: str | None = None,
        temperature: float = 0.7,
        streaming: bool = True,
        base_url: str | None = None,
        api_key: str | None = None,
        request_timeout: float | None = None,
        max_retries: int = 2,
        extra_body: dict[str, Any] | None = None,
    ) -> ChatOpenAI:
        model = model or config.qwen_chat_model
        base_url = base_url or config.qwen_api_base
        api_key = api_key or config.qwen_api_key
        if not api_key:
            raise ValueError("请在项目 .env 中配置 QWEN_API_KEY")

        llm = ChatOpenAI(
            model=model,
            temperature=temperature,
            streaming=streaming,
            base_url=base_url,
            api_key=api_key,
            timeout=request_timeout,
            max_retries=max_retries,
            extra_body=extra_body,
        )

        return llm

# 全局 LLM 工厂实例
llm_factory = LLMFactory()


def create_light_chat_model() -> ChatOpenAI:
    return llm_factory.create_chat_model(
        model="qwen3.8-omni-flash",
        temperature=0.7,
        streaming=True,
        extra_body={"reasoning_effort": "none"},
    )
