PYTHON ?= python3
VENV   ?= .venv
BIN    := $(VENV)/bin

.PHONY: install lint typecheck test check run sim up down logs clean

install:
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -e ".[dev]"

lint:
	$(BIN)/ruff check src tests benchmarks
	$(BIN)/ruff format --check src tests benchmarks

typecheck:
	$(BIN)/mypy

test:
	$(BIN)/pytest

check: lint typecheck test

run:
	FRE_FRONTEND_DIR=frontend $(BIN)/uvicorn engine.api.main:app --reload --port 8000

sim:
	$(BIN)/freight-sim --scenario $(or $(SCENARIO),dxb-airspace-closure)

up:
	docker compose up --build -d

down:
	docker compose down

logs:
	docker compose logs -f api

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache build dist *.egg-info
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
