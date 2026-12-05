"""OpenRouter (OpenAI-compatible chat completions) as the answer LLM. Embeddings stay on OpenAI."""

from pydantic import SecretStr

from app.knowledge.llm_providers._http import _ModelMapping, post_json
from app.knowledge.openai_provider import OpenAIQuestionProvider

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
REASONING_MODEL_PREFIXES = ("openai/gpt-5", "openai/o1", "openai/o3", "openai/o4")


class OpenRouterQuestionProvider(OpenAIQuestionProvider):
    def __init__(
        self, openrouter_api_key: str | SecretStr, *, answer_model: str, planner_model: str,
        openai_api_key: str | SecretStr | None = None, **kwargs: object,
    ):
        super().__init__(openai_api_key, **kwargs)  # type: ignore[arg-type]
        self._openrouter_api_key = (
            SecretStr(openrouter_api_key) if isinstance(openrouter_api_key, str) else openrouter_api_key
        )
        self._models = _ModelMapping(answer_model, planner_model)

    def _complete_json(
        self, *, model: str, instructions: str, input: str, schema_name: str, schema: dict[str, object],
        max_output_tokens: int | None = None, deterministic: bool = True, reasoning_effort: str = "minimal",
    ) -> str:
        model_id = self._models.resolve(model)
        body: dict[str, object] = {
            "model": model_id,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": input}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            # Route only to upstreams that honour response_format; otherwise OpenRouter may ignore it.
            "provider": {"require_parameters": True},
        }
        # `reasoning` only for OpenAI reasoning models; other models may not support it, and with
        # require_parameters an unsupported parameter would leave them without an endpoint.
        if deterministic and model_id.startswith(REASONING_MODEL_PREFIXES):
            body["reasoning"] = {"effort": reasoning_effort}
        if max_output_tokens is not None:
            body["max_tokens"] = max_output_tokens
        data = post_json(
            url=OPENROUTER_URL,
            headers={"Authorization": f"Bearer {self._openrouter_api_key.get_secret_value()}"}, body=body,
        )
        return _completion_text(data)


def _completion_text(data: dict[str, object]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""
