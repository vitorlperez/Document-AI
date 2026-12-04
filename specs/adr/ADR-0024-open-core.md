# ADR-0024: Arquivio open-core — licença, fronteira núcleo/ee, self-host sem Stripe/WorkOS, licença empresarial

- **Status:** Aceito
- **Data:** 2026-12-04
- **Decisor:** produto (usuário). Itens marcados ⚖️ dependem de parecer jurídico.
- **Relaciona-se com:** ADR-0001 (auth WorkOS), ADR-0010 (logout WorkOS), ADR-0022 (planos/entitlements), ADR-0023 (Stripe). **Emenda** o ADR-0001 (WorkOS deixa de ser o único provedor de identidade) e o ADR-0022 (nova fonte de entitlement `self_host`/`license`).
- **Base de código:** main em e35f52ed.

## Decisões do usuário

| # | Decisão |
|---|---|
| U1 | Núcleo em **AGPL-3.0 + CLA**. A troca do `LICENSE` acontece antes do lançamento do repositório novo, **após parecer jurídico** ⚖️; até lá o repositório atual segue MIT. |
| U2 | **CLA** (não DCO) para contribuições externas, com licença ampla ao titular. ⚖️ |
| U3 | **Sem teto de usuários** no Community. |
| U4 | **OIDC, SAML/SCIM, SharePoint e painel/exportação de auditoria** ficam em `ee/`. |
| U5 | `ee/` mora **no mesmo repositório** (`backend/ee/`). |
| U6 | Preço da licença empresarial **a definir**. |
| U7 | **Registrar a marca** "Arquivio" (ação humana, INPI). ⚖️ |

**Sequência de licença e lançamento** (termos fixos: **commit de corte** = e35f52ed, o estado MIT de referência antes do trabalho open-core (o repositório privado segue MIT depois dele); **troca do `LICENSE`** = a fronteira MIT/AGPL):

1. O repositório atual é **privado e segue MIT**. Ele nunca é publicado; só o repositório novo é.
2. O repositório novo, com histórico limpo, só é publicado **depois da troca do `LICENSE`** (AGPL-3.0 + CLA, após o parecer jurídico). Ele nasce de **um único commit inicial** (snapshot da árvore já com `LICENSE` AGPL-3.0), sem nenhum commit com `LICENSE` MIT e sem o histórico anterior. Portanto nada do valor novo (auth local, self-host, `ee/`) sai publicado sob MIT.
3. A tag `mit-final` apenas marca o commit de corte e35f52ed no repositório privado. Ela não implica publicação.

---

## Decisão (resumo)

1. **Licença:** núcleo em **AGPL-3.0** no lançamento do repositório novo, condicionado à troca do `LICENSE` e ao parecer jurídico (qualquer cópia já distribuída sob MIT continua MIT); código pago em `backend/ee/` sob **licença comercial própria**; **CLA** para contribuições externas. ⚖️
2. **Fronteira:** o núcleo é tudo que faz o produto funcionar para uma pessoa ou um time (ingestão, RAG, Espaços, conectores comuns, MCP, API pública, auth local). `ee/` é o que só empresa com time precisa (SSO OIDC/SAML, SCIM, painel e exportação de auditoria, SharePoint, licença por usuário ativo).
3. **Self-host sem Stripe/WorkOS:** `DEPLOYMENT_MODE=self_host` + `AUTH_PROVIDER=local`. O billing já desliga com `BILLING_PROVIDER=none` (backend/app/billing/provider.py:143-155). Faltam uma porta de auth e um ramo no resolvedor para a org não expirar sem trial.
4. **Licença empresarial:** chave **Ed25519 assinada offline**, verificada no boot e no resolvedor de entitlements, por **usuário ativo por instância**, sem phone-home. Depois do vencimento há 30 dias de carência e então as features `ee` desligam. Os dados nunca são bloqueados.
5. **Distribuição:** imagens versionadas no GHCR, `deploy/self-host/docker-compose.yml` (sem build) e `docs/self-host/`. A cloud (Railway) segue igual, com `DEPLOYMENT_MODE=cloud`, WorkOS e Stripe.

---

## Contexto (o código hoje)

- Repo hoje **privado** (`gh repo view --json visibility` → `PRIVATE`), MIT desde e35f52ed (2026-11-13), titular "Vitor Perez" (LICENSE:3). Autores: 536 commits "vitor perez", 6 "Claude" (`git log --format=%an`). Não há `ee/` nem CLA.
- O billing já é agnóstico e desligável: Protocol `BillingProvider` (backend/app/billing/provider.py:101), `NoBillingProvider` (provider.py:118), `build_provider` importa Stripe só com `name=="stripe"` (provider.py:143-155; import tardio em stripe_provider.py:154). O padrão é `billing_provider="none"` (backend/app/core/config.py:56) → 501 `billing_not_configured` (backend/app/entitlements/errors.py:37; rotas afetadas em backend/app/api/billing.py).
- O auth está **acoplado ao WorkOS**: import de topo `from workos import WorkOSClient` (backend/app/identity/auth.py:13-14), classe `WorkOSAuthKitGateway` (identity/auth.py:77) instanciada direto em `create_app` (backend/app/main.py:50, 144-148). Não há Protocol. As rotas chamam `request.app.state.auth_gateway.*` (backend/app/api/auth.py:216, 303, 380). O modelo de identidade já aceita vários provedores: `AuthIdentity.provider` (backend/app/identity/models.py:22), índice único `(provider, provider_subject)` (models.py:27). As sessões são opacas e locais (identity/auth.py:261).
- MCP: `resolve(subject)` fixa `AuthIdentity.provider == "workos"` (backend/app/mcp_server/auth.py:74); já existe modo chave estática de org (config.py:186).
- E-mail: portas `InvitationDeliveryPort`/`EmailDeliveryPort` (backend/app/organizations/delivery.py:17, 49), só com adaptador Resend (delivery.py:21, 53; main.py:149).
- Entitlements: a precedência é `comp > subscription > trial > legacy > expired` (backend/app/entitlements/resolver.py:166-202). Toda org nova recebe trial de `trial_days=14` (config.py:57; backend/app/entitlements/service.py:179-188). Sem assinatura, ela cai em `expired`/somente leitura (resolver.py:201). **Em self-host sem billing, toda org trava em 14 dias.** Esse é o bloqueio real do self-host hoje.
- As flags já existem e quase não são usadas: `FLAG_FIELDS` com `sso_enabled` e `audit_panel_enabled` (backend/app/entitlements/catalog.py:24). `sso_enabled` só aparece no resumo do plano (resolver.py:117; api/billing.py:127); não há SSO implementado.
- Em produção, a API exige `AUTH_PROXY_SECRET` e `AUTH_TRUSTED_PROXY_CIDRS` (config.py:126-135).
- O compose atual é de desenvolvimento e **constrói** as imagens (docker-compose.yml:1-4 `build: ./backend`; :182 `build: ./frontend`), com `ENVIRONMENT: development` (:38) e WorkOS/Resend (:80-83); `mcp`/`docling` por profile (:140). docs/deployment/ trata da nossa cloud (railway-production.md:67-80). `workos` e `stripe` são dependências obrigatórias (backend/pyproject.toml:26, 28). frontend/package.json:2 ainda se chama "site-creator-vinext-starter", sem campo `license`.

---

## Licença: 3 opções

Legenda das referências: [F] fonte primária, [S] fonte secundária.

| | **A. AGPL-3.0 + `ee/` comercial + CLA** (escolhida, U1) | **B. FSL-1.1-ALv2 + `ee/` comercial** | **C. Manter MIT + `ee/` comercial** |
|---|---|---|---|
| Referência | Cal.com [F] | Sentry [F fsl.software] | PostHog/Onyx/Mattermost [S] |
| Self-host grátis | Sim, inclusive uso interno de empresa | Sim, se não concorrer | Sim, sem restrição |
| Protege nossa cloud | Parcial: quem hospeda como serviço publica o fonte modificado; não impede concorrer | Forte por 2 anos por versão (proíbe "competing use"), depois Apache | Nenhuma |
| Faz time pagar | Só via `ee/` (SSO, SCIM, auditoria, SharePoint, suporte). Um teto de usuários no núcleo é só atrito técnico: um fork pode removê-lo legalmente | Igual a A | Igual a A |
| OSI / compras | OSI; algumas empresas proíbem AGPL | **Não OSI**; compras que exigem OSI recusam [S Dify/OSI] | OSI, menor atrito |
| Para ESTE produto | É RAG sobre documentos confidenciais: quem self-hosta é justamente quem compra SSO/auditoria, e a AGPL impede um concorrente de fechar o código e revender | Melhor se a ameaça principal for um "Arquivio hospedado" mais barato; o termo "competing use" é vago ⚖️ | Só se a meta for adoção máxima e a cloud ganhar por operação e marca |
| Custo | Trocar LICENSE + CLA; viável porque há praticamente um só titular | Igual a A | Zero |

**Variante registrada, não recomendada:** licença *source-available* com cláusula "não contornar a chave" (estilo ELv2) ou "uso interno até N usuários" (estilo n8n SUL). É a única forma de cobrar juridicamente pelo **uso por time** sem depender de features `ee`. Em troca, deixa de ser núcleo aberto e não é OSI. ⚖️

**Efeito do MIT atual (e35f52ed):**
- Quem obteve uma cópia sob MIT mantém os direitos MIT **para sempre sobre aquela versão** (pode forkar, hospedar, revender). Não dá para revogar; só as versões novas mudam de licença. Como o repositório atual é privado, isso vale só para quem recebeu cópia. ⚖️ (sem fonte primária; confirmar no parecer jurídico)
- Os 6 commits de autoria "Claude" e os co-authored levantam a questão da titularidade de código gerado por IA. ⚖️
- Mitigação: o repositório atual continua privado; só o repositório novo é publicado, depois da troca do `LICENSE`, a partir de um único commit inicial já com AGPL (sem commit MIT e sem histórico anterior). Marcar o commit de corte (`git tag mit-final e35f52ed`, só no repositório privado; push só com OK): a tag marca o estado MIT de referência e não implica publicação. O valor novo (self-host empacotado, auth local, SSO, auditoria, licença) nunca é publicado sob MIT.
- Marca: registrar "Arquivio" no INPI e publicar uma política de marca (fork não usa nome nem logo). Nenhuma licença dá essa proteção. ⚖️

---

## Fronteira núcleo vs ee/

Regra: o **núcleo** funciona completo para uma pessoa ou um time pequeno. **ee** só importa para empresa com TI/compliance. **cloud** é só da nossa operação: fica no repo aberto como adaptador opcional, desligado por padrão. Esconder o adaptador Stripe custa uma mudança e não protege nada.

| módulo/feature | núcleo/ee/cloud | path | motivo |
|---|---|---|---|
| Ingestão, parsing, OCR, Celery | núcleo | backend/app/ingestion/, backend/app/knowledge/ | É o produto |
| Busca, RAG, conversas, evidências | núcleo | backend/app/api/conversations.py, org_search.py, evidence.py | Idem |
| Orgs, memberships owner/admin/member, convites | núcleo | backend/app/organizations/models.py:23-26, backend/app/api/auth.py:459-590 | Multiusuário básico é segurança, não "SSO tax" |
| Espaços e acesso por pessoa | núcleo | backend/app/spaces/, backend/app/access/, backend/app/api/access_admin.py | Esconder permissão vira vazamento em self-host |
| Google Drive OAuth, Drive SA, OneDrive, Notion, ClickUp | núcleo | backend/app/integrations/{google_drive,google_drive_sa,onedrive,notion,clickup}.py | Estão no plano mais barato da cloud (catalog.py:46, 72); o self-host não pode ser pior que o plano Básico |
| SharePoint | **ee** | backend/app/integrations/sharepoint.py | Tenant M365 corporativo; na cloud só existe nos planos empresa (`ALL_PROVIDERS`, catalog.py:80). Decisão U4 |
| MCP com chave estática de org | núcleo | backend/app/mcp_server/, config.py:186 | Gera adoção e funciona sem IdP |
| MCP com JWT do IdP | núcleo (por provedor) | backend/app/mcp_server/auth.py:74 | Trocar o literal "workos" por `settings.auth_provider` |
| API pública v1, API keys, webhooks, automações | núcleo | backend/app/api/public_v1.py, backend/app/access/keys.py, backend/app/api/automations.py | Integração gera adoção |
| Auth local (senha + sessão) | núcleo (novo) | backend/app/identity/local_gateway.py | Sem isso não existe self-host |
| WorkOS AuthKit | cloud (opcional) | backend/app/identity/auth.py:77 → identity/workos_gateway.py | Nossa operação; extra `[cloud]` |
| SSO OIDC/SAML | **ee** (novo) | backend/ee/auth/oidc.py | Gatilho de compra nº 1 (Cal.com [F], Onyx [S], n8n [S]); a flag `sso_enabled` já existe (catalog.py:24) |
| SCIM | **ee** (futuro) | backend/ee/scim/ | Mesmo motivo; ainda não existe |
| Gravar audit log | núcleo | backend/app/audit_usage/models.py, backend/app/access/audit.py | Segurança; registrar não é cobrado |
| Painel, exportação e retenção longa de auditoria | **ee** | flag `audit_panel_enabled` (catalog.py:24, 81) | Compliance (Cal.com SIEM [F]) |
| Porta de billing, `NoBillingProvider`, `BillingService` | núcleo | backend/app/billing/provider.py, service.py | Inerte em self-host; não vale mover |
| Adaptador e catálogo Stripe, script de sync | cloud (opcional) | backend/app/billing/stripe_provider.py, stripe_catalog.py, backend/scripts/stripe_sync_catalog.py | Nossa cobrança; extra `[cloud]` |
| Resolvedor e guards de entitlements | núcleo | backend/app/entitlements/resolver.py, service.py | É onde a licença se pluga |
| Comps / PlatformStaff | núcleo (o 1º login do self-host vira PlatformStaff admin) | backend/app/entitlements/comps.py, backend/app/api/platform.py | O operador do self-host é o "staff" |
| Verificação de licença | **ee** (novo) | backend/ee/license/ | Chave e contagem de usuários |
| Landing, planos, termos, privacidade | cloud (oculto em self-host) | frontend/app/landing-page.tsx, business-landing.tsx, landing-plans.mjs, termos/, privacidade/ | Preços e textos jurídicos são do nosso serviço |
| UI de plano/checkout | cloud (oculto em self-host) | frontend/app/product/plan-ui.tsx, plan-model.ts | Sem billing, não há o que mostrar |
| E-mail: Resend; SMTP/log | Resend = cloud; SMTP/log = núcleo | backend/app/organizations/delivery.py:21, 53 | O self-host usa SMTP próprio ou nenhum |

`ee/` fica **no mesmo repo** (`backend/ee/`, pacote Python separado com LICENSE próprio), como Cal.com e PostHog. O núcleo nunca importa `ee` direto: `app/core/edition.py` tenta `import ee` e registra os ganchos. A alternativa (repo privado) foi descartada na U5.

---

## Self-host sem Stripe/WorkOS

**O que acopla hoje**

| acoplamento | path:linha | situação |
|---|---|---|
| Import de topo do SDK WorkOS | backend/app/identity/auth.py:13-14 | Quebra sem `workos` instalado |
| Gateway WorkOS instanciado direto | backend/app/main.py:50, 144-148 | Sem fábrica nem flag |
| Rotas falam com "o gateway" | backend/app/api/auth.py:216, 303, 380 | Bom: só falta um Protocol |
| MCP resolve sujeito só de WorkOS | backend/app/mcp_server/auth.py:74 | Literal "workos" |
| Dependências obrigatórias | backend/pyproject.toml:26, 28 | Passam a extra `[cloud]` |
| Variáveis WorkOS no compose | docker-compose.yml:80-82 | Sem `AUTH_PROVIDER` |
| E-mail só por Resend | backend/app/organizations/delivery.py:21, 53; main.py:149 | Sem SMTP |
| Trial expira sem billing | backend/app/entitlements/service.py:179-188; resolver.py:193-202 | Org fica somente leitura em 14 dias |
| Stripe | backend/app/billing/provider.py:143-155 | **Já desacoplado** |
| Proxy de auth em produção | backend/app/core/config.py:126-135 | O compose gera o segredo e o CIDR da rede docker |

**Abstração proposta**

```python
# backend/app/core/config.py — padrões mantêm a produção atual
deployment_mode: Literal["cloud", "self_host"] = "cloud"
auth_provider: Literal["workos", "local"] = "workos"       # "oidc" registrado por ee/
email_provider: Literal["resend", "smtp", "log"] = "resend"
smtp_host: str | None = None                               # obrigatório com email_provider="smtp"
smtp_port: int = 587                                       # 465 = TLS implícito
smtp_username: str | None = None
smtp_password: SecretStr | None = None
smtp_use_tls: bool = True                                  # login sem TLS é recusado (exceto porta 465)
# o remetente de todos os adaptadores é invitation_from_email (não há smtp_from)
enterprise_license: SecretStr | None = None
bootstrap_admin_email: str | None = None                   # obrigatório em self_host: único e-mail que vira o 1º admin
secret_key: SecretStr | None = None                        # SECRET_KEY: pepper (HKDF) dos tokens do auth local; ≥32 bytes, exigida por build_auth_gateway (API) com auth_provider=local
# validadores de Settings: self_host exige billing_provider "none", auth_provider "local", BOOTSTRAP_ADMIN_EMAIL;
# SECRET_KEY NÃO é validada em Settings (como as chaves WorkOS): só a API a usa, e build_auth_gateway (create_app) exige ≥32 bytes com auth_provider=local em qualquer deployment_mode; Worker/Beat/MCP carregam Settings sem ela;
#   smtp exige host e remetente; login SMTP sem TLS é recusado (exceto 465); email_provider=log é recusado com environment=production, em qualquer deployment_mode
#   produção. As chaves WorkOS NÃO são validadas em Settings (derrubaria Worker/MCP/scripts): a checagem fica em
#   build_auth_gateway, no boot da API.
```

```python
# backend/app/identity/gateway.py — Protocol extraído do que as rotas já chamam
class AuthGateway(Protocol):
    provider: str
    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str: ...
    def exchange_code(self, *, code: str) -> VerifiedIdentity | HostedAuthenticationRequired: ...
    def authenticate_password(self, *, email: str, password: str, ip_address: str | None, user_agent: str | None): ...
    def register_account(self, *, email: str, ip_address: str | None, user_agent: str | None) -> None: ...
    def verify_email(self, *, token: str, code: str, ip_address: str | None, user_agent: str | None): ...
    def resend_verification(self, *, verification_id: str) -> None: ...
    def request_password_reset(self, *, email: str) -> None: ...
    def confirm_password_reset(self, *, token: str, password: str) -> str: ...
    def revoke_provider_session(self, *, session_id: str) -> None: ...

def build_auth_gateway(settings: Settings, session_factory, email: EmailDeliveryPort) -> AuthGateway:
    # "workos" -> import tardio de app.identity.workos_gateway; "local" -> LocalAuthGateway;
    # outro nome -> registro preenchido por ee/ ("oidc"); desconhecido -> ValueError no boot.
```

- **Auth local (núcleo):** `LocalAuthGateway` com as tabelas `local_credentials(user_id PK/FK, password_hash, email_verified_at, global_failures, global_window_started_at, global_locked_until, updated_at)`, `local_auth_tokens` (`selector_hash` e `code_hash` são HMAC-SHA256 com pepper HKDF de `SECRET_KEY`, nunca o segredo em claro: o link de reset leva `token_urlsafe(32)` e não tem código; o código de 6 dígitos existe só na verificação de e-mail, com TTL, tentativas e orçamento de reenvio), `local_devices` (cookie de dispositivo, só o HMAC do segredo com rótulo próprio, com expiração) e `local_login_failures` (contador por conta+cliente); mais `instance_settings` (singleton do marcador de bootstrap). Hash `hashlib.scrypt` da stdlib (n=2**15, r=8, p=1, salt de 16 bytes; sem dependência nova). Emite `VerifiedIdentity(provider="local", provider_subject=str(user_id))`, então `IdentityService.establish_identity` (identity/auth.py:231), sessões e convites não mudam. Com `email_provider=log` os e-mails (códigos, links de reset e convites) vão para o log; só para desenvolvimento e testes: o `Settings` recusa `log` quando `environment=production`, em qualquer `deployment_mode` (self-host em produção exige `smtp` ou `resend`). O adaptador `log` ainda mascara destinatário e omite corpo/token se alguém contornar o validador.
- **Bootstrap (implementado):** um marcador único e irreversível, `instance_settings.bootstrap_completed_at` (tabela singleton, migração `20261024_0043`; preenchida na migração se já existir admin), decide tudo e é gravado dentro do lock consultivo do Postgres, na mesma transação do `PlatformStaff` (dois primeiros logins simultâneos geram um só admin; depois do marcador não há lock). Antes dele, só `BOOTSTRAP_ADMIN_EMAIL` (obrigatório em `self_host`) pode se inscrever sem convite e virar o 1º admin (upsert/reativação da linha `PlatformStaff`); banco com outros usuários e sem marcador (upgrade) nunca promove por login: só `scripts/platform_admin.py grant-staff --role admin`, que também grava o marcador. Depois do marcador a instância é só por convite para sempre, mesmo que o admin seja rebaixado, desativado ou apagado. `/auth/register` responde sempre o mesmo 200 `registration_pending` e, sem convite pendente, não envia nada; a cada login, conta sem membership precisa de convite pendente válido, de ser `BOOTSTRAP_ADMIN_EMAIL` (antes do marcador) ou de ser staff. `self_host` exige `auth_provider=local` até o OIDC do `ee/` trazer o seu próprio portão.
- **Quem cria organização no self-host (`require_self_host_gate`):** só admin de plataforma ativo ou membro ativo; convite aceito sozinho não vale (membro removido não cria org). Convite pendente (não aceito, revogado nem expirado) só permite entrar numa organização (`add_membership`), nunca fundar outra: `create_organization` chama o portão com `allow_pending_invitation=False`.
- **MCP no self-host:** com `auth_provider=local` o MCP não exige `MCP_ISSUER_URL`/`MCP_JWKS_URL`, não anuncia `authorization_servers` em `/.well-known/oauth-protected-resource`, falha no boot sem `MCP_STATIC_KEY_ENABLED=true` e recusa o verificador OAuth externo (não existe servidor de autorização local; um `sub` de emissor externo nunca é casado com o id de um usuário local) e funciona só com a chave estática de organização (`MCP_STATIC_KEY_ENABLED`). Com `workos` nada muda.
- **Auth local, decisões já implementadas:** senha com `scrypt` da stdlib; backoff de falhas em duas camadas (por conta+cliente e global da conta, janela de 24 h) com cookie de dispositivo que isenta o navegador já confirmado; e-mail por `smtp` ou `log`, e o `log` é recusado no boot com `environment=production`, em qualquer `deployment_mode`.
- **OIDC/SAML (ee):** `ee/auth/oidc.py` registra `auth_provider="oidc"` (authorization code + PKCE com `pyjwt`, já usado em mcp_server/auth.py:49). Só ativa com licença que contenha `sso`.
- **Billing desligável:** já existe. Falta só que `self_host` force `none`, que `GET /meta/edition` diga `billing_enabled=false` e que o frontend esconda planos e checkout.
- **Entitlements em self-host:** um ramo no início de `resolve_entitlement` (resolver.py:166): `if settings.deployment_mode == "self_host": return self_host_entitlement(org, edition.license)`. Sem licença, vale o plano `community`: limites de `Settings` como no `legacy` (catalog.py:117-131), `sso_enabled=False`, `audit_panel_enabled=False` e SharePoint fora de `allowed_providers`. Com licença válida, vale o plano `enterprise`, com as flags da licença. `start_trial` (service.py:179) vira no-op e nada fica `expired`.

---

## Mecânica da licença empresarial

```
ARQV1.<base64url(payload_json)>.<base64url(ed25519_sig(payload_bytes))>
payload = {"v":1,"license_id":"lic_…","customer":"<razão social>","issued_at":"2026-12-04",
           "expires_at":"2027-12-04","max_active_users":50,
           "features":["sso","scim","audit_panel","sharepoint"],"instance_id":null}
```
- Assinatura **Ed25519** com `cryptography`, que já é dependência (backend/pyproject.toml:9). A chave pública fica embutida em `backend/ee/license/public_keys.py` (lista, para rotação; `kid` entra na v2). A chave privada **nunca** vai para o repo: fica no cofre do usuário e é lida de arquivo local por `backend/ee/scripts/sign_license.py`.
- Entrada: `ENTERPRISE_LICENSE` (env), arquivo montado ou colagem na UI de admin (`instance_settings`, tabela de 1 linha).
- **Unidade:** usuário ativo por instância, isto é, usuário com ao menos 1 membership ativa e não desativado (modelo "activated user" do Mattermost [S]). Não se cobra por documento.
- **Onde verificar:**
  1. Boot: `app/core/edition.py::load_edition(settings)` é chamado em `create_app` (backend/app/main.py:130) e grava `app.state.edition = EditionInfo(mode, license | None, error | None)`. Licença inválida não derruba o boot: o erro vai para o log e a instância roda como community.
  2. Por request: `resolve_entitlement` (backend/app/entitlements/resolver.py:166) monta o plano `enterprise` a partir da licença, aproveitando o cache por sessão que já existe (resolver.py:236-248).
  3. Assentos: `require_seat_available` (backend/app/entitlements/service.py:85) passa a checar a instância. Com `ativos >= max_active_users`, convite ou aceite responde 402 `license_seat_limit`. Ninguém que já está dentro é bloqueado.
  4. Features: o `require_feature` que já existe (ADR-0022 D4) lê as flags do plano `enterprise`.
- **Vencimento:** até `expires_at` + 30 dias tudo continua funcionando, com banner. Depois as flags `ee` desligam e a instância volta a community. Os dados nunca são bloqueados.
- **Sendo honesto sobre a proteção:** sob AGPL, o operador pode legalmente remover o ramo do núcleo. O código de `ee/` não pode ser usado sem licença comercial, mas essa proteção é contratual, não criptográfica. ⚖️
- Sem telemetria obrigatória. Um contador anônimo de instâncias, opt-in, fica para o futuro.

---

## Distribuição self-host

- **Imagens:** `ghcr.io/<owner>/arquivio-backend:<semver>` (api, worker, beat, migrate e mcp usam a mesma) e `arquivio-frontend:<semver>`, publicadas pela CI quando há tag `v*` (`.github/workflows/release-images.yml`). A imagem self-host leva núcleo + `ee`, sem o extra `[cloud]`.
- **`deploy/self-host/docker-compose.yml`:** só `image:` fixas, sem `build:`. Variáveis: `ENVIRONMENT=production`, `DEPLOYMENT_MODE=self_host`, `AUTH_PROVIDER=local`, `BILLING_PROVIDER=none`, `EMAIL_PROVIDER=smtp` (`log` só em desenvolvimento/teste; recusado em produção) e `AUTH_TRUSTED_PROXY_CIDRS` da rede interna. `docling`/`mcp` ficam por profile, como hoje (docker-compose.yml:140), e o Postgres só na rede interna.
- **`deploy/self-host/.env.example`:** só o mínimo (`PUBLIC_APP_URL`, `OPENAI_API_KEY`, `AUTH_PROXY_SECRET` gerado com `openssl rand -hex 32`, chaves de criptografia dos conectores, `SMTP_URL` opcional, `ENTERPRISE_LICENSE` opcional).
- **Docs:** `docs/self-host/README.md` (instalar; atualizar = trocar a tag e rodar `migrate`; backup do volume; HTTPS via proxy reverso), `connectors.md` (cada operador cria os próprios apps OAuth e callbacks) e `enterprise.md`. `docs/deployment/` continua sendo a nossa cloud, e o `docker-compose.yml` da raiz continua sendo o de dev.
- Suporte: community = GitHub Issues; SLA só com a licença empresarial (PostHog [F]).

---

## Consequências, riscos e pendências

**Decisões U1–U7:** tomadas (ver "Decisões do usuário"). Restam as ações e os riscos abaixo.

**Ações pendentes (humanas)**
- **Parecer jurídico ⚖️** sobre a troca MIT → AGPL-3.0, o texto do CLA e a licença comercial de `ee/`, antes da troca efetiva do `LICENSE` e do lançamento do repositório novo.
- **Confirmar que o repositório atual nunca foi público** (o `gh` só mostra o estado de hoje) e quem já recebeu cópia, e registrar em canal privado o risco de dados reais no histórico antigo. Se já foi público, a premissa "MIT vale só para quem recebeu cópia" cai.
- **Registro da marca (U7):** INPI e política de marca.
- **Preço (U6):** definir valor, moeda (BRL e/ou USD), mínimo e NFS-e da licença (mesma questão do ADR-0023 S12).

**Riscos abertos**
- **MIT em e35f52ed:** quem receber uma cópia sob MIT a mantém para sempre. A mitigação é manter o repositório atual privado e publicar só o repositório novo, depois da troca do `LICENSE`, de um commit inicial já com AGPL; mais a marca. ⚖️
- **Histórico:** o repositório novo nasce de um único commit inicial; nem o commit de corte nem o histórico anterior são publicados.
- **Autoria de IA** (6 commits "Claude" + co-authored): titularidade para relicenciar. ⚖️
- **A AGPL afasta parte das empresas grandes**, justamente as compradoras. Mitigação: a licença comercial de `ee/` pode incluir dual license do núcleo.
- **O auth local é uma superfície de segurança nova** (senha, reset, força bruta). Reusar `_limit_auth` (backend/app/api/auth.py:215) e o rate limiter Redis (main.py:143), com revisão de segurança dedicada na entrega do auth local.
- **Railway:** os padrões novos mantêm cloud/workos/resend. O risco está na separação do extra `[cloud]`: se o Dockerfile de produção esquecer `EXTRAS=cloud`, a API sobe sem WorkOS. Acrescentar `python -c "import workos, stripe"` como checagem da imagem de produção.
- **Suporte a self-host** pesa para um time de uma pessoa: declarar community sem suporte (modelo PostHog).
- **Conectores em self-host:** cada operador precisa criar os próprios apps OAuth. O escopo restrito do Drive (ADR-0017) exige verificação do Google para quem hospedar. Documentar, não resolver.
- **Referências de mercado** (n8n, Mattermost, Supabase) vêm de fontes secundárias; não há fonte primária sobre verificação offline de chave nem sobre o texto do "competing use" da FSL.
