FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_CONFIG_PATH=/app/config/config.yaml \
    APP_ENV_PATH=/app/.env

WORKDIR /app

RUN adduser --disabled-password --gecos "" appuser

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY config /app/config
COPY data /app/data

RUN mkdir -p /app/logs && chown -R appuser:appuser /app

USER appuser

CMD ["python", "-m", "app.main"]

