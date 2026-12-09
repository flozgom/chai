# Thin aliases over uv; every target is a one-liner you can run directly.
.PHONY: sync up down test test-unit test-integration test-matrix lint format typecheck check quickstart example build clean

sync:
	uv sync

up:
	docker compose up -d --wait

down:
	docker compose down -v

test:
	uv run pytest

test-unit:
	uv run pytest -m "not integration"

test-integration:
	uv run pytest -m integration

# Every supported Python, each in a throwaway env (uv downloads interpreters as needed).
test-matrix:
	for v in 3.10 3.11 3.12 3.13; do uv run --isolated --python $$v pytest -q -m "not integration" || exit 1; done

lint:
	uv run ruff check src tests examples
	uv run ruff format --check src tests examples

format:
	uv run ruff format src tests examples
	uv run ruff check --fix src tests examples

typecheck:
	uv run mypy

check: lint typecheck test

quickstart:
	uv run python examples/quickstart.py

example:
	uv run python examples/end_to_end.py

build:
	uv build

clean:
	rm -rf .venv dist .pytest_cache .mypy_cache .ruff_cache
