"""scripts/dev_doctor.py のテスト。"""

from __future__ import annotations

import ast
import builtins
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "dev_doctor.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("dev_doctor", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _patch_runtime(module, monkeypatch):
    allowed_modules = (
        {"hw_genie.core.database"}
        | {name for name, _ in module.CI_MODULES}
        | {name for name, _ in module.DEV_MODULES}
        | {name for name, _ in module.RUNTIME_MODULES}
    )
    monkeypatch.setattr(module, "_current_python_version", lambda: (3, 15, 3))
    monkeypatch.setattr(
        module,
        "_module_available",
        lambda name: name in allowed_modules,
    )
    monkeypatch.setattr(module, "_uv_version", lambda env=None: "uv 9.9.9")
    monkeypatch.setattr(
        module,
        "_uv_python_available",
        lambda version, env=None: True,
    )
    return module


def _doctor(monkeypatch):
    return _patch_runtime(_load_module(), monkeypatch)


def _local_env(tmp_path: Path, db_name: str = "hw_genie.db") -> dict[str, str]:
    db_path = tmp_path / "data" / db_name
    return {"PATH": "", "DATABASE_URL": f"sqlite:///{db_path}"}


def _checks_by_name(checks) -> dict[str, object]:
    return {check.name: check for check in checks}


def _messages(checks) -> str:
    return "\n".join(f"{check.message}\n{check.hint or ''}" for check in checks)


def _database_module_state(database) -> tuple[str, str, str, str]:
    return (
        database.PKG_ROOT,
        database.DEFAULT_DB_PATH,
        database.DEFAULT_DB_URL,
        database.env_path,
    )


def _isolated_turso_kwargs(tmp_path: Path) -> dict[str, object]:
    return {
        "resolve_local_db_path": lambda _url: tmp_path / "data" / "hw_genie.db",
        "is_writable": lambda _path: True,
    }


def test_parse_dotenv_matches_database_loader(tmp_path, monkeypatch):
    """コメント/空行無視、export・引用符非対応が database の読み込みと一致する。"""
    module = _load_module()
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n\nHWGENIE_TZ=Asia/Tokyo\nTURSO_SYNC_URL=libsql://example\n",
        encoding="utf-8",
    )
    assert module._parse_dotenv(path) == {
        "HWGENIE_TZ": "Asia/Tokyo",
        "TURSO_SYNC_URL": "libsql://example",
    }

    from hw_genie.core import database

    path.write_text(
        '# comment\n\nEXPORTED=1\n export FOO=bar\nQUOTED="quoted"\nKEY = spaced \nEMPTY=\n',
        encoding="utf-8",
    )
    parsed = module._parse_dotenv(path)
    assert parsed == {
        "EXPORTED": "1",
        "export FOO": "bar",
        "QUOTED": '"quoted"',
        "KEY": "spaced",
        "EMPTY": "",
    }

    touched = set(parsed)
    saved = {key: os.environ[key] for key in touched if key in os.environ}
    try:
        for key in touched:
            os.environ.pop(key, None)
        monkeypatch.setattr(database, "env_path", str(path))
        monkeypatch.setattr(database, "_env_loaded", False)
        database.ensure_env_loaded()
        loaded = {key: os.environ[key] for key in parsed}
    finally:
        for key in touched:
            os.environ.pop(key, None)
        os.environ.update(saved)
    assert loaded == parsed


def test_parse_dotenv_matches_database_loader_for_unicode_line_separators(tmp_path, monkeypatch):
    """Unicode 行区切り（\\v \\f \\x85 \\u2028 \\u2029）で database の行反復と一致する。"""
    module = _load_module()
    path = tmp_path / ".env"
    expected = {
        "UNICODE_VT": "one\vtwo",
        "UNICODE_FF": "three\ffour",
        "UNICODE_NEL": "five\x85six",
        "UNICODE_LS": "seven\u2028eight",
        "UNICODE_PS": "nine\u2029ten",
    }
    path.write_text(
        "".join(f"{key}={value}\n" for key, value in expected.items()),
        encoding="utf-8",
    )
    assert module._parse_dotenv(path) == expected

    from hw_genie.core import database

    touched = set(expected)
    saved = {key: os.environ[key] for key in touched if key in os.environ}
    try:
        for key in touched:
            os.environ.pop(key, None)
        monkeypatch.setattr(database, "env_path", str(path))
        monkeypatch.setattr(database, "_env_loaded", False)
        database.ensure_env_loaded()
        loaded = {key: os.environ[key] for key in expected}
    finally:
        for key in touched:
            os.environ.pop(key, None)
        os.environ.update(saved)
    assert loaded == expected


def test_uv_version_uses_env_path_and_subprocess_env(monkeypatch):
    module = _load_module()
    seen: dict[str, object] = {}

    def fake_which(cmd, path=None):
        seen["which"] = (cmd, path)
        return "/custom/bin/uv"

    def fake_run(cmd, **kwargs):
        seen["run"] = (cmd, kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="uv 9.9.9\n", stderr="")

    monkeypatch.setattr(module.shutil, "which", fake_which)
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    env = {"PATH": "/custom/bin", "HOME": "/home/example"}
    assert module._uv_version(env) == "uv 9.9.9"
    assert seen["which"] == ("uv", "/custom/bin")
    cmd, kwargs = seen["run"]
    assert cmd == ["/custom/bin/uv", "--version"]
    assert kwargs["env"] == env
    assert kwargs["timeout"] == 5


def test_uv_version_handles_missing_and_failures(monkeypatch):
    module = _load_module()
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert module._uv_version({"PATH": ""}) is None

    monkeypatch.setattr(module.shutil, "which", lambda cmd, path=None: None)
    assert module._uv_version({"PATH": "/bin"}) is None

    monkeypatch.setattr(module.shutil, "which", lambda cmd, path=None: "/bin/uv")
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("exec failed")),
    )
    assert module._uv_version({"PATH": "/bin"}) is None

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("uv", 5)),
    )
    assert module._uv_version({"PATH": "/bin"}) is None

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 1, stdout="", stderr="err"),
    )
    assert module._uv_version({"PATH": "/bin"}) is None

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="", stderr="uv fallback\n"),
    )
    assert module._uv_version({"PATH": "/bin"}) == "uv fallback"


def test_collect_checks_clean_environment(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    db_path.parent.mkdir()
    db_path.write_text("", encoding="utf-8")
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    assert not [check for check in checks if check.status == "error"]
    names = _checks_by_name(checks)
    assert names["Python"].status == "ok"
    assert names["Python"].message == "3.15.3"
    assert names[f"Python {module.RECOMMENDED_PYTHON_LABEL}"].status == "ok"
    assert names["hw-genie DB モジュール"].status == "ok"
    assert "hw_genie.core.database" in names["hw-genie DB モジュール"].message
    assert names["CI 依存"].status == "ok"
    assert names["開発依存"].status == "ok"
    assert names["実行依存"].status == "ok"
    assert names["Turso 認証"].status == "ok"
    assert names["data/"].status == "ok"
    assert str(db_path) in names["data/"].message


def test_collect_checks_reports_python_mismatch_without_uv_hint(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    monkeypatch.setattr(module, "_current_python_version", lambda: (3, 14, 2))
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    python_check = _checks_by_name(checks)["Python"]
    assert python_check.status == "error"
    assert "3.15 系" in python_check.message
    assert ".venv" in python_check.hint
    assert "uv sync --locked --group ci" in python_check.hint
    assert "make setup" in python_check.hint
    assert "make doctor" in python_check.hint
    assert "python3 scripts/dev_doctor.py" not in python_check.hint


def test_collect_checks_reports_unavailable_recommended_python(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    monkeypatch.setattr(module, "_current_python_version", lambda: (3, 15, 2))
    monkeypatch.setattr(module, "_uv_python_available", lambda version, env=None: False)
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    names = _checks_by_name(checks)
    recommended = names[f"Python {module.RECOMMENDED_PYTHON_LABEL}"]
    assert names["Python"].status == "ok"
    assert recommended.status == "error"
    assert "利用できない" in recommended.message
    label = module.RECOMMENDED_PYTHON_LABEL
    assert f"uv python install {label}" in recommended.hint
    assert "make setup" not in recommended.hint


def test_collect_checks_reports_unknown_recommended_python_when_uv_missing(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    monkeypatch.setattr(module, "_current_python_version", lambda: (3, 14, 2))
    monkeypatch.setattr(module, "_uv_python_available", lambda version, env=None: None)
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    names = _checks_by_name(checks)
    recommended = names[f"Python {module.RECOMMENDED_PYTHON_LABEL}"]
    assert names["Python"].status == "error"
    assert recommended.status == "info"
    assert recommended.message == "uv がないため利用可否を確認できない（実行中 3.14.2）"
    label = module.RECOMMENDED_PYTHON_LABEL
    assert recommended.hint == f"uv python install {label}"


def test_collect_checks_accepts_available_recommended_python(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    monkeypatch.setattr(module, "_current_python_version", lambda: (3, 15, 2))
    monkeypatch.setattr(module, "_uv_python_available", lambda version, env=None: True)
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    assert _checks_by_name(checks)[f"Python {module.RECOMMENDED_PYTHON_LABEL}"].status == "ok"


def test_collect_checks_reports_missing_uv(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    seen: dict[str, object] = {}

    def fake_uv(env):
        seen["env"] = env
        return None

    monkeypatch.setattr(module, "_uv_version", fake_uv)
    env = _local_env(tmp_path)
    checks = module.collect_checks(root=tmp_path, env=env)
    assert _checks_by_name(checks)["uv"].status == "error"
    assert seen["env"] == env


def test_collect_checks_reports_missing_modules(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    monkeypatch.setattr(module, "_module_available", lambda name: name == "google.genai")
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    names = _checks_by_name(checks)
    assert names["hw-genie DB モジュール"].status == "error"
    assert "hw_genie.core.database" in names["hw-genie DB モジュール"].message
    assert names["CI 依存"].status == "error"
    assert "unidiff" in names["CI 依存"].message
    assert "google-genai" not in names["CI 依存"].message
    assert names["開発依存"].status == "error"
    assert "httpx" in names["開発依存"].message
    assert names["実行依存"].status == "error"
    assert "fastapi" in names["実行依存"].message


def test_module_available_actually_imports_and_reports_failure(tmp_path, monkeypatch):
    module = _load_module()
    (tmp_path / "broken_module.py").write_text("raise RuntimeError('transitive dependency failure')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert importlib.util.find_spec("broken_module") is not None
    assert module._module_import_error("broken_module") == ("RuntimeError: transitive dependency failure")
    assert module._module_available("broken_module") is False


def test_module_available_imports_required_modules():
    module = _load_module()
    required = (
        "hw_genie.core.database",
        *(name for name, _ in module.CI_MODULES),
        *(name for name, _ in module.DEV_MODULES),
        *(name for name, _ in module.RUNTIME_MODULES),
    )
    for name in required:
        assert module._module_available(name), name


def test_uv_python_available_checks_uv_python_find(monkeypatch):
    module = _load_module()
    seen: dict[str, object] = {}

    monkeypatch.setattr(module.shutil, "which", lambda cmd, path=None: "/bin/uv")

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/python3.15\n", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is True
    assert seen["cmd"] == ["/bin/uv", "python", "find", "--no-project", "3.15.3"]
    assert seen["kwargs"]["cwd"] == module.ROOT

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
    )
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is False

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("uv", 5)),
    )
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is False

    monkeypatch.setattr(module.shutil, "which", lambda cmd, path=None: None)
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is None
    assert module._uv_python_available("3.15.3", {"PATH": ""}) is None


def test_uv_python_available_uses_repo_root_as_cwd(tmp_path, monkeypatch):
    """呼び出し元の cwd に関係なく cwd=ROOT 固定で判定する（ROOT の .venv は uv の探索対象）。"""
    module = _load_module()
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (outside / ".python-version").write_text("3.9\n", encoding="utf-8")
    (outside / ".venv").mkdir()
    monkeypatch.setattr(module, "ROOT", repo)
    monkeypatch.setattr(module.shutil, "which", lambda cmd, path=None: "/bin/uv")

    seen: list[tuple[list[str], object]] = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs.get("cwd")))
        cwd = kwargs.get("cwd")
        ok = cmd == ["/bin/uv", "python", "find", "--no-project", "3.15.3"] and cwd is not None and Path(cwd).resolve() == repo.resolve()
        return subprocess.CompletedProcess(cmd, 0 if ok else 1, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.chdir(outside)
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is True
    monkeypatch.chdir(repo)
    assert module._uv_python_available("3.15.3", {"PATH": "/bin"}) is True
    assert len(seen) == 2
    assert all(cwd is not None and Path(cwd).resolve() == repo.resolve() for _, cwd in seen)
    assert all(cmd[0:3] == ["/bin/uv", "python", "find"] for cmd, _ in seen)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("=ignored\nVALID=1\n", "1 行目: 環境変数名が空です"),
        ("   =also-ignored\nVALID=1\n", "1 行目: 環境変数名が空です"),
        ("BAD\x00KEY=1\n", "1 行目: 環境変数名に NUL 文字は使えません"),
        ("VALID=1\nBAD=va\x00lue\n", "2 行目: 値に NUL 文字は使えません"),
    ],
)
def test_parse_dotenv_rejects_invalid_entries(tmp_path, content, expected):
    """環境変数として設定できない空キーや NUL を含むキー/値を検出する。"""
    module = _load_module()
    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(expected)):
        module._parse_dotenv(path)


@pytest.mark.parametrize(
    "content",
    ["=value\n", "VALID=1\nBAD=bad\x00value\n"],
)
def test_collect_checks_reports_invalid_dotenv_entry(tmp_path, monkeypatch, content):
    module = _doctor(monkeypatch)
    (tmp_path / ".env").write_text(content, encoding="utf-8")
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: True,
    )
    names = _checks_by_name(checks)
    dotenv_check = names[".env"]
    assert dotenv_check.status == "error"
    assert "ValueError" in dotenv_check.message
    for name in ("DB 設定", "Turso 認証", "data/", "data/ (write)"):
        assert names[name].status == "info"
        assert ".env を修正するまで確認できない" in names[name].message
    assert "DB 設定エラー" not in names


def test_collect_checks_reports_dangling_dotenv_symlink(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    (tmp_path / ".env").symlink_to(tmp_path / "missing.env")
    checks = module.collect_checks(
        root=tmp_path,
        env={
            "PATH": "",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "secret",
        },
        is_writable=lambda _path: True,
    )
    names = _checks_by_name(checks)
    dotenv_check = names[".env"]
    assert dotenv_check.status == "error"
    assert "シンボリックリンクの参照先が存在しない" in dotenv_check.message
    for name in ("DB 設定", "Turso 認証", "data/", "data/ (write)"):
        assert names[name].status == "info"
        assert ".env を修正するまで確認できない" in names[name].message
    assert names["Turso 認証"].status != "ok"
    assert "secret" not in _messages(checks)


def test_collect_checks_reports_dotenv_decode_error(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    (tmp_path / ".env").write_bytes(b"\xff\xfe\x00")
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    dotenv_check = _checks_by_name(checks)[".env"]
    assert dotenv_check.status == "error"
    assert "UnicodeDecodeError" in dotenv_check.message


def test_collect_checks_reports_dotenv_os_error(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env_path = tmp_path / ".env"
    env_path.write_text("HWGENIE_TZ=Asia/Tokyo\n", encoding="utf-8")
    original_open = Path.open

    def failing_open(self, *args, **kwargs):
        if self == env_path:
            raise PermissionError("denied")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path))
    dotenv_check = _checks_by_name(checks)[".env"]
    assert dotenv_check.status == "error"
    assert "PermissionError" in dotenv_check.message


def test_collect_checks_reports_dotenv_not_regular_file(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    (tmp_path / ".env").mkdir()
    checks = module.collect_checks(root=tmp_path, env=_local_env(tmp_path), **_isolated_turso_kwargs(tmp_path))
    dotenv_check = _checks_by_name(checks)[".env"]
    assert dotenv_check.status == "error"
    assert "通常ファイルではない" in dotenv_check.message
    assert str(tmp_path / ".env") in dotenv_check.message


def test_dotenv_overrides_shell_environment(tmp_path, monkeypatch):
    """`.env` の値がシェル環境変数より優先される（database.py と同じ）。"""
    module = _doctor(monkeypatch)
    env_db = tmp_path / "data" / "from_env.db"
    shell_db = tmp_path / "data" / "from_shell.db"
    (tmp_path / "data").mkdir()
    (tmp_path / ".env").write_text(
        f"DATABASE_URL=sqlite:///{env_db}\nTURSO_SYNC_URL=libsql://example.turso.io\nTURSO_AUTH_TOKEN=dotenv-secret\n",
        encoding="utf-8",
    )
    shell_env = {
        "PATH": "",
        "DATABASE_URL": f"sqlite:///{shell_db}",
        "TURSO_SYNC_URL": "ftp://invalid.example",
        "TURSO_AUTH_TOKEN": "shell-secret",
    }
    checks = module.collect_checks(root=tmp_path, env=shell_env)
    names = _checks_by_name(checks)
    assert names["Turso 認証"].status == "ok"
    assert names["data/"].status == "info"
    assert str(env_db) in names["data/"].message
    assert str(shell_db) not in names["data/"].message
    messages = _messages(checks)
    assert "dotenv-secret" not in messages
    assert "shell-secret" not in messages


def test_turso_auth_ok_with_sync_url_and_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "sync-secret",
    }
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    assert _checks_by_name(checks)["Turso 認証"].status == "ok"
    assert "sync-secret" not in _messages(checks)


def test_turso_auth_ok_with_url_embedded_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "TURSO_SYNC_URL": "libsql://example.turso.io?auth_token=embedded-secret",
    }
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    assert _checks_by_name(checks)["Turso 認証"].status == "ok"
    assert "embedded-secret" not in _messages(checks)


@pytest.mark.parametrize(
    "env",
    [
        {"PATH": "", "TURSO_SYNC_URL": "http://127.0.0.1:8080"},
        {"PATH": "", "DATABASE_URL": "http://localhost:8080"},
        {"PATH": "", "TURSO_SYNC_URL": "http://[::1]:8080/db"},
    ],
)
def test_turso_auth_ok_with_loopback_http_without_token(tmp_path, monkeypatch, env):
    """database.py と同じくループバック http はトークンなしを許容する。"""
    module = _doctor(monkeypatch)
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    turso_check = _checks_by_name(checks)["Turso 認証"]
    assert turso_check.status == "ok", turso_check


def test_collect_checks_reports_missing_turso_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {"PATH": "", "TURSO_SYNC_URL": "libsql://example.turso.io"}
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    turso_check = _checks_by_name(checks)["Turso 認証"]
    assert turso_check.status == "error"
    assert "TURSO_AUTH_TOKEN" in turso_check.message


def test_turso_auth_ok_with_remote_database_url_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "DATABASE_URL": "libsql://example.turso.io?auth_token=remote-secret",
    }
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    assert _checks_by_name(checks)["Turso 認証"].status == "ok"
    assert "remote-secret" not in _messages(checks)


def test_turso_auth_error_for_remote_database_url_without_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {"PATH": "", "DATABASE_URL": "libsql://example.turso.io"}
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    turso_check = _checks_by_name(checks)["Turso 認証"]
    assert turso_check.status == "error"
    assert "TURSO_AUTH_TOKEN" in turso_check.message


@pytest.mark.parametrize(
    "env",
    [
        {
            "PATH": "",
            "TURSO_SYNC_URL": "ftp://example.invalid",
            "TURSO_AUTH_TOKEN": "super-secret-token",
        },
        {
            "PATH": "",
            "DATABASE_URL": "http://example.invalid?auth_token=super-secret-token",
        },
    ],
)
def test_db_config_error_for_invalid_url_redacts_token(tmp_path, monkeypatch, env):
    module = _doctor(monkeypatch)
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    config_check = _checks_by_name(checks)["DB 設定エラー"]
    assert config_check.status == "error"
    assert ".env.example の URL 形式を確認" == config_check.hint
    assert "super-secret-token" not in _messages(checks)


def test_turso_auth_reports_database_import_failure(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)

    def failing_config(_env):
        raise ImportError("hw_genie.core.database is unavailable")

    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": ""},
        database_config=failing_config,
    )
    names = _checks_by_name(checks)
    db_check = names["DB 依存"]
    assert db_check.status == "error"
    assert "ImportError" in db_check.message
    assert "uv sync --locked --group ci" in db_check.hint
    assert names["Turso 認証"].status == "info"
    assert names["data/"].status == "info"


def test_db_config_reports_exception_types_separately(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)

    def os_failing_config(_env):
        raise OSError("disk unavailable")

    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": "", "TURSO_AUTH_TOKEN": "hidden-token"},
        database_config=os_failing_config,
    )
    names = _checks_by_name(checks)
    assert names["DB ファイル"].status == "error"
    assert "OSError" in names["DB ファイル"].message
    assert "DATABASE_URL のパスと権限を確認" in names["DB ファイル"].hint
    assert "DB 依存" not in names
    assert "hidden-token" not in _messages(checks)

    def value_failing_config(_env):
        raise ValueError("bad url https://user:hidden-token@example.invalid?AUTH_TOKEN=hidden-token")

    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": "", "TURSO_AUTH_TOKEN": "hidden-token"},
        database_config=value_failing_config,
    )
    names = _checks_by_name(checks)
    assert names["DB 設定エラー"].status == "error"
    assert "ValueError" in names["DB 設定エラー"].message
    assert ".env.example の URL 形式を確認" in names["DB 設定エラー"].hint
    assert "hidden-token" not in _messages(checks)


def test_redact_secrets_handles_raw_query_userinfo_case_and_url_encoding():
    module = _load_module()
    secret = "s3cr+t/token"
    encoded = "s3cr%2Bt%2Ftoken"
    message = (
        f"raw {secret} "
        f"lower auth_token=lower-secret "
        f"upper AUTH_TOKEN=upper-secret "
        f"camel authToken=camel-secret "
        f"userinfo libsql://user:userinfo-secret@host.turso.io/path "
        f"encoded {encoded} "
        f"encoded_query auth_token=encoded%2Fquery"
    )
    redacted = module._redact_secrets(message, {"TURSO_AUTH_TOKEN": secret})
    for leaked in (
        secret,
        encoded,
        "lower-secret",
        "upper-secret",
        "camel-secret",
        "userinfo-secret",
        "encoded%2Fquery",
    ):
        assert leaked not in redacted
    assert "libsql://***@host.turso.io/path" in redacted
    assert "auth_token=***" in redacted
    assert "AUTH_TOKEN=***" in redacted
    assert "authToken=***" in redacted


def test_redact_secrets_fallback_without_database_import(monkeypatch):
    """database を import できない依存未導入環境でも秘密情報をマスクする。"""
    module = _load_module()
    secret = "s3cr+t/token"
    encoded = "s3cr%2Bt%2Ftoken"
    message = (
        f"raw {secret} "
        f"lower auth_token=lower-secret "
        f"upper AUTH_TOKEN=upper-secret "
        f"camel authToken=camel-secret "
        f"userinfo libsql://user:userinfo-secret@host.turso.io/path "
        f"encoded {encoded} "
        f"encoded_query auth_token=encoded%2Fquery"
    )
    monkeypatch.setitem(sys.modules, "hw_genie.core.database", None)
    redacted = module._redact_secrets(message, {"TURSO_AUTH_TOKEN": secret})
    for leaked in (
        secret,
        encoded,
        "lower-secret",
        "upper-secret",
        "camel-secret",
        "userinfo-secret",
        "encoded%2Fquery",
    ):
        assert leaked not in redacted
    assert "libsql://***@host.turso.io/path" in redacted
    assert "auth_token=***" in redacted
    assert "AUTH_TOKEN=***" in redacted
    assert "authToken=***" in redacted


def test_resolve_local_db_path_rejects_invalid_file_uri_authority(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///file://host/path.db",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    names = _checks_by_name(checks)
    path_check = names["DB パス"]
    assert path_check.status == "error"
    assert "Unsupported SQLite file URI authority" in path_check.message
    assert "DATABASE_URL の SQLite file URI" in path_check.hint
    assert names["data/"].status == "info"


def test_collect_checks_memory_db_reports_no_local_file(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {"PATH": "", "DATABASE_URL": "sqlite:///:memory:"}
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    names = _checks_by_name(checks)
    assert names["data/"].status == "info"
    assert "インメモリ" in names["data/"].message
    assert names["Turso 認証"].status == "ok"


@pytest.mark.parametrize(
    "env",
    [
        {
            "PATH": "",
            "DATABASE_URL": "libsql://example.turso.io/db?auth_token=remote-secret",
            "TURSO_REMOTE_ONLY": "true",
        },
        {
            "PATH": "",
            "DATABASE_URL": "sqlite:///./data/hw_genie.db",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "sync-secret",
            "TURSO_REMOTE_ONLY": "true",
        },
    ],
)
def test_collect_checks_remote_only_reports_no_local_file(tmp_path, monkeypatch, env):
    """TURSO_REMOTE_ONLY=true はローカルファイルなしの info になりエラーにしない。"""
    module = _doctor(monkeypatch)
    checks = module.collect_checks(root=tmp_path, env=env)
    assert not [check for check in checks if check.status == "error"]
    names = _checks_by_name(checks)
    assert names["DB 設定"].status == "info"
    assert "TURSO_REMOTE_ONLY" in names["DB 設定"].message
    assert names["Turso 認証"].status == "ok"
    assert names["data/"].status == "info"
    assert "リモート専用" in names["data/"].message
    assert "ローカルファイルなし" in names["data/"].message
    assert "DB パス" not in names
    assert "DB 設定エラー" not in names
    assert "remote-secret" not in _messages(checks)
    assert "sync-secret" not in _messages(checks)


def test_collect_checks_remote_only_skips_invalid_sync_interval(
    tmp_path, monkeypatch
):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "DATABASE_URL": "libsql://example.turso.io?auth_token=remote-secret",
        "TURSO_REMOTE_ONLY": "true",
        "TURSO_SYNC_INTERVAL": "not-a-number",
    }
    checks = module.collect_checks(root=tmp_path, env=env)
    assert not [check for check in checks if check.status == "error"]
    names = _checks_by_name(checks)
    assert "DB 設定値" not in names
    assert names["data/"].status == "info"
    assert "リモート専用" in names["data/"].message


def test_collect_checks_remote_only_reports_missing_token(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_REMOTE_ONLY": "true",
    }
    checks = module.collect_checks(root=tmp_path, env=env)
    names = _checks_by_name(checks)
    assert names["Turso 認証"].status == "error"
    assert "TURSO_AUTH_TOKEN" in names["Turso 認証"].message
    assert names["data/"].status == "info"
    assert "リモート専用" in names["data/"].message
    assert "DB パス" not in names


def test_collect_checks_relative_db_url_uses_root_hermetically(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    from hw_genie.core import database

    state_before = _database_module_state(database)
    expected_path = tmp_path / "data" / "relative.db"
    (tmp_path / ".env").write_text("DATABASE_URL=sqlite:///./data/relative.db\n", encoding="utf-8")
    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": ""},
        is_writable=lambda _path: True,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "info"
    assert str(expected_path) in data_check.message
    assert str(ROOT / "data") not in data_check.message
    assert _database_module_state(database) == state_before


def test_collect_checks_includes_isolated_write_replica_path(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    from hw_genie.core import database

    state_before = _database_module_state(database)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    read_db = data_dir / "hw_genie.db"
    write_db = data_dir / "hw_genie.write.db"
    read_db.write_text("", encoding="utf-8")
    write_db.write_text("", encoding="utf-8")
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "write-token",
        "TURSO_WRITE_REMOTE": "true",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    names = _checks_by_name(checks)
    assert names["data/"].status == "ok"
    assert str(read_db) in names["data/"].message
    assert names["data/ (write)"].status == "ok"
    assert str(write_db) in names["data/ (write)"].message
    assert str(write_db) != str(read_db)
    assert _database_module_state(database) == state_before


def test_db_config_reports_runtime_error_without_traceback(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)

    def runtime_failing_config(_env):
        raise RuntimeError("boom")

    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": "", "TURSO_AUTH_TOKEN": "hidden-token"},
        database_config=runtime_failing_config,
    )
    names = _checks_by_name(checks)
    config_check = names["DB 設定エラー"]
    assert config_check.status == "error"
    assert "RuntimeError" in config_check.message
    assert ".env.example の設定を確認" == config_check.hint
    assert "Traceback" not in config_check.message
    assert "Traceback" not in _messages(checks)
    assert "hidden-token" not in _messages(checks)


def test_error_redacts_secrets_from_runtime_error_message(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)

    def runtime_failing_config(_env):
        raise RuntimeError("failed for auth_token=runtime-secret")

    checks = module.collect_checks(
        root=tmp_path,
        env={"PATH": "", "TURSO_AUTH_TOKEN": "runtime-secret"},
        database_config=runtime_failing_config,
    )
    config_check = _checks_by_name(checks)["DB 設定エラー"]
    assert config_check.status == "error"
    assert "runtime-secret" not in _messages(checks)


def test_redact_secrets_short_token_preserves_key_and_masks_url_values():
    module = _load_module()
    message = "auth_token=real-secret libsql://user:url-secret@host.turso.io/db?authToken=camel-secret raw auth"
    redacted = module._redact_secrets(message, {"TURSO_AUTH_TOKEN": "auth"})
    for leaked in ("real-secret", "url-secret", "camel-secret"):
        assert leaked not in redacted
    assert "auth_token=***" in redacted
    assert "authToken=***" in redacted
    assert "libsql://***@host.turso.io/db" in redacted
    assert redacted.endswith("raw ***")


def test_redact_secrets_fallback_on_runtime_error_from_database(monkeypatch):
    module = _load_module()
    original_import = builtins.__import__

    def failing_import(name, *args, **kwargs):
        if name == "hw_genie.core.database":
            raise RuntimeError("broken database import")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing_import)
    redacted = module._redact_secrets(
        "libsql://user:user-secret@host.turso.io auth_token=query-secret raw token",
        {"TURSO_AUTH_TOKEN": "token"},
    )
    assert "user-secret" not in redacted
    assert "query-secret" not in redacted
    assert "libsql://***@host.turso.io" in redacted
    assert "auth_token=***" in redacted
    assert redacted.endswith("raw ***")


@pytest.mark.parametrize("db_url", ["foo:", "foo:/", "mysql://example.invalid/db"])
def test_collect_checks_reports_unsupported_database_url_scheme(tmp_path, monkeypatch, db_url):
    module = _doctor(monkeypatch)
    env = {"PATH": "", "DATABASE_URL": db_url}
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    names = _checks_by_name(checks)
    path_check = names["DB パス"]
    assert path_check.status == "error"
    assert "Unsupported DATABASE_URL scheme" in path_check.message
    assert "インメモリ" not in names["data/"].message
    assert names["data/"].status == "info"


@pytest.mark.parametrize(
    "env",
    [
        {
            "PATH": "",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "   ",
        },
        {
            "PATH": "",
            "DATABASE_URL": "libsql://example.turso.io?auth_token=%20%20%20",
        },
    ],
)
def test_turso_auth_reports_whitespace_only_token_as_missing(tmp_path, monkeypatch, env):
    module = _doctor(monkeypatch)
    checks = module.collect_checks(root=tmp_path, env=env, **_isolated_turso_kwargs(tmp_path))
    turso_check = _checks_by_name(checks)["Turso 認証"]
    assert turso_check.status == "error"
    assert "TURSO_AUTH_TOKEN" in turso_check.message


def test_is_writable_requires_read_write_on_files_and_execute_on_directories(tmp_path, monkeypatch):
    module = _load_module()
    writable_dir = tmp_path / "writable_dir"
    writable_dir.mkdir()
    write_only_dir = tmp_path / "write_only_dir"
    write_only_dir.mkdir()
    write_only_dir.chmod(0o222)
    regular_file = tmp_path / "hw_genie.db"
    regular_file.write_text("", encoding="utf-8")
    write_only_file = tmp_path / "write_only.db"
    write_only_file.write_text("", encoding="utf-8")
    write_only_file.chmod(0o200)

    def mode_aware_access(path, mode):
        file_mode = os.stat(path).st_mode
        if mode & os.R_OK and not file_mode & stat.S_IRUSR:
            return False
        if mode & os.W_OK and not file_mode & stat.S_IWUSR:
            return False
        if mode & os.X_OK and not file_mode & stat.S_IXUSR:
            return False
        return True

    monkeypatch.setattr(module.os, "access", mode_aware_access)
    try:
        assert module._is_writable(regular_file) is True
        assert module._is_writable(writable_dir) is True
        assert module._is_writable(write_only_dir) is False
        assert module._is_writable(write_only_file) is False
    finally:
        write_only_dir.chmod(0o755)
        write_only_file.chmod(0o644)


def test_data_check_reports_dangling_symlink(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    db_path.parent.mkdir()
    db_path.symlink_to(tmp_path / "missing.db")
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: True,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "error"
    assert "参照先が存在しない" in data_check.message
    assert str(db_path) in data_check.message


def test_data_check_checks_resolved_symlink_target_and_parent(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    target_dir = tmp_path / "real" / "data"
    target_dir.mkdir(parents=True)
    target = target_dir / "hw_genie.db"
    target.write_text("", encoding="utf-8")
    link_dir = tmp_path / "link" / "data"
    link_dir.mkdir(parents=True)
    link = link_dir / "hw_genie.db"
    link.symlink_to(target)
    env = {"PATH": "", "DATABASE_URL": f"sqlite:///{link}"}

    def collect(denied: set[Path]):
        return module.collect_checks(
            root=tmp_path,
            env=env,
            is_writable=lambda path: path.resolve() not in denied,
        )

    target_parent_unwritable = _checks_by_name(collect({target_dir.resolve()}))["data/"]
    assert target_parent_unwritable.status == "error"
    assert "書き込み不能" in target_parent_unwritable.message
    assert str(link) in target_parent_unwritable.message
    assert str(target) in target_parent_unwritable.message

    link_parent_unwritable_only = _checks_by_name(collect({link_dir.resolve()}))["data/"]
    assert link_parent_unwritable_only.status == "ok"
    assert "書き込み可能" in link_parent_unwritable_only.message
    assert str(link) in link_parent_unwritable_only.message


def test_collect_checks_reports_invalid_sync_interval(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///:memory:",
        "TURSO_SYNC_INTERVAL": "not-a-number",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    setting_check = _checks_by_name(checks)["DB 設定値"]
    assert setting_check.status == "error"
    assert "TURSO_SYNC_INTERVAL" in setting_check.message
    assert "not-a-number" in setting_check.message
    assert ".env.example の設定値を確認" == setting_check.hint


def test_collect_checks_reports_whitespace_sync_interval(tmp_path, monkeypatch):
    """database._parse_sync_interval と同じく空白のみの値も不正として警告する。"""
    module = _doctor(monkeypatch)
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///:memory:",
        "TURSO_SYNC_INTERVAL": "   ",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    setting_check = _checks_by_name(checks)["DB 設定値"]
    assert setting_check.status == "error"
    assert "TURSO_SYNC_INTERVAL" in setting_check.message


def test_collect_checks_reports_database_config_warning(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    from hw_genie.core import database

    monkeypatch.setattr(database, "_warned_unsupported_query_params", set())
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///./data/warn.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io?unsupported_test_param=1",
        "TURSO_AUTH_TOKEN": "warning-token",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    setting_check = _checks_by_name(checks)["DB 設定値"]
    assert setting_check.status == "error"
    assert "unsupported_test_param" in setting_check.message
    assert "warning-token" not in _messages(checks)


def test_collect_checks_reports_read_remote_fallback_warning(tmp_path, monkeypatch):
    """TURSO_READ_REMOTE=true で TURSO_SYNC_URL 未設定のフォールバック警告を検出し状態を復元する。"""
    module = _doctor(monkeypatch)
    from hw_genie.core import database

    monkeypatch.setattr(database, "_warned_read_remote_fallback", False)
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///./data/warn.db",
        "TURSO_READ_REMOTE": "true",
    }
    checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
    setting_check = _checks_by_name(checks)["DB 設定値"]
    assert setting_check.status == "error"
    assert "TURSO_READ_REMOTE=true" in setting_check.message
    assert "TURSO_SYNC_URL is not set" in setting_check.message
    assert "falling back to local file mode" in setting_check.message
    assert database._warned_read_remote_fallback is False


def test_collect_checks_reports_database_warnings_on_repeated_calls(tmp_path, monkeypatch):
    """database の警告 dedupe 状態をリセット・復元し、複数回呼び出しでも毎回収集する。"""
    module = _doctor(monkeypatch)
    from hw_genie.core import database

    original_params = {("DATABASE_URL", "existing_param")}
    original_intervals = {"existing-interval"}
    monkeypatch.setattr(database, "_warned_unsupported_query_params", set(original_params))
    monkeypatch.setattr(database, "_warned_read_remote_fallback", True)
    monkeypatch.setattr(database, "_invalid_sync_interval_warned", set(original_intervals))
    env = {
        "PATH": "",
        "DATABASE_URL": "sqlite:///./data/warn.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io?unsupported_test_param=1",
        "TURSO_AUTH_TOKEN": "warning-token",
        "TURSO_SYNC_INTERVAL": "not-a-number",
    }
    for _ in range(2):
        checks = module.collect_checks(root=tmp_path, env=env, is_writable=lambda _path: True)
        setting_check = _checks_by_name(checks)["DB 設定値"]
        assert setting_check.status == "error"
        assert "unsupported_test_param" in setting_check.message
        assert "TURSO_SYNC_INTERVAL" in setting_check.message
        assert "warning-token" not in _messages(checks)
    assert database._warned_unsupported_query_params == original_params
    assert database._warned_read_remote_fallback is True
    assert database._invalid_sync_interval_warned == original_intervals


def test_data_check_ok_for_regular_writable_file(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    db_path.parent.mkdir()
    db_path.write_text("", encoding="utf-8")
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: True,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "ok"
    assert str(db_path) in data_check.message


def test_data_check_info_for_missing_file_with_writable_parent(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "hw_genie.db"
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: True,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "info"
    assert "未作成" in data_check.message
    assert str(db_path) in data_check.message


def test_data_check_reports_non_regular_file(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    db_path.parent.mkdir()
    db_path.mkdir()
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: True,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "error"
    assert "通常ファイルではない" in data_check.message
    assert str(db_path) in data_check.message


def test_data_check_reports_unwritable_path(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    db_path.parent.mkdir()
    db_path.write_text("", encoding="utf-8")
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: False,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "error"
    assert "書き込み不能" in data_check.message
    assert "通常ファイルではない" not in data_check.message
    assert str(db_path) in data_check.message


def test_data_check_reports_unwritable_missing_parent(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    db_path = tmp_path / "data" / "hw_genie.db"
    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        is_writable=lambda _path: False,
    )
    data_check = _checks_by_name(checks)["data/"]
    assert data_check.status == "error"
    assert "書き込み不能" in data_check.message
    assert str(db_path) in data_check.message


def test_resolve_local_db_path_uses_database_resolution():
    module = _load_module()
    from hw_genie.core import database

    local_url, _ = database.build_database_config({"DATABASE_URL": "sqlite:///./data/example.db"})
    assert module._resolve_local_db_path(local_url) == (Path(database.PKG_ROOT) / "data" / "example.db")

    remote_url, _ = database.build_database_config({"DATABASE_URL": "libsql://example.turso.io?auth_token=x"})
    assert module._resolve_local_db_path(remote_url) == (Path(database.PKG_ROOT) / "data" / "hw_genie.remote.db")

    memory_url, _ = database.build_database_config({"DATABASE_URL": "sqlite:///:memory:"})
    assert module._resolve_local_db_path(memory_url) is None

    remote_only_url, _ = database.build_database_config(
        {
            "DATABASE_URL": "libsql://example.turso.io?auth_token=x",
            "TURSO_REMOTE_ONLY": "true",
        }
    )
    assert module._resolve_local_db_path(remote_only_url) is None


def test_main_prints_checks_and_exit_code(monkeypatch, capsys):
    module = _load_module()
    checks = [
        module.Check("Python", "ok", "3.15.3"),
        module.Check("uv", "error", "missing", "install uv"),
        module.Check(".env", "info", "なし"),
    ]
    monkeypatch.setattr(module, "collect_checks", lambda: checks)
    assert module.main([]) == 1
    out = capsys.readouterr().out
    assert "✅ Python: 3.15.3" in out
    assert "❌ uv: missing" in out
    assert "→ install uv" in out
    assert "ℹ️ .env: なし" in out


def test_main_json_output_and_exit_codes(monkeypatch, capsys):
    module = _load_module()
    ok_checks = [module.Check("Python", "ok", "3.15.3")]
    monkeypatch.setattr(module, "collect_checks", lambda: ok_checks)
    assert module.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == [asdict(ok_checks[0])]

    error_checks = [
        module.Check("Python", "ok", "3.15.3"),
        module.Check("Turso 認証", "error", "bad", "fix"),
    ]
    monkeypatch.setattr(module, "collect_checks", lambda: error_checks)
    assert module.main(["--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == [asdict(check) for check in error_checks]
    assert payload[1]["hint"] == "fix"


def _normalize_dist_name(spec: str) -> str:
    return re.sub(r"[-_.]+", "-", re.match(r"[A-Za-z0-9_.-]+", spec).group(0)).lower()


def test_ci_modules_match_pyproject_ci_group():
    module = _load_module()
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = {_normalize_dist_name(spec) for spec in data["dependency-groups"]["ci"]}
    actual = {_normalize_dist_name(dist_name) for _, dist_name in module.CI_MODULES}
    assert actual == expected


def test_dev_modules_match_pyproject_dev_group():
    module = _load_module()
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = {_normalize_dist_name(spec) for spec in data["dependency-groups"]["dev"]}
    actual = {_normalize_dist_name(dist_name) for _, dist_name in module.DEV_MODULES}
    assert actual == expected
    assert "httpx" in actual


def test_runtime_modules_match_workspace_dependencies():
    module = _load_module()
    data = tomllib.loads((ROOT / "src" / "python" / "pyproject.toml").read_text(encoding="utf-8"))
    expected = {_normalize_dist_name(spec) for spec in data["project"]["dependencies"]}
    actual = {_normalize_dist_name(dist_name) for _, dist_name in module.RUNTIME_MODULES}
    assert actual == expected


def test_dependency_env_keys_match_env_example():
    module = _load_module()
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(
        re.findall(
            r"^[ \t]*#?[ \t]*((?:DATABASE_URL|TURSO_[A-Z0-9_]+))=",
            example,
            re.MULTILINE,
        )
    )
    assert documented == set(module.DEPENDENCY_ENV_KEYS)


def _makefile_recipe(target: str) -> list[str]:
    lines = (ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{target}:")
    recipe: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line[1:])
    return recipe


def test_makefile_doctor_does_not_require_uv():
    recipe = _makefile_recipe("doctor")
    body = "\n".join(recipe)
    assert recipe
    assert "scripts/dev_doctor.py" in body
    assert "uv " not in body


def test_dev_doctor_parses_with_older_python_grammar():
    """古い Python 環境でも起動できるよう、Python 3.9 の構文として解析できる。"""
    ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT), feature_version=(3, 9))


def test_dev_doctor_runs_without_third_party_dependencies_or_uv(tmp_path):
    """uv・サードパーティ依存なし（-I -S、空 PATH）でもトレースバックなしで診断する。"""
    script = tmp_path / "scripts" / "dev_doctor.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(SCRIPT, script)
    sentinel = "sentinel-secret-value-7f3a"
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"DATABASE_URL=sqlite:///{tmp_path / 'data' / 'hw_genie.db'}\nTURSO_SYNC_URL=libsql://example.turso.io\nTURSO_AUTH_TOKEN={sentinel}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(script)],
        cwd=tmp_path,
        env={"PATH": ""},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 1
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr
    assert "❌ uv:" in result.stdout
    assert "コマンドが見つからない" in result.stdout
    assert "❌ hw-genie DB モジュール:" in result.stdout
    assert f"✅ .env: {env_path}" in result.stdout
    assert "なし（ローカル SQLite のみなら不要）" not in result.stdout
    assert sentinel not in result.stdout
    assert sentinel not in result.stderr


def test_makefile_doctor_prefers_venv_falls_back_and_propagates_exit(tmp_path):
    recipe = _makefile_recipe("doctor")
    command = "\n".join(line.removeprefix("@") for line in recipe)
    script = tmp_path / "scripts" / "dev_doctor.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python3 = bin_dir / "python3"
    python3.write_text(
        '#!/bin/sh\nprintf \'PYTHON3:%s\\n\' "$*"\nexit "${FAKE_EXIT:-0}"\n',
        encoding="utf-8",
    )
    python3.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_EXIT"] = "0"

    def run_recipe():
        return subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    fallback = run_recipe()
    assert fallback.returncode == 0
    assert fallback.stdout.strip() == "PYTHON3:scripts/dev_doctor.py"

    env["FAKE_EXIT"] = "7"
    failed = run_recipe()
    assert failed.returncode == 7

    env["FAKE_EXIT"] = "0"
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(
        '#!/bin/sh\nprintf \'VENV:%s\\n\' "$*"\nexit "${FAKE_EXIT:-0}"\n',
        encoding="utf-8",
    )
    venv_python.chmod(0o755)
    preferred = run_recipe()
    assert preferred.returncode == 0
    assert preferred.stdout.strip() == "VENV:scripts/dev_doctor.py"

    env["FAKE_EXIT"] = "3"
    preferred_failed = run_recipe()
    assert preferred_failed.returncode == 3


def test_module_origin_returns_none_for_builtin_and_missing():
    module = _load_module()
    assert module._module_origin("sys") is None
    assert module._module_origin("module_that_does_not_exist_for_doctor_test") is None


def test_linked_worktree_main_root_detection(tmp_path):
    module = _load_module()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert module._linked_worktree_main_root(plain) is None

    git_dir = tmp_path / "gitdir"
    (git_dir / ".git").mkdir(parents=True)
    assert module._linked_worktree_main_root(git_dir) is None

    main = tmp_path / "main"
    worktree_gitdir = main / ".git" / "worktrees" / "feature"
    worktree_gitdir.mkdir(parents=True)
    worktree = main / ".worktrees" / "feature"
    worktree.mkdir(parents=True)
    marker = worktree / ".git"
    marker.write_text(f"gitdir: {worktree_gitdir}\n", encoding="utf-8")
    assert module._linked_worktree_main_root(worktree) == main.resolve()

    marker.write_text("gitdir: ../../.git/worktrees/feature\n", encoding="utf-8")
    assert module._linked_worktree_main_root(worktree) == main.resolve()

    marker.write_text(f"gitdir: {main}/.git/modules/sub\n", encoding="utf-8")
    assert module._linked_worktree_main_root(worktree) is None

    marker.write_text("not a gitdir pointer\n", encoding="utf-8")
    assert module._linked_worktree_main_root(worktree) is None

    marker.write_text("gitdir: /path/to/separate.git/worktrees/feature\n", encoding="utf-8")
    assert module._linked_worktree_main_root(worktree) is None


def _make_linked_worktree_fixture(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    gitdir = main / ".git" / "worktrees" / "feature"
    gitdir.mkdir(parents=True)
    (main / ".env").write_text("DATABASE_URL=sqlite:///./data/hw_genie.db\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (worktree / "copy.envrc").write_text("# template\n", encoding="utf-8")
    return main, worktree


def test_collect_checks_reports_linked_worktree_environment_hints(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    origin = (worktree / "src" / "python" / "hw_genie" / "__init__.py").resolve()

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: origin,
    )
    names = _checks_by_name(checks)

    assert names["worktree .env"].status == "info"
    assert "main worktree に .env がある" in names["worktree .env"].message
    assert "setup_worktree.sh" in names["worktree .env"].hint
    assert names["worktree .envrc"].status == "info"
    assert "setup_worktree.sh" in names["worktree .envrc"].hint
    assert names["hw-genie 実行元"].status == "ok"
    assert str(origin) in names["hw-genie 実行元"].message


def test_collect_checks_reports_wrong_worktree_import_origin(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    origin = (main / "src" / "python" / "hw_genie" / "__init__.py").resolve()

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: origin,
    )
    names = _checks_by_name(checks)

    assert names["hw-genie 実行元"].status == "error"
    assert "この worktree の src/python 以外のソース" in names["hw-genie 実行元"].message
    assert str(origin) in names["hw-genie 実行元"].message
    assert "setup_worktree.sh" in names["hw-genie 実行元"].hint


def test_collect_checks_does_not_add_worktree_hints_outside_worktree(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)

    checks = module.collect_checks(
        root=tmp_path,
        env=_local_env(tmp_path),
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert "worktree .env" not in names
    assert "worktree .envrc" not in names
    assert "hw-genie 実行元" not in names


def test_collect_checks_skips_worktree_hints_when_env_and_envrc_exist(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    (main / ".envrc").write_text("# main envrc\n", encoding="utf-8")
    (worktree / ".env").symlink_to(main / ".env")
    (worktree / ".envrc").write_text("# worktree envrc\n", encoding="utf-8")
    origin = (worktree / "src" / "python" / "hw_genie" / "__init__.py").resolve()

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: origin,
    )
    names = _checks_by_name(checks)

    assert "worktree .env" not in names
    assert "worktree .envrc" not in names
    assert names["hw-genie 実行元"].status == "ok"


def test_collect_checks_worktree_envrc_hint_uses_main_envrc_without_copy_envrc(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    (worktree / "copy.envrc").unlink()
    (main / ".envrc").write_text("# main envrc\n", encoding="utf-8")

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert names["worktree .envrc"].status == "info"
    assert "setup_worktree.sh" in names["worktree .envrc"].hint


def test_collect_checks_rejects_import_origin_in_worktree_venv(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    origin = (
        worktree / ".venv" / "lib" / "python3.15" / "site-packages" / "hw_genie" / "__init__.py"
    ).resolve()

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: origin,
    )
    names = _checks_by_name(checks)

    assert names["hw-genie 実行元"].status == "error"
    assert "この worktree の src/python 以外のソース" in names["hw-genie 実行元"].message
    assert str(origin) in names["hw-genie 実行元"].message


def test_collect_checks_reports_shared_worktree_venv_symlink(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    (main / ".venv").mkdir()
    (worktree / ".venv").symlink_to(main / ".venv")

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert names["worktree .venv"].status == "error"
    assert "シンボリックリンク" in names["worktree .venv"].message
    assert "unlink .venv" in names["worktree .venv"].hint


def test_collect_checks_reports_non_directory_worktree_venv(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    (worktree / ".venv").write_text("not a directory\n", encoding="utf-8")

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert names["worktree .venv"].status == "error"
    assert "ディレクトリではない" in names["worktree .venv"].message
    assert "シンボリックリンク" not in names["worktree .venv"].message
    assert "unlink .venv" in names["worktree .venv"].hint


def test_collect_checks_falls_back_to_database_module_origin(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    fallback_origin = (
        worktree / "src" / "python" / "hw_genie" / "core" / "database.py"
    ).resolve()
    requested: list[str] = []

    def origin_for(name: str) -> Path | None:
        requested.append(name)
        if name == "hw_genie.core.database":
            return fallback_origin
        return None

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=origin_for,
    )
    names = _checks_by_name(checks)

    assert requested == ["hw_genie", "hw_genie.core.database"]
    assert names["hw-genie 実行元"].status == "ok"
    assert str(fallback_origin) in names["hw-genie 実行元"].message


def test_collect_checks_reports_undeterminable_worktree_origin_when_db_module_available(
    tmp_path, monkeypatch
):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert names["hw-genie DB モジュール"].status == "ok"
    assert names["hw-genie 実行元"].status == "error"
    assert "ファイルパスを特定できない" in names["hw-genie 実行元"].message


def test_collect_checks_skips_origin_check_when_db_module_unavailable(tmp_path, monkeypatch):
    module = _doctor(monkeypatch)
    main, worktree = _make_linked_worktree_fixture(tmp_path)
    module_calls: list[str] = []

    def module_available(name: str) -> bool:
        module_calls.append(name)
        return name != "hw_genie.core.database"

    checks = module.collect_checks(
        root=worktree,
        env=_local_env(worktree),
        module_check=module_available,
        module_origin_check=lambda name: None,
    )
    names = _checks_by_name(checks)

    assert names["hw-genie DB モジュール"].status == "error"
    assert "hw-genie 実行元" not in names
    assert module_calls.count("hw_genie.core.database") == 1
