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

## SSO OIDC (`AUTH_PROVIDER=oidc`)

Com a feature `sso` na licença, os usuários entram pelo provedor de identidade (IdP) da empresa em vez de e-mail e senha.
É login por *authorization code* + PKCE (S256) contra **um** IdP OIDC por instância, testado com Google Workspace e
Microsoft Entra ID. SAML e SCIM não fazem parte.

**Como funciona**

- O `id_token` só é aceito com assinatura válida (JWKS do IdP) e `iss`, `aud`, `azp`, `nonce` e `exp` corretos; `alg=none`
  e HS256 são recusados.
- **PKCE, `state` e `nonce` presos ao navegador:** o cookie httponly de login (uso único, 10 min) guarda um segredo `R` que
  nunca vai ao IdP. O IdP recebe só `state = HMAC-SHA256(SECRET_KEY, "oidc-state|"+R)`; o verifier PKCE (S256) e o `nonce`
  saem de HMACs de `R`. Quem copia `code` + `state` da URL (log de proxy, histórico) não resgata o `code` sem esse cookie
  (RFC 9700 §2.1.1). Não há cookie extra. Trocar a `SECRET_KEY` só invalida logins em andamento; sessões e vínculos de conta
  continuam valendo.
- **Quem entra:** quem já tem conta, quem tem convite pendente e o `BOOTSTRAP_ADMIN_EMAIL` (primeiro administrador). Qualquer
  outra pessoa autenticada no IdP é recusada (`auth_error=rejected`) e **nenhuma conta é criada**.
- **Vínculo de conta:** na primeira entrada, o `sub` do IdP é vinculado à conta com o mesmo e-mail, desde que o IdP afirme que o
  e-mail é verificado (`email_verified=true`; no Entra, a claim opcional `xms_edov=true`). Se mais de uma conta tiver o
  mesmo e-mail, o login é recusado. Depois do vínculo, vale o `sub`.
- Com SSO ligado, a tela de login mostra só **Entrar com SSO**; senha, cadastro e recuperação de senha não existem.
- **Licença:** o boot da API **recusa subir** sem licença válida (ou em carência) com a feature `sso`. A licença é conferida
  de novo a cada login: se vencer além da carência, o login SSO para (mensagem de indisponível), sem apagar sessões nem dados.
  A imagem precisa conter `backend/ee/`.
- O boot não depende da rede: o *discovery* (`/.well-known/openid-configuration`) e o JWKS são buscados no primeiro login.
  O `OIDC_ISSUER` precisa ser `https://` (`http://localhost` só vale fora de produção, para testes).
- O logout encerra só a sessão do Arquivio; não há logout no IdP (RP-initiated logout).

### Variáveis de ambiente (serviço `api`)

| Variável | Obrigatória | Valor |
| --- | --- | --- |
| `AUTH_PROVIDER` | sim | `oidc` (só com `DEPLOYMENT_MODE=self_host`) |
| `OIDC_ISSUER` | sim | URL do emissor, exatamente como o IdP a publica em `iss` |
| `OIDC_CLIENT_ID` | sim | ID do cliente registrado no IdP |
| `OIDC_CLIENT_SECRET` | sim | segredo do cliente (nunca é logado) |
| `OIDC_REDIRECT_URI` | sim | `<PUBLIC_APP_URL>/api/auth/callback`, igual ao cadastrado no IdP |
| `OIDC_SCOPES` | não | padrão `openid email profile` |
| `OIDC_ALLOWED_DOMAINS` | não | domínios permitidos, separados por vírgula (ex.: `acme.com,acme.co`). **Google** (`OIDC_ISSUER=https://accounts.google.com`): só entra quem tem o claim `hd` (domínio Workspace) num desses domínios; o domínio do e-mail sozinho **não** vale. **Outros IdPs** (Entra, Keycloak…): vale o domínio do e-mail verificado (`email_verified` ou `xms_edov`). Vazio = sem restrição |
| `SECRET_KEY` | sim | ao menos 32 bytes (`openssl rand -base64 48`) |
| `ENTERPRISE_LICENSE` | sim | token com a feature `sso` |

O `docker-compose.yml` do repositório fixa `AUTH_PROVIDER: local`. Sobrescreva só o serviço `api` com um
`deploy/self-host/docker-compose.override.yml` (o Worker e o Beat continuam como estão):

```yaml
services:
  api:
    environment:
      AUTH_PROVIDER: oidc
      OIDC_ISSUER: ${OIDC_ISSUER:?}
      OIDC_CLIENT_ID: ${OIDC_CLIENT_ID:?}
      OIDC_CLIENT_SECRET: ${OIDC_CLIENT_SECRET:?}
      OIDC_REDIRECT_URI: ${PUBLIC_APP_URL}/api/auth/callback
```

Ponha `OIDC_ISSUER`, `OIDC_CLIENT_ID` e `OIDC_CLIENT_SECRET` no `.env`, rode `docker compose up -d` e confira em
`GET /meta/edition`: `auth_provider` passa a ser `oidc` e `ee_features` lista `sso`.

### Microsoft Entra ID

1. Em **Microsoft Entra ID → App registrations → New registration**: tipo de conta "Somente este diretório" e, em
   **Redirect URI**, plataforma **Web** com `<PUBLIC_APP_URL>/api/auth/callback`.
2. Em **Certificates & secrets**, crie um *client secret* → `OIDC_CLIENT_SECRET`. O *Application (client) ID* é o
   `OIDC_CLIENT_ID`.
3. Em **Token configuration → Add optional claim → ID**, adicione `email` e **`xms_edov`** (aceite a permissão de Graph que o
   portal oferecer). O Entra não emite `email_verified`; sem `xms_edov` o vínculo por e-mail fica fechado e só entra quem já
   tem identidade vinculada (use isto de propósito se não confia nos e-mails do diretório).
4. Em **Manifest**, confirme `"requestedAccessTokenVersion": 2` (emissor v2).
5. `OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0` (o *Directory (tenant) ID*, não `common`).

### Google Workspace

1. No Google Cloud Console, em **APIs e serviços → Tela de consentimento OAuth**, escolha tipo **Interno** (só contas do seu
   domínio Workspace). É isto que realmente restringe o login ao seu domínio: **use "Interno"**. Com o tipo **Externo**,
   qualquer conta Google com e-mail verificado autentica (inclusive uma conta pessoal criada com um endereço corporativo,
   que o Google marca como `email_verified=true` sem ser dona do domínio), e o `OIDC_ISSUER` é o mesmo para todas elas.
   `OIDC_ALLOWED_DOMAINS=<seu-dominio>` é uma segunda barreira: no Google ela exige o `hd` do token, que só contas do seu
   Workspace trazem. Ela não substitui o "Interno"; e como o vínculo por e-mail continua exigindo convite ou conta
   existente, remova rapidamente a conta (Membership) de quem sai da empresa.
2. Em **Credenciais → Criar credenciais → ID do cliente OAuth**, tipo **Aplicativo da Web**, com o URI de redirecionamento
   `<PUBLIC_APP_URL>/api/auth/callback`. Copie o ID e o segredo para `OIDC_CLIENT_ID` e `OIDC_CLIENT_SECRET`.
3. `OIDC_ISSUER=https://accounts.google.com`. O Google emite `email_verified`, então o vínculo por e-mail funciona sem
   ajustes.

### Solução de problemas

| Sintoma | Causa provável |
| --- | --- |
| A API não sobe: `requires a valid ENTERPRISE_LICENSE with the sso feature` | licença ausente, vencida além da carência, sem `sso` ou `ee/` fora da imagem |
| A API não sobe: `requires OIDC_…` ou `https:// OIDC_ISSUER` | variável faltando ou emissor sem https |
| Volta ao login com `auth_error=rejected` | pessoa sem convite/conta, e-mail não verificado (Entra sem `xms_edov`), e-mail duplicado ou `id_token` inválido; veja o log `document_intelligence.auth.oidc` |
| `auth_error=unavailable` (ao clicar em "Entrar com SSO" ou na volta do IdP) | IdP ou JWKS inacessível ou com resposta inválida, discovery com `issuer` diferente do configurado ou com endpoint `http://`, ou licença vencida além da carência. A causa exata sai no log `document_intelligence.auth` (`auth login unavailable: …` / `auth callback exchange unavailable: …`) |
