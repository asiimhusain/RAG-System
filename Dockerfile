# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    DATA_DIR=/app/data \
    APP_PRODUCTION=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

ARG INSTALL_LOCAL_EMBEDDINGS=false
COPY requirements.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    if [ "$INSTALL_LOCAL_EMBEDDINGS" = "true" ]; then \
        python -m pip install -r requirements.txt 'sentence-transformers>=5,<6'; \
    else \
        python -m pip install -r requirements.txt; \
    fi

RUN useradd --system --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data \
    && chown app:app /app/data

COPY --chown=app:app app ./app
COPY --chown=app:app frontend ./frontend

RUN test -s /app/frontend/css/tailwind.generated.css \
    && test -s /app/frontend/vendor/lucide.js \
    && test -s /app/frontend/vendor/inter/inter.css

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers --forwarded-allow-ips='*'"]
