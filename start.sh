#!/usr/bin/env bash
set -euo pipefail

APP_NAME="twitter-parser"
COMPOSE_FILE="docker-compose.yml"
REBUILD=true

if [[ "${1:-}" == "--no-build" ]]; then
  REBUILD=false
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required but was not found."
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "docker compose is required but was not found."
  exit 1
fi

mkdir -p config data logs

EXISTING_CONTAINER_ID="$(docker ps -aq -f "name=^${APP_NAME}$" || true)"
if [[ -n "${EXISTING_CONTAINER_ID}" ]]; then
  echo "Stopping existing container ${APP_NAME}"
  docker rm -f "${APP_NAME}" >/dev/null
fi

echo "Stopping previous compose stack if present"
docker compose -f "${COMPOSE_FILE}" down --remove-orphans >/dev/null 2>&1 || true

echo "Starting ${APP_NAME}"
if [[ "${REBUILD}" == "true" ]]; then
  docker compose -f "${COMPOSE_FILE}" up -d --build
else
  docker compose -f "${COMPOSE_FILE}" up -d
fi

docker compose -f "${COMPOSE_FILE}" ps

