FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /uvx /bin/

WORKDIR /app
# Extras do pyproject instalados na imagem. Padrão "cloud" (workos + stripe) = imagem de produção
# (Railway builda sem build args). Self-host/núcleo: --build-arg EXTRAS=
ARG EXTRAS=cloud
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# Camada de dependências: só muda quando pyproject.toml/uv.lock mudam.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project ${EXTRAS:+--extra $EXTRAS}

COPY app ./app
COPY ee ./ee
COPY alembic ./alembic
COPY alembic.ini ./
RUN uv sync --frozen --no-dev --no-editable ${EXTRAS:+--extra $EXTRAS}

# Travas de build: dependência faltando falha aqui, não em runtime. O transporte Redis do kombu
# vale para qualquer EXTRAS (api, worker e beat); imagem cloud sem os SDKs também falha aqui.
RUN python -c "import kombu.transport.redis"
RUN if [ "$EXTRAS" = "cloud" ]; then python -c "import workos, stripe"; fi

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
