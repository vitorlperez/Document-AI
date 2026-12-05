"""Guarda de empacotamento: ee/ entra no wheel e na imagem; ee/scripts fica fora
do wheel, do sdist e da imagem (.dockerignore)."""

import re
import tomllib
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _target_cfg(target: str) -> dict:
    data = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    return data["tool"]["hatch"]["build"]["targets"][target]


def _wheel_cfg() -> dict:
    return _target_cfg("wheel")


def _norm(pattern: str) -> str:
    """'/ee/scripts/', 'ee/scripts/**' e 'ee/scripts' são o mesmo padrão."""
    p = pattern.strip().removeprefix("/")
    return p.removesuffix("/**").removesuffix("/")


def test_ee_esta_em_packages_do_wheel():
    assert "ee" in _wheel_cfg()["packages"]


def test_ee_scripts_excluido_do_wheel():
    assert "ee/scripts" in map(_norm, _wheel_cfg().get("exclude", []))


def test_ee_scripts_excluido_do_sdist():
    assert "ee/scripts" in map(_norm, _target_cfg("sdist").get("exclude", []))


def test_ee_scripts_fora_da_imagem_docker():
    lines = (BACKEND / ".dockerignore").read_text().splitlines()
    ignored = {_norm(ln) for ln in lines if ln.strip() and not ln.startswith("#")}
    assert "ee/scripts" in ignored
    assert "ee" not in ignored, ".dockerignore não pode excluir ee/ inteiro"


def test_dockerfile_copia_ee_antes_do_ultimo_uv_sync():
    lines = (BACKEND / "Dockerfile").read_text().splitlines()
    copy_ee = [i for i, ln in enumerate(lines) if re.match(r"\s*COPY\s+ee\s+\./ee\b", ln)]
    syncs = [i for i, ln in enumerate(lines) if re.search(r"\buv sync\b", ln)]
    assert copy_ee, "Dockerfile sem COPY ee ./ee"
    assert syncs and copy_ee[0] < syncs[-1]


def test_packaging_declarado_nas_dependencias_de_runtime():
    """kombu importa packaging sem declarar; sem isto a imagem (--no-dev) quebra o worker."""
    data = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    names = {re.split(r"[\s<>=!~;\[]", dep, maxsplit=1)[0].lower() for dep in data["project"]["dependencies"]}
    assert "packaging" in names


def test_dockerfile_trava_import_do_transporte_redis_para_qualquer_extras():
    lines = (BACKEND / "Dockerfile").read_text().splitlines()
    assert 'RUN python -c "import kombu.transport.redis"' in [ln.strip() for ln in lines]
