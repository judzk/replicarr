FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml ./
COPY streaming_tagger/ ./streaming_tagger/
COPY config/ ./config/
COPY examples/ ./examples/

RUN mkdir -p /app/data

# Simulation par défaut : passer "sync --apply" explicitement après validation.
ENTRYPOINT ["python3", "-m", "streaming_tagger"]
CMD ["sync"]
