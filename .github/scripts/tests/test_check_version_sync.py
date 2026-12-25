"""check_version_sync.py のテスト。"""

import importlib.util
import os
import re
import sys
import tomllib

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import check_version_sync  # noqa: E402
import generate_cli_reference  # noqa: E402
from check_version_sync import check_versions, read_version  # noqa: E402


def _write_pyproject(path, version):
    section = f'[project]\nname = "x"\nversion = "{version}"\n' if version else '[project]\nname = "x"\n'
    path.write_text(section, encoding="utf-8")
    return path


def test_read_version_returns_project_version(tmp_path):
    path = _write_pyproject(tmp_path / "pyproject.toml", "1.2.3")
    assert read_version(path) == "1.2.3"


def test_read_version_missing_raises(tmp_path):
    path = _write_pyproject(tmp_path / "pyproject.toml", None)
    with pytest.raises(ValueError, match="version がありません"):
        read_version(path)


def test_check_versions_returns_both(tmp_path):
    root = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0")
    workspace = _write_pyproject(tmp_path / "ws.toml", "0.2.0")
    assert check_versions(root, workspace) == ("0.1.0", "0.2.0")


def test_read_version_rejects_nonstring(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "x"\nversion = 1.0\n', encoding="utf-8")
    with pytest.raises(ValueError, match="version が不正です"):
        read_version(path)


@pytest.mark.parametrize("raw", ['version = ""', 'version = "   "'])
def test_read_version_rejects_empty_or_blank(tmp_path, raw):
    path = tmp_path / "pyproject.toml"
    path.write_text(f'[project]\nname = "x"\n{raw}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="version が不正です"):
        read_version(path)


def test_read_version_missing_project_table_raises(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[tool.x]\nname = "x"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="テーブルがありません"):
        read_version(path)


def test_read_version_invalid_toml_raises(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text("[project\n", encoding="utf-8")
    with pytest.raises(ValueError):
        read_version(path)


def test_main_detects_mismatch(tmp_path, monkeypatch, capsys):
    root = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0")
    workspace = _write_pyproject(tmp_path / "ws.toml", "0.2.0")
    monkeypatch.setattr(check_version_sync, "ROOT_PYPROJECT", root)
    monkeypatch.setattr(check_version_sync, "WORKSPACE_PYPROJECT", workspace)

    assert check_version_sync.main() == 1
    assert "バージョン不整合" in capsys.readouterr().err


def test_main_missing_version_returns_1(tmp_path, monkeypatch, capsys):
    root = _write_pyproject(tmp_path / "pyproject.toml", None)
    workspace = _write_pyproject(tmp_path / "ws.toml", "0.1.0")
    monkeypatch.setattr(check_version_sync, "ROOT_PYPROJECT", root)
    monkeypatch.setattr(check_version_sync, "WORKSPACE_PYPROJECT", workspace)

    assert check_version_sync.main() == 1
    assert "version がありません" in capsys.readouterr().err


def test_main_missing_file_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_version_sync, "ROOT_PYPROJECT", tmp_path / "missing.toml")
    monkeypatch.setattr(
        check_version_sync, "WORKSPACE_PYPROJECT", tmp_path / "missing-ws.toml"
    )

    assert check_version_sync.main() == 1
    assert "error:" in capsys.readouterr().err


def test_main_ok_when_versions_match(tmp_path, monkeypatch, capsys):
    root = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0")
    workspace = _write_pyproject(tmp_path / "ws.toml", "0.1.0")
    monkeypatch.setattr(check_version_sync, "ROOT_PYPROJECT", root)
    monkeypatch.setattr(check_version_sync, "WORKSPACE_PYPROJECT", workspace)

    assert check_version_sync.main() == 0
    assert "0.1.0" in capsys.readouterr().out


def test_pyproject_requires_python_is_aligned():
    """ルートと workspace の requires-python が一致し、現行の下限/上限を固定する。"""
    root = tomllib.loads(check_version_sync.ROOT_PYPROJECT.read_text(encoding="utf-8"))
    workspace = tomllib.loads(
        check_version_sync.WORKSPACE_PYPROJECT.read_text(encoding="utf-8")
    )
    assert (
        root["project"]["requires-python"]
        == workspace["project"]["requires-python"]
        == ">=3.15, <3.16"
    )


def test_dev_doctor_required_python_matches_requires_python(tmp_path, monkeypatch):
    """doctor の必須 Python が両 pyproject の requires-python 下限と一致する。"""
    doctor = _load_dev_doctor()
    root = tomllib.loads(check_version_sync.ROOT_PYPROJECT.read_text(encoding="utf-8"))
    requires_python = root["project"]["requires-python"]
    assert requires_python == ">=3.15, <3.16"
    lower = tuple(int(part) for part in requires_python[2:].split(",", 1)[0].split("."))
    assert lower == (3, 15)
    assert doctor.REQUIRED_PYTHON == lower

    monkeypatch.setattr(doctor, "_current_python_version", lambda: (3, 16, 0))
    monkeypatch.setattr(doctor, "_module_available", lambda name: True)
    monkeypatch.setattr(doctor, "_uv_version", lambda env=None: "uv 9.9.9")
    monkeypatch.setattr(doctor, "_uv_python_available", lambda version, env=None: True)
    checks = doctor.collect_checks(
        root=tmp_path,
        env={"PATH": "", "DATABASE_URL": "sqlite:///:memory:"},
        is_writable=lambda _path: True,
    )
    python_check = {check.name: check for check in checks}["Python"]
    assert python_check.status == "error"
    assert "3.16.0" in python_check.message
    assert "3.15 系が必要" in python_check.message


def _makefile_recipe(target: str) -> list[str]:
    lines = (check_version_sync.REPO_ROOT / "Makefile").read_text(
        encoding="utf-8"
    ).splitlines()
    assert f"{target}:" in lines
    start = lines.index(f"{target}:")
    recipe: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line[1:])
    return recipe


def _load_dev_doctor():
    script = check_version_sync.REPO_ROOT / "scripts" / "dev_doctor.py"
    spec = importlib.util.spec_from_file_location("dev_doctor_version_contract", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_makefile_default_goal_is_test():
    lines = (check_version_sync.REPO_ROOT / "Makefile").read_text(
        encoding="utf-8"
    ).splitlines()
    assert ".DEFAULT_GOAL := test" in lines


def test_makefile_verify_recipe_and_ci_workflow_contract():
    """make verify の完全順序と、CI が唯一の検証ステップとして実行することを固定する。"""
    gen_python = generate_cli_reference.GENERATION_PYTHON
    label = generate_cli_reference.GENERATION_PYTHON_LABEL
    doctor = _load_dev_doctor()
    assert doctor.RECOMMENDED_PYTHON == gen_python
    assert doctor.RECOMMENDED_PYTHON_LABEL == label
    recipe = _makefile_recipe("verify")
    assert recipe == [
        "uv sync --locked --group ci",
        "uv run --locked --group ci ruff check .",
        "uv run --locked --group ci mypy",
        f"uv run --isolated --python {label} --locked python "
        ".github/scripts/check_version_sync.py",
        f"uv run --isolated --python {label} --locked python "
        ".github/scripts/generate_cli_reference.py --check",
        "uv run --locked --group ci pytest src/python/tests/ "
        ".github/scripts/tests/ -n auto --dist load",
    ]
    for command in recipe:
        if "--python" in command:
            assert f"--python {label}" in command
            assert "--isolated" in command
            assert "--locked" in command
    usage = check_version_sync.__doc__ or ""
    assert (
        f"uv run --isolated --python {label} --locked python "
        ".github/scripts/check_version_sync.py"
    ) in usage
    assert _makefile_recipe("lint") == ["uv run --locked --group ci ruff check ."]
    assert _makefile_recipe("verify-fast") == [
        "uv run --locked --group ci ruff check .",
        "uv run --locked --group ci mypy",
        '@if [ -n "$(PYTEST_TARGETS)" ]; then uv run --locked --group ci pytest $(PYTEST_TARGETS) -q; fi',
    ]
    assert _makefile_recipe("format") == ["uv run --locked --group ci ruff format ."]
    assert _makefile_recipe("sync") == ["uv sync --locked"]
    assert _makefile_recipe("setup") == ["uv sync --locked --group ci"]
    assert _makefile_recipe("test") == [
        "uv run --locked --group ci pytest src/python/tests/ "
        ".github/scripts/tests/ -n auto --dist load"
    ]
    assert _makefile_recipe("test-cov") == [
        "uv run --locked --group ci pytest src/python/tests/ "
        ".github/scripts/tests/ --cov=hw_genie --cov-report=term-missing "
        "--cov-report=xml -n auto --dist load"
    ]

    repo_root = check_version_sync.REPO_ROOT
    workflow_path = repo_root / ".github/workflows/python-tests.yml"
    workflow_text = workflow_path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    trigger = workflow.get(True) or workflow.get("on")
    # PR はパスフィルタ無しで全 PR に必須チェック `test` を生成する。
    pull_request = trigger["pull_request"]
    assert pull_request is not None
    assert "paths" not in pull_request
    assert "paths-ignore" not in pull_request
    paths = trigger["push"]["paths"]
    for required in (
        "src/python/**",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".github/scripts/**",
        "scripts/**",
        "Makefile",
        ".env.example",
        ".agents/skills/**",
        "docs/**",
        "README.md",
        "AGENTS.md",
        "LICENSE",
        ".github/workflows/**",
    ):
        assert required in paths, required
    job = workflow["jobs"]["test"]
    # job 名は未指定（または test）で必須チェック名 `test` を維持する。
    assert job.get("name") in (None, "test")
    assert job["env"]["UV_PYTHON"] == label
    uses_lines = [step["uses"] for step in job["steps"] if "uses" in step]
    # Action のバージョンは Dependabot が更新する（github-actions は手動マージ）。
    # 完全一致のピンは更新のたびに壊れるため、完全版タグ形式だけを検証する。
    setup_uv = [
        line for line in uses_lines if line.startswith("astral-sh/setup-uv@")
    ]
    assert len(setup_uv) == 1
    assert re.fullmatch(r"astral-sh/setup-uv@v\d+\.\d+\.\d+", setup_uv[0])
    assert any(line.startswith("actions/checkout@") for line in uses_lines)
    run_commands = [
        step["run"] for step in job["steps"] if "run" in step
    ]
    assert run_commands == [f"uv python install {label}", "make verify"]
    assert run_commands.count("make verify") == 1
