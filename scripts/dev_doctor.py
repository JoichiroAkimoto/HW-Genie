#!/usr/bin/env python3
"""ローカル開発環境の状態を確認する doctor スクリプト。

外部依存を import せずに起動できるよう、依存の有無は実際の import 成否で調べる。
失敗時は次に実行すべきコマンドを hint として表示する。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_PYTHON = (3, 15)
RECOMMENDED_PYTHON = (3, 15, 3)
RECOMMENDED_PYTHON_LABEL = ".".join(str(part) for part in RECOMMENDED_PYTHON)
# 配布名はルート pyproject.toml の dependency-groups.ci とテストで一致を固定する。
CI_MODULES = (
    ("google.genai", "google-genai"),
    ("unidiff", "unidiff"),
)
# 配布名はルート pyproject.toml の dependency-groups.dev とテストで一致を固定する。
DEV_MODULES = (
    ("pytest", "pytest"),
    ("pytest_mock", "pytest-mock"),
    ("pytest_cov", "pytest-cov"),
    ("xdist", "pytest-xdist"),
    ("ruff", "ruff"),
    ("yaml", "pyyaml"),
    ("mypy", "mypy"),
    ("httpx", "httpx"),
    ("httpx2", "httpx2"),
)
# 配布名は src/python/pyproject.toml の project.dependencies とテストで一致を固定する。
RUNTIME_MODULES = (
    ("requests", "requests"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("sqlalchemy", "sqlalchemy"),
    ("rich", "rich"),
    ("ijson", "ijson"),
    ("turso", "pyturso"),
    ("turso_serverless", "turso-serverless"),
)
# .env.example の DB / Turso 関連キー。キー一覧はテストで .env.example と集合一致することを検証する。
DEPENDENCY_ENV_KEYS = (
    "DATABASE_URL",
    "TURSO_SYNC_URL",
    "TURSO_AUTH_TOKEN",
    "TURSO_REMOTE_ONLY",
    "TURSO_WRITE_REMOTE",
    "TURSO_READ_REMOTE",
    "TURSO_SYNC_INTERVAL",
    "TURSO_SYNC_ON_CONNECT",
)

CheckStatus = Literal["ok", "info", "error"]

# standalone スクリプト（外部依存なしで起動する）のため hw_genie.core.client は
# import せず、表示に必要な Emojis 相当の値だけをここに持つ。
ICONS = {"ok": "✅", "info": "ℹ️", "error": "❌"}

# database.mask_sensitive を import できない場合のフォールバック。
_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+._-]*://)([^/\s@]+)@")
_TOKEN_RE = re.compile(r"(auth_token=|authToken=)\S+", re.IGNORECASE)


@dataclass(frozen=True)
class Check:
    name: str
    status: CheckStatus
    message: str
    hint: str | None = None


def _current_python_version() -> tuple[int, int, int]:
    return (sys.version_info[0], sys.version_info[1], sys.version_info[2])


def _module_import_error(module_name: str) -> str | None:
    """``module_name`` を実際に import し、失敗時の例外内容を返す。"""
    try:
        importlib.import_module(module_name)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _module_available(module_name: str) -> bool:
    return _module_import_error(module_name) is None


def _module_origin(module_name: str) -> Path | None:
    """import されるモジュールのファイルパスを返す（取得できなければ None）。"""
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ValueError):
        return None
    origin = getattr(spec, "origin", None) if spec is not None else None
    if not origin or origin in {"built-in", "frozen"}:
        return None
    try:
        return Path(origin).resolve()
    except OSError:
        return None


def _linked_worktree_main_root(root: Path) -> Path | None:
    """linked worktree なら標準レイアウトから main worktree のルートを返す。

    ``.git`` が ``gitdir: <main>/.git/worktrees/<name>`` を指す場合のみ対象にする。
    submodule（``<main>/.git/modules/<name>``）や separate git dir は None。
    """
    marker = root / ".git"
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.strip().splitlines()
    if not lines:
        return None
    first_line = lines[0].strip()
    if not first_line.startswith("gitdir:"):
        return None
    gitdir = Path(first_line.removeprefix("gitdir:").strip())
    if not gitdir.is_absolute():
        gitdir = root / gitdir
    try:
        gitdir = gitdir.resolve(strict=False)
    except OSError:
        return None
    if gitdir.parent.name != "worktrees":
        return None
    common_dir = gitdir.parent.parent
    if common_dir.name != ".git":
        return None
    main_root = common_dir.parent
    if not main_root.is_dir():
        return None
    return main_root


def _uv_version(env: Mapping[str, str] | None = None) -> str | None:
    current_env = os.environ if env is None else env
    path = current_env.get("PATH", "")
    if not path:
        return None
    executable = shutil.which("uv", path=path)
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=dict(current_env),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or result.stderr.strip() or "uv"


def _uv_python_available(version: str, env: Mapping[str, str] | None = None) -> bool | None:
    """uv が指定 Python 版を find できるか。uv 自体が無ければ None。

    cwd は常にリポジトリルートに固定し、呼び出し元のディレクトリや
    .python-version に左右されないようにする（リポジトリの .venv は
    uv の探索対象になる）。
    """
    current_env = os.environ if env is None else env
    path = current_env.get("PATH", "")
    if not path:
        return None
    executable = shutil.which("uv", path=path)
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "python", "find", "--no-project", version],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            cwd=ROOT,
            env=dict(current_env),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _parse_dotenv(path: Path) -> dict[str, str]:
    """`.env` の KEY=VALUE を読む。

    database.ensure_env_loaded() と同じくコメント・空行を無視し、`export`
    接頭辞や引用符には対応しない（キー・値とも前後の空白だけ除く）。
    環境変数として設定できない空キーや NUL を含むキー/値は ValueError にする。
    """
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key:
                raise ValueError(f"{line_number} 行目: 環境変数名が空です")
            if "\x00" in key:
                raise ValueError(f"{line_number} 行目: 環境変数名に NUL 文字は使えません")
            if "\x00" in value:
                raise ValueError(f"{line_number} 行目: 値に NUL 文字は使えません")
            values[key] = value
    return values


def _database_config(env: Mapping[str, str]) -> tuple[str, Mapping[str, Any]]:
    from hw_genie.core.database import build_database_config

    return build_database_config(env)


def _write_database_config(env: Mapping[str, str]) -> tuple[str, Mapping[str, Any]]:
    from hw_genie.core.database import build_write_database_config

    return build_write_database_config(env)


@contextlib.contextmanager
def _database_root_scope(root: Path) -> Iterator[None]:
    """database の相対パス解決を ``root`` 基準に揃える（単一プロセス内で一時的に）。"""
    from hw_genie.core import database

    original_root = database.PKG_ROOT
    if Path(original_root).resolve() == root.resolve():
        yield
        return
    original_db_path = database.DEFAULT_DB_PATH
    original_db_url = database.DEFAULT_DB_URL
    original_env_path = database.env_path
    database.PKG_ROOT = str(root)
    database.DEFAULT_DB_PATH = str(root / "data" / "hw_genie.db")
    database.DEFAULT_DB_URL = f"sqlite:///{database.DEFAULT_DB_PATH}"
    database.env_path = str(root / ".env")
    try:
        yield
    finally:
        database.PKG_ROOT = original_root
        database.DEFAULT_DB_PATH = original_db_path
        database.DEFAULT_DB_URL = original_db_url
        database.env_path = original_env_path


@contextlib.contextmanager
def _isolated_database_warning_state() -> Iterator[None]:
    """database の警告 dedupe 状態を退避・リセットし、終了時に復元する。"""
    from hw_genie.core import database

    original_params = set(database._warned_unsupported_query_params)
    original_fallback = database._warned_read_remote_fallback
    original_intervals = set(database._invalid_sync_interval_warned)
    database._warned_unsupported_query_params.clear()
    database._warned_read_remote_fallback = False
    database._invalid_sync_interval_warned.clear()
    try:
        yield
    finally:
        database._warned_unsupported_query_params.clear()
        database._warned_unsupported_query_params.update(original_params)
        database._warned_read_remote_fallback = original_fallback
        database._invalid_sync_interval_warned.clear()
        database._invalid_sync_interval_warned.update(original_intervals)


@contextlib.contextmanager
def _capture_database_warnings() -> Iterator[list[str]]:
    messages: list[str] = []
    logger = logging.getLogger("hw_genie.core.database")
    previous_propagate = logger.propagate

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = _Capture(level=logging.WARNING)
    logger.addHandler(handler)
    logger.propagate = False
    try:
        yield messages
    finally:
        logger.removeHandler(handler)
        logger.propagate = previous_propagate


def _is_remote_only_db_url(db_url: str) -> bool:
    scheme = db_url.split(":", 1)[0].strip().lower()
    return scheme == "sqlite+turso_remote"


def _resolve_local_db_path(db_url: str) -> Path | None:
    """database と同じ規則でローカル DB ファイルパスを解決する。

    リモート専用接続（``sqlite+turso_remote``）はローカル DB ファイルを
    持たないため ``None`` を返す。
    """
    from hw_genie.core.database import (
        _LOCAL_SQLITE_SCHEMES,
        _is_memory_database_url,
        _resolve_local_db_path as database_resolve,
    )

    if _is_remote_only_db_url(db_url):
        return None
    try:
        resolved = database_resolve(db_url)
    except ValueError:
        scheme = urllib.parse.urlsplit(db_url).scheme.lower()
        if scheme in _LOCAL_SQLITE_SCHEMES and _is_memory_database_url(db_url, assume_uri_if_missing=True):
            return None
        raise
    text = str(resolved)
    # 正規化済みの絶対 SQLite URL は先頭が "//" になるため単一スラッシュへ揃える。
    if text.startswith("//"):
        text = "/" + text.lstrip("/")
    return Path(text)


def _is_writable(path: Path) -> bool:
    if path.is_dir():
        return os.access(path, os.W_OK | os.X_OK)
    return os.access(path, os.R_OK | os.W_OK)


def _redact_secrets(message: str, env: Mapping[str, str]) -> str:
    try:
        from hw_genie.core.database import mask_sensitive
    except Exception:
        message = _USERINFO_RE.sub(r"\1***@", message)
        message = _TOKEN_RE.sub(r"\1***", message)
    else:
        message = mask_sensitive(message)

    secret = env.get("TURSO_AUTH_TOKEN", "").strip()
    if secret:
        variants = {
            secret,
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret, safe=""),
        }
        for variant in sorted(variants, key=len, reverse=True):
            if not variant:
                continue
            # 短いトークンが `auth_token=` などのキー名の一部を壊さないよう、
            # トークン文字の境界でだけ置換する。
            pattern = r"(?<![A-Za-z0-9_])" + re.escape(variant) + r"(?![A-Za-z0-9_])"
            message = re.sub(pattern, "***", message, flags=re.IGNORECASE)
    return message


def _remote_requires_auth_token(args: Mapping[str, Any]) -> bool:
    """リモート DB に認証トークンが必須か（doctor 独自の認証チェック）。

    database._parse_remote_target はループバック http://（localhost /
    127.0.0.1 / ::1）のみを許可し、その接続はトークンなしでも成立する
    （非ループバック http:// は設定エラー）。一方 database.py の設定構築は
    https / libsql のリモート URL にトークンがなくても通すため、doctor が
    独立して「ループバック http 以外のリモート URL は auth_token 必須」と
    判定する。
    """
    remote_url = args.get("remote_url")
    if not remote_url:
        return False
    token = args.get("auth_token")
    if token is not None and str(token).strip():
        return False
    return urllib.parse.urlsplit(str(remote_url)).scheme.lower() != "http"


def _db_config_error_check(exc: Exception, env: Mapping[str, str], *, stage: str) -> Check:
    detail = _redact_secrets(f"{type(exc).__name__}: {exc}", env)
    if isinstance(exc, ImportError):
        return Check(
            "DB 依存",
            "error",
            f"hw_genie.core.database を import できない: {detail}",
            "uv sync --locked --group ci",
        )
    if isinstance(exc, OSError):
        return Check(
            "DB ファイル",
            "error",
            f"DB ファイルを読み込めない: {detail}",
            "DATABASE_URL のパスと権限を確認",
        )
    if isinstance(exc, ValueError):
        if stage == "resolve":
            return Check(
                "DB パス",
                "error",
                f"DB パスを解決できない: {detail}",
                "DATABASE_URL の SQLite file URI 形式とパスを確認",
            )
        return Check(
            "DB 設定エラー",
            "error",
            f"DB 設定が不正: {detail}",
            ".env.example の URL 形式を確認",
        )
    return Check(
        "DB 設定エラー",
        "error",
        f"DB 設定を解決できない: {detail}",
        ".env.example の設定を確認",
    )


def _check_data_path(
    db_path: Path,
    writable: Callable[[Path], bool] = _is_writable,
    *,
    name: str = "data/",
) -> Check:
    target = db_path
    if target.is_symlink() and not target.exists():
        return Check(
            name,
            "error",
            f"シンボリックリンクの参照先が存在しない: {target}",
            "DB パスのシンボリックリンクの参照先を確認",
        )
    if target.exists():
        if not target.is_file():
            return Check(
                name,
                "error",
                f"通常ファイルではない: {target}",
                "DB パスの対象を確認",
            )
        try:
            resolved = target.resolve(strict=True)
        except OSError as exc:
            return Check(
                name,
                "error",
                f"パスを解決できない: {target}（{type(exc).__name__}: {exc}）",
                "DB パスのシンボリックリンクと権限を確認",
            )
        parent = resolved.parent
        if not writable(resolved) or not writable(parent):
            return Check(
                name,
                "error",
                f"書き込み不能: {target}（実体: {resolved}）",
                "DB ファイルと参照先の親ディレクトリの権限を確認",
            )
        if resolved != target:
            return Check(name, "ok", f"書き込み可能: {target}（実体: {resolved}）")
        return Check(name, "ok", f"書き込み可能: {target}")

    parent = target.parent
    if parent.exists():
        if not parent.is_dir():
            return Check(
                name,
                "error",
                f"親パスがディレクトリではない: {parent}",
                f"対象: {target}",
            )
        if not writable(parent):
            return Check(
                name,
                "error",
                f"書き込み不能: {parent}（対象: {target}）",
                "親ディレクトリの権限を確認",
            )
        return Check(
            name,
            "info",
            f"未作成（初回起動時に自動作成）: {target}",
        )

    ancestor = parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        if ancestor.is_symlink():
            return Check(
                name,
                "error",
                f"シンボリックリンクの参照先が存在しない: {ancestor}（対象: {target}）",
                "DB パスのシンボリックリンクの参照先を確認",
            )
        ancestor = ancestor.parent
    if not ancestor.is_dir() or not writable(ancestor):
        return Check(
            name,
            "error",
            f"書き込み不能: {ancestor}（対象: {target}）",
            "親ディレクトリの権限を確認",
        )
    return Check(name, "info", f"未作成（初回起動時に自動作成）: {target}")


def _worktree_checks(root: Path, linked_main: Path | None, env_path: Path) -> list[Check]:
    if linked_main is None:
        return []
    checks: list[Check] = []
    if not env_path.exists() and not env_path.is_symlink() and (linked_main / ".env").is_file():
        checks.append(
            Check(
                "worktree .env",
                "info",
                f"main worktree に .env があるが、この worktree に .env がない: {env_path}",
                "scripts/setup_worktree.sh を実行（main worktree の .env を symlink で共有）",
            )
        )
    envrc_path = root / ".envrc"
    if (
        not envrc_path.exists()
        and not envrc_path.is_symlink()
        and ((linked_main / ".envrc").is_file() or (root / "copy.envrc").is_file())
    ):
        checks.append(
            Check(
                "worktree .envrc",
                "info",
                "なし（direnv を使う場合は作成する）",
                "scripts/setup_worktree.sh を実行（main worktree の .envrc または copy.envrc をコピー）",
            )
        )
    venv_path = root / ".venv"
    if venv_path.is_symlink():
        checks.append(
            Check(
                "worktree .venv",
                "error",
                f"シンボリックリンクになっている（main worktree の .venv を共有しない）: {venv_path}",
                "unlink .venv してから scripts/setup_worktree.sh を実行し worktree 専用の .venv を作成",
            )
        )
    elif venv_path.exists() and not venv_path.is_dir():
        checks.append(
            Check(
                "worktree .venv",
                "error",
                f"ディレクトリではない: {venv_path}",
                "unlink .venv してから scripts/setup_worktree.sh を実行し worktree 専用の .venv を作成",
            )
        )
    return checks


def collect_checks(
    root: Path = ROOT,
    env: Mapping[str, str] | None = None,
    *,
    module_check: Callable[[str], bool] | None = None,
    module_origin_check: Callable[[str], Path | None] | None = None,
    uv_check: Callable[[Mapping[str, str] | None], str | None] | None = None,
    uv_python_check: Callable[[str, Mapping[str, str] | None], bool | None] | None = None,
    database_config: Callable[[Mapping[str, str]], tuple[str, Mapping[str, Any]]] | None = None,
    write_database_config: Callable[[Mapping[str, str]], tuple[str, Mapping[str, Any]]] | None = None,
    resolve_local_db_path: Callable[[str], Path | None] | None = None,
    is_writable: Callable[[Path], bool] | None = None,
    python_version: tuple[int, int, int] | None = None,
) -> list[Check]:
    checks: list[Check] = []
    current_env = os.environ if env is None else env
    check_module = _module_available if module_check is None else module_check
    get_module_origin = _module_origin if module_origin_check is None else module_origin_check
    get_uv_version = _uv_version if uv_check is None else uv_check
    check_uv_python = _uv_python_available if uv_python_check is None else uv_python_check
    build_config = _database_config if database_config is None else database_config
    build_write_config = _write_database_config if write_database_config is None else write_database_config
    resolve_db_path = _resolve_local_db_path if resolve_local_db_path is None else resolve_local_db_path
    writable = _is_writable if is_writable is None else is_writable
    linked_main_root = _linked_worktree_main_root(root)

    actual_python = _current_python_version() if python_version is None else python_version
    actual_python_label = ".".join(str(v) for v in actual_python)
    if tuple(actual_python[:2]) == REQUIRED_PYTHON:
        checks.append(Check("Python", "ok", actual_python_label))
    else:
        checks.append(
            Check(
                "Python",
                "error",
                f"{actual_python_label}（{REQUIRED_PYTHON[0]}.{REQUIRED_PYTHON[1]} 系が必要）",
                "古い .venv を削除して uv sync --locked --group ci（make setup）を実行し make doctor を再実行",
            )
        )

    if tuple(actual_python) == RECOMMENDED_PYTHON:
        checks.append(
            Check(
                f"Python {RECOMMENDED_PYTHON_LABEL}",
                "ok",
                RECOMMENDED_PYTHON_LABEL,
            )
        )
    else:
        available = check_uv_python(RECOMMENDED_PYTHON_LABEL, current_env)
        if available is True:
            checks.append(
                Check(
                    f"Python {RECOMMENDED_PYTHON_LABEL}",
                    "ok",
                    "uv で利用可能",
                )
            )
        elif available is False:
            checks.append(
                Check(
                    f"Python {RECOMMENDED_PYTHON_LABEL}",
                    "error",
                    f"利用できない（実行中 {actual_python_label}）",
                    f"uv python install {RECOMMENDED_PYTHON_LABEL} を実行",
                )
            )
        else:
            checks.append(
                Check(
                    f"Python {RECOMMENDED_PYTHON_LABEL}",
                    "info",
                    f"uv がないため利用可否を確認できない（実行中 {actual_python_label}）",
                    f"uv python install {RECOMMENDED_PYTHON_LABEL}",
                )
            )

    uv_version = get_uv_version(current_env)
    if uv_version is None:
        checks.append(
            Check(
                "uv",
                "error",
                "コマンドが見つからないか実行できない",
                "https://docs.astral.sh/uv/getting-started/installation/",
            )
        )
    else:
        checks.append(Check("uv", "ok", uv_version))

    db_module_available = check_module("hw_genie.core.database")
    if db_module_available:
        checks.append(Check("hw-genie DB モジュール", "ok", "hw_genie.core.database を import 可能"))
    else:
        checks.append(
            Check(
                "hw-genie DB モジュール",
                "error",
                "hw_genie.core.database を import できない",
                "uv sync --locked --group ci",
            )
        )

    missing_ci = [dist for module, dist in CI_MODULES if not check_module(module)]
    if missing_ci:
        checks.append(
            Check(
                "CI 依存",
                "error",
                f"不足: {', '.join(missing_ci)}",
                "uv sync --locked --group ci",
            )
        )
    else:
        checks.append(Check("CI 依存", "ok", "google-genai / unidiff が利用可能"))

    missing_dev = [dist for module, dist in DEV_MODULES if not check_module(module)]
    if missing_dev:
        checks.append(
            Check(
                "開発依存",
                "error",
                f"不足: {', '.join(missing_dev)}",
                "uv sync --locked --group ci",
            )
        )
    else:
        checks.append(
            Check(
                "開発依存",
                "ok",
                "pytest / ruff / mypy / pyyaml / httpx などが利用可能",
            )
        )

    missing_runtime = [dist for module, dist in RUNTIME_MODULES if not check_module(module)]
    if missing_runtime:
        checks.append(
            Check(
                "実行依存",
                "error",
                f"不足: {', '.join(missing_runtime)}",
                "uv sync --locked --group ci",
            )
        )
    else:
        checks.append(Check("実行依存", "ok", "requests / fastapi / rich などが利用可能"))

    if linked_main_root is not None:
        module_origin = get_module_origin("hw_genie")
        if module_origin is None:
            module_origin = get_module_origin("hw_genie.core.database")
        if module_origin is not None:
            src_root = root.resolve() / "src" / "python"
            if module_origin.is_relative_to(src_root):
                checks.append(Check("hw-genie 実行元", "ok", str(module_origin)))
            else:
                checks.append(
                    Check(
                        "hw-genie 実行元",
                        "error",
                        f"この worktree の src/python 以外のソースを指している: {module_origin}",
                        "worktree 専用の .venv を作成し直す（main の .venv を共有しない）: scripts/setup_worktree.sh を実行",
                    )
                )
        elif db_module_available:
            checks.append(
                Check(
                    "hw-genie 実行元",
                    "error",
                    "hw_genie のファイルパスを特定できない",
                    "worktree 専用の .venv を作成し直す（main の .venv を共有しない）: scripts/setup_worktree.sh を実行",
                )
            )

    env_path = root / ".env"
    checks.extend(_worktree_checks(root, linked_main_root, env_path))
    dotenv: dict[str, str] = {}
    env_error: str | None = None
    env_error_message = ""
    if env_path.is_symlink() and not env_path.exists():
        env_error = f"シンボリックリンクの参照先が存在しない: {env_path}"
        env_error_message = env_error
    elif env_path.exists() and not env_path.is_file():
        env_error = f"通常ファイルではない: {env_path}"
        env_error_message = env_error
    else:
        try:
            dotenv = _parse_dotenv(env_path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            env_error = f"{type(exc).__name__}: {exc}"
            env_error_message = f"読み込めない: {env_error}"
    if env_error is not None:
        checks.append(
            Check(
                ".env",
                "error",
                env_error_message,
                ".env のパス・権限・文字コード（UTF-8）・KEY=VALUE 形式を確認",
            )
        )
        unconfirmed = ".env を修正するまで確認できない"
        checks.append(Check("DB 設定", "info", unconfirmed))
        checks.append(Check("Turso 認証", "info", unconfirmed))
        checks.append(Check("data/", "info", unconfirmed))
        checks.append(Check("data/ (write)", "info", unconfirmed))
        return checks
    if env_path.is_file():
        checks.append(Check(".env", "ok", str(env_path)))
    else:
        checks.append(
            Check(
                ".env",
                "info",
                "なし（ローカル SQLite のみなら不要）",
            )
        )

    effective = dict(current_env)
    effective.update(dotenv)
    configured = [key for key in DEPENDENCY_ENV_KEYS if effective.get(key, "").strip()]
    if configured:
        checks.append(Check("DB 設定", "info", f"設定済み: {', '.join(configured)}"))
    else:
        checks.append(Check("DB 設定", "info", "未設定（既定のローカル SQLite を使用）"))

    read_url: str | None = None
    read_args: Mapping[str, Any] = {}
    write_url: str | None = None
    write_args: Mapping[str, Any] = {}
    read_path: Path | None = None
    write_path: Path | None = None
    read_resolved = False
    write_resolved = False
    write_is_read = False
    config_checks: list[Check] = []

    with _capture_database_warnings() as warning_messages:
        try:
            with _isolated_database_warning_state(), _database_root_scope(root):
                try:
                    read_url, read_args = build_config(effective)
                except Exception as exc:
                    config_checks.append(_db_config_error_check(exc, effective, stage="build"))
                else:
                    try:
                        read_path = resolve_db_path(read_url)
                        read_resolved = True
                    except Exception as exc:
                        config_checks.append(_db_config_error_check(exc, effective, stage="resolve"))
                    try:
                        write_url, write_args = build_write_config(effective)
                    except Exception as exc:
                        config_checks.append(_db_config_error_check(exc, effective, stage="write"))
                    else:
                        write_is_read = write_url == read_url and dict(write_args) == dict(read_args)
                        if write_is_read:
                            write_path = read_path
                            write_resolved = read_resolved
                        else:
                            try:
                                write_path = resolve_db_path(write_url)
                                write_resolved = True
                            except Exception as exc:
                                config_checks.append(_db_config_error_check(exc, effective, stage="resolve"))
                try:
                    from hw_genie.core.database import _env_true, _parse_sync_interval
                except Exception:
                    pass
                else:
                    if not _env_true(effective, "TURSO_REMOTE_ONLY"):
                        _parse_sync_interval(effective.get("TURSO_SYNC_INTERVAL"))
        except Exception as exc:
            if not config_checks:
                config_checks.append(_db_config_error_check(exc, effective, stage="build"))

    if warning_messages:
        checks.append(
            Check(
                "DB 設定値",
                "error",
                _redact_secrets("; ".join(warning_messages), effective),
                ".env.example の設定値を確認",
            )
        )
    checks.extend(config_checks)

    if read_url is None:
        checks.append(
            Check(
                "Turso 認証",
                "info",
                "DB 設定を解決できないため確認できない",
            )
        )
    else:
        configs = [read_args]
        if write_url is not None:
            configs.append(write_args)
        if any(_remote_requires_auth_token(args) for args in configs):
            checks.append(
                Check(
                    "Turso 認証",
                    "error",
                    "リモート DB が設定されているが TURSO_AUTH_TOKEN がない",
                    ".env.example を確認して TURSO_AUTH_TOKEN または URL の auth_token を設定",
                )
            )
        else:
            checks.append(Check("Turso 認証", "ok", "問題なし"))

    if read_url is None:
        checks.append(
            Check(
                "data/",
                "info",
                "DB 設定を解決できないため対象パスを確認できない",
            )
        )
    elif not read_resolved:
        checks.append(
            Check(
                "data/",
                "info",
                "DB パスを解決できないため対象パスを確認できない",
            )
        )
    elif read_path is None:
        if read_url is not None and _is_remote_only_db_url(read_url):
            checks.append(
                Check(
                    "data/",
                    "info",
                    "リモート専用接続（TURSO_REMOTE_ONLY=true）のためローカルファイルなし（Turso へ直接 HTTP 接続）",
                )
            )
        else:
            checks.append(Check("data/", "info", "インメモリ DB のためローカルファイルなし"))
    else:
        checks.append(_check_data_path(read_path, writable))

    if write_url is not None and not write_is_read:
        if not write_resolved:
            checks.append(
                Check(
                    "data/ (write)",
                    "info",
                    "DB パスを解決できないため対象パスを確認できない",
                )
            )
        elif write_path is None:
            if _is_remote_only_db_url(write_url):
                checks.append(
                    Check(
                        "data/ (write)",
                        "info",
                        "リモート専用接続（TURSO_REMOTE_ONLY=true）のためローカルファイルなし（Turso へ直接 HTTP 接続）",
                    )
                )
            else:
                checks.append(
                    Check(
                        "data/ (write)",
                        "info",
                        "インメモリ DB のためローカルファイルなし",
                    )
                )
        else:
            checks.append(_check_data_path(write_path, writable, name="data/ (write)"))
    elif read_url is not None and write_url is None:
        checks.append(
            Check(
                "data/ (write)",
                "info",
                "書き込み DB 設定を解決できないため対象パスを確認できない",
            )
        )

    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="JSON で出力する")
    args = parser.parse_args(argv)

    checks = collect_checks()
    if args.json:
        print(json.dumps([asdict(check) for check in checks], ensure_ascii=False, indent=2))
    else:
        for check in checks:
            print(f"{ICONS[check.status]} {check.name}: {check.message}")
            if check.hint:
                print(f"   → {check.hint}")

    return 1 if any(check.status == "error" for check in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
