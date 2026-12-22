.DEFAULT_GOAL := help
BACKEND := backend
UV := cd $(BACKEND) && uv run

.PHONY: help
help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

.PHONY: install
install: ## Install backend dependencies (Python 3.12 via uv)
	cd $(BACKEND) && uv sync --extra semantic

.PHONY: infra
infra: ## Start Postgres and Redis only
	docker compose up -d --wait postgres redis

.PHONY: up
up: ## Build and start the full stack (migrations run automatically)
	docker compose up -d --build --wait

.PHONY: down
down: ## Stop the stack (keeps data)
	docker compose down

.PHONY: migrate
migrate: ## Apply migrations to the local database
	$(UV) alembic upgrade head

.PHONY: dev
dev: ## Run the API locally with reload (needs `make infra`)
	$(UV) uvicorn app.main:create_app --factory --reload --port 8000 --no-proxy-headers

.PHONY: worker
worker: ## Run the background job worker locally (evaluation runs, maintenance)
	$(UV) python -m app.cli worker

.PHONY: create-admin
create-admin: ## Create a platform admin: make create-admin EMAIL=you@example.com
	$(UV) python -m app.cli create-admin --email $(EMAIL)

.PHONY: lint
lint: ## Ruff lint + format check
	$(UV) ruff check . && $(UV) ruff format --check .

.PHONY: fmt
fmt: ## Auto-format and fix lint
	$(UV) ruff format . && $(UV) ruff check --fix .

.PHONY: typecheck
typecheck: ## MyPy (strict)
	$(UV) mypy app

.PHONY: test
test: ## Run all tests (needs `make infra`)
	$(UV) pytest

.PHONY: test-unit
test-unit: ## Unit tests only (no Postgres/Redis needed)
	$(UV) pytest -m "not integration"

.PHONY: check
check: lint typecheck test fe-check ## Everything CI runs (backend and dashboard)

# --- dashboard (frontend/) -----------------------------------------------------------------

FRONTEND := frontend

.PHONY: fe-install
fe-install: ## Install dashboard dependencies (Node 22)
	cd $(FRONTEND) && npm ci

.PHONY: fe-dev
fe-dev: ## Run the dashboard dev server on :5173 (proxies the API on :8000)
	cd $(FRONTEND) && npm run dev

.PHONY: fe-check
fe-check: ## Dashboard type check, lint and tests
	cd $(FRONTEND) && npm run typecheck && npm run lint && npm test

.PHONY: fe-build
fe-build: ## Production build of the dashboard into frontend/dist
	cd $(FRONTEND) && npm run build

