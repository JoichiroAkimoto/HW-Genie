"""デモ用モック (`scripts/demo/mock_uv.sh`) の auth --list 出力と実 CLI の整合を検証する。

auth --list は ANSI（色・太字・dim・ゼブラ）を含めて実 CLI と比較する。
daily モック出力は VHS デモ用の固定シナリオで、実 CLI の daily ルーチンとは比較していない
（固定シナリオの主要セクションと代表行を検証する退行検知）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hw_genie.core.session_manager import SessionManager
from hw_genie.core.utils import display_width
from hw_genie.main import cmd_auth

ROOT = Path(__file__).resolve().parents[3]
MOCK_SCRIPT = ROOT / "scripts" / "demo" / "mock_uv.sh"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
MOCK_LAST_UPDATED = "2026-08-24T01:27:48+00:00"
MOCK_ACCOUNTS = (
    (
        "Arthur",
        {
            "id": "demo-arthur",
            "name": "Arthur",
            "level": 130,
            "gold": 148_200_000,
            "gems": 12_500,
            "energy": 436,
            "arena_rank": 1,
            "grand_rank": 6,
        },
        179,
        "Main",
    ),
    (
        "Morgana",
        {
            "id": "demo-morgana",
            "name": "Morgana",
            "level": 130,
            "gold": 96_400_000,
            "gems": 8_100,
            "energy": 178,
            "arena_rank": 13,
            "grand_rank": 1,
        },
        208,
        "Alt",
    ),
    (
        "Elyndra",
        {
            "id": "demo-elyndra",
            "name": "Elyndra",
            "level": 130,
            "gold": 201_500_000,
            "gems": 18_300,
            "energy": 142,
            "arena_rank": 16,
            "grand_rank": 8,
        },
        135,
        "Event",
    ),
    (
        "Kaito",
        {
            "id": "demo-kaito",
            "name": "Kaito",
            "level": 130,
            "gold": 42_100_000,
            "gems": 2_400,
            "energy": 188,
            "arena_rank": 15,
            "grand_rank": 18,
        },
        118,
        "Low-res",
    ),
)


def _run_mock(tmp_path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """`uv` 名のシムを直接実行する（デモと同じ起動形態）。"""
    if shutil.which("bash") is None:
        pytest.skip("bash が必要")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    sleep_shim = bin_dir / "sleep"
    sleep_shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep_shim.chmod(0o755)
    uv_shim = bin_dir / "uv"
    shutil.copy2(MOCK_SCRIPT, uv_shim)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(
        [str(uv_shim), *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=5,
        env=env,
    )


def _mock_auth_list_lines(tmp_path: Path) -> list[str]:
    result = _run_mock(tmp_path, ["run", "hw-genie", "auth", "--list"])
    return result.stdout.splitlines()


def test_demo_mock_auth_list_matches_real_cli_table_with_styles(tmp_path, capsys, monkeypatch):
    """モックと同じデータ・COLUMNS で実 CLI の ANSI 付き出力を直接比較する。"""
    mock_lines = _mock_auth_list_lines(tmp_path)
    assert len(mock_lines) == 2 + len(MOCK_ACCOUNTS)
    plain_mock_lines = [ANSI_RE.sub("", line) for line in mock_lines]
    assert all("\x1b[" in line for line in mock_lines)
    assert any("\x1b[1;36m" in line for line in mock_lines)
    assert any("\x1b[2m" in line for line in mock_lines)
    assert any("\x1b[1;2m" in line for line in mock_lines)
    assert any("\x1b[33m" in line for line in mock_lines)
    assert any("\x1b[32m" in line for line in mock_lines)
    assert any("\x1b[31m" in line for line in mock_lines)
    width = display_width(plain_mock_lines[0])
    assert all(display_width(line) == width for line in plain_mock_lines)

    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    monkeypatch.setenv("COLUMNS", str(width))
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    for alias, player, mission_id, memo in MOCK_ACCOUNTS:
        SessionManager.save(
            alias,
            {
                "player": player,
                "last_updated": MOCK_LAST_UPDATED,
                "last_item_raid_mission_id": mission_id,
                "memo": memo,
            },
        )

    cmd_auth(SimpleNamespace(fresh=False, list=True, list_names=False, account=None))
    cli_lines = capsys.readouterr().out.splitlines()
    header_idx = next(i for i, line in enumerate(cli_lines) if ANSI_RE.sub("", line).lstrip().startswith("Name"))
    cli_table = cli_lines[header_idx:]
    while cli_table and not ANSI_RE.sub("", cli_table[-1]).strip():
        cli_table.pop()

    assert cli_table == mock_lines


def test_demo_mock_daily_output_fixed_scenario(tmp_path):
    """daily モックの固定シナリオをセクションごとに検証する（実 CLI とは比較しない）。"""
    result = _run_mock(tmp_path, ["run", "hw-genie", "daily"])
    assert "\x1b[" in result.stdout
    lines = [ANSI_RE.sub("", line) for line in result.stdout.splitlines()]

    def section(start: str, end: str) -> list[str]:
        start_idx = lines.index(start)
        end_idx = lines.index(end, start_idx + 1)
        return lines[start_idx:end_idx]

    assert "🚀 Starting Daily Routine..." in lines
    assert "🏁 Daily Routine Completed." in lines

    hero = section(
        "🔹 Executing Hero Raids",
        "🔹 Executing Item Raids (Stamina Limit)...",
    )
    for expected in (
        "🔹 Checking mission status...",
        *(f"  ℹ️  Skipping Mission ID: {m} (Already completed today)" for m in (76, 116, 193)),
        *(f"🔹 Executing Raid for Mission ID: {m}..." for m in (198, 203, 204, 214)),
        "🏁 --- Hero Raid Results Summary ---",
        "  ✅ Successfully Completed: 4 missions",
        "  ⚠️  Daily Limit Reached: 0 missions",
        "  ℹ️  Skipped (Already Completed): 3 missions",
        "  ⚡️ Total Stamina Recoveries: 0 times",
    ):
        assert expected in hero, expected
    assert hero.count("  Result: ✅ Success") == 4

    item = section(
        "🔹 Executing Item Raids (Stamina Limit)...",
        "🔹 --- Fetching current shop status ---",
    )
    for expected in (
        "🚀 Starting Item Raid (Max: 9999, Mission ID: 179)...",
        "🏁 Item Raid Completed. 20 successful raids.",
        *(f"🔹 Iteration {iteration}: Executing Request... ✅ Success" for iteration in (1, 2)),
    ):
        assert expected in item, expected

    shopping = section(
        "🔹 --- Fetching current shop status ---",
        "📊 --- Account Status ---",
    )
    for expected in (
        "🔹 --- Purchasing Target Items ---",
        "[1/5] Purchasing [Soul] Slot:2 -> consumable:12 (x3)...",
        "[2/5] Purchasing [Soul] Slot:3 -> gear:125...",
        "[3/5] Purchasing [Soul] Slot:4 -> fragmentScroll:200 (x10)...",
        "[4/5] Purchasing [Soul] Slot:5 -> fragmentScroll:198 (x10)...",
        "[5/5] Purchasing [Soul] Slot:6 -> fragmentScroll:254 (x5)...",
        "🏁 --- Shopping Results Summary ---",
        "  ✅ Total Hero Souls Purchased: 5",
        "🔹 Exchanging Soul Stones",
        "  💎 Soul Stones Exchanged: 4 stones",
    ):
        assert expected in shopping, expected
    assert shopping.count("  Result: ✅ Success") == 5

    account = section("📊 --- Account Status ---", "🏁 Daily Routine Completed.")
    for expected in (
        "  👤 Name: Arthur (Lv.130)",
        "  🏆 Arena Rank: 1",
        "  👑 Grand Rank: 6",
        "  ⚡️ Energy: 42 / 190",
        "  💰 Gold: 147.8M",
        "  💎 Emeralds: 12.6K",
    ):
        assert expected in account, expected
