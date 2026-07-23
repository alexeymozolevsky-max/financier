# Образ контейнера торгового движка: Python 3.12, uvloop, запуск от non-root пользователя.
# Trading engine container image: Python 3.12, uvloop, runs as a non-root user.
# תמונת קונטיינר של מנוע המסחר: Python 3.12, uvloop, מופעל תחת משתמש שאינו root.
FROM python:3.12-slim

# Python runtime environment configuration
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# System build dependencies for compiling C extensions (uvloop, asyncpg)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Create a system group and a non-root user (container hardening)
RUN addgroup --system quantgroup && adduser --system --group quantuser

# Create the working directory and hand ownership to the application user
WORKDIR /app
RUN chown -R quantuser:quantgroup /app

# Copy the dependency manifest
COPY requirements.txt /app/

# Install dependencies from requirements.txt with an explicitly pinned uvloop
RUN pip install -r requirements.txt uvloop==0.19.0

# Copy the application source code
COPY --chown=quantuser:quantgroup ./app /app/app

# Switch to the non-root user
USER quantuser

# Start the application via Uvicorn with uvloop enforced as the event loop
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--loop", "uvloop", "--workers", "1"]