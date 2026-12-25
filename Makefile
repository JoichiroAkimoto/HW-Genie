.DEFAULT_GOAL := test
.PHONY: sync setup doctor verify verify-fast test test-cov lint format docker-build smoke-container clean

# CI と同じ検証（ruff / mypy / version sync / CLI drift / pytest）を一括実行
verify:
	uv sync --locked --group ci
	uv run --locked --group ci ruff check .
	uv run --locked --group ci mypy
	uv run --isolated --python 3.15.3 --locked python .github/scripts/check_version_sync.py
	uv run --isolated --python 3.15.3 --locked python .github/scripts/generate_cli_reference.py --check
	uv run --locked --group ci pytest src/python/tests/ .github/scripts/tests/ -n auto --dist load

# 内側ループ用の軽量検証（ruff / mypy、PYTEST_TARGETS 指定時は絞った pytest も実行）。最終確認は make verify
verify-fast:
	uv run --locked --group ci ruff check .
	uv run --locked --group ci mypy
	@if [ -n "$(PYTEST_TARGETS)" ]; then uv run --locked --group ci pytest $(PYTEST_TARGETS) -q; fi

# 開発環境の状態確認（uv が未導入でも起動できる。プロジェクトの .venv があればその Python、なければ python3 で実行し、uv と Python 3.15.3 の有無は内部で確認する）
doctor:
	@if [ -x .venv/bin/python ]; then .venv/bin/python scripts/dev_doctor.py; else python3 scripts/dev_doctor.py; fi

test:
	uv run --locked --group ci pytest src/python/tests/ .github/scripts/tests/ -n auto --dist load

test-cov:
	uv run --locked --group ci pytest src/python/tests/ .github/scripts/tests/ --cov=hw_genie --cov-report=term-missing --cov-report=xml -n auto --dist load

lint:
	uv run --locked --group ci ruff check .

format:
	uv run --locked --group ci ruff format .

# 実行依存と dev グループのみを同期（pyproject.toml / uv.lock 更新後）。クローン直後の完全な開発環境同期は make setup または make verify
sync:
	uv sync --locked

# CI 依存グループまで含めた開発環境の同期
setup:
	uv sync --locked --group ci

IMAGE ?= hw-genie
RUNTIME ?= docker

docker-build:
	$(RUNTIME) build -t $(IMAGE) .

smoke-container:
	./scripts/container-smoke.sh $(RUNTIME) $(IMAGE)

clean:
	rm -rf .ruff_cache/ .pytest_cache/
	find . -not -path './.venv/*' -not -path './node_modules/*' -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
