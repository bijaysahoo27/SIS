# Linux, macOS, and WSL shortcuts. Requires a running Docker engine with Compose.
#   make setup      create .env from the template (then put your Gemini key in it)
#   make up         build and start everything (web 8080, API 8000, Flower 5555)
#   make demo-data  generate demo papers + matching master data   (N=10 shipments by default)
#   make demo-fixed copy the exact demo papers from demo-data/ (same bytes as the course) and load master data
#   make monitoring add Prometheus and Grafana
#   make test       run the tests with the scripted model
#   make eval       score the latest batch against the generator's ground truth
#   make logs       follow the reader and agent worker logs
#   make down       stop;  make reset  stop and delete Compose volumes
N ?= 10
DATA_DIR ?= $(CURDIR)/data
COMPOSE = docker compose
HOST_USER = $(shell id -u):$(shell id -g)

.PHONY: setup up monitoring demo-data demo-fixed test eval down reset logs
setup: .env
	@echo "Configure your model provider in .env before processing documents."

.env:
	cp .env.example .env

up monitoring demo-data demo-fixed test eval down reset logs: | .env

up:
	$(COMPOSE) up --build -d
	@echo "Web http://localhost:8080   API http://localhost:8000/docs   Flower http://localhost:5555"

monitoring:
	$(COMPOSE) --profile monitoring up -d prometheus grafana
	@echo "Grafana http://localhost:3000"

demo-data:
	mkdir -p "$(DATA_DIR)"
	$(COMPOSE) run --rm --no-deps --build --user "$(HOST_USER)" -v "$(DATA_DIR):/workspace-data" api \
	  python -m datagen.generate --shipments "$(N)" --ensure-each-problem --out /workspace-data/generated
	$(COMPOSE) run --rm -v "$(DATA_DIR):/workspace-data:ro" api python -m app.db.seed /workspace-data/generated/master.json
	@echo "Upload the files in $(DATA_DIR)/generated/files from the web screen."

test:
	$(COMPOSE) up --wait postgres redis
	$(COMPOSE) run --rm --no-deps --build -v "$(CURDIR)/tests:/app/tests:ro" \
	  -v "$(CURDIR)/pyproject.toml:/app/pyproject.toml:ro" -v "$(CURDIR)/requirements-dev.txt:/app/requirements-dev.txt:ro" \
	  -e TEST_DATABASE_URL=postgresql+psycopg://crossexam:crossexam@postgres:5432/crossexam_test \
	  -e REDIS_URL=redis://redis:6379/15 -e TEST_DATA_DIR=/app/data/test_generated api \
	  sh -ec "python -m pip install -q -r requirements-dev.txt; python -m ruff check --no-cache .; python -m pytest -q -p no:cacheprovider"

eval:
	@test -f "$(DATA_DIR)/generated/ground_truth.json" || { echo "Run make demo-data or make demo-fixed, then upload its files before evaluating." >&2; exit 1; }
	$(COMPOSE) up --wait postgres
	$(COMPOSE) run --rm --no-deps --build --user "$(HOST_USER)" -v "$(DATA_DIR):/workspace-data" api \
	  python -m eval.run_eval --truth /workspace-data/generated/ground_truth.json --out /workspace-data/eval_report.md

logs:
	$(COMPOSE) logs -f --tail=50 worker-agent worker-reader

down:
	$(COMPOSE) --profile monitoring down

demo-fixed:
	mkdir -p "$(DATA_DIR)/generated"
	cp -R demo-data/files demo-data/ground_truth.json demo-data/master.json "$(DATA_DIR)/generated/"
	$(COMPOSE) run --rm --build -v "$(DATA_DIR):/workspace-data:ro" api python -m app.db.seed /workspace-data/generated/master.json
	@echo "Upload the files in $(DATA_DIR)/generated/files from the web screen."

reset:
	$(COMPOSE) --profile monitoring down -v
