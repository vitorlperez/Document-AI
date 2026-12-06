"""Public edition descriptor (ADR-0024): tells the frontend how to behave. Carries no secret, address or license detail."""

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core.edition import current_edition

router = APIRouter(prefix="/meta", tags=["meta"])


class EditionInfo(BaseModel):
    mode: Literal["cloud", "self_host"]
    auth_provider: Literal["workos", "local", "oidc"]
    billing_enabled: bool
    # No settings flag exists for sign-up, so the rule is derived from the edition: cloud accepts open sign-up
    # (hosted WorkOS flow); self_host is invite_only (only BOOTSTRAP_ADMIN_EMAIL may join without an invitation).
    signup: Literal["open", "invite_only"]
    ee_features: list[str]


@router.get("/edition", response_model=EditionInfo)
def edition(request: Request) -> EditionInfo:
    settings = request.app.state.settings
    edition = current_edition(settings)  # mesma fonte do resolver; o token nunca sai daqui
    enterprise = edition.mode == "enterprise"
    return EditionInfo(
        mode=settings.deployment_mode,  # nunca "enterprise": o frontend leria como cloud; use ee_features
        auth_provider=settings.auth_provider,
        billing_enabled=bool(request.app.state.billing_provider.configured),  # same source as /plans billing_configured
        signup="invite_only" if settings.deployment_mode == "self_host" else "open",
        ee_features=list(edition.license.features) if enterprise and edition.license else [],
    )
