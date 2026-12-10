# Container for the hosted demo on Google Cloud Run: one process serves the landing page, the Marico console, the
# retailer phone app, the live-call WebSockets (voice audio over WebSocket), the console API and the mock OMS.
#
# Decision: python:3.14-slim, the minor version the project is pinned and tested on (3.14.4), so wheels match.
# Decision: no secrets in the image: keys arrive at runtime from Secret Manager (scripts/deploy_gcp.sh), and the
#   build context is an allowlist (.dockerignore; deploys upload a staged copy), so .env never enters it.
# Decision: SQLite in /tmp (Cloud Run's writable in-memory filesystem), re-seeded from the synthetic workbook at start,
#   over Cloud SQL for the demo; a production deployment swaps the repository for Cloud SQL (docs/operations/DEPLOYMENT.md).
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src \
    TELECALLER_DB_PATH=/tmp/telecaller.db \
    TELECALLER_OUTPUTS=/tmp/outputs \
    PORT=8080

# libgomp1: OpenMP runtime used by onnxruntime (the local Silero VAD that times turns).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY pyproject.toml ./
COPY config ./config
COPY data ./data
COPY src ./src

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 appuser && chown -R appuser /app
USER appuser

EXPOSE 8080
# --proxy-headers: Cloud Run terminates TLS, so the app reads X-Forwarded-Proto to mark cookies Secure.
# --timeout-keep-alive 75: keeps idle HTTP connections slightly longer than the front-end proxy.
CMD ["sh", "-c", "exec uvicorn telecaller.web.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 75"]
