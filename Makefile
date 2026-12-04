.PHONY: install sync lock dev lint format test clean build help

# Default target
help:
	@echo "LRD Development Commands"
	@echo ""
	@echo "Setup:"
	@echo "  make sync        Install exactly what uv.lock pins (preferred)"
	@echo "  make lock        Re-resolve uv.lock after changing dependencies"
	@echo "  make install     Install production dependencies (pip)"
	@echo "  make dev         Install development dependencies (pip)"
	@echo ""
	@echo "Code Quality:"
	@echo "  make lint        Run all linters"
	@echo "  make format      Format code with black and isort"
	@echo "  make typecheck   Run mypy type checking"
	@echo ""
	@echo "Testing:"
	@echo "  make test        Run tests with coverage"
	@echo "  make test-fast   Run tests without coverage"
	@echo ""
	@echo "Build:"
	@echo "  make build       Build distribution packages"
	@echo "  make clean       Remove build artifacts"

# Installation
# uv.lock pins the whole graph, so two machines and CI install the same
# versions. `make install` stays for anyone without uv — it resolves fresh,
# which is what a lockfile exists to stop.
sync:
	uv sync --all-extras

lock:
	uv lock

install:
	pip install -e .

dev:
	pip install -e ".[dev]"
	pre-commit install

# Linting
lint: lint-ruff lint-flake8

lint-ruff:
	ruff check lrd/

lint-flake8:
	flake8 --max-line-length 250 --extend-ignore E203 lrd/ --exclude tests/assets

# Formatting
format:
	isort --profile black lrd/ tests/
	black lrd/ tests/
	ruff check --fix lrd/

# Type checking
typecheck:
	# By package name, not by path: `mypy lrd/` walks up looking for a package
	# root, so an unrelated __init__.py in a parent directory pulls that whole
	# tree into the check and fails with "source file found twice".
	mypy -p lrd

# Upgrade Python syntax
upgrade:
	pyupgrade --py312-plus lrd/**/*.py

# Testing
test:
	pytest --cov=lrd --cov-report=term-missing --cov-report=html

test-fast:
	pytest -x -q

# Build
build: clean
	python -m build

clean:
	rm -rf build/
	rm -rf dist/
	rm -rf *.egg-info/
	rm -rf .pytest_cache/
	rm -rf .mypy_cache/
	rm -rf .ruff_cache/
	rm -rf htmlcov/
	rm -rf .coverage
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

# Run LRD
run:
	python -m lrd $(GOAL)

# Development server/watch
watch:
	@echo "Watching for changes..."
	watchmedo shell-command \
		--patterns="*.py" \
		--recursive \
		--command='make lint' \
		lrd/
