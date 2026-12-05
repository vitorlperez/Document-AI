"""Settings and factory of the answer LLM provider (LLM_PROVIDER)."""

import logging

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.knowledge.llm_providers.anthropic import AnthropicQuestionProvider
from app.knowledge.llm_providers.factory import LLMProviderConfigError, build_question_provider
from app.knowledge.llm_providers.openrouter import OpenRouterQuestionProvider
from app.knowledge.openai_provider import OpenAIQuestionProvider

DB = "postgresql+psycopg://u:p@localhost/db"
SECRET = "sk-super-secret-value-123"


def make(monkeypatch, **values) -> Settings:
    for name in ("LLM_PROVIDER", "AGENT_SYNTHESIS_MODEL", "AGENT_PLANNER_MODEL", "AGENT_FILE_SUMMARY_MODEL"):
        monkeypatch.delenv(name, raising=False)
    return Settings(_env_file=None, database_url=DB, **values)


def test_default_provider_is_openai_with_unchanged_models(monkeypatch):
    settings = make(monkeypatch)
    assert settings.llm_provider == "openai"
    assert settings.openai_base_url == "https://api.openai.com"
    assert (settings.agent_synthesis_model, settings.agent_planner_model, settings.agent_file_summary_model) == (
        "gpt-5-mini", "gpt-5-nano", "gpt-5-nano",
    )


def test_invalid_provider_is_refused(monkeypatch):
    with pytest.raises(ValidationError):
        make(monkeypatch, llm_provider="gemini")


@pytest.mark.parametrize("value", ["api.openai.com", "ftp://x"])
def test_openai_base_url_must_be_http(monkeypatch, value):
    with pytest.raises(ValidationError):
        make(monkeypatch, openai_base_url=value)


def test_openai_base_url_trailing_slash_and_blank(monkeypatch):
    assert make(monkeypatch, openai_base_url="http://vllm:8000/").openai_base_url == "http://vllm:8000"
    assert make(monkeypatch, openai_base_url="").openai_base_url == "https://api.openai.com"


@pytest.mark.parametrize(("provider", "answer", "planner"), [
    ("anthropic", "claude-sonnet-5-5", "claude-haiku-5-5"),
    ("openrouter", "openai/gpt-5-mini", "openai/gpt-5-nano"),
])
def test_provider_swaps_unset_agent_model_defaults(monkeypatch, provider, answer, planner):
    settings = make(monkeypatch, llm_provider=provider)
    assert settings.agent_synthesis_model == answer
    assert settings.agent_planner_model == planner
    assert settings.agent_file_summary_model == planner


def test_explicit_agent_model_is_respected(monkeypatch):
    settings = make(monkeypatch, llm_provider="anthropic", agent_synthesis_model="claude-opus-5-5")
    assert settings.agent_synthesis_model == "claude-opus-5-5"
    assert settings.agent_planner_model == "claude-haiku-5-5"


def test_explicit_agent_model_from_env_is_respected(monkeypatch):
    monkeypatch.setenv("AGENT_PLANNER_MODEL", "claude-sonnet-5-5")
    settings = Settings(_env_file=None, database_url=DB, llm_provider="anthropic")
    assert settings.agent_planner_model == "claude-sonnet-5-5"
    assert settings.agent_file_summary_model == "claude-haiku-5-5"


def test_llm_model_overrides_beat_provider_defaults_but_not_agent_models(monkeypatch):
    settings = make(
        monkeypatch, llm_provider="anthropic", llm_answer_model="claude-opus-5-5",
        llm_planner_model="claude-sonnet-5-5", agent_file_summary_model="claude-haiku-5-5",
    )
    assert settings.agent_synthesis_model == "claude-opus-5-5"
    assert settings.agent_planner_model == "claude-sonnet-5-5"
    assert settings.agent_file_summary_model == "claude-haiku-5-5"


def test_blank_llm_model_counts_as_unset(monkeypatch):
    settings = make(monkeypatch, llm_provider="openrouter", llm_answer_model="  ")
    assert settings.llm_answer_model is None
    assert settings.agent_synthesis_model == "openai/gpt-5-mini"


@pytest.mark.parametrize("provider", ["anthropic", "openrouter"])
def test_settings_load_without_any_llm_key(monkeypatch, provider):
    """Worker, Beat and MCP load Settings too: the provider key is a boot check of the API only."""
    settings = make(monkeypatch, llm_provider=provider)
    assert settings.anthropic_api_key is None and settings.openrouter_api_key is None


def test_factory_default_is_plain_openai(monkeypatch):
    provider = build_question_provider(make(monkeypatch, openai_api_key="sk-openai"))
    assert type(provider) is OpenAIQuestionProvider
    assert provider.api_key == "sk-openai"
    assert provider.base_url == "https://api.openai.com"


def test_factory_default_openai_without_key_still_builds(monkeypatch):
    assert build_question_provider(make(monkeypatch)).api_key is None


def test_factory_openai_base_url_reaches_the_provider(monkeypatch):
    provider = build_question_provider(make(monkeypatch, openai_base_url="http://vllm:8000/"))
    assert provider.base_url == "http://vllm:8000"


@pytest.mark.parametrize(("provider", "variable"), [
    ("anthropic", "ANTHROPIC_API_KEY"), ("openrouter", "OPENROUTER_API_KEY"),
])
def test_factory_requires_the_chosen_provider_key_by_name(monkeypatch, provider, variable):
    settings = make(monkeypatch, llm_provider=provider, openai_api_key=SECRET)
    with pytest.raises(LLMProviderConfigError) as error:
        build_question_provider(settings)
    assert variable in str(error.value)
    assert SECRET not in str(error.value)


def test_factory_does_not_accept_the_other_providers_key(monkeypatch):
    settings = make(monkeypatch, llm_provider="anthropic", openrouter_api_key=SECRET)
    with pytest.raises(LLMProviderConfigError, match="ANTHROPIC_API_KEY"):
        build_question_provider(settings)


def test_factory_builds_anthropic_with_models_and_openai_embeddings(monkeypatch):
    settings = make(monkeypatch, llm_provider="anthropic", anthropic_api_key=SECRET, openai_api_key="sk-openai")
    provider = build_question_provider(settings)
    assert isinstance(provider, AnthropicQuestionProvider)
    assert provider.api_key == "sk-openai"  # embeddings stay on OpenAI
    assert provider._models.answer_model == "claude-sonnet-5-5"
    assert provider._models.planner_model == "claude-haiku-5-5"


def test_factory_builds_openrouter_with_model_override(monkeypatch):
    settings = make(
        monkeypatch, llm_provider="openrouter", openrouter_api_key=SECRET, llm_answer_model="anthropic/claude-sonnet-5.5",
    )
    provider = build_question_provider(settings)
    assert isinstance(provider, OpenRouterQuestionProvider)
    assert provider._models.answer_model == "anthropic/claude-sonnet-5.5"
    assert provider._models.planner_model == "openai/gpt-5-nano"


def test_factory_warns_when_embeddings_have_no_openai_key(monkeypatch, caplog):
    settings = make(monkeypatch, llm_provider="anthropic", anthropic_api_key=SECRET)
    logger = logging.getLogger("document_intelligence.questions")
    logger.addHandler(caplog.handler)  # the project logger does not propagate to the root
    try:
        build_question_provider(settings)
    finally:
        logger.removeHandler(caplog.handler)
    assert "OPENAI_API_KEY is not set" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize("provider", ["anthropic", "openrouter"])
def test_keys_never_appear_in_repr_or_settings_dump(monkeypatch, provider):
    settings = make(
        monkeypatch, llm_provider=provider, anthropic_api_key=SECRET, openrouter_api_key=SECRET, openai_api_key=SECRET,
    )
    built = build_question_provider(settings)
    assert SECRET not in repr(built)
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings.model_dump())
