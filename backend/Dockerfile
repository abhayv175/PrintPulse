# Use official Python 3.12 slim base image
FROM python:3.12-slim

# Set environment variables for clean container execution
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

# Set working directory
WORKDIR /app

# Install runtime system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    openssl \
    && rm -rf /var/lib/apt/lists/*

# Create non-root runtime user with deterministic UID/GID for bind-mount permissions
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --system --gid ${APP_GID} appuser && \
    useradd --system --uid ${APP_UID} --gid appuser --home-dir /app appuser

# Install Python dependencies
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY --chown=appuser:appuser . /app

# Ensure /app and /app/uploads are owned by appuser so SQLite initializes even without bind mounts
RUN mkdir -p /app/uploads && chown appuser:appuser /app && chown -R appuser:appuser /app/uploads

USER appuser

# Expose FastAPI port
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/health" || exit 1

# Run FastAPI using exec so Uvicorn receives SIGTERM directly for graceful shutdown.
# Uvicorn natively reads FORWARDED_ALLOW_IPS (defaults to 127.0.0.1).
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
