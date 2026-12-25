#!/usr/bin/env python3
"""ルートとワークスペースの pyproject バージョン整合チェック。

Python パッケージのバージョンはルート `pyproject.toml` と
`src/python/pyproject.toml` の両方に記載されており、どちらか一方だけを
更新すると不整合になる。両者の `[project] version` が一致することを検証し、
不一致なら exit 1 で落とす（CI ゲート）。

userscript の `@version` と `v*` タグは別体系（リリースワークフローの管理下）のため対象外。

Usage:
  uv run --isolated --python 3.15.3 --locked python .github/scripts/check_version_sync.py

終了コード: 0 = 一致 / 1 = 不一致・読み込みエラー
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_PYPROJECT = REPO_ROOT / "pyproject.toml"
WORKSPACE_PYPROJECT = REPO_ROOT / "src" / "python" / "pyproject.toml"


def read_version(path: Path) -> str:
    """`path` の `[project] version` を返す（欠落・不正時は ValueError）。"""
    with path.open("rb") as f:
        data = tomllib.load(f)
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"{path}: [project] テーブルがありません")
    version = project.get("version")
    if version is None:
        raise ValueError(f"{path}: [project] version がありません")
    if not isinstance(version, str) or not version.strip() or version != version.strip():
        raise ValueError(f"{path}: [project] version が不正です: {version!r}")
    return version


def check_versions(root_pyproject: Path, workspace_pyproject: Path) -> tuple[str, str]:
    """両 pyproject のバージョンを返す。"""
    return read_version(root_pyproject), read_version(workspace_pyproject)


def main() -> int:
    try:
        root_version, workspace_version = check_versions(ROOT_PYPROJECT, WORKSPACE_PYPROJECT)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if root_version != workspace_version:
        print(
            "error: バージョン不整合: "
            f"pyproject.toml={root_version} / src/python/pyproject.toml={workspace_version}",
            file=sys.stderr,
        )
        return 1
    print(f"ok: 両 pyproject のバージョンは {root_version} で一致しています")
    return 0


if __name__ == "__main__":
    sys.exit(main())
