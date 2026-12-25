"""Tests for `battle simulate` and the other battle CLI handlers."""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest

from hw_genie.battle.engine import (
    BattleEstimate,
    BridgeError,
    OracleStartupError,
    PersistentPlaywrightBattleEngine,
    config_getter_for,
)
from hw_genie.commands.battle import (
    run_battle_config_getters,
    run_battle_import,
    run_battle_prune,
    run_battle_simulate,
    run_battle_stats,
    validate_battle_limit,
)
from hw_genie.core.battle_log import (
    BattleLogError,
    build_battle_payload,
    compare_result,
    parse_battle_replays,
    query_matchups,
    query_plans,
)
from hw_genie.core.client import HWClient, ResponseStatus
from hw_genie.core.database import (
    BattleComparison,
    BattleRecord,
    get_session_local,
)

from .factories import (
    create_account as _create_account,
    detail as _detail,
    replay as _replay,
)


class FakeClient:
    def __init__(self, detail: dict, *, is_success: bool = True):
        self.detail = detail
        self.is_success = is_success
        self.calls: list[tuple] = []

    def battle_get_by_type(self, battle_type, *, limit=50, offset=0):
        self.calls.append((battle_type, limit, offset))
        return SimpleNamespace(
            is_success=self.is_success,
            detail=self.detail,
            status=ResponseStatus.ERROR if not self.is_success else ResponseStatus.SUCCESS,
            error_name=None if self.is_success else "InvalidSession",
        )

    def get_headers(self) -> dict[str, str]:
        return {"x-auth-token": "test"}

    def sleep(self) -> None:
        pass


class FakeOracle:
    engine_name = "fake-oracle"

    def __init__(self, *, win: bool = True, stars: int = 3):
        self.win = win
        self.stars = stars
        self.calls: list[dict] = []
        self.closed = False

    def calc(self, battle: dict) -> BattleEstimate:
        self.calls.append(battle)
        return BattleEstimate(win=self.win, stars=self.stars, progress=[])

    def close(self) -> None:
        self.closed = True


def test_build_battle_payload_keeps_seed_and_effects():
    replay = _replay(start_time="1793075321")
    pairs = parse_battle_replays(_detail(replay))
    assert len(pairs) == 1

    payload = build_battle_payload(pairs[0][0], "arena")

    assert payload["seed"] == 1234567890
    assert payload["startTime"] == 1793075321
    assert payload["type"] == "arena"
    assert payload["effects"] == replay["effects"]
    assert payload["progress"] == []


def test_simulate_requires_config_getter_for_non_toe():
    client = FakeClient(_detail(_replay()))
    with pytest.raises(BattleLogError):
        run_battle_simulate(
            client,
            "Alice",
            battle_type="arena",
            config_getter="get_titanClanPvp",
            oracle=None,
        )


def test_config_getter_for_battle_types():
    assert config_getter_for("arena") == "get_pvp"
    assert config_getter_for(" Arena ") == "get_pvp"
    assert config_getter_for("grand") == "get_pvp"
    assert config_getter_for("pvp") == "get_pvp"
    assert config_getter_for("clan_domination") == "get_pvp"
    assert config_getter_for("titan_arena") == "get_titanClanPvp"
    assert config_getter_for("toe") == "get_titanClanPvp"
    assert config_getter_for("pvp_manual") == "get_pvpManual"
    assert config_getter_for("challenge") == "get_pvpManual"
    assert config_getter_for("invasion") == "get_invasion"
    assert config_getter_for("invasion_titan") == "get_invasionTitan"
    assert config_getter_for("invasion_boss_2758") == "get_invasionTitan"


@pytest.mark.parametrize("battle_type", [None, "", "unknown"])
def test_config_getter_rejects_unknown_battle_type(battle_type):
    with pytest.raises(ValueError, match="config getter"):
        config_getter_for(battle_type)


@pytest.mark.parametrize(
    "battle_type", ["invasion", "invasion_titan", "invasion_boss_2758"]
)
def test_simulate_rejects_unsupported_auto_config_getter(battle_type):
    with pytest.raises(BattleLogError, match="unsupported config getter"):
        run_battle_simulate(
            FakeClient(_detail(_replay(battle_type=battle_type))),
            "Alice",
            battle_type=battle_type,
            config_getter=None,
            oracle=FakeOracle(),
        )


@pytest.mark.parametrize(
    ("battle_type", "config_getter", "match"),
    [
        ("titan_arena", "get_pvp", "requires get_titanClanPvp"),
        ("arena", "get_bogus", "must be one of"),
        ("invasion", "get_invasionTitan", "must be one of"),
        ("invasion_titan", "get_invasion", "must be one of"),
        ("arena", "get_invasion", "must be one of"),
        ("titan_arena", "get_invasionTitan", "must be one of"),
        ("invasion", "get_invasion", "must be one of"),
    ],
)
def test_simulate_rejects_mismatched_or_unknown_config_getter(
    battle_type, config_getter, match
):
    with pytest.raises(BattleLogError, match=match):
        run_battle_simulate(
            FakeClient(_detail(_replay(battle_type=battle_type))),
            "Alice",
            battle_type=battle_type,
            config_getter=config_getter,
            oracle=FakeOracle(),
        )


def test_simulate_dry_run_writes_nothing():
    _create_account()
    oracle = FakeOracle()
    client = FakeClient(_detail(_replay()))

    comparisons = run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=True, oracle=oracle
    )

    assert len(comparisons) == 1
    assert comparisons[0].matched is True
    assert comparisons[0].mismatch_type == "match"
    assert oracle.calls[0]["seed"] == 1234567890
    # An injected oracle is owned by the caller, so the runner does not close it.
    assert oracle.closed is False

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0
        assert db.query(BattleComparison).count() == 0


def test_simulate_records_sim_row_and_comparison():
    _create_account()
    oracle = FakeOracle(win=True, stars=3)
    client = FakeClient(_detail(_replay()))

    comparisons = run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=False, oracle=oracle
    )

    assert len(comparisons) == 1
    assert comparisons[0].matched is True

    with get_session_local()() as db:
        rows = db.query(BattleRecord).all()
        assert len(rows) == 2
        sources = {row.source for row in rows}
        assert sources == {"api_import", "sim"}
        sim = next(row for row in rows if row.source == "sim")
        assert sim.authoritative is False
        assert sim.engine == "fake-oracle"
        assert sim.win is True
        comparison = db.query(BattleComparison).one()
        assert comparison.mismatch_type == "match"
        assert comparison.delta_stars == 0


def test_simulate_records_mismatch():
    _create_account()
    oracle = FakeOracle(win=False, stars=0)
    client = FakeClient(_detail(_replay(win=True)))

    comparisons = run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=False, oracle=oracle
    )

    assert comparisons[0].matched is False
    assert comparisons[0].mismatch_type == "win_flip"

    with get_session_local()() as db:
        comparison = db.query(BattleComparison).one()
        assert comparison.mismatch_type == "win_flip"
        assert comparison.expected_win is False
        assert comparison.actual_win is True


def test_sim_rows_are_excluded_from_stats_and_plans():
    _create_account()
    client = FakeClient(_detail(_replay()))
    run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=False, oracle=FakeOracle()
    )

    stats = query_matchups(account_alias="Alice")
    assert len(stats) == 1
    assert stats[0].battles == 1

    from hw_genie.core.battle_log import lineup_key_from_ids

    plans = query_plans(
        defender_lineup_key=lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1),
        defender_id="222",
        min_samples=1,
        min_win_rate=0.0,
    )
    assert len(plans) == 1
    assert plans[0].battles == 1


def test_simulate_rerun_updates_single_sim_and_comparison_row():
    _create_account()
    client = FakeClient(_detail(_replay()))

    run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=False, oracle=FakeOracle()
    )
    run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=False, oracle=FakeOracle()
    )

    with get_session_local()() as db:
        sim_rows = db.query(BattleRecord).filter(BattleRecord.source == "sim").all()
        assert len(sim_rows) == 1
        assert db.query(BattleRecord).filter(
            BattleRecord.source == "api_import"
        ).count() == 1
        assert db.query(BattleComparison).count() == 1


class FlakyOracle:
    engine_name = "flaky-oracle"

    def __init__(self) -> None:
        self.calls = 0

    def calc(self, battle: dict) -> BattleEstimate:
        self.calls += 1
        if self.calls == 1:
            raise BridgeError("boom")
        return BattleEstimate(win=True, stars=3, progress=[])


def test_simulate_continues_after_one_oracle_failure(capsys):
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), _replay(battle_id="9002")))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        dry_run=False,
        as_json=True,
        oracle=FlakyOracle(),
        allow_partial=True,
    )

    assert [c.battle_id for c in comparisons] == ["9002"]
    report = json.loads(capsys.readouterr().out)
    assert report["processed"] == 2
    assert report["succeeded"] == 1
    assert report["failed"] == 1
    assert report["failures"] == [{"battle_id": "9001", "error": "boom"}]

    with get_session_local()() as db:
        sim = db.query(BattleRecord).filter(BattleRecord.source == "sim").one()
        assert sim.source_record_id == "9002"
        assert db.query(BattleComparison).count() == 1


def test_simulate_raises_on_partial_failure_by_default():
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), _replay(battle_id="9002")))

    with pytest.raises(BattleLogError, match="--allow-partial"):
        run_battle_simulate(
            client, "Alice", battle_type="arena", oracle=FlakyOracle()
        )


def test_simulate_raises_when_all_battles_fail():
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), _replay(battle_id="9002")))

    class BrokenOracle:
        engine_name = "broken-oracle"

        def calc(self, battle: dict) -> BattleEstimate:
            raise BridgeError("engine down")

    with pytest.raises(BattleLogError, match="simulation\\(s\\) failed"):
        run_battle_simulate(
            client, "Alice", battle_type="arena", oracle=BrokenOracle()
        )


def test_simulate_owned_oracle_is_closed(monkeypatch):
    _create_account()
    created: list = []

    class FakePersistentEngine:
        engine_name = "fake-persistent"

        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.closed = False
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def calc(self, battle: dict) -> BattleEstimate:
            return BattleEstimate(win=True, stars=3, progress=[])

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "hw_genie.commands.battle.PersistentPlaywrightBattleEngine",
        FakePersistentEngine,
    )

    run_battle_simulate(
        FakeClient(_detail(_replay(battle_type="titan_arena"))),
        "Alice",
        battle_type="titan_arena",
        as_json=True,
    )

    assert len(created) == 1
    assert created[0].closed is True


def test_simulate_reuses_one_engine_for_multiple_replays(monkeypatch):
    _create_account()
    created: list = []

    class FakePersistentEngine:
        engine_name = "reuse-engine"

        def __init__(self, **kwargs) -> None:
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def calc(self, battle: dict) -> BattleEstimate:
            return BattleEstimate(win=True, stars=3, progress=[])

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "hw_genie.commands.battle.PersistentPlaywrightBattleEngine",
        FakePersistentEngine,
    )

    run_battle_simulate(
        FakeClient(_detail(_replay(battle_id="9001"), _replay(battle_id="9002"))),
        "Alice",
        battle_type="arena",
        as_json=True,
    )

    assert len(created) == 1


def test_simulate_json_with_zero_replays(capsys):
    client = FakeClient({"response": {"replays": [], "users": {}}})

    result = run_battle_simulate(
        client, "Alice", battle_type="titan_arena", as_json=True
    )

    assert result == []
    report = json.loads(capsys.readouterr().out)
    assert "total" not in report
    assert report["processed"] == 0
    assert report["succeeded"] == 0
    assert report["failed"] == 0
    assert report["results"] == []
    assert report["failures"] == []
    assert report["config_getter"] == "get_titanClanPvp"


def test_persistent_engine_recycles_after_two_attempts(monkeypatch):
    class FakePage:
        def evaluate(self, script, arg=None):
            return json.dumps({"result": {"win": True, "stars": 3}, "progress": []})

    engine = PersistentPlaywrightBattleEngine(recycle_every=2, config_getter="get_pvp")
    monkeypatch.setattr(engine, "_ensure_page", lambda: FakePage())
    closed: list[int] = []
    monkeypatch.setattr(engine, "close", lambda: closed.append(1))

    engine.calc({"id": 1})
    assert closed == []
    engine.calc({"id": 2})
    assert closed == [1]


def test_persistent_engine_closes_and_raises_on_null(monkeypatch):
    class NullPage:
        def evaluate(self, script, arg=None):
            return None

    engine = PersistentPlaywrightBattleEngine(config_getter="get_pvp")
    monkeypatch.setattr(engine, "_ensure_page", lambda: NullPage())
    closed: list[int] = []
    monkeypatch.setattr(engine, "close", lambda: closed.append(1))

    with pytest.raises(BridgeError, match="returned null"):
        engine.calc({"id": 1})
    assert closed == [1]


def test_persistent_engine_closes_and_raises_on_non_dict_result(monkeypatch):
    """Playwright 結果が非 dict ならページを閉じて BridgeError にする。"""
    class BadResultPage:
        def evaluate(self, script, arg=None):
            return json.dumps(["not", "a", "dict"])

    engine = PersistentPlaywrightBattleEngine(config_getter="get_pvp")
    monkeypatch.setattr(engine, "_ensure_page", lambda: BadResultPage())
    closed: list[int] = []
    monkeypatch.setattr(engine, "close", lambda: closed.append(1))

    with pytest.raises(BridgeError, match="invalid oracle response"):
        engine.calc({"id": 1})
    assert closed == [1]


def test_persistent_engine_closes_and_wraps_parser_exception(monkeypatch):
    """Playwright 結果パーサーが非 BridgeError を出してもページを閉じて BridgeError 化する。"""
    class FakePage:
        def evaluate(self, script, arg=None):
            return json.dumps({"result": {"win": True, "stars": 3}, "progress": []})

    def raise_overflow(_result):
        raise OverflowError("int too large")

    engine = PersistentPlaywrightBattleEngine(config_getter="get_pvp")
    monkeypatch.setattr(engine, "_ensure_page", lambda: FakePage())
    monkeypatch.setattr(
        "hw_genie.battle.engine._estimate_from_playwright_result", raise_overflow
    )
    closed: list[int] = []
    monkeypatch.setattr(engine, "close", lambda: closed.append(1))

    with pytest.raises(BridgeError, match="invalid oracle response"):
        engine.calc({"id": 1})
    assert closed == [1]


def test_persistent_engine_requires_a_getter_for_unknown_types(monkeypatch):
    class FakePage:
        def evaluate(self, script, arg=None):  # pragma: no cover - not reached
            raise AssertionError("evaluate must not run without a config getter")

    engine = PersistentPlaywrightBattleEngine()
    monkeypatch.setattr(engine, "_ensure_page", lambda: FakePage())
    closed: list[int] = []
    monkeypatch.setattr(engine, "close", lambda: closed.append(1))

    # ``config_getter_for`` rejects the unknown type; calc reports it as a
    # bridge failure and drops the page because its state is unknown.
    with pytest.raises(BridgeError, match="explicit config getter"):
        engine.calc({"id": 1})
    assert closed == [1]


def test_persistent_engine_close_logs_failures(caplog):
    class Bad:
        def close(self):
            raise RuntimeError("close boom")

        def stop(self):
            raise RuntimeError("stop boom")

    engine = PersistentPlaywrightBattleEngine()
    bad = Bad()
    engine._context = bad
    engine._browser = bad
    engine._playwright = bad

    with caplog.at_level(logging.WARNING):
        engine.close()

    assert "failed to close Bad" in caplog.text
    assert "failed to stop Playwright" in caplog.text
    assert engine._context is None
    assert engine._browser is None
    assert engine._playwright is None


def test_persistent_engine_list_config_getters_parses_and_wraps(monkeypatch):
    class FakePage:
        def __init__(self, value):
            self.value = value

        def evaluate(self, script):
            if isinstance(self.value, BaseException):
                raise self.value
            return self.value

    engine = PersistentPlaywrightBattleEngine()
    monkeypatch.setattr(
        engine,
        "_ensure_page",
        lambda: FakePage('{"staticKeys": ["a"], "properties": ["b=c"]}'),
    )
    assert engine.list_config_getters() == {
        "staticKeys": ["a"],
        "properties": ["b=c"],
    }

    monkeypatch.setattr(
        engine, "_ensure_page", lambda: FakePage(RuntimeError("page crashed"))
    )
    with pytest.raises(BridgeError, match="page crashed"):
        engine.list_config_getters()


def test_compare_result_none_stars_is_not_star_delta():
    parsed = parse_battle_replays(_detail(_replay(win=True)))[0][1]

    comparison = compare_result(parsed, True, None)
    assert comparison.mismatch_type == "match"
    assert comparison.matched is True
    assert comparison.delta_stars == 0

    comparison = compare_result(parsed, True, 1)
    assert comparison.mismatch_type == "star_delta"
    assert comparison.delta_stars == -2


def test_build_battle_payload_keeps_unknown_fields():
    replay = dict(_replay())
    replay["futureField"] = {"nested": 1}
    replay["progress"] = [{"step": 1}]

    payload = build_battle_payload(replay, "arena")

    assert payload["futureField"] == {"nested": 1}
    assert payload["progress"] == [{"step": 1}]
    assert isinstance(payload["seed"], int)
    assert isinstance(payload["startTime"], int)


def test_simulate_seed_sweep_records_extra_rows():
    _create_account()
    oracle = FakeOracle(win=True, stars=3)
    client = FakeClient(_detail(_replay()))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        dry_run=False,
        oracle=oracle,
        seeds=3,
    )

    seeds_used = [call["seed"] for call in oracle.calls]
    assert seeds_used[0] == 1234567890
    assert len(seeds_used) == 3
    assert len(set(seeds_used)) == 3
    assert comparisons[0].sweep_seeds == 3
    assert comparisons[0].sweep_wins == 3
    assert comparisons[0].sweep_win_rate == 1.0
    with get_session_local()() as db:
        rows = db.query(BattleRecord).all()
        sim_rows = [row for row in rows if row.source == "sim"]
        assert len(sim_rows) == 3  # observed + 2 extra seeds
        assert len([row for row in rows if row.source == "api_import"]) == 1
        assert db.query(BattleComparison).count() == 1
        observed = next(
            row for row in sim_rows if row.source_record_id == "9001"
        )
        assert observed.seed == 1234567890
        extra = [row for row in sim_rows if "#seed=" in row.source_record_id]
        assert len(extra) == 2
        extra_seeds = sorted(row.seed for row in extra)
        assert extra_seeds == sorted(seeds_used[1:])
        assert len(set(extra_seeds)) == 2
        for row in extra:
            assert row.battle_type == "arena"
            assert row.matchup_key == observed.matchup_key
            assert row.viewer_role == "attacker"
            assert row.completeness == observed.completeness


def test_simulate_seed_sweep_is_deterministic():
    _create_account()
    client = FakeClient(_detail(_replay()))
    first = FakeOracle(win=True)
    second = FakeOracle(win=True)

    run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=True, oracle=first, seeds=4
    )
    run_battle_simulate(
        client, "Alice", battle_type="arena", dry_run=True, oracle=second, seeds=4
    )

    first_seeds = [call["seed"] for call in first.calls]
    second_seeds = [call["seed"] for call in second.calls]
    assert len(first_seeds) == 4
    assert len(set(first_seeds)) == 4
    assert first_seeds == second_seeds


def test_simulate_seed_sweep_mixed_wins():
    _create_account()

    class SeedParityOracle:
        engine_name = "seed-parity"

        def __init__(self) -> None:
            self.calls: list[dict] = []

        def calc(self, battle):
            self.calls.append(battle)
            return BattleEstimate(
                win=battle["seed"] % 2 == 0, stars=3, progress=[]
            )

    oracle = SeedParityOracle()
    comparisons = run_battle_simulate(
        FakeClient(_detail(_replay())),
        "Alice",
        battle_type="arena",
        dry_run=False,
        oracle=oracle,
        seeds=4,
    )

    seeds_used = [call["seed"] for call in oracle.calls]
    expected_wins = sum(1 for seed in seeds_used if seed % 2 == 0)
    assert 0 < expected_wins < len(seeds_used)
    assert comparisons[0].sweep_seeds == 4
    assert comparisons[0].sweep_wins == expected_wins
    assert comparisons[0].sweep_win_rate == expected_wins / 4
    with get_session_local()() as db:
        sim_rows = [
            row
            for row in db.query(BattleRecord).all()
            if row.source == "sim"
        ]
        observed = next(
            row for row in sim_rows if row.source_record_id == "9001"
        )
        assert observed.seed == 1234567890
        assert observed.win is True
        extra = [row for row in sim_rows if "#seed=" in row.source_record_id]
        assert len(extra) == 3
        assert sorted(row.seed for row in extra) == sorted(seeds_used[1:])
        for row in extra:
            assert row.win is (row.seed % 2 == 0)


def test_simulate_seed_sweep_removes_stale_extra_rows():
    _create_account()
    client = FakeClient(_detail(_replay()))

    run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        dry_run=False,
        oracle=FakeOracle(),
        seeds=3,
    )
    with get_session_local()() as db:
        assert len(
            [
                row
                for row in db.query(BattleRecord).all()
                if row.source == "sim"
            ]
        ) == 3

    run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        dry_run=False,
        oracle=FakeOracle(),
        seeds=1,
    )
    with get_session_local()() as db:
        sim_rows = [
            row
            for row in db.query(BattleRecord).all()
            if row.source == "sim"
        ]
        assert len(sim_rows) == 1
        assert sim_rows[0].source_record_id == "9001"
        assert sim_rows[0].seed == 1234567890
        assert db.query(BattleComparison).count() == 1


def test_simulate_seed_sweep_dry_run_writes_nothing():
    _create_account()
    oracle = FakeOracle(win=True, stars=3)
    client = FakeClient(_detail(_replay()))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        dry_run=True,
        oracle=oracle,
        seeds=3,
    )

    assert len(oracle.calls) == 3
    assert comparisons[0].sweep_seeds == 3
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0
        assert db.query(BattleComparison).count() == 0


def test_simulate_rejects_zero_seeds():
    with pytest.raises(BattleLogError, match="--seeds must be >= 1"):
        run_battle_simulate(
            FakeClient(_detail(_replay())),
            "Alice",
            battle_type="arena",
            oracle=FakeOracle(),
            seeds=0,
        )


def test_simulate_passes_headless_and_timeout_to_engine(monkeypatch):
    _create_account()

    captured = {}

    class FakeEngine:
        engine_name = "fake-engine"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def calc(self, battle):
            return BattleEstimate(win=True, stars=3, progress=[])

        def close(self):
            pass

    monkeypatch.setattr(
        "hw_genie.commands.battle.PersistentPlaywrightBattleEngine", FakeEngine
    )
    run_battle_simulate(
        FakeClient(_detail(_replay())),
        "Alice",
        battle_type="arena",
        oracle=None,
        headless=False,
        timeout=45,
    )

    assert captured["headless"] is False
    assert captured["timeout"] == 45
    assert captured["config_getter"] == "get_pvp"
    assert captured["recycle_every"] == 100


def test_config_getters_passes_headless_and_timeout(monkeypatch):
    captured = {}

    class FakeEngine:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_config_getters(self):
            return {"staticKeys": [], "properties": []}

        def close(self):
            pass

    monkeypatch.setattr(
        "hw_genie.commands.battle.PersistentPlaywrightBattleEngine", FakeEngine
    )
    run_battle_config_getters(
        FakeClient(_detail(_replay())), headless=False, timeout=45
    )

    assert captured["headless"] is False
    assert captured["timeout"] == 45


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_simulate_rejects_bad_timeout(timeout):
    with pytest.raises(BattleLogError, match="--timeout"):
        run_battle_simulate(
            FakeClient(_detail(_replay())),
            "Alice",
            battle_type="arena",
            oracle=FakeOracle(),
            timeout=timeout,
        )


def test_battle_import_routine_imports_and_dedupes():
    from hw_genie.runner import battle_import_routine

    _create_account()
    client = FakeClient(_detail(_replay()))

    first = battle_import_routine(client, "Alice", types=("arena",), limit=10)
    assert first.inserted == 1
    assert first.duplicates == 0

    second = battle_import_routine(client, "Alice", types=("arena",), limit=10)
    assert second.inserted == 0
    assert second.duplicates == 1


def test_validate_battle_limit_rejects_api_overflow():
    assert validate_battle_limit(20) == 20
    for bad in (0, 21, True):
        with pytest.raises(BattleLogError, match="--limit"):
            validate_battle_limit(bad)


def test_run_battle_import_reports_json(capsys):
    _create_account()
    client = FakeClient(_detail(_replay()))

    stats = run_battle_import(
        client, "Alice", battle_type="arena", limit=20, offset=0, as_json=True
    )

    report = json.loads(capsys.readouterr().out)
    assert report == {
        "account": "Alice",
        "battle_type": "arena",
        "limit": 20,
        "offset": 0,
        "dry_run": False,
        "total": 1,
        "inserted": 1,
        "duplicates": 0,
        "upgraded": 0,
        "team_configs_inserted": 2,
        "skipped": 0,
        "errors": [],
    }
    assert stats.inserted == 1
    assert client.calls == [("arena", 20, 0)]

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_run_battle_import_prints_summary(capsys):
    _create_account()

    run_battle_import(FakeClient(_detail(_replay())), "Alice", battle_type="arena")

    out = capsys.readouterr().out
    assert "imported: 1 battle(s)" in out
    assert "fetched 1" in out
    assert "new team configs 2" in out


def test_run_battle_import_rejects_api_failure():
    client = FakeClient(_detail(_replay()), is_success=False)

    with pytest.raises(BattleLogError, match="battleGetByType failed"):
        run_battle_import(client, "Alice", battle_type="arena")

    assert client.calls == [("arena", 20, 0)]


def test_run_battle_stats_reports_json(capsys):
    _create_account()
    run_battle_import(
        FakeClient(_detail(_replay(start_time="1793075321"))),
        "Alice",
        battle_type="arena",
    )
    capsys.readouterr()

    rows = run_battle_stats(account_alias="Alice", as_json=True)

    report = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert len(report) == 1
    assert set(report[0]) == {
        "battle_type",
        "defender_player_id",
        "matchup_key",
        "attacker_heroes",
        "defender_heroes",
        "battles",
        "wins",
        "win_rate",
        "last_seen",
    }
    assert report[0]["battle_type"] == "arena"
    assert report[0]["defender_player_id"] == "222"
    assert report[0]["battles"] == 1
    assert report[0]["wins"] == 1
    assert report[0]["win_rate"] == 1.0
    assert report[0]["last_seen"] == "2026-10-27T04:28:41"


def test_run_battle_stats_prints_table(capsys):
    _create_account()
    run_battle_import(FakeClient(_detail(_replay())), "Alice", battle_type="arena")
    capsys.readouterr()

    run_battle_stats(account_alias="Alice")

    assert "matchup stats" in capsys.readouterr().out


def test_run_battle_stats_reports_empty_corpus(capsys):
    run_battle_stats(account_alias=None)

    assert "No matching battles" in capsys.readouterr().out


def test_run_battle_prune_json_dry_run_and_execute(capsys):
    _create_account()
    old = _replay(battle_id="prune-old")
    old["startTime"] = str(int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()))
    run_battle_import(cast(HWClient, FakeClient(_detail(old))), "Alice", battle_type="arena")
    capsys.readouterr()

    cutoff = datetime(2030, 1, 1, tzinfo=timezone.utc)
    dry = run_battle_prune(cutoff, dry_run=True, as_json=True)
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["matched"] == 1
    assert report["deleted"] == 0
    assert report["comparisons"] == 0
    assert report["before"] == "2030-01-01T00:00:00+00:00"
    assert dry.deleted == 0

    real = run_battle_prune(cutoff, dry_run=False, as_json=True)
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is False
    assert report["matched"] == 1
    assert report["deleted"] == 1
    assert real.deleted == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0


def test_run_battle_prune_prints_summary(capsys):
    _create_account()
    old = _replay(battle_id="prune-text")
    old["startTime"] = str(int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()))
    run_battle_import(cast(HWClient, FakeClient(_detail(old))), "Alice", battle_type="arena")
    capsys.readouterr()

    cutoff = datetime(2030, 1, 1, tzinfo=timezone.utc)
    run_battle_prune(cutoff, dry_run=True)
    assert "would delete: 1 battle(s) and 0 comparison(s)" in capsys.readouterr().out

    run_battle_prune(cutoff, dry_run=False)
    assert "deleted: 1 battle(s) and 0 comparison(s)" in capsys.readouterr().out


def _seed_battle_for_prune(battle_id: str = "prune-cli") -> None:
    _create_account()
    old = _replay(battle_id=battle_id)
    old["startTime"] = str(
        int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    )
    run_battle_import(cast(HWClient, FakeClient(_detail(old))), "Alice", battle_type="arena")


def _prune_args(**overrides) -> SimpleNamespace:
    values = {
        "execute": False,
        "dry_run": False,
        "before": "2030-01-01",
        "days": None,
        "json": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_cmd_battle_prune_without_execute_keeps_rows(capsys):
    from hw_genie import main as cli

    _seed_battle_for_prune()
    capsys.readouterr()

    cli.cmd_battle_prune(_prune_args())

    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["matched"] == 1
    assert report["deleted"] == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_cmd_battle_prune_execute_deletes_rows(capsys):
    from hw_genie import main as cli

    _seed_battle_for_prune()
    capsys.readouterr()

    cli.cmd_battle_prune(_prune_args(execute=True))

    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is False
    assert report["deleted"] == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0


def test_cmd_battle_prune_dry_run_wins_over_execute(capsys):
    from hw_genie import main as cli

    _seed_battle_for_prune()
    capsys.readouterr()

    cli.cmd_battle_prune(_prune_args(execute=True, dry_run=True))

    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["deleted"] == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_cmd_battle_prune_days_zero_warns(capsys):
    from hw_genie import main as cli

    _seed_battle_for_prune()
    capsys.readouterr()

    cli.cmd_battle_prune(_prune_args(execute=True, before=None, days=0))

    captured = capsys.readouterr()
    assert "--days 0 deletes ALL battle rows" in captured.err
    report = json.loads(captured.out)
    assert report["deleted"] == 1


def test_cmd_battle_prune_rejects_account_scope(capsys):
    """``-a/--account`` cannot scope a corpus-wide prune: reject with exit 2."""
    from hw_genie import main as cli

    _seed_battle_for_prune()
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        cli.cmd_battle_prune(_prune_args(account="Alice"))

    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "corpus-wide" in captured.err
    # Nothing was deleted (and no dry-run report was printed either).
    assert captured.out == ""
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_main_battle_stats_error_exits_1(monkeypatch, capsys):
    """BattleLogError は main() の共通ハンドラで終了コード1・stderr になる。"""
    import logging

    from hw_genie import main as cli
    from hw_genie.commands.battle import BattleLogError

    def _boom(*args, **kwargs):
        raise BattleLogError("boom-battle")

    monkeypatch.setattr("hw_genie.commands.battle.run_battle_stats", _boom)
    monkeypatch.setattr(logging, "basicConfig", lambda *a, **k: None)
    root_level = logging.getLogger().level
    try:
        with pytest.raises(SystemExit) as exc:
            cli.main(["battle", "stats"])
    finally:
        logging.getLogger().setLevel(root_level)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "❌ boom-battle" in err
    assert "Unexpected Error" not in err


def test_main_battle_config_getters_bridge_error_exits_1(monkeypatch, capsys):
    """BridgeError も main() の共通ハンドラで終了コード1・stderr になる。"""
    import logging

    from hw_genie import main as cli
    from hw_genie.battle.engine import BridgeTimeoutError
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "test"}, "player": {"id": "a1", "name": "Alice"}},
    )

    def _boom(*args, **kwargs):
        raise BridgeTimeoutError("boom-bridge")

    monkeypatch.setattr("hw_genie.commands.battle.run_battle_config_getters", _boom)
    monkeypatch.setattr(logging, "basicConfig", lambda *a, **k: None)
    root_level = logging.getLogger().level
    try:
        with pytest.raises(SystemExit) as exc:
            cli.main(["battle", "config-getters"])
    finally:
        logging.getLogger().setLevel(root_level)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "❌ boom-bridge" in err
    assert "Unexpected Error" not in err


def test_cmd_battle_prune_defaults_to_90_day_window_and_dry_run(capsys, monkeypatch):
    """``--execute`` / ``--dry-run`` / ``--days`` are read with ``getattr``.

    An args namespace without those attributes (the CLI defaults) must prune a
    90-day window and only report what it would delete.
    """
    from hw_genie import main as cli

    _create_account()
    now = datetime.now(timezone.utc)
    old = _replay(battle_id="prune-default-old")
    old["startTime"] = str(int((now - timedelta(days=100)).timestamp()))
    recent = _replay(battle_id="prune-default-recent")
    recent["startTime"] = str(int(now.timestamp()))
    run_battle_import(
        FakeClient(_detail(old, recent)), "Alice", battle_type="arena"
    )
    capsys.readouterr()

    # Only ``json`` is accessed directly; the other flags are optional.
    cli.cmd_battle_prune(SimpleNamespace(json=True))

    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["matched"] == 1
    assert report["deleted"] == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2


def test_cmd_battle_simulate_getattr_defaults_and_toe_alias(monkeypatch):
    """Optional simulate flags fall back to their documented defaults."""
    from hw_genie import main as cli

    captured: dict = {}
    session_calls: list[tuple] = []

    def fake_run(client, alias, **kwargs):
        captured.update(kwargs)
        return []

    def _ensure_session(args, account=None):
        session_calls.append((args, account))
        return {"x-auth-token": "t"}

    monkeypatch.setattr("hw_genie.commands.battle.run_battle_simulate", fake_run)
    monkeypatch.setattr(cli, "_ensure_session", _ensure_session)
    monkeypatch.setattr(cli, "HWClient", lambda headers: "fake-client")
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")

    # ``config_getter`` / ``seeds`` / ``headed`` / ``timeout`` /
    # ``allow_partial`` / ``no_sync`` are omitted on purpose.
    args = SimpleNamespace(
        account="Alice",
        battle_type="toe",
        limit=5,
        offset=0,
        battle_id=None,
        dry_run=True,
        json=True,
        recycle_every=100,
    )
    cli.cmd_battle_simulate(args)

    assert session_calls == [(args, "Alice")]
    assert captured["battle_type"] == "titan_arena"
    assert captured["config_getter"] is None
    assert captured["seeds"] == 1
    assert captured["allow_partial"] is False
    assert captured["headless"] is True
    assert captured["timeout"] == 30.0
    assert captured["no_sync"] is False
    assert captured["recycle_every"] == 100


def test_cmd_battle_simulate_forwards_seeds_partial_and_timeout(monkeypatch):
    from hw_genie import main as cli

    captured: dict = {}

    def fake_run(client, alias, **kwargs):
        captured["client"] = client
        captured["alias"] = alias
        captured.update(kwargs)
        return []

    def _ensure_session(args, account=None):
        captured["session"] = (args, account)
        return {"x-auth-token": "t"}

    monkeypatch.setattr(
        "hw_genie.commands.battle.run_battle_simulate", fake_run
    )
    monkeypatch.setattr(cli, "_ensure_session", _ensure_session)
    monkeypatch.setattr(cli, "HWClient", lambda headers: "fake-client")
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")

    args = SimpleNamespace(
        account="Alice",
        battle_type="arena",
        limit=5,
        offset=0,
        battle_id=None,
        dry_run=True,
        json=True,
        recycle_every=7,
        config_getter=None,
        seeds=4,
        headed=True,
        timeout=None,
        allow_partial=True,
        no_sync=True,
    )

    cli.cmd_battle_simulate(args)

    assert captured["session"] == (args, "Alice")
    assert captured["alias"] == "Alice"
    assert captured["client"] == "fake-client"
    assert captured["seeds"] == 4
    assert captured["allow_partial"] is True
    assert captured["no_sync"] is True
    assert captured["timeout"] == 120.0
    assert captured["headless"] is False
    assert captured["recycle_every"] == 7


@pytest.mark.parametrize(
    ("headed", "timeout", "expected_headless", "expected_timeout"),
    [
        (True, None, False, 120.0),
        (False, None, True, 30.0),
        (True, 45.0, False, 45.0),
    ],
    ids=["headed", "headless", "headed_explicit_timeout"],
)
def test_cmd_battle_config_getters_flips_headless_with_headed(
    monkeypatch, headed, timeout, expected_headless, expected_timeout
):
    """``--headed`` must invert ``headless`` and only set the fallback timeout."""
    from hw_genie import main as cli

    captured: dict = {}

    def fake_run(client, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(
        "hw_genie.commands.battle.run_battle_config_getters", fake_run
    )
    monkeypatch.setattr(cli, "_ensure_session", lambda args, account=None: {})
    monkeypatch.setattr(cli, "HWClient", lambda headers: "fake-client")

    cli.cmd_battle_config_getters(
        SimpleNamespace(json=True, headed=headed, timeout=timeout)
    )

    assert captured["headless"] is expected_headless
    assert captured["timeout"] == expected_timeout
    assert captured["as_json"] is True


def test_battle_import_routine_raises_on_api_failure():
    from hw_genie.runner import battle_import_routine

    client = FakeClient(_detail(_replay()), is_success=False)

    with pytest.raises(
        RuntimeError, match=r"no replay could be imported"
    ) as excinfo:
        battle_import_routine(client, "Alice", types=("arena",), limit=10)

    message = str(excinfo.value)
    assert "fetching replays failed for 1 of 1 requested type(s)" in message
    assert "arena:" in message


def test_simulate_does_not_record_a_replay_without_seed():
    _create_account()
    replay = _replay(battle_id="no-seed")
    replay.pop("seed")

    with pytest.raises(BattleLogError, match="seed_missing"):
        run_battle_simulate(
            FakeClient(_detail(replay)), "Alice", battle_type="arena", oracle=FakeOracle()
        )

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0
        assert db.query(BattleComparison).count() == 0


def test_simulate_treats_type_mismatch_as_failure():
    _create_account()

    with pytest.raises(BattleLogError, match="type_mismatch"):
        run_battle_simulate(
            FakeClient(_detail(_replay())),
            "Alice",
            battle_type="grand",
            oracle=FakeOracle(),
        )

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0


def test_simulate_battle_id_selects_only_that_replay():
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), _replay(battle_id="9002")))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        battle_id="9002",
        dry_run=True,
        oracle=FakeOracle(),
    )

    assert [comparison.battle_id for comparison in comparisons] == ["9002"]


def test_simulate_unknown_battle_id_raises():
    client = FakeClient(_detail(_replay(battle_id="9001")))

    with pytest.raises(BattleLogError, match="was not found"):
        run_battle_simulate(
            client,
            "Alice",
            battle_type="arena",
            battle_id="missing",
            oracle=FakeOracle(),
        )


def test_simulate_battle_id_ignores_other_parse_errors():
    """With --battle-id, a broken *other* replay must not fail the run."""
    client = FakeClient(_detail(_replay(battle_id="9001"), "not-a-replay"))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        battle_id="9001",
        dry_run=True,
        oracle=FakeOracle(),
    )

    assert [comparison.battle_id for comparison in comparisons] == ["9001"]


def test_simulate_reports_non_dict_replay_as_failure(capsys):
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), "not-a-replay"))

    comparisons = run_battle_simulate(
        client,
        "Alice",
        battle_type="arena",
        as_json=True,
        oracle=FakeOracle(),
        allow_partial=True,
    )

    assert [comparison.battle_id for comparison in comparisons] == ["9001"]
    report = json.loads(capsys.readouterr().out)
    assert report["processed"] == 2
    assert report["succeeded"] == 1
    assert report["failed"] == 1
    assert report["failures"][0]["battle_id"] == "-"


def test_simulate_parse_failure_raises_without_allow_partial():
    _create_account()
    client = FakeClient(_detail(_replay(battle_id="9001"), "not-a-replay"))

    with pytest.raises(BattleLogError, match="--allow-partial"):
        run_battle_simulate(
            client,
            "Alice",
            battle_type="arena",
            oracle=FakeOracle(),
        )


def test_simulate_propagates_unexpected_oracle_exception():
    """Only BridgeError/BattleLogError/SQLAlchemyError are per-battle failures."""

    class ExplodingOracle:
        engine_name = "exploding"

        def calc(self, battle: dict) -> BattleEstimate:
            raise ValueError("implementation bug")

    with pytest.raises(ValueError, match="implementation bug"):
        run_battle_simulate(
            FakeClient(_detail(_replay())),
            "Alice",
            battle_type="arena",
            oracle=ExplodingOracle(),
        )


def test_simulate_raises_when_comparison_cannot_be_recorded(monkeypatch):
    _create_account()
    monkeypatch.setattr(
        "hw_genie.commands.battle.record_comparison", lambda _battle_id: None
    )

    with pytest.raises(BattleLogError, match="comparison could not be recorded"):
        run_battle_simulate(
            FakeClient(_detail(_replay())),
            "Alice",
            battle_type="arena",
            dry_run=False,
            oracle=FakeOracle(),
        )

    with get_session_local()() as db:
        assert db.query(BattleComparison).count() == 0


def test_no_sync_defers_replica_sync_to_the_end(monkeypatch):
    _create_account()
    client = FakeClient(_detail(_replay()))
    syncs: list[bool] = []
    seen_enabled: list[bool] = []
    from hw_genie.core import database as db_module

    class EnvOracle:
        engine_name = "env-oracle"

        def calc(self, battle):
            seen_enabled.append(db_module._sync_on_connect_enabled())
            return BattleEstimate(win=True, stars=3, progress=[])

    monkeypatch.setattr(
        "hw_genie.commands.battle._sync_replica_once",
        lambda: syncs.append(True) or True,
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

    run_battle_simulate(
        client, "Alice", battle_type="arena", oracle=EnvOracle(), no_sync=False
    )
    assert syncs == []
    assert seen_enabled == [True]

    run_battle_simulate(
        client, "Alice", battle_type="arena", oracle=EnvOracle(), no_sync=True
    )
    # Auto sync is suppressed for this thread while the writes happen and the
    # terminal sync runs once at the end of the block.
    assert seen_enabled == [True, False]
    assert syncs == [True]
    assert os.environ["TURSO_SYNC_ON_CONNECT"] == "true"


def test_persistent_engine_reports_missing_playwright(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    engine = PersistentPlaywrightBattleEngine()

    with pytest.raises(OracleStartupError, match="playwright not installed"):
        engine._ensure_page()


def test_persistent_engine_startup_failure_is_oracle_startup_error(monkeypatch):
    class FailingSyncPlaywright:
        def start(self):
            raise RuntimeError("launch boom")

    module = ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: FailingSyncPlaywright()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    engine = PersistentPlaywrightBattleEngine()

    with pytest.raises(OracleStartupError, match="failed to start"):
        engine._ensure_page()

    assert engine._playwright is None


def test_persistent_engine_cleans_up_when_context_creation_fails(monkeypatch):
    closed: list[str] = []

    class FakeBrowser:
        def new_context(self, **kwargs):
            raise RuntimeError("context boom")

        def close(self) -> None:
            closed.append("browser")

    class FakeChromium:
        def launch(self, **kwargs):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def stop(self) -> None:
            closed.append("playwright")

    class FakeSyncPlaywright:
        def start(self):
            return FakePlaywright()

    module = ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: FakeSyncPlaywright()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    engine = PersistentPlaywrightBattleEngine()

    with pytest.raises(OracleStartupError, match="context boom"):
        engine._ensure_page()

    # The launched browser and Playwright itself must not leak.
    assert closed == ["browser", "playwright"]
    assert engine._browser is None
    assert engine._playwright is None
    assert engine._context is None
    assert engine._page is None


def test_persistent_engine_page_uses_filtered_auth_headers(monkeypatch):
    captured: dict = {}

    class FakePage:
        def __init__(self) -> None:
            self.goto_url = None

        def goto(self, url, **kwargs) -> None:
            self.goto_url = url

        def wait_for_function(self, script, **kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    page = FakePage()

    class FakeContext:
        def new_page(self):
            return page

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **kwargs):
            captured.update(kwargs)
            return FakeContext()

        def close(self) -> None:
            pass

    class FakeChromium:
        def launch(self, **kwargs):
            captured["launch"] = kwargs
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def stop(self) -> None:
            pass

    class FakeSyncPlaywright:
        def start(self):
            return FakePlaywright()

    module = ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: FakeSyncPlaywright()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)

    engine = PersistentPlaywrightBattleEngine(
        headers={
            "x-auth-token": "token",
            "x-auth-session-id": "session",
            "x-request-id": "42",
            "Content-Type": "application/json",
            "Accept": "*/*",
        }
    )
    try:
        assert engine._ensure_page() is page
    finally:
        engine.close()

    assert captured["extra_http_headers"] == {
        "x-auth-token": "token",
        "x-auth-session-id": "session",
        "x-request-id": "42",
    }
    assert page.goto_url == engine.game_url


def test_simulate_aborts_when_oracle_cannot_start(monkeypatch):
    _create_account()
    calls: list[dict] = []

    class BrokenEngine:
        engine_name = "broken-start"

        def __init__(self, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def calc(self, battle):
            calls.append(battle)
            raise OracleStartupError("cannot start the page")

    monkeypatch.setattr(
        "hw_genie.commands.battle.PersistentPlaywrightBattleEngine", BrokenEngine
    )

    with pytest.raises(OracleStartupError):
        run_battle_simulate(
            FakeClient(_detail(_replay(battle_id="1"), _replay(battle_id="2"))),
            "Alice",
            battle_type="arena",
            allow_partial=True,
        )

    # The first replay aborts the run instead of relaunching for the second.
    assert len(calls) == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0
