"""Pluggable authentication gateway: the Protocol the routes call and its factory.

Importing this module never imports a provider SDK; ``build_auth_gateway`` loads
the provider module on demand.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.identity.auth import (
    HostedAuthenticationRequired,
    VerifiedIdentity,
)

if TYPE_CHECKING:
    from app.core.config import Settings


class AuthGateway(Protocol):
    """What the routes call through ``request.app.state.auth_gateway``."""

    provider: str
    # Optional capability (not part of the structural contract): a gateway that sets ``supports_device_tokens = True``
    # (the local one) gets the browser's device cookie as ``authenticate_password(..., device_token=...)`` and may
    # return ``VerifiedIdentity.device_token`` for the route to set. Gateways that omit it never see either.
    # Same for ``uses_login_state = True`` (the OIDC one): ``/auth/login`` hands ``authorization_url(state=R)`` a secret R
    # that lives only in the httponly cookie; the gateway sends the IdP ``login_state(R)`` instead. The callback checks the
    # URL state against ``login_state(cookie)`` and passes R to ``exchange_code(..., state=R)``, from which that gateway
    # derives its PKCE verifier and nonce (a code+state copied from the URL is then useless without the cookie).

    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str: ...

    def exchange_code(self, *, code: str, state: str | None = None) -> VerifiedIdentity | HostedAuthenticationRequired: ...

    def authenticate_password(self, *, email: str, password: str, ip_address: str | None, user_agent: str | None): ...

    def register_account(self, *, email: str, ip_address: str | None, user_agent: str | None) -> None: ...

    def verify_email(self, *, token: str, code: str, ip_address: str | None, user_agent: str | None): ...

    def resend_verification(self, *, verification_id: str) -> None: ...

    def request_password_reset(self, *, email: str) -> None: ...

    def confirm_password_reset(self, *, token: str, password: str) -> str: ...

    def revoke_provider_session(self, *, session_id: str) -> None: ...


def build_auth_gateway(settings: Settings, *, session_factory=None, email_delivery=None) -> AuthGateway:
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
        if session_factory is None:
            raise RuntimeError("AUTH_PROVIDER=local requires a database session factory")
        from app.identity.local_gateway import MIN_SECRET_KEY_BYTES, LocalAuthGateway

        # Only the API builds this gateway, so only the API needs the pepper (Worker/Beat/MCP load Settings without it).
        secret_key = settings.secret_key.get_secret_value().strip() if settings.secret_key else ""
        if len(secret_key.encode("utf-8")) < MIN_SECRET_KEY_BYTES:
            raise RuntimeError(
                f"AUTH_PROVIDER=local requires SECRET_KEY with at least {MIN_SECRET_KEY_BYTES} bytes "
                "(it peppers the e-mail token and device-cookie hashes), e.g. `openssl rand -base64 48`")
        return LocalAuthGateway(
            session_factory=session_factory, email_delivery=email_delivery, app_url=settings.public_app_url or "",
            secret_key=secret_key,
        )
    if settings.auth_provider == "oidc":
        return _build_oidc_gateway(settings, session_factory)
    raise ValueError(f"unknown AUTH_PROVIDER: {settings.auth_provider!r}")


def _build_oidc_gateway(settings: Settings, session_factory) -> AuthGateway:
    """SSO OIDC (ee/auth): refuses to boot without a valid (or grace) license carrying the ``sso`` feature."""
    from app.core.edition import current_edition, load_oidc_gateway_builder

    if session_factory is None:
        raise RuntimeError("AUTH_PROVIDER=oidc requires a database session factory")
    edition = current_edition(settings)
    if edition.mode != "enterprise" or edition.license is None or "sso" not in edition.license.features:
        state = edition.license_state or "absent"
        raise RuntimeError(
            "AUTH_PROVIDER=oidc requires a valid ENTERPRISE_LICENSE with the `sso` feature "
            f"(license state: {state}); use AUTH_PROVIDER=local or install a license that includes SSO")
    missing = [name for name, value in (
        ("OIDC_ISSUER", (settings.oidc_issuer or "").strip()),
        ("OIDC_CLIENT_ID", (settings.oidc_client_id or "").strip()),
        ("OIDC_CLIENT_SECRET", settings.oidc_client_secret.get_secret_value().strip() if settings.oidc_client_secret else ""),
        ("OIDC_REDIRECT_URI", (settings.oidc_redirect_uri or "").strip()),
    ) if not value]
    if missing:
        raise RuntimeError(f"AUTH_PROVIDER=oidc requires {', '.join(missing)}")
    return load_oidc_gateway_builder()(settings, session_factory, edition)
