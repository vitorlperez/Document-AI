"""Guarda de empacotamento: ee/ precisa entrar no wheel e na imagem; ee/scripts não."""

import re
import tomllib
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _wheel_cfg() -> dict:
    data = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    return data["tool"]["hatch"]["build"]["targets"]["wheel"]


def test_ee_esta_em_packages_do_wheel():
    assert "ee" in _wheel_cfg()["packages"]


def test_ee_scripts_excluido_do_wheel():
    assert "ee/scripts" in _wheel_cfg().get("exclude", [])


def test_dockerfile_copia_ee_antes_do_ultimo_uv_sync():
    lines = (BACKEND / "Dockerfile").read_text().splitlines()
    copy_ee = [i for i, ln in enumerate(lines) if re.match(r"\s*COPY\s+ee\s+\./ee\b", ln)]
    syncs = [i for i, ln in enumerate(lines) if re.search(r"\buv sync\b", ln)]
    assert copy_ee, "Dockerfile sem COPY ee ./ee"
    assert syncs and copy_ee[0] < syncs[-1]
