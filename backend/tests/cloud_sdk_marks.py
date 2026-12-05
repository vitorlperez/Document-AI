"""Marcas de skip para testes que exigem os SDKs do extra [cloud] (workos/stripe).

O núcleo self-host instala sem esses SDKs; os testes abaixo exercitam o caminho cloud
(AUTH_PROVIDER=workos, o padrão do Settings) e só rodam quando o SDK está instalado.
"""

from importlib.util import find_spec

import pytest

requires_workos = pytest.mark.skipif(find_spec("workos") is None, reason="workos SDK (extra [cloud]) ausente")
requires_stripe = pytest.mark.skipif(find_spec("stripe") is None, reason="stripe SDK (extra [cloud]) ausente")
