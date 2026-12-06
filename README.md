# Arquivio

An AI-powered document intelligence platform for organizations. It connects document sources, ingests and indexes files, and provides a secure company library for search, retrieval, and AI-assisted questions.

## Highlights

- Connect Google Drive, OneDrive, Notion, and SharePoint scopes and control synchronized content
- Extract located text from PDF, DOCX and Markdown; enable TXT, CSV, XLSX, PPTX and Google Sheets/Slides via a guarded rollout
- Search company knowledge with text and semantic retrieval
- Ask AI-assisted questions grounded in the indexed document library
- Manage organizations, workspaces, invitations, and platform staff access
- Track usage and expose health checks for operational visibility

## Architecture

| Area | Technology |
| --- | --- |
| Frontend | React 19, Next.js/Vinext, TypeScript, Tailwind CSS |
| API | Python 3.12, FastAPI, SQLAlchemy, Alembic |
| Background processing | Celery and Redis |
| Database | PostgreSQL 16 |
| Integrations | Google Drive, OneDrive, Notion, SharePoint, OpenAI, WorkOS, Resend |

The project is organized as a modular monolith:

```text
.
├── backend/        # FastAPI API, domain modules, migrations, and tests
├── frontend/       # Web application
├── specs/          # Product specification, ADRs, and work items
├── docker-compose.yml
└── .env.example
```

## Quick start with Docker

### Prerequisites

- Docker Desktop with Docker Compose

### Run locally

```bash
cp .env.example .env
docker compose up --build -d
```

The root `docker-compose.yml` contains the entire local stack: PostgreSQL, Redis, database migrations, the API, Celery worker, and frontend. API, worker, and migrations reuse `arquivio-backend:local`; the frontend uses `arquivio-frontend:local`, built from the current source. PostgreSQL and Redis keep their official images. No separate compose files or image builds are needed.

Run the same command after changing the source to rebuild the application images. The local frontend runs the development server from its image; source changes require rebuilding because the compose does not mount the source directory.

Check startup with `docker compose ps -a` and follow logs with `docker compose logs -f api worker frontend`. Migrations must finish successfully before the API and worker start; PostgreSQL, Redis, and the API have health checks.

- Web app: http://localhost:3000
- API: http://localhost:8000
- Interactive API documentation: http://localhost:8000/docs
- Health check: http://localhost:8000/health/live

Stop without removing containers or their existing database volume:

```bash
docker compose stop
```

Resume with `docker compose start`. The local database is stored in the named `postgres_data` volume. `docker compose down` removes containers but keeps that volume; use `docker compose down --volumes` only when you intentionally want to reset local data.

The repository is currently streamlined for local Docker development. Production deployment targets Railway only; see `docs/deployment/railway-production.md`.

## Configuration

Copy `.env.example` to `.env` and add credentials only for the integrations you intend to use. The local stack starts without optional integration credentials.

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Enables AI-assisted questions and semantic capabilities |
| `AGENT_TOOLS_ENABLED` | Enables the bounded document-agent tool loop. The local Docker Compose stack defaults this to `true`; set it to `false` explicitly to use the legacy cited-question path. The application default remains `false` outside Compose. |
| `AGENT_MAX_TOOL_RESULT_BYTES` / `AGENT_MAX_SECONDS` | Bounds the agent: defaults are 48 KB of serialized catalog results and 25 seconds for the whole request |
| `AGENT_INTENT_TIMEOUT_SECONDS` | Default `8`. Time the intent classifier may take; past it (or on invalid output) the request is answered by a cited relevance search over the attached scope. The agent flow is described in [docs/agent-flow.md](docs/agent-flow.md); measure it with `python -m app.knowledge.intent_eval` (classifier only, needs `OPENAI_API_KEY`) and `python -m app.knowledge.agent_eval` (end to end, needs the database) |
| `AGENT_PLANNER_MODEL` / `AGENT_SYNTHESIS_MODEL` | Classifier and synthesis models; defaults `gpt-5-nano` and `gpt-5-mini` |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | Enables Google Drive connection and sync |
| `GOOGLE_TOKEN_ENCRYPTION_KEY` | Encrypts stored Google OAuth tokens |
| `MICROSOFT_OAUTH_CLIENT_ID` / `MICROSOFT_OAUTH_CLIENT_SECRET` | Enables delegated OneDrive connection for personal and Microsoft 365 work/school accounts; the Entra app registration must support both |
| `MICROSOFT_OAUTH_REDIRECT_URI` | Must match the Microsoft Entra app registration callback `/data-sources/onedrive/oauth/callback` |
| `MICROSOFT_SHAREPOINT_REDIRECT_URI` | Must match the Entra app callback `/data-sources/sharepoint/oauth/callback` (SharePoint uses the same client, `organizations` authority, work/school accounts only) |
| `MICROSOFT_TOKEN_ENCRYPTION_KEY` | Encrypts OneDrive and SharePoint OAuth tokens and Graph delta cursors |
| `SHAREPOINT_DOWNLOAD_WORKERS` / `SHAREPOINT_MAX_FILE_BYTES` / `SHAREPOINT_CATALOG_MAX_SITES` | Optional SharePoint limits (defaults 2, 52428800, 200) |
| `WORKOS_API_KEY` / `WORKOS_CLIENT_ID` | Enables authentication and organization identity |
| `RESEND_API_KEY` / `INVITATION_FROM_EMAIL` | Enables email invitations |
| `PUBLIC_APP_URL` | Public URL allowed by the API CORS policy |
| `MAX_OOXML_BYTES` | Largest XLSX/PPTX read by the Worker (default 41943040 = 40 MiB; other files use `MAX_FILE_BYTES`). TXT/CSV/XLSX/PPTX and Sheets/Slides are always indexed. Formats and caps: [integration roadmap](docs/integrations-roadmap.md#formatos-indexáveis) |
| `ACTIVE_DOCUMENT_LIMIT` | Maximum active indexed documents per organization; default `3000` (single source: `Settings.active_document_limit`; usage panel and ingestion both read it) |
| `MONTHLY_LIMIT_PROCESSED_BYTES` / `MONTHLY_LIMIT_EMBEDDING_TOKENS` / `MONTHLY_LIMIT_QUESTIONS` / `MONTHLY_LIMIT_OCR_PAGES` | Per-organization monthly caps; defaults `12000000000`, `10000000`, `1000`, `2000` |

Never commit `.env` files or credentials. The repository includes `.env.example` as a safe template.

## Local development

### Backend

Requirements: [uv](https://docs.astral.sh/uv/) (CI and Docker use 0.12.19), Python 3.12 and a running PostgreSQL/Redis instance.

```bash
cd backend
uv sync --extra dev --extra cloud --python 3.12   # creates .venv from uv.lock; without --extra cloud only self_host/local work
source .venv/bin/activate
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

In another terminal, start the worker:

```bash
cd backend
source .venv/bin/activate
celery -A app.ingestion.tasks worker --loglevel=INFO
```

Run backend checks:

```bash
cd backend
pytest
ruff check .
```

#### Updating backend dependencies

Dependencies are locked in `backend/uv.lock`; CI and the Docker image install from it with `--frozen`.
After changing `backend/pyproject.toml`, or to pick up newer versions:

```bash
cd backend
uv lock --python 3.12                        # re-resolve after editing pyproject.toml
uv lock --upgrade-package <pkg> --python 3.12  # bump a single package
```

Commit the updated `uv.lock`. CI runs `uv lock --check` and fails when `pyproject.toml` and the lock diverge.

### Frontend

Requirements: Node.js 22.13 or later.

```bash
cd frontend
npm ci
npm run dev
```

Run frontend checks:

```bash
cd frontend
npm run lint
npm run build
```

## Self-host

Run the open-core edition on your own server with `docker compose` (local login, no billing). Images are published to
`ghcr.io/vitorlperez/arquivio-backend` and `arquivio-frontend` on each `v*` release.

```bash
cd deploy/self-host
cp .env.example .env   # fill in the secrets (see the guide); required ones are empty on purpose
# Login only works through a reverse proxy: use the bundled one (set SITE_ADDRESS; http://localhost for a local test)
docker compose --profile proxy up -d
```

See [docs/self-host/](docs/self-host/README.md) for installation, TLS, backups and [connectors](docs/self-host/connectors.md).

## Documentation

- [Product specification](specs/001-mvp-document-intelligence.md)
- [Architecture decision records](specs/adr/)
- [Feature work items](specs/work-items/)

## Contributing

1. Create a branch from `main`.
2. Keep changes focused and include relevant tests.
3. Run the checks for the component you changed.
4. Open a pull request describing the problem, solution, and verification.
