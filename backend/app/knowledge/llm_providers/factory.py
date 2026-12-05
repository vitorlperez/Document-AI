"""Chooses the answer LLM provider from Settings. Called by the API at boot, never by Worker/MCP."""

import logging
from urllib.parse import urlsplit

from app.core.config import PROVIDER_MODEL_DEFAULTS, Settings
from app.knowledge.openai_provider import OpenAIQuestionProvider

logger = logging.getLogger("document_intelligence.questions")
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"


class LLMProviderConfigError(ValueError):
    """The chosen LLM provider is not usable; the message names the variable, never a value."""


def build_question_provider(settings: Settings) -> OpenAIQuestionProvider:
    openai_key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
    common = {
        "evidence_context_chars": settings.evidence_context_chars,
        "fence_sources_enabled": settings.source_fencing_enabled,
    }
    provider = settings.llm_provider
    if settings.openai_base_url != DEFAULT_OPENAI_BASE_URL:
        logger.warning(
            "OPENAI_API_KEY is sent to a custom OPENAI_BASE_URL", extra={"host": urlsplit(settings.openai_base_url).netloc}
        )
    if provider == "openai":
        return OpenAIQuestionProvider(openai_key, base_url=settings.openai_base_url, **common)
    defaults = PROVIDER_MODEL_DEFAULTS[provider]
    models = {
        "answer_model": settings.llm_answer_model or defaults["answer"],
        "planner_model": settings.llm_planner_model or defaults["planner"],
    }
    if not openai_key:
        logger.warning(
            "OPENAI_API_KEY is not set: embeddings stay on OpenAI, so semantic search is unavailable",
            extra={"llm_provider": provider},
        )
    if provider == "anthropic":
        from app.knowledge.llm_providers.anthropic import AnthropicQuestionProvider

        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
        if not key:
            raise LLMProviderConfigError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        return AnthropicQuestionProvider(
            key, openai_api_key=openai_key, base_url=settings.openai_base_url, **models, **common
        )
    from app.knowledge.llm_providers.openrouter import OpenRouterQuestionProvider

    key = settings.openrouter_api_key.get_secret_value() if settings.openrouter_api_key else ""
    if not key:
        raise LLMProviderConfigError("OPENROUTER_API_KEY is required when LLM_PROVIDER=openrouter")
    return OpenRouterQuestionProvider(
        key, openai_api_key=openai_key, base_url=settings.openai_base_url, **models, **common
    )
