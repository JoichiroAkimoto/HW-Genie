"""CLI parser tests: option positions, required subcommands, multi modes, help.

These tests only build and parse with ``_build_parser()``; they never touch
the database or the network.
"""

import argparse
import json
import re

import pytest

from hw_genie.battle.engine import DEFAULT_AUTH_SERVER_URL

from hw_genie.main import (
    _MULTI_MODES,
    _build_parser,
    _cli_version,
    _did_you_mean,
    _multi_rerun_line,
    _reorder_multi_accounts,
    _strip_multi_accounts,
    _subparser_choices,
    cmd_multi,
    main,
)


@pytest.fixture(scope="module")
def parser():
    return _build_parser()


def _parse(parser, argv):
    # Raw parse_args result: common attributes are filled by the parser.
    return parser.parse_args(argv)


def _help(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 0
    return exc


def _walk(parsers):
    for sub in _subparser_choices(parsers).values():
        yield sub
        yield from _walk(sub)


# --- -a/--account and --debug at any level after the first subcommand ---


@pytest.mark.parametrize(
    "argv",
    [
        ["arena", "-a", "Alice", "status"],
        ["arena", "status", "-a", "Alice"],
        ["arena", "status", "--account", "Alice"],
        ["arena", "--debug", "status", "-a", "Alice"],
        ["arena", "team", "-a", "Alice", "set", "atk1", "--from-saved"],
        ["arena", "team", "set", "atk1", "-a", "Alice", "--from-saved"],
        ["toe", "-a", "Alice", "run"],
        ["toe", "run", "-a", "Alice"],
        ["gift", "-a", "Alice", "up"],
        ["gift", "up", "-a", "Alice"],
        ["skill", "-a", "Alice", "status"],
        ["skill", "status", "-a", "Alice"],
        ["skill", "up", "-a", "Alice"],
        ["asgard-raid", "-a", "Alice", "team", "list"],
        ["asgard-raid", "team", "-a", "Alice", "list"],
        ["asgard-raid", "team", "list", "-a", "Alice"],
        ["battle", "-a", "Alice", "import"],
        ["battle", "import", "-a", "Alice"],
        ["raid", "-a", "Alice", "hero", "101"],
        ["consumable", "-a", "Alice", "run"],
        ["challenge", "-a", "Alice", "send"],
    ],
)
def test_account_at_any_level(parser, argv):
    assert _parse(parser, argv).account == "Alice"


def test_last_account_occurrence_wins(parser):
    args = _parse(parser, ["arena", "-a", "Alice", "status", "-a", "Bob"])
    assert args.account == "Bob"
    args = _parse(parser, ["toe", "-a", "Alice", "run", "--account", "Bob"])
    assert args.account == "Bob"


def test_debug_at_any_level(parser):
    assert _parse(parser, ["arena", "--debug", "status"]).debug is True
    assert _parse(parser, ["arena", "status", "--debug"]).debug is True
    assert _parse(parser, ["toe", "--debug", "run"]).debug is True


def test_common_option_defaults_are_normalized(parser):
    args = _parse(parser, ["arena", "status"])
    assert args.account is None
    assert args.debug is False
    args = _parse(parser, ["log", "ls"])
    assert args.account is None
    assert args.debug is False


# --- required subcommands ---


@pytest.mark.parametrize(
    "argv",
    [
        ["raid"],
        ["consumable"],
        ["toe"],
        ["gift"],
        ["skill"],
        ["arena"],
        ["arena", "team"],
        ["battle"],
        ["challenge"],
        ["log"],
        ["asgard-raid"],
        ["asgard-raid", "team"],
        ["multi"],
        ["library"],
    ],
)
def test_missing_subcommand_exits_2(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


def test_no_command_parses_to_none(parser):
    args = _parse(parser, [])
    assert args.command is None


def test_main_without_command_prints_help_and_exits_0(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 0
    assert "hw-genie [-h] <command> [options]" in capsys.readouterr().out


def test_main_accepts_argv_and_normalizes_before_dispatch(monkeypatch):
    import hw_genie.main as main_mod

    seen = {}
    monkeypatch.setattr(main_mod, "cmd_arena_status", lambda args: seen.setdefault("args", args))
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    main(["arena", "-a", "Alice", "status"])
    assert seen["args"].account == "Alice"
    assert seen["args"].debug is False


def test_main_without_func_default_exits_2_to_stderr(monkeypatch, capsys):
    import hw_genie.main as main_mod

    fresh = _build_parser()
    for sub in [fresh, *_walk(fresh)]:
        sub._defaults.pop("func", None)
    monkeypatch.setattr(main_mod, "_build_parser", lambda: fresh)
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    with pytest.raises(SystemExit) as exc:
        main(["arena", "-a", "Alice", "status"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "Error: Command arena not implemented yet." in err


# --- sync / db-check / log / auth-server option surface ---


@pytest.mark.parametrize(
    "argv",
    [
        ["log", "ls", "--debug"],
        ["log", "show", "3", "--debug"],
        ["sync", "--debug"],
        ["db-check", "--debug"],
    ],
)
def test_debuggable_only_commands_accept_debug(parser, argv):
    assert _parse(parser, argv).debug is True


@pytest.mark.parametrize(
    "argv",
    [
        ["log", "ls", "-a", "Alice"],
        ["sync", "-a", "Alice"],
        ["db-check", "--account", "Alice"],
    ],
)
def test_debuggable_only_commands_reject_account(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


def test_sync_rebuild_flag(parser):
    assert _parse(parser, ["sync"]).rebuild is False
    assert _parse(parser, ["sync", "--rebuild"]).rebuild is True


def test_web_gift_sync_leaf_rejects_account(parser):
    for argv in (
        ["web-gift", "sync", "-a", "Alice"],
        ["web-gift", "sync", "--account", "Alice"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["web-gift", "-a", "Alice", "status"],
        ["web-gift", "-a", "Alice", "result"],
        ["web-gift", "status", "-a", "Alice"],
        ["web-gift", "result", "-a", "Alice"],
    ],
)
def test_web_gift_status_and_result_accept_account(parser, argv):
    assert _parse(parser, argv).account == "Alice"


@pytest.mark.parametrize(
    "argv",
    [
        ["web-gift", "-a", "Alice", "sync"],
        ["-a", "Alice", "web-gift", "sync"],
        ["web-gift", "sync", "-a", "Alice"],
    ],
)
def test_web_gift_sync_rejects_account_cli(argv):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


def test_web_gift_result_limit_parsing(parser):
    assert _parse(parser, ["web-gift", "result", "--limit", "1"]).limit == 1
    assert _parse(parser, ["web-gift", "result", "-n", "10"]).limit == 10
    assert _parse(parser, ["web-gift", "result", "--limit", "999999"]).limit == 999999


@pytest.mark.parametrize("value", ["0", "-1", "-100", "abc", "1.5"])
def test_web_gift_result_limit_rejects_invalid_values(parser, value):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["web-gift", "result", "--limit", value])
    assert exc.value.code == 2


def test_auth_server_debug_is_a_plain_flag(parser):
    args = _parse(parser, ["auth-server", "--debug", "--port", "8766"])
    assert args.debug is True
    assert args.port == 8766
    assert _parse(parser, ["auth-server"]).debug is False


# --- multi modes ---

MULTI_MODES = [
    "daily",
    "full",
    "quests",
    "asgard-shop",
    "asgard-raid",
    "consumable",
    "toe",
    "seers-game",
    "fates-wish",
    "invasion",
    "power-tournament",
    "web-gift",
    "gift-up",
    "gift-reset",
    "skill-up",
    "challenge",
    "battle",
    "arena-watch",
]


@pytest.mark.parametrize("mode", MULTI_MODES)
def test_multi_mode_minimal_parse(parser, mode):
    args = _parse(parser, ["multi", mode])
    assert args.command == "multi"
    assert args.mode == mode
    assert args.accounts == []
    assert args.parallel is None
    assert args.func is cmd_multi


def test_fats_wish_alias_only_rewrites_command_and_multi_mode_positions(parser):
    args = _parse(parser, ["-a", "fats-wish", "daily"])
    assert args.command == "daily"
    assert args.account == "fats-wish"

    args = _parse(parser, ["--account=fats-wish", "daily"])
    assert args.command == "daily"
    assert args.account == "fats-wish"

    args = _parse(parser, ["auth", "--memo", "fats-wish", "-a", "Alice"])
    assert args.command == "auth"
    assert args.memo == "fats-wish"

    args = _parse(parser, ["-a", "Alice", "auth", "--memo", "fats-wish"])
    assert args.memo == "fats-wish"

    args = _parse(parser, ["multi", "daily", "fats-wish"])
    assert args.mode == "daily"
    assert args.accounts == ["fats-wish"]

    args = _parse(parser, ["multi", "fats-wish", "fats-wish"])
    assert args.mode == "fates-wish"
    assert args.accounts == ["fats-wish"]


def test_fats_wish_alias_after_double_dash_matches_canonical(parser):
    from hw_genie.main import _normalize_fates_wish_alias

    args = _parse(parser, ["--", "fats-wish"])
    assert args.command == "fates-wish"

    args = _parse(parser, ["--", "multi", "fats-wish"])
    assert args.command == "multi"
    assert args.mode == "fates-wish"

    args = _parse(parser, ["multi", "--", "fats-wish"])
    assert args.mode == "fates-wish"

    # After ``--`` option-like tokens are command/mode positionals, so alias
    # normalization must not skip them as options.
    assert _normalize_fates_wish_alias(["--", "-a", "fats-wish", "fats-wish"]) == [
        "--",
        "-a",
        "fats-wish",
        "fats-wish",
    ]
    assert _normalize_fates_wish_alias(["multi", "--", "-p", "fats-wish", "fats-wish"]) == [
        "multi",
        "--",
        "-p",
        "fats-wish",
        "fats-wish",
    ]


def test_multi_mode_defaults(parser):
    assert _parse(parser, ["multi", "daily"]).iterations == 9999
    assert _parse(parser, ["multi", "fats-wish", "Alice", "--dry-run"]).mode == "fates-wish"
    assert _parse(parser, ["fats-wish", "-a", "Alice", "--dry-run"]).command == "fates-wish"
    assert _parse(parser, ["multi", "--parallel", "2", "fats-wish", "Alice"]).mode == "fates-wish"
    assert _parse(parser, ["multi", "-p", "2", "fats-wish", "Alice"]).mode == "fates-wish"
    assert _parse(parser, ["multi", "full"]).iterations == 9999
    toe = _parse(parser, ["multi", "toe"])
    assert toe.engine == "hybrid"
    assert toe.seeds == 10
    assert toe.threshold == 250
    assert toe.progress == "line"
    assert toe.rounds == 1
    assert toe.max_attempts is None
    assert toe.auth_server_url == DEFAULT_AUTH_SERVER_URL
    assert toe.no_bank_best_loss is False
    assert toe.end_on_loss is False
    assert toe.no_end_on_loss is False
    battle = _parse(parser, ["multi", "battle"])
    assert battle.battle_types == "arena,grand"
    assert battle.battle_limit == 20
    assert battle.keep_days == 90
    assert battle.prune is False
    challenge = _parse(parser, ["multi", "challenge"])
    assert challenge.challenge_wait == 10
    assert challenge.challenge_user_id is None
    assert challenge.challenge_type is None
    assert challenge.yes is False
    assert challenge.dry_run is False
    seers = _parse(parser, ["multi", "seers-game"])
    assert seers.pick == 2
    assert seers.max_games is None
    assert seers.dry_run is False
    fates = _parse(parser, ["multi", "fates-wish"])
    assert fates.dry_run is False
    invasion = _parse(parser, ["multi", "invasion"])
    assert invasion.dry_run is False
    assert invasion.chapter_id is None
    assert invasion.engine == "hybrid"
    assert invasion.auth_server_url == DEFAULT_AUTH_SERVER_URL
    assert invasion.stop_before_last is False
    assert invasion.surrender_before_last is False
    assert invasion.farm is False
    assert invasion.max_wins is None
    assert invasion.battle_delay is None
    invasion_stop = _parse(
        parser,
        [
            "multi",
            "invasion",
            "--chapter-id",
            "3121000024",
            "--stop-before-last",
            "--surrender-before-last",
        ],
    )
    assert invasion_stop.chapter_id == 3121000024
    assert invasion_stop.stop_before_last is True
    assert invasion_stop.surrender_before_last is True
    invasion_farm = _parse(
        parser, ["multi", "invasion", "--farm", "--max-wins", "53"]
    )
    assert invasion_farm.farm is True
    assert invasion_farm.max_wins == 53
    assert invasion_farm.battle_delay is None
    invasion_delay = _parse(
        parser, ["multi", "invasion", "--battle-delay", "12.5"]
    )
    assert invasion_delay.battle_delay == 12.5
    single_farm = _parse(parser, ["invasion", "--farm", "--max-wins", "12"])
    assert single_farm.farm is True
    assert single_farm.max_wins == 12
    watch = _parse(parser, ["multi", "arena-watch"])
    assert watch.interval == 60
    assert watch.team is None
    assert watch.target_heroes is None
    assert watch.max_polls is None
    assert watch.once is False
    assert watch.capture is False
    assert watch.execute is False
    assert watch.yes is False
    assert watch.dry_run is False
    assert _parse(parser, ["multi", "asgard-shop"]).gold_buffs is None
    consumable = _parse(parser, ["multi", "consumable"])
    assert consumable.lib is None
    assert consumable.method is None
    assert consumable.dry_run is False
    gift_up = _parse(parser, ["multi", "gift-up"])
    assert gift_up.limit is None
    assert gift_up.yes is False
    assert gift_up.dry_run is False
    gift_reset = _parse(parser, ["multi", "gift-reset"])
    assert gift_reset.limit is None
    assert gift_reset.max_power is None
    assert gift_reset.yes is False
    assert gift_reset.dry_run is False
    skill_up = _parse(parser, ["multi", "skill-up"])
    assert skill_up.limit is None
    assert skill_up.yes is False
    assert skill_up.dry_run is False
    assert skill_up.watch is False
    assert skill_up.interval is None
    assert skill_up.max_runs is None
    skill_up_watch = _parse(
        parser,
        ["multi", "skill-up", "--watch", "--interval", "5", "--max-runs", "3"],
    )
    assert skill_up_watch.watch is True
    assert skill_up_watch.interval == 5
    assert skill_up_watch.max_runs == 3
    asgard_raid = _parse(parser, ["multi", "asgard-raid"])
    assert asgard_raid.yes is False
    assert asgard_raid.dry_run is False
    assert _parse(parser, ["multi", "quests"]).dry_run is False
    assert _parse(parser, ["multi", "power-tournament"]).top == 3
    assert _parse(parser, ["multi", "power-tournament"]).dry_run is False


def test_toe_run_default_engine_differs_from_multi_toe(parser):
    assert _parse(parser, ["toe", "run"]).engine == "estimate"
    assert _parse(parser, ["multi", "toe"]).engine == "hybrid"


@pytest.mark.parametrize(
    "argv",
    [
        ["multi"],
        ["multi", "daily", "--engine"],
        ["multi", "daily", "--engine", "live"],
        ["multi", "daily", "--pick", "3"],
        ["multi", "toe", "--dry-run"],
        ["multi", "daily", "--dry-run"],
        ["multi", "gift-up", "--max-power", "100"],
        ["multi", "--engine", "live", "toe"],
        ["multi", "toe", "--gold"],
    ],
)
def test_multi_rejects_unrelated_or_misplaced_options(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "argv,parallel",
    [
        (["multi", "--parallel", "2", "battle", "--prune"], 2),
        (["multi", "battle", "--parallel", "2", "--prune"], 2),
        (["multi", "-p", "3", "daily", "Alice"], 3),
        (["multi", "daily", "Alice", "-p", "3"], 3),
    ],
)
def test_multi_parallel_before_and_after_mode(parser, argv, parallel):
    assert _parse(parser, argv).parallel == parallel


def test_multi_parallel_last_occurrence_wins(parser):
    args = _parse(parser, ["multi", "--parallel", "2", "toe", "--parallel", "5"])
    assert args.parallel == 5


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "--debug", "daily"],
        ["multi", "daily", "--debug"],
        ["multi", "--debug", "toe", "Alice"],
    ],
)
def test_multi_debug_before_and_after_mode(parser, argv):
    assert _parse(parser, argv).debug is True


def test_multi_intermixed_accounts(parser):
    args = _parse(parser, ["multi", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"

    args = _parse(
        parser,
        ["multi", "toe", "Alice", "--engine", "live", "--parallel", "1", "Bob", "--seeds", "3", "Carol"],
    )
    assert args.accounts == ["Alice", "Bob", "Carol"]
    assert args.engine == "live"
    assert args.parallel == 1
    assert args.seeds == 3

    args = _parse(parser, ["multi", "daily", "Alice", "--iterations", "5", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.iterations == 5


def test_multi_accounts_before_mode_options_still_parse(parser):
    args = _parse(parser, ["multi", "battle", "Alice", "Bob", "--prune", "--keep-days", "90"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.prune is True
    assert args.keep_days == 90


def test_multi_gold_exclusive_group(parser):
    assert _parse(parser, ["multi", "asgard-shop", "Alice", "--gold"]).gold_buffs is True
    assert _parse(parser, ["multi", "asgard-shop", "--no-gold"]).gold_buffs is False
    assert _parse(parser, ["asgard-shop", "--gold", "-a", "Alice"]).gold_buffs is True
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["multi", "asgard-shop", "--gold", "--no-gold"])
    assert exc.value.code == 2


def test_multi_end_on_loss_exclusive_group(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["multi", "toe", "--end-on-loss", "--no-end-on-loss"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["toe", "run", "--end-on-loss", "--no-end-on-loss"])
    assert exc.value.code == 2


# --- raw parse_args namespace completeness ---


@pytest.mark.parametrize(
    "argv",
    [
        ["arena", "status"],
        ["log", "ls"],
        ["sync"],
        ["db-check"],
        ["auth-server"],
        ["daily"],
        ["toe", "run"],
    ],
)
def test_raw_parse_fills_common_attributes(parser, argv):
    args = parser.parse_args(argv)
    assert args.account is None
    assert args.debug is False
    assert args.quiet is False
    assert not hasattr(args, "parallel")


@pytest.mark.parametrize("mode", MULTI_MODES)
def test_raw_parse_fills_multi_common_attributes(parser, mode):
    args = parser.parse_args(["multi", mode])
    assert args.account is None
    assert args.debug is False
    assert args.quiet is False
    assert args.parallel is None
    assert args.accounts == []


def test_multi_mode_list_matches_parser_choices(parser):
    multi_parser = _subparser_choices(parser)["multi"]
    assert list(_subparser_choices(multi_parser)) == list(_MULTI_MODES)
    assert list(_MULTI_MODES) == MULTI_MODES


# --- multi reordering: full option spellings, -- tail, intermixed values ---


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "toe", "--eng", "hybrid"],
        ["multi", "toe", "Alice", "--eng", "hybrid", "Bob"],
        ["multi", "--par", "2", "toe"],
        ["multi", "toe", "--thr", "100"],
        ["multi", "daily", "--iter", "5"],
    ],
)
def test_multi_rejects_abbreviated_long_options(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


def test_single_command_rejects_abbreviated_long_option(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["toe", "run", "--eng", "hybrid"])
    assert exc.value.code == 2


def test_multi_double_dash_tail_is_positional_verbatim(parser):
    args = _parse(parser, ["multi", "toe", "Alice", "--", "Bob", "--seeds", "3"])
    assert args.accounts == ["Alice", "Bob", "--seeds", "3"]
    assert args.seeds == 10

    args = _parse(parser, ["multi", "daily", "Alice", "--", "-Bob"])
    assert args.accounts == ["Alice", "-Bob"]

    args = _parse(parser, ["multi", "toe", "--engine", "live", "Alice", "--", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"


def test_multi_equals_form_intermixed(parser):
    args = _parse(parser, ["multi", "toe", "Alice", "--engine=live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"

    args = _parse(parser, ["multi", "--parallel=2", "toe", "Alice"])
    assert args.parallel == 2
    assert args.accounts == ["Alice"]


def test_multi_attached_short_parallel_intermixed(parser):
    args = _parse(parser, ["multi", "toe", "Alice", "-p2", "Bob"])
    assert args.parallel == 2
    assert args.accounts == ["Alice", "Bob"]

    args = _parse(parser, ["multi", "-p2", "toe", "Alice"])
    assert args.parallel == 2
    assert args.accounts == ["Alice"]


def test_multi_repeated_lib_intermixed(parser):
    args = _parse(
        parser,
        ["multi", "consumable", "Alice", "--lib", "1001", "Bob", "--lib", "1002", "--dry-run", "Carol"],
    )
    assert args.lib == [1001, 1002]
    assert args.accounts == ["Alice", "Bob", "Carol"]
    assert args.dry_run is True


def test_multi_target_heroes_intermixed(parser):
    args = _parse(
        parser,
        [
            "multi", "arena-watch", "Alice",
            "--target-heroes", "101", "102", "103", "104", "105",
            "Bob", "--interval", "30", "Carol",
        ],
    )
    assert args.target_heroes == [101, 102, 103, 104, 105]
    assert args.accounts == ["Alice", "Bob", "Carol"]
    assert args.interval == 30


def test_multi_negative_option_value_intermixed(parser):
    args = _parse(parser, ["multi", "toe", "Alice", "--threshold", "-5", "Bob"])
    assert args.threshold == -5
    assert args.accounts == ["Alice", "Bob"]


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "toe", "Alice", "--bogus", "1", "Bob"],
        ["multi", "toe", "Alice", "--bogus", "Bob"],
    ],
)
def test_multi_unknown_option_intermixed_rejected(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "arena-watch", "Alice", "--team"],
        ["multi", "consumable", "Alice", "--method"],
        ["multi", "toe", "Alice", "--auth-server-url"],
        ["multi", "battle", "Alice", "--battle-types"],
        ["multi", "challenge", "Alice", "--user-id"],
        ["multi", "arena-watch", "Alice", "Bob", "Carol", "Dave", "Eve", "--target-heroes", "1", "2"],
        ["multi", "toe", "Alice", "--seeds"],
        ["multi", "toe", "Alice", "--parallel"],
        ["multi", "toe", "Alice", "-p"],
    ],
)
def test_multi_missing_option_value_rejected(parser, argv):
    # The reorder scan must bail out instead of consuming an account as
    # the missing value, so argparse reports the error (exit 2) and no
    # namespace is returned.
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


def _synthetic_multi_parser(nargs):
    """Minimal multi/toe tree whose leaf ``--opt`` has the given nargs."""
    top = argparse.ArgumentParser(prog="hw-genie")
    subs = top.add_subparsers(dest="command")
    multi = subs.add_parser("multi")
    modes = multi.add_subparsers(dest="mode")
    leaf = modes.add_parser("toe")
    if nargs == 0:
        leaf.add_argument("--opt", action="store_true")
    else:
        leaf.add_argument("--opt", nargs=nargs, default=None)
    leaf.add_argument("--flag", action="store_true")
    leaf.add_argument("accounts", nargs="*", default=argparse.SUPPRESS)
    return top


@pytest.mark.parametrize(
    "nargs,argv,expected",
    [
        # "?" consumes one plain value, but never an option-like token.
        ("?", ["multi", "toe", "Alice", "--opt", "val", "Bob"],
         ["multi", "toe", "--opt", "val", "Alice", "Bob"]),
        ("?", ["multi", "toe", "Alice", "--opt", "--flag", "Bob"],
         ["multi", "toe", "--opt", "--flag", "Alice", "Bob"]),
        ("?", ["multi", "toe", "Alice", "--opt"],
         ["multi", "toe", "--opt", "Alice"]),
        # "*" consumes plain values up to the next option-like token.
        ("*", ["multi", "toe", "Alice", "--opt", "v1", "v2", "--flag", "Bob"],
         ["multi", "toe", "--opt", "v1", "v2", "--flag", "Alice", "Bob"]),
        ("*", ["multi", "toe", "Alice", "--opt", "--flag"],
         ["multi", "toe", "--opt", "--flag", "Alice"]),
        ("*", ["multi", "toe", "Alice", "--opt"],
         ["multi", "toe", "--opt", "Alice"]),
        # "+" behaves like "*" once at least one value is present.
        ("+", ["multi", "toe", "Alice", "--opt", "v1", "v2", "--flag", "Bob"],
         ["multi", "toe", "--opt", "v1", "v2", "--flag", "Alice", "Bob"]),
        # Fixed nargs=2: satisfied values reorder, shortfalls bail out.
        (2, ["multi", "toe", "Alice", "--opt", "v1", "v2", "Bob"],
         ["multi", "toe", "--opt", "v1", "v2", "Alice", "Bob"]),
        (2, ["multi", "toe", "Alice", "--opt", "only"],
         ["multi", "toe", "Alice", "--opt", "only"]),
        # store_true (nargs=0) never consumes a value.
        (0, ["multi", "toe", "Alice", "--opt", "Bob"],
         ["multi", "toe", "--opt", "Alice", "Bob"]),
    ],
)
def test_reorder_synthetic_nargs_boundaries(nargs, argv, expected):
    synthetic = _synthetic_multi_parser(nargs)
    assert _reorder_multi_accounts(list(argv), synthetic) == expected


@pytest.mark.parametrize("nargs", ["+", 2, None])
@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "toe", "Alice", "--opt"],
        ["multi", "toe", "Alice", "--opt", "--flag", "Bob"],
    ],
)
def test_reorder_synthetic_missing_values_bail_out(nargs, argv):
    # No plain value before an option-like token or the end: argv is
    # returned unchanged so argparse reports the missing value.
    synthetic = _synthetic_multi_parser(nargs)
    assert _reorder_multi_accounts(list(argv), synthetic) == argv


@pytest.mark.parametrize(
    "argv",
    [
        ["raid", "--debug", "hero", "101"],
        ["consumable", "--debug", "run"],
        ["asgard-raid", "--debug", "run"],
        ["asgard-raid", "team", "--debug", "list"],
        ["arena", "--debug", "status"],
        ["arena", "team", "--debug", "list"],
        ["battle", "--debug", "import"],
        ["challenge", "--debug", "list"],
        ["toe", "--debug", "status"],
        ["gift", "--debug", "status"],
        ["log", "--debug", "ls"],
        ["log", "--debug", "show", "3"],
        ["multi", "--debug", "daily"],
    ],
)
def test_debug_accepted_at_intermediate_level(parser, argv):
    assert _parse(parser, argv).debug is True


# --- existing documented / scripted forms still parse ---


@pytest.mark.parametrize(
    "argv",
    [
        ["multi", "daily", "Alice"],
        ["multi", "full", "Alice", "Bob"],
        ["multi", "toe", "--engine", "live", "--parallel", "4"],
        ["multi", "battle", "--parallel", "2", "--prune", "--keep-days", "90"],
        ["multi", "challenge", "--dry-run"],
        ["multi", "challenge", "--yes"],
        ["multi", "challenge", "--user-id", "12345678", "--yes"],
        ["arena", "find-enemies", "-a", "Alice"],
        ["consumable", "run", "--dry-run", "-a", "Alice"],
        ["power-tournament", "--dry-run", "-a", "Alice"],
        ["auth", "--list", "--debug"],
    ],
)
def test_existing_forms_parse(parser, argv):
    _parse(parser, argv)


# --- help output ---


def test_top_and_intermediate_usage_is_short(parser, capsys):
    _help(parser, ["-h"])
    assert capsys.readouterr().out.splitlines()[0] == "usage: hw-genie [-h] <command> [options]"
    _help(parser, ["arena", "-h"])
    assert capsys.readouterr().out.splitlines()[0] == "usage: hw-genie arena [-h] <subcommand>"
    _help(parser, ["multi", "-h"])
    assert capsys.readouterr().out.splitlines()[0] == "usage: hw-genie multi [-h] <mode> [options]"


def test_top_level_commands_cover_help_sections_exactly_once(parser):
    from hw_genie.main import _TOP_LEVEL_COMMAND_SECTIONS

    flat = [name for _, names in _TOP_LEVEL_COMMAND_SECTIONS for name in names]
    assert len(flat) == len(set(flat))
    assert list(_subparser_choices(parser)) == flat


def test_top_level_help_texts_are_short_single_lines(parser):
    from hw_genie.main import _TOP_LEVEL_COMMAND_SECTIONS

    subparsers_action = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    helps = {action.dest: action.help for action in subparsers_action._choices_actions}
    for _, names in _TOP_LEVEL_COMMAND_SECTIONS:
        for name in names:
            text = helps[name]
            assert isinstance(text, str)
            assert text == text.strip()
            assert "\n" not in text
            assert len(text) <= 60


def test_top_level_help_shows_sections_in_order(parser, capsys):
    from hw_genie.main import _TOP_LEVEL_COMMAND_SECTIONS

    _help(parser, ["-h"])
    out = capsys.readouterr().out
    headings = [f"\n  {title}:\n" for title, _ in _TOP_LEVEL_COMMAND_SECTIONS]
    indices = [out.index(heading) for heading in headings]
    assert indices == sorted(indices)
    for index, (title, names) in enumerate(_TOP_LEVEL_COMMAND_SECTIONS):
        start = indices[index]
        end = indices[index + 1] if index + 1 < len(indices) else out.index("\noptions:")
        section = out[start:end]
        positions = [section.index(f"\n    {name} ") for name in names]
        assert positions == sorted(positions), title


@pytest.mark.parametrize(
    "sections, expected",
    [
        ((("S1", ("a", "a")), ("S2", ("b",))), "duplicate=['a']"),
        ((("S", ("a",)), ("S", ("b",))), "duplicate_titles=['S']"),
        ((("S", ("a",)), (" S ", ("b",))), "duplicate_titles=['S']"),
        ((("Empty", ()), ("S", ("a", "b"))), "empty_titles=['Empty']"),
        ((("  ", ("a", "b")),), "blank_titles=['  ']"),
        ((("S", ("a",)),), "missing=['b']"),
        ((("S", ("a", "b", "c")),), "unknown=['c']"),
    ],
)
def test_group_subcommands_rejects_incomplete_sections(monkeypatch, sections, expected):
    import hw_genie.main as main_mod

    toy = argparse.ArgumentParser()
    subparsers = toy.add_subparsers()
    for name in ("a", "b"):
        subparsers.add_parser(name, help=name)
    monkeypatch.setattr(main_mod, "_TOP_LEVEL_COMMAND_SECTIONS", sections)
    with pytest.raises(ValueError, match=re.escape(expected)):
        main_mod._group_subcommands(subparsers)


def test_group_subcommands_strips_heading_titles(monkeypatch):
    import hw_genie.main as main_mod

    toy = argparse.ArgumentParser(formatter_class=main_mod._ClampedHelpFormatter)
    subparsers = toy.add_subparsers()
    subparsers.add_parser("a", help="A")
    monkeypatch.setattr(main_mod, "_TOP_LEVEL_COMMAND_SECTIONS", ((" S ", ("a",)),))
    main_mod._group_subcommands(subparsers)
    assert "  S:" in toy.format_help().splitlines()


@pytest.mark.parametrize("help_text", [None, "", "  ", argparse.SUPPRESS])
def test_group_subcommands_rejects_missing_help(monkeypatch, help_text):
    import hw_genie.main as main_mod

    toy = argparse.ArgumentParser()
    subparsers = toy.add_subparsers()
    subparsers.add_parser("a", help=help_text)
    monkeypatch.setattr(main_mod, "_TOP_LEVEL_COMMAND_SECTIONS", (("S", ("a",)),))
    with pytest.raises(ValueError, match=r"without help text: \['a'\]"):
        main_mod._group_subcommands(subparsers)


def test_multi_help_lists_all_modes(parser, capsys):
    _help(parser, ["multi", "-h"])
    out = capsys.readouterr().out
    for mode in MULTI_MODES:
        assert mode in out


def test_multi_toe_help_has_no_other_mode_options(parser, capsys):
    _help(parser, ["multi", "toe", "-h"])
    out = capsys.readouterr().out
    assert "--engine" in out
    assert "--parallel" in out
    for unrelated in ("--pick", "--gold", "--no-gold", "--prune", "--iterations", "--max-power"):
        assert unrelated not in out
    assert "hybrid" in out  # the multi toe default is documented in the description


def test_leaf_help_shows_description_examples_and_common_last(parser, capsys):
    _help(parser, ["arena", "plan", "-h"])
    out = capsys.readouterr().out
    assert "Recommend attacker lineups" in out
    assert "examples:" in out
    assert "hw-genie arena plan --rank 12 -a Alice" in out
    assert out.index("\noutput:") < out.index("\ncommon options:")
    assert "--account" in out[out.index("\ncommon options:"):]

    _help(parser, ["toe", "run", "-h"])
    out = capsys.readouterr().out
    assert "Drive one Titan Arena (ToE) tier" in out
    assert "hw-genie toe run -a Alice" in out
    assert out.index("\noutput:") < out.index("\ncommon options:")

    _help(parser, ["gift", "up", "-h"])
    out = capsys.readouterr().out
    assert "\nexecution control:" in out
    assert out.index("\nexecution control:") < out.index("\ncommon options:")


def test_every_parser_has_a_description(parser):
    assert parser.description
    subs = list(_walk(parser))
    assert len(subs) >= 70
    for sub in subs:
        assert sub.description, sub.prog


@pytest.mark.parametrize("columns,width", [("200", 100), ("40", 60), ("80", 80)])
def test_help_width_is_clamped(monkeypatch, columns, width):
    monkeypatch.setenv("COLUMNS", columns)
    fresh = _build_parser()
    assert fresh._get_formatter()._width == width


def test_help_lines_respect_clamped_width_at_200_columns(monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    fresh = _build_parser()
    plan = _subparser_choices(_subparser_choices(fresh)["arena"])["plan"]
    assert max(len(line) for line in plan.format_help().splitlines()) <= 100
    assert max(len(line) for line in fresh.format_help().splitlines()) <= 100


def _strip_trailing_comment(line):
    """Remove a trailing `` #...`` comment outside quotes."""
    in_single = False
    in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and i > 0
            and line[i - 1] in " \t"
        ):
            return line[:i].rstrip()
    return line


def test_epilog_examples_parse(parser):
    import shlex

    examples = []
    for sub in _walk(parser):
        epilog = getattr(sub, "epilog", None)
        if not epilog:
            continue
        for line in epilog.splitlines():
            stripped = line.strip()
            if not stripped.startswith("hw-genie"):
                continue
            tokens = shlex.split(_strip_trailing_comment(stripped))
            assert tokens and tokens[0] == "hw-genie"
            examples.append((sub.prog, tokens[1:]))
    assert len(examples) == 114
    failures = []
    for prog, argv in examples:
        try:
            parser.parse_args(argv)
        except SystemExit as exc:
            failures.append((prog, argv, exc.code))
    assert failures == []


# --- --version / help subcommand / top-level common options ---


def test_version_action(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--version"])
    assert exc.value.code == 0
    parts = capsys.readouterr().out.strip().split()
    assert parts[0] == "hw-genie"
    assert len(parts) == 2
    assert parts[1]


def test_cli_version_fallback(monkeypatch):
    import importlib.metadata

    def _raise(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _raise)
    assert _cli_version() == "hw-genie unknown"


def test_help_subcommand(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["help"])
    assert exc.value.code == 0
    assert "completion" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["help", "arena", "plan"])
    assert exc.value.code == 0
    assert "Recommend attacker lineups" in capsys.readouterr().out


def test_help_subcommand_invalid_path_exits_2(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["help", "arena", "bogus"])
    assert exc.value.code == 2


def test_multi_account_named_help_is_not_a_help_subcommand(parser):
    args = _parse(parser, ["multi", "daily", "help"])
    assert args.mode == "daily"
    assert args.accounts == ["help"]


def test_top_level_common_options(parser):
    assert _parse(parser, ["-a", "Alice", "daily"]).account == "Alice"
    assert _parse(parser, ["--debug", "arena", "status"]).debug is True
    assert _parse(parser, ["--quiet", "arena", "status"]).quiet is True
    assert _parse(parser, ["arena", "status", "--quiet"]).quiet is True
    # Leaf occurrence wins over the top-level occurrence.
    args = _parse(parser, ["-a", "Alice", "arena", "status", "-a", "Bob"])
    assert args.account == "Bob"
    args = _parse(parser, ["--debug", "auth-server"])
    assert args.debug is True


@pytest.mark.parametrize(
    "argv",
    [
        ["-a", "Alice", "multi", "daily"],
        ["-a", "Alice", "log", "ls"],
        ["-a", "Alice", "auth-server"],
        ["-a", "Alice", "sync"],
        ["-a", "Alice", "db-check"],
        ["-a", "Alice", "completion", "bash"],
        ["-a", "Alice", "library", "status"],
    ],
)
def test_top_level_account_rejected_for_account_less_commands(monkeypatch, capsys, argv):
    import hw_genie.main as main_mod

    init_calls = []
    monkeypatch.setattr(
        "hw_genie.core.database.init_db", lambda **kwargs: init_calls.append(kwargs)
    )
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert init_calls == []
    assert "--account is not supported" in capsys.readouterr().err


# --- error display: deepest usage and did-you-mean ---


def test_error_shows_deepest_usage(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["toe", "run", "--bogus"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: hw-genie toe run")
    assert "error:" in err


def test_error_did_you_mean_invalid_choice(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["arena", "statsu"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "invalid choice: 'statsu'" in err
    assert "Did you mean 'status'?" in err


@pytest.mark.parametrize(
    "message",
    [
        "argument sub: invalid choice: 'statsu' (choose from status, cancel)",
        "argument sub: invalid choice: 'statsu' (choose from 'status', 'cancel')",
        "argument sub: invalid choice: 'statsu' (choose from status)",
        "argument sub: invalid choice: 'statsu' (choose from 'status')",
    ],
)
def test_did_you_mean_invalid_choice_choose_from_spellings(message):
    assert _did_you_mean(message, None) == "'status'"


def test_error_did_you_mean_unknown_long_option(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["toe", "run", "--eng", "hybrid"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "unrecognized arguments: --eng" in err
    assert "Did you mean '--engine'?" in err


def test_error_deepest_parser_with_account_named_like_subcommand(parser, capsys):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["arena", "-a", "status", "status", "--bogus"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: hw-genie arena status")


# --- completion generation ---


def test_completion_scripts_contain_commands_and_options(parser):
    from hw_genie.main import _generate_bash_completion, _generate_zsh_completion

    bash = _generate_bash_completion(parser)
    for needle in ("arena", "multi", "--account", "-a", "auth --list-names", "complete -F _hwgenie"):
        assert needle in bash
    zsh = _generate_zsh_completion(parser)
    for needle in ("arena", "multi", "--account", "auth --list-names", "#compdef hw-genie"):
        assert needle in zsh


def test_completion_bash_syntax(parser, tmp_path):
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    from hw_genie.main import _generate_bash_completion

    script = tmp_path / "hwgenie.bash"
    script.write_text(_generate_bash_completion(parser))
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_completion_zsh_syntax(parser, tmp_path):
    import shutil
    import subprocess

    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh not available")
    from hw_genie.main import _generate_zsh_completion

    script = tmp_path / "hwgenie.zsh"
    script.write_text(_generate_zsh_completion(parser))
    result = subprocess.run([zsh, "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_completion_command_parse_and_output(parser, capsys):
    args = _parse(parser, ["completion", "bash"])
    assert args.completion_shell == "bash"
    args.func(args)
    out = capsys.readouterr().out
    assert out.startswith("# hw-genie bash completion")

    args = _parse(parser, ["completion", "zsh"])
    assert args.completion_shell == "zsh"
    args.func(args)
    assert capsys.readouterr().out.startswith("#compdef hw-genie")


# --- --quiet: logging priority and runner suppression ---


def test_setup_logging_debug_takes_precedence_over_quiet():
    import logging

    from hw_genie.main import setup_logging

    previous = logging.getLogger().level
    try:
        setup_logging(debug=True, quiet=True)
        assert logging.getLogger().level == logging.DEBUG
        setup_logging(debug=False, quiet=True)
        assert logging.getLogger().level == logging.WARNING
        setup_logging(debug=False, quiet=False)
        assert logging.getLogger().level == logging.INFO
    finally:
        logging.getLogger().setLevel(previous)


def test_runner_quiet_suppresses_progress_dashboard(capsys):
    from hw_genie.runner import ToeProgressDashboard, set_quiet

    try:
        set_quiet(True)
        ToeProgressDashboard().update("Alice", "working", force=True)
        assert capsys.readouterr().out == ""
        set_quiet(False)
        ToeProgressDashboard().update("Alice", "working", force=True)
        assert "working" in capsys.readouterr().out
    finally:
        set_quiet(False)


# --- --json parser surface ---


@pytest.mark.parametrize(
    "argv,attr",
    [
        (["auth", "--list", "--json"], "json"),
        (["log", "ls", "--json"], "json"),
        (["log", "show", "3", "--json"], "json"),
        (["db-check", "--json"], "json"),
        (["arena", "status", "--json"], "json"),
        (["quests", "--json"], "json"),
        (["chat", "--json"], "json"),
        (["power-tournament", "--json"], "json"),
        (["gift", "status", "--json"], "raw"),
        (["web-gift", "status", "--json"], "raw"),
        (["web-gift", "result", "--json"], "raw"),
        (["skill", "status", "--json"], "raw"),
        (["inventory", "--json"], "raw"),
        (["arena", "top", "--json"], "raw"),
    ],
)
def test_json_options_parse(parser, argv, attr):
    assert getattr(_parse(parser, argv), attr) is True


def test_web_gift_sync_has_no_json_option(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["web-gift", "sync", "--json"])
    assert exc.value.code == 2


def test_multi_has_no_json_option(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["multi", "daily", "--json"])
    assert exc.value.code == 2


# --- --json handler output is pure JSON ---


def test_auth_list_json_handler(monkeypatch, capsys):
    import json as _json
    from types import SimpleNamespace

    import hw_genie.main as main_mod
    from hw_genie.core.session_manager import SessionManager

    monkeypatch.setattr(SessionManager, "list_accounts", classmethod(lambda cls: ["Alice"]))
    monkeypatch.setattr(
        SessionManager,
        "load",
        classmethod(
            lambda cls, alias: {
                "player": {
                    "name": "Alice",
                    "arena_rank": 12,
                    "grand_rank": 34,
                    "gold": 1000,
                    "gems": 50,
                    "level": 130,
                    "energy": 100,
                },
                "memo": "hi",
                "last_updated": "2026-01-01T00:00:00+00:00",
                "last_item_raid_mission_id": 101,
            }
        ),
    )
    args = SimpleNamespace(
        list=True, list_names=False, fresh=False, json=True, account=None
    )
    main_mod.cmd_auth(args)
    rows = _json.loads(capsys.readouterr().out)
    assert rows[0]["name"] == "Alice"
    assert rows[0]["memo"] == "hi"
    assert rows[0]["arena"] == "12"


def test_log_json_handlers(monkeypatch, capsys):
    import json as _json
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import hw_genie.main as main_mod

    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = SimpleNamespace(
        id=7,
        started_at=ts,
        finished_at=ts,
        mode="daily",
        status="failed",
        accounts=[{"account": "Alice", "ok": False, "error": "boom"}],
        exit_code=1,
        hostname="host",
        log_file=None,
        error_summary="1 account(s) failed: Alice (boom)",
        log_text="output",
    )
    monkeypatch.setattr("hw_genie.core.run_log.list_run_logs", lambda limit=10: [row])
    main_mod.cmd_log_ls(SimpleNamespace(limit=10, json=True))
    listed = _json.loads(capsys.readouterr().out)
    assert listed == [
        {
            "id": 7,
            "started_at": "2026-01-01T00:00:00+00:00",
            "mode": "daily",
            "status": "failed",
            "ok": 0,
            "total": 1,
            "exit_code": 1,
            "hostname": "host",
        }
    ]

    monkeypatch.setattr("hw_genie.core.run_log.get_run_log", lambda run_id: row)
    main_mod.cmd_log_show(SimpleNamespace(run_id=7, json=True))
    shown = _json.loads(capsys.readouterr().out)
    assert shown["id"] == 7
    assert shown["log_text"] == "output"
    assert shown["accounts"][0]["account"] == "Alice"


def test_arena_status_json_handler(monkeypatch, capsys):
    import json as _json
    from types import SimpleNamespace

    import hw_genie.main as main_mod
    from hw_genie.commands.arena import ArenaStatus, ArenaTeam

    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: object())
    monkeypatch.setattr(main_mod, "resolve_account", lambda account=None: "Alice")
    status = ArenaStatus(
        place=12,
        grand_place=34,
        user_id=123,
        name="Alice",
        attempts=5,
        cooldown=0,
        saved_team=ArenaTeam(heroes=[1, 2, 3, 4, 5]),
        defense_team=None,
    )
    monkeypatch.setattr("hw_genie.commands.arena.fetch_arena_status", lambda client: status)
    main_mod.cmd_arena_status(SimpleNamespace(account="Alice", json=True))
    data = _json.loads(capsys.readouterr().out)
    assert data["place"] == 12
    assert data["saved_team"]["heroes"] == [1, 2, 3, 4, 5]


def test_power_tournament_json_handler(monkeypatch, capsys):
    import json as _json
    from types import SimpleNamespace

    import hw_genie.main as main_mod
    from hw_genie.commands.power_tournament import (
        PowerTournamentResult,
        TournamentClaimResult,
        TournamentRankEntry,
    )
    from hw_genie.core.client import ResponseStatus

    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: object())
    monkeypatch.setattr(main_mod, "resolve_account", lambda account=None: "Alice")
    result = PowerTournamentResult(
        account="Alice",
        dry_run=True,
        ranking=[TournamentRankEntry(place=1, user_id="123", name="Alice", points=100)],
        claims=[TournamentClaimResult(reward_id=1, status=ResponseStatus.SUCCESS)],
    )
    monkeypatch.setattr(
        "hw_genie.commands.power_tournament.run_power_tournament", lambda *a, **k: result
    )
    main_mod.cmd_power_tournament(
        SimpleNamespace(account="Alice", top=3, dry_run=True, json=True)
    )
    data = _json.loads(capsys.readouterr().out)
    assert data["account"] == "Alice"
    assert data["ranking"][0]["points"] == 100
    assert data["claims"][0]["status"] == "success"


def test_main_sets_runner_quiet_flag_before_dispatch(monkeypatch):
    import hw_genie.main as main_mod
    from hw_genie import runner

    seen = []
    monkeypatch.setattr(
        main_mod, "cmd_daily", lambda args: seen.append(runner.is_quiet())
    )
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    try:
        main(["daily", "--quiet"])
        main(["daily", "--debug", "--quiet"])
        main(["daily"])
    finally:
        runner.set_quiet(False)
    assert seen == [True, False, False]


def test_completion_skips_db_init(monkeypatch, capsys):
    import hw_genie.main as main_mod

    init_calls = []
    monkeypatch.setattr(
        "hw_genie.core.database.init_db", lambda **kwargs: init_calls.append(kwargs)
    )
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    main(["completion", "bash"])
    assert init_calls == []
    assert capsys.readouterr().out.startswith("# hw-genie bash completion")


def test_parse_known_args_error_uses_latest_argv(parser, capsys):
    parser.parse_args(["arena", "status"])
    with pytest.raises(SystemExit) as exc:
        parser.parse_known_args(["toe", "bogus"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: hw-genie toe")
    assert "arena status" not in err


def test_quests_raw_json_mutually_exclusive(parser):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["quests", "--raw", "--json"])
    assert exc.value.code == 2


def test_strip_multi_accounts_with_top_level_options():
    assert _strip_multi_accounts(
        ["--parallel", "2", "multi", "daily", "Alice"], "daily"
    ) == ["--parallel", "2", "multi", "daily"]
    assert _strip_multi_accounts(
        ["-a", "daily", "multi", "daily", "Bob"], "daily"
    ) == ["-a", "daily", "multi", "daily"]
    assert _strip_multi_accounts(
        ["--debug", "multi", "toe", "Alice", "--engine", "live", "Bob"], "toe"
    ) == ["--debug", "multi", "toe", "--engine", "live"]


def test_bash_completion_multi_context_behavior(parser, tmp_path):
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    try:
        probe = subprocess.run(
            [bash, "-c", "type complete >/dev/null 2>&1 && type compgen >/dev/null 2>&1"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("bash programmable completion probe timed out")
    if probe.returncode != 0:
        pytest.skip("bash programmable completion is not available")
    from hw_genie.main import _generate_bash_completion

    script = tmp_path / "hwgenie.bash"
    script.write_text(_generate_bash_completion(parser))

    def complete(words):
        lines = [
            "hw-genie() { printf '%s\\n' Alice Bob; }",
            f"source {script}",
            f"COMP_WORDS=({' '.join(words)})",
            f"COMP_CWORD={len(words) - 1}",
            f"COMP_LINE=\"{' '.join(words)}\"",
            "_hwgenie",
            "printf '%s\\n' \"${COMPREPLY[@]}\"",
        ]
        result = subprocess.run([bash, "-c", "\n".join(lines)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    assert "--parallel" in complete(["hw-genie", "multi", "daily", "--par"])
    assert "--engine" in complete(["hw-genie", "multi", "toe", "--eng"])
    assert "Alice" in complete(["hw-genie", "multi", "daily", "Al"])


def test_multi_intermixed_with_top_level_and_body_prefix_options(parser):
    args = _parse(parser, ["--debug", "multi", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"
    assert args.debug is True

    args = _parse(parser, ["multi", "--quiet", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.quiet is True

    args = _parse(parser, ["--quiet", "multi", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.quiet is True

    args = _parse(parser, ["multi", "--parallel", "2", "daily", "Alice", "--iterations", "3", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.parallel == 2
    assert args.iterations == 3

    # An account value that matches a mode name is consumed as the value.
    args = _parse(parser, ["-a", "daily", "multi", "daily", "Bob"])
    assert args.account == "daily"
    assert args.accounts == ["Bob"]


def test_zsh_completion_lazy_accounts_and_hierarchy(parser):
    from hw_genie.main import _generate_zsh_completion

    zsh = _generate_zsh_completion(parser)
    assert "_all_options" not in zsh
    # Account fetching happens only inside the conditional branches.
    assert zsh.count("hw-genie auth --list-names") == 2
    assert zsh.index("_accounts=(") > zsh.index("words[CURRENT-1]")
    # Options are offered per command path.
    arena_plan_line = zsh.split('"arena plan")')[1].splitlines()[0]
    assert "--rank" in arena_plan_line


def test_multi_rerun_line_dash_separator_for_dash_accounts():
    assert (
        _multi_rerun_line(["multi", "daily", "Alice", "--", "-Bob"], "daily", ["-Bob"])
        == "hw-genie multi daily -- -Bob"
    )
    assert (
        _multi_rerun_line(["multi", "daily", "Alice"], "daily", ["Bob"])
        == "hw-genie multi daily Bob"
    )


def test_log_ls_json_tolerates_malformed_accounts(monkeypatch, capsys):
    import json as _json
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import hw_genie.main as main_mod

    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _row(row_id, accounts):
        return SimpleNamespace(
            id=row_id,
            started_at=ts,
            mode="daily",
            status="ok",
            accounts=accounts,
            exit_code=0,
            hostname="host",
        )

    monkeypatch.setattr(
        "hw_genie.core.run_log.list_run_logs",
        lambda limit=10: [_row(1, None), _row(2, [None, {"ok": True}, "x"])],
    )
    main_mod.cmd_log_ls(SimpleNamespace(limit=10, json=True))
    listed = _json.loads(capsys.readouterr().out)
    assert listed[0]["ok"] == 0
    assert listed[0]["total"] == 0
    assert listed[1]["ok"] == 1
    assert listed[1]["total"] == 3

    # The plain display path tolerates the same malformed accounts.
    main_mod.cmd_log_ls(SimpleNamespace(limit=10, json=False))
    out = capsys.readouterr().out
    assert "1/3 ok" in out


def test_multi_intermixed_with_double_dash_prefixes(parser):
    args = _parse(parser, ["--", "multi", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"

    args = _parse(parser, ["multi", "--", "toe", "Alice", "--engine", "live", "Bob"])
    assert args.accounts == ["Alice", "Bob"]
    assert args.engine == "live"


def test_multi_rerun_line_with_double_dash_prefixes():
    assert (
        _multi_rerun_line(["--", "multi", "daily", "Alice"], "daily", ["Bob"])
        == "hw-genie -- multi daily Bob"
    )
    assert (
        _multi_rerun_line(["multi", "--", "daily", "Alice"], "daily", ["Bob"])
        == "hw-genie multi -- daily Bob"
    )


def test_zsh_completion_skips_option_values_for_path(parser, tmp_path):
    import shutil
    import subprocess

    from hw_genie.main import _generate_zsh_completion

    generated = _generate_zsh_completion(parser)
    assert "_value_opts" in generated
    assert "for (( _i=2; _i<CURRENT; _i++ ))" in generated

    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh not available")
    script = tmp_path / "hwgenie.zsh"
    body = "\n".join(
        line for line in generated.splitlines() if line.strip() != '_hwgenie "$@"'
    )
    script.write_text(body)
    result = subprocess.run(
        [
            zsh,
            "-c",
            "\n".join(
                [
                    f"source {script}",
                    "compadd() { printf '%s\\n' \"$@\"; }",
                    'words=(hw-genie -a Alice arena "")',
                    "CURRENT=5",
                    "_hwgenie",
                ]
            ),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "status" in result.stdout.splitlines()


@pytest.mark.parametrize(
    "argv",
    [
        ["invasion", "--battle-delay", "-1"],
        ["invasion", "--battle-delay", "nan"],
        ["invasion", "--battle-delay", "inf"],
        ["invasion", "--battle-delay", "abc"],
        ["multi", "invasion", "--battle-delay", "-1"],
        ["multi", "invasion", "--battle-delay", "nan"],
        ["multi", "invasion", "--battle-delay", "inf"],
        ["multi", "invasion", "--battle-delay", "abc"],
    ],
)
def test_invasion_battle_delay_rejects_invalid_values(parser, argv):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2


def test_multi_invasion_max_wins_requires_farm(parser, capsys):
    from hw_genie import main

    args = parser.parse_args(["multi", "invasion", "Alice", "--max-wins", "5"])
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(args)
    assert exc.value.code == 2
    assert "--max-wins requires --farm" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["-1", "nan", "inf"])
def test_invasion_battle_delay_error_mentions_finite_non_negative(
    parser, value, capsys
):
    with pytest.raises(SystemExit):
        parser.parse_args(["invasion", "--battle-delay", value])
    assert "finite non-negative" in capsys.readouterr().err


def test_single_invasion_defaults_and_option_values(parser):
    single = _parse(parser, ["invasion"])
    assert single.dry_run is False
    assert single.chapter_id is None
    assert single.stop_before_last is False
    assert single.surrender_before_last is False
    assert single.farm is False
    assert single.max_wins is None
    assert single.battle_delay is None
    assert single.engine == "hybrid"
    assert single.auth_server_url == DEFAULT_AUTH_SERVER_URL

    opts = _parse(
        parser,
        [
            "invasion",
            "--chapter-id",
            "3121000024",
            "--stop-before-last",
            "--surrender-before-last",
            "--engine",
            "playwright",
            "--auth-server-url",
            "http://127.0.0.1:9999",
        ],
    )
    assert opts.chapter_id == 3121000024
    assert opts.stop_before_last is True
    assert opts.surrender_before_last is True
    assert opts.engine == "playwright"
    assert opts.auth_server_url == "http://127.0.0.1:9999"


def _patch_main_for_library(monkeypatch):
    import hw_genie.main as main_mod

    init_calls = []
    monkeypatch.setattr(main_mod, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.init_db",
        lambda **kwargs: init_calls.append(kwargs),
    )
    monkeypatch.setattr("hw_genie.core.database.ensure_env_loaded", lambda: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    return init_calls


def test_library_cli_status_uninitialized_json(monkeypatch, capsys):
    from hw_genie.core import library

    init_calls = _patch_main_for_library(monkeypatch)
    main(["library", "status", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"initialized": False, "cache": str(library.cache_path())}
    assert init_calls == []


def test_library_cli_sync_and_status_json(monkeypatch, capsys, tmp_path):
    from hw_genie.core import library

    init_calls = _patch_main_for_library(monkeypatch)
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "ja.json"
    lib_path.write_text(
        json.dumps(
            {
                "hero": {"17": {"id": 17}},
                "inventoryItem": {"consumable": {"17": {"id": 17}}},
            }
        ),
        encoding="utf-8",
    )
    locale_path.write_text(
        json.dumps(
            {
                "LIB_HERO_NAME_17": "Mojo",
                "LIB_CONSUMABLE_NAME_17": "Bottled Energy",
            }
        ),
        encoding="utf-8",
    )

    main(
        [
            "library",
            "sync",
            "--lib-file",
            str(lib_path),
            "--locale-file",
            str(locale_path),
            "--locale",
            "ja",
            "--json",
        ]
    )
    synced = json.loads(capsys.readouterr().out)
    assert synced["initialized"] is True
    assert synced["locale"] == "ja"
    assert synced["counts"] == {"consumable": 1, "hero": 1, "heroMaster": 1}
    assert synced["total"] == 2
    assert synced["cache"] == str(library.cache_path())
    assert synced["source"]["lib_file"] == str(lib_path.resolve())

    main(["library", "status", "--json"])
    status = json.loads(capsys.readouterr().out)
    assert status["initialized"] is True
    assert status["locale"] == "ja"
    assert status["counts"] == {"consumable": 1, "hero": 1, "heroMaster": 1}
    assert status["total"] == 2
    assert status["cache"] == str(library.cache_path())
    assert init_calls == []


def test_library_cli_sync_rejects_incomplete_source(monkeypatch, capsys):
    init_calls = _patch_main_for_library(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        main(["library", "sync", "--lib-index-url", "https://example.test/lib"])
    assert exc.value.code == 1
    assert "must be specified together" in capsys.readouterr().err
    assert init_calls == []

def test_library_cli_status_uninitialized_text(monkeypatch, capsys):
    init_calls = _patch_main_for_library(monkeypatch)
    main(["library", "status"])
    out = capsys.readouterr().out
    assert "Library cache is not initialized." in out
    assert "library sync --help" in out
    assert init_calls == []


def test_library_cli_sync_and_status_text(monkeypatch, capsys, tmp_path):
    from hw_genie.core import library

    init_calls = _patch_main_for_library(monkeypatch)
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "ja.json"
    lib_path.write_text(
        json.dumps(
            {
                "hero": {"17": {"id": 17}},
                "inventoryItem": {"consumable": {"17": {"id": 17}}},
            }
        ),
        encoding="utf-8",
    )
    locale_path.write_text(
        json.dumps(
            {
                "LIB_HERO_NAME_17": "Mojo",
                "LIB_CONSUMABLE_NAME_17": "Bottled Energy",
            }
        ),
        encoding="utf-8",
    )

    main(
        [
            "library",
            "sync",
            "--lib-file",
            str(lib_path),
            "--locale-file",
            str(locale_path),
            "--locale",
            "ja",
        ]
    )
    sync_out = capsys.readouterr().out
    assert "Library ready (locale=ja, 2 names)" in sync_out
    assert "names : consumable: 1 | hero: 1 | heroMaster: 1" in sync_out
    assert f"cache : {library.cache_path()}" in sync_out
    assert f"lib_file: {lib_path.resolve()}" in sync_out

    main(["library", "status"])
    status_out = capsys.readouterr().out
    assert "Library ready (locale=ja, 2 names)" in status_out
    assert "names : consumable: 1 | hero: 1 | heroMaster: 1" in status_out
    assert init_calls == []


def test_library_cli_summary_deduplicates_only_subset_categories(monkeypatch, capsys, tmp_path):
    _patch_main_for_library(monkeypatch)
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "ja.json"
    lib_path.write_text(
        json.dumps(
            {
                "hero": {"17": {"id": 17}},
                "pet": {"17": {"id": 17}},
                "inventoryItem": {"consumable": {"17": {"id": 17}}},
            }
        ),
        encoding="utf-8",
    )
    locale_path.write_text(
        json.dumps(
            {
                "LIB_HERO_NAME_17": "Mojo",
                "LIB_CONSUMABLE_NAME_17": "Mojo",
            }
        ),
        encoding="utf-8",
    )

    main(
        [
            "library",
            "sync",
            "--lib-file",
            str(lib_path),
            "--locale-file",
            str(locale_path),
            "--locale",
            "ja",
        ]
    )
    out = capsys.readouterr().out
    assert "Library ready (locale=ja, 2 names)" in out
    assert "names : consumable: 1 | hero: 1 | heroMaster: 1 | pet: 1" in out

    main(["library", "status", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"] == {"consumable": 1, "hero": 1, "heroMaster": 1, "pet": 1}
    assert payload["total"] == 2


def test_library_cli_status_corrupt_cache_falls_back(monkeypatch, capsys):
    from hw_genie.core import library

    init_calls = _patch_main_for_library(monkeypatch)
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")

    main(["library", "status"])

    out = capsys.readouterr().out
    assert "Library cache is not initialized." in out
    assert init_calls == []


def test_web_gift_sync_all_sources_failed_cli_exit_1(monkeypatch, capsys):
    import hw_genie.main as main_mod
    from hw_genie.core.web_gifts import SyncResult

    monkeypatch.setattr(
        "hw_genie.commands.web_gifts.sync_catalog",
        lambda **kwargs: SyncResult(
            source_counts={
                "community": 0,
                "solfors": 0,
                "levvvel": 0,
                "hw_simulator": 0,
            },
            source_failures={
                "community": "down",
                "solfors": "down",
                "levvvel": "down",
                "hw_simulator": "down",
            },
        ),
    )
    monkeypatch.setattr(main_mod, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    with pytest.raises(SystemExit) as exc:
        main_mod.main(["web-gift", "sync", "--dry-run"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "all sources failed" in err
