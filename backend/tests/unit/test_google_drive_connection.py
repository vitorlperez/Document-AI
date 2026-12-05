import importlib
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.scoping import OrganizationScope
from app.identity.models import UserSession
from app.integrations.google_drive import (
    GOOGLE_DRIVE_READONLY_SCOPE,
    CredentialCipher,
    GoogleAccessDenied,
    GoogleConnectionService,
    GoogleCredentials,
    GoogleCursorInvalid,
    GoogleDriveOAuthClient,
    GoogleOAuthInvalid,
    GoogleOAuthUnavailable,
    GoogleRefreshTokenInvalid,
    GoogleRemoteUnauthorized,
    RemoteFolder,
)
from app.integrations.models import OAuthConnectionState
from app.organizations.models import Membership, MembershipRole
from tests.cloud_sdk_marks import requires_workos


@pytest.fixture(autouse=True)
def no_source_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.integrations.google_drive.require_source_quota", lambda *args, **kwargs: None)


class FakeSession:
    def __init__(self, scalar_results: list[object | None]) -> None:
        self.scalar_results = list(scalar_results)
        self.added: list[object] = []
        self.flush_count = 0

    def scalar(self, statement: object) -> object | None:
        return self.scalar_results.pop(0)

    def scalars(self, statement: object) -> list[object]:
        return []

    def add(self, value: object) -> None:
        self.added.append(value)

    def flush(self) -> None:
        self.flush_count += 1


class FakeGooglePort:
    def __init__(self) -> None:
        self.authorization_calls: list[dict[str, str]] = []
        self.codes: list[str] = []
        self.credentials = GoogleCredentials("google-access-token", "google-refresh-token", None)
        self.authorized_email = "drive-owner@example.test"
        self.folders = [RemoteFolder("folder-1", "Client A")]

    def authorization_url(self, *, state: str, scope: str) -> str:
        self.authorization_calls.append({"state": state, "scope": scope})
        return f"https://google.example.test/auth?state={state}"

    def exchange_code(self, *, code: str) -> GoogleCredentials:
        self.codes.append(code)
        return self.credentials

    def account_email(self, *, credentials: GoogleCredentials) -> str | None:
        assert credentials == self.credentials
        return self.authorized_email

    def list_folders(self, *, credentials: GoogleCredentials) -> list[RemoteFolder]:
        assert credentials == self.credentials
        return self.folders


def active_member(organization_id, user_id, role: MembershipRole) -> Membership:
    return Membership(
        organization_id=organization_id,
        user_id=user_id,
        role=role,
        is_active=True,
    )


def test_credential_cipher_is_reversible_only_with_key_and_never_returns_plaintext() -> None:
    cipher = CredentialCipher(Fernet.generate_key().decode())
    credentials = GoogleCredentials("access-secret", "refresh-secret", datetime.now(UTC))

    ciphertext = cipher.encrypt(credentials)

    assert ciphertext != credentials.access_token
    assert credentials.refresh_token not in ciphertext
    assert cipher.decrypt(ciphertext) == credentials


def test_credential_cipher_requires_configured_key() -> None:
    with pytest.raises(GoogleOAuthUnavailable, match="encryption"):
        CredentialCipher(None).encrypt(GoogleCredentials("access", None, None))


def test_begin_binds_one_time_hashed_state_to_admin_org_and_session() -> None:
    organization_id, admin_id = uuid4(), uuid4()
    session = FakeSession([active_member(organization_id, admin_id, MembershipRole.ADMIN)])
    port = FakeGooglePort()
    service = GoogleConnectionService(session, CredentialCipher(Fernet.generate_key().decode()))

    url = service.begin(
        scope=OrganizationScope(organization_id),
        user_id=admin_id,
        session_secret="server-session-secret",
        port=port,
    )

    state = session.added[0]
    assert isinstance(state, OAuthConnectionState)
    assert url.endswith(port.authorization_calls[0]["state"])
    assert port.authorization_calls[0]["scope"] == GOOGLE_DRIVE_READONLY_SCOPE
    assert state.organization_id == organization_id
    assert state.user_id == admin_id
    assert state.state_hash == sha256(port.authorization_calls[0]["state"].encode()).hexdigest()
    assert state.session_hash == sha256(b"server-session-secret").hexdigest()
    assert port.authorization_calls[0]["state"] not in state.state_hash
    assert state.expires_at > datetime.now(UTC)


def test_member_cannot_start_google_connection() -> None:
    organization_id, member_id = uuid4(), uuid4()
    session = FakeSession([None])
    service = GoogleConnectionService(session, CredentialCipher(Fernet.generate_key().decode()))

    with pytest.raises(GoogleAccessDenied):
        service.begin(
            scope=OrganizationScope(organization_id),
            user_id=member_id,
            session_secret="session-secret",
            port=FakeGooglePort(),
        )
    assert session.added == []


def test_complete_rejects_mismatched_state_without_exchanging_code() -> None:
    session = FakeSession([None])
    port = FakeGooglePort()
    service = GoogleConnectionService(session, CredentialCipher(Fernet.generate_key().decode()))

    with pytest.raises(GoogleOAuthInvalid):
        service.complete(raw_state="wrong-state", code="authorization-code", session_secret="session", port=port)
    assert port.codes == []
    assert session.added == []


def test_complete_encrypts_credentials_marks_state_consumed_and_never_stores_tokens() -> None:
    organization_id, admin_id = uuid4(), uuid4()
    raw_state, session_secret = "oauth-state", "server-session"
    state = OAuthConnectionState(
        organization_id=organization_id,
        user_id=admin_id,
        session_hash=sha256(session_secret.encode()).hexdigest(),
        state_hash=sha256(raw_state.encode()).hexdigest(),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    active_session = UserSession(
        user_id=admin_id,
        secret_hash=sha256(session_secret.encode()).hexdigest(),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    session = FakeSession([state, active_session, active_member(organization_id, admin_id, MembershipRole.OWNER)])
    cipher = CredentialCipher(Fernet.generate_key().decode())
    port = FakeGooglePort()

    source = GoogleConnectionService(session, cipher).complete(
        raw_state=raw_state,
        code="authorization-code",
        session_secret=session_secret,
        port=port,
    )

    assert port.codes == ["authorization-code"]
    assert state.consumed_at is not None
    assert source.organization_id == organization_id
    assert source.provider == "google_drive"
    assert source.status == "connected"
    assert source.account_email == "drive-owner@example.test"
    assert source.encrypted_credentials != "google-access-token"
    assert "google-access-token" not in source.encrypted_credentials
    assert cipher.decrypt(source.encrypted_credentials) == port.credentials


@requires_workos
def test_application_uses_real_google_oauth_client_when_constructed(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db")
    main = importlib.import_module("app.main")
    settings = Settings(
        database_url="postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db",
        google_oauth_client_id="google-client-id",
        google_oauth_client_secret="google-client-secret",
        google_oauth_redirect_uri="https://api.example.test/callback",
    )

    app = main.create_app(settings)

    assert isinstance(app.state.google_drive_port, GoogleDriveOAuthClient)
    authorization_url = app.state.google_drive_port.authorization_url(
        state="opaque-state", scope=GOOGLE_DRIVE_READONLY_SCOPE
    )
    assert "accounts.google.com" in authorization_url
    assert "client_id=google-client-id" in authorization_url
    assert "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.readonly" in authorization_url


def test_google_client_reads_authorized_account_email_without_expanding_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def get(url: str, **kwargs: object) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(
            200,
            json={"user": {"emailAddress": "Drive.Owner@Example.Test"}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("app.integrations.google_drive.httpx.get", get)
    client = GoogleDriveOAuthClient(client_id="id", client_secret="secret", redirect_uri="https://example.test/callback")

    email = client.account_email(credentials=GoogleCredentials("access-token", None, None))

    assert email == "drive.owner@example.test"
    assert calls == [{"url": "https://www.googleapis.com/drive/v3/about", "params": {"fields": "user(emailAddress)"}, "headers": {"Authorization": "Bearer access-token"}, "timeout": 10}]


def test_google_client_marks_unauthorized_account_metadata_as_remote_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def get(url: str, **_: object) -> httpx.Response:
        return httpx.Response(403, request=httpx.Request("GET", url))

    monkeypatch.setattr("app.integrations.google_drive.httpx.get", get)
    client = GoogleDriveOAuthClient(client_id="id", client_secret="secret", redirect_uri="https://example.test/callback")

    with pytest.raises(GoogleRemoteUnauthorized):
        client.account_email(credentials=GoogleCredentials("access-token", None, None))


def test_google_client_refreshes_access_token_and_preserves_original_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def post(url: str, **kwargs: object) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(
            200,
            json={"access_token": "new-access", "expires_in": 3600},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr("app.integrations.google_drive.httpx.post", post)
    before = datetime.now(UTC)
    credentials = GoogleDriveOAuthClient(
        client_id="id", client_secret="secret", redirect_uri="https://example.test/callback"
    ).refresh_access_token(refresh_token="original-refresh")

    assert credentials.access_token == "new-access"
    assert credentials.refresh_token == "original-refresh"
    assert credentials.expires_at is not None and credentials.expires_at >= before + timedelta(seconds=3599)
    assert calls == [{
        "url": "https://oauth2.googleapis.com/token",
        "data": {
            "client_id": "id",
            "client_secret": "secret",
            "refresh_token": "original-refresh",
            "grant_type": "refresh_token",
        },
        "timeout": 10,
    }]


def test_google_client_refresh_persists_rotated_refresh_token_and_maps_invalid_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GoogleDriveOAuthClient(
        client_id="id", client_secret="secret", redirect_uri="https://example.test/callback"
    )

    def rotated(url: str, **_: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr("app.integrations.google_drive.httpx.post", rotated)
    assert client.refresh_access_token(refresh_token="original-refresh").refresh_token == "rotated-refresh"

    def invalid(url: str, **_: object) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr("app.integrations.google_drive.httpx.post", invalid)
    with pytest.raises(GoogleRefreshTokenInvalid):
        client.refresh_access_token(refresh_token="revoked-refresh")


def test_google_changes_api_follows_pages_and_returns_latest_start_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    responses = [
        {"changes": [{"fileId": "one"}], "nextPageToken": "page-2"},
        {"changes": [{"fileId": "two"}], "newStartPageToken": "latest"},
    ]

    def get(url: str, **kwargs: object) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(
            200, json=responses.pop(0), request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("app.integrations.google_drive.httpx.get", get)
    client = GoogleDriveOAuthClient(client_id="id", client_secret="secret", redirect_uri="https://example.test/callback")

    page = client.changes(
        credentials=GoogleCredentials("access-token", None, None), page_token="page-1"
    )

    assert [item["fileId"] for item in page.changes] == ["one", "two"]
    assert page.new_start_page_token == "latest"
    assert calls[0]["params"]["pageToken"] == "page-1"
    assert calls[1]["params"]["pageToken"] == "page-2"


def test_google_changes_api_marks_expired_page_token_for_snapshot_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def get(url: str, **_: object) -> httpx.Response:
        return httpx.Response(410, request=httpx.Request("GET", url))

    monkeypatch.setattr("app.integrations.google_drive.httpx.get", get)
    client = GoogleDriveOAuthClient(client_id="id", client_secret="secret", redirect_uri="https://example.test/callback")

    with pytest.raises(GoogleCursorInvalid):
        client.changes(
            credentials=GoogleCredentials("access-token", None, None), page_token="expired"
        )


@pytest.mark.parametrize("refresh_token", ["refresh-secret", None])
@pytest.mark.parametrize("outcome", ["ok", "invalid_token", "network"])
def test_disconnect_revokes_best_effort_without_logging_tokens(monkeypatch, caplog, refresh_token, outcome):
    import logging

    from app.integrations.models import DataSource

    monkeypatch.setattr(logging.getLogger("document_intelligence"), "propagate", True)
    organization_id, user_id = uuid4(), uuid4()
    cipher = CredentialCipher(Fernet.generate_key().decode())
    source = DataSource(
        id=uuid4(), organization_id=organization_id, provider="google_drive",
        status="connected", account_email="owner@example.test",
        encrypted_credentials=cipher.encrypt(GoogleCredentials("access-secret", refresh_token, None)),
    )
    session = FakeSession([active_member(organization_id, user_id, MembershipRole.ADMIN), source])
    session.execute = lambda statement: None
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if outcome == "network":
            raise httpx.ConnectError("access-secret refresh-secret")
        return httpx.Response(
            400 if outcome == "invalid_token" else 200,
            json={"error": "invalid_token", "secret": "access-secret refresh-secret"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)
    result = GoogleConnectionService(session, cipher).disconnect(
        scope=OrganizationScope(organization_id), user_id=user_id, source_id=source.id,
    )

    assert calls == [("https://oauth2.googleapis.com/revoke", {
        "data": {"token": refresh_token or "access-secret"},
        "headers": {"Content-Type": "application/x-www-form-urlencoded"}, "timeout": 10,
    })]
    assert result.status == "disconnected" and result.encrypted_credentials is None
    assert result.account_email is None
    assert session.flush_count == 1
    if outcome != "ok":
        assert "google token revocation failed" in caplog.text
    assert "access-secret" not in str([record.__dict__ for record in caplog.records])
    assert "refresh-secret" not in str([record.__dict__ for record in caplog.records])
