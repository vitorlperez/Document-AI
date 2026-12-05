"""Pacote Arquivio Enterprise (licença comercial própria; ver ee/LICENSE.txt).

O núcleo só importa este pacote em ``app/core/edition.py``.
"""

from ee.license.verify import verify_license

__all__ = ["verify_license"]
