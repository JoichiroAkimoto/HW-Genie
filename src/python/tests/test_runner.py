import json
import logging
import time
from unittest.mock import MagicMock

import pytest

from hw_genie.runner import (
    _display_width,
    _render_summary_table,
    resolve_max_parallel,
    list_account_aliases,
    run_all_accounts,
    run_for_account,
    summarize,
)


@pytest.fixture(autouse=True)
def _hermetic_bridge_probe(monkeypatch):
    """toe開始時プローブの実ソケット踏みを封じる（hermetic化）。

    成功スタブなので警告も出ず即時復帰する。hybrid のまま検証すること
    （engine=estimate への逃げは不可）。
    """
    import contextlib
    import io
    import urllib.request

    def _ok(req, timeout=None):
        return contextlib.nullcontext(io.BytesIO(b"ok"))

    monkeypatch.setattr(urllib.request, "urlopen", _ok)


@pytest.fixture
def fake_accounts(monkeypatch):
    accounts = ["alpha", "beta", "gamma"]
    monkeypatch.setattr(
        "hw_genie.runner.SessionManager.list_accounts", lambda: list(accounts)
    )
    return accounts


@pytest.fixture
def bypass_multi_preflight(monkeypatch):
    """旧cmd_multiテスト用の明示的なpreflight迂回.

    DBセッションを持たない仮アカウント名で ``cmd_multi`` を駆動する
    旧テストが使う。各テスト側で ``@pytest.mark.usefixtures`` により
    明示要求すること（autouse＋テスト名sniffingはしない）。
    """
    import hw_genie.main as _main

    if hasattr(_main, "_preflight_multi_accounts"):
        monkeypatch.setattr(
            _main,
            "_preflight_multi_accounts",
            lambda accounts: (list(dict.fromkeys(accounts or [])), {}),
        )
    if hasattr(_main, "_preflight_web_gift_accounts"):
        def _fake_web_gift_preflight(accounts, **kwargs):
            ready = list(dict.fromkeys(accounts or []))
            return ready, {}, {str(acc).strip(): str(acc).strip() for acc in ready}

        monkeypatch.setattr(
            _main,
            "_preflight_web_gift_accounts",
            _fake_web_gift_preflight,
        )


@pytest.fixture
def freeze_web_gift_clock(monkeypatch):
    from datetime import datetime

    now = datetime(2026, 12, 31, 8, 0, 0)
    monkeypatch.setattr("hw_genie.core.web_gifts.utcnow_naive", lambda: now)
    monkeypatch.setattr("hw_genie.commands.web_gifts.utcnow_naive", lambda: now)
    return now


def test_resolve_max_parallel_unbounded():
    assert resolve_max_parallel(None, 3) == 3
    assert resolve_max_parallel(0, 3) == 3


def test_resolve_max_parallel_capped():
    assert resolve_max_parallel(2, 5) == 2
    # never below 1
    assert resolve_max_parallel(-1, 0) == 1


def test_resolve_max_parallel_reads_env(monkeypatch):
    monkeypatch.setenv("HW_MAX_PARALLEL", "2")
    assert resolve_max_parallel(None, 10) == 2
    monkeypatch.setenv("HW_MAX_PARALLEL", "not-a-number")
    assert resolve_max_parallel(None, 4) == 4


def test_list_account_aliases_registration_order(fake_accounts):
    """登録順（list_accounts の返り値）をそのまま返す（ソートしない）。"""
    assert list_account_aliases() == ["alpha", "beta", "gamma"]


def test_list_account_aliases_not_alphabetically_sorted(monkeypatch):
    """アルファベット順でない登録順もそのまま維持される。"""
    monkeypatch.setattr(
        "hw_genie.runner.SessionManager.list_accounts",
        lambda: ["zulu", "alpha", "mike"],
    )
    assert list_account_aliases() == ["zulu", "alpha", "mike"]


def test_run_for_account_missing_session(monkeypatch):
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers", lambda acc: None
    )
    acc, res, err = run_for_account("nobody", lambda c, a: "x")
    assert acc == "nobody"
    assert res is None
    assert isinstance(err, RuntimeError)


def test_run_for_account_success(monkeypatch):
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers",
        lambda acc: {"x-auth-token": acc},
    )
    fake_client = MagicMock()
    monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: fake_client)

    def routine(client, account):
        assert client is fake_client
        return f"done:{account}"

    acc, res, err = run_for_account("alpha", routine)
    assert acc == "alpha"
    assert res == "done:alpha"
    assert err is None


def test_run_for_account_isolates_failure(monkeypatch):
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers",
        lambda acc: {"x-auth-token": acc},
    )
    monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: MagicMock())

    def boom(client, account):
        raise ValueError("kaboom")

    acc, res, err = run_for_account("beta", boom)
    assert acc == "beta"
    assert res is None
    assert isinstance(err, ValueError)


def test_run_all_accounts_parallel_and_isolated(monkeypatch, fake_accounts):
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers",
        lambda acc: {"x-auth-token": acc},
    )
    monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: MagicMock())

    calls = []

    def routine(client, account):
        calls.append(account)
        if account == "beta":
            raise RuntimeError("boom")
        return f"ok:{account}"

    results = run_all_accounts(routine, accounts=fake_accounts, max_parallel=2)
    assert set(results) == {"alpha", "beta", "gamma"}
    assert results["alpha"][0] == "ok:alpha"
    assert results["beta"][1] is not None
    assert results["gamma"][0] == "ok:gamma"
    assert set(calls) == {"alpha", "beta", "gamma"}


def test_run_all_accounts_single_worker_logs_sequential(
    monkeypatch, fake_accounts, caplog
):
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers",
        lambda acc: {"x-auth-token": acc},
    )
    monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: MagicMock())

    with caplog.at_level(logging.INFO, logger="hw_genie.runner"):
        run_all_accounts(lambda c, a: None, accounts=fake_accounts, max_parallel=1)

    assert "Running routine for 3 account(s) (sequential)" in caplog.text
    assert "(parallel, max" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hw_genie.runner"):
        run_all_accounts(lambda c, a: None, accounts=fake_accounts, max_parallel=2)

    assert "Running routine for 3 account(s) (parallel, max 2)" in caplog.text


def test_run_all_accounts_empty(monkeypatch):
    monkeypatch.setattr("hw_genie.runner.SessionManager.list_accounts", lambda: [])
    assert run_all_accounts(lambda c, a: None) == {}


def test_summarize_counts_failures(capsys):
    from hw_genie.core.client import PlayerStatus
    from hw_genie.runner import DailyRunResult

    results = [
        ("alpha", (DailyRunResult(PlayerStatus(name="Alpha", level=10, gold=100, gems=5, energy=80, arena_rank=3, grand_rank=2)), None)),
        ("beta", (None, ValueError("x"))),
    ]
    failed = summarize(results)
    out = capsys.readouterr().out
    assert failed == 1
    assert "alpha" in out
    assert "beta" in out
    assert "Failed (1)" in out


def test_summarize_counts_unknown_player_status_as_failed(capsys):
    from hw_genie.core.client import PlayerStatus
    from hw_genie.runner import DailyRunResult

    results = [
        ("alpha", (DailyRunResult(PlayerStatus(name="Alpha", level=10, gold=100, gems=5, energy=80, arena_rank=3, grand_rank=2)), None)),
        ("Bob", (DailyRunResult(PlayerStatus(name="Unknown", level=0, gold=0, gems=0, energy=0, arena_rank=0, grand_rank=0)), None)),
    ]
    failed = summarize(results)
    out = capsys.readouterr().out
    assert failed == 1
    assert "1 account(s) completed, ❌ 1 failed." in out
    assert "Bob (status unavailable)" in out


def test_run_all_accounts_orders_results_by_submission(monkeypatch):
    """完了順が投入順と異なっても、結果は投入順（登録順）で返る。"""
    accounts = ["zulu", "alpha", "mike"]
    monkeypatch.setattr("hw_genie.runner.SessionManager.list_accounts", lambda: accounts)
    monkeypatch.setattr(
        "hw_genie.runner.run_for_account",
        lambda acc, routine: (acc, f"{acc}-ok", None),
    )
    # 完了順が投入順の逆になるよう as_completed をモックする
    monkeypatch.setattr(
        "hw_genie.runner.as_completed", lambda futures: reversed(list(futures))
    )
    results = run_all_accounts(lambda c, a: None, accounts=accounts)
    assert list(results) == ["zulu", "alpha", "mike"]
    assert results["zulu"] == ("zulu-ok", None)


def test_summarize_heading_width_matches_table(capsys, monkeypatch):
    """見出し・失敗一覧の罫線幅はテーブルの罫線幅と一致する。"""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    from hw_genie.core.client import PlayerStatus
    from hw_genie.core.utils import display_width
    from hw_genie.runner import DailyRunResult

    results = [
        ("alpha", (DailyRunResult(PlayerStatus(name="Alpha", level=130, gold=1000000, gems=5000, energy=80, arena_rank=3, grand_rank=2)), None)),
        ("beta", (None, ValueError("x"))),
    ]
    summarize(results)
    lines = capsys.readouterr().out.splitlines()
    # \n の直後の見出し上罫線（= のみで構成される全罫線の代表）
    eq_lines = [line for line in lines if line and set(line) == {"="}]
    dash_lines = [line for line in lines if line and set(line) == {"-"}]
    assert eq_lines, "見出し/テーブルの罫線が存在する"
    assert dash_lines, "失敗一覧の罫線が存在する"
    widths = {len(line) for line in eq_lines + dash_lines}
    assert len(widths) == 1, f"全罫線が同幅であること（{widths}）"
    rule_width = widths.pop()
    # ヘッダー行の表示幅も罫線幅に一致する
    header_line = next(line for line in lines if "Account" in line)
    assert display_width(header_line) == rule_width


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_dispatch_daily(monkeypatch):
    from hw_genie import main, runner

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routine"] = routine
        captured["accounts"] = accounts
        captured["max_parallel"] = max_parallel
        # simulate one failure so the command exits non-zero
        return {"a": (None, None), "b": (None, RuntimeError("x"))}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 1)

    args = type(
        "A",
        (),
        {"mode": "daily", "accounts": ["a", "b"], "parallel": 2, "debug": False},
    )()

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert captured["accounts"] == ["a", "b"]
    assert captured["max_parallel"] == 2
    assert captured["routine"].func is runner.daily_routine


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_uses_dedicated_summary(monkeypatch):
    """Normal completion must dispatch to summarize_asgard_raid, not summarize()."""
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    result = AsgardRaidRunResult(boss="maestro", dry_run=False, teams=[])
    calls = {"summary": 0, "generic": 0}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        return {"a": (result, None)}

    def fake_summary(items, dry_run=False):
        calls["summary"] += 1
        return 0

    def fake_generic(items):
        calls["generic"] += 1
        return 0

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", fake_summary)
    monkeypatch.setattr("hw_genie.main.summarize", fake_generic)

    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "yes": True,
        },
    )()

    main.cmd_multi(args)

    assert calls["summary"] == 1
    assert calls["generic"] == 0


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_dry_run_without_yes(monkeypatch):
    """multi asgard-raid --dry-run needs no --yes and forwards dry_run."""
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    captured = {}

    def fake_routine(dry_run=False):
        captured["routine_dry_run"] = dry_run
        return lambda client, account: AsgardRaidRunResult(
            boss="maestro", dry_run=dry_run
        )

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["cooperative_wait"] = cooperative_wait
        return {acc: (routine(None, acc), None) for acc in (accounts or [])}

    def fake_summary(items, dry_run=False):
        captured["summary_dry_run"] = dry_run
        return 0

    monkeypatch.setattr("hw_genie.runner.asgard_raid_routine", fake_routine)
    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", fake_summary)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 1)

    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
            "yes": False,
        },
    )()

    main.cmd_multi(args)

    assert captured["routine_dry_run"] is True
    assert captured["summary_dry_run"] is True
    # boss Attempts are spent per account -> cooperative cancel waits
    assert captured["cooperative_wait"] is True


@pytest.mark.parametrize(
    "parallel, dry_run, expected_max_parallel",
    [
        (None, False, 1),
        (None, True, 1),
        (1, False, 1),
        (1, True, 1),
        (4, False, 4),
        (4, True, 1),
    ],
)
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_defaults_to_sequential_but_honors_parallel(
    monkeypatch, parallel, dry_run, expected_max_parallel
):
    """main passes max_parallel=1 by default (ignoring env), honors explicit --parallel, and forces 1 for --dry-run."""
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    captured = {}
    monkeypatch.setenv("HW_MAX_PARALLEL", "8")

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {
            "a": (
                AsgardRaidRunResult(boss="maestro", dry_run=dry_run, teams=[]),
                None,
            )
        }

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", lambda items, dry_run=False: 0)

    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": parallel,
            "debug": False,
            "dry_run": dry_run,
            "yes": True,
        },
    )()

    main.cmd_multi(args)

    assert captured["max_parallel"] == expected_max_parallel
    from hw_genie.runner import resolve_max_parallel

    assert resolve_max_parallel(captured["max_parallel"], 4) == expected_max_parallel


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_explicit_parallel_ignores_low_env(monkeypatch):
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult
    from hw_genie.runner import resolve_max_parallel

    monkeypatch.setenv("HW_MAX_PARALLEL", "1")
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": (AsgardRaidRunResult(boss="maestro", dry_run=False, teams=[]), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", lambda items, dry_run=False: 0)

    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": 2,
            "debug": False,
            "dry_run": False,
            "yes": True,
        },
    )()

    main.cmd_multi(args)

    assert captured["max_parallel"] == 2
    assert resolve_max_parallel(captured["max_parallel"], 4) == 2


@pytest.mark.parametrize("parallel", [0, -1])
@pytest.mark.parametrize("dry_run", [False, True])
def test_cmd_multi_asgard_raid_rejects_non_positive_parallel(
    monkeypatch, capsys, parallel, dry_run
):
    from hw_genie import main

    called = []

    def fake_run(*args, **kwargs):
        called.append(True)
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": parallel,
            "debug": False,
            "dry_run": dry_run,
            "yes": True,
        },
    )()

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == 2
    assert "must be 1 or more" in capsys.readouterr().err
    assert not called


def test_cmd_multi_asgard_raid_invalid_parallel_precedes_yes_requirement(
    monkeypatch, capsys
):
    from hw_genie import main

    called = []

    def fake_run(*args, **kwargs):
        called.append(True)
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    args = type(
        "A",
        (),
        {
            "mode": "asgard-raid",
            "accounts": ["a"],
            "parallel": 0,
            "debug": False,
            "dry_run": False,
            "yes": False,
        },
    )()

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "must be 1 or more" in err
    assert "Add --yes" not in err
    assert not called


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_parser_default_is_sequential(monkeypatch):
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    parser = main._build_parser()
    args = parser.parse_args(["multi", "asgard-raid", "--yes", "a"])
    main._normalize_parsed_args(args)
    monkeypatch.setenv("HW_MAX_PARALLEL", "8")
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": (AsgardRaidRunResult(boss="maestro", dry_run=False, teams=[]), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", lambda items, dry_run=False: 0)

    main.cmd_multi(args)

    assert args.parallel is None
    assert captured["max_parallel"] == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "--parallel", "0", "asgard-raid", "--yes", "a"],
        ["multi", "asgard-raid", "--parallel", "0", "--yes", "a"],
        ["multi", "--parallel", "-1", "asgard-raid", "--yes", "a"],
        ["multi", "asgard-raid", "--parallel", "-1", "--dry-run", "a"],
        ["multi", "--parallel", "0", "asgard-raid", "--dry-run", "a"],
        ["multi", "asgard-raid", "--parallel", "0", "--dry-run", "a"],
        ["multi", "-p", "0", "asgard-raid", "--yes", "a"],
        ["multi", "asgard-raid", "-p", "-1", "--dry-run", "a"],
        ["multi", "--parallel=-1", "asgard-raid", "--yes", "a"],
        ["multi", "-p0", "asgard-raid", "--yes", "a"],
        ["multi", "-p-1", "asgard-raid", "--yes", "a"],
        ["multi", "asgard-raid", "-p0", "--yes", "a"],
        ["multi", "asgard-raid", "-p-1", "--yes", "a"],
    ],
)
def test_cmd_multi_asgard_raid_parser_parallel_zero_exits_2(
    monkeypatch, capsys, argv
):
    from hw_genie import main

    parser = main._build_parser()
    args = parser.parse_args(argv)
    main._normalize_parsed_args(args)
    called = []

    def fake_run(*args, **kwargs):
        called.append(True)
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == 2
    assert "must be 1 or more" in capsys.readouterr().err
    assert not called


@pytest.mark.parametrize(
    "argv, expected_parallel",
    [
        (["multi", "--parallel", "2", "asgard-raid", "--yes", "a"], 2),
        (["multi", "asgard-raid", "--parallel", "2", "--yes", "a"], 2),
        (["multi", "-p", "2", "asgard-raid", "--yes", "a"], 2),
        (["multi", "asgard-raid", "-p", "2", "--yes", "a"], 2),
        (["multi", "--parallel=2", "asgard-raid", "--yes", "a"], 2),
        (["multi", "-p2", "asgard-raid", "--yes", "a"], 2),
        (["multi", "asgard-raid", "--parallel=2", "--yes", "a"], 2),
        (["multi", "asgard-raid", "-p2", "--yes", "a"], 2),
        (["multi", "--parallel", "1", "asgard-raid", "--yes", "a"], 1),
        (["multi", "asgard-raid", "--parallel", "1", "--yes", "a"], 1),
        (["multi", "-p", "1", "asgard-raid", "--yes", "a"], 1),
        (["multi", "asgard-raid", "-p", "1", "--yes", "a"], 1),
    ],
)
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_parser_parallel_positions(
    monkeypatch, argv, expected_parallel
):
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    parser = main._build_parser()
    args = parser.parse_args(argv)
    main._normalize_parsed_args(args)
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": (AsgardRaidRunResult(boss="maestro", dry_run=False, teams=[]), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", lambda items, dry_run=False: 0)

    main.cmd_multi(args)

    assert args.parallel == expected_parallel
    assert captured["max_parallel"] == expected_parallel


@pytest.mark.parametrize("value", ["1", "2"])
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_parser_dry_run_parallel_forced_to_one(
    monkeypatch, value
):
    from hw_genie import main
    from hw_genie.commands.asgard_raid import AsgardRaidRunResult

    parser = main._build_parser()
    args = parser.parse_args(
        ["multi", "asgard-raid", "--parallel", value, "--dry-run", "a"]
    )
    main._normalize_parsed_args(args)
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {
            "a": (
                AsgardRaidRunResult(boss="maestro", dry_run=True, teams=[]),
                None,
            )
        }

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_asgard_raid", lambda items, dry_run=False: 0)

    main.cmd_multi(args)

    assert args.parallel == int(value)
    assert captured["max_parallel"] == 1


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_daily_parallel_zero_not_rejected(monkeypatch):
    from hw_genie import main
    from hw_genie.runner import resolve_max_parallel

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": (None, RuntimeError("x"))}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 1)

    args = type(
        "A",
        (),
        {"mode": "daily", "accounts": ["a"], "parallel": 0, "debug": False},
    )()

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == 1
    assert captured["max_parallel"] == 0
    assert resolve_max_parallel(0, 4) == 4


def test_run_log_asgard_raid_matches_summary_semantics():
    from hw_genie.commands.asgard_raid import (
        ALL_ENABLED_TEAMS_SKIPPED_ERROR,
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
        _run_log_account_failure,
    )
    from hw_genie.runner import _PendingInterruptError

    def team(**kwargs):
        return AsgardRaidTeamResult(
            slot=1, memo=None, enabled=True, status=ResponseStatus.SUCCESS, **kwargs
        )

    ok = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[team(damage=10)],
    )
    assert ok.interrupted is False
    assert _run_log_account_failure("asgard-raid", ok, None) is None
    pending_err = _PendingInterruptError()
    assert _run_log_account_failure("asgard-raid", None, pending_err) is None
    assert _is_interrupted_account("asgard-raid", None, pending_err) is True
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (None, pending_err)})
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": True}
    ]
    assert summary is None
    cancelled_skip = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            )
        ],
    )
    assert cancelled_skip.interrupted is True
    assert _run_log_account_failure("asgard-raid", cancelled_skip, None) is None
    assert _is_interrupted_account("asgard-raid", cancelled_skip, None) is True
    entries, summary = _build_run_log_summary(
        "asgard-raid", {"a": (cancelled_skip, None)}
    )
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": True}
    ]
    assert summary is None
    cancelled_retry = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="cancelled after unresolved end",
                cancelled=True,
            )
        ],
        error="slot 1: cancelled after unresolved end",
    )
    assert cancelled_retry.interrupted is True
    assert cancelled_retry.failed_count == 1
    assert (
        _run_log_account_failure("asgard-raid", cancelled_retry, None)
        == "slot 1: cancelled after unresolved end"
    )
    assert _is_interrupted_account("asgard-raid", cancelled_retry, None) is True
    entries, summary = _build_run_log_summary(
        "asgard-raid", {"a": (cancelled_retry, None)}
    )
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "slot 1: cancelled after unresolved end",
            "interrupted": True,
        }
    ]
    assert summary == (
        "1 account(s) failed: a (slot 1: cancelled after unresolved end)"
    )
    all_skipped = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            )
        ],
        error=ALL_ENABLED_TEAMS_SKIPPED_ERROR,
        all_enabled_not_available=True,
    )
    assert (
        _run_log_account_failure("asgard-raid", all_skipped, None)
        == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    )
    assert _is_interrupted_account("asgard-raid", all_skipped, None) is False
    entries, summary = _build_run_log_summary(
        "asgard-raid", {"a": (all_skipped, None)}
    )
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": ALL_ENABLED_TEAMS_SKIPPED_ERROR,
            "interrupted": False,
        }
    ]
    assert summary == (
        f"1 account(s) failed: a ({ALL_ENABLED_TEAMS_SKIPPED_ERROR})"
    )
    for non_cooperative in (
        RuntimeError("boom"),
        KeyboardInterrupt("stop"),
        InterruptedError("other"),
        InterruptedError("not interrupted by user"),
        InterruptedError(" INTERRUPTED BY USER "),
    ):
        assert (
            _run_log_account_failure("asgard-raid", None, non_cooperative)
            is not None
        )
        assert (
            _is_interrupted_account("asgard-raid", None, non_cooperative) is False
        )

    errored = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="start failed",
            )
        ],
    )
    assert _run_log_account_failure("asgard-raid", errored, None) == "1 team(s) failed"
    assert _is_interrupted_account("asgard-raid", errored, None) is False
    run_error = AsgardRaidRunResult(boss="maestro", dry_run=False, error="boom")
    assert _run_log_account_failure("asgard-raid", run_error, None) == "boom"
    assert (
        _run_log_account_failure("asgard-raid", None, None)
        == "asgard-raid result unavailable"
    )


def test_worker_interrupted_error_is_not_pending_marker_for_asgard_raid():
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
        _run_log_account_failure,
    )
    from hw_genie.runner import (
        _PendingInterruptError,
        _is_pending_interrupt_exc,
    )

    worker_err = InterruptedError("interrupted by user")
    assert _is_pending_interrupt_exc(worker_err) is False
    assert _is_interrupted_account("asgard-raid", None, worker_err) is False
    assert (
        _run_log_account_failure("asgard-raid", None, worker_err)
        == "interrupted by user"
    )
    entries, summary = _build_run_log_summary(
        "asgard-raid", {"a": (None, worker_err)}
    )
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "interrupted by user",
            "interrupted": False,
        }
    ]
    assert summary == "1 account(s) failed: a (interrupted by user)"

    marker = _PendingInterruptError()
    assert str(marker) == "interrupted by user"
    assert _is_pending_interrupt_exc(marker) is True
    assert _is_interrupted_account("asgard-raid", None, marker) is True
    assert _run_log_account_failure("asgard-raid", None, marker) is None


@pytest.mark.parametrize("mode", ["toe", "invasion"])
def test_run_all_accounts_plain_interrupted_error_ok_for_toe_invasion(
    monkeypatch, capsys, mode
):
    from hw_genie import runner
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
        _run_log_account_failure,
    )

    runner.reset_cancel()
    try:
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())

        def routine(client, account):
            raise InterruptedError("interrupted by user")

        results = runner.run_all_accounts(
            routine, accounts=["a"], max_parallel=1
        )
        res, err = results["a"]
        assert res is None
        assert isinstance(err, InterruptedError)
        if mode == "toe":
            failed = runner.summarize_toe([("a", results["a"])])
        else:
            failed = runner.summarize_invasion([("a", results["a"])])
        assert failed == 0
        out = capsys.readouterr().out
        assert "interrupted" in out
        assert _is_interrupted_account(mode, None, err) is True
        assert _run_log_account_failure(mode, None, err) is None
        entries, summary = _build_run_log_summary(mode, {"a": results["a"]})
        assert entries == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert summary is None
    finally:
        runner.reset_cancel()


@pytest.mark.parametrize("mode", ["toe", "invasion"])
def test_run_all_accounts_worker_keyboard_interrupt_ok_for_toe_invasion(
    monkeypatch, capsys, mode
):
    from hw_genie import runner
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
        _run_log_account_failure,
    )

    runner.reset_cancel()
    try:
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())

        def routine(client, account):
            raise KeyboardInterrupt("worker stop")

        results = runner.run_all_accounts(
            routine, accounts=["a"], max_parallel=1
        )
        res, err = results["a"]
        assert res is None
        assert isinstance(err, InterruptedError)
        assert not isinstance(err, runner._PendingInterruptError)
        if mode == "toe":
            failed = runner.summarize_toe([("a", results["a"])])
        else:
            failed = runner.summarize_invasion([("a", results["a"])])
        assert failed == 0
        out = capsys.readouterr().out
        assert "interrupted" in out
        assert _is_interrupted_account(mode, None, err) is True
        assert _run_log_account_failure(mode, None, err) is None
        entries, summary = _build_run_log_summary(mode, {"a": results["a"]})
        assert entries == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert summary is None
    finally:
        runner.reset_cancel()


def test_record_future_result_cancelled_error_maps_to_pending_marker():
    from concurrent.futures import CancelledError

    from hw_genie import runner

    class _FakeFuture:
        def result(self):
            raise CancelledError

    results = {}
    runner._record_future_result(_FakeFuture(), "a", results)
    res, err = results["a"]
    assert res is None
    assert isinstance(err, runner._PendingInterruptError)
    assert runner._is_pending_interrupt_exc(err) is True


def test_run_all_accounts_worker_keyboard_interrupt_is_plain_interrupted_error(
    monkeypatch, caplog
):
    from hw_genie import runner
    from hw_genie.main import _is_interrupted_account, _run_log_account_failure

    runner.reset_cancel()
    try:
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())

        def routine(client, account):
            if account == "a":
                raise KeyboardInterrupt("worker stop")
            return f"ok-{account}"

        results = runner.run_all_accounts(
            routine, accounts=["a", "b"], max_parallel=1
        )
        assert runner.is_cancelled() is False
        res_a, err_a = results["a"]
        assert res_a is None
        assert isinstance(err_a, InterruptedError)
        assert not isinstance(err_a, runner._PendingInterruptError)
        assert str(err_a) == "interrupted by user"
        assert runner._is_pending_interrupt_exc(err_a) is False
        assert _is_interrupted_account("asgard-raid", None, err_a) is False
        assert (
            _run_log_account_failure("asgard-raid", None, err_a)
            == "interrupted by user"
        )
        assert results["b"] == ("ok-b", None)
        record = next(
            r
            for r in caplog.records
            if "worker raised KeyboardInterrupt" in r.getMessage()
        )
        assert "Account 'a'" in record.getMessage()
        assert record.exc_info is not None
        assert record.exc_info[0] is KeyboardInterrupt
        assert record.exc_info[2] is not None
    finally:
        runner.reset_cancel()


@pytest.mark.parametrize("mode", ["toe", "invasion"])
def test_run_all_accounts_pending_interrupt_marker_ok_for_toe_invasion(
    monkeypatch, capsys, mode
):
    from hw_genie import runner
    from hw_genie.main import _build_run_log_summary

    runner.reset_cancel()
    try:
        class _FakeFuture:
            def __init__(self):
                self._cancelled = False

            def done(self):
                return False

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self._cancelled = True
                return True

            def result(self):
                raise AssertionError("pending future result must not be read")

        fut = _FakeFuture()

        class _FakePool:
            def submit(self, fn, acc, routine):
                return fut

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(
            lambda c, a: None,
            accounts=["a"],
            max_parallel=1,
            cooperative_wait=True,
        )
        assert runner._is_pending_interrupt_exc(results["a"][1]) is True
        if mode == "toe":
            failed = runner.summarize_toe([("a", results["a"])])
        else:
            failed = runner.summarize_invasion([("a", results["a"])])
        assert failed == 0
        out = capsys.readouterr().out
        assert "interrupted" in out
        entries, summary = _build_run_log_summary(mode, {"a": results["a"]})
        assert entries == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert summary is None
    finally:
        runner.reset_cancel()


def test_run_all_accounts_main_thread_sigint_on_completed_future_cancels_pending(
    monkeypatch,
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _FakeFuture:
            def __init__(self, *, done, result=None, raise_on_first_result=False):
                self._done = done
                self._result = result
                self._raise_on_first_result = raise_on_first_result
                self._result_calls = 0
                self.cancel_called = False
                self._cancelled = False

            def done(self):
                return self._done

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                if not self._done:
                    self._cancelled = True
                    return True
                return False

            def exception(self):
                return None

            def result(self):
                self._result_calls += 1
                if self._raise_on_first_result and self._result_calls == 1:
                    raise KeyboardInterrupt
                return self._result

        fut_a = _FakeFuture(
            done=True,
            result=("a", "ok-a", None),
            raise_on_first_result=True,
        )
        fut_b = _FakeFuture(done=False)

        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakePool:
            def submit(self, fn, acc, routine):
                return {"a": fut_a, "b": fut_b}[acc]

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: iter([fut_a]),
        )
        results = runner.run_all_accounts(
            lambda c, a: None,
            accounts=["a", "b"],
            max_parallel=2,
            cooperative_wait=False,
        )
        assert runner.is_cancelled() is True
        assert fut_b.cancel_called is True
        assert fut_b.cancelled() is True
        assert results["a"] == ("ok-a", None)
        assert results["b"][0] is None
        assert isinstance(results["b"][1], runner._PendingInterruptError)
        assert (False, True) in shutdown_calls
    finally:
        runner.reset_cancel()


def test_run_all_accounts_incomplete_future_sigint_does_not_call_exception(
    monkeypatch,
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _FakeFuture:
            def __init__(self):
                self.cancel_called = False
                self._cancelled = False
                self.result_calls = 0

            def done(self):
                return False

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                self._cancelled = True
                return True

            def exception(self):
                raise AssertionError("exception() must not be called for incomplete future")

            def result(self):
                self.result_calls += 1
                raise KeyboardInterrupt

        fut = _FakeFuture()

        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakePool:
            def submit(self, fn, acc, routine):
                return fut

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: iter([fut]),
        )
        results = runner.run_all_accounts(
            lambda c, a: None, accounts=["a"], max_parallel=1
        )
        assert runner.is_cancelled() is True
        assert fut.cancel_called is True
        assert fut.result_calls == 1
        assert results["a"][0] is None
        assert isinstance(results["a"][1], runner._PendingInterruptError)
        assert (False, True) in shutdown_calls
    finally:
        runner.reset_cancel()


def test_run_all_accounts_done_future_worker_error_with_cancel_uses_cancel_handler(
    monkeypatch,
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _FakeFuture:
            def __init__(self, *, done):
                self._done = done
                self._cancelled = False
                self.cancel_called = False

            def done(self):
                return self._done

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                if not self._done:
                    self._cancelled = True
                    return True
                return False

            def exception(self):
                return KeyboardInterrupt("worker") if self._done else None

            def result(self):
                if self._done:
                    runner.request_cancel()
                    raise KeyboardInterrupt("worker")
                return None

        fut_a = _FakeFuture(done=True)
        fut_b = _FakeFuture(done=False)

        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakePool:
            def submit(self, fn, acc, routine):
                return {"a": fut_a, "b": fut_b}[acc]

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: iter([fut_a]),
        )
        results = runner.run_all_accounts(
            lambda c, a: None,
            accounts=["a", "b"],
            max_parallel=2,
            cooperative_wait=False,
        )
        assert runner.is_cancelled() is True
        assert fut_b.cancel_called is True
        assert fut_b.cancelled() is True
        assert results["a"][0] is None
        assert isinstance(results["a"][1], InterruptedError)
        assert not isinstance(results["a"][1], runner._PendingInterruptError)
        assert isinstance(results["b"][1], runner._PendingInterruptError)
        assert (False, True) in shutdown_calls
    finally:
        runner.reset_cancel()


def test_run_all_accounts_cooperative_wait_worker_keyboard_interrupt_is_plain(
    monkeypatch, caplog
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _FakeFuture:
            def done(self):
                return True

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def exception(self):
                return KeyboardInterrupt("worker stop")

            def result(self):
                raise KeyboardInterrupt("worker stop")

        fut = _FakeFuture()

        class _FakePool:
            def submit(self, fn, acc, routine):
                return fut

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(
            lambda c, a: None,
            accounts=["a"],
            max_parallel=1,
            cooperative_wait=True,
        )
        res, err = results["a"]
        assert res is None
        assert isinstance(err, InterruptedError)
        assert not isinstance(err, runner._PendingInterruptError)
        assert str(err) == "interrupted by user"
        assert runner._is_pending_interrupt_exc(err) is False
        record = next(
            r
            for r in caplog.records
            if "worker raised KeyboardInterrupt" in r.getMessage()
        )
        assert "Account 'a'" in record.getMessage()
        assert record.exc_info is not None
        assert record.exc_info[0] is KeyboardInterrupt
        assert record.exc_info[2] is not None
    finally:
        runner.reset_cancel()


def test_summarize_asgard_raid_non_interrupt_error_fails(capsys):
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
    )
    from hw_genie.runner import summarize_asgard_raid

    failed = summarize_asgard_raid([("a", (None, RuntimeError("boom")))])
    assert failed == 1
    out = capsys.readouterr().out
    assert "boom" in out

    plain = InterruptedError("interrupted by user")
    failed = summarize_asgard_raid([("a", (None, plain))])
    assert failed == 1
    out = capsys.readouterr().out
    assert "interrupted by user" in out
    assert _is_interrupted_account("asgard-raid", None, plain) is False
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (None, plain)})
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "interrupted by user",
            "interrupted": False,
        }
    ]
    assert summary == "1 account(s) failed: a (interrupted by user)"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_default_all_accounts(monkeypatch):
    from hw_genie import main

    monkeypatch.setattr(
        "hw_genie.runner.list_account_aliases", lambda: ["x", "y"]
    )
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["accounts"] = accounts
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)

    args = type("A", (), {"mode": "full", "accounts": [], "parallel": None, "debug": False})()
    main.cmd_multi(args)
    # empty accounts -> all accounts used
    assert captured["accounts"] == ["x", "y"]


def test_quests_routine_calls_run_quest_execute(monkeypatch):
    """quests_routine wraps run_quest_execute non-interactively."""
    from hw_genie import runner

    calls = {}
    fake_client = object()

    def fake_execute(client, account_alias=None, dry_run=False, confirm=False):
        calls["client"] = client
        calls["account_alias"] = account_alias
        calls["dry_run"] = dry_run
        calls["confirm"] = confirm
        return ([{"account": account_alias, "quest_id": 10024, "quest_name": "x"}], [], [])

    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_execute)

    routine = runner.quests_routine()
    result = routine(fake_client, "alpha")

    assert calls == {
        "client": fake_client,
        "account_alias": "alpha",
        "dry_run": False,
        "confirm": True,
    }
    assert result[0][0]["quest_id"] == 10024
    assert result[1] == []
    assert result[2] == []


def test_quests_routine_forwards_dry_run(monkeypatch):
    from hw_genie import runner

    calls = {}

    def fake_execute(client, account_alias=None, dry_run=False, confirm=False):
        calls["dry_run"] = dry_run
        return ([], [], [])

    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_execute)
    runner.quests_routine(dry_run=True)(object(), "alpha")
    assert calls["dry_run"] is True


def test_daily_routine_runs_quest_completion(monkeypatch):
    """daily_routine completes enabled quests without failing the run."""
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    calls = {}
    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )
    fake_client = type("C", (), {})()
    fake_client.exchange_stones = lambda: type("R", (), {"exchange_info": None})()
    fake_client.fetch_player_status = lambda: status

    def fake_daily(client, **kwargs):
        return "ok"

    def fake_quests(
        client, account_alias=None, dry_run=False, confirm=False, verbose=True, player_status=None
    ):
        calls["quests"] = (account_alias, dry_run, confirm, verbose)
        calls["player_status"] = player_status
        # quest failures are reported by the command, not raised
        return ([], [{"account": account_alias, "quest_id": 1, "quest_name": "q", "step": "x", "error": "boom"}], [])

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_quests)
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": None,
    )

    result = runner.daily_routine(fake_client, "acc")
    assert result is not None
    assert result.status == status
    assert result.quests_succeeded == 0
    assert result.quests_failed == 1
    assert calls["quests"] == ("acc", False, True, False)
    assert calls["player_status"] is status


def test_summarize_quests_counts_failures(capsys):
    from hw_genie.runner import summarize_quests

    results = [
        ("alpha", (([{"quest_id": 10024}], [], []), None)),
        ("beta", (([], [{"quest_id": 10028, "error": "bought"}], []), None)),
        ("gamma", (None, ValueError("x"))),
    ]
    failed = summarize_quests(results)
    out = capsys.readouterr().out
    assert failed == 2
    assert "alpha" in out
    assert "beta" in out
    assert "gamma" in out
    assert "Multi-quest summary" in out
    assert "Failed (2)" in out
    # ok counts only accounts without quest failures (alpha only)
    assert "1 account(s) completed, ❌ 2 failed." in out


def test_summarize_quests_shows_skipped_column(capsys):
    """Skipped (quest_defaults disabled) quests appear as a count column."""
    from hw_genie.runner import summarize_quests

    results = [
        ("alpha", (([{"quest_id": 10024}], [], [10007, 10028]), None)),
        ("beta", (([], [], [10007]), None)),
    ]
    failed = summarize_quests(results)
    out = capsys.readouterr().out
    assert failed == 0
    assert "⏭️ Skipped" in out
    assert "2 account(s) completed, ❌ 0 failed." in out


def test_summarize_quests_unavailable_result_marks_failed(capsys):
    """A routine result that is not a (succeeded, failed, skipped) triple is a failure."""
    from hw_genie.runner import summarize_quests

    failed = summarize_quests([("alpha", ("unexpected", None))])
    out = capsys.readouterr().out
    assert failed == 1
    assert "alpha (quest result unavailable)" in out
    assert "0 account(s) completed, ❌ 1 failed." in out


def test_summarize_quests_dry_run_uses_planned(capsys):
    """dry-run サマリは completed ではなく planned と表示する（何も実行していないため）。"""
    from hw_genie.runner import summarize_quests

    results = [
        ("alpha", (([{"quest_id": 10024}], [], []), None)),
        ("beta", (([], [{"quest_id": 10028, "error": "bought"}], []), None)),
    ]
    failed = summarize_quests(results, dry_run=True)
    out = capsys.readouterr().out
    assert failed == 1
    assert "1 account(s) planned, ❌ 1 failed." in out
    assert "completed" not in out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_quests_success_exits_zero(monkeypatch):
    """multi quests with no failed quests exits 0."""
    from hw_genie import main

    monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
    monkeypatch.setattr("hw_genie.runner.summarize_quests", lambda items, dry_run=False: 0)

    args = type("A", (), {"mode": "quests", "accounts": [], "parallel": None, "debug": False})()
    main.cmd_multi(args)  # must not raise SystemExit


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_dry_run_rejected_outside_quests(monkeypatch):
    """--dry-run with daily/full is rejected: those modes always execute."""
    from hw_genie import main

    for mode in ("daily", "full"):
        args = type("A", (), {"mode": mode, "accounts": [], "parallel": None, "debug": False, "dry_run": True})()
        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)
        assert exc.value.code == 2


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_quests_mode_exits_on_failure(monkeypatch):
    """multi quests routes to quests_routine + summarize_quests and exits 1."""
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routine"] = routine
        return {"a": ((1, 2), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    # cmd_multi imports summarize_quests inside the function, so patch the
    # runner module (the import source) rather than main's namespace.
    monkeypatch.setattr("hw_genie.runner.summarize_quests", lambda items, dry_run=False: 1)

    args = type("A", (), {"mode": "quests", "accounts": [], "parallel": None, "debug": False})()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert callable(captured["routine"])


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_records_run_log_ok(monkeypatch):
    """cmd_multi は成功時に status=ok / error_summary=None で run_logs に記録する。"""
    from hw_genie import main
    from hw_genie.core.client import PlayerStatus

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return 1

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        print("progress line")
        from hw_genie.runner import DailyRunResult

        return {"a": (DailyRunResult(PlayerStatus(name="Alpha", level=130)), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)
    # cmd_multi imports record_run_log inside the function, so patch the
    # run_log module (the import source) rather than main's namespace.
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
    main.cmd_multi(args)

    assert records["mode"] == "daily"
    assert records["status"] == "ok"
    assert records["exit_code"] == 0
    assert records["accounts"] == [{"account": "a", "ok": True, "error": None, "interrupted": False}]
    assert records["error_summary"] is None
    assert "progress line" in records["log_text"]


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_records_run_log_business_failure(monkeypatch):
    """quests の失敗は例外なしでも failed として per-account に記録される。"""
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return 1

    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {
            "a": ((["q1"], ["q10024"], []), None)
        },
    )
    monkeypatch.setattr("hw_genie.runner.summarize_quests", lambda items, dry_run=False: 1)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type("A", (), {"mode": "quests", "accounts": ["a"], "parallel": 1, "debug": False, "dry_run": False})()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1

    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["accounts"] == [
        {"account": "a", "ok": False, "error": "1 quest(s) failed", "interrupted": False}
    ]
    assert records["error_summary"] == "1 account(s) failed: a (1 quest(s) failed)"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_rerun_line_for_failed_account(monkeypatch, capsys):
    """失敗時は失敗アカウントと再実行コマンド（元オプション保持）を出す。"""
    from hw_genie import main, runner
    from hw_genie.core.client import PlayerStatus

    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {
            "Alice": (runner.DailyRunResult(PlayerStatus(name="Alice", level=130)), None),
            "Bob": (None, RuntimeError("boom")),
        },
    )
    monkeypatch.setattr("hw_genie.runner.summarize", lambda items: 1)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **kwargs: 1)

    args = type(
        "A",
        (),
        {
            "mode": "daily",
            "accounts": ["Alice", "Bob"],
            "parallel": 1,
            "debug": False,
            "iterations": 5,
            "_cli_argv": ["multi", "daily", "--iterations", "5", "Alice", "Bob"],
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1

    out = capsys.readouterr().out
    assert "Failed account(s): Bob" in out
    rerun_lines = [line for line in out.splitlines() if "Rerun failed" in line]
    assert len(rerun_lines) == 1
    rerun = rerun_lines[0]
    assert "hw-genie multi daily --iterations 5 Bob" in rerun
    assert "Alice" not in rerun


def test_main_old_fats_wish_alias_rerun_line_uses_normalized_argv(
    monkeypatch, capsys
):
    """旧 fats-wish エイリアス実行でも再実行コマンドは正式名で表示される。"""
    from hw_genie import main as main_mod
    from hw_genie.core import database as db_mod

    captured = {}

    def fake_cmd_multi(args):
        captured["argv"] = list(args._cli_argv)
        captured["mode"] = args.mode
        main_mod._print_failed_accounts(
            args,
            [{"account": "Alice", "ok": True}, {"account": "Bob", "ok": False}],
        )

    orig_build = main_mod._build_parser

    def build_with_fake_multi():
        parser = orig_build()
        multi_parser = main_mod._subparser_choices(parser)["multi"]
        multi_parser.set_defaults(func=fake_cmd_multi)
        for leaf in main_mod._subparser_choices(multi_parser).values():
            leaf.set_defaults(func=fake_cmd_multi)
        return parser

    monkeypatch.setattr(main_mod, "_build_parser", build_with_fake_multi)
    monkeypatch.setattr(main_mod, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "set_quiet", lambda *a, **k: None)
    monkeypatch.setattr(db_mod, "ensure_env_loaded", lambda: None)
    monkeypatch.setattr(db_mod, "init_db", lambda *a, **k: None)
    monkeypatch.setattr(db_mod, "install_token_masking_filter", lambda: None)

    main_mod.main(["multi", "fats-wish", "Alice", "Bob"])

    assert captured == {
        "argv": ["multi", "fates-wish", "Alice", "Bob"],
        "mode": "fates-wish",
    }
    out = capsys.readouterr().out
    assert "Rerun failed account(s): hw-genie multi fates-wish Bob" in out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_rerun_line_keeps_option_value_named_like_account(monkeypatch, capsys):
    """--team の値と同名アカウントがあっても値だけが残りアカウントは除去される。"""
    from hw_genie import main

    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {
            "Alice": ({"error": None}, None),
            "Bob": (None, RuntimeError("boom")),
        },
    )
    monkeypatch.setattr("hw_genie.runner.summarize_arena_watch", lambda items, dry_run=False: 1)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **kwargs: 1)

    args = type(
        "A",
        (),
        {
            "mode": "arena-watch",
            "accounts": ["Alice", "Bob"],
            "parallel": 1,
            "debug": False,
            "team": "Alice",
            "target_heroes": None,
            "interval": 60,
            "max_polls": None,
            "once": False,
            "capture": False,
            "execute": False,
            "yes": True,
            "dry_run": False,
            "_cli_argv": [
                "multi", "arena-watch", "--team", "Alice", "Alice", "--once", "Bob",
            ],
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1

    rerun = [line for line in capsys.readouterr().out.splitlines() if "Rerun failed" in line][0]
    assert "--team Alice" in rerun
    assert rerun.count("Alice") == 1
    assert rerun.rstrip().endswith("Bob")


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_main_quiet_suppressed_unless_debug(monkeypatch, capsys):
    """quiet は runner 進捗を抑止するが、--debug 同時指定時は無効になる。"""
    from hw_genie import main
    from hw_genie.core.client import PlayerStatus
    from hw_genie.runner import ToeProgressDashboard, set_quiet

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        ToeProgressDashboard().update("Alice", "dashboard-marker", force=True)
        from hw_genie.runner import DailyRunResult

        return {"Alice": (DailyRunResult(PlayerStatus(name="Alice", level=130)), None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **kwargs: 1)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    monkeypatch.setattr(main, "setup_logging", lambda debug=False, quiet=False: None)

    try:
        main.main(["multi", "daily", "Alice", "--quiet"])
        assert "dashboard-marker" not in capsys.readouterr().out

        main.main(["multi", "daily", "Alice", "--debug", "--quiet"])
        assert "dashboard-marker" in capsys.readouterr().out
    finally:
        set_quiet(False)


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_records_run_log_on_exception(monkeypatch):
    """run_all_accounts が例外を投げたら failed で記録し、例外は再送出される。"""
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return None

    def boom(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        raise RuntimeError("boom")

    monkeypatch.setattr("hw_genie.main.run_all_accounts", boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
    with pytest.raises(RuntimeError):
        main.cmd_multi(args)

    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["error_summary"] == "boom"
    assert "Traceback" in records["log_text"]


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_records_run_log_on_interrupt(monkeypatch):
    """KeyboardInterrupt は exit_code=130 で failed 記録され、再送出される。"""
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return None

    def interrupt(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        raise KeyboardInterrupt

    monkeypatch.setattr("hw_genie.main.run_all_accounts", interrupt)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
    with pytest.raises(KeyboardInterrupt):
        main.cmd_multi(args)

    assert records["status"] == "failed"
    assert records["exit_code"] == 130


@pytest.mark.parametrize("code", ["msg", None])
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_records_non_int_systemexit_as_exit_code_one(monkeypatch, code):
    """Non-integer SystemExit codes record exit_code=1 in failed run logs."""
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return None

    def exit_boom(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        raise SystemExit(code)

    monkeypatch.setattr("hw_genie.main.run_all_accounts", exit_boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type(
        "A",
        (),
        {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False},
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == code
    assert records["status"] == "failed"
    assert records["exit_code"] == 1


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_quests_reads_dry_run_flag(monkeypatch):
    """--dry-run is forwarded to quests_routine (getattr keeps old args safe)."""

    captured = {}

    def fake_builder(dry_run=False):
        captured["dry_run"] = dry_run
        return lambda c, a: ([], [], [])

    monkeypatch.setattr("hw_genie.runner.quests_routine", fake_builder)
    monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
    monkeypatch.setattr("hw_genie.runner.summarize_quests", lambda items, dry_run=False: 0)

    # args without dry_run attribute (legacy shape) -> default False
    from hw_genie import main

    args = type("A", (), {"mode": "quests", "accounts": [], "parallel": None, "debug": False})()
    main.cmd_multi(args)
    assert captured["dry_run"] is False

    # args WITH dry_run=True -> forwarded
    args2 = type("A", (), {"mode": "quests", "accounts": [], "parallel": None, "debug": False, "dry_run": True})()
    main.cmd_multi(args2)
    assert captured["dry_run"] is True


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_quests_dry_run_runs_sequentially(monkeypatch):
    """multi quests --dry-run runs accounts sequentially to keep the plan order readable."""
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallels"].append(max_parallel)
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.quests_routine", lambda dry_run=False: lambda c, a: ([], [], []))
    monkeypatch.setattr("hw_genie.runner.summarize_quests", lambda items, dry_run=False: 0)

    captured["max_parallels"] = []
    args = type("A", (), {"mode": "quests", "accounts": [], "parallel": 4, "debug": False, "dry_run": True})()
    main.cmd_multi(args)
    assert captured["max_parallels"] == [1]

    args2 = type("A", (), {"mode": "quests", "accounts": [], "parallel": 4, "debug": False, "dry_run": False})()
    main.cmd_multi(args2)
    assert captured["max_parallels"] == [1, 4]


@pytest.mark.parametrize(
    ("mode", "dry_run", "parallel", "expected_max_parallel"),
    [
        ("consumable", True, 4, 1),
        ("consumable", False, 4, 4),
        ("seers-game", True, 4, 1),
        ("seers-game", False, 4, 4),
        ("fates-wish", True, 4, 1),
        ("fates-wish", False, 4, 4),
        ("invasion", True, 4, 1),
        ("invasion", False, 4, 4),
        ("power-tournament", True, 4, 1),
        ("power-tournament", False, 4, 4),
        ("web-gift", True, 4, 1),
        ("web-gift", False, 4, 4),
        ("gift-up", True, 4, 1),
        ("gift-up", False, 4, 4),
        ("gift-reset", True, 4, 1),
        ("gift-reset", False, 4, 4),
        ("skill-up", True, 4, 1),
        ("skill-up", False, 4, 4),
        ("challenge", True, 4, 1),
        ("challenge", False, 4, 4),
        ("arena-watch", True, 4, 4),
        ("arena-watch", False, 4, 4),
        ("arena-watch", True, None, None),
        ("arena-watch", False, None, None),
    ],
)
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_mode_parallel_policy_for_dry_run_and_real(
    monkeypatch, mode, dry_run, parallel, expected_max_parallel
):
    from hw_genie import main, runner

    if mode == "web-gift":
        monkeypatch.setattr(
            "hw_genie.runner.web_gift_status_routine",
            lambda client, account: None,
        )
        monkeypatch.setattr("hw_genie.runner.summarize_web_gifts", lambda *a, **k: 0)
        if not dry_run:
            from types import SimpleNamespace

            monkeypatch.setattr(
                "hw_genie.core.web_gifts.sync_catalog",
                lambda *a, **k: SimpleNamespace(warnings=[]),
            )
    else:
        builder_by_mode = {
            "consumable": "consumable_routine",
            "seers-game": "seers_game_routine",
            "fates-wish": "fates_wish_routine",
            "invasion": "invasion_routine",
            "power-tournament": "power_tournament_routine",
            "gift-up": "gift_up_routine",
            "gift-reset": "gift_reset_routine",
            "skill-up": "skill_up_routine",
            "challenge": "challenge_routine",
            "arena-watch": "arena_watch_routine",
        }
        summarizer_by_mode = {
            "consumable": "summarize_consumable",
            "seers-game": "summarize_seers_game",
            "fates-wish": "summarize_fates_wish",
            "invasion": "summarize_invasion",
            "power-tournament": "summarize_power_tournament",
            "gift-up": "summarize_gift",
            "gift-reset": "summarize_gift",
            "skill-up": "summarize_skill",
            "challenge": "summarize_challenge",
            "arena-watch": "summarize_arena_watch",
        }
        monkeypatch.setattr(
            f"hw_genie.runner.{builder_by_mode[mode]}",
            lambda *a, **k: (lambda client, account: None),
        )
        monkeypatch.setattr(
            f"hw_genie.runner.{summarizer_by_mode[mode]}",
            lambda *a, **k: 0,
        )
    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)
    args = type(
        "A",
        (),
        {
            "mode": mode,
            "accounts": ["a"],
            "parallel": parallel,
            "debug": False,
            "dry_run": dry_run,
            "yes": True,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
            "seeds": 2,
            "threshold": 250,
            "max_attempts": None,
            "farm": False,
            "max_wins": None,
            "battle_delay": None,
            "chapter_id": None,
            "stop_before_last": False,
            "surrender_before_last": False,
            "top": 3,
            "limit": None,
            "max_power": None,
            "pick": 2,
            "max_games": None,
            "lib": None,
            "method": None,
            "team": "atk1",
            "target_heroes": None,
            "interval": 60 if mode == "arena-watch" else None,
            "watch": False,
            "max_runs": None,
            "max_polls": None,
            "once": False,
            "execute": False,
            "capture": False,
            "challenge_user_id": None,
            "challenge_type": None,
            "challenge_wait": 10,
        },
    )()

    main.cmd_multi(args)

    assert captured["max_parallel"] == expected_max_parallel
    if mode == "arena-watch" and parallel is None:
        monkeypatch.setenv("HW_MAX_PARALLEL", "7")
        assert runner.resolve_max_parallel(captured["max_parallel"], 10) == 7


def test_daily_routine_invokes_run_daily_raid(monkeypatch):
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    calls = {}
    events = []
    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )

    class FakeClient:
        def exchange_stones(self):
            events.append("exchange")
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            events.append("status")
            return status

    fake_client = FakeClient()

    def fake_daily(client, item_payload=None, account_alias=None, item_max_iterations=9999, **kwargs):
        calls["client"] = client
        calls["account"] = account_alias
        calls["item_payload"] = item_payload
        calls["kwargs"] = kwargs
        events.append("daily")
        return "ok"

    def fake_quests(*args, **kwargs):
        events.append("quests")
        calls["player_status"] = kwargs.get("player_status")
        return ([{"quest_id": 1}], [{"quest_id": 2}], [3])

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_quests)
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": {"mission_id": 123, "calls": [{"args": {"id": 123}}]},
    )
    # daily_routine fetches status once, reuses it for the quest guard and
    # summary table, then exchanges stones once.
    result = runner.daily_routine(fake_client, "acc")
    assert result is not None
    assert result.status == status
    assert result.quests_succeeded == 1
    assert result.quests_failed == 1
    assert calls["player_status"] is status
    assert calls["client"] is fake_client
    assert calls["account"] == "acc"
    assert calls["item_payload"]["mission_id"] == 123
    assert calls["item_payload"]["calls"][0]["args"]["id"] == 123
    assert calls["kwargs"] == {
        "hero_mission_ids": None,
        "hero_allow_recovery": False,
        "hero_shop_ids": None,
        "exchange": False,
        "status_check": False,
        "verbose": False,
    }
    assert events == ["daily", "status", "quests", "exchange"]


def test_daily_routine_threads_item_max_iterations(monkeypatch):
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    class FakeClient:
        def exchange_stones(self):
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            return PlayerStatus(name="Alpha", level=130)

    captured = {}

    def fake_daily(client, item_payload=None, account_alias=None, item_max_iterations=9999, **kwargs):
        captured["item_max_iterations"] = item_max_iterations
        return "ok"

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr(
        "hw_genie.commands.quests.run_quest_execute", lambda *a, **k: ([], [], [])
    )
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": {"mission_id": 123, "calls": [{"args": {"id": 123}}]},
    )

    runner.daily_routine(FakeClient(), "acc", item_max_iterations=7)
    assert captured["item_max_iterations"] == 7


def test_full_routine_threads_item_max_iterations(monkeypatch):
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    class FakeClient:
        def exchange_stones(self):
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            return PlayerStatus(name="Alpha", level=130)

    calls = {}

    def fake_daily(client, item_payload=None, account_alias=None, item_max_iterations=9999, **kwargs):
        calls["item_max_iterations"] = item_max_iterations
        calls["kwargs"] = kwargs
        return "ok"

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr(
        "hw_genie.commands.quests.run_quest_execute", lambda *a, **k: ([], [], [])
    )
    monkeypatch.setattr(
        "hw_genie.commands.hero_shopping.TARGET_SHOP_IDS", ["SHOP1"]
    )

    runner.full_routine(FakeClient(), "acc", item_max_iterations=3)
    assert calls["item_max_iterations"] == 3
    assert calls["kwargs"]["hero_allow_recovery"] is True
    assert calls["kwargs"]["hero_shop_ids"] == ["SHOP1"]
    assert calls["kwargs"]["exchange"] is False
    assert calls["kwargs"]["status_check"] is False
    assert calls["kwargs"]["verbose"] is False


def test_daily_routine_skips_item_raid_without_mission_id(monkeypatch):
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    calls = {}

    class FakeClient:
        def exchange_stones(self):
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            return PlayerStatus(name="Alpha", level=130)

    def fake_daily(client, item_payload=None, account_alias=None, item_max_iterations=9999, **kwargs):
        calls["item_payload"] = item_payload
        return "ok"

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr(
        "hw_genie.commands.quests.run_quest_execute",
        lambda *a, **k: ([], [], []),
    )
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": None,
    )
    runner.daily_routine(FakeClient(), "acc")
    # No stored mission id -> item raid is skipped (None), not a broken payload.
    assert calls["item_payload"] is None


def test_build_item_raid_payload_shape(monkeypatch):
    from hw_genie.core.session_manager import SessionManager

    monkeypatch.setattr(
        SessionManager, "get_last_mission_id", staticmethod(lambda account="default": 42)
    )
    payload = SessionManager.build_item_raid_payload("acc")
    assert payload["mission_id"] == 42
    call = payload["calls"][0]
    assert call["name"] == "missionRaid"
    assert call["args"]["id"] == 42
    assert call["ident"] == "body"
    # No mission id -> None (skip)
    monkeypatch.setattr(
        SessionManager, "get_last_mission_id", staticmethod(lambda account="default": None)
    )
    assert SessionManager.build_item_raid_payload("acc") is None


def test_full_routine_single_hero_raid_shop_and_exchange(monkeypatch):
    """full runs one hero raid, one merged shop, one status fetch, quests and one exchange."""
    from hw_genie import runner
    from hw_genie.commands.hero_raid import DEFAULT_HERO_MISSION_IDS
    from hw_genie.commands.hero_shopping import PET_POTION_SLOT_ID  # noqa: F401 - import check
    from hw_genie.commands.hero_shopping import TARGET_SHOP_IDS
    from hw_genie.core.client import PlayerStatus

    events = []
    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )

    class FakeClient:
        def exchange_stones(self):
            events.append("exchange")
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            events.append("status")
            return status

        def sleep(self):
            pass

    fake_client = FakeClient()

    def fake_hero_raid(client, mission_ids, times=3, allow_recovery=True, **kwargs):
        events.append("hero")
        assert list(mission_ids) == list(DEFAULT_HERO_MISSION_IDS)
        assert times == 3
        assert allow_recovery is True
        assert kwargs == {
            "status_check": False,
            "exchange": False,
            "verbose": False,
        }
        return ([], 0, None)

    def fake_item_raid(client, payload, **kwargs):
        events.append("item")
        assert kwargs == {"account": "acc", "max_iterations": 9999, "status_check": False, "verbose": False}

    def fake_shop(client, **kwargs):
        events.append("shop")
        assert kwargs == {
            "buy_soul_shop_items": True,
            "hero_shop_ids": TARGET_SHOP_IDS,
            "buy_pet_potions": True,
            "buy_town_shop_items": True,
            "verbose": False,
        }
        return ([], None)

    def fake_quests(client, **kwargs):
        events.append("quests")
        assert kwargs == {
            "account_alias": "acc",
            "dry_run": False,
            "confirm": True,
            "verbose": False,
            "player_status": status,
        }
        return ([{"quest_id": 1}], [], [])

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_hero_raid", fake_hero_raid)
    monkeypatch.setattr("hw_genie.commands.daily_raid.run_item_raid", fake_item_raid)
    monkeypatch.setattr("hw_genie.commands.daily_raid.run_hero_shopping", fake_shop)
    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_quests)
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": {"mission_id": 123, "calls": [{"args": {"id": 123}}]},
    )

    result = runner.full_routine(fake_client, "acc")
    assert result is not None
    assert result.status == status
    assert result.quests_succeeded == 1
    assert result.quests_failed == 0
    assert events == ["hero", "item", "shop", "status", "quests", "exchange"]


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_limits_to_named_account(monkeypatch):
    """`hw-genie multi daily account1` forwards exactly that account (6a)."""
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["accounts"] = accounts
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)

    args = type("A", (), {"mode": "daily", "accounts": ["account1"], "parallel": None, "debug": False})()
    main.cmd_multi(args)
    assert captured["accounts"] == ["account1"]


def test_run_all_accounts_respects_max_parallel(monkeypatch):
    """Worker count passed to ThreadPoolExecutor equals the resolved cap (6b).

    The cap is min(HW_MAX_PARALLEL, account_count); unbounded (0/unset) means
    account_count (i.e. all at once).
    """
    import concurrent.futures
    from hw_genie import runner

    accounts = [f"a{i}" for i in range(10)]

    monkeypatch.setattr(
        "hw_genie.runner.SessionManager.list_accounts", lambda: accounts
    )
    monkeypatch.setattr(
        "hw_genie.runner.load_session_headers", lambda acc: {"x-auth-token": acc}
    )
    monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: object())

    seen_workers = {}

    real_tpe = concurrent.futures.ThreadPoolExecutor

    def spy_tpe(max_workers=None, *a, **k):
        seen_workers["max_workers"] = max_workers
        return real_tpe(max_workers=max_workers, *a, **k)

    # runner imports ThreadPoolExecutor by name, so patch the bound reference.
    monkeypatch.setattr(runner, "ThreadPoolExecutor", spy_tpe)

    # 1) Explicit cap is honored and clamped to account count.
    runner.run_all_accounts(lambda c, a: None, accounts=accounts, max_parallel=3)
    assert seen_workers["max_workers"] == 3

    # 2) Unbounded (None / HW_MAX_PARALLEL unset) -> all accounts at once.
    seen_workers.clear()
    monkeypatch.delenv("HW_MAX_PARALLEL", raising=False)
    runner.run_all_accounts(lambda c, a: None, accounts=accounts, max_parallel=None)
    assert seen_workers["max_workers"] == 10

    # 3) HW_MAX_PARALLEL env > account count is clamped down.
    seen_workers.clear()
    monkeypatch.setenv("HW_MAX_PARALLEL", "50")
    runner.run_all_accounts(lambda c, a: None, accounts=accounts, max_parallel=None)
    assert seen_workers["max_workers"] == 10


def test_write_lock_serializes_writes(monkeypatch):
    """Concurrent update_config calls must serialize via the real _wal_io_lock (6c).

    ``repository._wal_io_lock`` is the process-wide lock (shared with the
    connect-time ``pull()`` / commit-time ``push()``) used by ``update_config``
    to serialize writes
    (no concurrent writers -> no "database is locked" / ``wal_insert_begin
    failed``). We replace it with a composing counting lock that delegates to a
    real ``threading.Lock`` and records the max number of simultaneous holders,
    then drive concurrent writers and prove the peak is 1.
    """
    import threading
    from hw_genie.core import database as db_module
    from hw_genie.core import repository

    # The production invariant: update_config and connect-time pull /
    # commit-time push share the same process-wide lock (RLock -- reentrant, so
    # a write transaction may open its own connection whose pull() re-acquires it).
    assert repository._wal_io_lock is db_module._wal_io_lock
    lock = repository._wal_io_lock
    lock.acquire()
    lock.acquire()  # reentrant: a plain Lock would deadlock here
    lock.release()
    lock.release()

    peak = {"n": 0}
    lock_state = {"n": 0}
    guard = threading.Lock()
    inner = threading.Lock()

    class CountingLock:
        def __enter__(self):
            inner.acquire()
            with guard:
                lock_state["n"] += 1
                peak["n"] = max(peak["n"], lock_state["n"])
            return self

        def __exit__(self, *exc):
            with guard:
                lock_state["n"] -= 1
            inner.release()
            return False

    monkeypatch.setattr(repository, "_wal_io_lock", CountingLock())

    # Fake session: commit simulates work. update_config holds the (now counting)
    # _wal_io_lock around this, so concurrent commits must serialize.
    import contextlib

    def fake_commit(self):
        time.sleep(0.01)

    @contextlib.contextmanager
    def fake_session():
        dummy_q = type("Q", (), {"filter": lambda *a, **k: dummy_q, "first": lambda *a, **k: None})()
        yield type("DB", (), {"query": lambda *a, **k: dummy_q, "add": lambda *a, **k: None,
                              "flush": lambda *a, **k: None, "commit": fake_commit,
                              "rollback": lambda *a, **k: None})()

    monkeypatch.setattr(repository, "get_write_session_local", lambda: lambda: fake_session())

    threads = [
        threading.Thread(
            target=lambda i=i: repository.SessionRepository().update_config(
                f"acc{i}", {"player": {"id": i}}
            )
        )
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # The real _wal_io_lock was exercised: at most one holder at any time.
    assert peak["n"] <= 1
    # And it was actually acquired by every writer.
    assert peak["n"] == 1


def test_main_sets_logging_level_info(monkeypatch):
    """Default (non-debug) run configures the root logger at INFO (6e).

    Exercises the real ``setup_logging`` helper used by main() (not stdlib
    basicConfig directly), and asserts the level even when a handler already
    exists (mirrors main() calling setup_logging before install_token_masking_filter
    adds its token-masking handler).
    """
    from hw_genie import main

    # Ensure a handler exists so basicConfig would otherwise be a no-op; the
    # helper must still force the intended level.
    logging.basicConfig(level=logging.WARNING)
    assert logging.getLogger().level == logging.WARNING

    main.setup_logging(debug=False)
    assert logging.getLogger().level == logging.INFO

    main.setup_logging(debug=True)
    assert logging.getLogger().level == logging.DEBUG


def test_json_log_formatter_includes_account_and_fields():
    """JSON フォーマッタは相関IDを含む1行JSONを出力する。"""
    import json

    from hw_genie.core.utils import JsonLogFormatter, reset_log_account, set_log_account

    record = logging.LogRecord(
        "hw_genie.x", logging.INFO, __file__, 1, "hello %s", ("world",), None
    )
    token = set_log_account("Alice")
    try:
        out = JsonLogFormatter().format(record)
    finally:
        reset_log_account(token)

    payload = json.loads(out)
    assert payload["level"] == "INFO"
    assert payload["logger"] == "hw_genie.x"
    assert payload["message"] == "hello world"
    assert payload["account"] == "Alice"
    from datetime import datetime

    assert datetime.fromisoformat(payload["ts"]).tzinfo is not None


def test_json_log_formatter_omits_account_when_unset():
    """相関ID未設定時は account キーを含まない。"""
    import json

    from hw_genie.core.utils import (
        JsonLogFormatter,
        get_log_account,
        reset_log_account,
        set_log_account,
    )

    token = set_log_account(None)
    try:
        assert get_log_account() is None
        record = logging.LogRecord(
            "hw_genie.x", logging.WARNING, __file__, 1, "plain", (), None
        )
        payload = json.loads(JsonLogFormatter().format(record))
    finally:
        reset_log_account(token)
    assert "account" not in payload
    assert payload["message"] == "plain"


def test_json_log_formatter_includes_exception():
    """例外情報は exception フィールドに入る。"""
    import json
    import sys

    from hw_genie.core.utils import JsonLogFormatter

    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "hw_genie.x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    payload = json.loads(JsonLogFormatter().format(record))
    assert "ValueError: boom" in payload["exception"]


def test_json_log_formatter_surrogate_message_stays_encodable():
    """lone surrogate を含むメッセージでも UTF-8 エンコード可能な文字列を返す。"""
    import json

    from hw_genie.core.utils import JsonLogFormatter

    record = logging.LogRecord(
        "hw_genie.x", logging.INFO, __file__, 1, "bad \ud800", (), None
    )
    out = JsonLogFormatter().format(record)
    out.encode("utf-8")  # 例外なく符号化できること
    assert json.loads(out)["message"] == "bad \ud800"


def test_setup_logging_json_format_env(monkeypatch):
    """HWGENIE_LOG_FORMAT=json で JSON フォーマッタのハンドラが設定される。"""
    from hw_genie import main
    from hw_genie.core.utils import JsonLogFormatter

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    monkeypatch.setenv("HWGENIE_LOG_FORMAT", "json")
    try:
        main.setup_logging(debug=False)
        assert root.level == logging.INFO
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonLogFormatter)
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)


def test_setup_logging_json_preserves_existing_filters(monkeypatch):
    """JSON 化しても既存ハンドラのフィルタ（トークンマスク）が引き継がれる。"""
    import io

    from hw_genie import main
    from hw_genie.core.database import TokenMaskingFilter

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    dummy = logging.StreamHandler(io.StringIO())
    dummy.addFilter(TokenMaskingFilter())
    root.handlers = [dummy]
    monkeypatch.setenv("HWGENIE_LOG_FORMAT", "json")
    try:
        main.setup_logging(debug=False)
        handler = root.handlers[0]
        stream = io.StringIO()
        handler.setStream(stream)
        logging.getLogger("hw_genie.x").info("auth_token=SECRET123")
        out = stream.getvalue()
        assert "SECRET123" not in out
        assert "***" in out
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)


def test_run_for_account_entry_sets_and_resets_log_account():
    """ワーカー入口は相関IDを設定し、例外時も必ず戻す。"""
    from hw_genie.core.session_manager import SessionManager
    from hw_genie.core.utils import get_log_account
    from hw_genie.runner import _run_for_account_entry

    SessionManager.repo.save_data(
        "Alice",
        {
            "headers": {"x-auth-token": "t"},
            "player": {"id": "a1", "name": "Alice"},
        },
    )
    seen = []

    def routine(client, account):
        seen.append(get_log_account())
        raise RuntimeError("boom")

    _account, result, err = _run_for_account_entry("Alice", routine)

    assert seen == ["Alice"]
    assert result is None
    assert isinstance(err, RuntimeError)
    assert get_log_account() is None


def test_main_ensures_env_loaded_before_setup_logging(monkeypatch):
    """main() は setup_logging より先に .env を読み込む（HWGENIE_LOG_FORMAT を拾うため）。"""
    import hw_genie.core.database as db_module
    import hw_genie.main as main_mod

    order = []
    monkeypatch.setattr(db_module, "ensure_env_loaded", lambda: order.append("ensure"))
    monkeypatch.setattr(main_mod, "setup_logging", lambda *a, **k: order.append("setup"))
    monkeypatch.setattr(
        db_module, "init_db", lambda enforce_version=True: order.append("init")
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(main_mod, "cmd_sync", lambda args: None)

    main_mod.main(["sync"])

    assert order.index("ensure") < order.index("setup") < order.index("init")



def test_render_summary_table_widths_are_dynamic_and_have_no_lv():
    """The summary table sizes columns to content and never shows Lv (UX fix)."""
    rows = [
        ["Alice", "76/190", "11", "17", "900.8M", "570.1K", "2/0"],
        ["AVeryLongTestAccountName", "38/190", "53", "8", "2.3B", "180.2K", "1/1"],
    ]
    table = _render_summary_table(rows)

    # No Lv column / label anywhere.
    assert "Lv" not in table

    # Long account name drives the Account column width (>= its length).
    assert "AVeryLongTestAccountName" in table

    # Widths are dynamic: a longer account name yields a wider table than a
    # short one (not a fixed 64-char box).
    narrow = _render_summary_table([["Test", "82/190", "4", "3", "28.8B", "502.0K", "0/0"]])
    assert len(table.splitlines()[0]) > len(narrow.splitlines()[0])

    # Header labels present (emoji-prefixed, self-labeling).
    for label in ("Account", "⚡️Energy", "🏆Arena", "👑GA", "💰Gold", "💎Gems", "Quest ✅/❌"):
        assert label in table


def test_render_summary_table_is_display_aligned_with_emoji(monkeypatch):
    """Every rendered line must share the same DISPLAY width (emoji-aware).

    Emoji are double-width in terminals but one code point, so naive len()
    padding misaligns the ``|`` separators. This asserts the emoji-aware
    padding keeps all rows (separators, header, body) the same visual width.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    rows = [
        ["Alice", "76/190", "11", "17", "900.8M", "570.1K", "2/0"],
        ["Test Account", "38/190", "53", "8", "2.3B", "180.2K", "1/1"],
    ]
    lines = _render_summary_table(rows).splitlines()
    widths = {_display_width(line) for line in lines}
    # All lines (===, header, ---, body rows, ===) render to one width.
    assert len(widths) == 1
    # The header carries double-width emoji (⚡️🏆👑💰💎✅❌), so its display
    # width must exceed the raw code-point length.
    header = lines[1]
    assert _display_width(header) > len(header)


def test_render_summary_table_colors_when_supported(monkeypatch):
    """TTY ではヘッダー・アカウント・順位・エネルギー超過が色付けされる。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    table = _render_summary_table([
        ["Alice", "76/190", "1", "8", "900.8M", "570.1K", "0/0"],
        ["Test Account", "200/190", "53", "3", "2.3B", "180.2K", "0/0"],
    ])
    assert "\033[1;36m" in table  # ヘッダー
    assert "\033[1m" in table  # 1行目アカウント名太字
    assert "\033[33m" in table  # Arena 1位 = 金
    assert "\033[32m" in table  # GA 8位 = 緑
    assert "\033[31m" in table  # 2行目 Energy 200/190 超過 = 赤
    # ゼブラ行でも色付きセルは dim されない
    assert "\033[2;31m" not in table
    assert "\033[2;32m" not in table


def test_render_summary_table_quest_cell_colors(monkeypatch):
    """Quest cells: red on failures, green on successes only, red precedence when both; zebra rows dim otherwise, non-zebra plain otherwise."""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    table = _render_summary_table([
        ["Alice", "76/190", "53", "17", "100", "5", "2/0"],
        ["Bob", "76/190", "53", "17", "100", "5", "2/0"],
        ["Carol", "76/190", "53", "17", "100", "5", "0/3"],
        ["Dave", "76/190", "53", "17", "100", "5", "0/3"],
        ["Eve", "76/190", "53", "17", "100", "5", "-/-"],
        ["Frank", "76/190", "53", "17", "100", "5", "0/0"],
        ["Grace", "76/190", "53", "17", "100", "5", "2/1"],
        ["Hank", "76/190", "53", "17", "100", "5", "-/-"],
    ])
    lines = table.splitlines()
    alice_cell = lines[3].split(" | ")[-1]
    bob_cell = lines[4].split(" | ")[-1]
    carol_cell = lines[5].split(" | ")[-1]
    dave_cell = lines[6].split(" | ")[-1]
    eve_cell = lines[7].split(" | ")[-1]
    frank_cell = lines[8].split(" | ")[-1]
    grace_cell = lines[9].split(" | ")[-1]
    hank_cell = lines[10].split(" | ")[-1]

    # Non-zebra row: successes only -> green, not dimmed.
    assert "\033[32m" in alice_cell
    assert "\033[31m" not in alice_cell
    assert "\033[2m" not in alice_cell

    # Zebra row: successes only -> green, not dimmed or double-dimmed.
    assert "\033[32m" in bob_cell
    assert "\033[31m" not in bob_cell
    assert "\033[2m" not in bob_cell
    assert "\033[2;32m" not in bob_cell

    # Non-zebra row: failures -> red, not dimmed.
    assert "\033[31m" in carol_cell
    assert "\033[32m" not in carol_cell
    assert "\033[2m" not in carol_cell

    # Zebra row: failures -> red and not double-dimmed.
    assert "\033[31m" in dave_cell
    assert "\033[32m" not in dave_cell
    assert "\033[2;31m" not in dave_cell
    assert "\033[2m" not in dave_cell

    # Non-zebra placeholder is plain.
    assert "-/-" in eve_cell
    assert "\033[" not in eve_cell

    # Zebra zero-count cell -> dim only.
    assert "0/0" in frank_cell
    assert "\033[2m" in frank_cell
    assert "\033[31m" not in frank_cell
    assert "\033[32m" not in frank_cell

    # Both success and failure -> red takes precedence.
    assert "\033[31m" in grace_cell
    assert "\033[32m" not in grace_cell
    assert "\033[2m" not in grace_cell

    # Zebra placeholder -> dim only.
    assert "-/-" in hank_cell
    assert "\033[2m" in hank_cell
    assert "\033[31m" not in hank_cell
    assert "\033[32m" not in hank_cell

    assert "\033[2;31m" not in table
    assert "\033[2;32m" not in table


def test_render_summary_table_zebra_dims_even_rows(monkeypatch):
    """偶数番目の行は全体 dim され、行の区別がつく。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    table = _render_summary_table([
        ["Alice", "76/190", "11", "17", "900.8M", "570.1K", "2/0"],
        ["Test Account", "38/190", "53", "8", "2.3B", "180.2K", "1/1"],
    ]).splitlines()
    assert table[3].startswith("\033[1m") and not table[3].startswith("\033[1;2m")
    assert table[4].startswith("\033[1;2m")


def test_render_summary_table_no_red_when_energy_within_cap(monkeypatch):
    """上限内の Energy は赤にならない。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    table = _render_summary_table([["Alice", "76/190", "11", "17", "900.8M", "570.1K", "2/0"]])
    assert "\033[31m" not in table


def test_format_timestamp_for_display_respects_hwgenie_tz(monkeypatch):
    """Stored UTC timestamps are converted to HWGENIE_TZ for display (UX fix)."""
    from hw_genie.core.utils import format_timestamp_for_display

    utc_iso = "2026-07-20T04:55:42+00:00"

    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    assert format_timestamp_for_display(utc_iso) == "2026-07-20 13:55:42"

    monkeypatch.setenv("HWGENIE_TZ", "")
    assert format_timestamp_for_display(utc_iso) == "2026-07-20 04:55:42"

    # Non-UTC invalid zone falls back to UTC.
    monkeypatch.setenv("HWGENIE_TZ", "Not/AZone")
    assert format_timestamp_for_display(utc_iso) == "2026-07-20 04:55:42"

    # Missing/unknown values pass through untouched.
    assert format_timestamp_for_display("Never") == "Never"


def test_cmd_sync_no_turso(monkeypatch, capsys):
    """sync with non-replica engines should print message and return."""
    import hw_genie.core.database as _db_mod

    monkeypatch.setattr(_db_mod, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    from hw_genie import main

    args = type("A", (), {"account": None, "debug": False})()
    main.cmd_sync(args)
    captured = capsys.readouterr()
    assert "not Turso Sync replicas" in captured.out


def test_cmd_sync_with_turso(monkeypatch, capsys):
    """sync with TURSO_SYNC_URL should push then pull the raw connection."""
    import hw_genie.core.database as _db_mod

    monkeypatch.setattr(_db_mod, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://test.turso.io")

    calls: list[str] = []

    class FakeRawConn:
        def push(self):
            calls.append("push")

        def pull(self):
            calls.append("pull")

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        @property
        def connection(self):
            return self

        @property
        def dbapi_connection(self):
            return FakeRawConn()

        def execute(self, *a, **kw):
            pass

    class FakeEngine:
        def connect(self):
            return FakeConnection()

    engine = FakeEngine()
    monkeypatch.setattr("hw_genie.core.database.get_engine", lambda: engine)
    monkeypatch.setattr("hw_genie.core.database.get_write_engine", lambda: engine)

    from hw_genie import main

    args = type("A", (), {"account": None, "debug": False})()
    main.cmd_sync(args)
    captured = capsys.readouterr()
    assert calls == ["push", "pull"]
    assert "synced" in captured.out.lower()
    assert "test.turso.io" in captured.out


def test_cmd_sync_sync_failure(monkeypatch, mock_sleep, capsys):
    """sync should report failure when the replica sync raises."""
    import hw_genie.core.database as _db_mod

    monkeypatch.setattr(_db_mod, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://test.turso.io")

    class FakeRawConn:
        def push(self):
            raise RuntimeError("connection refused")

        def pull(self):
            pass

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        @property
        def connection(self):
            return self

        @property
        def dbapi_connection(self):
            return FakeRawConn()

    class FakeEngine:
        def connect(self):
            return FakeConnection()

    engine = FakeEngine()
    monkeypatch.setattr("hw_genie.core.database.get_engine", lambda: engine)
    monkeypatch.setattr("hw_genie.core.database.get_write_engine", lambda: engine)

    from hw_genie import main

    args = type("A", (), {"account": None, "debug": False})()
    from hw_genie.core.client import HWCliError

    with pytest.raises(HWCliError, match="replica sync failed"):
        main.cmd_sync(args)
    captured = capsys.readouterr()
    assert "Sync failed" in captured.err
    assert "connection refused" in captured.err


def test_sync_replica_syncs_isolated_writer_then_reader(monkeypatch, capsys):
    """隔離ライターレプリカがある場合、writer→reader の順に明示同期する。"""
    import hw_genie.core.database as db
    from hw_genie import main

    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://test.turso.io")
    monkeypatch.setattr(db, "ensure_env_loaded", lambda: None)
    read_engine = object()
    write_engine = object()
    monkeypatch.setattr(db, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db, "get_write_engine", lambda: write_engine)
    calls: list[object] = []

    def fake_sync(engine, **kwargs):
        calls.append(engine)
        return True

    monkeypatch.setattr(db, "sync_engine_once", fake_sync)

    assert main._sync_replica(quiet=True) is True
    assert calls == [write_engine, read_engine]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_sync_replica_uses_remote_database_url_without_turso_sync_url(
    monkeypatch, capsys
):
    """リモートURL形式の DATABASE_URL 単独構成でも明示同期でき、トークンを表示しない。"""
    import hw_genie.core.database as db
    from hw_genie import main

    monkeypatch.setattr(db, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "libsql://user:SECRET_USER@host.turso.io?auth_token=SECRET_QUERY",
    )
    engine = object()
    calls: list[object] = []
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(db, "get_write_engine", lambda: engine)
    monkeypatch.setattr(
        db, "sync_engine_once", lambda e, **kw: calls.append(e) or True
    )

    assert main._sync_replica(quiet=False) is True
    assert calls == [engine]
    out = capsys.readouterr().out
    assert "SECRET_USER" not in out
    assert "SECRET_QUERY" not in out
    assert "host.turso.io" in out


def test_sync_replica_displays_remote_database_url_over_turso_sync_url(
    monkeypatch, capsys
):
    """DATABASE_URL がリモートURLなら、未使用の TURSO_SYNC_URL ではなく実使用元を表示する。"""
    import hw_genie.core.database as db
    from hw_genie import main

    monkeypatch.setattr(db, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv(
        "DATABASE_URL", "libsql://used.turso.io/db?auth_token=SECRET"
    )
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://unused.turso.io")
    engine = object()
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(db, "get_write_engine", lambda: engine)
    monkeypatch.setattr(db, "sync_engine_once", lambda e, **kw: True)

    assert main._sync_replica(quiet=False) is True
    out = capsys.readouterr().out
    assert "used.turso.io" in out
    assert "unused.turso.io" not in out
    assert "SECRET" not in out


def test_sync_replica_failure_masks_token_in_error(monkeypatch, capsys):
    """同期失敗時の stderr にも URL userinfo / auth_token を漏らさない。"""
    import hw_genie.core.database as db
    from hw_genie import main

    monkeypatch.setattr(db, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "libsql://host.turso.io?auth_token=SECRET_QUERY")
    engine = object()
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(db, "get_write_engine", lambda: engine)

    def boom(e, **kw):
        raise RuntimeError(
            "failed https://user:SECRET_USER@host.turso.io?auth_token=SECRET_QUERY"
        )

    monkeypatch.setattr(db, "sync_engine_once", boom)

    assert main._sync_replica(quiet=False) is False
    err = capsys.readouterr().err
    assert "SECRET_USER" not in err
    assert "SECRET_QUERY" not in err
    assert "***" in err


def test_sync_replica_catches_label_resolution_error(monkeypatch, capsys):
    """同期成功後のラベル解決 (=_remote_url_from_database_url) の例外も捕捉する。"""
    import hw_genie.core.database as db
    from hw_genie import main

    monkeypatch.setattr(db, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv(
        "DATABASE_URL", "libsql://host.turso.io/db?auth_token=SECRET"
    )
    engine = object()
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(db, "get_write_engine", lambda: engine)
    monkeypatch.setattr(db, "sync_engine_once", lambda e, **kw: True)

    def bad_remote_url(_url):
        raise ValueError("unsupported scheme")

    monkeypatch.setattr(db, "_remote_url_from_database_url", bad_remote_url)

    assert main._sync_replica(quiet=False) is False
    captured = capsys.readouterr()
    assert "Sync failed" in captured.err
    assert "unsupported scheme" in captured.err
    assert "Local replica synced" not in captured.out


def test_summarize_asgard_shop_counts_failures(capsys):
    """Asgard shop summary: purchase errors and routine errors count as failed."""
    from hw_genie.commands.asgard_shop import (
        AsgardResult,
        AsgardRunResult,
        ResponseStatus,
    )
    from hw_genie.runner import summarize_asgard_shop

    results = [
        (
            "alpha",
            (
                AsgardRunResult(
                    coins=1000, spent=1000, remaining=0, bought=13, skipped=False,
                    items=[AsgardResult(action="buy 8", status=ResponseStatus.SUCCESS)],
                ),
                None,
            ),
        ),
        (
            "beta",
            (
                AsgardRunResult(
                    coins=1000, spent=100, remaining=900, bought=1, skipped=False,
                    items=[AsgardResult(action="buy 8", status=ResponseStatus.ERROR, error="NotEnough")],
                ),
                None,
            ),
        ),
        ("gamma", (None, ValueError("x"))),
    ]
    failed = summarize_asgard_shop(results)
    out = capsys.readouterr().out
    assert failed == 2
    assert "alpha" in out
    assert "beta" in out
    assert "gamma" in out
    assert "Multi asgard-shop summary" in out
    assert "Failed (2)" in out
    assert "1 account(s) completed, ❌ 2 failed." in out


def test_summarize_asgard_shop_skipped_week_is_ok(capsys):
    """Maestro 週（skipped=True）は失敗扱いにせず Skipped 列に表示する。"""
    from hw_genie.commands.asgard_shop import AsgardRunResult
    from hw_genie.runner import summarize_asgard_shop

    results = [
        ("alpha", (AsgardRunResult(coins=1000, spent=0, remaining=1000, bought=0, skipped=True, items=[]), None)),
    ]
    failed = summarize_asgard_shop(results)
    out = capsys.readouterr().out
    assert failed == 0
    assert "⏭️" in out
    assert "1 account(s) completed, ❌ 0 failed." in out


def test_summarize_asgard_shop_unavailable_result_marks_failed(capsys):
    """AsgardRunResult 以外のルーチン結果は失敗扱いにする。"""
    from hw_genie.runner import summarize_asgard_shop

    failed = summarize_asgard_shop([("alpha", ("unexpected", None))])
    out = capsys.readouterr().out
    assert failed == 1
    assert "alpha (asgard-shop result unavailable)" in out
    assert "0 account(s) completed, ❌ 1 failed." in out


def test_summarize_asgard_shop_fetch_error_marks_failed(capsys):
    """在庫取得失敗（result.error）は失敗扱いにして exit 対象にする。"""
    from hw_genie.commands.asgard_shop import AsgardRunResult
    from hw_genie.runner import summarize_asgard_shop

    results = [
        ("alpha", (AsgardRunResult(coins=0, spent=0, remaining=0, bought=0, skipped=False, items=[], error="clanRaid_getInfo failed (notFound)"), None)),
    ]
    failed = summarize_asgard_shop(results)
    out = capsys.readouterr().out
    assert failed == 1
    assert "alpha (shop fetch failed: clanRaid_getInfo failed (notFound))" in out
    assert "0 account(s) completed, ❌ 1 failed." in out


def test_summarize_asgard_shop_shows_gold_buffs(capsys):
    """ゴールドバフ購入があった場合、サマリ表に bought / spent が表示される。"""
    from hw_genie.commands.asgard_shop import AsgardRunResult
    from hw_genie.runner import summarize_asgard_shop

    results = [
        ("alpha", (AsgardRunResult(coins=1000, spent=1000, remaining=0, bought=13, skipped=False, items=[], gold_bought=15, gold_spent=15_000_000), None)),
    ]
    failed = summarize_asgard_shop(results)
    out = capsys.readouterr().out
    assert failed == 0
    assert "15 / 15.0M" in out


def test_asgard_shop_routine_forwards_gold_buffs():
    """asgard_shop_routine は gold_buffs フラグを run_asgard_shop に伝播する。"""
    from unittest.mock import MagicMock, patch

    from hw_genie.runner import asgard_shop_routine

    with patch("hw_genie.commands.asgard_shop.run_asgard_shop") as mock_run:
        routine = asgard_shop_routine(gold_buffs=False)
        client = MagicMock()
        routine(client, "alpha")
        mock_run.assert_called_once_with(client, dry_run=False, account_alias="alpha", gold_buffs=False)

    with patch("hw_genie.commands.asgard_shop.run_asgard_shop") as mock_run:
        routine = asgard_shop_routine()
        client = MagicMock()
        routine(client, "alpha")
        mock_run.assert_called_once_with(client, dry_run=False, account_alias="alpha", gold_buffs=None)


def test_cmd_item_raid_prefers_iterations_over_times(monkeypatch):
    from hw_genie import main
    import json

    payload = json.dumps({"calls": [{"name": "missionRaid", "args": {"id": 1}, "ident": "body"}]})
    args = MagicMock()
    args.account = None
    args.curl = None
    args.payload = payload
    args.iterations = 5
    args.times = 9999

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})
    monkeypatch.setattr("hw_genie.main.HWClient", MagicMock())
    captured = {}

    def fake_item_raid(client, payload, max_iterations=9999, account=None):
        captured["max_iterations"] = max_iterations

    monkeypatch.setattr("hw_genie.main.run_item_raid", fake_item_raid)

    main.cmd_raid_item(args)
    assert captured["max_iterations"] == 5


def test_cmd_item_raid_falls_back_to_times(monkeypatch):
    from hw_genie import main
    import json

    payload = json.dumps({"calls": [{"name": "missionRaid", "args": {"id": 1}, "ident": "body"}]})
    args = MagicMock()
    args.account = None
    args.curl = None
    args.payload = payload
    args.iterations = None
    args.times = 3

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})
    monkeypatch.setattr("hw_genie.main.HWClient", MagicMock())
    captured = {}

    def fake_item_raid(client, payload, max_iterations=9999, account=None):
        captured["max_iterations"] = max_iterations

    monkeypatch.setattr("hw_genie.main.run_item_raid", fake_item_raid)

    main.cmd_raid_item(args)
    assert captured["max_iterations"] == 3


def _raid_item_args(payload):
    args = MagicMock()
    args.account = None
    args.curl = None
    args.payload = payload
    args.iterations = None
    args.times = 1
    return args


def test_cmd_item_raid_invalid_payload_raises_curl_extraction(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import CurlExtractionError

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})

    with pytest.raises(CurlExtractionError, match="Failed to load payload"):
        main.cmd_raid_item(_raid_item_args("{not json"))


def test_cmd_item_raid_json_recursion_error_raises_curl_extraction(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import CurlExtractionError

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})
    payload = '{"a": 1}'
    seen = []

    def fake_loads(value):
        seen.append(value)
        raise RecursionError("too deep")

    monkeypatch.setattr(json, "loads", fake_loads)
    with pytest.raises(CurlExtractionError, match="Failed to load payload"):
        main.cmd_raid_item(_raid_item_args(payload))
    assert seen == [payload]


def test_cmd_item_raid_missing_payload_file_raises_curl_extraction(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import CurlExtractionError

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})

    with pytest.raises(CurlExtractionError, match="Failed to load payload"):
        main.cmd_raid_item(_raid_item_args("/nonexistent/payload.json"))


def test_cmd_item_raid_curl_without_payload_raises_curl_extraction(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import CurlExtractionError

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})
    args = _raid_item_args(None)
    args.curl = "curl https://example.invalid/"
    with pytest.raises(CurlExtractionError, match="Could not extract JSON payload"):
        main.cmd_raid_item(args)


def test_cmd_item_raid_missing_payload_raises_cli_error(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import HWCliError

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})

    with pytest.raises(HWCliError, match="No payload provided"):
        main.cmd_raid_item(_raid_item_args(None))


def test_cmd_daily_passes_iterations(monkeypatch):
    from hw_genie import main

    args = MagicMock()
    args.curl = None
    args.account = "acc"
    args.iterations = 4

    monkeypatch.setattr("hw_genie.main._ensure_session", lambda a: {"headers": {}})
    monkeypatch.setattr("hw_genie.main.HWClient", MagicMock())
    captured = {}

    def fake_daily(client, item_payload=None, account_alias=None, item_max_iterations=9999):
        captured["item_max_iterations"] = item_max_iterations
        captured["account_alias"] = account_alias

    monkeypatch.setattr("hw_genie.main.run_daily_raid", fake_daily)

    main.cmd_daily(args)
    assert captured["item_max_iterations"] == 4
    assert captured["account_alias"] == "acc"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_daily_threads_iterations(monkeypatch):
    from hw_genie import main
    from hw_genie import runner

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routine"] = routine
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda *a, **k: None)

    args = type(
        "A",
        (),
        {"mode": "daily", "accounts": None, "parallel": None, "debug": False, "iterations": 9},
    )()

    main.cmd_multi(args)
    assert captured["routine"].func is runner.daily_routine
    assert captured["routine"].keywords["item_max_iterations"] == 9


def test_toe_routine_runs_tier_with_rotation(monkeypatch):
    """toe_routine drives run_titan_arena_tier with saved-team rotation."""
    from hw_genie import runner

    calls = {}

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    def fake_tier(client, titans=None, engine=None, attack_score_threshold=250, seeds_per_team=2, **kw):
        calls["titans"] = titans
        calls["engine"] = type(engine).__name__
        calls["threshold"] = attack_score_threshold
        calls["seeds"] = seeds_per_team
        return {"rival_results": [{"win": True}], "errors": [], "completed_tier": True, "daily_reward": "claimed"}

    monkeypatch.setattr("hw_genie.commands.titan_arena.run_titan_arena_tier", fake_tier)
    res = runner.toe_routine(engine="hybrid", seeds_per_team=3, threshold=200)(FakeClient(), "Alice")
    assert calls == {"titans": None, "engine": "JsBridgeBattleEngine", "threshold": 200, "seeds": 3}
    assert res["completed_tier"] is True


def test_summarize_toe_counts():
    from hw_genie.runner import summarize_toe

    results = [
        ("a", ({"rival_results": [{"win": True}], "errors": [], "completed_tier": True, "daily_reward": "claimed"}, None)),
        ("b", ({"rival_results": [{"win": False}], "errors": [], "completed_tier": False, "daily_reward": None}, None)),
        ("c", (None, RuntimeError("x"))),
    ]
    assert summarize_toe(results) == 2


def test_summarize_toe_empty_without_errors_is_ok():
    """Idle/cleared accounts (no targets, no errors) must not fail."""
    from hw_genie.runner import summarize_toe

    results = [
        ("idle", ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)),
    ]
    assert summarize_toe(results) == 0


def test_summarize_toe_raid_errors_visible_but_not_failed(capsys):
    """Raid API/payload errors are shown in the footer without failing."""
    from hw_genie.runner import summarize_toe

    results = [
        (
            "acc",
            (
                {
                    "rival_results": [{"win": True}],
                    "errors": [],
                    "completed_tier": True,
                    "daily_reward": None,
                    "raid_errors": [{"stage": "raid", "message": "x"}],
                },
                None,
            ),
        ),
    ]
    assert summarize_toe(results) == 0
    assert "⚠️ Raid errors (1): acc (1)" in capsys.readouterr().out


def test_summarize_toe_empty_with_errors_still_fails():
    from hw_genie.runner import summarize_toe

    results = [
        ("bad", ({"rival_results": [], "errors": [{"stage": "tier_loop"}], "completed_tier": False, "daily_reward": None}, None)),
    ]
    assert summarize_toe(results) == 1


def test_run_log_toe_empty_without_errors_is_ok():
    """Parity: run-log failure judgement matches summarize_toe for idle."""
    from hw_genie.main import _run_log_account_failure

    idle = {"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}
    assert _run_log_account_failure("toe", idle, None) is None
    attempted_loss = {"rival_results": [{"win": False}], "errors": [], "completed_tier": False}
    assert _run_log_account_failure("toe", attempted_loss, None) == "no rival cleared"
    with_err = {"rival_results": [], "errors": [{"stage": "x"}], "completed_tier": False}
    assert _run_log_account_failure("toe", with_err, None) is not None


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_passes_parallel_through(monkeypatch):
    """multi toe honors --parallel like the other modes (no forced sequential)."""
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": 4, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None},
    )()
    # empty rival_results with no errors is idle (nothing to do) -> ok, no exit
    main.cmd_multi(args)
    assert captured["max_parallel"] == 4


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_parallel_defaults_to_env(monkeypatch):
    """multi toe without --parallel passes None so HW_MAX_PARALLEL applies downstream."""
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": None, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None},
    )()
    main.cmd_multi(args)
    assert captured["max_parallel"] is None


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_threads_max_attempts(monkeypatch):
    """multi toe --max-attempts reaches toe_routine as max_total_attempts."""
    from hw_genie import main

    captured = {}

    def fake_toe_routine(engine="hybrid", seeds_per_team=2, threshold=250, auth_server_url="http://127.0.0.1:8765", max_total_attempts=None, progress="line", **kw):
        captured["cap"] = max_total_attempts
        captured["progress"] = progress
        return lambda c, a: ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)

    monkeypatch.setattr("hw_genie.runner.toe_routine", fake_toe_routine)
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)},
    )
    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:8765", "max_attempts": 6},
    )()
    main.cmd_multi(args)
    assert captured["cap"] == 6


def test_toe_routine_threads_max_total_attempts(monkeypatch):
    """toe_routine forwards max_total_attempts to run_titan_arena_tier."""
    from hw_genie import runner

    seen = {}

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    def fake_tier(client, titans=None, engine=None, attack_score_threshold=250, seeds_per_team=2, max_total_attempts=None, **kw):
        seen["cap"] = max_total_attempts
        return {"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}

    monkeypatch.setattr("hw_genie.commands.titan_arena.run_titan_arena_tier", fake_tier)
    runner.toe_routine(engine="estimate", max_total_attempts=7)(FakeClient(), "Alice")
    assert seen["cap"] == 7


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_env_parallel_resolved_downstream(monkeypatch):
    """HW_MAX_PARALLEL applies to multi toe via resolve_max_parallel."""
    from hw_genie.runner import resolve_max_parallel

    monkeypatch.setenv("HW_MAX_PARALLEL", "3")
    assert resolve_max_parallel(None, 4) == 3
    monkeypatch.delenv("HW_MAX_PARALLEL")
    assert resolve_max_parallel(None, 4) == 4
    assert resolve_max_parallel(2, 4) == 2


def test_toe_routine_threads_auth_server_url(monkeypatch):
    """toe_routine forwards a custom auth server URL to the bridge engine."""
    from hw_genie import runner

    seen = {}

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    def fake_get_default_engine(mode=None, auth_server_url=None, user_id=None, headers=None):
        seen["url"] = auth_server_url
        seen["user"] = user_id
        from hw_genie.battle.engine import PythonBattleEngine

        return PythonBattleEngine()

    monkeypatch.setattr("hw_genie.battle.engine.get_default_engine", fake_get_default_engine)
    monkeypatch.setattr(
        "hw_genie.commands.titan_arena.run_titan_arena_tier",
        lambda client, **kw: {"ok": True},
    )
    runner.toe_routine(engine="hybrid", auth_server_url="http://127.0.0.1:9999")(FakeClient(), "Alice")
    assert seen == {"url": "http://127.0.0.1:9999", "user": "99"}


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_threads_auth_server_url(monkeypatch):
    """multi toe --auth-server-url reaches toe_routine."""
    from hw_genie import main

    captured = {}

    def fake_toe_routine(engine="hybrid", seeds_per_team=2, threshold=250, auth_server_url="http://127.0.0.1:8765", max_total_attempts=None, progress="line", **kw):
        captured.update(
            {"engine": engine, "seeds": seeds_per_team, "threshold": threshold, "url": auth_server_url, "cap": max_total_attempts, "progress": progress}
        )
        return lambda c, a: ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)

    monkeypatch.setattr("hw_genie.runner.toe_routine", fake_toe_routine)
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)},
    )
    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:9999", "max_attempts": None},
    )()
    try:
        main.cmd_multi(args)
    except SystemExit:
        pass
    assert captured["url"] == "http://127.0.0.1:9999"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_failed_logging_does_not_mask_original_error(monkeypatch, capsys):
    """記録自体の失敗（2回目の Ctrl+C 等）が元のエラーを隠さない。"""
    from hw_genie import main

    def boom(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        raise RuntimeError("boom")

    def log_boom(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("hw_genie.main.run_all_accounts", boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", log_boom)

    args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
    with pytest.raises(RuntimeError, match="boom"):
        main.cmd_multi(args)
    err = capsys.readouterr().err
    assert "run log" in err
    # str(KeyboardInterrupt) == "" so the fallback type name must appear.
    assert "KeyboardInterrupt" in err


def test_main_keyboard_interrupt_exits_130(monkeypatch, capsys):
    """トップレベルの Ctrl+C はトレースバック無しで exit 130。"""
    import sys

    from hw_genie import main

    def interrupt(**_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("hw_genie.core.database.init_db", interrupt)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "sync"])
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 130
    assert "Interrupted" in capsys.readouterr().err


def test_summarize_toe_shows_final_tier_and_remaining(capsys):
    """Summary table carries the final tier and remaining rival count."""
    from hw_genie.runner import summarize_toe

    results = [
        ("a", ({"rival_results": [{"win": True}], "errors": [], "completed_tier": True,
                "daily_reward": "claimed", "final_tier": 8, "remaining_rivals": 0}, None)),
        ("b", ({"rival_results": [{"win": False}], "errors": [], "completed_tier": False,
                "daily_reward": None, "final_tier": 5, "remaining_rivals": 3}, None)),
    ]
    assert summarize_toe(results) == 1
    out = capsys.readouterr().out
    assert "Tier" in out and "Left" in out
    assert "8" in out and "0" in out


def test_summarize_toe_fully_cleared_counts_ok(capsys):
    """remaining_rivals == 0 means complete even with banked losses only."""
    from hw_genie.runner import summarize_toe

    results = [
        ("a", ({"rival_results": [{"win": False}], "errors": [],
                "completed_tier": False, "daily_reward": None,
                "final_tier": 8, "remaining_rivals": 0}, None)),
    ]
    assert summarize_toe(results) == 0
    out = capsys.readouterr().out
    assert "Left" in out


def test_summarize_toe_table_columns_align(capsys):
    """All table lines share the same display width (emoji/CJK aware)."""
    from hw_genie.core.utils import display_width
    from hw_genie.runner import summarize_toe

    results = [
        ("Alice", ({"rival_results": [{"win": True}], "errors": [],
                  "completed_tier": True, "daily_reward": "claimed",
                  "final_tier": 8, "remaining_rivals": 0}, None)),
        ("長い名前のアカウント", ({"rival_results": [{"win": False}], "errors": [],
                  "completed_tier": False, "daily_reward": None,
                  "final_tier": 12, "remaining_rivals": 3}, None)),
    ]
    summarize_toe(results)
    out = capsys.readouterr().out
    table = [line for line in out.splitlines() if " | " in line]
    assert len(table) == 3  # header + 2 rows
    widths = {display_width(line) for line in table}
    assert widths and len(widths) == 1


def test_run_log_toe_fully_cleared_is_ok():
    """Parity: remaining_rivals == 0 is ok in run_logs too."""
    from hw_genie.main import _run_log_account_failure

    cleared = {"rival_results": [{"win": False}], "errors": [],
               "completed_tier": False, "daily_reward": None,
               "final_tier": 8, "remaining_rivals": 0}
    assert _run_log_account_failure("toe", cleared, None) is None
    stuck = dict(cleared, remaining_rivals=2)
    assert _run_log_account_failure("toe", stuck, None) == "no rival cleared"


def test_run_all_accounts_partial_on_keyboard_interrupt(monkeypatch):
    """KeyboardInterrupt mid-run returns partial with pending-interrupt markers."""
    from hw_genie import runner

    runner.reset_cancel()
    try:

        class _FakeFuture:
            def __init__(self, acc, *, done, result=None):
                self._acc = acc
                self._done = done
                self._result = result
                self.cancel_called = False
                self._cancelled = False

            def done(self):
                return self._done

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                if not self._done:
                    self._cancelled = True
                    return True
                return False

            def result(self):
                assert self._result is not None
                return self._result

        fut_a = _FakeFuture("a", done=True, result=("a", "ok-a", None))
        fut_b = _FakeFuture("b", done=False, result=("b", "ok-b", None))

        class _FakePool:
            def submit(self, fn, acc, routine):
                return {"a": fut_a, "b": fut_b}[acc]

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(lambda c, a: None, accounts=["a", "b"], max_parallel=2)
        assert list(results) == ["a", "b"]
        assert results["a"] == ("ok-a", None)
        assert results["b"][0] is None
        assert isinstance(results["b"][1], runner._PendingInterruptError)
        assert runner._is_pending_interrupt_exc(results["b"][1]) is True
    finally:
        runner.reset_cancel()


def test_run_all_accounts_cancels_pending_futures(monkeypatch):
    """Pending futures are cancelled when the wait loop is interrupted."""
    from hw_genie import runner

    runner.reset_cancel()
    try:

        class _FakeFuture:
            def __init__(self, acc, *, done, result=None):
                self._acc = acc
                self._done = done
                self._result = result
                self.cancel_called = False
                self._cancelled = False

            def done(self):
                return self._done

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                if not self._done:
                    self._cancelled = True
                    return True
                return False

            def result(self):
                assert self._result is not None
                return self._result

        fut_a = _FakeFuture("a", done=True, result=("a", "ok-a", None))
        fut_b = _FakeFuture("b", done=False, result=None)
        fut_b._result = ("b", None, None)

        class _FakePool:
            def submit(self, fn, acc, routine):
                return {"a": fut_a, "b": fut_b}[acc]

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(
            lambda c, a: None, accounts=["a", "b"], max_parallel=2
        )
        assert fut_b.cancel_called is True
        assert fut_a.cancel_called is False
        assert results["a"] == ("ok-a", None)
        assert results["b"][0] is None
        assert isinstance(results["b"][1], runner._PendingInterruptError)
        assert runner._is_pending_interrupt_exc(results["b"][1]) is True
    finally:
        runner.reset_cancel()


def test_run_all_accounts_waits_for_running_future_on_keyboard_interrupt(monkeypatch, capsys):
    """Ctrl+C waits for a running worker so its partial summary is kept."""
    from hw_genie import runner

    runner.reset_cancel()
    try:

        class _FakeFuture:
            def __init__(self, acc, *, done, result=None, running=False):
                self._acc = acc
                self._done = done
                self._result = result
                self._running = running
                self.cancel_called = False
                self._cancelled = False

            def done(self):
                return self._done

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                if self._running:
                    # Already executing: cannot cancel (real executor
                    # returns False here), the worker keeps running.
                    return False
                if not self._done:
                    self._cancelled = True
                    return True
                return False

            def result(self):
                assert self._result is not None
                return self._result

        partial = {
            "rival_results": [{"win": True}, {"win": False}],
            "completed_tier": False,
            "errors": [{"stage": "interrupted", "message": "interrupted by user"}],
            "final_tier": 8,
            "remaining_rivals": 10,
            "interrupted": True,
            "daily_reward": None,
        }
        fut_a = _FakeFuture("a", done=True, result=("a", "ok-a", None))
        fut_b = _FakeFuture(
            "b", done=False, result=("b", partial, None), running=True
        )

        class _FakePool:
            def submit(self, fn, acc, routine):
                return {"a": fut_a, "b": fut_b}[acc]

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(
            lambda c, a: None, accounts=["a", "b"], max_parallel=2, cooperative_wait=True
        )
        assert list(results) == ["a", "b"]
        assert results["a"] == ("ok-a", None)
        # The running worker must NOT be cancelled: cancel() returns False
        # while executing, and the cooperative wait keeps its partial dict.
        assert fut_b._cancelled is False
        # Running worker's partial dict is preserved (not replaced by
        # a dashes-only pending-interrupt marker).
        assert results["b"][1] is None
        assert results["b"][0] is partial
        # Cooperative wait is announced once.
        assert "waiting for running account(s)" in capsys.readouterr().out
    finally:
        runner.reset_cancel()


def test_run_all_accounts_waits_for_real_running_worker(monkeypatch):
    """Ctrl+C waits for a real worker that stops on request_cancel()."""
    import threading as _threading

    from hw_genie import runner

    runner.reset_cancel()
    started = _threading.Event()
    try:

        def routine(client, acc):
            started.set()
            # Cooperative worker: stop only after request_cancel().
            for _ in range(200):
                if runner.is_cancelled():
                    return {
                        "rival_results": [{"win": True}],
                        "interrupted": True,
                        "errors": [],
                        "final_tier": 8,
                        "remaining_rivals": 3,
                        "completed_tier": False,
                        "daily_reward": None,
                    }
                _threading.Event().wait(0.01)
            return {
                "rival_results": [],
                "interrupted": False,
                "errors": [],
                "final_tier": 8,
                "remaining_rivals": 0,
                "completed_tier": False,
            }

        def fake_run_for_account(acc, rout):
            return acc, rout(None, acc), None

        monkeypatch.setattr(runner, "run_for_account", fake_run_for_account)
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )

        def canceller():
            started.wait(2)
            runner.request_cancel()

        _threading.Thread(target=canceller, daemon=True).start()
        results = runner.run_all_accounts(
            routine, accounts=["a"], max_parallel=1, cooperative_wait=True
        )
        assert results["a"][1] is None
        assert results["a"][0]["interrupted"] is True
    finally:
        runner.reset_cancel()


def test_run_all_accounts_prefix_keyboard_interrupt_waits_and_records(
    monkeypatch, capsys
):
    """Prefix-enabled routines wait, announce, and absorb completed results."""
    from hw_genie import runner

    runner.reset_cancel()
    try:
        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakeFuture:
            def __init__(self):
                self.waited = False

            def done(self):
                return self.waited

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def result(self):
                self.waited = True
                return ("a", "done-a", None)

        futures: list[_FakeFuture] = []

        class _FakePool:
            def submit(self, fn, acc, routine):
                fut = _FakeFuture()
                futures.append(fut)
                return fut

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )

        results = runner.run_all_accounts(
            runner.daily_routine, accounts=["a"], max_parallel=1
        )
        assert results["a"] == ("done-a", None)
        assert futures[0].waited is True
        assert shutdown_calls == [(True, True)]
        assert "waiting for running account(s) to stop" in capsys.readouterr().out

        # Non-prefix, non-cooperative routines stay non-blocking.
        shutdown_calls.clear()
        results = runner.run_all_accounts(
            lambda c, a: None, accounts=["a"], max_parallel=1
        )
        assert results["a"][0] is None
        assert isinstance(results["a"][1], runner._PendingInterruptError)
        assert runner._is_pending_interrupt_exc(results["a"][1]) is True
        assert futures[1].waited is False
        assert shutdown_calls == [(False, True)]
    finally:
        runner.reset_cancel()


def test_run_all_accounts_prefix_keyboard_interrupt_systemexit_propagates(monkeypatch):
    """2nd Ctrl+C during prefix worker wait propagates SystemExit and restores stdout."""
    import sys

    from hw_genie import runner

    runner.reset_cancel()
    original_stdout = sys.stdout
    try:
        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakeFuture:
            def done(self):
                return False

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def result(self):
                raise SystemExit(130)

        class _FakePool:
            def submit(self, fn, acc, routine):
                return _FakeFuture()

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )

        with pytest.raises(SystemExit) as exc:
            runner.run_all_accounts(
                runner.daily_routine, accounts=["a"], max_parallel=1
            )
        assert exc.value.code == 130
        assert runner.is_cancelled() is True
        assert (False, True) in shutdown_calls
        assert sys.stdout is original_stdout
    finally:
        runner.reset_cancel()


def test_run_all_accounts_no_cooperative_wait_by_default(monkeypatch):
    """Non-toe modes do not block on running workers after Ctrl+C and record pending-interrupt markers."""
    from hw_genie import runner

    runner.reset_cancel()
    try:

        class _FakeFuture:
            def __init__(self):
                self.cancel_called = False
                self._cancelled = False

            def done(self):
                return False

            def cancelled(self):
                return self._cancelled

            def cancel(self):
                self.cancel_called = True
                # Already running: a real executor cannot cancel it.
                return False

            def result(self):
                raise AssertionError("must not wait for a running worker")

        fut = _FakeFuture()

        class _FakePool:
            def submit(self, fn, acc, routine):
                return fut

            def shutdown(self, wait=True, cancel_futures=False):
                return None

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        results = runner.run_all_accounts(
            lambda c, a: None, accounts=["b"], max_parallel=1, cooperative_wait=False
        )
        assert results["b"][0] is None
        assert isinstance(results["b"][1], runner._PendingInterruptError)
        assert runner._is_pending_interrupt_exc(results["b"][1]) is True
    finally:
        runner.reset_cancel()


def test_run_all_accounts_systemexit_propagates_from_cooperative_wait(monkeypatch):
    """2nd Ctrl+C during the wait force-aborts and shuts the pool down."""
    from hw_genie import runner

    runner.reset_cancel()
    try:
        shutdown_calls: list = []

        class _FakeFuture:
            def done(self):
                return False

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def result(self):
                raise SystemExit(130)

        class _FakePool:
            def submit(self, fn, acc, routine):
                return _FakeFuture()

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))
                return None

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        with pytest.raises(SystemExit) as exc:
            runner.run_all_accounts(
                lambda c, a: None, accounts=["a"], max_parallel=1, cooperative_wait=True
            )
        assert exc.value.code == 130
        assert runner.is_cancelled() is True
        assert (False, True) in shutdown_calls
    finally:
        runner.reset_cancel()


def test_run_all_accounts_main_keyboard_interrupt_during_cooperative_wait(
    monkeypatch, caplog
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakeFuture:
            def done(self):
                return False

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def exception(self):
                raise AssertionError(
                    "exception() must not be called for incomplete future"
                )

            def result(self):
                raise KeyboardInterrupt

        class _FakePool:
            def submit(self, fn, acc, routine):
                return _FakeFuture()

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(
            runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool()
        )
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: (_ for _ in ()).throw(KeyboardInterrupt()),
        )

        with pytest.raises(KeyboardInterrupt):
            runner.run_all_accounts(
                lambda c, a: None,
                accounts=["a"],
                max_parallel=1,
                cooperative_wait=True,
            )

        assert runner.is_cancelled() is True
        assert (False, True) in shutdown_calls
        assert "worker raised KeyboardInterrupt" not in caplog.text
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_sigint_first_cooperative_second_forces(monkeypatch):
    """1st Ctrl+C is cooperative (KI); 2nd forces SystemExit(130), restoring handler."""
    import signal

    import pytest

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        installed_handlers: list = []
        restore_calls: list = []
        orig = signal.SIG_DFL
        monkeypatch.setattr(signal, "getsignal", lambda sig: orig)

        def fake_signal(sig, handler):
            if callable(handler):
                installed_handlers.append(handler)
            else:
                restore_calls.append(handler)
                installed_handlers.append(handler)
            return None

        monkeypatch.setattr(signal, "signal", fake_signal)
        monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)

        args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
        main.cmd_multi(args)
        assert runner.is_cancelled() is False
        assert installed_handlers, "custom SIGINT handler must be installed"
        handler = installed_handlers[0]
        assert callable(handler)

        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
        assert runner.is_cancelled() is True

        with pytest.raises(SystemExit) as exc:
            handler(signal.SIGINT, None)
        assert exc.value.code == 130
        assert restore_calls, "2nd press must restore the original handler"
        assert restore_calls[0] is orig
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_sigint_second_press_forces_sig_dfl(monkeypatch):
    """2nd Ctrl+C always restores SIG_DFL (not a captured custom handler) and exits 130."""
    import signal

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        installed: list = []
        restores: list = []

        def custom_handler(signum, frame):
            return None

        def fake_signal(sig, handler):
            if callable(handler):
                installed.append(handler)
            else:
                restores.append(handler)
            return None

        monkeypatch.setattr(signal, "getsignal", lambda sig: custom_handler)
        monkeypatch.setattr(signal, "signal", fake_signal)
        monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)

        args = type(
            "A",
            (),
            {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False},
        )()
        main.cmd_multi(args)
        handler = installed[0]
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
        with pytest.raises(SystemExit) as exc:
            handler(signal.SIGINT, None)
        assert exc.value.code == 130
        assert restores and restores[0] is signal.SIG_DFL
        assert restores[-1] is signal.SIG_DFL
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_finally_restores_dfl_when_no_orig(monkeypatch):
    """Non-main-thread / no-signal edge: never leave the custom handler installed."""
    import signal

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        calls: list = []

        def fake_getsignal(sig):
            raise ValueError("getsignal: no handler in non-main thread")

        def fake_signal(sig, handler):
            calls.append(handler)
            return None

        monkeypatch.setattr(signal, "getsignal", fake_getsignal)
        monkeypatch.setattr(signal, "signal", fake_signal)
        monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)

        args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
        main.cmd_multi(args)
        assert calls, "finally must attempt a restore even without orig"
        assert calls[-1] is signal.SIG_DFL
        assert not any(callable(c) and c not in (signal.SIG_DFL, signal.SIG_IGN) for c in calls[-1:]), \
            "last restore must not be the custom handler"
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_signal_install_failure_still_runs(monkeypatch):
    """signal.signal raising (non-main thread) must not break the run."""
    import signal

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        monkeypatch.setattr(signal, "getsignal", lambda sig: signal.SIG_DFL)

        def boom_signal(sig, handler):
            raise ValueError("signal only works in main thread")

        monkeypatch.setattr(signal, "signal", boom_signal)
        monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)

        args = type("A", (), {"mode": "daily", "accounts": ["a"], "parallel": 1, "debug": False})()
        main.cmd_multi(args)
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_interrupted_log_failure_still_exits_130(monkeypatch, capsys):
    """2nd Ctrl+C during interrupted-path DB write cannot mask exit 130."""
    import pytest

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, InterruptedError("interrupted by user"))}

        def log_boom(**kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", log_boom)

        args = type("A", (), {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
                              "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
                              "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None})()
        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)
        assert exc.value.code == 130
        err = capsys.readouterr().err
        assert "run log" in err
    finally:
        runner.reset_cancel()


def test_summarize_toe_interrupted_error_counts_ok(capsys):
    """(None, InterruptedError) entries count as COMPLETE (ok), not failed."""
    from hw_genie.runner import summarize_toe

    assert summarize_toe([("a", (None, InterruptedError("interrupted by user")))]) == 0
    out = capsys.readouterr().out
    assert "⏸ 1 interrupted, ❌ 0 failed" in out
    assert "interrupted" in out
    assert "a" in out


def test_summarize_toe_interrupted_flag_counts_ok(capsys):
    """A tier summary with interrupted=True (marker only) counts as ok."""
    from hw_genie.runner import summarize_toe

    summary = {
        "rival_results": [{"rivalId": "-1", "win": True}],
        "errors": [{"stage": "interrupted", "message": "interrupted by user"}],
        "completed_tier": False,
        "daily_reward": None,
        "final_tier": 7,
        "remaining_rivals": 2,
        "interrupted": True,
    }
    assert summarize_toe([("a", (summary, None))]) == 0
    out = capsys.readouterr().out
    assert "⏸ 1 interrupted, ❌ 0 failed" in out


def test_summarize_toe_interrupted_with_real_errors_still_fails(capsys):
    """interrupted=True with real bridge/API errors still counts as failed."""
    from hw_genie.runner import summarize_toe

    summary = {
        "rival_results": [{"rivalId": "-1", "win": True}],
        "errors": [
            {"stage": "interrupted", "message": "interrupted by user"},
            {"stage": "rivals", "message": "bridge dead"},
        ],
        "completed_tier": False,
        "daily_reward": None,
        "final_tier": 7,
        "remaining_rivals": 2,
        "interrupted": True,
    }
    assert summarize_toe([("a", (summary, None))]) == 1
    out = capsys.readouterr().out
    assert "Failed (1)" in out
    assert "1 error(s)" in out


def test_run_log_toe_interrupted_error_counts_ok():
    """_build_run_log_summary('toe', ...) marks InterruptedError entries ok=True."""
    from hw_genie.main import _build_run_log_summary, _run_log_account_failure

    assert _run_log_account_failure("toe", None, InterruptedError("interrupted by user")) is None
    entries, summary = _build_run_log_summary("toe", {"a": (None, InterruptedError("interrupted by user"))})
    assert entries == [{"account": "a", "ok": True, "error": None, "interrupted": True}]
    assert summary is None


def test_run_log_toe_interrupted_flag_counts_ok():
    """An interrupted tier dict without real errors counts as ok in run_logs."""
    from hw_genie.main import _build_run_log_summary, _run_log_account_failure

    summary = {
        "rival_results": [{"rivalId": "-1", "win": True}],
        "errors": [{"stage": "interrupted", "message": "interrupted by user"}],
        "completed_tier": False,
        "remaining_rivals": 2,
        "interrupted": True,
    }
    assert _run_log_account_failure("toe", summary, None) is None
    entries, err_summary = _build_run_log_summary("toe", {"a": (summary, None)})
    assert entries == [{"account": "a", "ok": True, "error": None, "interrupted": True}]
    assert err_summary is None


def test_run_log_toe_interrupted_with_real_errors_still_fails():
    """An interrupted tier dict with real errors still fails in run_logs."""
    from hw_genie.main import _build_run_log_summary, _run_log_account_failure

    summary = {
        "rival_results": [{"rivalId": "-1", "win": True}],
        "errors": [
            {"stage": "interrupted", "message": "interrupted by user"},
            {"stage": "rivals", "message": "bridge dead"},
        ],
        "completed_tier": False,
        "remaining_rivals": 2,
        "interrupted": True,
    }
    reason = _run_log_account_failure("toe", summary, None)
    assert reason is not None and "1 toe error(s)" in reason
    entries, err_summary = _build_run_log_summary("toe", {"a": (summary, None)})
    assert entries[0]["ok"] is False
    assert err_summary is not None and "a" in err_summary


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_pure_interrupt_exits_zero(monkeypatch):
    """Cooperative cancel with no real failures is a clean complete (exit 0)."""
    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, InterruptedError("interrupted by user"))}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

        args = type("A", (), {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
                              "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
                              "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None})()
        main.cmd_multi(args)  # must not raise SystemExit
        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [{"account": "a", "ok": True, "error": None, "interrupted": True}]
        assert records["error_summary"] is None
    finally:
        runner.reset_cancel()


@pytest.mark.parametrize(
    ("summary_args", "expected_detail"),
    [(("summary boom",), "summary boom"), ((), "RuntimeError")],
)
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_cooperative_cancel_summary_error_records_failed(
    monkeypatch, capsys, summary_args, expected_detail
):
    from hw_genie import main, runner
    from hw_genie.runner import _PendingInterruptError

    runner.reset_cancel()
    try:
        records = {}
        expected_error_summary = (
            f"failed to build run log summary: {expected_detail}"
        )

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {
                "b": (None, InterruptedError("plain")),
                "a": (None, _PendingInterruptError()),
            }

        def fail_summary(mode, results):
            raise RuntimeError(*summary_args)

        def fake_summarize(items):
            print("summary marker")
            return 0

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.main.summarize", fake_summarize)
        monkeypatch.setattr("hw_genie.main._build_run_log_summary", fail_summary)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "daily",
                "accounts": ["a", "b"],
                "parallel": 1,
                "debug": False,
                "dry_run": False,
                "_cli_argv": ["multi", "daily", "a", "b"],
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": expected_error_summary,
                "interrupted": True,
            },
            {
                "account": "b",
                "ok": False,
                "error": expected_error_summary,
                "interrupted": False,
            },
        ]
        assert records["error_summary"] == expected_error_summary
        assert records["log_text"] is not None
        assert "summary marker" in records["log_text"]
        assert "failed to build run log summary" not in records["log_text"]
        captured = capsys.readouterr()
        assert expected_error_summary in captured.err
        assert "Failed account(s): a, b" in captured.out
        assert "Rerun failed account(s): hw-genie multi daily a b" in captured.out
    finally:
        runner.reset_cancel()


@pytest.mark.parametrize(
    ("summary_args", "expected_detail"),
    [(("summary boom",), "summary boom"), ((), "RuntimeError")],
)
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_normal_summary_error_records_failed_entries(
    monkeypatch, capsys, summary_args, expected_detail
):
    from hw_genie import main
    from hw_genie.runner import _PendingInterruptError

    records = {}
    expected_error_summary = (
        f"failed to build run log summary: {expected_detail}"
    )

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        return {
            "b": (None, InterruptedError("plain")),
            "a": (None, _PendingInterruptError()),
        }

    def fail_summary(mode, results):
        raise RuntimeError(*summary_args)

    def fake_summarize(items):
        print("summary marker")
        return 0

    def fake_record(**kwargs):
        records.update(kwargs)

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", fake_summarize)
    monkeypatch.setattr("hw_genie.main._build_run_log_summary", fail_summary)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
    args = type(
        "A",
        (),
        {
            "mode": "daily",
            "accounts": ["a", "b"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "_cli_argv": ["multi", "daily", "a", "b"],
        },
    )()

    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)

    assert exc.value.code == 1
    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["accounts"] == [
        {
            "account": "a",
            "ok": False,
            "error": expected_error_summary,
            "interrupted": True,
        },
        {
            "account": "b",
            "ok": False,
            "error": expected_error_summary,
            "interrupted": False,
        },
    ]
    assert records["error_summary"] == expected_error_summary
    assert records["log_text"] is not None
    assert "summary marker" in records["log_text"]
    assert expected_error_summary not in records["log_text"]
    captured = capsys.readouterr()
    assert expected_error_summary in captured.err
    assert "Failed account(s): a, b" in captured.out
    assert "Rerun failed account(s): hw-genie multi daily a b" in captured.out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_outer_exception_summary_failure_records_entries(monkeypatch):
    from hw_genie import main
    from hw_genie.runner import _PendingInterruptError

    records = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        return {
            "b": (None, InterruptedError("plain")),
            "a": (None, _PendingInterruptError()),
        }

    def summarize_boom(items):
        raise RuntimeError("boom")

    def summary_boom(mode, results):
        raise RuntimeError("summary fail")

    def fake_record(**kwargs):
        records.update(kwargs)

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.main.summarize", summarize_boom)
    monkeypatch.setattr("hw_genie.main._build_run_log_summary", summary_boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
    args = type(
        "A",
        (),
        {
            "mode": "daily",
            "accounts": ["a", "b"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
        },
    )()

    with pytest.raises(RuntimeError, match="boom"):
        main.cmd_multi(args)

    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["accounts"] == [
        {"account": "a", "ok": False, "error": "boom", "interrupted": True},
        {"account": "b", "ok": False, "error": "boom", "interrupted": False},
    ]
    assert records["error_summary"] == "boom"
    assert "Traceback" in records["log_text"]


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_outer_exception_preserves_requested_account_order(monkeypatch):
    from hw_genie import main

    records = {}

    def preflight(accounts):
        return ["a"], {"b": (None, RuntimeError("pre-failure"))}

    def boom_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        raise RuntimeError("boom")

    def summary_boom(mode, results):
        raise RuntimeError("summary fail")

    def fake_record(**kwargs):
        records.update(kwargs)

    monkeypatch.setattr("hw_genie.main._preflight_multi_accounts", preflight)
    monkeypatch.setattr("hw_genie.main.run_all_accounts", boom_run)
    monkeypatch.setattr("hw_genie.main._build_run_log_summary", summary_boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
    args = type(
        "A",
        (),
        {
            "mode": "daily",
            "accounts": ["a", "b"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
        },
    )()

    with pytest.raises(RuntimeError, match="boom"):
        main.cmd_multi(args)

    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["accounts"] == [
        {"account": "a", "ok": False, "error": "boom", "interrupted": False},
        {"account": "b", "ok": False, "error": "boom", "interrupted": False},
    ]
    assert records["error_summary"] == "boom"


@pytest.mark.parametrize(
    "item_kind", ["none", "object", "bad_iterable", "broken_interrupted"]
)
def test_failure_account_entries_handles_unparseable_or_broken_result(item_kind):
    from hw_genie import main

    class _BadIterable:
        def __iter__(self):
            raise RuntimeError("broken tuple")

    class _BrokenResult:
        @property
        def interrupted(self):
            raise RuntimeError("broken result")

    if item_kind == "none":
        item = None
    elif item_kind == "object":
        item = object()
    elif item_kind == "bad_iterable":
        item = _BadIterable()
    else:
        item = (_BrokenResult(), None)
    entries = main._failure_account_entries(
        "asgard-raid",
        {"a": item},
        "failed to build run log summary: boom",
    )

    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "failed to build run log summary: boom",
            "interrupted": False,
        }
    ]


def test_failure_account_entries_uses_requested_account_order():
    from hw_genie import main

    entries = main._failure_account_entries(
        "daily",
        {"a": (None, None), "b": (None, None)},
        "failed to build run log summary: boom",
        accounts=["b", "a"],
    )

    assert [entry["account"] for entry in entries] == ["b", "a"]


def test_failure_account_entries_includes_missing_requested_accounts():
    from hw_genie import main

    entries = main._failure_account_entries(
        "daily",
        {"a": (None, None)},
        "failed to build run log summary: boom",
        accounts=["a", "b"],
    )

    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "failed to build run log summary: boom",
            "interrupted": False,
        },
        {
            "account": "b",
            "ok": False,
            "error": "failed to build run log summary: boom",
            "interrupted": False,
        },
    ]


@pytest.mark.parametrize("mode", ["toe", "invasion"])
@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_pending_marker_exits_zero(monkeypatch, capsys, mode):
    from hw_genie import main, runner
    from hw_genie.runner import _PendingInterruptError

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, _PendingInterruptError())}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": mode,
                "accounts": ["a"],
                "parallel": 1,
                "debug": False,
                "dry_run": False,
                "engine": "hybrid",
                "seeds": 2,
                "threshold": 250,
                "auth_server_url": "http://127.0.0.1:8765",
                "max_attempts": None,
            },
        )()
        main.cmd_multi(args)
        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert records["error_summary"] is None
        out = capsys.readouterr().out
        assert "interrupted" in out
        assert "⏸ 1 interrupted" in out
        assert "❌ 0 failed" in out
        assert "Failed (" not in out
    finally:
        runner.reset_cancel()


@pytest.mark.parametrize(
    "mode",
    [
        "daily",
        "full",
        "quests",
        "arena-watch",
        "consumable",
        "seers-game",
        "fates-wish",
        "power-tournament",
        "web-gift",
        "gift-up",
        "gift-reset",
        "skill-up",
        "challenge",
        "battle",
        "asgard-shop",
    ],
)
def test_pending_interrupt_marker_fails_other_modes(mode, capsys):
    from hw_genie import runner
    from hw_genie.main import (
        _build_run_log_summary,
        _is_interrupted_account,
        _run_log_account_failure,
    )
    from hw_genie.runner import _PendingInterruptError

    marker = _PendingInterruptError()
    assert _run_log_account_failure(mode, None, marker) == "interrupted by user"
    assert _is_interrupted_account(mode, None, marker) is True
    results = {"a": (None, marker)}
    summarize_by_mode = {
        "daily": lambda items: runner.summarize(items),
        "full": lambda items: runner.summarize(items),
        "quests": lambda items: runner.summarize_quests(items),
        "arena-watch": lambda items: runner.summarize_arena_watch(items),
        "consumable": lambda items: runner.summarize_consumable(items),
        "seers-game": lambda items: runner.summarize_seers_game(items),
        "fates-wish": lambda items: runner.summarize_fates_wish(items),
        "power-tournament": lambda items: runner.summarize_power_tournament(items),
        "web-gift": lambda items: runner.summarize_web_gifts(items),
        "gift-up": lambda items: runner.summarize_gift(items, mode="up"),
        "gift-reset": lambda items: runner.summarize_gift(items, mode="reset"),
        "skill-up": lambda items: runner.summarize_skill(items),
        "challenge": lambda items: runner.summarize_challenge(items),
        "battle": lambda items: runner.summarize_battle(items),
        "asgard-shop": lambda items: runner.summarize_asgard_shop(items),
    }
    failed = summarize_by_mode[mode](results.items())
    assert failed == 1
    out = capsys.readouterr().out
    assert "❌ Failed (1): a" in out
    entries, summary = _build_run_log_summary(mode, results)
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "interrupted by user",
            "interrupted": True,
        }
    ]
    assert summary == "1 account(s) failed: a (interrupted by user)"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_other_mode_pending_marker_cancel_exits_one(monkeypatch, capsys):
    from hw_genie import main, runner
    from hw_genie.runner import _PendingInterruptError

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, _PendingInterruptError())}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "daily",
                "accounts": ["a"],
                "parallel": 1,
                "debug": False,
                "dry_run": False,
                "_cli_argv": ["multi", "daily", "a"],
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "interrupted by user",
                "interrupted": True,
            }
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: a (interrupted by user)"
        )
        out = capsys.readouterr().out
        assert "Failed account(s): a" in out
        assert "Rerun failed account(s): hw-genie multi daily a" in out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_pure_cancel_exits_zero(monkeypatch):
    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        SKIP_REASON_CANCELLED,
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        records = {}
        result = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_CANCELLED,
                    cancelled=True,
                )
            ],
        )

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (result, None)}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        main.cmd_multi(args)

        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert records["error_summary"] is None
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_unresolved_cancel_exits_one(monkeypatch, capsys):
    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        records = {}
        result = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.ERROR,
                    error="cancelled after unresolved end",
                    cancelled=True,
                )
            ],
            error="slot 1: cancelled after unresolved end",
        )

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (result, None)}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
                "_cli_argv": ["multi", "asgard-raid", "--yes", "a"],
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "slot 1: cancelled after unresolved end",
                "interrupted": True,
            }
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: a (slot 1: cancelled after unresolved end)"
        )
        out = capsys.readouterr().out
        assert "Failed account(s): a" in out
        assert "Rerun failed account(s): hw-genie multi asgard-raid --yes a" in out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_cancel_skip_with_real_failure_exits_one(
    monkeypatch,
):
    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        SKIP_REASON_CANCELLED,
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        records = {}
        cancelled_result = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_CANCELLED,
                    cancelled=True,
                )
            ],
        )

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {
                "a": (cancelled_result, None),
                "b": (None, RuntimeError("boom")),
            }

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a", "b"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True},
            {"account": "b", "ok": False, "error": "boom", "interrupted": False},
        ]
        assert records["error_summary"] == "1 account(s) failed: b (boom)"
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_pending_marker_exits_zero(monkeypatch, capsys):
    from hw_genie import main, runner
    from hw_genie.runner import _PendingInterruptError

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, _PendingInterruptError())}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        main.cmd_multi(args)

        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert records["error_summary"] is None
        out = capsys.readouterr().out
        assert "interrupted" in out
        assert "0 failed" in out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_dry_run_pending_marker_exits_zero(
    monkeypatch, capsys
):
    from hw_genie import main, runner
    from hw_genie.runner import _PendingInterruptError

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, _PendingInterruptError())}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": None,
                "debug": False,
                "dry_run": True,
                "yes": False,
            },
        )()

        main.cmd_multi(args)

        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True}
        ]
        assert records["error_summary"] is None
        assert "dry-run; interrupted" in capsys.readouterr().out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_plain_interrupted_error_exits_one(
    monkeypatch, capsys
):
    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        records = {}

        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {"a": (None, InterruptedError("interrupted by user"))}

        def fake_record(**kwargs):
            records.update(kwargs)

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
                "_cli_argv": ["multi", "asgard-raid", "--yes", "a"],
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "interrupted by user",
                "interrupted": False,
            }
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: a (interrupted by user)"
        )
        out = capsys.readouterr().out
        assert "Failed account(s): a" in out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_real_runner_dry_run_pending_cancel_ok(monkeypatch):
    import threading

    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        SKIP_REASON_CANCELLED,
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        started = threading.Event()
        result_a = AsgardRaidRunResult(
            boss="maestro",
            dry_run=True,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_CANCELLED,
                    cancelled=True,
                )
            ],
        )

        def routine(client, account):
            assert account == "a"
            started.set()
            deadline = time.monotonic() + 10
            while not runner.is_cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            return result_a

        def interrupting_as_completed(futures):
            assert started.wait(timeout=10)
            raise KeyboardInterrupt

        records = {}
        monkeypatch.setattr(
            "hw_genie.runner.asgard_raid_routine", lambda dry_run=False: routine
        )
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())
        monkeypatch.setattr("hw_genie.runner.as_completed", interrupting_as_completed)
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log",
            lambda **kwargs: records.update(kwargs),
        )
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a", "b"],
                "parallel": 1,
                "debug": False,
                "dry_run": True,
                "yes": False,
            },
        )()

        main.cmd_multi(args)

        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True},
            {"account": "b", "ok": True, "error": None, "interrupted": True},
        ]
        assert records["error_summary"] is None
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_real_runner_pending_cancel_is_ok_but_unresolved_cancel_fails(
    monkeypatch, capsys
):
    import threading

    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        started = threading.Event()
        unresolved = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.ERROR,
                    error="cancelled after unresolved end",
                    cancelled=True,
                )
            ],
            error="slot 1: cancelled after unresolved end",
        )

        def routine(client, account):
            started.set()
            deadline = time.monotonic() + 10
            while not runner.is_cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            return unresolved

        def interrupting_as_completed(futures):
            assert started.wait(timeout=10)
            raise KeyboardInterrupt

        records = {}
        monkeypatch.setattr(
            "hw_genie.runner.asgard_raid_routine", lambda dry_run=False: routine
        )
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())
        monkeypatch.setattr("hw_genie.runner.as_completed", interrupting_as_completed)
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log",
            lambda **kwargs: records.update(kwargs),
        )
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a", "b"],
                "parallel": None,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "slot 1: cancelled after unresolved end",
                "interrupted": True,
            },
            {"account": "b", "ok": True, "error": None, "interrupted": True},
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: a (slot 1: cancelled after unresolved end)"
        )
        assert "Failed account(s): a" in capsys.readouterr().out
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_real_runner_parallel2_pending_cancel_is_ok_but_unresolved_cancel_fails(
    monkeypatch,
):
    import threading

    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        SKIP_REASON_CANCELLED,
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        started = {acc: threading.Event() for acc in ("a", "b")}
        cancelled_ok = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_CANCELLED,
                    cancelled=True,
                )
            ],
        )
        unresolved = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.ERROR,
                    error="cancelled after unresolved end",
                    cancelled=True,
                )
            ],
            error="slot 1: cancelled after unresolved end",
        )

        def routine(client, account):
            started[account].set()
            deadline = time.monotonic() + 10
            while not runner.is_cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            return cancelled_ok if account == "a" else unresolved

        def interrupting_as_completed(futures):
            assert started["a"].wait(timeout=10)
            assert started["b"].wait(timeout=10)
            raise KeyboardInterrupt

        records = {}
        monkeypatch.setattr(
            "hw_genie.runner.asgard_raid_routine", lambda dry_run=False: routine
        )
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())
        monkeypatch.setattr("hw_genie.runner.as_completed", interrupting_as_completed)
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log",
            lambda **kwargs: records.update(kwargs),
        )
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a", "b", "c"],
                "parallel": 2,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {"account": "a", "ok": True, "error": None, "interrupted": True},
            {
                "account": "b",
                "ok": False,
                "error": "slot 1: cancelled after unresolved end",
                "interrupted": True,
            },
            {"account": "c", "ok": True, "error": None, "interrupted": True},
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: b (slot 1: cancelled after unresolved end)"
        )
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_real_runner_worker_keyboard_interrupt_exits_one(
    monkeypatch,
):
    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        def routine(client, account):
            raise KeyboardInterrupt

        records = {}
        monkeypatch.setattr(
            "hw_genie.runner.asgard_raid_routine", lambda dry_run=False: routine
        )
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log",
            lambda **kwargs: records.update(kwargs),
        )
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a"],
                "parallel": 1,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "interrupted by user",
                "interrupted": False,
            }
        ]
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_asgard_raid_real_runner_parallel2_worker_keyboard_interrupt(
    monkeypatch,
):
    from hw_genie import main, runner
    from hw_genie.commands.asgard_raid import (
        AsgardRaidRunResult,
        AsgardRaidTeamResult,
    )
    from hw_genie.core.client import ResponseStatus

    runner.reset_cancel()
    try:
        success = AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SUCCESS,
                    damage=10,
                )
            ],
        )

        def routine(client, account):
            if account == "a":
                raise KeyboardInterrupt
            return success

        records = {}
        monkeypatch.setattr(
            "hw_genie.runner.asgard_raid_routine", lambda dry_run=False: routine
        )
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers",
            lambda acc: {"x-auth-token": "test"},
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda headers: MagicMock())
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log",
            lambda **kwargs: records.update(kwargs),
        )
        args = type(
            "A",
            (),
            {
                "mode": "asgard-raid",
                "accounts": ["a", "b"],
                "parallel": 2,
                "debug": False,
                "dry_run": False,
                "yes": True,
            },
        )()

        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)

        assert exc.value.code == 1
        assert records["status"] == "failed"
        assert records["exit_code"] == 1
        assert records["accounts"] == [
            {
                "account": "a",
                "ok": False,
                "error": "interrupted by user",
                "interrupted": False,
            },
            {"account": "b", "ok": True, "error": None, "interrupted": False},
        ]
        assert records["error_summary"] == (
            "1 account(s) failed: a (interrupted by user)"
        )
    finally:
        runner.reset_cancel()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_interrupt_with_real_failures_exits_1(monkeypatch):
    """Cancel with real failures alongside still exits 1 (not 130)."""
    import pytest

    from hw_genie import main, runner

    runner.reset_cancel()
    try:
        def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
            runner.request_cancel()
            return {
                "a": (None, InterruptedError("interrupted by user")),
                "b": (None, RuntimeError("boom")),
            }

        monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
        monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)

        args = type("A", (), {"mode": "toe", "accounts": ["a", "b"], "parallel": 1, "debug": False,
                              "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
                              "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None})()
        with pytest.raises(SystemExit) as exc:
            main.cmd_multi(args)
        assert exc.value.code == 1
    finally:
        runner.reset_cancel()


def test_run_all_accounts_systemexit_propagates(monkeypatch):
    """SystemExit during normal result fetch shuts down the pool and propagates."""
    import pytest

    from hw_genie import runner

    runner.reset_cancel()
    try:
        shutdown_calls: list[tuple[bool, bool]] = []

        class _FakeFuture:
            def done(self):
                return True

            def cancelled(self):
                return False

            def cancel(self):
                return False

            def result(self):
                raise SystemExit(130)

        class _FakePool:
            def submit(self, fn, acc, routine):
                return _FakeFuture()

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))

        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda max_workers=None: _FakePool())
        monkeypatch.setattr(
            runner,
            "as_completed",
            lambda futures: iter(futures),
        )
        with pytest.raises(SystemExit) as exc:
            runner.run_all_accounts(lambda c, a: None, accounts=["a"], max_parallel=1)
        assert exc.value.code == 130
        assert runner.is_cancelled() is True
        assert shutdown_calls == [(False, True)]
    finally:
        runner.reset_cancel()


def test_record_future_result_systemexit_requests_cancel(monkeypatch):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _Future:
            def result(self):
                raise SystemExit(130)

        pool = MagicMock()
        with pytest.raises(SystemExit) as exc:
            runner._record_future_result(_Future(), "a", {}, pool)

        assert exc.value.code == 130
        assert runner.is_cancelled() is True
        pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    finally:
        runner.reset_cancel()


def test_record_future_result_main_keyboard_interrupt_pool_none_reraises(
    monkeypatch,
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        class _Future:
            def done(self):
                return False

            def cancelled(self):
                return False

            def result(self):
                raise KeyboardInterrupt

        results = {}
        with pytest.raises(KeyboardInterrupt):
            runner._record_future_result(_Future(), "a", results, pool=None)

        assert runner.is_cancelled() is True
        assert results == {}
    finally:
        runner.reset_cancel()


def test_record_future_result_worker_keyboard_interrupt_with_cancel_requested_is_plain(
    caplog,
):
    from hw_genie import runner

    runner.reset_cancel()
    try:
        worker_exc = KeyboardInterrupt("worker stop")

        class _Future:
            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return worker_exc

            def result(self):
                raise worker_exc

        pool = MagicMock()
        results = {}
        runner.request_cancel()
        with caplog.at_level(logging.WARNING, logger="hw_genie.runner"):
            runner._record_future_result(_Future(), "a", results, pool)

        assert runner.is_cancelled() is True
        res, err = results["a"]
        assert res is None
        assert isinstance(err, InterruptedError)
        assert not isinstance(err, runner._PendingInterruptError)
        assert str(err) == "interrupted by user"
        pool.shutdown.assert_not_called()
        record = next(
            r
            for r in caplog.records
            if "worker raised KeyboardInterrupt" in r.getMessage()
        )
        assert "Account 'a'" in record.getMessage()
        assert record.exc_info is not None
        assert record.exc_info[0] is KeyboardInterrupt
    finally:
        runner.reset_cancel()


def test_run_all_accounts_systemexit_stops_cooperative_worker(monkeypatch):
    import threading

    from hw_genie import runner

    runner.reset_cancel()
    started = threading.Event()
    worker_done = threading.Event()
    rpc_calls: list[str] = []
    try:
        def routine(client, acc):
            if acc == "a":
                started.wait(10)
                raise SystemExit(130)
            rpc_calls.append("before-cancel")
            started.set()
            deadline = time.monotonic() + 10
            while not runner.is_cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            rpc_calls.append(
                "stopped-without-next-rpc"
                if runner.is_cancelled()
                else "would-send-next-rpc"
            )
            worker_done.set()
            return "stopped"

        def fake_run_for_account(acc, rout):
            return acc, rout(None, acc), None

        monkeypatch.setattr(runner, "run_for_account", fake_run_for_account)
        with pytest.raises(SystemExit) as exc:
            runner.run_all_accounts(
                routine, accounts=["a", "b"], max_parallel=2
            )

        assert exc.value.code == 130
        assert runner.is_cancelled() is True
        assert worker_done.wait(10)
        assert rpc_calls == ["before-cancel", "stopped-without-next-rpc"]
    finally:
        runner.reset_cancel()


# --- Compact ToE progress output (quiet|line|verbose) ---


def test_toe_progress_parser_defaults_to_line(mocker):
    """toe attack/run and multi toe default --progress to line; choices parse."""
    import sys

    from hw_genie import main

    mocker.patch("hw_genie.core.database.init_db")
    mocker.patch("hw_genie.core.database.install_token_masking_filter")
    mocker.patch("hw_genie.main.setup_logging")
    mock_attack = mocker.patch("hw_genie.main.cmd_toe_attack")
    mock_run = mocker.patch("hw_genie.main.cmd_toe_run")
    mock_multi = mocker.patch("hw_genie.main.cmd_multi")

    sys.argv = ["hw-genie", "toe", "attack", "-a", "TestUser"]
    main.main()
    assert mock_attack.call_args.args[0].progress == "line"

    sys.argv = ["hw-genie", "toe", "attack", "-a", "TestUser", "--progress", "quiet"]
    main.main()
    assert mock_attack.call_args.args[0].progress == "quiet"

    sys.argv = ["hw-genie", "toe", "run", "-a", "TestUser"]
    main.main()
    assert mock_run.call_args.args[0].progress == "line"

    sys.argv = ["hw-genie", "toe", "run", "-a", "TestUser", "--progress", "verbose"]
    main.main()
    assert mock_run.call_args.args[0].progress == "verbose"

    sys.argv = ["hw-genie", "multi", "toe"]
    main.main()
    assert mock_multi.call_args.args[0].progress == "line"

    sys.argv = ["hw-genie", "multi", "toe", "--progress", "quiet"]
    main.main()
    assert mock_multi.call_args.args[0].progress == "quiet"


def test_cmd_toe_attack_forwards_progress(mocker):
    """toe attack threads --progress through to run_titan_arena."""
    from hw_genie.main import cmd_toe_attack

    mocker.patch("hw_genie.main._ensure_session", return_value={"x-auth-token": "t"})
    mocker.patch("hw_genie.main.resolve_account", return_value="TestUser")
    mocker.patch("hw_genie.main.HWClient")
    mock_run = mocker.patch("hw_genie.commands.titan_arena.run_titan_arena")
    mocker.patch("hw_genie.battle.engine.get_default_engine", return_value=MagicMock())
    args = MagicMock()
    args.account = "TestUser"
    args.rival = None
    args.titans = None
    args.dry_run = False
    args.estimate_only = False
    args.engine = "estimate"
    args.auth_server_url = "http://127.0.0.1:8765"
    args.progress = "quiet"
    cmd_toe_attack(args)
    assert mock_run.call_args.kwargs.get("progress") == "quiet"


def test_cmd_toe_run_forwards_progress(mocker):
    """toe run threads --progress through to run_titan_arena_tier."""
    from hw_genie.main import cmd_toe_run

    mocker.patch("hw_genie.main._ensure_session", return_value={"x-auth-token": "t"})
    mocker.patch("hw_genie.main.HWClient")
    mocker.patch("hw_genie.main.resolve_account", return_value="TestUser")
    mock_run = mocker.patch("hw_genie.commands.titan_arena.run_titan_arena_tier")
    mocker.patch("hw_genie.battle.engine.get_default_engine", return_value=MagicMock())
    args = MagicMock()
    args.account = "TestUser"
    args.titans = None
    args.threshold = 250
    args.stop_on_loss = False
    args.engine = "estimate"
    args.auth_server_url = "http://127.0.0.1:8765"
    args.seeds = 2
    args.max_attempts = None
    args.progress = "line"
    cmd_toe_run(args)
    assert mock_run.call_args.kwargs.get("progress") == "line"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_forwards_progress(monkeypatch):
    """multi toe threads --progress through to toe_routine."""
    from hw_genie import main

    captured = {}

    def fake_toe_routine(engine="hybrid", seeds_per_team=2, threshold=250, auth_server_url="http://127.0.0.1:8765", max_total_attempts=None, progress="line", **kw):
        captured["progress"] = progress
        return lambda c, a: ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)

    monkeypatch.setattr("hw_genie.runner.toe_routine", fake_toe_routine)
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)},
    )
    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None, "progress": "quiet"},
    )()
    main.cmd_multi(args)
    assert captured["progress"] == "quiet"


def test_toe_routine_line_mode_shares_dashboard(monkeypatch):
    """line mode shares one dashboard; quiet/verbose use none."""
    from hw_genie import runner

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    monkeypatch.setattr(
        "hw_genie.commands.titan_arena.run_titan_arena_tier",
        lambda client, **kw: {"ok": True, "progress": kw.get("progress"), "has_dashboard": kw.get("dashboard") is not None},
    )
    line_run = runner.toe_routine(engine="estimate", progress="line")
    assert isinstance(line_run.dashboard, runner.ToeProgressDashboard)
    res = line_run(FakeClient(), "Alice")
    assert res["progress"] == "line" and res["has_dashboard"] is True

    quiet_run = runner.toe_routine(engine="estimate", progress="quiet")
    assert getattr(quiet_run, "dashboard", None) is None


def test_dashboard_lock_ordering_two_accounts(capsys):
    """Two workers updating concurrently keep intact per-account lines."""
    import threading

    from hw_genie.runner import ToeProgressDashboard

    dash = ToeProgressDashboard(throttle_secs=0)
    assert hasattr(dash, "_lock")
    barrier = threading.Barrier(2)

    def worker(account):
        barrier.wait()
        for i in range(20):
            dash.update(account, f"rival -{i} [{i}/20] wins 0 pace 1s/attempt")

    threads = [threading.Thread(target=worker, args=(acc,)) for acc in ("alpha", "beta")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out = capsys.readouterr().out
    assert "\r" not in out
    alpha_lines = [line for line in out.splitlines() if line.startswith("[alpha]")]
    beta_lines = [line for line in out.splitlines() if line.startswith("[beta]")]
    assert len(alpha_lines) == 20 and len(beta_lines) == 20
    # No interleaved fragments: every line belongs wholly to one account.
    for line in out.splitlines():
        assert not (line.startswith("[alpha]") and "[beta]" in line)
        assert not (line.startswith("[beta]") and "[alpha]" in line)


def test_dashboard_updates_do_not_reorder_results(monkeypatch):
    """Dashboard printing never affects API parallelism or result ordering."""
    from hw_genie import runner

    runner.reset_cancel()
    try:
        monkeypatch.setattr(
            "hw_genie.runner.load_session_headers", lambda acc: {"x-auth-token": acc}
        )
        monkeypatch.setattr("hw_genie.runner.HWClient", lambda h: MagicMock())
        dash = runner.ToeProgressDashboard(throttle_secs=0)

        def routine(client, account):
            dash.update(account, "rival -1 [1/2] wins 0 pace 1s/attempt")
            return f"ok:{account}"

        results = runner.run_all_accounts(routine, accounts=["zulu", "alpha", "mike"], max_parallel=2)
        assert list(results) == ["zulu", "alpha", "mike"]
        assert results["alpha"] == ("ok:alpha", None)
    finally:
        runner.reset_cancel()


def test_sanitize_progress_log_collapses_carriage_returns():
    """Stored logs keep final visible text with no bare \\r."""
    from hw_genie.runner import sanitize_progress_log

    assert sanitize_progress_log(None) is None
    assert sanitize_progress_log("plain line\n") == "plain line\n"
    assert "\r" not in sanitize_progress_log("old\rnew line\n")
    assert sanitize_progress_log("old\rnew line\n") == "new line\n"
    assert sanitize_progress_log("\r[alpha] rival -1 [2/4] wins 1") == "[alpha] rival -1 [2/4] wins 1"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_stored_log_contains_no_cr(monkeypatch):
    """multi run-log text is sanitized even when workers emit \\r updates."""
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return 1

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        print("before\rafter line")
        return {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    args = type(
        "A",
        (),
        {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
         "dry_run": False, "engine": "hybrid", "seeds": 2, "threshold": 250,
         "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None, "progress": "line"},
    )()
    main.cmd_multi(args)
    assert "\r" not in (records.get("log_text") or "")
    assert "after line" in (records.get("log_text") or "")


def test_toe_routine_threads_bank_best_loss(monkeypatch):
    """toe_routine forwards bank_best_loss to run_titan_arena_tier (default True)."""
    from hw_genie import runner

    seen = {}

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    def fake_tier(client, titans=None, engine=None, attack_score_threshold=250, seeds_per_team=2, max_total_attempts=None, **kw):
        seen["bank"] = kw.get("bank_best_loss")
        return {"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}

    monkeypatch.setattr("hw_genie.commands.titan_arena.run_titan_arena_tier", fake_tier)
    runner.toe_routine(engine="estimate")(FakeClient(), "Alice")
    assert seen["bank"] is True
    runner.toe_routine(engine="estimate", bank_best_loss=False)(FakeClient(), "Alice")
    assert seen["bank"] is False


def test_toe_routine_defaults_seeds_10_and_end_on_loss_auto(monkeypatch):
    """toe_routine defaults to 10 seeds and leaves loss banking on auto."""
    from hw_genie import runner

    seen = {}

    class FakeClient:
        headers = {"x-auth-user-id": "99"}

    def fake_tier(client, titans=None, engine=None, attack_score_threshold=250, seeds_per_team=2, max_total_attempts=None, **kw):
        seen["seeds"] = seeds_per_team
        seen["bank"] = kw.get("end_on_loss")
        return {"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}

    monkeypatch.setattr("hw_genie.commands.titan_arena.run_titan_arena_tier", fake_tier)
    runner.toe_routine(engine="estimate")(FakeClient(), "Alice")
    assert seen == {"seeds": 10, "bank": None}
    runner.toe_routine(engine="estimate", seeds_per_team=3, end_on_loss=False)(FakeClient(), "Alice")
    assert seen == {"seeds": 3, "bank": False}
    runner.toe_routine(engine="estimate", seeds_per_team=3, end_on_loss=True)(FakeClient(), "Alice")
    assert seen == {"seeds": 3, "bank": True}


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_toe_threads_no_end_on_loss(monkeypatch):
    """multi toe --no-end-on-loss reaches toe_routine (default banking on)."""
    from hw_genie import main

    captured = {}

    def fake_toe_routine(engine="hybrid", seeds_per_team=10, threshold=250, auth_server_url="http://127.0.0.1:8765", max_total_attempts=None, progress="line", **kw):
        captured["seeds"] = seeds_per_team
        captured["bank"] = kw.get("end_on_loss")
        return lambda c, a: ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)

    monkeypatch.setattr("hw_genie.runner.toe_routine", fake_toe_routine)
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {"a": ({"rival_results": [], "errors": [], "completed_tier": False, "daily_reward": None}, None)},
    )

    def make_args(no_end=False, end=False):
        return type(
            "A",
            (),
            {"mode": "toe", "accounts": ["a"], "parallel": 1, "debug": False,
             "dry_run": False, "engine": "hybrid", "seeds": 10, "threshold": 250,
             "auth_server_url": "http://127.0.0.1:8765", "max_attempts": None,
             "no_bank_best_loss": False, "no_end_on_loss": no_end,
             "end_on_loss": end},
        )()

    # 未指定は auto（None）で、tier 側が回転/単一編成から決める。
    main.cmd_multi(make_args())
    assert captured == {"seeds": 10, "bank": None}
    main.cmd_multi(make_args(no_end=True))
    assert captured == {"seeds": 10, "bank": False}
    main.cmd_multi(make_args(end=True))
    assert captured == {"seeds": 10, "bank": True}


def test_load_session_headers_fresh_syncs_replica(monkeypatch):
    """fresh=True asks for a replica sync so long runs see rotated tokens."""
    from hw_genie.core import client as client_mod
    import hw_genie.core.database as db

    calls = {"n": 0}
    monkeypatch.setattr(db, "sync_replica", lambda: calls.__setitem__("n", calls["n"] + 1))
    monkeypatch.setattr(client_mod, "resolve_account", lambda alias: "Alice")
    monkeypatch.setattr(
        client_mod.SessionManager,
        "load",
        staticmethod(lambda account: {"headers": {"x-auth-token": "t"}}),
    )

    headers = client_mod.load_session_headers("Alice", fresh=True)

    assert headers == {"x-auth-token": "t"}
    assert calls["n"] == 1


def test_sync_replica_is_rate_limited(monkeypatch):
    """A second call inside the window must not dispose the pool again."""
    import hw_genie.core.database as db

    disposes: list[int] = []

    class _Engine:
        def dispose(self) -> None:
            disposes.append(1)

    monkeypatch.setattr(db, "_engine", _Engine())
    monkeypatch.setattr(db, "_last_replica_sync", 0.0)
    monkeypatch.setattr(db.time, "monotonic", lambda: 1000.0)

    db.sync_replica()
    db.sync_replica()
    assert len(disposes) == 1, "second call inside 30s must be a no-op"

    monkeypatch.setattr(db.time, "monotonic", lambda: 1000.0 + db._REPLICA_SYNC_INTERVAL + 1)
    db.sync_replica()
    assert len(disposes) == 2


def test_arena_watch_routine_converts_error_row(monkeypatch):
    """A setup error becomes the account's error row, never a worker crash."""
    from hw_genie import runner

    def boom(*_args, **_kwargs):
        raise RuntimeError("no snapshot")

    monkeypatch.setattr("hw_genie.commands.arena.run_multi_arena_watch", boom)

    result = runner.arena_watch_routine(
        MagicMock(), "Alice", team_name="auto", target_heroes=None
    )

    assert result["account"] == "Alice"
    assert result["state"] == "error"
    assert result["error"] == "no snapshot"


def test_arena_watch_routine_forwards_capture(monkeypatch):
    from hw_genie import runner

    captured: dict = {}

    def fake(*_args, **kwargs):
        captured.update(kwargs)
        return {"account": "Alice", "state": "no-attack"}

    monkeypatch.setattr("hw_genie.commands.arena.run_multi_arena_watch", fake)

    result = runner.arena_watch_routine(
        MagicMock(), "Alice", team_name="auto", capture=True
    )

    assert captured["capture"] is True
    assert result["account"] == "Alice"


def test_summarize_arena_watch_error_row_exits_1(capsys):
    from hw_genie.runner import summarize_arena_watch

    failed = summarize_arena_watch(
        [
            (
                "Alice",
                (
                    {
                        "account": "Alice",
                        "state": "error",
                        "error": "no snapshot",
                        "message": "no snapshot",
                    },
                    None,
                ),
            )
        ]
    )

    assert failed == 1
    out = capsys.readouterr().out
    assert "Multi arena-watch summary" in out
    assert "error: no snapshot" in out


def test_summarize_arena_watch_no_attack_and_dry_run_are_ok(capsys):
    from hw_genie.runner import summarize_arena_watch

    failed = summarize_arena_watch(
        [
            (
                "Alice",
                (
                    {
                        "account": "Alice",
                        "state": "no-attack",
                        "target_user_id": None,
                        "target_place": None,
                        "message": "waiting",
                    },
                    None,
                ),
            ),
            (
                "Bob",
                (
                    {
                        "account": "Bob",
                        "state": "dry-run",
                        "target_user_id": 222,
                        "target_place": 20,
                        "message": "ok",
                    },
                    None,
                ),
            ),
            (
                "Carol",
                (
                    {
                        "account": "Carol",
                        "state": "rejected",
                        "target_user_id": 333,
                        "target_place": 30,
                        "message": "NotAvailable",
                    },
                    None,
                ),
            ),
        ]
    )

    assert failed == 0
    out = capsys.readouterr().out
    assert "no-attack" in out and "dry-run" in out and "rejected" in out


def test_summarize_arena_watch_worker_error_is_failure(capsys):
    from hw_genie.runner import summarize_arena_watch

    failed = summarize_arena_watch([("Alice", (None, RuntimeError("worker down")))])

    assert failed == 1
    assert "worker down" in capsys.readouterr().out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_arena_watch_threads_execute_and_parallel(monkeypatch):
    from hw_genie import main

    captured: dict = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["keywords"] = dict(routine.keywords)
        captured["max_parallel"] = max_parallel
        return {
            "Alice": (
                {
                    "account": "Alice",
                    "state": "attacked",
                    "target_user_id": 222,
                    "target_place": 20,
                    "gap": 80,
                    "win": True,
                    "dry_run": False,
                    "message": "arenaAttack accepted.",
                },
                None,
            )
        }

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **_k: 1)

    args = type(
        "A",
        (),
        {
            "mode": "arena-watch",
            "accounts": ["Alice"],
            "parallel": 3,
            "debug": False,
            "dry_run": False,
            "yes": True,
            "team": "atk1",
            "target_heroes": [1, 2, 3, 4, 5],
            "interval": 30,
            "max_polls": 5,
            "once": True,
            "execute": True,
            "capture": True,
        },
    )()
    main.cmd_multi(args)

    assert captured["keywords"]["team_name"] == "atk1"
    assert captured["keywords"]["interval"] == 30
    assert captured["keywords"]["max_polls"] == 5
    assert captured["keywords"]["once"] is True
    assert captured["keywords"]["execute"] is True
    assert captured["keywords"]["capture"] is True
    assert captured["max_parallel"] == 3


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_arena_watch_allows_omitted_team(monkeypatch):
    """Omitting --team forwards None so each account resolves its own preset."""
    from hw_genie import main

    captured: dict = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["keywords"] = dict(routine.keywords)
        captured["max_parallel"] = max_parallel
        return {}

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **_k: 1)

    args = type(
        "A",
        (),
        {
            "mode": "arena-watch",
            "accounts": ["Alice"],
            "parallel": 3,
            "debug": False,
            "dry_run": True,
            "yes": False,
            "team": None,
            "target_heroes": None,
            "interval": 60,
            "max_polls": None,
            "once": True,
            "execute": False,
            "capture": False,
        },
    )()
    main.cmd_multi(args)

    assert captured["keywords"]["team_name"] is None
    assert captured["max_parallel"] == 3


def _battle_args(**overrides):
    """cmd_multi battle-mode args (prune is opt-in via ``--prune``)."""
    values = {
        "mode": "battle",
        "accounts": ["Alice"],
        "parallel": 1,
        "debug": False,
        "prune": False,
        "keep_days": 90,
        "battle_types": "arena",
        "battle_limit": 20,
    }
    values.update(overrides)
    return type("A", (), values)()


def _stub_battle_prune(monkeypatch):
    """Patch the prune path and the run-log write; return recorded cutoffs."""
    from hw_genie.core.battle_log import PruneStats

    calls: list = []

    def fake_prune(before):
        calls.append(before)
        return PruneStats(before=before)

    monkeypatch.setattr("hw_genie.core.battle_log.prune_battles", fake_prune)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **_k: 1)
    return calls


def _fake_battle_run(monkeypatch, results):
    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        return dict(results)

    monkeypatch.setattr("hw_genie.main.run_all_accounts", fake_run)


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_without_prune_does_not_prune(monkeypatch):
    """Without --prune the multi battle run never calls prune_battles."""
    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    calls = _stub_battle_prune(monkeypatch)
    _fake_battle_run(monkeypatch, {"Alice": (ImportStats(inserted=1, total=1), None)})

    main.cmd_multi(_battle_args())

    assert calls == []


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_prune_uses_keep_days(monkeypatch):
    """--prune --keep-days 90 calls prune_battles once with a ~90-day cutoff."""
    from datetime import datetime, timedelta, timezone

    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    calls = _stub_battle_prune(monkeypatch)
    _fake_battle_run(monkeypatch, {"Alice": (ImportStats(inserted=2, total=2), None)})

    before = datetime.now(timezone.utc)
    main.cmd_multi(_battle_args(prune=True, keep_days=90))
    after = datetime.now(timezone.utc)

    assert len(calls) == 1
    cutoff = calls[0]
    assert cutoff.tzinfo is not None
    assert before - timedelta(days=90, seconds=5) <= cutoff
    assert cutoff <= after - timedelta(days=90) + timedelta(seconds=5)


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_prune_skips_when_keep_days_zero(monkeypatch):
    """--keep-days 0 means keep everything, so prune_battles is not called."""
    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    calls = _stub_battle_prune(monkeypatch)
    _fake_battle_run(monkeypatch, {"Alice": (ImportStats(inserted=1, total=1), None)})

    main.cmd_multi(_battle_args(prune=True, keep_days=0))

    assert calls == []


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_prune_skips_zero_processed_with_warning(
    monkeypatch, capsys
):
    """A zero-replay success skips the prune and prints a warning."""
    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    calls = _stub_battle_prune(monkeypatch)
    _fake_battle_run(monkeypatch, {"Alice": (ImportStats(total=0), None)})

    main.cmd_multi(_battle_args(prune=True, keep_days=90))

    assert calls == []
    err = capsys.readouterr().err
    assert "skipping the prune" in err


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_partial_failure_still_prunes(monkeypatch, capsys):
    """Partial fetch errors are warnings: the prune runs and nothing fails."""
    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    calls = _stub_battle_prune(monkeypatch)
    _fake_battle_run(
        monkeypatch,
        {
            "Alice": (
                ImportStats(inserted=1, total=1, errors=["fetch arena: expired"]),
                None,
            )
        },
    )

    # No SystemExit: the failed count stays 0 for partial successes.
    main.cmd_multi(_battle_args(prune=True, keep_days=90))

    assert len(calls) == 1
    assert "❌ Failed" not in capsys.readouterr().out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_battle_prune_failure_keeps_summary(monkeypatch, capsys):
    """A prune exception warns but the summary still prints and the run is ok."""
    from hw_genie import main
    from hw_genie.core.battle_log import ImportStats

    log_calls = []

    def fake_record(**kwargs):
        log_calls.append(kwargs)
        return 1

    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)

    def boom(before):
        raise RuntimeError("db locked")

    monkeypatch.setattr("hw_genie.core.battle_log.prune_battles", boom)
    _fake_battle_run(monkeypatch, {"Alice": (ImportStats(inserted=1, total=1), None)})

    main.cmd_multi(_battle_args(prune=True, keep_days=90))

    captured = capsys.readouterr()
    assert "battle prune failed (db locked)" in captured.err
    assert "Multi battle import summary" in captured.out
    assert len(log_calls) == 1
    assert log_calls[0]["status"] == "ok"
    assert log_calls[0]["exit_code"] == 0


def test_wait_for_cancel_reports_a_pending_request():
    from hw_genie import runner

    runner.reset_cancel()
    try:
        runner.request_cancel()
        assert runner.wait_for_cancel(10) is True
    finally:
        runner.reset_cancel()
    assert runner.wait_for_cancel(0.01) is False


def test_render_table_styler_receives_per_physical_line():
    from hw_genie.runner import _render_table

    seen: list[tuple[int, str]] = []

    def styler(i: int, raw_line: str, padded: str, dim: bool) -> str:
        seen.append((i, raw_line))
        return padded

    table = _render_table(
        ["A", "B"],
        [["first\nsecond", "value"]],
        styler,
    )
    assert "first" in table and "second" in table
    assert (0, "first") in seen
    assert (0, "second") in seen
    assert (0, "first\nsecond") not in seen
    assert (1, "value") in seen


def test_account_prefix_stream_prefixes_worker_lines():
    """Worker output is prefixed once per completed line; main-thread output is untouched."""
    import io
    from hw_genie.core.utils import reset_log_account, set_log_account
    from hw_genie.runner import _AccountPrefixStream

    target = io.StringIO()
    proxy = _AccountPrefixStream(target)
    proxy.write("main line\n")

    token = set_log_account("Alice")
    try:
        proxy.write("hello")
        proxy.write(" world\nnext")
        proxy.flush_account("Alice")
    finally:
        reset_log_account(token)

    assert target.getvalue() == "main line\n[Alice] hello world\n[Alice] next\n"


def test_account_prefix_stream_emits_bare_newline_for_blank_lines():
    """Leading/embedded blank lines are not prefixed with a trailing space."""
    import io
    from hw_genie.core.utils import reset_log_account, set_log_account
    from hw_genie.runner import _AccountPrefixStream

    target = io.StringIO()
    proxy = _AccountPrefixStream(target)
    token = set_log_account("Alice")
    try:
        proxy.write("\nfirst\n\nsecond\n")
    finally:
        reset_log_account(token)

    assert target.getvalue() == "\n[Alice] first\n\n[Alice] second\n"


def test_account_prefix_stream_writelines_forwards_each_line():
    """writelines goes through write so prefixes/buffering/locking apply."""
    import io
    from hw_genie.core.utils import reset_log_account, set_log_account
    from hw_genie.runner import _AccountPrefixStream

    target = io.StringIO()
    proxy = _AccountPrefixStream(target)
    token = set_log_account("Alice")
    try:
        proxy.writelines(["first\n", "sec", "ond\n"])
    finally:
        reset_log_account(token)

    assert target.getvalue() == "[Alice] first\n[Alice] second\n"


def test_run_for_account_entry_resets_account_when_flush_fails(monkeypatch):
    """flush_account failure must not skip reset_log_account."""
    from hw_genie import runner
    from hw_genie.core.utils import get_log_account

    class _FailingStream:
        def flush_account(self, account):
            raise BrokenPipeError("closed")

    monkeypatch.setattr(runner.sys, "stdout", _FailingStream())
    monkeypatch.setattr(
        runner, "run_for_account", lambda account, routine: (account, "ok", None)
    )

    with pytest.raises(BrokenPipeError):
        runner._run_for_account_entry("alpha", lambda c, a: None)
    assert get_log_account() is None


def test_prefix_output_enabled_for_daily_full_and_partials():
    """Only daily/full routines (and their partials) enable account prefixes."""
    from functools import partial

    from hw_genie import runner

    assert runner._prefix_output_enabled(runner.daily_routine) is True
    assert runner._prefix_output_enabled(runner.full_routine) is True
    assert (
        runner._prefix_output_enabled(
            partial(runner.daily_routine, item_max_iterations=1)
        )
        is True
    )
    assert (
        runner._prefix_output_enabled(
            partial(runner.full_routine, item_max_iterations=1)
        )
        is True
    )
    assert (
        runner._prefix_output_enabled(
            partial(
                partial(runner.daily_routine, item_max_iterations=1),
                item_max_iterations=2,
            )
        )
        is True
    )
    assert runner._prefix_output_enabled(runner.quests_routine()) is False
    assert runner._prefix_output_enabled(lambda client, account: None) is False


def test_prefix_output_enabled_unwraps_wrapped_routines():
    """functools.wraps wrapper chains reach the marked routine via __wrapped__."""
    import functools

    from hw_genie import runner

    @functools.wraps(runner.daily_routine)
    def wrapped(*args, **kwargs):
        return runner.daily_routine(*args, **kwargs)

    assert runner._prefix_output_enabled(wrapped) is True

    # Drop the copied marker so the helper must traverse __wrapped__.
    plain = functools.wraps(runner.full_routine)(lambda *args, **kwargs: None)
    del plain.prefix_output
    assert runner._prefix_output_enabled(plain) is True


def test_prefix_output_enabled_handles_non_hashable_callable():
    from hw_genie import runner

    class _UnhashableCallable:
        __hash__ = None

        def __call__(self, client, account):
            return None

    assert runner._prefix_output_enabled(_UnhashableCallable()) is False


def test_run_all_accounts_prefixes_worker_output(monkeypatch, capsys):
    """daily_routine/full_routine workers get [account] prefixes in run_all_accounts."""
    from functools import partial

    import hw_genie.runner as runner

    monkeypatch.setattr(
        "hw_genie.runner.run_for_account",
        lambda account, routine: (
            print(f"line from {account}") or (account, "ok", None)
        ),
    )

    results = runner.run_all_accounts(
        runner.daily_routine, accounts=["alpha", "beta"], max_parallel=1
    )
    assert results["alpha"][0] == "ok"
    assert results["beta"][0] == "ok"
    out = capsys.readouterr().out
    assert "[alpha] line from alpha" in out
    assert "[beta] line from beta" in out

    partial_results = runner.run_all_accounts(
        partial(runner.full_routine, item_max_iterations=3),
        accounts=["alpha"],
        max_parallel=1,
    )
    assert partial_results["alpha"][0] == "ok"
    assert "[alpha] line from alpha" in capsys.readouterr().out


def test_run_all_accounts_non_prefix_routine_output_untouched(monkeypatch, capsys):
    """Routines other than daily/full do not get account prefixes."""
    import hw_genie.runner as runner

    monkeypatch.setattr(
        "hw_genie.runner.run_for_account",
        lambda account, routine: (
            print(f"line from {account}") or (account, "ok", None)
        ),
    )

    results = runner.run_all_accounts(
        lambda client, account: None, accounts=["alpha"], max_parallel=1
    )
    assert results["alpha"][0] == "ok"
    out = capsys.readouterr().out
    assert "line from alpha" in out
    assert "[alpha] line from alpha" not in out


def test_account_prefix_stream_does_not_duplicate_account_label():
    """Lines already carrying [account] from quest messages get no second prefix."""
    import io
    from hw_genie.core.utils import reset_log_account, set_log_account
    from hw_genie.runner import _AccountPrefixStream

    target = io.StringIO()
    proxy = _AccountPrefixStream(target)
    token = set_log_account("Alice")
    try:
        proxy.write("❌ [Alice] quest failed\nℹ️  [Alice] skipped\nplain\n")
    finally:
        reset_log_account(token)

    assert target.getvalue() == "❌ [Alice] quest failed\nℹ️  [Alice] skipped\n[Alice] plain\n"


def test_daily_routine_cancelled_during_raid_skips_remaining_steps(monkeypatch):
    """A cooperative cancel during run_daily_raid stops before quests/exchange/status."""
    import hw_genie.runner as runner

    class FakeClient:
        def exchange_stones(self):
            raise AssertionError("exchange must be skipped after cancel")

        def fetch_player_status(self):
            raise AssertionError("status fetch must be skipped after cancel")

    def fake_daily(client, **kwargs):
        runner.request_cancel()
        return "ok"

    def fake_quests(*args, **kwargs):
        raise AssertionError("quests must be skipped after cancel")

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", fake_daily)
    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_quests)
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": None,
    )
    runner.reset_cancel()
    try:
        assert runner.daily_routine(FakeClient(), "acc") is None
    finally:
        runner.reset_cancel()


def test_summarize_shows_quest_success_failure_counts(capsys, monkeypatch):
    """daily/full summary includes quest success/failure counts."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    from hw_genie import runner
    from hw_genie.core.client import PlayerStatus

    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )
    results = [
        ("Alice", (runner.DailyRunResult(status, quests_succeeded=2, quests_failed=1), None)),
        ("Bob", (runner.DailyRunResult(status), None)),
    ]
    failed = runner.summarize(results)
    out = capsys.readouterr().out
    assert failed == 0
    assert "Quest ✅/❌" in out
    alice_cells = [c.strip() for c in next(
        line for line in out.splitlines() if line.startswith("Alice")
    ).split("|")]
    assert alice_cells[-1] == "2/1"
    bob_cells = [c.strip() for c in next(
        line for line in out.splitlines() if line.startswith("Bob")
    ).split("|")]
    assert bob_cells[-1] == "0/0"


def test_quest_counts_three_tuple():
    from hw_genie.runner import _quest_counts

    assert _quest_counts((["a", "b"], ["c"], ["d"])) == (2, 1)
    assert _quest_counts((["a"], ["b", "c"], [])) == (1, 2)
    assert _quest_counts(([], [], [])) == (0, 0)


def test_quest_counts_rejects_invalid_shapes():
    from hw_genie.runner import _quest_counts

    for invalid in (
        "not-a-tuple",
        None,
        {"succeeded": [], "failed": []},
        (["a"], ["b"]),
        [["a"], ["b"], []],
        ([], [], [], []),
    ):
        with pytest.raises(ValueError):
            _quest_counts(invalid)
    for invalid in (
        (None, "abc", []),
        (object(), 5, []),
        (["a", "b"], None, []),
        (["a"], ["b"], "bad"),
    ):
        with pytest.raises(TypeError):
            _quest_counts(invalid)


def test_summarize_rejects_plain_player_status():
    from hw_genie.core.client import PlayerStatus
    from hw_genie.runner import _status_cells

    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )
    assert _status_cells("Alice", status) is None


@pytest.mark.parametrize("routine_name", ["daily_routine", "full_routine"])
def test_daily_pipeline_fetch_status_failure_keeps_counts_in_result(
    monkeypatch, capsys, caplog, routine_name
):
    """fetch_player_status failure retains counts in DailyRunResult; summary reports status unavailable."""
    from hw_genie import main, runner

    class FakeClient:
        def exchange_stones(self):
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            raise RuntimeError("status endpoint down")

    quest_calls: list[dict] = []

    def fake_quests(*args, **kwargs):
        quest_calls.append(kwargs)
        return ([{"id": 1}], [{"id": 2}, {"id": 3}], [])

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", lambda *a, **k: "ok")
    monkeypatch.setattr("hw_genie.commands.quests.run_quest_execute", fake_quests)
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": None,
    )

    with caplog.at_level(logging.ERROR, logger="hw_genie.runner"):
        result = getattr(runner, routine_name)(FakeClient(), "acc")
    assert isinstance(result, runner.DailyRunResult)
    assert result.status is None
    assert result.quests_succeeded == 1
    assert result.quests_failed == 2
    assert len(quest_calls) == 1
    assert "player_status" in quest_calls[0]
    assert quest_calls[0]["player_status"] is None
    error_records = [
        record
        for record in caplog.records
        if record.name == "hw_genie.runner"
        and record.levelno == logging.ERROR
        and record.getMessage()
        == "Failed to fetch status for account 'acc': status endpoint down"
    ]
    assert len(error_records) == 1

    failed = runner.summarize([("acc", (result, None))])
    out = capsys.readouterr().out
    assert failed == 1
    assert "acc (status unavailable)" in out
    assert main._run_log_account_failure("daily", result, None) == "status unavailable"
    assert main._run_log_account_failure("full", result, None) == "status unavailable"


def test_run_log_account_failure_handles_daily_run_result():
    from hw_genie import main, runner
    from hw_genie.core.client import PlayerStatus

    status = PlayerStatus(
        name="Alpha", level=130, gold=1000, gems=10, energy=80, arena_rank=3, grand_rank=2
    )
    invalid = PlayerStatus()
    assert main._run_log_account_failure(
        "daily", runner.DailyRunResult(status, quests_succeeded=2, quests_failed=1), None
    ) is None
    assert main._run_log_account_failure(
        "full", runner.DailyRunResult(None, quests_succeeded=2, quests_failed=1), None
    ) == "status unavailable"
    assert main._run_log_account_failure(
        "daily", runner.DailyRunResult(invalid, quests_succeeded=1, quests_failed=0), None
    ) == "status unavailable"
    assert main._run_log_account_failure("daily", status, None) == "status unavailable"
    assert main._run_log_account_failure("full", status, None) == "status unavailable"
    assert main._run_log_account_failure("daily", invalid, None) == "status unavailable"


@pytest.mark.parametrize("routine_name", ["daily_routine", "full_routine"])
def test_daily_pipeline_status_fetch_auth_error_propagates(monkeypatch, routine_name):
    """HWAuthError from fetch_player_status propagates instead of being swallowed."""
    from pytest import raises
    from hw_genie import runner
    from hw_genie.core.client import HWAuthError

    class FakeClient:
        def exchange_stones(self):
            return type("R", (), {"exchange_info": None})()

        def fetch_player_status(self):
            raise HWAuthError("Session expired")

    monkeypatch.setattr("hw_genie.commands.daily_raid.run_daily_raid", lambda *a, **k: "ok")
    monkeypatch.setattr(
        "hw_genie.core.session_manager.SessionManager.build_item_raid_payload",
        lambda account="default": None,
    )

    with raises(HWAuthError):
        getattr(runner, routine_name)(FakeClient(), "acc")


def test_quest_cell_counts_parsing():
    from hw_genie.runner import _quest_cell_counts

    assert _quest_cell_counts("2/0") == (2, 0)
    assert _quest_cell_counts("0/3") == (0, 3)
    assert _quest_cell_counts("2/1") == (2, 1)
    assert _quest_cell_counts("-/-") is None
    assert _quest_cell_counts("-") is None
    assert _quest_cell_counts("x/1") is None
    assert _quest_cell_counts("1/") is None


def test_render_summary_table_energy_header_uses_emoji_variation_selector():
    from hw_genie.runner import _SUMMARY_HEADERS

    assert "⚡️Energy" in _SUMMARY_HEADERS
    assert "\u26a1\ufe0fEnergy" in _SUMMARY_HEADERS


def test_web_gift_run_log_failure_mapping():
    from hw_genie.commands.web_gifts import WebGiftStatusResult
    from hw_genie.main import _build_run_log_summary, _run_log_account_failure

    ok = WebGiftStatusResult(account="a", gifts=[])
    failed = WebGiftStatusResult(account="a", gifts=[], error="db unavailable")
    assert _run_log_account_failure("web-gift", ok, None) is None
    assert _run_log_account_failure("web-gift", failed, None) == "db unavailable"
    assert (
        _run_log_account_failure("web-gift", None, None)
        == "web-gift result unavailable"
    )
    entries, summary = _build_run_log_summary("web-gift", {"a": (failed, None)})
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "db unavailable",
            "interrupted": False,
        }
    ]
    assert summary == "1 account(s) failed: a (db unavailable)"


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_web_gift_sync_warning_is_recorded(monkeypatch):
    from types import SimpleNamespace

    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return None

    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: SimpleNamespace(warnings=["solfors: down"]),
    )
    monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
    args = type(
        "A",
        (),
        {"mode": "web-gift", "accounts": ["a"], "parallel": 4, "debug": False, "dry_run": False},
    )()
    main.cmd_multi(args)
    assert records["status"] == "ok"
    assert "solfors: down" in (records["log_text"] or "")


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_web_gift_sync_failure_is_recorded(monkeypatch):
    from hw_genie import main

    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return None

    def boom(*a, **k):
        raise RuntimeError("sync boom")

    monkeypatch.setattr("hw_genie.core.web_gifts.sync_catalog", boom)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", fake_record)
    args = type(
        "A",
        (),
        {"mode": "web-gift", "accounts": ["a", "b"], "parallel": 4, "debug": False, "dry_run": False},
    )()
    with pytest.raises(RuntimeError, match="sync boom"):
        main.cmd_multi(args)
    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["error_summary"] == "sync boom"
    assert records["accounts"] == [
        {"account": "a", "ok": False, "error": "sync boom", "interrupted": False},
        {"account": "b", "ok": False, "error": "sync boom", "interrupted": False},
    ]
    assert "sync boom" in (records["log_text"] or "")


def test_cmd_multi_web_gift_succeeds_for_registered_account_without_session(
    monkeypatch, capsys, freeze_web_gift_clock
):
    from datetime import datetime, timedelta

    from hw_genie import main
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.web_gifts import GiftRecord, upsert_catalog

    now = datetime(2026, 12, 31, 8, 0, 0)
    with get_write_session_local()() as db:
        db.add(Account(player_id="p-alice", alias="Alice"))
        db.commit()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="G1",
                url="https://www.hero-wars.com/?gift_id=G1",
                source="community",
                primary_source="community",
                created_at=now,
                expires_at=now + timedelta(hours=24),
                reward=[],
                seen_at=now,
            )
        ],
        now=now,
    )
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    main.cmd_multi(args)
    assert records["status"] == "ok"
    assert records["exit_code"] == 0
    assert records["accounts"] == [
        {"account": "Alice", "ok": True, "error": None, "interrupted": False}
    ]
    assert "G1" in (records["log_text"] or "")
    capsys.readouterr()


def test_cmd_multi_web_gift_claim_dry_run_without_session_succeeds(
    monkeypatch, capsys, freeze_web_gift_clock
):
    from datetime import timedelta

    from hw_genie import main
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.web_gifts import GiftRecord, upsert_catalog

    now = freeze_web_gift_clock
    with get_write_session_local()() as db:
        db.add(Account(player_id="p-alice", alias="Alice"))
        db.commit()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="G1",
                url="https://www.hero-wars.com/?gift_id=G1",
                source="community",
                primary_source="community",
                created_at=now,
                expires_at=now + timedelta(hours=24),
                reward=[],
                seen_at=now,
            )
        ],
        now=now,
    )
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not sync")),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
            "claim": True,
        },
    )()
    main.cmd_multi(args)
    assert records["status"] == "ok"
    assert records["exit_code"] == 0
    out = capsys.readouterr().out
    assert "Multi web-gift claim summary (dry-run)" in out
    assert "Planned gifts" in out
    assert "Alice" in out
    assert "| G1" in out
    assert "account(s) planned" in out
    assert records["accounts"] == [
        {"account": "Alice", "ok": True, "error": None, "interrupted": False}
    ]


def test_cmd_multi_web_gift_claim_mixed_ready_and_prefailed(
    monkeypatch, capsys
):
    from types import SimpleNamespace

    from hw_genie import main
    from hw_genie.commands.web_gifts import WebGiftClaimItem, WebGiftClaimResult
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "a1", "name": "Alice"}},
    )
    with get_write_session_local()() as db:
        db.add(Account(player_id="p-alice", alias="Alice"))
        db.add(Account(player_id="p-bob", alias="Bob"))
        db.commit()
    records: dict = {}
    sync_calls: list[int] = []
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: sync_calls.append(1) or SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr(
        "hw_genie.runner.web_gift_claim_routine",
        lambda dry_run=False: (
            lambda client, account: WebGiftClaimResult(
                account=account,
                items=[WebGiftClaimItem(gift_id="G1", status="claimed")],
            )
        ),
    )
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts, **kw: {
            acc: (routine(None, acc), None) for acc in accounts
        },
    )
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice", "Bob"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert sync_calls == [1]
    by_account = {entry["account"]: entry for entry in records["accounts"]}
    assert by_account["Alice"]["ok"] is True
    assert by_account["Bob"]["ok"] is False
    assert by_account["Bob"]["error"] == (
        "Session not found for account 'Bob'. "
        "Re-sync via auth-server/curl, then retry."
    )
    out = capsys.readouterr().out
    assert "Multi web-gift claim summary" in out
    assert "a1" not in out
    assert "Session not found for account 'Bob'." not in out
    assert "Bob: Re-sync via auth-server/curl, then retry." in out
    assert "Failed (1): Bob" in out


def test_cmd_multi_web_gift_unregistered_account_fails(monkeypatch, capsys):
    from hw_genie import main

    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Ghost"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert records["status"] == "failed"
    assert records["exit_code"] == 1
    assert records["accounts"][0]["account"] == "Ghost"
    assert records["accounts"][0]["ok"] is False
    assert "not registered" in (records["accounts"][0]["error"] or "")
    out = capsys.readouterr().out
    assert "not registered" in out
    assert "Session not found" not in out
    assert "Account 'Ghost'" not in out


def test_cmd_multi_web_gift_unregistered_prefailed_does_not_repeat_account(
    monkeypatch, capsys
):
    from hw_genie import main

    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Ghost"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert records["accounts"][0]["account"] == "Ghost"
    out = capsys.readouterr().out
    assert "Ghost: is not registered in the database." in out
    assert "Multi web-gift claim summary" in out
    assert "Account 'Ghost'" not in out
    assert "Ghost: Account 'Ghost'" not in out


def test_cmd_multi_web_gift_canonicalizes_lowercase_and_dedupes_case(monkeypatch, capsys):
    from hw_genie import main
    from hw_genie.core.database import Account, get_write_session_local

    with get_write_session_local()() as db:
        db.add(Account(player_id="p-alice", alias="Alice"))
        db.commit()
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["alice", "ALICE", "Alice"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    main.cmd_multi(args)
    assert records["status"] == "ok"
    assert records["accounts"] == [
        {"account": "Alice", "ok": True, "error": None, "interrupted": False}
    ]
    capsys.readouterr()


def test_cmd_multi_web_gift_ambiguous_alias_shows_real_error(monkeypatch, capsys):
    from hw_genie import main
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Carol",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "c1", "name": "Carol"}},
    )
    SessionManager.save(
        "carol",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "c2", "name": "carol"}},
    )
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["CAROL"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert records["status"] == "failed"
    assert "Multiple accounts registered" in (records["accounts"][0]["error"] or "")
    out = capsys.readouterr().out
    assert "Multiple accounts registered" in out
    assert "Session not found" not in out


def test_cmd_multi_web_gift_keeps_exact_alias_after_ambiguous_variant(
    monkeypatch, capsys
):
    from hw_genie import main
    from hw_genie.core.database import Account, get_session_local

    with get_session_local()() as db:
        db.add(Account(player_id="c1", alias="Carol", player_name="Carol"))
        db.add(Account(player_id="c2", alias="carol", player_name="carol"))
        db.commit()
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["CAROL", "carol"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    by_account = {entry["account"]: entry for entry in records["accounts"]}
    assert by_account["carol"]["ok"] is True
    assert by_account["CAROL"]["ok"] is False
    assert "Multiple accounts registered" in by_account["CAROL"]["error"]
    capsys.readouterr()


def test_cmd_multi_web_gift_skips_sync_when_no_ready_accounts(monkeypatch, capsys):
    from types import SimpleNamespace

    from hw_genie import main

    calls: list[int] = []
    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: calls.append(1) or SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Ghost"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert calls == []
    assert records["status"] == "failed"
    capsys.readouterr()


def test_cmd_multi_web_gift_dedupes_unregistered_alias_case_insensitively(
    monkeypatch, capsys
):
    from hw_genie import main

    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["ghost", "GHOST", " ghost "],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert records["status"] == "failed"
    assert len(records["accounts"]) == 1
    assert records["accounts"][0]["account"] == "ghost"
    assert "not registered" in (records["accounts"][0]["error"] or "")
    out = capsys.readouterr().out
    assert out.count("not registered") >= 1
    assert "Session not found" not in out


def test_cmd_multi_web_gift_uses_read_replica_updated_after_write(
    monkeypatch, capsys, freeze_web_gift_clock, isolated_web_gift_replica
):
    from datetime import datetime, timedelta

    from hw_genie import main
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.web_gifts import GiftRecord, upsert_catalog

    replica = isolated_web_gift_replica
    now = datetime(2026, 12, 31, 8, 0, 0)
    with get_write_session_local()() as db:
        db.add(Account(player_id="p-alice", alias="Alice"))
        db.commit()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="G_RYW",
                url="https://www.hero-wars.com/?gift_id=G_RYW",
                source="community",
                primary_source="community",
                created_at=now,
                expires_at=now + timedelta(hours=24),
                reward=[],
                seen_at=now,
            )
        ],
        now=now,
    )

    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log", lambda **kwargs: records.update(kwargs)
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice"],
            "parallel": 1,
            "debug": False,
            "dry_run": True,
        },
    )()
    main.cmd_multi(args)
    assert records["status"] == "ok"
    assert "G_RYW" in (records["log_text"] or "")
    assert replica.read_pull_count() >= 1
    replica.assert_write_engine_never_pulled()
    capsys.readouterr()


def test_summarize_web_gifts_sanitizes_all_table_cells(monkeypatch, capsys):
    from datetime import datetime, timedelta

    from hw_genie import runner
    from hw_genie.commands.web_gifts import WebGiftStatusResult
    from hw_genie.core import web_gifts as core_web_gifts
    from hw_genie.core.web_gifts import GiftRecord

    now = datetime(2026, 12, 31, 8, 0, 0)
    monkeypatch.setattr(core_web_gifts, "utcnow_naive", lambda: now)
    gift = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=now,
        expires_at=now + timedelta(hours=24),
        reward=[
            {
                "code": None,
                "name": "\x1b[31mGold\x1b[0m\n|Pipe",
                "amount": 1,
            }
        ],
        seen_at=now,
    )
    bad_res_account = "B\x1b[31mob\n|X"
    bad_exc_account = "C\x1b[31marol\n|Y"
    results = {
        "Alice": (WebGiftStatusResult(account="Alice", gifts=[gift]), None),
        bad_res_account: (
            WebGiftStatusResult(
                account=bad_res_account, error="boom\x1b[31m\n|err"
            ),
            None,
        ),
        bad_exc_account: (
            None,
            RuntimeError("failed\x1b[31m|exc"),
        ),
    }
    failed = runner.summarize_web_gifts(results.items())
    assert failed == 2
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "[31m" not in out
    assert "Gold" in out
    assert "\\|Pipe" in out
    assert "boom" in out
    assert "\\|err" in out
    assert "\n|err" not in out
    assert "failed" in out
    assert "\\|exc" in out
    assert "\n|exc" not in out
    assert "B ob \\|X" in out
    assert "C arol \\|Y" in out
    assert "❌ Failed (2): B ob \\|X, C arol \\|Y" in out


def test_summarize_web_gifts_empty_and_unavailable_rows(capsys):
    from hw_genie import runner
    from hw_genie.commands.web_gifts import WebGiftStatusResult

    results = {
        "Alice": (WebGiftStatusResult(account="Alice", gifts=[]), None),
        "Bob": (object(), None),
    }
    failed = runner.summarize_web_gifts(results.items())
    assert failed == 1
    out = capsys.readouterr().out
    assert "Alice" in out
    assert "0" in out
    assert "result unavailable" in out
    assert "Failed (1): Bob" in out


def test_summarize_web_gifts_claim_error_and_unavailable_rows_live(capsys):
    from hw_genie import runner

    failed = runner.summarize_web_gifts(
        [
            ("Alice", (None, RuntimeError("db down"))),
            ("Bob", (None, RuntimeError())),
            ("Carol", (object(), None)),
        ],
        claim=True,
    )
    assert failed == 3
    out = capsys.readouterr().out
    db_row = next(line for line in out.splitlines() if "db down" in line)
    assert "Alice" in db_row
    assert db_row.count("|") + 1 == 4
    empty_exc_row = next(line for line in out.splitlines() if "RuntimeError" in line)
    assert "Bob" in empty_exc_row
    assert "RuntimeError" in empty_exc_row
    assert empty_exc_row.count("|") + 1 == 4
    unavailable_row = next(
        line for line in out.splitlines() if "result unavailable" in line
    )
    assert "Carol" in unavailable_row
    assert unavailable_row.count("|") + 1 == 4
    assert "Failed (3): Alice, Bob, Carol" in out

    assert runner.summarize_web_gifts([("Alice", (None, RuntimeError("db down")))], claim=True) == 1
    out = capsys.readouterr().out
    assert "db down" in out
    assert "Failed (1): Alice" in out

    assert runner.summarize_web_gifts([("Bob", (None, RuntimeError()))], claim=True) == 1
    out = capsys.readouterr().out
    assert "RuntimeError" in out
    assert "Failed (1): Bob" in out

    assert runner.summarize_web_gifts([("Carol", (object(), None))], claim=True) == 1
    out = capsys.readouterr().out
    assert "result unavailable" in out
    assert "Failed (1): Carol" in out


def test_summarize_web_gifts_claim_error_and_unavailable_rows_dry_run(capsys):
    from hw_genie import runner

    failed = runner.summarize_web_gifts(
        [
            ("Alice", (None, RuntimeError("db down"))),
            ("Bob", (object(), None)),
        ],
        claim=True,
        dry_run=True,
    )
    assert failed == 2
    out = capsys.readouterr().out
    assert "Multi web-gift claim summary (dry-run)" in out
    db_row = next(line for line in out.splitlines() if "db down" in line)
    assert "Alice" in db_row
    assert db_row.count("|") + 1 == 3
    unavailable_row = next(
        line for line in out.splitlines() if "result unavailable" in line
    )
    assert "Bob" in unavailable_row
    assert unavailable_row.count("|") + 1 == 3
    assert "Failed (2): Alice, Bob" in out


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_web_gift_claim_uses_claim_routine(monkeypatch, capsys):
    from types import SimpleNamespace

    from hw_genie import main
    from hw_genie.commands.web_gifts import WebGiftClaimItem, WebGiftClaimResult

    records: dict = {}
    seen: dict[str, list[str]] = {}

    def fake_claim_routine(dry_run=False):
        assert dry_run is False

        def run(client, account):
            seen.setdefault("accounts", []).append(account)
            return WebGiftClaimResult(
                account=account,
                items=[WebGiftClaimItem(gift_id="G1", status="claimed")],
            )

        return run

    monkeypatch.setattr(
        "hw_genie.runner.web_gift_claim_routine", fake_claim_routine
    )
    monkeypatch.setattr(
        "hw_genie.runner.web_gift_status_routine",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("status routine must not run")
        ),
    )
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts, **kw: {
            acc: (routine(None, acc), None) for acc in accounts
        },
    )
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    main.cmd_multi(args)
    assert seen["accounts"] == ["Alice"]
    assert records["status"] == "ok"
    assert records["exit_code"] == 0
    text = records["log_text"] or ""
    assert "Multi web-gift claim summary" in text
    assert "Alice" in text
    capsys.readouterr()


@pytest.mark.usefixtures("bypass_multi_preflight")
def test_cmd_multi_web_gift_claim_failure_exits_1(monkeypatch, capsys):
    from types import SimpleNamespace

    from hw_genie import main
    from hw_genie.commands.web_gifts import WebGiftClaimItem, WebGiftClaimResult

    records: dict = {}
    monkeypatch.setattr(
        "hw_genie.runner.web_gift_claim_routine",
        lambda dry_run=False: (
            lambda client, account: WebGiftClaimResult(
                account=account,
                items=[WebGiftClaimItem(gift_id="G1", status="error", error="boom")],
            )
        ),
    )
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts, **kw: {
            acc: (routine(None, acc), None) for acc in accounts
        },
    )
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert records["status"] == "failed"
    assert records["accounts"] == [
        {
            "account": "Alice",
            "ok": False,
            "error": "1 claim(s) failed",
            "interrupted": False,
        }
    ]
    out = capsys.readouterr().out
    assert "Multi web-gift claim summary" in out


def test_cmd_multi_web_gift_live_claim_canonicalizes_dedupes_and_syncs_once(
    monkeypatch, capsys
):
    from types import SimpleNamespace

    from hw_genie import main
    from hw_genie.commands.web_gifts import WebGiftClaimItem, WebGiftClaimResult
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "a1", "name": "Alice"}},
    )
    records: dict = {}
    seen: list[str] = []
    sync_calls: list[int] = []

    def fake_claim_routine(dry_run=False):
        assert dry_run is False

        def run(client, account):
            seen.append(account)
            return WebGiftClaimResult(
                account=account,
                items=[WebGiftClaimItem(gift_id="G1", status="claimed")],
            )

        return run

    monkeypatch.setattr("hw_genie.runner.web_gift_claim_routine", fake_claim_routine)
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: sync_calls.append(1) or SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts, **kw: {
            acc: (routine(None, acc), None) for acc in accounts
        },
    )
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["alice", "ALICE", "Alice"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    main.cmd_multi(args)
    assert seen == ["Alice"]
    assert sync_calls == [1]
    assert records["status"] == "ok"
    assert records["exit_code"] == 0
    assert records["accounts"] == [
        {"account": "Alice", "ok": True, "error": None, "interrupted": False}
    ]
    capsys.readouterr()


def test_cmd_multi_web_gift_live_claim_unregistered_alias_reports_not_registered(
    monkeypatch, capsys
):
    from types import SimpleNamespace

    from hw_genie import main

    records: dict = {}
    sync_calls: list[int] = []
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: sync_calls.append(1) or SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["Ghost"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert sync_calls == []
    assert records["accounts"][0]["account"] == "Ghost"
    assert "not registered" in (records["accounts"][0]["error"] or "")
    out = capsys.readouterr().out
    assert "not registered" in out
    assert "Session not found" not in out


def test_cmd_multi_web_gift_live_claim_prefails_missing_or_partial_session(
    monkeypatch, capsys
):
    from types import SimpleNamespace

    from hw_genie import main
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Bob",
        {
            "headers": {"content-type": "application/json"},
            "player": {"id": "b1", "name": "Bob"},
        },
    )
    with get_write_session_local()() as db:
        db.add(Account(player_id="c1", alias="Carol"))
        db.commit()
    records: dict = {}
    sync_calls: list[int] = []
    monkeypatch.setattr(
        "hw_genie.core.web_gifts.sync_catalog",
        lambda *a, **k: sync_calls.append(1) or SimpleNamespace(warnings=[]),
    )
    monkeypatch.setattr("hw_genie.main.run_all_accounts", lambda *a, **k: {})
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        lambda **kwargs: records.update(kwargs),
    )
    args = type(
        "A",
        (),
        {
            "mode": "web-gift",
            "accounts": ["bob", "CAROL"],
            "parallel": 1,
            "debug": False,
            "dry_run": False,
            "claim": True,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 1
    assert sync_calls == []
    by_account = {entry["account"]: entry for entry in records["accounts"]}
    assert [entry["account"] for entry in records["accounts"]] == ["Bob", "Carol"]
    assert by_account["Bob"]["ok"] is False
    assert by_account["Bob"]["error"] == (
        "Session not found for account 'Bob'. "
        "Re-sync via auth-server/curl, then retry."
    )
    assert by_account["Carol"]["ok"] is False
    assert by_account["Carol"]["error"] == (
        "Session not found for account 'Carol'. "
        "Re-sync via auth-server/curl, then retry."
    )
    out = capsys.readouterr().out
    assert "Session not found for account 'Bob'." not in out
    assert "Session not found for account 'Carol'." not in out
    assert "Bob: Re-sync via auth-server/curl, then retry." in out
    assert "Carol: Re-sync via auth-server/curl, then retry." in out
    assert "not registered" not in out
