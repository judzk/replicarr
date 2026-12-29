# syntax=docker/dockerfile:1.7

# Base durcie configurable :
# - Par défaut : python:3.13-slim (build sans authentification pour tout le monde)
# - Option Docker Hardened Image (DHI) :
#     docker login dhi.io
#     docker build --build-arg PYTHON_BASE=dhi.io/python:3.13 -f deploy/Dockerfile .
#   (voir aussi le workflow .github/workflows/ci.yml)
ARG PYTHON_BASE=python:3.13-slim

FROM python:3.15-slim AS prep
WORKDIR /app
COPY pyproject.toml ./
COPY replicarr/ ./replicarr/
COPY config/ ./config/
COPY examples/ ./examples/
RUN mkdir -p /app/data && chown -R 65532:65532 /app

FROM ${PYTHON_BASE} AS runtime

LABEL org.opencontainers.image.title="Replicarr" \
      org.opencontainers.image.description="Self-hosted Jellyfin streaming tagger & Radarr/Sonarr duplicate tracker (TMDB / JustWatch)." \
      org.opencontainers.image.source="https://github.com/judzk/replicarr" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY --from=prep --chown=65532:65532 /app /app

# Supprime pip/setuptools/wheel inutiles au runtime (0 dépendance externe, élimine les CVE vendored par pip)
# Forme exec python3 sans shell : compatible python:3.13-slim et images durcies sans pip (DHI/distroless).
# hadolint ignore=SC1088
RUN ["python3", "-c", "import glob, os, shutil\nfor p in glob.glob('/usr/local/lib/python*/site-packages/pip*') + glob.glob('/usr/local/lib/python*/site-packages/setuptools*') + glob.glob('/usr/local/lib/python*/site-packages/wheel*') + glob.glob('/usr/local/bin/pip*'):\n    shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else (os.remove(p) if os.path.exists(p) else None)\n"]

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    REPLICARR_HOST=0.0.0.0 \
    REPLICARR_PORT=8787 \
    REPLICARR_DATA_DIR=/app/data \
    REPLICARR_LOG_FILE=/app/data/replicarr.log

EXPOSE 8787

# Utilisateur non-root (UID/GID standard DHI & distroless)
USER 65532:65532

# Forme exec sans shell (compatible python:3.13-slim, DHI et distroless)
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python3", "-c", "import os, urllib.request; port=os.environ.get('REPLICARR_PORT','8787'); bp=os.environ.get('REPLICARR_BASE_PATH', os.environ.get('URL_BASE','')).strip('/'); url=f'http://127.0.0.1:{port}'+(f'/{bp}' if bp else '')+'/api/status'; urllib.request.urlopen(url, timeout=4).read()"]

ENTRYPOINT ["python3", "-m", "replicarr"]
CMD ["web", "--host", "0.0.0.0", "--port", "8787"]
