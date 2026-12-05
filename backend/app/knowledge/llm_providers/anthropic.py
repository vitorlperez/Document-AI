"""Claude (Anthropic Messages API) as the answer LLM. Raw httpx, no SDK; embeddings stay on OpenAI.

Structured output: native `output_config.format` (json_schema), not forced tool use. Claude Sonnet 5.5
rejects `tool_choice` any/tool with a 400, and the native format accepts the schemas the code sends
once numeric constraints are stripped (the callers validate those after parsing). `temperature` is not
sent: current models reject non-default values, so `deterministic` maps to low effort.
"""

import logging

from pydantic import SecretStr

from app.knowledge.llm_providers._http import _ModelMapping, post_json, safe_token
from app.knowledge.openai_provider import OpenAIQuestionProvider

logger = logging.getLogger("document_intelligence.questions")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 16000
_UNSUPPORTED_KEYWORDS = frozenset({
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "minItems", "maxItems",
})


def strip_unsupported_schema_keywords(schema: object) -> object:
    """Drop JSON Schema constraints the native structured output does not support."""
    if isinstance(schema, dict):
        return {
            key: strip_unsupported_schema_keywords(value)
            for key, value in schema.items() if key not in _UNSUPPORTED_KEYWORDS
        }
    if isinstance(schema, list):
        return [strip_unsupported_schema_keywords(item) for item in schema]
    return schema


class AnthropicQuestionProvider(OpenAIQuestionProvider):
    def __init__(
        self, anthropic_api_key: str | SecretStr, *, answer_model: str, planner_model: str,
        openai_api_key: str | SecretStr | None = None, **kwargs: object,
    ):
        super().__init__(openai_api_key, **kwargs)  # type: ignore[arg-type]
        self._anthropic_api_key = (
            SecretStr(anthropic_api_key) if isinstance(anthropic_api_key, str) else anthropic_api_key
        )
        self._models = _ModelMapping(answer_model, planner_model)

    def _complete_json(
        self, *, model: str, instructions: str, input: str, schema_name: str, schema: dict[str, object],
        max_output_tokens: int | None = None, deterministic: bool = True, reasoning_effort: str = "minimal",
    ) -> str:
        # Explicit effort on every call: the model default (high on Sonnet 5.5) is slower than the
        # medium OpenAI default and risks the 30 s deadline.
        output_config: dict[str, object] = {"effort": "low" if deterministic else "medium"}
        output_config["format"] = {"type": "json_schema", "schema": strip_unsupported_schema_keywords(schema)}
        body: dict[str, object] = {
            "model": self._models.resolve(model),
            "max_tokens": max_output_tokens if max_output_tokens is not None else DEFAULT_MAX_TOKENS,
            "system": instructions,
            "messages": [{"role": "user", "content": input}],
            "output_config": output_config,
        }
        data = post_json(
            url=ANTHROPIC_URL,
            headers={
                "x-api-key": self._anthropic_api_key.get_secret_value(), "anthropic-version": ANTHROPIC_VERSION,
            },
            body=body,
        )
        return _message_text(data)


def _message_text(data: dict[str, object]) -> str:
    """Concatenate the text blocks; thinking blocks and a refusal/empty reply yield no JSON."""
    stop_reason = data.get("stop_reason")
    if stop_reason != "end_turn":
        details = data.get("stop_details")
        category = safe_token(details.get("category")) if isinstance(details, dict) else None
        logger.warning(
            "Anthropic reply did not end normally: stop_reason=%s category=%s", safe_token(stop_reason), category
        )
    content = data.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
