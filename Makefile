.PHONY: bootstrap format lint typecheck test verify run demo

UV ?= uv

bootstrap:
	$(UV) sync --all-extras
	$(UV) run alembic upgrade head

format:
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

lint:
	$(UV) run ruff format --check .
	$(UV) run ruff check .

typecheck:
	$(UV) run mypy --strict src/eah

test:
	$(UV) run pytest --cov=src/eah --cov-report=term-missing --cov-fail-under=85

verify: lint typecheck test
	$(UV) run eah capabilities validate
	$(UV) run eah doctor
	$(UV) run eah demo
	$(UV) run eah audit verify

run:
	$(UV) run eah serve

demo:
	$(UV) run eah demo
