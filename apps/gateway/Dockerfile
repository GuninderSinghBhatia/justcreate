# JustCreate gateway. Build from apps/gateway:  docker build -t justcreate-gateway .
# Needs HF_BASE_URL, HF_API_KEY, HF_MODEL (see .env.example). Keep /data on a persistent volume
# (users, tokens, usage). Run ONE instance: limits are in memory and SQLite wants one writer.
# Serve it behind HTTPS (the platform's TLS or a reverse proxy) and set GATEWAY_TRUST_PROXY=1 there.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-install-project

COPY gateway ./gateway
RUN useradd -m -u 1000 user && mkdir /data && chown user /data
USER user

ENV HOST=0.0.0.0 PORT=8200 GATEWAY_DB_PATH=/data/gateway.db
VOLUME /data
EXPOSE 8200
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')"
CMD ["python", "-m", "gateway", "serve"]
