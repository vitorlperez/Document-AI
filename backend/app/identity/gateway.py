"""Pluggable authentication gateway: the Protocol the routes call and its factory.

Importing this module never imports a provider SDK; ``build_auth_gateway`` loads
the provider module on demand.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.identity.auth import (
    AuthenticationUnavailable,
    HostedAuthenticationRequired,
    VerifiedIdentity,
)

if TYPE_CHECKING:
    from app.core.config import Settings


class AuthGateway(Protocol):
    """What the routes call through ``request.app.state.auth_gateway``."""

    provider: str

    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str: ...

    def exchange_code(self, *, code: str) -> VerifiedIdentity | HostedAuthenticationRequired: ...

    def authenticate_password(self, *, email: str, password: str, ip_address: str | None, user_agent: str | None): ...

    def register_account(self, *, email: str, ip_address: str | None, user_agent: str | None) -> None: ...

    def verify_email(self, *, token: str, code: str, ip_address: str | None, user_agent: str | None): ...

    def resend_verification(self, *, verification_id: str) -> None: ...

    def request_password_reset(self, *, email: str) -> None: ...

    def confirm_password_reset(self, *, token: str, password: str) -> str: ...

    def revoke_provider_session(self, *, session_id: str) -> None: ...


class _LocalAuthNotAvailable:
    """Placeholder until the local gateway exists: the app boots, every auth call fails clearly."""

    provider = "local"

    def _unavailable(self, *args, **kwargs):
        raise AuthenticationUnavailable("AUTH_PROVIDER=local ainda não disponível")

    authorization_url = exchange_code = authenticate_password = register_account = _unavailable
    verify_email = resend_verification = request_password_reset = confirm_password_reset = _unavailable
    revoke_provider_session = _unavailable


def build_auth_gateway(settings: Settings) -> AuthGateway:
    if settings.auth_provider == "workos":
        if settings.environment.strip().lower() == "production":
            workos_key = settings.workos_api_key.get_secret_value().strip() if settings.workos_api_key else ""
            missing = [name for name, value in (("WORKOS_API_KEY", workos_key),
                                                ("WORKOS_CLIENT_ID", (settings.workos_client_id or "").strip())) if not value]
            if missing:
                raise RuntimeError(f"AUTH_PROVIDER=workos in production requires {' and '.join(missing)}")
        from app.identity.workos_gateway import WorkOSAuthKitGateway

        return WorkOSAuthKitGateway(
            api_key=settings.workos_api_key.get_secret_value() if settings.workos_api_key else None,
            client_id=settings.workos_client_id,
            redirect_uri=settings.workos_redirect_uri,
        )
    if settings.auth_provider == "local":
        return _LocalAuthNotAvailable()  # T4 replaces this with LocalAuthGateway
    raise ValueError(f"unknown AUTH_PROVIDER: {settings.auth_provider!r}")
