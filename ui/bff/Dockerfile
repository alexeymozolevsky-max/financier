# Образ контейнера BFF-сервиса (FastAPI): мост между фронтендом и торговым движком.
# BFF service container image (FastAPI): the bridge between the frontend and the trading engine.
# תמונת קונטיינר של שירות ה-BFF (FastAPI): הגשר בין הפרונטאנד למנוע המסחר.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Create an unprivileged user (container hardening)
RUN addgroup --system bffgroup && adduser --system --group bffuser

COPY requirements.txt .
RUN pip install -r requirements.txt

# COPY --chown guarantees the files are owned by bffuser regardless of
# the prior state of /app, so no separate chown step is required.
COPY --chown=bffuser:bffgroup main.py .
COPY --chown=bffuser:bffgroup historical_importer.py .

USER bffuser

# Start Uvicorn (uvloop is not required here — the BFF performs no latency-critical computation)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]