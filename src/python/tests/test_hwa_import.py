"""Tests for HWAssistant snapshot import and the battle watcher."""
from __future__ import annotations

import gzip
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hw_genie.commands.battle import (
    parse_battle_types,
    run_battle_watch,
)
from hw_genie.core.battle_log import (
    BattleLogError,
    import_battles,
    lineup_key_from_ids,
    parse_battle_get_response,
)
from hw_genie.core.database import (
    Account,
    BattleComparison,
    BattleRecord,
    TeamConfig,
    TeamConfigHero,
    get_session_local,
)
from hw_genie.core.hwa_log import (
    expand_hwa_hero,
    import_hwa_file,
    iter_hwa_battles,
)

from .factories import create_account as _create_account
from .factories import hwa_battle as _hwa_battle
from .factories import hwa_hero as _compact
from .factories import replay as _replay


def _api_replay(battle_id: str = "api-1", *, win: bool = True) -> dict:
    """``factories.replay`` with the values this module asserts made explicit."""
    return _replay(
        battle_id=battle_id,
        battle_type="arena",
        seed=1234567890,
        win=win,
        stars=3,
        attacker_id="111",
        defender_id="222",
        game_version=298,
        start_time="1793075321",
    )


def _write_hwa(path, *, arena=(), ga=()) -> None:
    payload = {
        "arena_replays": {battle["id"]: battle for battle in arena},
        "ga_replays": {
            f"series-{index}": {"0": battle}
            for index, battle in enumerate(ga)
        },
        "users": {},
        "userTeams": {},
    }
    _write_payload(path, payload)


def _write_payload(path, payload: dict) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)


def test_expand_compact_hero_maps_combat_stats():
    hero = expand_hwa_hero(_compact(1, hp=1234, power=5678, level=130, star=6))
    assert hero["id"] == 1
    assert hero["type"] == "hero"
    assert hero["hp"] == 1234
    assert hero["power"] == 5678
    assert hero["level"] == 130
    assert hero["star"] == 6
    assert hero["favorPetId"] == 6001
    assert hero["favorPower"] == 0

    pet = expand_hwa_hero(_compact(6001, hero_type="pet", pet_id=None))
    assert pet["type"] == "pet"


def test_expand_hero_type_is_case_insensitive_and_inferred():
    upper = _compact(1, hero_type="PET")
    assert expand_hwa_hero(upper)["type"] == "pet"

    missing = _compact(2)
    missing["c"][25] = None
    assert expand_hwa_hero(missing)["type"] == "hero"

    pet_missing = _compact(6001, pet_id=None)
    pet_missing["c"][25] = None
    assert expand_hwa_hero(pet_missing)["type"] == "pet"


def test_iter_hwa_battles_expands_ga_series(tmp_path):
    path = tmp_path / "hwa.json.gz"
    _write_hwa(
        path,
        arena=[_hwa_battle("a-1")],
        ga=[
            _hwa_battle("g-1", battle_type="grand"),
            _hwa_battle("g-2", battle_type="grand", order=1),
        ],
    )

    battles = list(iter_hwa_battles(path, types=("arena", "grand")))

    assert [battle.source_record_id for battle in battles] == ["a-1", "g-1", "g-2"]
    assert [battle.battle_type for battle in battles] == ["arena", "grand", "grand"]
    assert len(list(iter_hwa_battles(path, types=("arena",)))) == 1


def test_hwa_lineup_key_matches_manual_ids(tmp_path):
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("a-1")])

    battle = next(iter(iter_hwa_battles(path, types=("arena",))))

    assert battle.attacker.lineup_key == lineup_key_from_ids(
        [1, 2, 3, 4, 5], 6001, 2
    )
    assert battle.defender.lineup_key == lineup_key_from_ids(
        [11, 12, 13, 14, 15], 6002, 1
    )


def test_import_hwa_file_dry_run_then_real(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(
        path,
        arena=[_hwa_battle("a-1")],
        ga=[_hwa_battle("g-1", battle_type="grand")],
    )

    dry = import_hwa_file("Alice", path, dry_run=True)
    assert dry.total == 2
    assert dry.inserted == 2
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0

    real = import_hwa_file("Alice", path)
    assert real.inserted == 2
    assert real.duplicates == 0
    with get_session_local()() as db:
        rows = db.query(BattleRecord).all()
        assert len(rows) == 2
        assert {row.source for row in rows} == {"hwa_import"}
        assert all(row.authoritative is True for row in rows)
        assert all(row.viewer_role == "attacker" for row in rows)


def test_hwa_import_dedupes_observation_sources(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("shared-1")])

    battle = next(iter(iter_hwa_battles(path, types=("arena",))))
    first = import_battles(
        "Alice", [battle], source="api_import", engine="game-server"
    )
    assert first.inserted == 1

    second = import_hwa_file("Alice", path)
    assert second.inserted == 0
    assert second.duplicates == 1

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_hwa_import_attaches_to_involved_account(tmp_path):
    _create_account("Alice", "111")
    _create_account("Bob", "222")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(
        path,
        arena=[
            _hwa_battle("alice-attack", user="111", defender="999"),
            _hwa_battle("bob-defense", user="999", defender="222"),
        ],
    )

    stats = import_hwa_file("Alice", path)

    assert stats.by_account == {"Alice": 1, "Bob": 1}
    with get_session_local()() as db:
        bob = db.query(Account).filter(Account.alias == "Bob").one()
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "bob-defense")
            .one()
        )
        assert row.account_id == bob.id
        assert row.viewer_role == "defender"


class FakeWatchClient:
    def __init__(self, detail: dict):
        self.detail = detail
        self.calls: list[tuple[str, int]] = []
        self.slept = 0

    def battle_get_by_type(self, battle_type, *, limit=50, offset=0):
        self.calls.append((battle_type, limit))
        return SimpleNamespace(is_success=True, detail=self.detail)

    def sleep(self) -> None:
        self.slept += 1


def test_run_battle_watch_once_imports_new_battles():
    _create_account("Alice", "111")
    detail = {"response": {"replays": [_api_replay("watch-1")], "users": {}}}
    client = FakeWatchClient(detail)

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena",),
        once=True,
        limit=10,
        keep_days=None,
    )

    assert len(passes) == 1
    assert passes[0]["results"]["arena"]["inserted"] == 1
    assert client.calls == [("arena", 10)]
    assert client.slept == 1
    with get_session_local()() as db:
        row = db.query(BattleRecord).one()
        assert row.source_record_id == "watch-1"
        assert row.source == "api_import"


def test_run_battle_watch_prune_is_opt_in():
    """``keep_days`` alone must not delete history."""
    _create_account("Alice", "111")
    old = _api_replay("watch-old")
    old["startTime"] = "1000000000"
    old["endTime"] = "1000000001"
    recent = _api_replay("watch-recent")
    now = int(time.time())
    recent["startTime"] = str(now)
    recent["endTime"] = str(now + 1)
    client = FakeWatchClient(
        {"response": {"replays": [old, recent], "users": {}}}
    )

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena",),
        once=True,
        limit=10,
        keep_days=1,
    )

    assert passes[0]["pruned"] is None
    assert "prune_error" not in passes[0]
    assert passes[0]["results"]["arena"] == {
        "fetched": 2,
        "filtered": 0,
        "inserted": 2,
        "duplicates": 0,
        "upgraded": 0,
        "skipped": 0,
        "errors": [],
    }
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2


def test_run_battle_watch_once_prunes_old_battles():
    _create_account("Alice", "111")
    seeded = _api_replay("seeded-old")
    seeded["startTime"] = "1000000000"
    seeded["endTime"] = "1000000001"
    import_battles(
        "Alice", parse_battle_get_response({"response": {"replays": [seeded]}})
    )
    recent = _api_replay("watch-recent")
    now = int(time.time())
    recent["startTime"] = str(now)
    recent["endTime"] = str(now + 1)
    client = FakeWatchClient({"response": {"replays": [recent], "users": {}}})

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena",),
        once=True,
        limit=10,
        keep_days=1,
        prune=True,
    )

    assert passes[0]["results"]["arena"]["inserted"] == 1
    assert passes[0]["pruned"] == {"battles": 1, "comparisons": 0}
    with get_session_local()() as db:
        remaining = {
            row.source_record_id for row in db.query(BattleRecord).all()
        }
    assert remaining == {"watch-recent"}


def _seed_old_battle() -> None:
    """Insert one ``BattleRecord`` old enough to prune with ``keep_days=1``."""
    _create_account("Alice", "111")
    seeded = _api_replay("seeded-old")
    seeded["startTime"] = "1000000000"
    seeded["endTime"] = "1000000001"
    import_battles(
        "Alice", parse_battle_get_response({"response": {"replays": [seeded]}})
    )


def _cmd_watch_args(**overrides) -> SimpleNamespace:
    base = dict(
        account="Alice",
        types="arena",
        interval=1,
        limit=5,
        offset=0,
        once=True,
        json=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _run_cmd_battle_watch(monkeypatch, client, args) -> list[dict]:
    """Run ``cmd_battle_watch`` through the real watcher and return its passes."""
    from hw_genie import main as cli
    from hw_genie.commands import battle as battle_cmd

    passes: list[dict] = []
    real_watch = battle_cmd.run_battle_watch

    def spy(*call_args, **kwargs):
        result = real_watch(*call_args, **kwargs)
        passes.extend(result)
        return result

    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(cli, "_ensure_session", lambda args, account=None: {})
    monkeypatch.setattr(cli, "HWClient", lambda headers: client)
    monkeypatch.setattr(battle_cmd, "run_battle_watch", spy)
    cli.cmd_battle_watch(args)
    return passes


def test_cmd_battle_watch_defaults_to_no_prune(monkeypatch):
    """``cmd_battle_watch`` must not prune unless ``--prune`` was passed."""
    _seed_old_battle()
    client = FakeWatchClient({"response": {"replays": [], "users": {}}})

    # Deliberately no ``prune`` attribute: the CLI must default it to False.
    passes = _run_cmd_battle_watch(monkeypatch, client, _cmd_watch_args())

    assert passes[0]["pruned"] is None
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_cmd_battle_watch_prunes_when_requested(monkeypatch):
    """The same fixture is deleted when ``--prune`` (with keep_days) is given."""
    _seed_old_battle()
    recent = _api_replay("watch-recent")
    now = int(time.time())
    recent["startTime"] = str(now)
    recent["endTime"] = str(now + 1)
    client = FakeWatchClient({"response": {"replays": [recent], "users": {}}})

    passes = _run_cmd_battle_watch(
        monkeypatch, client, _cmd_watch_args(prune=True, keep_days=1)
    )

    assert passes[0]["pruned"] == {"battles": 1, "comparisons": 0}
    with get_session_local()() as db:
        remaining = {
            row.source_record_id for row in db.query(BattleRecord).all()
        }
    assert remaining == {"watch-recent"}


def test_run_battle_watch_prune_skips_replays_older_than_cutoff():
    _create_account("Alice", "111")
    old = _api_replay("cutoff-old")
    old["startTime"] = "1000000000"
    old["endTime"] = "1000000001"
    recent = _api_replay("cutoff-recent")
    now = int(time.time())
    recent["startTime"] = str(now)
    recent["endTime"] = str(now + 1)
    client = FakeWatchClient(
        {"response": {"replays": [old, recent], "users": {}}}
    )

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena",),
        once=True,
        limit=10,
        keep_days=1,
        prune=True,
    )

    # ``fetched`` is pre-cutoff, ``filtered`` is what the cutoff dropped; the
    # old replay is never re-inserted.
    assert passes[0]["results"]["arena"]["fetched"] == 2
    assert passes[0]["results"]["arena"]["filtered"] == 1
    assert passes[0]["results"]["arena"]["inserted"] == 1
    assert passes[0]["pruned"] == {"battles": 0, "comparisons": 0}
    with get_session_local()() as db:
        remaining = {
            row.source_record_id for row in db.query(BattleRecord).all()
        }
    assert remaining == {"cutoff-recent"}


def test_run_battle_watch_survives_prune_error(monkeypatch, capsys):
    _create_account("Alice", "111")
    replay = _api_replay("watch-fail-prune")
    now = int(time.time())
    replay["startTime"] = str(now)
    replay["endTime"] = str(now + 1)
    client = FakeWatchClient({"response": {"replays": [replay]}})

    def boom(_cutoff):
        raise RuntimeError("prune unavailable")

    monkeypatch.setattr("hw_genie.commands.battle.prune_battles", boom)

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena",),
        once=True,
        limit=10,
        keep_days=1,
        prune=True,
    )

    assert passes[0]["results"]["arena"]["inserted"] == 1
    assert passes[0]["pruned"] is None
    assert passes[0]["prune_error"] == "prune unavailable"
    assert "prune failed" in capsys.readouterr().err


def test_run_battle_watch_prunes_when_one_type_fails():
    """A partial fetch failure must not block the pass's prune."""
    _create_account("Alice", "111")
    seeded = _api_replay("stale-1")
    seeded["startTime"] = "1000000000"
    seeded["endTime"] = "1000000001"
    import_battles(
        "Alice", parse_battle_get_response({"response": {"replays": [seeded]}})
    )
    grand = _api_replay("watch-grand")
    grand["type"] = "grand"
    now = int(time.time())
    grand["startTime"] = str(now)
    grand["endTime"] = str(now + 1)
    client = PartialFailureWatchClient(
        {"response": {"replays": [grand], "users": {}}}
    )

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena", "grand"),
        once=True,
        limit=5,
        keep_days=1,
        prune=True,
    )

    assert "error" in passes[0]["results"]["arena"]
    assert passes[0]["results"]["grand"]["inserted"] == 1
    # The grand fetch succeeded, so the global prune still runs.
    assert passes[0]["pruned"] == {"battles": 1, "comparisons": 0}
    assert "prune_skipped" not in passes[0]
    with get_session_local()() as db:
        remaining = {row.source_record_id for row in db.query(BattleRecord).all()}
    assert remaining == {"watch-grand"}


def test_run_battle_watch_skips_prune_when_all_types_fail():
    """No successful fetch means no prune: polling must not erase history."""
    _create_account("Alice", "111")
    seeded = _api_replay("keep-on-failure")
    seeded["startTime"] = "1000000000"
    seeded["endTime"] = "1000000001"
    import_battles(
        "Alice", parse_battle_get_response({"response": {"replays": [seeded]}})
    )

    passes = run_battle_watch(
        _ErrorWatchClient(),
        "Alice",
        types=("arena", "grand"),
        once=True,
        limit=5,
        keep_days=1,
        prune=True,
    )

    assert all("error" in result for result in passes[0]["results"].values())
    assert passes[0]["prune_skipped"] == "all battle types failed"
    assert passes[0]["pruned"] is None
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_parse_battle_types():
    assert parse_battle_types("arena,ga") == ("arena", "grand")
    assert parse_battle_types("grand,ga") == ("grand",)
    with pytest.raises(BattleLogError):
        parse_battle_types("arena,bogus")


@pytest.mark.parametrize(
    ("drop_first", "drop_second"),
    [(False, True), (True, True), (True, False)],
)
def test_ga_series_missing_ids_get_distinct_fallbacks(
    tmp_path, drop_first, drop_second
):
    _create_account("Alice", "111")
    first = _hwa_battle("g-1", battle_type="grand")
    second = _hwa_battle("g-2", battle_type="grand", order=1)
    if drop_first:
        first.pop("id")
    if drop_second:
        second.pop("id")
    path = tmp_path / "hwa.json.gz"
    _write_payload(
        path,
        {
            "arena_replays": {},
            "ga_replays": {"series-A": {"0": first, "1": second}},
        },
    )

    battles = list(iter_hwa_battles(path, types=("grand",)))
    ids = [battle.source_record_id for battle in battles]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    if drop_first:
        assert ids[0] == "series-A-0-1793075321-1234567890-0"
    else:
        assert ids[0] == "g-1"
    if drop_second:
        assert ids[1] == "series-A-1-1793075321-1234567890-1"
    else:
        assert ids[1] == "g-2"

    stats = import_hwa_file("Alice", path)
    assert stats.inserted == 2
    assert stats.duplicates == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2


def test_list_shaped_sections_are_supported(tmp_path):
    path = tmp_path / "hwa.json.gz"
    ga_without_id = _hwa_battle("unused", battle_type="grand")
    ga_without_id.pop("id")
    _write_payload(
        path,
        {
            "arena_replays": [_hwa_battle("list-a")],
            "ga_replays": [
                {"0": ga_without_id},
                {"0": _hwa_battle("list-g", battle_type="grand")},
            ],
        },
    )

    battles = list(iter_hwa_battles(path))

    assert [battle.battle_type for battle in battles] == [
        "arena",
        "grand",
        "grand",
    ]
    assert battles[0].source_record_id == "list-a"
    # Positional keys are prefixed so they cannot collide with object keys.
    assert battles[1].source_record_id.startswith("list-0-")
    assert battles[2].source_record_id == "list-g"


def test_duplicate_ids_in_one_file_are_skipped(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_payload(
        path,
        {
            "arena_replays": {},
            "ga_replays": {
                "series-dup": {
                    "0": _hwa_battle("dup-1", battle_type="grand"),
                    "1": _hwa_battle("dup-1", battle_type="grand", order=1),
                }
            },
        },
    )

    stats = import_hwa_file("Alice", path)

    assert stats.total == 2
    assert stats.inserted == 1
    assert stats.duplicates == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_malformed_hwa_record_is_reported_not_fatal(tmp_path):
    path = tmp_path / "hwa.json.gz"
    _write_payload(
        path,
        {
            "arena_replays": {
                "bad": {"id": "bad", "attackers": {}, "defenders": []},
                "good": _hwa_battle("good-1"),
            },
            "ga_replays": {},
        },
    )
    errors: list[str] = []

    battles = list(
        iter_hwa_battles(path, types=("arena",), on_error=errors.append)
    )

    assert [battle.source_record_id for battle in battles] == ["good-1"]
    assert len(errors) == 1


def test_hwa_and_api_lineup_keys_match(tmp_path):
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("a-1")])

    hwa = next(iter(iter_hwa_battles(path, types=("arena",))))
    api = parse_battle_get_response(
        {"response": {"replays": [_api_replay("api-1")]}}, battle_type="arena"
    )[0]

    assert hwa.attacker.lineup_key == api.attacker.lineup_key
    assert hwa.defender.lineup_key == api.defender.lineup_key
    assert hwa.battle_type == api.battle_type == "arena"


def test_api_import_upgrades_hwa_partial_row(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("shared-upgrade")])

    assert import_hwa_file("Alice", path).inserted == 1
    hwa_battle = next(iter(iter_hwa_battles(path, types=("arena",))))
    api_battle = parse_battle_get_response(
        {"response": {"replays": [_api_replay("shared-upgrade")]}},
        battle_type="arena",
    )[0]

    stats = import_battles("Alice", [api_battle])

    assert stats.upgraded == 1
    assert stats.inserted == 0
    assert stats.duplicates == 0
    with get_session_local()() as db:
        row = db.query(BattleRecord).filter(
            BattleRecord.source_record_id == "shared-upgrade"
        ).one()
        assert row.source == "api_import"
        assert row.completeness == "full"
        attacker_config = db.query(TeamConfig).filter(
            TeamConfig.id == row.attacker_config_id
        ).one()
        assert attacker_config.config_hash == api_battle.attacker.config_hash
        assert attacker_config.config_hash != hwa_battle.attacker.config_hash
        assert attacker_config.completeness == "full"


class PartialFailureWatchClient:
    def __init__(self, detail: dict):
        self.detail = detail
        self.calls: list[tuple[str, int, int]] = []

    def battle_get_by_type(self, battle_type, *, limit=50, offset=0):
        self.calls.append((battle_type, limit, offset))
        if battle_type == "arena":
            raise RuntimeError("arena endpoint down")
        return SimpleNamespace(is_success=True, detail=self.detail)

    def sleep(self) -> None:
        pass


def test_run_battle_watch_once_reports_partial_failure():
    _create_account("Alice", "111")
    grand = _api_replay("watch-grand")
    grand["type"] = "grand"
    client = PartialFailureWatchClient(
        {"response": {"replays": [grand], "users": {}}}
    )

    passes = run_battle_watch(
        client,
        "Alice",
        types=("arena", "grand"),
        once=True,
        limit=5,
        offset=10,
        keep_days=None,
    )

    results = passes[0]["results"]
    assert "error" in results["arena"]
    assert results["grand"]["inserted"] == 1
    assert client.calls == [("arena", 5, 10), ("grand", 5, 10)]


class _FakeSimClient:
    def __init__(self, detail: dict):
        self.detail = detail

    def battle_get_by_type(self, battle_type, *, limit=50, offset=0):
        return SimpleNamespace(is_success=True, detail=self.detail)

    def get_headers(self) -> dict[str, str]:
        return {}


class _FakeOracle:
    engine_name = "fake-oracle"

    def calc(self, battle: dict):
        from hw_genie.battle.engine import BattleEstimate

        return BattleEstimate(win=True, stars=3, progress=[])


def test_simulate_upgrades_hwa_partial_row_without_error(tmp_path):
    """An HWA partial row is upgraded, not treated as a failed import."""
    from hw_genie.commands.battle import run_battle_simulate

    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("shared-sim")])
    assert import_hwa_file("Alice", path).inserted == 1

    client = _FakeSimClient(
        {"response": {"replays": [_api_replay("shared-sim")]}}
    )
    comparisons = run_battle_simulate(
        client, "Alice", battle_type="arena", oracle=_FakeOracle()
    )

    assert [comparison.battle_id for comparison in comparisons] == ["shared-sim"]
    with get_session_local()() as db:
        observed = (
            db.query(BattleRecord).filter(BattleRecord.source != "sim").one()
        )
        assert observed.source == "api_import"
        assert observed.completeness == "full"
        sim = db.query(BattleRecord).filter(BattleRecord.source == "sim").one()
        assert sim.source_record_id == "shared-sim"
        assert db.query(BattleComparison).count() == 1


def _ids_only_api_replay(battle_id: str) -> dict:
    replay = _api_replay(battle_id)
    for team in replay["attackers"].values():
        team.pop("hp", None)
    for team in replay["defenders"][0].values():
        team.pop("hp", None)
    return replay


def test_ids_only_api_replay_does_not_replace_hwa_partial_row(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("keep-hwa")])
    assert import_hwa_file("Alice", path).inserted == 1

    ids_only = parse_battle_get_response(
        {"response": {"replays": [_ids_only_api_replay("keep-hwa")]}},
        battle_type="arena",
    )[0]
    assert ids_only.completeness == "ids_only"

    stats = import_battles("Alice", [ids_only])

    assert stats.duplicates == 1
    assert stats.upgraded == 0
    assert stats.inserted == 0
    with get_session_local()() as db:
        row = db.query(BattleRecord).one()
        assert row.source == "hwa_import"
        assert row.completeness == "partial"


def test_upgrade_keeps_original_owner_and_viewer_role(tmp_path):
    _create_account("Alice", "111")
    _create_account("Bob", "222")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("bob-partial", user="999", defender="222")])
    assert import_hwa_file("Alice", path).inserted == 1
    with get_session_local()() as db:
        bob_id = db.query(Account).filter(Account.alias == "Bob").one().id
        before = db.query(BattleRecord).one()
        assert before.account_id == bob_id
        assert before.viewer_role == "defender"

    api = parse_battle_get_response(
        {"response": {"replays": [_api_replay("bob-partial")]}},
        battle_type="arena",
    )[0]
    stats = import_battles("Alice", [api])

    assert stats.upgraded == 1
    with get_session_local()() as db:
        row = db.query(BattleRecord).one()
        assert row.source == "api_import"
        assert row.account_id == bob_id
        assert row.viewer_role == "defender"


def test_import_batch_handles_new_upgrade_and_duplicate_together(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("upgrade-me")])
    assert import_hwa_file("Alice", path).inserted == 1
    prior = parse_battle_get_response(
        {"response": {"replays": [_api_replay("already-api")]}},
        battle_type="arena",
    )[0]
    assert import_battles("Alice", [prior]).inserted == 1

    batch = parse_battle_get_response(
        {
            "response": {
                "replays": [
                    _api_replay("upgrade-me"),
                    _api_replay("already-api"),
                    _api_replay("brand-new"),
                ]
            }
        },
        battle_type="arena",
    )
    stats = import_battles("Alice", batch)

    assert stats.inserted == 1
    assert stats.upgraded == 1
    assert stats.duplicates == 1
    with get_session_local()() as db:
        sources = {
            row.source_record_id: row.source for row in db.query(BattleRecord)
        }
        assert sources == {
            "upgrade-me": "api_import",
            "already-api": "api_import",
            "brand-new": "api_import",
        }


def test_hwa_bulk_failure_falls_back_to_per_battle(monkeypatch, tmp_path):
    import hw_genie.core.hwa_log as hwa_log

    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("bulk-1"), _hwa_battle("bulk-2")])

    calls: list = []

    def _boom(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("bulk exploded")

    monkeypatch.setattr(hwa_log, "bulk_import_battles", _boom)
    stats = import_hwa_file("Alice", path)

    assert calls, "bulk path should have been attempted"
    assert stats.inserted == 2
    assert stats.duplicates == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2


def test_ga_series_container_with_id_iterates_sub_battles(tmp_path):
    path = tmp_path / "hwa.json.gz"
    _write_payload(
        path,
        {
            "arena_replays": {},
            "ga_replays": {
                "series-1": {
                    "id": "series-1",
                    "0": _hwa_battle("g-inner", battle_type="grand"),
                }
            },
        },
    )

    battles = list(iter_hwa_battles(path, types=("grand",)))

    assert [battle.source_record_id for battle in battles] == ["g-inner"]


def test_ga_fallback_ids_depend_on_content(tmp_path):
    first = _hwa_battle("unused", battle_type="grand")
    first.pop("id")
    second = dict(first)
    second["startTime"] = "1793075399"
    second["seed"] = "999"

    ids: list[str] = []
    for name, record in (("a", first), ("b", second)):
        path = tmp_path / f"{name}.json.gz"
        _write_payload(
            path,
            {"arena_replays": {}, "ga_replays": {"series-A": {"0": record}}},
        )
        ids.append(
            next(iter(iter_hwa_battles(path, types=("grand",)))).source_record_id
        )

    assert ids[0] != ids[1]
    assert ids[0].startswith("series-A-0-1793075321-1234567890-")
    assert ids[1].startswith("series-A-0-1793075399-999-")


def test_malformed_epoch_does_not_drop_the_record(tmp_path):
    battle = _hwa_battle("epoch-bad")
    battle["startTime"] = str(10**20)
    battle["dnow"] = "1e400"
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[battle])

    before = datetime.now(timezone.utc).replace(tzinfo=None)
    parsed = next(iter(iter_hwa_battles(path, types=("arena",))))
    after = datetime.now(timezone.utc).replace(tzinfo=None)

    assert parsed.source_record_id == "epoch-bad"
    # Both timestamps are unusable, so the import time ("now") is used; bound
    # it by the call instead of only checking the type.
    assert before <= parsed.occurred_at <= after


def test_hwa_dnow_milliseconds_fills_missing_start_time(tmp_path):
    battle = _hwa_battle("dnow-ok")
    battle.pop("startTime")
    battle["dnow"] = 1793075321000
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[battle])

    parsed = next(iter(iter_hwa_battles(path, types=("arena",))))

    assert parsed.occurred_at == datetime(2026, 10, 27, 4, 28, 41)


def test_empty_and_missing_sections_yield_nothing(tmp_path):
    empty = tmp_path / "empty.json.gz"
    _write_payload(empty, {"arena_replays": {}, "ga_replays": {}})
    assert list(iter_hwa_battles(empty)) == []

    missing = tmp_path / "missing.json.gz"
    _write_payload(missing, {"users": {}})
    assert list(iter_hwa_battles(missing)) == []


def _import_hwa_args(**overrides) -> SimpleNamespace:
    values = {
        "account": "Alice",
        "source": "snapshot.json.gz",
        "types": "arena",
        "limit": None,
        "batch_size": 500,
        "dry_run": False,
        "json": True,
        "no_sync": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_sync_replica_quiet_is_silent_on_success(monkeypatch, capsys):
    from hw_genie import main as cli
    import hw_genie.core.database as database

    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")

    class Raw:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def push(self) -> None:
            self.calls.append("push")

        def pull(self) -> None:
            self.calls.append("pull")

    raw = Raw()

    class Conn:
        connection = SimpleNamespace(dbapi_connection=raw)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Engine:
        def connect(self):
            return Conn()

    engine = Engine()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)

    assert cli._sync_replica(quiet=True) is True
    assert raw.calls == ["push", "pull"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    assert cli._sync_replica(quiet=False) is True
    assert raw.calls == ["push", "pull", "push", "pull"]
    assert "Local replica synced" in capsys.readouterr().out


def test_sync_replica_quiet_failure_reports_masked_detail_on_stderr(
    monkeypatch, capsys
):
    from hw_genie import main as cli
    import hw_genie.core.database as database

    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")

    class BrokenEngine:
        def connect(self):
            raise RuntimeError("remote down")

    engine = BrokenEngine()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)

    assert cli._sync_replica(quiet=True) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Sync failed" in captured.err
    assert "remote down" in captured.err

    assert cli._sync_replica(quiet=False) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Sync failed" in captured.err
    assert "remote down" in captured.err


def test_sync_replica_failure_state_is_masked_cleared_and_thread_local(
    monkeypatch, capsys
):
    import threading

    from hw_genie import main as cli
    import hw_genie.core.database as database

    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    engine = object()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)
    state = {"fail": True}

    def fake_sync(*args, **kwargs):
        if state["fail"]:
            raise RuntimeError(
                "failed https://user:SECRET_USER@host.turso.io?auth_token=SECRET_QUERY"
            )
        return True

    monkeypatch.setattr(database, "sync_engine_once", fake_sync)

    assert cli._sync_replica(quiet=True) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "SECRET_USER" not in captured.err
    assert "SECRET_QUERY" not in captured.err
    stored = getattr(cli._sync_failure_state, "last_failure", None)
    assert isinstance(stored, str)
    assert "SECRET" not in stored
    consumed = cli.consume_sync_replica_failure()
    assert isinstance(consumed, str)
    assert "SECRET" not in consumed
    assert "Sync failed" in consumed
    assert cli.consume_sync_replica_failure() is None

    assert cli._sync_replica(quiet=True) is False
    seen_in_thread: list[object] = []

    def worker():
        seen_in_thread.append(cli.consume_sync_replica_failure())

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert seen_in_thread == [None]
    assert cli.consume_sync_replica_failure() is not None

    assert cli._sync_replica(quiet=True) is False
    state["fail"] = False
    assert cli._sync_replica(quiet=True) is True
    assert cli.consume_sync_replica_failure() is None


def test_sync_replica_clears_failure_state_before_ensure_env_loaded(monkeypatch):
    from hw_genie import main as cli
    import hw_genie.core.database as database

    cli._sync_failure_state.last_failure = "previous failure"

    def boom():
        raise RuntimeError("env load failed")

    monkeypatch.setattr(database, "ensure_env_loaded", boom)
    with pytest.raises(RuntimeError, match="env load failed"):
        cli._sync_replica(quiet=True)
    assert getattr(cli._sync_failure_state, "last_failure", None) is None
    assert cli.consume_sync_replica_failure() is None


def test_sync_replica_existing_rebuild_command_not_duplicated(
    monkeypatch, capsys
):
    from hw_genie import main as cli
    import hw_genie.core.database as database

    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    engine = object()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)

    def boom(*args, **kwargs):
        raise RuntimeError(
            "database disk image is malformed; use hw-genie sync --rebuild manually"
        )

    monkeypatch.setattr(database, "sync_engine_once", boom)

    assert cli._sync_replica(quiet=True) is False
    captured = capsys.readouterr()
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert captured.err.count("Rebuild it with") == 0
    assert "plain local SQLite" not in captured.err


def test_sync_replica_real_sync_engine_corrupt_guidance_once(monkeypatch, capsys):
    from sqlalchemy.engine.url import make_url

    from hw_genie import main as cli
    import hw_genie.core.database as database

    class Raw:
        @staticmethod
        def push():
            raise database.TursoError(
                "freelist leaf page 13406 is in use by a b-tree"
            )

        @staticmethod
        def pull():
            raise database.TursoError(
                "freelist leaf page 13406 is in use by a b-tree"
            )

    class Conn:
        connection = SimpleNamespace(dbapi_connection=Raw())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Engine:
        url = make_url("sqlite+turso_sync:////tmp/replica.db")

        def connect(self):
            return Conn()

    engine = Engine()
    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)

    assert cli._sync_replica(quiet=True) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "appears corrupt" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "plain local SQLite" not in captured.err


@pytest.mark.parametrize("exc_cls", ["CorruptReplicaError", "StaleReplicaError"])
def test_sync_replica_quiet_failure_reports_replica_recovery(
    monkeypatch, capsys, exc_cls
):
    from hw_genie import main as cli
    import hw_genie.core.database as database

    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    engine = object()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)
    exc_type = getattr(database, exc_cls)

    def boom(*args, **kwargs):
        raise exc_type("local Turso Sync replica failure")

    monkeypatch.setattr(database, "sync_engine_once", boom)

    assert cli._sync_replica(quiet=True) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "local Turso Sync replica failure" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "plain local SQLite" not in captured.err


@pytest.mark.parametrize(
    ("exc_name", "message"),
    [
        (
            "CorruptReplicaError",
            "local Turso Sync replica appears corrupt (database disk image is malformed).",
        ),
        (
            "StaleReplicaError",
            "local Turso Sync replica is stale: its WAL cannot be checkpointed.",
        ),
    ],
)
def test_import_hwa_no_sync_battle_reports_replica_recovery_once(
    monkeypatch, capsys, tmp_path, exc_name, message
):
    import hw_genie.core.database as database
    from hw_genie.commands import battle as battle_mod
    from hw_genie.core.hwa_log import HwaImportStats

    path = tmp_path / "snapshot.json.gz"
    path.write_bytes(b"placeholder")
    monkeypatch.setattr(
        battle_mod,
        "import_hwa_file",
        lambda *args, **kwargs: HwaImportStats(inserted=1, total=1),
    )
    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    engine = object()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)
    exc_type = getattr(database, exc_name)

    def boom(*args, **kwargs):
        raise exc_type(message)

    monkeypatch.setattr(database, "sync_engine_once", boom)

    stats = battle_mod.run_battle_import_hwa(
        "Alice",
        str(path),
        types=("arena",),
        no_sync=True,
        as_json=True,
    )

    assert stats.inserted == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["inserted"] == 1
    assert captured.err.count(message) == 1
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "plain local SQLite" not in captured.err
    assert "replica sync failed" not in captured.err


def test_import_hwa_no_sync_battle_real_sync_engine_corrupt_once(
    monkeypatch, capsys, tmp_path
):
    from sqlalchemy.engine.url import make_url

    import hw_genie.core.database as database
    from hw_genie.commands import battle as battle_mod
    from hw_genie.core.hwa_log import HwaImportStats

    class Raw:
        @staticmethod
        def push():
            raise database.TursoError(
                "freelist leaf page 13406 is in use by a b-tree"
            )

        @staticmethod
        def pull():
            raise database.TursoError(
                "freelist leaf page 13406 is in use by a b-tree"
            )

    class Conn:
        connection = SimpleNamespace(dbapi_connection=Raw())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Engine:
        url = make_url("sqlite+turso_sync:////tmp/replica.db")

        def connect(self):
            return Conn()

    path = tmp_path / "snapshot.json.gz"
    path.write_bytes(b"placeholder")
    monkeypatch.setattr(
        battle_mod,
        "import_hwa_file",
        lambda *args, **kwargs: HwaImportStats(inserted=1, total=1),
    )
    engine = Engine()
    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)

    stats = battle_mod.run_battle_import_hwa(
        "Alice",
        str(path),
        types=("arena",),
        no_sync=True,
        as_json=True,
    )

    assert stats.inserted == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["inserted"] == 1
    assert "appears corrupt" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "plain local SQLite" not in captured.err
    assert "replica sync failed" not in captured.err


def test_import_hwa_json_no_sync_keeps_stdout_clean(monkeypatch, capsys):
    from hw_genie import main as cli

    def _fake_run(alias, source, **kwargs):
        print(json.dumps({"inserted": 1}))
        return SimpleNamespace()

    monkeypatch.setattr(
        "hw_genie.commands.battle.run_battle_import_hwa", _fake_run
    )
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")
    sync_calls: list[bool] = []

    def _sync(quiet: bool = False) -> bool:
        sync_calls.append(quiet)
        return False

    monkeypatch.setattr(cli, "_sync_replica", _sync)
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

    cli.cmd_battle_import_hwa(_import_hwa_args())

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"inserted": 1}
    # The handler no longer owns the terminal sync: run_battle_import_hwa does,
    # so a stubbed import must not sync from the CLI layer.
    assert sync_calls == []
    assert captured.err == ""


def test_import_hwa_no_sync_syncs_once_quietly_after_import(
    monkeypatch, capsys, tmp_path
):
    from hw_genie import main as cli
    from hw_genie.commands import battle as battle_mod
    from hw_genie.core.hwa_log import HwaImportStats

    path = tmp_path / "snapshot.json.gz"
    path.write_bytes(b"placeholder")
    monkeypatch.setattr(
        battle_mod,
        "import_hwa_file",
        lambda *args, **kwargs: HwaImportStats(inserted=1, total=1),
    )
    sync_calls: list[bool] = []

    def _sync(quiet: bool = False) -> bool:
        sync_calls.append(quiet)
        return False

    monkeypatch.setattr(cli, "_sync_replica", _sync)
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

    stats = battle_mod.run_battle_import_hwa(
        "Alice",
        str(path),
        types=("arena",),
        no_sync=True,
        as_json=True,
    )

    assert stats.inserted == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["inserted"] == 1
    assert sync_calls == [True]
    assert captured.err.count("replica sync failed") == 1
    assert "hw-genie sync --rebuild" not in captured.err


def test_cmd_battle_import_hwa_propagates_battle_log_error(monkeypatch, capsys):
    """BattleLogError はハンドラで握り潰されずそのまま伝播する。"""
    from hw_genie import main as cli

    def _fail_run(alias, source, **kwargs):
        raise BattleLogError("import exploded")

    monkeypatch.setattr(
        "hw_genie.commands.battle.run_battle_import_hwa", _fail_run
    )
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")

    with pytest.raises(BattleLogError, match="import exploded"):
        cli.cmd_battle_import_hwa(_import_hwa_args())

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_cmd_battle_import_hwa_propagates_oserror(monkeypatch):
    """OSError はハンドラで捕捉されず伝播する（main() の汎用ハンドラで exit 1）。"""
    from hw_genie import main as cli

    def _fail_run(alias, source, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(
        "hw_genie.commands.battle.run_battle_import_hwa", _fail_run
    )
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")

    with pytest.raises(OSError, match="disk gone"):
        cli.cmd_battle_import_hwa(_import_hwa_args())


class _ErrorWatchClient:
    def battle_get_by_type(self, *args, **kwargs):
        raise RuntimeError("endpoint down")

    def sleep(self) -> None:
        pass


def test_watch_once_all_errors_raises_cli_error(monkeypatch, capsys):
    from hw_genie import main as cli

    session_calls: list[tuple] = []

    def _ensure_session(args, account=None):
        session_calls.append((args, account))
        return {}

    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(cli, "_ensure_session", _ensure_session)
    monkeypatch.setattr(cli, "HWClient", lambda headers: _ErrorWatchClient())

    args = SimpleNamespace(
        account="Alice",
        types="arena,grand",
        interval=1,
        limit=5,
        offset=0,
        once=True,
        json=True,
    )
    from hw_genie.core.client import HWCliError

    with pytest.raises(HWCliError, match="battle watch reported errors in final pass"):
        cli.cmd_battle_watch(args)

    assert session_calls == [(args, "Alice")]
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["results"]) == {"arena", "grand"}
    assert all("error" in result for result in payload["results"].values())


def test_import_hwa_since_filters_old(tmp_path):
    _create_account("Alice", "111")
    old = _hwa_battle("old-1")
    old["startTime"] = str(
        int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    )
    new = _hwa_battle("new-1")
    new["startTime"] = str(
        int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp())
    )
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[old, new])

    stats = import_hwa_file(
        "Alice",
        path,
        since=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )

    assert stats.total == 2
    assert stats.filtered == 1
    assert stats.inserted == 1
    with get_session_local()() as db:
        ids = [
            row.source_record_id
            for row in db.query(BattleRecord).all()
        ]
    assert ids == ["new-1"]


def test_import_hwa_offset_limit_paginates(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(
        path,
        arena=[
            _hwa_battle("page-1"),
            _hwa_battle("page-2"),
            _hwa_battle("page-3"),
        ],
    )

    stats = import_hwa_file("Alice", path, offset=1, limit=1)

    assert stats.inserted == 1
    with get_session_local()() as db:
        ids = [
            row.source_record_id
            for row in db.query(BattleRecord).all()
        ]
    assert ids == ["page-2"]


@pytest.mark.parametrize(
    ("batch_size", "expected_batches"),
    [(1, [1, 1, 1]), (2, [2, 1])],
)
def test_import_hwa_file_flushes_intermediate_batches(
    monkeypatch, tmp_path, batch_size, expected_batches
):
    """A full buffer is flushed while the snapshot is still being streamed."""
    import hw_genie.core.hwa_log as hwa_log

    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(
        path,
        arena=[
            _hwa_battle("batch-1"),
            _hwa_battle("batch-2"),
            _hwa_battle("batch-3"),
        ],
    )

    yielded = {"n": 0}
    original_iter = hwa_log.iter_hwa_battles

    def counting_iter(*args, **kwargs):
        for battle in original_iter(*args, **kwargs):
            yielded["n"] += 1
            yield battle

    original = hwa_log.bulk_import_battles
    flushes: list[tuple[int, int]] = []

    def spy(alias, battles, **kwargs):
        batch = list(battles)
        # Record how many battles the file had yielded when this flush ran.
        flushes.append((len(batch), yielded["n"]))
        return original(alias, batch, **kwargs)

    monkeypatch.setattr(hwa_log, "iter_hwa_battles", counting_iter)
    monkeypatch.setattr(hwa_log, "bulk_import_battles", spy)
    stats = import_hwa_file("Alice", path, batch_size=batch_size)

    assert [size for size, _ in flushes] == expected_batches
    # The first flush happens before the stream is drained (a read-all-then-
    # import design would report all 3), and it holds exactly what it read.
    assert flushes[0][1] < 3
    assert flushes[0][1] == flushes[0][0]
    assert stats.inserted == 3
    assert stats.duplicates == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 3


def test_upgrade_failure_keeps_the_hwa_row(monkeypatch, tmp_path):
    """A failed HWA->API upgrade rolls back and keeps the partial row."""
    from hw_genie.core import battle_log

    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("rollback-me")])
    assert import_hwa_file("Alice", path).inserted == 1

    original = battle_log._upsert_team

    def fail_full_upsert(db, team, cache):
        if team.completeness == "full":
            raise RuntimeError("team upsert failed")
        return original(db, team, cache)

    monkeypatch.setattr(battle_log, "_upsert_team", fail_full_upsert)

    api = parse_battle_get_response(
        {"response": {"replays": [_api_replay("rollback-me")]}},
        battle_type="arena",
    )[0]
    stats = import_battles("Alice", [api])

    assert stats.skipped == 1
    assert stats.upgraded == 0
    assert stats.inserted == 0
    assert stats.errors
    with get_session_local()() as db:
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "rollback-me")
            .one()
        )
        assert row.source == "hwa_import"
        assert row.completeness == "partial"


def _truncated_snapshot(tmp_path):
    """A snapshot cut in the middle of ``arena_replays``.

    The gzip container stays valid so the failure comes from the JSON stream
    itself: the reader yields the entries that did parse and only then raises,
    which is the mid-stream path the rollback tests must exercise.
    """
    path = tmp_path / "truncated.json.gz"
    _write_hwa(path, arena=[_hwa_battle(f"cut-{index}") for index in range(20)])
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        text = handle.read()
    cutoff = text.index('"cut-10":')
    path.write_bytes(gzip.compress(text[:cutoff].encode()))
    return path


def test_truncated_hwa_snapshot_raises_battle_log_error(tmp_path):
    """A map-shaped section cut short must not look like an empty/short file."""
    path = _truncated_snapshot(tmp_path)

    seen = 0
    with pytest.raises(BattleLogError):
        for _battle in iter_hwa_battles(path, types=("arena",)):
            seen += 1
    # The truncation must hit mid-stream: a parser that rejected the file before
    # yielding anything would never exercise the rollback path below.
    assert seen > 0


def test_truncated_hwa_snapshot_aborts_import_without_partial_rows(tmp_path):
    """The rows streamed before the damage must not be committed silently."""
    _create_account("Alice", "111")
    path = _truncated_snapshot(tmp_path)

    with pytest.raises(BattleLogError):
        import_hwa_file("Alice", path)

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0


def test_non_gzip_hwa_snapshot_raises_battle_log_error(tmp_path):
    path = tmp_path / "not-gzip.json.gz"
    path.write_bytes(b'{"arena_replays": {}}')

    with pytest.raises(BattleLogError):
        list(iter_hwa_battles(path, types=("arena",)))


def test_upgrade_keeps_hwa_values_the_api_omits(tmp_path):
    """``win`` / ``stars`` / version / end time survive a sparse API replay."""
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("preserve-1")])
    assert import_hwa_file("Alice", path).inserted == 1

    api = _api_replay("preserve-1")
    api.pop("endTime")
    for key in ("win", "stars", "serverVersion"):
        api["result"].pop(key)
    battle = parse_battle_get_response(
        {"response": {"replays": [api]}}, battle_type="arena"
    )[0]
    assert battle.completeness == "full"

    stats = import_battles("Alice", [battle])

    assert stats.upgraded == 1
    with get_session_local()() as db:
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "preserve-1")
            .one()
        )
        assert row.source == "api_import"
        assert row.win is True
        assert row.stars == 3
        assert row.game_version == "298"
        assert row.ended_at == datetime(2026, 10, 27, 4, 28, 42)
        assert row.occurred_at == datetime(2026, 10, 27, 4, 28, 41)


def test_upgrade_overwrites_values_the_api_carries(tmp_path):
    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("overwrite-1")])
    assert import_hwa_file("Alice", path).inserted == 1

    api = _api_replay("overwrite-1", win=False)
    api["result"]["stars"] = 1
    api["result"]["serverVersion"] = 299
    api["endTime"] = "1793080000"
    battle = parse_battle_get_response(
        {"response": {"replays": [api]}}, battle_type="arena"
    )[0]

    stats = import_battles("Alice", [battle])

    assert stats.upgraded == 1
    with get_session_local()() as db:
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "overwrite-1")
            .one()
        )
        assert row.source == "api_import"
        assert row.win is False
        assert row.stars == 1
        assert row.game_version == "299"
        assert row.ended_at == datetime.fromtimestamp(
            1793080000, tz=timezone.utc
        ).replace(tzinfo=None)


def test_upgrade_defender_failure_rolls_back_attacker_config(monkeypatch, tmp_path):
    """A defender failure must also undo the attacker config already inserted."""
    from hw_genie.core import battle_log

    _create_account("Alice", "111")
    path = tmp_path / "hwa.json.gz"
    _write_hwa(path, arena=[_hwa_battle("defender-rollback")])
    assert import_hwa_file("Alice", path).inserted == 1
    with get_session_local()() as db:
        # Baseline: the HWA importer stored two partial configs (5 heroes each).
        assert db.query(TeamConfig).count() == 2
        assert db.query(TeamConfigHero).count() == 10

    original = battle_log._upsert_team
    calls = {"n": 0}

    def fail_on_defender(db, team, cache):
        calls["n"] += 1
        if calls["n"] == 2:  # attacker succeeded, defender fails
            raise RuntimeError("defender upsert failed")
        return original(db, team, cache)

    monkeypatch.setattr(battle_log, "_upsert_team", fail_on_defender)

    api = parse_battle_get_response(
        {"response": {"replays": [_api_replay("defender-rollback")]}},
        battle_type="arena",
    )[0]
    stats = import_battles("Alice", [api])

    assert stats.skipped == 1
    assert stats.upgraded == 0
    assert stats.inserted == 0
    assert stats.errors
    with get_session_local()() as db:
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "defender-rollback")
            .one()
        )
        assert row.source == "hwa_import"
        assert row.completeness == "partial"
        # The attacker's full config and its hero rows were rolled back too.
        assert db.query(TeamConfig).count() == 2
        assert db.query(TeamConfigHero).count() == 10
