"""CLI parser tests: option positions, required subcommands, multi modes, help.

These tests only build and parse with ``_build_parser()``; they never touch
the database or the network.
"""

import pytest

from hw_genie.main import (
    _build_parser,
    _normalize_parsed_args,
    _subparser_choices,
    cmd_multi,
    main,
)


@pytest.fixture(scope="module")
def parser():
    return _build_parser()


def _parse(parser, argv):
    args = parser.parse_args(argv)
    _normalize_parsed_args(args)
    return args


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
        ["arena"],
        ["arena", "team"],
        ["battle"],
        ["challenge"],
        ["log"],
        ["asgard-raid"],
        ["asgard-raid", "team"],
        ["multi"],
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
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    main(["arena", "-a", "Alice", "status"])
    assert seen["args"].account == "Alice"
    assert seen["args"].debug is False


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
    "power-tournament",
    "gift-up",
    "gift-reset",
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


def test_multi_mode_defaults(parser):
    assert _parse(parser, ["multi", "daily"]).iterations == 9999
    assert _parse(parser, ["multi", "full"]).iterations == 9999
    toe = _parse(parser, ["multi", "toe"])
    assert toe.engine == "hybrid"
    assert toe.seeds == 10
    assert toe.threshold == 250
    assert toe.progress == "line"
    battle = _parse(parser, ["multi", "battle"])
    assert battle.battle_types == "arena,grand"
    assert battle.battle_limit == 20
    assert battle.keep_days == 90
    assert battle.prune is False
    assert _parse(parser, ["multi", "challenge"]).challenge_wait == 10
    assert _parse(parser, ["multi", "seers-game"]).pick == 2
    assert _parse(parser, ["multi", "arena-watch"]).interval == 60
    assert _parse(parser, ["multi", "asgard-shop"]).gold_buffs is None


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
