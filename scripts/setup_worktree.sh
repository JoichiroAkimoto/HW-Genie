#!/usr/bin/env bash
# linked git worktree の開発環境を整える。
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/setup_worktree.sh [--copy-env] [--no-sync]

linked worktree のルートで実行する。次を行う:
  1. main worktree の .env へのシンボリックリンク作成（--copy-env でコピー）
  2. main worktree の .envrc（無ければ copy.envrc）のコピー
  3. direnv があれば direnv allow .
  4. worktree 専用 .venv の作成（uv sync --locked --group ci）
  5. hw_genie の import 元がこの worktree であることの確認

既存の .env / .envrc は変更しない。--no-sync は 4. と 5. を省略する。
main worktree では実行できない。
EOF
}

COPY_ENV=0
DO_SYNC=1
while [ $# -gt 0 ]; do
  case "$1" in
    --copy-env)
      COPY_ENV=1
      ;;
    --no-sync)
      DO_SYNC=0
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: 不明な引数です: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

worktree_root=$(git rev-parse --show-toplevel 2>/dev/null) || {
  echo "error: git リポジトリ内で実行してください" >&2
  exit 1
}
cd "$worktree_root"
worktree_root=$(pwd -P)

git_dir=$(cd "$(git rev-parse --git-dir)" && pwd -P)
git_common_dir=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
if [ "$git_dir" = "$git_common_dir" ]; then
  echo "error: linked worktree で実行してください（main worktree では不要です）" >&2
  exit 1
fi

worktree_list=$(git worktree list --porcelain)
first_record_is_bare=0
while IFS= read -r line; do
  if [ -z "$line" ]; then
    break
  fi
  if [ "$line" = "bare" ]; then
    first_record_is_bare=1
  fi
done <<EOF
$worktree_list
EOF
if [ "$first_record_is_bare" -eq 1 ]; then
  echo "error: main worktree が bare リポジトリです。通常の main worktree から linked worktree を作成して実行してください" >&2
  exit 1
fi
main_root=$(printf '%s\n' "$worktree_list" | sed -n '1s/^worktree //p')
if [ -z "$main_root" ] || [ ! -d "$main_root" ]; then
  echo "error: main worktree を特定できません" >&2
  exit 1
fi
main_root=$(cd "$main_root" && pwd -P)

if [ "$DO_SYNC" -eq 1 ]; then
  if [ -L .venv ]; then
    echo "error: .venv がシンボリックリンクです。main worktree の .venv を共有しないため unlink .venv してから再実行してください" >&2
    exit 1
  fi
  if [ -e .venv ] && [ ! -d .venv ]; then
    echo "error: .venv がディレクトリではありません。unlink .venv してから再実行してください" >&2
    exit 1
  fi
  if ! command -v direnv >/dev/null 2>&1 \
    && ! command -v uv >/dev/null 2>&1 \
    && ! command -v nix >/dev/null 2>&1; then
    echo "error: direnv / uv / nix のいずれも利用できません。direnv か uv を用意してください" >&2
    exit 1
  fi
fi

if [ -L .env ] && [ ! -e .env ]; then
  echo "error: .env が壊れたシンボリックリンクです。unlink .env してから再実行してください" >&2
  exit 1
fi
if [ -e .env ] && [ ! -f .env ]; then
  echo "error: .env が通常ファイルではありません" >&2
  exit 1
fi
if [ -L .envrc ] && [ ! -e .envrc ]; then
  echo "error: .envrc が壊れたシンボリックリンクです。unlink .envrc してから再実行してください" >&2
  exit 1
fi
if [ -e .envrc ] && [ ! -f .envrc ]; then
  echo "error: .envrc が通常ファイルではありません" >&2
  exit 1
fi

if [ -e .env ]; then
  echo "ok: .env は既存のため変更しません"
elif [ ! -f "$main_root/.env" ]; then
  echo "warning: main worktree に .env がないため .env を作成しません（ローカル SQLite 構成なら不要）" >&2
elif [ "$COPY_ENV" -eq 1 ]; then
  cp "$main_root/.env" .env
  echo "ok: main worktree の .env をコピーしました（独立設定用）"
else
  ln -s "$main_root/.env" .env
  echo "ok: main worktree の .env にシンボリックリンクを張りました"
fi

if [ -e .envrc ]; then
  echo "ok: .envrc は既存のため変更しません"
elif [ -f "$main_root/.envrc" ]; then
  cp "$main_root/.envrc" .envrc
  echo "ok: main worktree の .envrc をコピーしました"
elif [ -f copy.envrc ]; then
  cp copy.envrc .envrc
  echo "ok: copy.envrc から .envrc を作成しました"
else
  echo "warning: .envrc の作成元が見つからないためスキップします" >&2
fi

if command -v direnv >/dev/null 2>&1 && [ -f .envrc ]; then
  if ! direnv allow .; then
    echo "error: direnv allow . に失敗しました。.envrc の内容を確認してください" >&2
    exit 1
  fi
  echo "ok: direnv allow . を実行しました"
fi

if [ "$DO_SYNC" -eq 0 ]; then
  echo "完了: 依存関係の同期と import 元確認は --no-sync のため省略しました"
  exit 0
fi

run_in_project_env() {
  if command -v direnv >/dev/null 2>&1 && [ -f .envrc ]; then
    direnv exec "$worktree_root" "$@"
  elif command -v uv >/dev/null 2>&1; then
    "$@"
  elif command -v nix >/dev/null 2>&1; then
    nix develop "$worktree_root" --command "$@"
  else
    echo "error: direnv / uv / nix のいずれも利用できません。direnv か uv を用意してください" >&2
    return 1
  fi
}

echo "… worktree 専用の .venv を uv sync --locked --group ci で準備します"
if ! run_in_project_env uv sync --locked --group ci; then
  echo "error: uv sync --locked --group ci に失敗しました。Python / uv 環境とネットワークを確認してください" >&2
  exit 1
fi

import_status=0
run_in_project_env uv run --locked --group ci python -c '
import pathlib
import sys

root = pathlib.Path(sys.argv[1]).resolve()

try:
    import hw_genie
except Exception as exc:
    print(f"hw_genie import failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(20)

module_file = getattr(hw_genie, "__file__", None)
if not module_file:
    print("hw_genie import failed: __file__ is missing", file=sys.stderr)
    sys.exit(20)

origin = pathlib.Path(module_file).resolve()
print(f"hw-genie import: {origin}")
try:
    origin.relative_to(root / "src" / "python")
except ValueError:
    sys.exit(21)
' "$worktree_root" || import_status=$?

case "$import_status" in
  0)
    ;;
  20)
    echo "error: hw_genie を import できません。worktree 専用の .venv を削除して scripts/setup_worktree.sh を再実行してください" >&2
    exit 1
    ;;
  21)
    echo "error: hw_genie がこの worktree の src/python 以外のソースを指しています。worktree 専用の .venv を削除して再実行してください" >&2
    exit 1
    ;;
  *)
    echo "error: hw_genie の import 元確認に失敗しました (exit ${import_status})。worktree 専用の .venv を削除して scripts/setup_worktree.sh を再実行してください" >&2
    exit 1
    ;;
esac

echo "完了: この worktree で uv run hw-genie ... を実行できます。シェルを開き直すか direnv reload して .venv を有効化してください"
