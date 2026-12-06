# syntax=docker/dockerfile:1
# Imagens base com versão exata (D-53): o build de uma tag é reproduzível. O Dependabot (docker,
# mensal) propõe as atualizações; o upgrade de segurança do Debian roda a cada release (veja
# APT_REFRESH abaixo).
# Cada imagem fica escrita numa linha FROM: o Dependabot não lê ARG nem imagem em COPY (D-56).
FROM ghcr.io/astral-sh/uv:0.11.33 AS uv

FROM python:3.13.18-slim-trixie AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
# A secret "extra_ca" é opcional: só para builds atrás de proxy TLS corporativo.
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export SSL_CERT_FILE=/run/secrets/extra_ca; fi; \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export SSL_CERT_FILE=/run/secrets/extra_ca; fi; \
    uv sync --frozen --no-dev --no-editable

FROM python:3.13.18-slim-trixie
ARG VERSION=dev
LABEL org.opencontainers.image.title="mensageiro" \
      org.opencontainers.image.description="Fila persistente de webhooks com sobrescrita por chave" \
      org.opencontainers.image.source="https://github.com/nailtongomes/mensageiro" \
      org.opencontainers.image.version="${VERSION}"
# Correções de segurança do Debian já publicadas, e sem pip/ensurepip no runtime: a aplicação
# roda do venv, e o pip do sistema (com urllib3/msgpack embutidos) só aumentaria a superfície.
# Com a imagem base igual, o cache (GHA) reaproveitaria esta camada e o upgrade nunca rodaria de
# novo. APT_REFRESH muda o comando e força o upgrade: o release passa o id da execução (sempre
# refaz) e o CI, a data (refaz uma vez por dia). Uma falha do apt derruba o build.
ARG APT_REFRESH=manual
RUN echo "apt-get upgrade: ${APT_REFRESH}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && { python -m pip uninstall -y pip setuptools wheel 2>/dev/null || true; } \
    && rm -rf /usr/local/lib/python3*/ensurepip /usr/local/bin/pip* \
    && useradd --uid 10001 --create-home app && mkdir -p /data && chown app:app /data
COPY --from=build /app/.venv /app/.venv
# MALLOC_ARENA_MAX=2 (D-71): o glibc cria uma arena de memória por thread (até 8 × núcleos), e o
# processo tem ~40 threads (pool das rotas, escritores da ingestão, worker, DNS, spool). Cada
# arena guarda a sua sobra sem devolver ao sistema: o RSS sobe sem vazamento de verdade.
ENV MALLOC_ARENA_MAX=2
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    MENSAGEIRO_DATA_DIR=/data \
    MENSAGEIRO_DATABASE_URL=sqlite:////data/mensageiro.db
USER app
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8080
# Em modo "worker" não há HTTP: desative o healthcheck no compose (healthcheck: disable: true).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('MENSAGEIRO_PORT','8080')}/health\", timeout=4)"]
ENTRYPOINT ["mensageiro"]
CMD ["serve"]
