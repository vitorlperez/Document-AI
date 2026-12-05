# Arquivio self-host

Instalação do núcleo open-core com `docker compose`: login local (e-mail + código de verificação), sem cobrança,
Postgres + Redis + API + worker + beat + frontend. Os arquivos ficam em [`deploy/self-host/`](../../deploy/self-host/).

## Requisitos

- Docker Engine 24+ com Compose v2 (`docker compose version`), 4 GiB de RAM livres (OCR opcional: +6 GiB).
- Um servidor SMTP que envie o código de verificação do login (o modo `production` recusa `EMAIL_PROVIDER=log`).
- Opcional: chave da OpenAI (`OPENAI_API_KEY`), domínio com DNS apontado para o servidor (para TLS automático).
- Um checkout deste repositório (o compose usa os Dockerfiles quando você builda localmente).

## 1. Gerar o `.env`

```bash
cd deploy/self-host
cp .env.example .env
openssl rand -hex 24      # POSTGRES_PASSWORD
openssl rand -base64 48   # SECRET_KEY
openssl rand -hex 32      # AUTH_PROXY_SECRET
```

Edite o `.env`: cole os três segredos, defina `BOOTSTRAP_ADMIN_EMAIL`, `PUBLIC_APP_URL`, `SMTP_*` e
`INVITATION_FROM_EMAIL`. O compose se recusa a subir (com a mensagem do que falta) se algum obrigatório estiver vazio.
Para testar sem domínio, use `SITE_ADDRESS=http://localhost` e `PUBLIC_APP_URL=http://localhost` com o profile `proxy`
(seção 3). Verifique antes de subir: `docker compose config -q` (exit 0 = ok).

## 2. Subir

```bash
docker compose up -d            # (com domínio/TLS: acrescente --profile proxy, seção 3) usa ghcr.io/vitorlperez/arquivio-*:${ARQUIVIO_VERSION}
# ou, sem imagem publicada / para buildar do código:
docker compose build && docker compose up -d
```

Ordem automática: Postgres → `migrate` (`alembic upgrade head`, one-shot) → API, worker e beat → frontend.
Confira: `docker compose ps` e `curl -fsS http://127.0.0.1:8000/meta/edition`
(`mode=self_host`, `auth_provider=local`, `billing_enabled=false`).

> **Imagens do GHCR:** o pacote nasce **privado** no GitHub. Na primeira publicação, o dono do repositório precisa abrir
> *Packages → arquivio-backend / arquivio-frontend → Package settings → Change visibility → Public*; senão
> `docker compose pull` pede login (`docker login ghcr.io`).

## 3. Acesso e TLS (obrigatório fora de localhost)

Em `ENVIRONMENT=production` os cookies de sessão são `Secure`, então o app precisa de HTTPS, e o login só funciona se o
tráfego passar por um proxy reverso que **sobrescreve** o `X-Real-IP` (o frontend assina esse IP para a API).
Por padrão API e frontend publicam só em `127.0.0.1`. Duas opções:

- **Proxy incluído (Caddy, TLS automático):** no `.env`, `SITE_ADDRESS=arquivio.example.com` e
  `PUBLIC_APP_URL=https://arquivio.example.com`; depois `docker compose --profile proxy up -d`. Portas 80/443 abertas. `SITE_ADDRESS` é obrigatório nesse profile
  (vazio => o proxy recusa subir com mensagem clara, para não servir o login em HTTP puro); sem o profile, ele é ignorado.
  `http://localhost` é só para teste em máquina local, não para servidor público.
- **Seu próprio proxy (nginx, Traefik...):** encaminhe para `127.0.0.1:${WEB_PORT}` e defina `X-Real-IP` com o IP do
  cliente, descartando o valor que vier da internet (`proxy_set_header X-Real-IP $remote_addr;`).

- **Atrás de um CDN/balanceador (Cloudflare etc.):** o `{remote_host}` do Caddy passa a ser o IP do CDN e todos os usuários
  dividem o mesmo limite de login. No `Caddyfile`, adicione o bloco global abaixo (no topo, antes do site) com as faixas
  **oficiais** do CDN e troque `X-Real-IP {remote_host}` por `X-Real-IP {client_ip}`:

  ```caddyfile
  {
  	servers {
  		trusted_proxies static <CIDRs-do-CDN>
  		trusted_proxies_strict
  	}
  }
  ```

  `trusted_proxies_strict` é obrigatório: sem ele o Caddy usa o IP mais à esquerda do `X-Forwarded-For`, que o cliente
  controla (o CDN apenas acrescenta o dele), e qualquer um forja o IP e escapa do limite de login. No modo estrito o Caddy
  percorre o cabeçalho da direita para a esquerda, pulando só IPs confiáveis. Não confie em faixas além das do CDN.

Sem esse proxy o login responde `503 Trusted ingress is unavailable`. Nunca publique o frontend direto na internet.

## 4. Criar o administrador (bootstrap)

1. Abra `PUBLIC_APP_URL` (pelo proxy/HTTPS, ver seção 3) e peça o cadastro com **exatamente** o
   `BOOTSTRAP_ADMIN_EMAIL`. Só esse e-mail entra sem convite.
2. Abra o link "Defina sua senha" que chega por e-mail (vale 15 min) e escolha a senha. Se o login pedir um código de
   6 dígitos, ele também chega por e-mail. Esse usuário vira o primeiro administrador.
3. Convide os demais usuários pelo app (convites também usam o SMTP).

## 5. Atualizar a versão

```bash
cd deploy/self-host
# ARQUIVIO_VERSION=1.2.3 no .env (ou latest)
docker compose pull && docker compose up -d   # o serviço migrate roda as migrações novas antes da API
```

Para voltar atrás, restaure o backup do banco e suba a versão anterior (migrações não têm rollback automático).

## 6. Backup do Postgres

```bash
docker compose exec -T postgres pg_dump -U arquivio -Fc arquivio > arquivio-$(date +%F).dump
# restaurar em um banco vazio:
docker compose exec -T postgres pg_restore -U arquivio -d arquivio --clean --if-exists < arquivio-AAAA-MM-DD.dump
```

Guarde também o `.env` (principalmente as chaves Fernet dos conectores: sem elas os tokens OAuth salvos ficam
ilegíveis) em local separado do dump. O volume `redis_data` é só fila; não precisa de backup.

## 7. OCR opcional (PDFs escaneados)

No `.env`: `OCR_ENGINE=docling_serve`. Depois `docker compose --profile ocr up -d --build`. O serviço `docling`
(build em `infra/docling`) reserva até 6 GiB de RAM.

## Escolher o provedor de LLM

O LLM que escreve as respostas é escolhido por `LLM_PROVIDER` no `.env`. O padrão é `openai`, sem mudança alguma de comportamento.

| `LLM_PROVIDER` | Chave exigida | Modelo de resposta (padrão) | Modelo do planejador (padrão) |
|---|---|---|---|
| `openai` | `OPENAI_API_KEY` (opcional, como hoje) | `gpt-5-mini` | `gpt-5-nano` |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5` | `claude-haiku-5-5` |
| `openrouter` | `OPENROUTER_API_KEY` | `openai/gpt-5-mini` | `openai/gpt-5-nano` |

- **Embeddings continuam na OpenAI.** A busca semântica e a indexação usam `OPENAI_API_KEY` e `text-embedding-3-small` em qualquer provedor; o modelo fica gravado em cada trecho e trocá-lo exige reindexar. Com `anthropic` ou `openrouter` e sem `OPENAI_API_KEY`, a API sobe, mas a busca semântica fica indisponível (aviso no log).
- **Chave do provedor escolhido.** A API se recusa a subir sem ela, com um erro que cita o nome da variável (nunca o valor). O worker e o MCP sobem sem chave de LLM.
- **Modelos.** `LLM_ANSWER_MODEL` e `LLM_PLANNER_MODEL` sobrescrevem os padrões do provedor; `AGENT_SYNTHESIS_MODEL`, `AGENT_PLANNER_MODEL` e `AGENT_FILE_SUMMARY_MODEL`, se definidos, têm precedência sobre eles. No `openai`, as chamadas fixas de resposta continuam em `gpt-5-mini`.
- **Modelos suportados.** Anthropic: Claude Sonnet 5.5 e Haiku 5.5 (usam saída estruturada nativa e o parâmetro `effort`; modelos mais antigos podem recusar). OpenRouter: modelos que aceitam `response_format` com `json_schema` estrito, como `openai/gpt-5-*`; o roteamento exige upstreams que honrem o parâmetro.
- **Qualidade.** Anthropic e OpenRouter são suportados, mas a qualidade das respostas foi medida (golden set) só com o padrão `openai`. Modelos fracos ou sem saída estruturada estrita pioram as respostas: quando o JSON vem inválido, o sistema cai no mesmo fallback de hoje (resposta vazia / busca por relevância).
- **`OPENAI_BASE_URL`** (padrão `https://api.openai.com`) aponta a OpenAI para um endpoint compatível (Azure, vLLM). A `OPENAI_API_KEY` é enviada a esse host: use só um host que você controla. `http://` só em rede interna (a chave vai sem TLS; a API avisa no boot). A variável vale para a API, o worker (indexação) e o MCP (embeddings) e é lida do ambiente (o compose já a repassa). Informe a base **sem `/v1`** (ex.: `https://<recurso>.openai.azure.com/openai`); no Azure, os deployments precisam se chamar como os modelos: `gpt-5-mini`, `gpt-5-nano` e `text-embedding-3-small`. As chaves da Anthropic e do OpenRouter vão apenas para `api.anthropic.com` e `openrouter.ai`.

## Mais

- [Conectores (Google Drive, OneDrive/SharePoint, Notion)](connectors.md)
- [Licença enterprise (`ee/`)](enterprise.md)
