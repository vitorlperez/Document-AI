"""Chaves públicas Ed25519 aceitas para verificar licenças (lista, para rotação).

Cada item é a chave pública *raw* (32 bytes) em base64 padrão.

Nenhuma chave real está embutida: o titular gera o par fora do repositório
(``python -m ee.scripts.sign_license --generate-keypair --key-file <caminho>``),
guarda a chave privada no cofre e cola aqui a pública impressa. Enquanto a lista
estiver vazia, toda licença resulta em ``unknown_key`` e a instância roda como community.
"""

PUBLIC_KEYS: list[str] = []
