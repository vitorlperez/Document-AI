"""Chooses the answer LLM provider from Settings. Called by the API at boot, never by Worker/MCP."""

import logging
from urllib.parse import urlsplit

from app.core.config import DEFAULT_OPENAI_BASE_URL, PROVIDER_MODEL_DEFAULTS, Settings
from app.knowledge.openai_provider import ANSWER_MODEL, PLANNER_MODEL, OpenAIQuestionProvider

logger = logging.getLogger("document_intelligence.questions")
_OPENAI_MODEL_PREFIXES = ("gpt-", "o1", "o3", "o4")


class LLMProviderConfigError(ValueError):
    """The chosen LLM provider is not usable; the message names the variable, never a value."""


def _warn_base_url(settings: Settings) -> None:
    if settings.openai_base_url == DEFAULT_OPENAI_BASE_URL:
        return
    parts = urlsplit(settings.openai_base_url)
    host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
    logger.warning("OPENAI_API_KEY is sent to a custom OPENAI_BASE_URL (host=%s)", host)
    if parts.scheme == "http":
        logger.warning("OPENAI_BASE_URL uses http://: the OpenAI key travels without TLS (internal networks only)")


def _warn_openai_model_ids(settings: Settings) -> None:
    for field, variable in (
        ("agent_synthesis_model", "AGENT_SYNTHESIS_MODEL"), ("agent_planner_model", "AGENT_PLANNER_MODEL"),
        ("agent_file_summary_model", "AGENT_FILE_SUMMARY_MODEL"),
    ):
        value = getattr(settings, field)
        if (
            field in settings.model_fields_set and value not in (ANSWER_MODEL, PLANNER_MODEL)
            and value.startswith(_OPENAI_MODEL_PREFIXES)
        ):
            logger.warning(
                "%s looks like an OpenAI model id but LLM_PROVIDER=%s: the provider will likely reject it",
                variable, settings.llm_provider,
            )


def build_question_provider(settings: Settings) -> OpenAIQuestionProvider:
    # SecretStr is passed through: the providers unwrap it only to build the request header.
    openai_key = settings.openai_api_key or None
    common = {
        "evidence_context_chars": settings.evidence_context_chars,
        "fence_sources_enabled": settings.source_fencing_enabled,
        "base_url": settings.openai_base_url,
    }
    provider = settings.llm_provider
    _warn_base_url(settings)
    if provider == "openai":
        return OpenAIQuestionProvider(openai_key, **common)
    defaults = PROVIDER_MODEL_DEFAULTS[provider]
    models = {
        "answer_model": settings.llm_answer_model or defaults["answer"],
        "planner_model": settings.llm_planner_model or defaults["planner"],
    }
    _warn_openai_model_ids(settings)
    if not openai_key:
        logger.warning(
            "OPENAI_API_KEY is not set: embeddings stay on OpenAI, so semantic search is unavailable",
            extra={"llm_provider": provider},
        )
    if provider == "anthropic":
        from app.knowledge.llm_providers.anthropic import AnthropicQuestionProvider

        if not settings.anthropic_api_key:
            raise LLMProviderConfigError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        return AnthropicQuestionProvider(settings.anthropic_api_key, openai_api_key=openai_key, **models, **common)
    from app.knowledge.llm_providers.openrouter import OpenRouterQuestionProvider

    if not settings.openrouter_api_key:
        raise LLMProviderConfigError("OPENROUTER_API_KEY is required when LLM_PROVIDER=openrouter")
    return OpenRouterQuestionProvider(settings.openrouter_api_key, openai_api_key=openai_key, **models, **common)
