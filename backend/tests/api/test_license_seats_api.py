"""T11: teto de usuários ativos da licença enterprise, ponta a ponta (self_host, SQLite). 402 `license_seat_limit`,
membros existentes intactos, licença vencida >30d volta a community sem read_only."""

from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.identity.models import User
from app.organizations.models import Membership, MembershipInvitation, MembershipRole
from tests.api.test_self_host_bootstrap import ADMIN, SELF_HOST, _client, _signup
from tests.license_helpers import license_key as _license_key
from tests.license_helpers import sign_token

license_key = (
    _license_key  # fixture reexportada pelo nome (um import direto geraria F811 nos parâmetros)
)

GUEST = "guest@example.com"


class Delivery:
    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    def send(self, *, recipient: str, invitation_url: str) -> None:
        self.sent.append({"recipient": recipient, "invitation_url": invitation_url})


def _boot(monkeypatch, license_key, **license_args):
    token = sign_token(license_key, **license_args)
    app, factory, email, engine = _client(monkeypatch, enterprise_license=token, **SELF_HOST)
    # os guards resolvem a edição pelas Settings globais (get_settings); aqui são as mesmas do app
    monkeypatch.setattr("app.audit_usage.service.get_settings", lambda: app.state.settings)
    app.state.invitation_delivery = Delivery()
    return app, factory, email, engine


@pytest.fixture()
def licensed(monkeypatch, license_key):
    app, factory, email, engine = _boot(monkeypatch, license_key, max_active_users=2)
    with TestClient(app) as client:
        _signup(client, email, ADMIN)
        yield client, factory, email
    engine.dispose()


def _create_org(client, name="Acme"):
    response = client.post("/organizations", json={"name": name, "account_type": "business"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _invite(client, org, address):
    return client.post(
        f"/organizations/{org}/members/invitations", json={"email": address, "role": "member"}
    )


def _add_active(factory, org_id, address):
    with factory.begin() as session:
        user = User(email=address)
        session.add(user)
        session.flush()
        session.add(
            Membership(
                organization_id=UUID(str(org_id)),
                user_id=user.id,
                role=MembershipRole.MEMBER,
                is_active=True,
            )
        )
        return user.id


def _active(factory) -> int:
    with factory() as session:
        return session.scalar(
            select(func.count()).select_from(Membership).where(Membership.is_active.is_(True))
        )


def test_invite_beyond_the_license_cap_is_402_and_keeps_members(licensed):
    client, factory, _ = licensed
    org = _create_org(client)  # o dono é o 1º usuário ativo
    assert _invite(client, org, "g1@example.com").status_code == 202  # 1 ativo + 0 pendentes < 2
    refused = _invite(client, org, "g2@example.com")  # 1 ativo + 1 pendente = 2
    assert refused.status_code == 402
    assert (refused.json()["code"], refused.json()["limit"], refused.json()["used"]) == (
        "license_seat_limit",
        2,
        2,
    )
    assert _active(factory) == 1
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(MembershipInvitation)) == 1


def test_cap_counts_users_across_organizations(licensed):
    client, factory, _ = licensed
    a = _create_org(client, "A")
    b = _create_org(client, "B")  # mesmo dono nas duas: continua 1 usuário
    _add_active(factory, a, "second@example.com")  # agora 2 ativos na instância
    refused = _invite(client, b, "g3@example.com")
    assert refused.status_code == 402 and refused.json()["code"] == "license_seat_limit"


def test_accept_over_cap_is_402_and_creates_no_membership(licensed):
    client, factory, email = licensed
    org = _create_org(client)
    assert _invite(client, org, GUEST).status_code == 202
    token_url = client.app.state.invitation_delivery.sent[-1]["invitation_url"]
    _add_active(factory, org, "filler@example.com")  # enche o teto por fora do convite pendente
    # o convidado cria conta e tenta aceitar
    guest = TestClient(client.app)
    _signup(guest, email, GUEST)
    response = guest.post(f"/invitations/{token_url.rsplit('/', 1)[1]}/accept")
    assert response.status_code == 402
    assert response.json()["code"] == "license_seat_limit"
    assert _active(factory) == 2


def test_license_expired_over_grace_is_community_without_cap_or_read_only(monkeypatch, license_key):
    app, factory, email, engine = _boot(
        monkeypatch, license_key, max_active_users=1, expires_in_days=-31
    )
    with TestClient(app) as client:
        _signup(client, email, ADMIN)
        org = _create_org(client)
        _add_active(factory, org, "second@example.com")
        assert _invite(client, org, "g1@example.com").status_code == 202  # sem teto, sem read_only
        assert client.get("/meta/edition").json()["mode"] == "self_host"
    engine.dispose()
