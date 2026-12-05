"""Paridade entre o beat_schedule (importado por `celery -A app.ingestion.tasks beat`) e o Settings.

O beat só importa app.ingestion.tasks e não pode exigir os segredos da API; mesmo assim a flag dos robôs Drive SA
precisa resolver igual ao Settings: explícita vence, senão DEPLOYMENT_MODE (cloud liga, self_host desliga).
Cada caso roda num processo novo com ambiente limpo, como o beat real.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings

BACKEND = Path(__file__).resolve().parents[2]
SA_TASKS = {"drive-sa-access-retention", "drive-sa-pool-tick"}
DB = "postgresql+psycopg://test:test@localhost/test"
SELF_HOST = {"AUTH_PROVIDER": "local", "EMAIL_PROVIDER": "log", "BOOTSTRAP_ADMIN_EMAIL": "admin@example.com"}
CASES = [
    pytest.param({}, id="padrao-sem-modo-nem-flag"),
    pytest.param({"DEPLOYMENT_MODE": "cloud"}, id="cloud-sem-flag"),
    pytest.param({"DEPLOYMENT_MODE": "self_host", **SELF_HOST}, id="self_host-sem-flag"),
    pytest.param({"DEPLOYMENT_MODE": "cloud", "GOOGLE_DRIVE_SA_ENABLED": "false"}, id="cloud-explicito-false"),
    pytest.param({"DEPLOYMENT_MODE": "self_host", "GOOGLE_DRIVE_SA_ENABLED": "true", **SELF_HOST}, id="self_host-explicito-true"),
]


@pytest.fixture(autouse=True)
def _sem_flag_do_conftest(monkeypatch):
    # O conftest fixa a flag em false no processo do pytest; o Settings deste teste precisa do padrão real.
    for name in ("GOOGLE_DRIVE_SA_ENABLED", "DEPLOYMENT_MODE", "GOOGLE_SA_KEY_ENCRYPTION_KEY"):
        monkeypatch.delenv(name, raising=False)


def clean_env(extra: dict[str, str]) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "VIRTUAL_ENV", "LANG", "SYSTEMROOT"}}
    return {**base, "DATABASE_URL": DB, "GOOGLE_SA_KEY_ENCRYPTION_KEY": Fernet.generate_key().decode(), **extra}


def beat_sa_tasks(env: dict[str, str]) -> set[str]:
    code = "import json; from app.ingestion.tasks import celery_app as c; print(json.dumps(sorted(c.conf.beat_schedule)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env, capture_output=True, text=True, check=True)
    return SA_TASKS & set(json.loads(out.stdout.strip().splitlines()[-1]))


@pytest.mark.parametrize("extra", CASES)
def test_beat_schedule_segue_o_settings(extra):
    env = clean_env(extra)
    enabled = Settings(_env_file=None, **{k.lower(): v for k, v in env.items() if k in {
        "DATABASE_URL", "GOOGLE_SA_KEY_ENCRYPTION_KEY", "DEPLOYMENT_MODE", "AUTH_PROVIDER", "EMAIL_PROVIDER",
        "BOOTSTRAP_ADMIN_EMAIL", "GOOGLE_DRIVE_SA_ENABLED"}}).google_drive_sa_enabled
    assert beat_sa_tasks(env) == (SA_TASKS if enabled else set())


def test_beat_importa_sem_segredos_da_api():
    env = {k: v for k, v in clean_env({"DEPLOYMENT_MODE": "cloud"}).items() if k != "GOOGLE_SA_KEY_ENCRYPTION_KEY"}
    assert beat_sa_tasks(env) == SA_TASKS
