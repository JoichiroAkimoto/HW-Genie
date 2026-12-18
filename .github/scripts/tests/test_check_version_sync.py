"""check_version_sync.py のテスト。"""

import os
import sys
import tomllib

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import check_version_sync  # noqa: E402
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


def test_ci_workflow_runs_version_sync_check():
    """python-tests.yml に整合チェックのステップと push パスが載っている。"""
    workflow = yaml.safe_load(
        (check_version_sync.REPO_ROOT / ".github/workflows/python-tests.yml").read_text(
            encoding="utf-8"
        )
    )
    trigger = workflow.get(True) or workflow.get("on")
    assert "pyproject.toml" in trigger["push"]["paths"]
    steps = {step.get("name"): step for step in workflow["jobs"]["test"]["steps"]}
    assert steps["Check pyproject version sync"]["run"] == (
        "uv run --locked --python 3.15.3 "
        "python .github/scripts/check_version_sync.py"
    )
