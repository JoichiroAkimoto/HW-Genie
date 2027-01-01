"""generate_cli_reference.py（CLI リファレンスの自動生成）のテスト。"""

import argparse
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import generate_cli_reference as gen  # noqa: E402
from generate_cli_reference import (  # noqa: E402
    DEFAULT_OUTPUT,
    FRONT_MATTER,
    NOTICE,
    REPO_ROOT,
    _iter_parsers,
    check_reference,
    main,
    render_reference,
)

# 実際のコマンドツリーの代表例。walker が深い階層や multi モードを取り落とすと
# render と count がそろって壊れるため、期待するコマンド名はここで固定する。
EXPECTED_PATHS = {
    "hw-genie",
    "hw-genie auth",
    "hw-genie auth-server",
    "hw-genie raid",
    "hw-genie raid hero",
    "hw-genie raid item",
    "hw-genie shop",
    "hw-genie inventory",
    "hw-genie consumable",
    "hw-genie consumable run",
    "hw-genie asgard-shop",
    "hw-genie asgard-raid",
    "hw-genie asgard-raid team",
    "hw-genie asgard-raid team set",
    "hw-genie asgard-raid run",
    "hw-genie seers-game",
    "hw-genie fates-wish",
    "hw-genie invasion",
    "hw-genie power-tournament",
    "hw-genie arena",
    "hw-genie arena team",
    "hw-genie arena team set",
    "hw-genie arena attack",
    "hw-genie battle",
    "hw-genie battle import-hwa",
    "hw-genie chat",
    "hw-genie challenge",
    "hw-genie challenge battle",
    "hw-genie toe",
    "hw-genie toe run",
    "hw-genie daily",
    "hw-genie quests",
    "hw-genie gift",
    "hw-genie gift up",
    "hw-genie gift reset",
    "hw-genie skill",
    "hw-genie skill status",
    "hw-genie skill up",
    "hw-genie sync",
    "hw-genie db-check",
    "hw-genie multi",
    "hw-genie multi daily",
    "hw-genie multi full",
    "hw-genie multi quests",
    "hw-genie multi asgard-shop",
    "hw-genie multi asgard-raid",
    "hw-genie multi consumable",
    "hw-genie multi toe",
    "hw-genie multi seers-game",
    "hw-genie multi fates-wish",
    "hw-genie multi invasion",
    "hw-genie multi power-tournament",
    "hw-genie multi gift-up",
    "hw-genie multi gift-reset",
    "hw-genie multi skill-up",
    "hw-genie multi challenge",
    "hw-genie multi battle",
    "hw-genie multi arena-watch",
    "hw-genie log",
    "hw-genie log ls",
    "hw-genie log show",
    "hw-genie completion",
    "hw-genie completion bash",
    "hw-genie completion zsh",
}


@pytest.fixture(scope="module")
def cli_parser():
    from hw_genie.main import _build_parser

    return _build_parser()


@pytest.fixture(scope="module")
def reference(cli_parser):
    return render_reference(cli_parser)


def _headings(reference):
    return [
        line.removeprefix("## `").removesuffix("`")
        for line in reference.splitlines()
        if line.startswith("## `hw-genie")
    ]


def test_render_covers_expected_commands(reference):
    headings = _headings(reference)
    assert len(headings) == len(set(headings))
    missing = EXPECTED_PATHS - set(headings)
    assert not missing, f"missing command sections: {sorted(missing)}"


def test_render_emits_one_section_per_parser(reference, cli_parser):
    assert len(_headings(reference)) == len(list(_iter_parsers(cli_parser)))


def test_iter_parsers_skips_alias_duplicates():
    parser = argparse.ArgumentParser(prog="hw-genie")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("arena", aliases=["a"])
    assert [path for path, _ in _iter_parsers(parser)] == [(), ("arena",)]


def test_render_is_deterministic_across_terminal_widths(monkeypatch):
    from hw_genie.main import _build_parser

    monkeypatch.setenv("COLUMNS", "42")
    narrow = render_reference(_build_parser())
    monkeypatch.setenv("COLUMNS", "240")
    wide = render_reference(_build_parser())
    assert narrow == wide


def test_render_restores_terminal_env(monkeypatch, cli_parser):
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("LINES", raising=False)
    render_reference(cli_parser)
    assert "COLUMNS" not in os.environ
    assert "LINES" not in os.environ

    monkeypatch.setenv("COLUMNS", "77")
    monkeypatch.setenv("LINES", "33")
    render_reference(cli_parser)
    assert os.environ["COLUMNS"] == "77"
    assert os.environ["LINES"] == "33"


def test_render_has_front_matter_and_do_not_edit_notice(reference):
    assert reference.startswith(FRONT_MATTER + "\n")
    assert NOTICE in reference
    assert "# CLI リファレンス" in reference
    assert "手編集" in reference
    assert gen.GENERATION_PYTHON_LABEL in reference


def test_render_has_no_absolute_paths(reference):
    assert str(REPO_ROOT) not in reference


def test_committed_reference_is_up_to_date(reference):
    assert check_reference(DEFAULT_OUTPUT, reference) == 0


def test_check_passes_for_committed_reference(reference, tmp_path):
    committed = tmp_path / "cli.md"
    committed.write_text(reference, encoding="utf-8")
    assert check_reference(committed, reference) == 0


def test_check_detects_drift(reference, tmp_path, capsys):
    committed = tmp_path / "cli.md"
    committed.write_text(reference.replace("hw-genie", "hw-genie-stale", 1), encoding="utf-8")
    assert check_reference(committed, reference) == 1
    captured = capsys.readouterr()
    assert "out of date" in captured.err
    assert "---" in captured.err
    assert (
        "uv run --isolated --python "
        f"{gen.GENERATION_PYTHON_LABEL} --locked python "
        ".github/scripts/generate_cli_reference.py"
    ) in captured.err


def test_check_reports_missing_file(reference, tmp_path, capsys):
    missing = tmp_path / "missing.md"
    assert check_reference(missing, reference) == 1
    assert "is missing" in capsys.readouterr().err


def test_check_reports_read_errors(reference, tmp_path, capsys):
    assert check_reference(tmp_path, reference) == 2
    assert "Cannot read" in capsys.readouterr().err


def test_main_writes_output_file(monkeypatch, tmp_path, reference):
    monkeypatch.setattr(gen, "GENERATION_PYTHON", sys.version_info[:3])
    output = tmp_path / "cli.md"
    assert main(["--output", str(output)]) == 0
    assert output.read_text(encoding="utf-8") == reference


def test_main_check_uses_output_path(monkeypatch, tmp_path, reference):
    monkeypatch.setattr(gen, "GENERATION_PYTHON", sys.version_info[:3])
    output = tmp_path / "cli.md"
    output.write_text(reference, encoding="utf-8")
    assert main(["--check", "--output", str(output)]) == 0


def test_main_reports_write_errors(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(gen, "GENERATION_PYTHON", sys.version_info[:3])
    output = tmp_path / "missing" / "cli.md"
    assert main(["--output", str(output)]) == 2
    assert "Output directory does not exist" in capsys.readouterr().err


def test_main_rejects_unsupported_python(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(gen, "GENERATION_PYTHON", (99, 99, 99))
    assert main(["--output", str(tmp_path / "cli.md")]) == 2
    err = capsys.readouterr().err
    assert "requires Python 99.99.99" in err
    assert ".".join(str(part) for part in sys.version_info[:3]) in err


def test_readme_pins_generation_python_and_regeneration_command():
    label = gen.GENERATION_PYTHON_LABEL
    readme = re.sub(r"\s+", " ", (REPO_ROOT / "README.md").read_text(encoding="utf-8"))
    assert "Python 3.15 系（3.15.x、3.16 未満）が必要です" in readme
    assert (
        f"Python {label} を推奨しています（`make verify` 内の version sync / "
        f"CLI drift 検証と CLI リファレンスの生成・検証では {label} が必須で、"
        "ruff / mypy / pytest は 3.15 系の `.venv` で実行します）"
    ) in readme
    assert "[uv](https://github.com/astral-sh/uv)" in readme
    assert (
        f"CLI リファレンスの生成・検証は CI と同じ Python {label} で行います"
        in readme
    )
    assert (
        f"生成・検証には Python {label} が必須で、{label} 以外の Python "
        "で実行すると exit 2 で失敗します"
    ) in readme
    assert (
        f"uv run --isolated --python {label} --locked python "
        ".github/scripts/generate_cli_reference.py"
    ) in readme
    assert (
        f"uv run --locked --python {label} python "
        ".github/scripts/generate_cli_reference.py"
    ) not in readme

def test_agents_and_generator_docstring_pin_generation_python_and_command():
    label = gen.GENERATION_PYTHON_LABEL
    command = gen.GENERATION_COMMAND
    agents = re.sub(r"\s+", " ", (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8"))
    assert label in agents
    assert f"--isolated --python {label} --locked" in agents
    assert gen.GENERATION_SCRIPT in agents
    docstring = re.sub(r"\s+", " ", gen.__doc__ or "")
    assert command in docstring
    assert f"{command} --check" in docstring
