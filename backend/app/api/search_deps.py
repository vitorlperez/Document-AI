"""Query embedder for the hybrid search endpoints (ADR-0025)."""
from fastapi import Request

from app.knowledge.hybrid import QueryEmbedder


def query_embedder(request: Request) -> QueryEmbedder | None:
    """The shared OpenAI provider, or ``None`` without an API key (search then stays lexical and charges no quota)."""
    provider = getattr(request.app.state, "semantic_provider", None)
    return provider if provider is not None and getattr(provider, "api_key", None) else None
