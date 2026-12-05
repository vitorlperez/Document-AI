# Licença enterprise (`ee/`)

O núcleo self-host (este guia) é completo para uso interno: login local, conectores, busca e agente. Uma **licença
enterprise** ativa o plano *enterprise* da instância: um **teto de usuários ativos** e os recursos `ee/` listados na
licença (por exemplo `sso`). Preço e contratação: consulte.

## Como ativar

1. Coloque o token recebido (`ARQV1.…`) no `deploy/self-host/.env`:
   ```
   ENTERPRISE_LICENSE=<token>
   ```
2. `docker compose up -d` (recria api/worker/beat). O token é verificado **offline** (assinatura Ed25519) no boot da API
   e a cada resolução de plano; ele nunca é registrado em log.
3. Confira em `GET /meta/edition`: `mode` continua `self_host` e `ee_features` passa a listar os recursos da licença
   (a edição enterprise aparece só aí; uma licença sem recursos deixa a lista vazia). O log da API registra
   `edition=enterprise license_state=valid`.

A licença só vale em `DEPLOYMENT_MODE=self_host`. No modo hospedado ela é ignorada.

## Teto de usuários ativos

- O teto (`max_active_users` da licença) vale para a **instância inteira**: conta usuários distintos com membership
  ativa em qualquer organização. Uma pessoa em duas organizações ocupa um assento.
- Convite novo conta os ativos mais os e-mails com convite pendente (distintos, em todas as organizações). Convidar ou
  aceitar além do teto responde **402** com `code: "license_seat_limit"`, `limit` e `used`.
- Quem já é usuário ativo em outra organização não consome assento ao ser convidado ou aceitar.
- O teto **só barra entrada nova**. Ninguém é desativado ou removido por causa dele, e a instância nunca fica somente
  leitura por causa da licença.
- O administrador do bootstrap (sem membership) não consome assento; o dono de uma organização nova conta como ativo.

## Vencimento e carência

| Situação da licença | Resultado |
| --- | --- |
| Válida | Enterprise, com teto e recursos |
| Vencida há até 30 dias (carência) | Continua enterprise; o log avisa `grace period` |
| Vencida há mais de 30 dias | Volta a community: sem teto, recursos `ee/` desligados, nada fica somente leitura |
| Ausente, adulterada, com chave desconhecida ou formato inválido | Community; a instância sobe normalmente |

Membros que excedam um teto menor (renovação com menos assentos) continuam ativos; apenas novas entradas são barradas.

## Quando a licença não é reconhecida

A instância roda como community e o motivo aparece no log (`rejected (bad_signature | unknown_key | expired | …)` ou
`ee package is not installed`). A imagem precisa conter o diretório `backend/ee/` e a chave pública do emissor para
que a licença seja aceita.
