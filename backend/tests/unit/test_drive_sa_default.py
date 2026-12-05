"""Padrão dos robôs Drive SA por DEPLOYMENT_MODE: cloud liga, self_host desliga; o valor explícito vence.

O padrão vale em todo componente que carrega Settings; a chave só é exigida no boot da API e do worker.
"""

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import Settings

DB = "postgresql+psycopg://test:test@localhost/test"
SELF_HOST = {"deployment_mode": "self_host", "auth_provider": "local", "email_provider": "log",
             "bootstrap_admin_email": "admin@example.com"}
ENV = ("DEPLOYMENT_MODE", "AUTH_PROVIDER", "EMAIL_PROVIDER", "GOOGLE_DRIVE_SA_ENABLED",
       "GOOGLE_SA_KEY_ENCRYPTION_KEY", "BOOTSTRAP_ADMIN_EMAIL", "ENVIRONMENT")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


def make(**overrides) -> Settings:
    return Settings(_env_file=None, database_url=DB, **overrides)


def fernet() -> str:
    return Fernet.generate_key().decode()


def test_cloud_sem_flag_liga_os_robos():
    s = make(google_sa_key_encryption_key=fernet())
    assert s.deployment_mode == "cloud" and s.google_drive_sa_enabled is True


def test_cloud_sem_flag_e_sem_chave_fernet_carrega_mas_recusa_o_boot():
    s = make()
    assert s.google_drive_sa_enabled is True
    with pytest.raises(ValueError, match="GOOGLE_SA_KEY_ENCRYPTION_KEY is required"):
        s.require_sa_key()


def test_self_host_sem_flag_desliga_os_robos_sem_exigir_chave():
    s = make(**SELF_HOST)
    assert s.google_drive_sa_enabled is False
    assert s.google_sa_enabled_for("any-org") is False


def test_explicito_vence_nos_dois_modos():
    assert make(google_drive_sa_enabled=False).google_drive_sa_enabled is False
    s = make(google_drive_sa_enabled=True, google_sa_key_encryption_key=fernet(), **SELF_HOST)
    assert s.google_drive_sa_enabled is True


def test_explicito_vence_pela_variavel_de_ambiente(monkeypatch):
    monkeypatch.setenv("GOOGLE_DRIVE_SA_ENABLED", "false")
    assert make().google_drive_sa_enabled is False


def test_self_host_explicito_true_sem_chave_fernet_continua_valueerror():
    with pytest.raises(ValueError, match="GOOGLE_SA_KEY_ENCRYPTION_KEY is required"):
        make(google_drive_sa_enabled=True, **SELF_HOST).require_sa_key()


def test_chave_fernet_invalida_recusa_o_settings():
    with pytest.raises(ValidationError, match="Fernet key"):
        make(google_sa_key_encryption_key="not-a-fernet-key")


def test_chave_dos_robos_igual_a_do_oauth_google_recusa_o_settings():
    key = fernet()
    with pytest.raises(ValidationError, match="dedicated encryption key"):
        make(google_sa_key_encryption_key=key, google_token_encryption_key=key)
