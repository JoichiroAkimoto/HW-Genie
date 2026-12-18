.PHONY: sync test test-cov lint format docker-build smoke-container clean clean-logs

test:
	uv run --locked pytest src/python/tests/ .github/scripts/tests/ -n auto --dist load

test-cov:
	uv run --locked pytest src/python/tests/ .github/scripts/tests/ --cov=hw_genie --cov-report=term-missing --cov-report=xml -n auto --dist load

lint:
	uv run --locked ruff check .

format:
	uv run --locked ruff format .

# 依存関係の同期（pyproject.toml / uv.lock 更新後・クローン直後に 1 回実行）
sync:
	uv sync --locked

IMAGE ?= hw-genie
RUNTIME ?= docker

docker-build:
	$(RUNTIME) build -t $(IMAGE) .

smoke-container:
	./scripts/container-smoke.sh $(RUNTIME) $(IMAGE)

clean:
	rm -rf .ruff_cache/ .pytest_cache/
	find . -not -path './.venv/*' -not -path './node_modules/*' -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

clean-logs:
	rm -rf data/logs/
