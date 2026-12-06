"""Tests for the battle log corpus (hashing, parsing, import, stats)."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from hw_genie.core import battle_log
from hw_genie.core.battle_log import (
    BattleLogError,
    ImportStats,
    build_team,
    bulk_import_battles,
    compare_result,
    delete_stale_sim_seeds,
    import_battles,
    lineup_key_from_ids,
    parse_battle_get_response,
    parse_battle_replays,
    prune_battles,
    query_matchups,
    query_plans,
    upsert_simulation,
    wilson_lower_bound,
)
from hw_genie.core.client import ApiAction, HWClient
from hw_genie.core.database import (
    BattleComparison,
    BattleRecord,
    TeamConfig,
    TeamConfigHero,
    get_session_local,
)

from .factories import (
    create_account as _create_account,
    hero as _hero,
    pet as _pet,
    replay as _replay,
    team as _team,
)


def test_lineup_key_ignores_stats_but_config_hash_does_not():
    base = {"1": _hero(1), "2": _hero(2), "3": _hero(3), "4": _hero(4), "5": _hero(5), "6001": _pet()}
    stronger = {k: dict(v) for k, v in base.items()}
    stronger["1"]["hp"] = 99999
    stronger["1"]["power"] = 99999

    a = build_team(base, banner_id=2)
    b = build_team(stronger, banner_id=2)

    assert a.lineup_key == b.lineup_key
    assert a.config_hash != b.config_hash


def test_lineup_key_includes_order_pet_and_banner():
    h1, h2, h3, h4, h5 = (_hero(i) for i in range(1, 6))
    in_order = {"1": h1, "2": h2, "3": h3, "4": h4, "5": h5, "6001": _pet()}
    swapped = {"2": h2, "1": h1, "3": h3, "4": h4, "5": h5, "6001": _pet()}

    assert build_team(in_order, 2).lineup_key != build_team(swapped, 2).lineup_key
    assert build_team(in_order, 2).lineup_key != build_team(in_order, 3).lineup_key

    other_pet = dict(in_order)
    other_pet["6001"] = _pet(6002)
    assert build_team(in_order, 2).lineup_key != build_team(other_pet, 2).lineup_key


def test_parse_battle_get_response():
    # Every asserted value is passed explicitly; the factory defaults the test
    # does not care about (banner, endTime) stay implicit.
    detail = {
        "response": {
            "replays": [
                _replay(
                    stars=3,
                    attacker_id="111",
                    defender_id="222",
                    game_version=298,
                    start_time="1793075321",
                    seed=1234567890,
                    heroes=_team([1, 2, 3, 4, 5], 6001),
                    defender=_team([11, 12, 13, 14, 15], 6002),
                )
            ],
            "users": {},
        }
    }
    parsed = parse_battle_get_response(detail)

    assert len(parsed) == 1
    battle = parsed[0]
    assert battle.battle_type == "arena"
    assert battle.win is True
    assert battle.stars == 3
    assert battle.game_version == "298"
    assert battle.seed == 1234567890
    assert battle.attacker_player_id == "111"
    assert battle.defender_player_id == "222"
    assert battle.attacker.heroes_summary == "1,2,3,4,5"
    assert battle.defender.heroes_summary == "11,12,13,14,15"
    assert len(battle.matchup_key) == 64


def test_import_is_idempotent_and_builds_stats():
    _create_account()
    parsed = parse_battle_get_response({"response": {"replays": [_replay()], "users": {}}})

    first = import_battles("Alice", parsed)
    assert first.inserted == 1
    assert first.duplicates == 0
    assert first.team_configs_inserted == 2

    second = import_battles("Alice", parsed)
    assert second.inserted == 0
    assert second.duplicates == 1

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1
        assert db.query(TeamConfig).count() == 2

    rows = query_matchups(account_alias="Alice")
    assert len(rows) == 1
    assert rows[0].battles == 1
    assert rows[0].wins == 1
    assert rows[0].win_rate == 1.0
    assert rows[0].defender_player_id == "222"


def test_dry_run_does_not_write():
    _create_account()
    parsed = parse_battle_get_response({"response": {"replays": [_replay()], "users": {}}})

    stats = import_battles("Alice", parsed, dry_run=True)
    assert stats.inserted == 1

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0
        assert db.query(TeamConfig).count() == 0


def test_stats_aggregate_win_rate():
    _create_account()
    replays = [
        _replay(battle_id="2001", win=True),
        _replay(battle_id="2002", win=False),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays, "users": {}}})
    import_battles("Alice", parsed)

    rows = query_matchups(account_alias="Alice", by="matchup")
    assert len(rows) == 1
    assert rows[0].battles == 2
    assert rows[0].wins == 1
    assert rows[0].win_rate == 0.5


def test_parse_titan_arena_replay_without_effects():
    replay = _replay(battle_id="3001")
    replay["type"] = "titan_arena"
    replay["effects"] = []
    replay["attackers"] = {str(4000 + i): _hero(4000 + i) for i in range(5)}
    replay["defenders"] = [{str(4100 + i): _hero(4100 + i) for i in range(5)}]

    parsed = parse_battle_get_response({"response": {"replays": [replay], "users": []}})

    assert len(parsed) == 1
    assert parsed[0].battle_type == "titan_arena"
    assert parsed[0].attacker.banner_id is None
    assert parsed[0].attacker.heroes_summary == "4000,4001,4002,4003,4004"


def test_battle_get_by_type_payload(monkeypatch):
    client = HWClient(headers={"x-auth-token": "test"})
    captured: dict = {}

    def fake_call(payload, **_kwargs):
        captured["payload"] = payload
        return MagicMock(is_success=True, detail={})

    monkeypatch.setattr(client, "call", fake_call)
    client.battle_get_by_type("arena", limit=5, offset=10)

    call = captured["payload"]["calls"][0]
    assert call["name"] == ApiAction.BATTLE_GET_BY_TYPE
    assert call["args"] == {"type": "arena", "limit": 5, "offset": 10}


def test_lineup_key_from_ids_matches_build_team():
    team = _team([1, 2, 3, 4, 5], 6001)
    built = build_team(team, banner_id=2)
    assert lineup_key_from_ids([1, 2, 3, 4, 5], 6001, 2) == built.lineup_key


def test_lineup_key_from_ids_normalizes_zero_pet_and_banner():
    base = lineup_key_from_ids([1, 2, 3, 4, 5], None, None)
    assert lineup_key_from_ids([1, 2, 3, 4, 5], 0, 0) == base
    # Negative ids are the same "absent" sentinel.
    assert lineup_key_from_ids([1, 2, 3, 4, 5], -1, -1) == base


def test_wilson_lower_bound_penalizes_small_samples():
    assert wilson_lower_bound(0, 0) == 0.0
    assert wilson_lower_bound(1, 1) < 0.5
    assert wilson_lower_bound(10, 10) > wilson_lower_bound(3, 3)


@pytest.mark.parametrize(
    ("wins", "battles", "expected"),
    [
        (1, 1, 0.20654329147389294),
        (10, 10, 0.7224598312333834),
        (8, 10, 0.49015684672072346),
    ],
)
def test_wilson_lower_bound_matches_closed_form(wins, battles, expected):
    assert wilson_lower_bound(wins, battles) == pytest.approx(expected)


def test_query_plans_prefers_same_defender_tier():
    _create_account()
    replays = [
        _replay(battle_id="3001", win=True),
        _replay(battle_id="3002", win=True),
        _replay(battle_id="3003", win=True),
        _replay(battle_id="3004", win=True, defender_id="333"),
        _replay(battle_id="3005", win=True, heroes=_team([6, 7, 8, 9, 10], 6003)),
        _replay(battle_id="3006", win=True, heroes=_team([6, 7, 8, 9, 10], 6003)),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays, "users": {}}})
    import_battles("Alice", parsed)

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    plans = query_plans(
        defender_lineup_key=key,
        defender_id="222",
        min_samples=3,
        min_win_rate=1.0,
    )

    assert plans[0].heroes_summary == "1,2,3,4,5"
    assert plans[0].tier == "same_defender"
    assert plans[0].battles == 3
    assert plans[0].recommended is True

    weak = next(plan for plan in plans if plan.heroes_summary == "6,7,8,9,10")
    assert weak.tier == "same_defender"
    assert weak.battles == 2
    assert weak.recommended is False


def test_query_plans_uses_latest_observed_favor():
    _create_account()
    old = _replay(battle_id="7001")
    new = _replay(battle_id="7002")
    old["startTime"] = "1793075300"
    new["startTime"] = "1793075400"
    for hero_id in range(1, 6):
        old["attackers"][str(hero_id)]["favorPetId"] = 6002
        new["attackers"][str(hero_id)]["favorPetId"] = 6011
    parsed = parse_battle_get_response(
        {"response": {"replays": [old, new], "users": {}}}
    )
    import_battles("Alice", parsed)

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    plans = query_plans(
        defender_lineup_key=key,
        defender_id="222",
        min_samples=1,
    )

    plan = next(p for p in plans if p.heroes_summary == "1,2,3,4,5")
    assert plan.favor == {hero_id: 6011 for hero_id in range(1, 6)}


def test_query_plans_tier_filter_runs_before_limit():
    _create_account()
    replays = [
        _replay(battle_id="7101", win=True),
        *[
            _replay(
                battle_id=f"71{i:02d}",
                win=True,
                defender_id="333",
                heroes=_team([6, 7, 8, 9, 10], 6003),
            )
            for i in range(2, 7)
        ],
    ]
    parsed = parse_battle_get_response(
        {"response": {"replays": replays, "users": {}}}
    )
    import_battles("Alice", parsed)

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    unfiltered = query_plans(
        defender_lineup_key=key,
        defender_id="222",
        min_samples=1,
        limit=1,
    )
    assert unfiltered[0].heroes_summary == "6,7,8,9,10"
    assert unfiltered[0].tier == "same_lineup"

    filtered = query_plans(
        defender_lineup_key=key,
        defender_id="222",
        min_samples=1,
        limit=1,
        tiers=("same_defender",),
    )
    assert filtered[0].heroes_summary == "1,2,3,4,5"
    assert filtered[0].tier == "same_defender"


def test_query_plans_falls_back_to_same_lineup():
    _create_account()
    replays = [
        _replay(battle_id="4001", win=True),
        _replay(battle_id="4002", win=True),
        _replay(battle_id="4003", win=True, defender_id="333"),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays, "users": {}}})
    import_battles("Alice", parsed)

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    plans = query_plans(
        defender_lineup_key=key,
        defender_id="999",
        min_samples=3,
        min_win_rate=1.0,
    )

    assert len(plans) == 1
    assert plans[0].tier == "same_lineup"
    assert plans[0].battles == 3
    assert plans[0].recommended is True


def test_query_plans_excludes_other_defender_lineups():
    _create_account()
    replays = [
        _replay(battle_id="5001", win=True),
        _replay(
            battle_id="5002",
            win=True,
            defender=_team([21, 22, 23, 24, 25], 6003),
        ),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays, "users": {}}})
    import_battles("Alice", parsed)

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    plans = query_plans(defender_lineup_key=key, defender_id="222")

    assert len(plans) == 1
    assert plans[0].battles == 1


def test_build_team_treats_zero_banner_and_pet_as_none():
    team = _team([1, 2, 3, 4, 5], 6001)
    no_pet = _team([1, 2, 3, 4, 5], 6001)
    no_pet.pop("6001")
    for hero in no_pet.values():
        hero.pop("petId", None)

    assert build_team(team, 0).lineup_key == build_team(team, None).lineup_key
    assert build_team(team, 0).banner_id is None

    zero_pet = dict(team)
    zero_pet["6001"] = _pet(0)
    assert build_team(zero_pet, 2).pet_id is None
    assert build_team(zero_pet, 2).lineup_key == build_team(no_pet, 2).lineup_key


def test_parse_replay_zero_banner_effect_becomes_none():
    replay = _replay()
    replay["effects"]["defendersBanner"] = {"id": 0, "slots": []}
    parsed = parse_battle_get_response({"response": {"replays": [replay]}})

    assert parsed[0].defender.banner_id is None


def test_battle_type_falls_back_to_requested_type():
    replay = _replay(battle_id="7001")
    replay.pop("type")

    parsed = parse_battle_get_response(
        {"response": {"replays": [replay]}}, battle_type="grand"
    )

    assert parsed[0].battle_type == "grand"


def test_parse_defenders_dict_and_multiple_teams(caplog):
    single = _replay(battle_id="7101")
    single["defenders"] = single["defenders"][0]
    parsed = parse_battle_get_response({"response": {"replays": [single]}})
    assert parsed[0].defender.heroes_summary == "11,12,13,14,15"

    multi = _replay(battle_id="7102")
    second = _team([21, 22, 23, 24, 25], 6003)
    multi["defenders"] = multi["defenders"] + [second]
    with caplog.at_level(logging.WARNING, logger=battle_log.__name__):
        parsed = parse_battle_get_response({"response": {"replays": [multi]}})

    assert parsed[0].defender.heroes_summary == "11,12,13,14,15"
    assert parsed[0].completeness == "partial"
    assert "7102" in caplog.text


def test_config_hash_normalizes_integral_floats():
    int_team = _team([1, 2, 3, 4, 5], 6001)
    float_team = _team([1, 2, 3, 4, 5], 6001)
    float_team["1"]["hp"] = 1000.0

    assert build_team(int_team, 2).config_hash == build_team(float_team, 2).config_hash

    changed = _team([1, 2, 3, 4, 5], 6001)
    changed["1"]["hp"] = 1001.0
    assert build_team(changed, 2).config_hash != build_team(int_team, 2).config_hash


def test_intra_batch_duplicate_replay_inserted_once():
    _create_account()
    replay = _replay(battle_id="7201")
    parsed = parse_battle_get_response({"response": {"replays": [replay, replay]}})

    stats = import_battles("Alice", parsed)

    assert stats.inserted == 1
    assert stats.duplicates == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 1


def test_integrity_error_does_not_block_next_battle(monkeypatch):
    _create_account()
    replays = [_replay(battle_id="7301"), _replay(battle_id="7302")]
    parsed = parse_battle_get_response({"response": {"replays": replays}})
    original = battle_log._upsert_team
    calls = {"n": 0}

    def flaky_upsert(db, team, cache):
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError("INSERT INTO team_configs", {}, Exception("conflict"))
        return original(db, team, cache)

    monkeypatch.setattr(battle_log, "_upsert_team", flaky_upsert)

    stats = import_battles("Alice", parsed)

    assert stats.inserted == 1
    assert stats.skipped == 1
    assert len(stats.errors) == 1
    with get_session_local()() as db:
        rows = db.query(BattleRecord).all()
        assert [row.source_record_id for row in rows] == ["7302"]
        assert db.query(TeamConfig).count() == 2


def test_per_battle_savepoint_rolls_back_partial_team_configs(monkeypatch):
    """A defender failure must undo the attacker config of the same battle.

    The first battle uses a lineup the second one never has, so a leaked
    attacker config would raise ``TeamConfig`` from 2 to 3 rows instead of
    hiding behind a shared ``config_hash``.
    """
    _create_account()
    replays = [
        _replay(battle_id="8101", heroes=_team([6, 7, 8, 9, 10], 6003)),
        _replay(battle_id="8102"),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays}})
    original = battle_log._upsert_team
    calls = {"n": 0}

    def flaky_upsert(db, team, cache):
        calls["n"] += 1
        if calls["n"] == 2:  # first battle: attacker ok, defender fails
            raise IntegrityError("INSERT INTO team_configs", {}, Exception("conflict"))
        return original(db, team, cache)

    monkeypatch.setattr(battle_log, "_upsert_team", flaky_upsert)

    stats = import_battles("Alice", parsed)

    assert stats.inserted == 1
    assert stats.skipped == 1
    assert stats.team_configs_inserted == 2
    with get_session_local()() as db:
        rows = db.query(BattleRecord).all()
        assert [row.source_record_id for row in rows] == ["8102"]
        # Only the second battle's configs survive; the first attacker config
        # (6-10, pet 6003) and its hero rows were rolled back with the
        # per-battle savepoint.
        assert db.query(TeamConfig).count() == 2
        assert db.query(TeamConfigHero).count() == 10


def test_upsert_team_recovers_from_integrity_error_by_requerying():
    """The real ``_upsert_team`` re-SELECTs after a concurrent-insert conflict."""
    _create_account()
    parsed = parse_battle_get_response({"response": {"replays": [_replay()]}})
    import_battles("Alice", parsed)
    team = parsed[0].attacker

    with get_session_local()() as db:
        real_query = db.query
        state = {"missed": False}

        class MissFirstQuery:
            def __init__(self, query):
                self._query = query

            def filter(self, *args, **kwargs):
                return MissFirstQuery(self._query.filter(*args, **kwargs))

            def first(self):
                if not state["missed"]:
                    # Simulate the SELECT losing the race to another importer.
                    state["missed"] = True
                    return None
                return self._query.first()

        db.query = lambda *args, **kwargs: MissFirstQuery(
            real_query(*args, **kwargs)
        )
        row, created = battle_log._upsert_team(db, team, {})

    assert created is False
    assert row.config_hash == team.config_hash
    with get_session_local()() as db:
        assert db.query(TeamConfig).count() == 2


def test_viewer_role_and_cross_account_involvement():
    _create_account("Alice", "111")
    _create_account("Bob", "222")
    replay = _replay(battle_id="7401")  # userId 111 attacks typeId 222
    parsed = parse_battle_get_response({"response": {"replays": [replay]}})

    alice_stats = import_battles("Alice", parsed)
    bob_stats = import_battles("Bob", parsed)

    assert alice_stats.inserted == 1
    assert bob_stats.inserted == 0
    assert bob_stats.duplicates == 1

    with get_session_local()() as db:
        row = db.query(BattleRecord).one()
        assert row.viewer_role == "attacker"

    # Bob was the defender; involvement-based filtering finds Alice's row.
    bob_rows = query_matchups(account_alias="Bob")
    assert len(bob_rows) == 1
    assert bob_rows[0].defender_player_id == "222"
    assert len(query_matchups(account_alias="Alice")) == 1


def test_query_matchups_filters_by_game_version():
    _create_account()
    replays = [
        _replay(battle_id="7501", game_version=298),
        _replay(battle_id="7502", game_version=299),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays}})
    import_battles("Alice", parsed)

    assert len(query_matchups(account_alias="Alice", game_version="298")) == 1
    assert query_matchups(account_alias="Alice", game_version="999") == []

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    assert query_plans(defender_lineup_key=key, game_version="999") == []
    assert len(query_plans(defender_lineup_key=key, game_version="299")) == 1


def test_win_none_excluded_from_stats():
    _create_account()
    unknown = _replay(battle_id="7601")
    unknown["result"].pop("win")
    replays = [_replay(battle_id="7602", win=True), unknown]
    parsed = parse_battle_get_response({"response": {"replays": replays}})
    import_battles("Alice", parsed)

    matchups = query_matchups(account_alias="Alice")
    assert sum(row.battles for row in matchups) == 1

    key = lineup_key_from_ids([11, 12, 13, 14, 15], 6002, 1)
    plans = query_plans(defender_lineup_key=key, defender_id="222", min_samples=1)
    assert sum(plan.battles for plan in plans) == 1


def test_query_matchups_by_matchup_omits_arbitrary_defender():
    _create_account()
    replays = [
        _replay(battle_id="7701", win=True, defender_id="222"),
        _replay(battle_id="7702", win=False, defender_id="333"),
    ]
    parsed = parse_battle_get_response({"response": {"replays": replays}})
    import_battles("Alice", parsed)

    matchup_rows = query_matchups(account_alias="Alice", by="matchup")
    assert len(matchup_rows) == 1
    assert matchup_rows[0].battles == 2
    assert matchup_rows[0].defender_player_id is None

    defender_rows = query_matchups(account_alias="Alice", by="defender")
    assert {row.defender_player_id for row in defender_rows} == {"222", "333"}


def test_viewer_role_attacker_defender_and_unknown():
    _create_account("Alice", "111")
    _create_account("Bob", "222")
    _create_account("Carol", "333")

    def _single(battle_id: str):
        replay = _replay(battle_id=battle_id)  # userId 111 attacks typeId 222
        return parse_battle_get_response({"response": {"replays": [replay]}})

    import_battles("Alice", _single("7801"))  # attacker
    import_battles("Bob", _single("7802"))  # defender
    import_battles("Carol", _single("7803"))  # neither side

    with get_session_local()() as db:
        roles = {
            row.source_record_id: row.viewer_role
            for row in db.query(BattleRecord).all()
        }
    assert roles == {"7801": "attacker", "7802": "defender", "7803": "unknown"}


def test_query_matchups_rejects_account_without_player_id():
    _create_account("Dave", "")

    with pytest.raises(BattleLogError, match="no player_id"):
        query_matchups(account_alias="Dave")


def test_light_migration_adds_viewer_role_and_index():
    """既存の battle_records（viewer_role なし）に列と索引が後付けされる。"""
    from sqlalchemy import text

    from hw_genie.core.database import _apply_light_migrations, get_engine

    eng = get_engine()
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE battle_records"))
        conn.execute(
            text(
                "CREATE TABLE battle_records ("
                "id INTEGER PRIMARY KEY, battle_type VARCHAR(16) NOT NULL, "
                "defender_lineup_key VARCHAR(64) NOT NULL)"
            )
        )

    _apply_light_migrations(eng)
    _apply_light_migrations(eng)  # 冪等

    with eng.connect() as conn:
        columns = {
            row[1] for row in conn.execute(text("PRAGMA table_info(battle_records)"))
        }
        indexes = {
            row[1] for row in conn.execute(text("PRAGMA index_list(battle_records)"))
        }
    assert "viewer_role" in columns
    assert "ix_battle_records_type_defender_lineup" in indexes


def test_prune_deletes_old_battles_and_comparisons():
    _create_account()
    old = _replay(battle_id="old-1")
    old["startTime"] = str(
        int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    )
    new = _replay(battle_id="new-1")
    new["startTime"] = str(
        int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp())
    )
    parsed = parse_battle_get_response(
        {"response": {"replays": [old, new], "users": {}}}
    )
    import_battles("Alice", parsed)

    with get_session_local()() as db:
        rows = {row.source_record_id: row for row in db.query(BattleRecord).all()}
        db.add(
            BattleComparison(
                account_id=rows["old-1"].account_id,
                predicted_battle_id=rows["old-1"].id,
                actual_battle_id=rows["new-1"].id,
                mismatch_type="match",
            )
        )
        db.commit()

    cutoff = datetime(2026, 8, 1, tzinfo=timezone.utc)
    dry = prune_battles(cutoff, dry_run=True)
    assert dry.matched == 1
    assert dry.deleted == 0
    assert dry.comparisons == 1
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2
        assert db.query(BattleComparison).count() == 1

    real = prune_battles(cutoff)
    assert real.deleted == 1
    assert real.comparisons == 1
    with get_session_local()() as db:
        remaining = db.query(BattleRecord).all()
        assert [row.source_record_id for row in remaining] == ["new-1"]
        assert db.query(BattleComparison).count() == 0


def test_summarize_battle_reports_errors_as_warnings(capsys):
    """Per-battle import errors are warnings, not account failures."""
    from hw_genie.runner import summarize_battle

    stats = ImportStats(total=2, inserted=1, duplicates=1, errors=["boom"])

    failed = summarize_battle([("Alice", (stats, None))])

    assert failed == 0
    out = capsys.readouterr().out
    assert "Multi battle import summary" in out
    assert "Alice" in out
    assert "Warnings (1): Alice (1 warning(s))" in out


def test_summarize_battle_counts_api_failure_as_failed(capsys):
    """Only an API/worker failure (``err`` set) counts as a failed account."""
    from hw_genie.runner import summarize_battle

    failed = summarize_battle([("Carol", (None, RuntimeError("api down")))])

    assert failed == 1
    out = capsys.readouterr().out
    assert "Failed (1): Carol" in out


def test_summarize_battle_clean_result_returns_zero(capsys):
    from hw_genie.runner import summarize_battle

    failed = summarize_battle([("Bob", (ImportStats(total=1, inserted=1), None))])

    assert failed == 0
    assert "Bob" in capsys.readouterr().out


def test_parse_battle_replays_survives_oversized_start_time():
    """A seconds value beyond ``datetime``'s range falls back to "now"."""
    replay = _replay(battle_id="epoch-oversized")
    replay["startTime"] = str(10**20)
    before = datetime.now(timezone.utc).replace(tzinfo=None)

    parsed = parse_battle_get_response({"response": {"replays": [replay]}})

    after = datetime.now(timezone.utc).replace(tzinfo=None)
    assert len(parsed) == 1
    assert parsed[0].source_record_id == "epoch-oversized"
    # The fallback is "now", not a specific wall clock; bound it by the call.
    assert before <= parsed[0].occurred_at <= after


def test_parse_battle_replays_survives_millisecond_start_time():
    """A millisecond timestamp is not usable as seconds; it falls back to "now".

    ``parse_epoch`` deliberately does not divide by 1000 (that would hide a
    genuinely broken value), so the replay is kept with the import time.
    """
    replay = _replay(battle_id="epoch-milliseconds")
    replay["startTime"] = "1793075321000"
    before = datetime.now(timezone.utc).replace(tzinfo=None)

    parsed = parse_battle_get_response({"response": {"replays": [replay]}})

    after = datetime.now(timezone.utc).replace(tzinfo=None)
    assert len(parsed) == 1
    assert parsed[0].source_record_id == "epoch-milliseconds"
    assert before <= parsed[0].occurred_at <= after


@pytest.mark.parametrize("detail", [None, "x", {"response": {}}])
def test_parse_battle_replays_returns_empty_for_unusable_detail(detail):
    """A detail that is not a ``{"response": {...}}`` object yields nothing."""
    errors: list[str] = []

    assert parse_battle_replays(detail, on_error=errors.append) == []
    assert errors == []


@pytest.mark.parametrize("replays", ["x", {"0": {}}, 3])
def test_parse_battle_replays_returns_empty_for_non_list_replays(replays):
    """A ``replays`` container that is not a list yields no pairs.

    The parser has no per-entry label to report here, so the current
    implementation stays silent; this test pins only the returned pairs, not
    that silence, so reporting the malformed container later stays possible.
    """
    assert (
        parse_battle_replays({"response": {"replays": replays}}) == []
    )


def test_parse_battle_replays_reports_non_object_entries():
    """Non-object entries are skipped *and* reported so callers can count them."""
    errors: list[str] = []

    assert (
        parse_battle_replays(
            {"response": {"replays": [None, 1]}}, on_error=errors.append
        )
        == []
    )
    assert errors == [
        "replay[0]: replay is not an object",
        "replay[1]: replay is not an object",
    ]


def test_compare_result_with_unknown_actual_win_is_unknown():
    replay = _replay(battle_id="unknown-win")
    replay["result"].pop("win")
    parsed = parse_battle_get_response({"response": {"replays": [replay]}})[0]

    comparison = compare_result(parsed, True, 3)

    assert comparison.actual_win is None
    assert comparison.mismatch_type == "unknown"
    assert comparison.matched is False


def test_light_migration_adds_battle_record_indexes():
    """索引対象列を持つ既存テーブルに、モデルどおりの索引が後付けされる。

    旧定義の ``ix_battle_records_lineup`` は削除され、列順が変わった
    ``ix_battle_records_matchup`` は作り直される。
    """
    from sqlalchemy import text

    from hw_genie.core.database import _apply_light_migrations, get_engine

    eng = get_engine()
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE battle_records"))
        conn.execute(
            text(
                "CREATE TABLE battle_records ("
                "id INTEGER PRIMARY KEY, account_id INTEGER, "
                "battle_type VARCHAR(16) NOT NULL, source VARCHAR(16) NOT NULL, "
                "source_record_id VARCHAR(64) NOT NULL, "
                "occurred_at DATETIME NOT NULL, game_version VARCHAR(32), "
                "attacker_player_id VARCHAR(32), defender_player_id VARCHAR(32), "
                "attacker_lineup_key VARCHAR(64) NOT NULL, "
                "defender_lineup_key VARCHAR(64) NOT NULL, "
                "matchup_key VARCHAR(64) NOT NULL)"
            )
        )
        # 旧モデルの索引: lineup は削除対象、matchup は列順が違う。
        conn.execute(
            text(
                "CREATE INDEX ix_battle_records_lineup "
                "ON battle_records (defender_lineup_key, attacker_lineup_key)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX ix_battle_records_matchup "
                "ON battle_records (matchup_key, battle_type, game_version)"
            )
        )

    _apply_light_migrations(eng)
    _apply_light_migrations(eng)  # 冪等

    with eng.connect() as conn:
        rows = {
            row[1]: row
            for row in conn.execute(text("PRAGMA index_list(battle_records)"))
        }
        matchup_columns = [
            row[2]
            for row in conn.execute(
                text("PRAGMA index_info(ix_battle_records_matchup)")
            )
        ]
    assert {
        "ix_battle_records_account_id",
        "ix_battle_records_matchup",
        "ix_battle_records_defender",
        "ix_battle_records_attacker",
        "ix_battle_records_type_defender_lineup",
        "ix_battle_records_source_record_id",
        "ix_battle_records_occurred_at",
        "uq_battle_records_observation_source_record_id",
    } <= set(rows)
    # The model dropped the old lineup index.
    assert "ix_battle_records_lineup" not in rows
    assert matchup_columns == ["battle_type", "game_version", "matchup_key"]
    unique_observation = rows["uq_battle_records_observation_source_record_id"]
    assert unique_observation[2] == 1  # unique
    assert unique_observation[4] == 1  # partial (WHERE source <> 'sim')


def test_init_db_skips_migrations_when_schema_version_matches(monkeypatch):
    """``PRAGMA user_version`` が ``SCHEMA_VERSION`` なら DDL を発行しない。"""
    from hw_genie.core import database as db_module
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    with eng.begin() as conn:
        conn.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")

    calls: list[object] = []
    monkeypatch.setattr(
        db_module, "_apply_light_migrations", lambda engine: calls.append(engine)
    )
    monkeypatch.setattr(
        db_module.Base.metadata,
        "create_all",
        lambda *args, **kwargs: calls.append("create_all"),
    )

    init_db()

    assert calls == []
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar() == SCHEMA_VERSION


def test_init_db_migrates_stale_schema_and_writes_version(monkeypatch):
    """バージョン不一致なら migration を実行し、成功後にバージョンを書く。"""
    from hw_genie.core import database as db_module
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    with eng.begin() as conn:
        conn.exec_driver_sql("PRAGMA user_version = 0")

    calls: list[object] = []
    monkeypatch.setattr(
        db_module, "_apply_light_migrations", lambda engine: calls.append(engine)
    )

    init_db()

    assert calls == [eng]
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar() == SCHEMA_VERSION


def test_light_migration_retries_wal_contention(monkeypatch):
    """1回目だけ ``wal_insert_begin failed`` でも再試行して成功する。"""
    from sqlalchemy.exc import OperationalError

    from hw_genie.core import database as db_module
    from hw_genie.core.database import _apply_light_migrations, get_engine

    eng = get_engine()
    original = db_module._ensure_ddl_transaction
    attempts: list[int] = []

    def flaky(conn):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError(
                "BEGIN", {}, Exception("wal_insert_begin failed")
            )
        return original(conn)

    monkeypatch.setattr(db_module, "_ensure_ddl_transaction", flaky)
    # バックオフ待機はテストでは不要。
    monkeypatch.setattr(db_module.time, "sleep", lambda *_: None)

    _apply_light_migrations(eng)

    assert len(attempts) > 1
    with eng.connect() as conn:
        indexes = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list(battle_records)")
        }
    assert "ix_battle_records_type_defender_lineup" in indexes


def test_import_and_prune_handle_multiple_chunks():
    """Replay ids above the 500-row chunk size import and prune completely."""
    _create_account()
    total = 501
    replays = [_replay(battle_id=f"chunk-{i}") for i in range(total)]
    parsed = parse_battle_get_response({"response": {"replays": replays}})

    first = import_battles("Alice", parsed)
    assert first.inserted == total

    second = import_battles("Alice", parsed)
    assert second.duplicates == total

    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == total

    stats = prune_battles(datetime(2030, 1, 1, tzinfo=timezone.utc))

    assert stats.matched == total
    assert stats.deleted == total
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 0


def test_bulk_import_dedupes_observation_rows_across_chunks():
    """The 501st id lives in ``_existing_observation_rows``' second chunk.

    The per-battle attacker stats differ, so the batch also builds >500 team
    configs: the config lookup must read its second chunk too.
    """
    _create_account()
    total = 501
    replays = []
    for index in range(total):
        attackers = _team([1, 2, 3, 4, 5], 6001)
        attackers["1"]["hp"] = 1000 + index
        replays.append(_replay(battle_id=f"bulk-chunk-{index}", heroes=attackers))
    parsed = parse_battle_get_response({"response": {"replays": replays}})

    first = bulk_import_battles(
        "Alice", parsed, source="hwa_import", engine="hwa"
    )
    assert first.inserted == total
    assert first.duplicates == 0
    assert first.team_configs_inserted == total + 1

    # 502 distinct hashes cross `_existing_config_ids`' 500-row chunk boundary.
    hashes = [
        team.config_hash
        for battle in parsed
        for team in (battle.attacker, battle.defender)
    ]
    with get_session_local()() as db:
        found = battle_log._existing_config_ids(db, hashes)
    assert len(set(hashes)) == total + 1
    assert len(found) == total + 1

    second = bulk_import_battles(
        "Alice", parsed, source="hwa_import", engine="hwa"
    )
    assert second.inserted == 0
    assert second.duplicates == total
    assert second.team_configs_inserted == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == total


def test_bulk_import_recovers_from_config_unique_conflict(monkeypatch):
    """A config inserted by a concurrent importer is re-resolved, not fatal.

    The first ``_existing_config_ids`` call is made to "miss" the rows another
    writer already committed, so the batch insert raises ``IntegrityError`` and
    the conflict-retry path must re-resolve the hashes and continue.
    """
    _create_account()
    parsed = parse_battle_get_response(
        {"response": {"replays": [_replay(battle_id="race-1")]}}
    )
    bulk_import_battles("Alice", parsed, source="hwa_import", engine="hwa")

    parsed_new = parse_battle_get_response(
        {"response": {"replays": [_replay(battle_id="race-2")]}}
    )
    original = battle_log._existing_config_ids
    calls = {"n": 0}

    def miss_first(db, hashes):
        calls["n"] += 1
        if calls["n"] == 1:
            # Pretend this SELECT ran before the other importer committed.
            return {}
        return original(db, hashes)

    monkeypatch.setattr(battle_log, "_existing_config_ids", miss_first)

    stats = bulk_import_battles(
        "Alice", parsed_new, source="hwa_import", engine="hwa"
    )

    assert calls["n"] == 2
    assert stats.inserted == 1
    assert stats.team_configs_inserted == 0
    with get_session_local()() as db:
        assert db.query(BattleRecord).count() == 2
        assert db.query(TeamConfig).count() == 2
        row = (
            db.query(BattleRecord)
            .filter(BattleRecord.source_record_id == "race-2")
            .one()
        )
        assert row.attacker_config_id is not None
        assert row.defender_config_id is not None


def test_delete_stale_sim_seeds_escapes_like_wildcards():
    """``%`` and ``_`` in a replay id must match literally, not as wildcards."""
    _create_account()
    parsed = parse_battle_get_response({"response": {"replays": [_replay()]}})
    observed = parsed[0]
    import_battles("Alice", parsed)
    for record_id in ("900%#seed=1", "900_#seed=2", "9001#seed=1"):
        upsert_simulation(
            "Alice",
            replace(
                observed,
                source_record_id=record_id,
                seed=1,
                win=True,
                stars=3,
            ),
            engine="fake-oracle",
        )
    with get_session_local()() as db:
        sim_ids = {
            row.source_record_id
            for row in db.query(BattleRecord).filter(
                BattleRecord.source == "sim"
            )
        }
    assert sim_ids == {"900%#seed=1", "900_#seed=2", "9001#seed=1"}

    assert delete_stale_sim_seeds("900%", set()) == 1
    with get_session_local()() as db:
        remaining = {
            row.source_record_id
            for row in db.query(BattleRecord).filter(
                BattleRecord.source == "sim"
            )
        }
    # The literal "9001#seed=1" must not be swept by the "900%" prefix.
    assert remaining == {"900_#seed=2", "9001#seed=1"}

    # ``_`` is a single-character wildcard in LIKE, so it needs the same escape.
    assert delete_stale_sim_seeds("900_", set()) == 1
    with get_session_local()() as db:
        remaining = {
            row.source_record_id
            for row in db.query(BattleRecord).filter(
                BattleRecord.source == "sim"
            )
        }
    assert remaining == {"9001#seed=1"}


def test_delete_stale_sim_seeds_deletes_linked_comparisons():
    """Comparisons pointing at a deleted sim row are removed in the same pass."""
    _create_account()
    parsed = parse_battle_get_response({"response": {"replays": [_replay()]}})
    observed = parsed[0]
    import_battles("Alice", parsed)
    for seed in (1, 2):
        upsert_simulation(
            "Alice",
            replace(
                observed,
                source_record_id=f"9001#seed={seed}",
                seed=seed,
                win=True,
                stars=3,
            ),
            engine="fake-oracle",
        )

    with get_session_local()() as db:
        rows = {row.source_record_id: row for row in db.query(BattleRecord).all()}
        account_id = rows["9001"].account_id
        # The stale sim row appears as predicted in one comparison and as
        # actual in the other, so both FK columns are exercised.
        db.add_all(
            [
                BattleComparison(
                    account_id=account_id,
                    predicted_battle_id=rows["9001#seed=1"].id,
                    actual_battle_id=rows["9001"].id,
                    mismatch_type="match",
                ),
                BattleComparison(
                    account_id=account_id,
                    predicted_battle_id=rows["9001"].id,
                    actual_battle_id=rows["9001#seed=1"].id,
                    mismatch_type="match",
                ),
            ]
        )
        db.commit()

    assert delete_stale_sim_seeds("9001", {"9001#seed=2"}) == 1

    with get_session_local()() as db:
        remaining = {row.source_record_id for row in db.query(BattleRecord).all()}
        assert remaining == {"9001", "9001#seed=2"}
        # Both comparisons touched the deleted sim row, so neither may survive.
        assert db.query(BattleComparison).count() == 0
