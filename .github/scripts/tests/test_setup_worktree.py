"""scripts/setup_worktree.sh のテスト。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "setup_worktree.sh"

FAKE_UV_BODY = (
    'echo "uv $*" >> "$FAKE_LOG"\n'
    'if [ "$1" = "sync" ]; then\n'
    '  if [ "${FAKE_UV_FAIL_SYNC:-0}" = "1" ]; then\n'
    "    exit 1\n"
    "  fi\n"
    "  exit 0\n"
    "fi\n"
    'if [ "$1" = "run" ]; then\n'
    '  if [ -n "${FAKE_UV_RUN_EXIT:-}" ]; then\n'
    '    exit "$FAKE_UV_RUN_EXIT"\n'
    "  fi\n"
    "  shift\n"
    '  while [ "$#" -gt 0 ] && [ "$1" != "python" ]; do\n'
    "    shift\n"
    "  done\n"
    '  if [ "$#" -eq 0 ]; then\n'
    "    exit 1\n"
    "  fi\n"
    "  shift\n"
    '  exec "${FAKE_PYTHON:-python3}" "$@"\n'
    "fi\n"
    "exit 0\n"
)


def _run_git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _make_repositories(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    (main / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, main / "scripts" / "setup_worktree.sh")
    (main / "copy.envrc").write_text("# template envrc\n", encoding="utf-8")
    fake_package = main / "src" / "python" / "hw_genie"
    fake_package.mkdir(parents=True)
    (fake_package / "__init__.py").write_text("", encoding="utf-8")
    _run_git("init", "-b", "main", cwd=main)
    _run_git("config", "user.email", "test@example.com", cwd=main)
    _run_git("config", "user.name", "Test User", cwd=main)
    _run_git("add", ".", cwd=main)
    _run_git("commit", "-m", "init", cwd=main)
    worktree = tmp_path / "wt"
    _run_git("worktree", "add", "-b", "feature", str(worktree), cwd=main)
    return main, worktree


def _write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _make_fake_tools(tmp_path: Path) -> tuple[Path, Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    _write_executable(
        fake_bin / "direnv",
        'echo "direnv $*" >> "$FAKE_LOG"\n'
        'if [ "$1" = "allow" ]; then\n'
        '  if [ "${FAKE_DIRENV_FAIL_ALLOW:-0}" = "1" ]; then\n'
        "    exit 1\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "exec" ]; then\n'
        "  shift 2\n"
        '  exec "$@"\n'
        "fi\n"
        "exit 0\n",
    )
    _write_executable(fake_bin / "uv", FAKE_UV_BODY)
    return fake_bin, log


def _make_restricted_bin(tmp_path: Path) -> Path:
    restricted_bin = tmp_path / "restricted-bin"
    restricted_bin.mkdir()
    for name in ("bash", "git", "sed", "cp", "ln", "pwd", "env"):
        executable = shutil.which(name)
        assert executable is not None
        (restricted_bin / name).symlink_to(executable)
    (restricted_bin / "python3").symlink_to(sys.executable)
    return restricted_bin


def _run_setup(
    worktree: Path,
    tmp_path: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
    fake_bin: Path | None = None,
    log: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if fake_bin is None or log is None:
        fake_bin, log = _make_fake_tools(tmp_path)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_LOG"] = str(log)
    env["FAKE_PYTHON"] = sys.executable
    env["PYTHONPATH"] = str(worktree / "src" / "python")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(worktree / "scripts" / "setup_worktree.sh"), *args],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return log.read_text(encoding="utf-8").splitlines()


def test_setup_worktree_links_env_copies_envrc_and_syncs(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("DATABASE_URL=sqlite:///./data/hw_genie.db\n", encoding="utf-8")
    (main / ".envrc").write_text("# custom main envrc\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 0, result.stderr
    env_path = worktree / ".env"
    assert env_path.is_symlink()
    assert env_path.resolve() == (main / ".env").resolve()
    assert (worktree / ".envrc").read_text(encoding="utf-8") == "# custom main envrc\n"
    calls = _calls(tmp_path / "calls.log")
    resolved_worktree = worktree.resolve()
    assert "direnv allow ." in calls
    assert f"direnv exec {resolved_worktree} uv sync --locked --group ci" in calls
    assert any(
        call.startswith(f"direnv exec {resolved_worktree} uv run --locked --group ci python -c")
        for call in calls
    )
    assert "完了:" in result.stdout


def test_setup_worktree_copy_env_creates_independent_file(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path, "--copy-env")

    assert result.returncode == 0, result.stderr
    env_path = worktree / ".env"
    assert not env_path.is_symlink()
    assert env_path.read_text(encoding="utf-8") == "SECRET=main\n"
    env_path.write_text("SECRET=worktree\n", encoding="utf-8")
    assert (main / ".env").read_text(encoding="utf-8") == "SECRET=main\n"


def test_setup_worktree_falls_back_to_copy_envrc(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 0, result.stderr
    assert (worktree / ".envrc").read_text(encoding="utf-8") == "# template envrc\n"


def test_setup_worktree_does_not_overwrite_existing_env_and_envrc(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (main / ".envrc").write_text("# main\n", encoding="utf-8")
    (worktree / ".env").write_text("SECRET=worktree\n", encoding="utf-8")
    (worktree / ".envrc").write_text("# worktree\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 0, result.stderr
    assert (worktree / ".env").read_text(encoding="utf-8") == "SECRET=worktree\n"
    assert not (worktree / ".env").is_symlink()
    assert (worktree / ".envrc").read_text(encoding="utf-8") == "# worktree\n"


def test_setup_worktree_warns_when_main_env_is_missing(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".envrc").write_text("# main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 0, result.stderr
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()
    assert "warning: main worktree に .env がない" in result.stderr
    assert (worktree / ".envrc").read_text(encoding="utf-8") == "# main\n"


def test_setup_worktree_no_sync_skips_uv(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path, "--no-sync")

    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path / "calls.log")
    assert all(not call.startswith("uv ") and " uv " not in call for call in calls)
    assert "--no-sync" in result.stdout


def test_setup_worktree_rejects_main_worktree(tmp_path):
    main = tmp_path / "main"
    (main / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, main / "scripts" / "setup_worktree.sh")
    (main / "copy.envrc").write_text("# template\n", encoding="utf-8")
    _run_git("init", "-b", "main", cwd=main)
    _run_git("config", "user.email", "test@example.com", cwd=main)
    _run_git("config", "user.name", "Test User", cwd=main)
    _run_git("add", ".", cwd=main)
    _run_git("commit", "-m", "init", cwd=main)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(main, tmp_path)

    assert result.returncode == 1
    assert "linked worktree で実行してください" in result.stderr
    assert not (main / ".env").is_symlink()


def test_setup_worktree_reports_import_source_mismatch(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(
        worktree,
        tmp_path,
        extra_env={"PYTHONPATH": str(main / "src" / "python")},
    )

    origin = (main / "src" / "python" / "hw_genie" / "__init__.py").resolve()
    assert result.returncode == 1
    assert f"hw-genie import: {origin}" in result.stdout
    assert "hw_genie がこの worktree の src/python 以外のソースを指しています" in result.stderr
    assert "hw_genie を import できません" not in result.stderr
    assert any("uv sync --locked --group ci" in call for call in _calls(tmp_path / "calls.log"))


def test_setup_worktree_reports_worktree_venv_origin_as_mismatch(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    site_packages = worktree / ".venv" / "lib" / "python3.15" / "site-packages"
    fake_package = site_packages / "hw_genie"
    fake_package.mkdir(parents=True)
    (fake_package / "__init__.py").write_text("", encoding="utf-8")

    result = _run_setup(
        worktree,
        tmp_path,
        extra_env={"PYTHONPATH": str(site_packages)},
    )

    origin = (fake_package / "__init__.py").resolve()
    assert result.returncode == 1
    assert f"hw-genie import: {origin}" in result.stdout
    assert "hw_genie がこの worktree の src/python 以外のソースを指しています" in result.stderr
    assert "hw_genie を import できません" not in result.stderr


@pytest.mark.parametrize("exit_code", ["2", "3"])
def test_setup_worktree_reports_generic_import_check_failure(tmp_path, exit_code):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(
        worktree,
        tmp_path,
        extra_env={"FAKE_UV_RUN_EXIT": exit_code},
    )

    assert result.returncode == 1
    assert f"hw_genie の import 元確認に失敗しました (exit {exit_code})" in result.stderr
    assert "hw_genie を import できません" not in result.stderr
    assert "src/python 以外のソースを指しています" not in result.stderr


def test_setup_worktree_reports_import_failure(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    broken = tmp_path / "broken"
    (broken / "hw_genie").mkdir(parents=True)
    (broken / "hw_genie" / "__init__.py").write_text(
        "raise ImportError('broken package')\n",
        encoding="utf-8",
    )

    result = _run_setup(
        worktree,
        tmp_path,
        extra_env={"PYTHONPATH": str(broken)},
    )

    assert result.returncode == 1
    assert "ImportError: broken package" in result.stderr
    assert "hw_genie を import できません" in result.stderr
    assert "src/python 以外のソースを指しています" not in result.stderr
    assert any("uv sync --locked --group ci" in call for call in _calls(tmp_path / "calls.log"))


def test_setup_worktree_rejects_dangling_env_symlink(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (worktree / ".env").symlink_to(tmp_path / "missing.env")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert "壊れたシンボリックリンク" in result.stderr
    assert (worktree / ".env").is_symlink()


def test_setup_worktree_rejects_dangling_envrc_symlink(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (worktree / ".envrc").symlink_to(tmp_path / "missing.envrc")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert "壊れたシンボリックリンク" in result.stderr
    assert (worktree / ".envrc").is_symlink()
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()


def test_setup_worktree_rejects_directory_envrc(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (worktree / ".envrc").mkdir()

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert ".envrc が通常ファイルではありません" in result.stderr
    assert (worktree / ".envrc").is_dir()
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()


def test_setup_worktree_rejects_venv_symlink(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (main / ".envrc").write_text("# main envrc\n", encoding="utf-8")
    (main / ".venv").mkdir()
    (worktree / ".venv").symlink_to(main / ".venv")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert "unlink .venv" in result.stderr
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()
    assert not (worktree / ".envrc").exists()
    calls = _calls(tmp_path / "calls.log")
    assert not any("uv sync" in call for call in calls)
    assert not any(call.startswith("direnv allow") for call in calls)


def test_setup_worktree_rejects_non_directory_venv(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (main / ".envrc").write_text("# main envrc\n", encoding="utf-8")
    (worktree / ".venv").write_text("not a directory\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert ".venv がディレクトリではありません" in result.stderr
    assert "unlink .venv" in result.stderr
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()
    assert not (worktree / ".envrc").exists()
    calls = _calls(tmp_path / "calls.log")
    assert not any("uv sync" in call for call in calls)
    assert not any(call.startswith("direnv allow") for call in calls)


def test_setup_worktree_no_sync_skips_venv_check(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (main / ".venv").mkdir()
    (worktree / ".venv").symlink_to(main / ".venv")

    result = _run_setup(worktree, tmp_path, "--no-sync")

    assert result.returncode == 0, result.stderr
    assert (worktree / ".env").is_symlink()
    assert "--no-sync" in result.stdout


def test_setup_worktree_rejects_bare_main_repository(tmp_path):
    source = tmp_path / "source"
    (source / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, source / "scripts" / "setup_worktree.sh")
    (source / "copy.envrc").write_text("# template envrc\n", encoding="utf-8")
    fake_package = source / "src" / "python" / "hw_genie"
    fake_package.mkdir(parents=True)
    (fake_package / "__init__.py").write_text("", encoding="utf-8")
    _run_git("init", "-b", "main", cwd=source)
    _run_git("config", "user.email", "test@example.com", cwd=source)
    _run_git("config", "user.name", "Test User", cwd=source)
    _run_git("add", ".", cwd=source)
    _run_git("commit", "-m", "init", cwd=source)
    bare = tmp_path / "bare.git"
    _run_git("clone", "--bare", str(source), str(bare), cwd=tmp_path)
    (bare / ".env").write_text("SECRET=bare\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    _run_git(
        f"--git-dir={bare}",
        "worktree",
        "add",
        "-b",
        "feature",
        str(worktree),
        "main",
        cwd=tmp_path,
    )

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 1
    assert "main worktree が bare リポジトリです" in result.stderr
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()
    assert not (worktree / ".envrc").exists()
    calls = _calls(tmp_path / "calls.log")
    assert not any(call.startswith("uv ") or " uv " in call for call in calls)


def test_setup_worktree_help_prints_usage(tmp_path):
    main, worktree = _make_repositories(tmp_path)

    result = _run_setup(worktree, tmp_path, "--help")

    assert result.returncode == 0
    assert "Usage:" in result.stdout


def test_setup_worktree_warns_when_envrc_source_missing(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (worktree / "copy.envrc").unlink()

    result = _run_setup(worktree, tmp_path)

    assert result.returncode == 0, result.stderr
    assert not (worktree / ".envrc").exists()
    assert "warning: .envrc の作成元が見つからない" in result.stderr


def test_setup_worktree_reports_direnv_allow_failure(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path, extra_env={"FAKE_DIRENV_FAIL_ALLOW": "1"})

    assert result.returncode == 1
    assert "direnv allow . に失敗しました" in result.stderr
    calls = _calls(tmp_path / "calls.log")
    assert "direnv allow ." in calls
    assert not any(call.startswith("direnv exec") for call in calls)


def test_setup_worktree_reports_uv_sync_failure(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")

    result = _run_setup(worktree, tmp_path, extra_env={"FAKE_UV_FAIL_SYNC": "1"})

    assert result.returncode == 1
    assert "uv sync --locked --group ci に失敗しました" in result.stderr
    calls = _calls(tmp_path / "calls.log")
    assert any("uv sync --locked --group ci" in call for call in calls)
    assert not any("uv run" in call for call in calls)


def test_setup_worktree_is_idempotent(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    (main / ".envrc").write_text("# main envrc\n", encoding="utf-8")

    first = _run_setup(worktree, tmp_path)
    assert first.returncode == 0, first.stderr
    env_link = worktree / ".env"
    envrc = worktree / ".envrc"
    assert env_link.is_symlink()
    envrc_inode = envrc.stat().st_ino

    second = _run_setup(worktree, tmp_path)

    assert second.returncode == 0, second.stderr
    assert env_link.is_symlink()
    assert env_link.resolve() == (main / ".env").resolve()
    assert envrc.stat().st_ino == envrc_inode
    assert envrc.read_text(encoding="utf-8") == "# main envrc\n"
    assert "ok: .env は既存のため変更しません" in second.stdout
    assert "ok: .envrc は既存のため変更しません" in second.stdout


def test_setup_worktree_rejects_unknown_option(tmp_path):
    main, worktree = _make_repositories(tmp_path)

    result = _run_setup(worktree, tmp_path, "--unknown")

    assert result.returncode == 2
    assert "不明な引数" in result.stderr


def test_setup_worktree_reports_when_no_runner_is_available(tmp_path):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    restricted_bin = _make_restricted_bin(tmp_path)
    env = os.environ.copy()
    env["PATH"] = str(restricted_bin)
    env["FAKE_LOG"] = str(tmp_path / "calls.log")

    result = subprocess.run(
        ["bash", str(worktree / "scripts" / "setup_worktree.sh")],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 1
    assert "direnv / uv / nix のいずれも利用できません" in result.stderr
    assert not (worktree / ".env").exists()
    assert not (worktree / ".env").is_symlink()
    assert not (worktree / ".envrc").exists()
    assert not (tmp_path / "calls.log").exists()


@pytest.mark.parametrize("tool", ["uv", "nix"])
def test_setup_worktree_without_direnv_uses_uv_or_nix(tmp_path, tool):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    restricted_bin = _make_restricted_bin(tmp_path)
    log = tmp_path / "calls.log"
    if tool == "uv":
        _write_executable(restricted_bin / "uv", FAKE_UV_BODY)
    else:
        uv_dir = tmp_path / "nix-shell-bin"
        uv_dir.mkdir()
        _write_executable(uv_dir / "uv", FAKE_UV_BODY)
        _write_executable(
            restricted_bin / "nix",
            'echo "nix $*" >> "$FAKE_LOG"\n'
            'if [ "$1" = "develop" ]; then\n'
            "  shift 3\n"
            '  PATH="$FAKE_UV_DIR:$PATH" exec "$@"\n'
            "fi\n"
            "exit 0\n",
        )
    env = os.environ.copy()
    env["PATH"] = str(restricted_bin)
    env["FAKE_LOG"] = str(log)
    env["PYTHONPATH"] = str(worktree / "src" / "python")
    if tool == "nix":
        env["FAKE_UV_DIR"] = str(tmp_path / "nix-shell-bin")
    result = subprocess.run(
        ["bash", str(worktree / "scripts" / "setup_worktree.sh")],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    calls = _calls(log)
    resolved_worktree = worktree.resolve()
    if tool == "uv":
        assert "uv sync --locked --group ci" in calls
        assert any(call.startswith("uv run --locked --group ci python -c") for call in calls)
    else:
        assert any(
            call.startswith(f"nix develop {resolved_worktree} --command uv sync --locked --group ci")
            for call in calls
        )
        assert any(
            call.startswith(f"nix develop {resolved_worktree} --command uv run --locked --group ci python -c")
            for call in calls
        )
