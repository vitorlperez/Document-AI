"""Shared transport of the non-OpenAI answer providers: same deadline and error mapping as OpenAI."""

import logging
import re
import time

import httpx

from app.core.logging import log_agent_phase, provider_call_count
from app.knowledge import openai_provider as base
from app.knowledge.openai_provider import (
    AIProviderAuthError,
    AIProviderRateLimited,
    AIProviderUnavailable,
)

logger = logging.getLogger("document_intelligence.questions")
_PHASE = "provider_http_responses"


def post_json(*, url: str, headers: dict[str, str], body: dict[str, object]) -> dict[str, object]:
    """POST a JSON body and return the JSON reply.

    401/403 -> AIProviderAuthError, 429 -> AIProviderRateLimited (Retry-After capped), any other non-2xx
    (5xx, Anthropic 529, ...) or transport failure -> AIProviderUnavailable. The request honours the
    ambient deadline. Headers carry the API key: they are never logged and never put in an exception.
    """
    started_at = time.monotonic()
    deadline = base._REQUEST_DEADLINE.get()
    timeout = 30.0 if deadline is None else min(30.0, deadline - time.monotonic())
    if timeout <= 0:
        log_agent_phase(
            logger, phase=_PHASE, started_at=started_at, deadline=deadline,
            failure_kind="provider_deadline_preflight",
        )
        raise AIProviderUnavailable("AI provider deadline exceeded")
    try:
        provider_call_count(increment=True)
        response = httpx.post(url, headers=headers, json=body, timeout=timeout)
        if response.status_code == 429:
            log_agent_phase(
                logger, phase=_PHASE, started_at=started_at, deadline=deadline,
                failure_kind="http_status", status=429,
            )
            raise AIProviderRateLimited(base._retry_after_seconds(response))
        if response.status_code in (401, 403):
            log_agent_phase(
                logger, phase=_PHASE, started_at=started_at, deadline=deadline,
                failure_kind="http_status", status=response.status_code,
            )
            raise AIProviderAuthError(response.status_code)
        if 400 <= response.status_code < 500:
            _log_error_type(response)
        response.raise_for_status()
        data = response.json()
        log_agent_phase(logger, phase=_PHASE, started_at=started_at, deadline=deadline)
        return data
    except httpx.HTTPError as error:
        failure_kind = (
            "read_timeout" if isinstance(error, httpx.ReadTimeout)
            else "connect_timeout" if isinstance(error, httpx.ConnectTimeout)
            else "http_status" if isinstance(error, httpx.HTTPStatusError)
            else "network_error"
        )
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        log_agent_phase(
            logger, phase=_PHASE, started_at=started_at, deadline=deadline,
            failure_kind=failure_kind, status=status,
        )
        raise AIProviderUnavailable("AI provider is unavailable") from None
    except ValueError:  # 2xx with a body that is not JSON
        raise AIProviderUnavailable("AI provider returned an invalid response") from None


def safe_token(value: object) -> str | None:
    """A short identifier from a provider reply (error type, stop reason); anything else is dropped."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) else None


def _log_error_type(response: httpx.Response) -> None:
    """Log the provider's error.type of a 4xx (invalid schema, unknown model...), never the body."""
    try:
        error = response.json().get("error")
        kind = safe_token(error.get("type") if isinstance(error, dict) else None)
    except (ValueError, AttributeError):
        kind = None
    logger.warning("AI provider rejected the request: status=%s error_type=%s", response.status_code, kind)


class _ModelMapping:
    """Maps the OpenAI-literal model constants of the shared methods onto the provider's own models."""

    def __init__(self, answer_model: str, planner_model: str):
        self.answer_model = answer_model
        self.planner_model = planner_model

    def resolve(self, model: str) -> str:
        if model == base.ANSWER_MODEL:
            return self.answer_model
        if model == base.PLANNER_MODEL:
            return self.planner_model
        return model
