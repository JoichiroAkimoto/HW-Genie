"""scripts/setup_worktree.sh のテスト。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "setup_worktree.sh"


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
    fake_bin.mkdir()
    log = tmp_path / "calls.log"
    _write_executable(
        fake_bin / "direnv",
        'echo "direnv $*" >> "$FAKE_LOG"\n'
        'if [ "$1" = "exec" ]; then\n'
        "  shift 2\n"
        '  exec "$@"\n'
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        fake_bin / "uv",
        'echo "uv $*" >> "$FAKE_LOG"\n'
        'if [ "$1" = "sync" ]; then\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "run" ]; then\n'
        '  if [ "${FAKE_UV_FAIL_RUN:-0}" = "1" ]; then\n'
        "    exit 1\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    return fake_bin, log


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
    assert "direnv allow ." in calls
    assert f"direnv exec {worktree} uv sync --locked --group ci" in calls
    assert any(call.startswith(f"direnv exec {worktree} uv run --locked --group ci python -c") for call in calls)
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

    result = _run_setup(worktree, tmp_path, extra_env={"FAKE_UV_FAIL_RUN": "1"})

    assert result.returncode == 1
    assert "hw_genie がこの worktree 以外のソースを指しています" in result.stderr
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


def test_setup_worktree_rejects_unknown_option(tmp_path):
    main, worktree = _make_repositories(tmp_path)

    result = _run_setup(worktree, tmp_path, "--unknown")

    assert result.returncode == 2
    assert "不明な引数" in result.stderr


@pytest.mark.parametrize("tool", ["uv", "nix"])
def test_setup_worktree_without_direnv_uses_uv_or_nix(tmp_path, tool):
    main, worktree = _make_repositories(tmp_path)
    (main / ".env").write_text("SECRET=main\n", encoding="utf-8")
    restricted_bin = tmp_path / "restricted-bin"
    restricted_bin.mkdir()
    for name in ("bash", "git", "sed", "cp", "ln", "pwd", "env"):
        executable = shutil.which(name)
        assert executable is not None
        (restricted_bin / name).symlink_to(executable)
    log = tmp_path / "calls.log"
    if tool == "uv":
        _write_executable(
            restricted_bin / "uv",
            'echo "uv $*" >> "$FAKE_LOG"\n'
            'if [ "$1" = "run" ]; then exit 0; fi\n'
            "exit 0\n",
        )
    else:
        uv_dir = tmp_path / "nix-shell-bin"
        uv_dir.mkdir()
        _write_executable(
            uv_dir / "uv",
            'echo "uv $*" >> "$FAKE_LOG"\n'
            'if [ "$1" = "run" ]; then exit 0; fi\n'
            "exit 0\n",
        )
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
    if tool == "uv":
        assert "uv sync --locked --group ci" in calls
        assert any(call.startswith("uv run --locked --group ci python -c") for call in calls)
    else:
        assert any(call.startswith(f"nix develop {worktree} --command uv sync --locked --group ci") for call in calls)
        assert any(call.startswith(f"nix develop {worktree} --command uv run --locked --group ci python -c") for call in calls)
