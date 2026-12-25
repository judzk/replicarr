FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml ./
COPY replicarr/ ./replicarr/
COPY config/ ./config/
COPY examples/ ./examples/

RUN mkdir -p /app/data

EXPOSE 8787

# Démarre l'interface web (le cron interne reste désactivé par défaut).
ENTRYPOINT ["python3", "-m", "replicarr"]
CMD ["web", "--host", "0.0.0.0", "--port", "8787"]
