FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates fonts-dejavu-core && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md /app/
COPY src /app/src
COPY benchmarks /app/benchmarks

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 nycti \
    && install -d -m 700 -o nycti -g nycti /data

USER nycti
WORKDIR /data

CMD ["python", "-P", "-m", "nycti.main"]
