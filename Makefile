# Gleitzeit - common tasks
#
# Native:  make serve / make test
# Docker:  make up / make logs / make down

COMPOSE = docker compose -f docker/docker-compose.yml

.PHONY: help serve test up down restart logs ps build clean

help:
	@echo "Native"
	@echo "  make serve    - run gleitzeit serve on 127.0.0.1 (Ctrl+C to stop)"
	@echo "  make test     - run the test suite"
	@echo ""
	@echo "Docker (docker/docker-compose.yml: Redis + one gleitzeit container)"
	@echo "  make up       - build and start in the background"
	@echo "  make logs     - follow logs"
	@echo "  make ps       - show containers"
	@echo "  make restart  - restart the gleitzeit container"
	@echo "  make down     - stop and remove containers (Redis data is kept)"
	@echo "  make clean    - stop and also delete the Redis data volume"
	@echo ""
	@echo "API: http://127.0.0.1:8000   UI: http://127.0.0.1:8004"

serve:
	uv run gleitzeit serve --api-host 127.0.0.1 --ui-host 127.0.0.1

test:
	uv run pytest

build:
	$(COMPOSE) build

docker/.env:  ## random credentials for the archive (RustFS), created once
	@umask 077; printf 'GLEITZEIT_S3_ACCESS_KEY=%s\nGLEITZEIT_S3_SECRET_KEY=%s\n' \
		"$$(openssl rand -hex 12)" "$$(openssl rand -hex 24)" > docker/.env
	@echo "Created docker/.env (archive credentials)"

up: docker/.env
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart gleitzeit

logs:
	$(COMPOSE) logs -f gleitzeit

ps:
	$(COMPOSE) ps

clean:
	$(COMPOSE) down -v
