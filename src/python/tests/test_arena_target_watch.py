"""Tests for `arena target-watch` (pre-fetched targets + one gated attack)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Callable
from unittest.mock import MagicMock

import pytest

from hw_genie.commands import arena as arena_mod
from hw_genie.commands.arena import (
    ArenaAttackRejected,
    ArenaAttackResult,
    ArenaAttackUncertain,
    ArenaError,
    ArenaSnapshot,
    ArenaStatus,
    ArenaTarget,
    ArenaTeam,
    ArenaTop,
    ArenaTopEntry,
    run_arena_target_watch,
    run_multi_arena_watch,
)
from hw_genie.core.client import ApiAction

TARGET_HEROES = [46, 62, 71, 35, 70]
ATTACK_TEAM = ArenaTeam(
    heroes=[29, 73, 35, 48, 52],
    pet=6008,
    favor={29: 6011, 35: 6006, 48: 6005, 52: 6001, 73: 6004},
    banners=[2],
)
DEFENSE = ArenaTeam(heroes=TARGET_HEROES, pet=6008, banners=[])


def _status(
    *,
    place: int = 100,
    attempts: int | None = 5,
    defense: ArenaTeam | None = DEFENSE,
    user_id: int = 111,
) -> ArenaStatus:
    return ArenaStatus(
        place=place,
        grand_place=20,
        user_id=user_id,
        name="Alice",
        attempts=attempts,
        cooldown=0,
        saved_team=None,
        defense_team=defense,
    )


def _entry(
    place: int,
    user_id: int,
    *,
    heroes: list[int] | None = None,
    pet: int | None = 6008,
    banner: int | None = 2,
) -> ArenaTopEntry:
    return ArenaTopEntry(
        place=place,
        user_id=user_id,
        heroes=list(heroes if heroes is not None else TARGET_HEROES),
        pet=pet,
        banner=banner,
    )


def _snapshot(*entries: ArenaTopEntry) -> ArenaSnapshot:
    return ArenaSnapshot(own_place=100, candidates=list(entries), saved_at="now")


def _top(*entries: ArenaTopEntry, own_place: int = 100) -> ArenaTop:
    return ArenaTop(entries=list(entries), own_place=own_place)


def _patch_watch(
    monkeypatch,
    *,
    statuses: list[ArenaStatus],
    candidates: list[ArenaTopEntry],
    presets: dict[str, ArenaTeam] | None = None,
):
    monkeypatch.setattr(
        arena_mod,
        "load_arena_presets",
        lambda *_a, **_k: {"auto": ATTACK_TEAM} if presets is None else presets,
    )
    monkeypatch.setattr(
        arena_mod,
        "_capture_matching_targets",
        lambda *_a, **_k: list(candidates[:3]),
    )
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", lambda: set())
    monkeypatch.setattr(
        arena_mod, "fetch_clan_member_ids", lambda *_a, **_k: set()
    )
    # Clamp like ``_patch_snapshot_watch``: past the end of the list the last
    # status repeats instead of raising StopIteration, so a max-polls or
    # waiting test can supply fewer statuses than polls.
    status_index = {"n": 0}

    def next_status(*_args, **_kwargs):
        value = statuses[min(status_index["n"], len(statuses) - 1)]
        status_index["n"] += 1
        return value

    monkeypatch.setattr(arena_mod, "fetch_arena_status", next_status)
    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_candidates",
        lambda *_a, **_k: list(candidates),
    )
    monkeypatch.setattr(arena_mod.time, "sleep", lambda *_a, **_k: None)


def _patch_snapshot_watch(
    monkeypatch,
    *,
    snapshot: ArenaSnapshot | None,
    top: ArenaTop | None = None,
    statuses: list[ArenaStatus] | None = None,
    status_factory: Callable | None = None,
    registered_ids: set[int] | None = None,
    clan_ids: set[int] | None = None,
    presets: dict[str, ArenaTeam] | None = None,
    attack: Callable | None = None,
) -> list[dict]:
    """Wire the shared snapshot-watch read paths and return recorded attacks.

    Every snapshot watcher must read ranks from ``topGet`` (never
    ``arenaFindEnemies``) and must not capture new targets, so those
    replacements are applied here. Tests only pass what differs.
    """
    monkeypatch.setattr(
        arena_mod, "load_arena_snapshot", lambda *_a, **_k: snapshot
    )
    monkeypatch.setattr(
        arena_mod,
        "load_arena_presets",
        lambda *_a, **_k: {"auto": ATTACK_TEAM} if presets is None else presets,
    )
    monkeypatch.setattr(
        arena_mod,
        "_capture_matching_targets",
        lambda *_a, **_k: pytest.fail("snapshot watch must not capture new targets"),
    )
    statuses = statuses or [_status()]
    status_index = {"n": 0}

    def next_status(*_args, **_kwargs):
        value = statuses[min(status_index["n"], len(statuses) - 1)]
        status_index["n"] += 1
        return value

    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_status",
        status_factory if status_factory is not None else next_status,
    )
    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_top",
        lambda *_a, **_k: top if top is not None else _top(own_place=100),
    )
    monkeypatch.setattr(
        arena_mod, "fetch_registered_account_ids", lambda: set(registered_ids or ())
    )
    monkeypatch.setattr(
        arena_mod, "fetch_clan_member_ids", lambda *_a, **_k: set(clan_ids or ())
    )
    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_candidates",
        lambda *_a, **_k: pytest.fail("snapshot watch must not call findEnemies"),
    )
    monkeypatch.setattr(arena_mod.time, "sleep", lambda *_a, **_k: None)
    calls: list[dict] = []

    def record_attack(client, status, target, team, **kwargs):
        calls.append({"target": target, "team": team, **kwargs})
        if attack is not None:
            return attack(client, status, target, team, **kwargs)
        return ArenaAttackResult(dry_run=bool(kwargs.get("dry_run")), accepted=False)

    monkeypatch.setattr(
        arena_mod, "run_arena_attack_from_snapshot", record_attack
    )
    return calls


def test_arena_set_heroes_is_not_an_available_action():
    """The tool must never be able to change the Arena defense team."""
    action_names = {action.value for action in ApiAction}
    assert not any("setheroes" in name.lower() for name in action_names)

    client = _RecordingArenaClient()
    result = arena_mod.run_arena_attack(
        client,
        _status(),
        ArenaTarget(user_id=222, place=80, name="Bob"),
        ATTACK_TEAM,
    )

    assert result.accepted is True
    # Exact sequence: no defense-changing call can hide in this list.
    assert client.calls == [
        ApiAction.ARENA_GET_ALL.value,
        ApiAction.ARENA_FIND_ENEMIES.value,
        ApiAction.ARENA_GET_ALL.value,
        ApiAction.ARENA_CHECK_TARGET_RANGE.value,
        ApiAction.ARENA_ATTACK.value,
    ]


class _RecordingArenaClient:
    """Minimal client double that records every RPC name sent by the tool."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def call(self, payload, **_kwargs):
        names = [
            call["name"].value if hasattr(call["name"], "value") else str(call["name"])
            for call in payload["calls"]
        ]
        self.calls.extend(names)
        res = MagicMock()
        res.is_success = True
        if ApiAction.ARENA_GET_ALL.value in names:
            res.detail = {"response": {"arenaPlace": "100"}}
        elif ApiAction.ARENA_FIND_ENEMIES.value in names:
            res.detail = {
                "response": {"enemies": [{"userId": "222", "place": "80"}]}
            }
        elif ApiAction.ARENA_CHECK_TARGET_RANGE.value in names:
            res.detail = {"response": {"222": True}}
        elif ApiAction.ARENA_ATTACK.value in names:
            res.detail = {
                "response": {
                    "battles": [
                        {"result": {"win": True, "oldPlace": 100, "newPlace": 80}}
                    ]
                }
            }
        else:
            res.detail = {}
        return res

    def sleep(self) -> None:
        return None


def test_target_watch_picks_highest_ranked_match(monkeypatch):
    # The best (highest) rank sits in the middle of the three candidates.
    _patch_watch(
        monkeypatch,
        statuses=[_status(place=100), _status(place=100)],
        candidates=[_entry(90, 444), _entry(70, 222), _entry(80, 333)],
    )
    dry_calls = []

    def fake_attack(client, status, target, team, **kwargs):
        dry_calls.append(target)

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert [target.user_id for target in dry_calls] == [222]
    assert history[0]["target_place"] == 70


def test_target_watch_honors_max_polls(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[
            _status(place=100),
            _status(place=100),
            _status(place=100),
        ],
        candidates=[_entry(90, 222)],
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        max_polls=2,
    )

    assert history == []
    assert "Reached --max-polls 2" in capsys.readouterr().out


def test_target_watch_resumes_after_presend_error(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[
            _status(),
            _status(),
            _status(),
            _status(),
        ],
        candidates=[_entry(80, 222)],
    )
    calls = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        if len(calls) == 1:
            raise ArenaError("target is outside the range window")
        return ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=80
        )

    # The target keeps a single history record across preflight failures; the
    # error is cleared when a later attempt is accepted.
    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        execute=True,
        max_polls=3,
    )

    assert calls == [222, 222]
    assert len(history) == 1
    assert "error" not in history[0]
    assert history[0]["attacked"] is True
    assert history[0]["win"] is True
    assert history[0]["target_user_id"] == 222
    assert "Resuming the watch (1/3)" in capsys.readouterr().out


def test_target_watch_defense_change_ignores_hero_order(monkeypatch, capsys):
    reordered = ArenaTeam(heroes=list(reversed(TARGET_HEROES)), pet=6008, banners=[])
    _patch_watch(
        monkeypatch,
        statuses=[
            _status(defense=DEFENSE),
            _status(defense=DEFENSE),
            _status(defense=reordered),
        ],
        candidates=[_entry(80, 222)],
    )
    monkeypatch.setattr(
        arena_mod,
        "run_arena_attack",
        lambda *a, **k: ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=80
        ),
    )

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        execute=True,
        once=True,
    )

    assert "Defense team changed" not in capsys.readouterr().out


def test_capture_matching_targets_filters_and_accumulates(monkeypatch):
    responses = iter(
        [
            [_entry(20, 1, heroes=[1, 2, 3, 4, 5]), _entry(21, 2)],
            [_entry(22, 3), _entry(23, 4)],
        ]
    )
    monkeypatch.setattr(
        arena_mod, "fetch_arena_candidates", lambda *_a, **_k: next(responses)
    )

    targets = arena_mod._capture_matching_targets(
        MagicMock(), frozenset(TARGET_HEROES), retries=5
    )

    assert [entry.user_id for entry in targets] == [2, 3, 4]
    assert all(frozenset(entry.heroes) == frozenset(TARGET_HEROES) for entry in targets)


def test_capture_matching_targets_stops_after_retries_without_match(monkeypatch):
    calls = []

    def fake_candidates(*_args, **_kwargs):
        calls.append(1)
        return [_entry(20, 1, heroes=[1, 2, 3, 4, 5])]

    monkeypatch.setattr(arena_mod, "fetch_arena_candidates", fake_candidates)

    targets = arena_mod._capture_matching_targets(
        MagicMock(), frozenset(TARGET_HEROES), retries=2
    )

    assert targets == []
    assert len(calls) == 3


def test_target_watch_errors_when_capture_finds_no_matching_defense(monkeypatch):
    monkeypatch.setattr(
        arena_mod,
        "load_arena_presets",
        lambda *_a, **_k: {"auto": ATTACK_TEAM},
    )
    monkeypatch.setattr(
        arena_mod, "fetch_arena_status", lambda *_a, **_k: _status()
    )
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", lambda: set())
    monkeypatch.setattr(
        arena_mod, "fetch_clan_member_ids", lambda *_a, **_k: set()
    )
    monkeypatch.setattr(
        arena_mod, "_capture_matching_targets", lambda *_a, **_k: []
    )

    with pytest.raises(
        ArenaError, match="No candidate with the requested defense"
    ):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            once=True,
        )


def test_target_watch_warns_when_fewer_than_three_targets(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(80, 222)],
    )
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *_a, **_k: None
    )

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert "Only 1 target(s) to watch" in capsys.readouterr().out


def test_target_watch_from_snapshot_rejects_mismatched_defense(monkeypatch):
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222, heroes=[1, 2, 3, 4, 5])),
    )

    with pytest.raises(ArenaError, match="no candidate whose defense matches"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            from_snapshot=True,
            once=True,
        )


def test_fetch_registered_account_ids_parses_and_warns_on_invalid_rows(
    monkeypatch, capsys
):
    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def query(self, *_args, **_kwargs):
            return self

        def all(self):
            return [
                SimpleNamespace(player_id="222"),
                SimpleNamespace(player_id="bad"),
                SimpleNamespace(player_id=None),
            ]

    monkeypatch.setattr(
        "hw_genie.core.database.get_session_local", lambda: FakeSession
    )

    assert arena_mod.fetch_registered_account_ids() == {222}
    # Invalid rows are reported instead of being dropped silently: an unparsed
    # player id could be one of the user's own accounts.
    out = capsys.readouterr().out
    assert out.count("has no usable player id") == 2
    assert "not in the exclusion set" in out


def test_fetch_registered_account_ids_fails_closed_on_db_error(monkeypatch):
    class BrokenSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def query(self, *_args, **_kwargs):
            raise RuntimeError("replica unavailable")

    monkeypatch.setattr(
        "hw_genie.core.database.get_session_local", lambda: BrokenSession
    )

    with pytest.raises(ArenaError, match="Could not read registered accounts"):
        arena_mod.fetch_registered_account_ids()


def test_capture_matching_targets_excludes_own_and_guild(monkeypatch):
    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_candidates",
        lambda *_a, **_k: [
            _entry(10, 222),
            _entry(11, 333),
            _entry(12, 444),
            _entry(13, 555),
        ],
    )

    targets = arena_mod._capture_matching_targets(
        MagicMock(),
        frozenset(TARGET_HEROES),
        retries=0,
        excluded_ids={222, 333},
    )

    assert [entry.user_id for entry in targets] == [444, 555]


def test_target_watch_from_snapshot_excludes_own_and_guild(monkeypatch):
    # 222 (registered) and 333 (guild) also lead topGet, so a missing initial
    # filter would select 222 instead of the kept 444.
    snapshot = _snapshot(_entry(10, 222), _entry(11, 333), _entry(12, 444))
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=snapshot,
        top=_top(_entry(10, 222), _entry(11, 333), _entry(12, 444)),
        statuses=[_status(user_id=999)],
        registered_ids={222, 999},
        clan_ids={333},
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert [record["target_user_id"] for record in history] == [444]
    assert [call["target"].user_id for call in calls] == [444]
    assert calls[0]["dry_run"] is True
    assert calls[0]["required_heroes"] == frozenset(TARGET_HEROES)
    assert calls[0]["excluded_user_ids"] >= {222, 333, 999}


def test_snapshot_watch_skips_target_without_five_hero_defense(
    monkeypatch, capsys
):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222)),
        top=_top(_entry(80, 222, heroes=[1, 2, 3, 4])),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history == []
    assert calls == []
    assert "topGet did not return a 5-hero defense" in capsys.readouterr().out


def test_snapshot_watch_waits_when_defense_changed(monkeypatch, capsys):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222)),
        top=_top(_entry(80, 222, heroes=[1, 2, 3, 4, 5])),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history == []
    assert calls == []
    assert "does not match" in capsys.readouterr().out


def test_snapshot_watch_executes_once(monkeypatch, capsys):
    def winning_attack(client, status, target, team, **kwargs):
        return ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=80
        )

    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        statuses=[_status(), _status(), _status()],
        attack=winning_attack,
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        min_gap=99,
        from_snapshot=True,
        execute=True,
        once=True,
    )

    assert len(calls) == 1
    assert calls[0]["dry_run"] is False
    assert calls[0]["force"] is True
    assert history[0]["attacked"] is True
    assert history[0]["win"] is True
    out = capsys.readouterr().out
    assert "Attack result: win=True" in out
    assert "--min-gap 99 is ignored in snapshot mode" in out


def test_snapshot_watch_waits_for_gap(monkeypatch, capsys):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222)),
        top=_top(_entry(90, 222), own_place=100),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history == []
    assert calls == []
    assert "10 rank(s) above you <= current max 55; waiting for out-of-band" in capsys.readouterr().out


def test_snapshot_watch_warns_when_rank_can_never_be_out_of_band(
    monkeypatch, capsys
):
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        statuses=[_status(place=14)],
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history == []
    out = capsys.readouterr().out
    assert "At rank 14 the community table gives a max gap of rank-1" in out
    assert "an out-of-band target is unlikely until your rank changes" in out


def test_snapshot_watch_honors_max_polls(monkeypatch, capsys):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222)),
        top=_top(_entry(90, 222), own_place=100),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        max_polls=2,
    )

    assert history == []
    assert calls == []
    assert "Reached --max-polls 2" in capsys.readouterr().out


def test_snapshot_watch_skips_target_outside_top50(monkeypatch, capsys):
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(80, 222)),
        top=_top(),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history == []
    assert "not in the current top 50" in capsys.readouterr().out


def test_target_watch_removes_target_that_becomes_guild(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(20, 222), _entry(21, 333)],
    )
    clan_calls = iter([set(), {222}])
    monkeypatch.setattr(
        arena_mod,
        "fetch_clan_member_ids",
        lambda *_a, **_k: next(clan_calls, {222}),
    )
    dry_calls = []

    def fake_attack(client, status, target, team, **kwargs):
        dry_calls.append(target.user_id)

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert dry_calls == [333]
    assert "now own/guild: [222]" in capsys.readouterr().out


def test_target_watch_stops_when_all_targets_become_own_or_guild(
    monkeypatch, capsys
):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(20, 222), _entry(21, 333)],
    )
    clan_calls = iter([set(), {222, 333}])
    monkeypatch.setattr(
        arena_mod,
        "fetch_clan_member_ids",
        lambda *_a, **_k: next(clan_calls, {222, 333}),
    )
    attacks = []
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *a, **k: attacks.append((a, k))
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
    )

    assert history == []
    assert attacks == []
    out = capsys.readouterr().out
    assert "Excluding target(s) that are now own/guild: [222, 333]" in out
    assert "No remaining targets to watch; stopping." in out


def test_target_watch_exits_cleanly_on_keyboard_interrupt(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(90, 222)],
    )
    attacks = []
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *a, **k: attacks.append((a, k))
    )

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(arena_mod.time, "sleep", interrupt)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
    )

    assert history == []
    assert attacks == []
    out = capsys.readouterr().out
    assert "10 rank(s) above you < 15" in out
    assert "Stopped." in out


def test_target_watch_warns_when_min_gap_exceeds_rank_band(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(place=19), _status(place=19)],
        candidates=[_entry(5, 222)],
    )
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *_a, **_k: None
    )

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        min_gap=15,
        once=True,
    )

    out = capsys.readouterr().out
    assert (
        "At rank 19 the community table's max attack width is about 13 ranks" in out
    )
    assert "--min-gap 15 may be unreachable at this rank" in out
    assert "The table is a guide only and CheckTargetRange stays authoritative" in out


def test_target_watch_skips_candidate_without_five_hero_defense(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(80, 222, heroes=[1, 2, 3, 4])],
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert history == []
    assert (
        "the candidate list did not return a 5-hero defense"
        in capsys.readouterr().out
    )


def test_target_watch_dry_run_matches_and_sends_no_attack(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[
            _entry(80, 222, heroes=[70, 35, 71, 62, 46], pet=6001, banner=9)
        ],
    )
    dry_calls = []
    client = _RecordingArenaClient()
    real_attack = arena_mod.run_arena_attack

    def spy_attack(client, status, target, team, **kwargs):
        dry_calls.append((target, kwargs))
        return real_attack(client, status, target, team, **kwargs)

    monkeypatch.setattr(arena_mod, "run_arena_attack", spy_attack)

    history = run_arena_target_watch(
        client,
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert len(dry_calls) == 1
    assert dry_calls[0][0].user_id == 222
    assert dry_calls[0][1]["dry_run"] is True
    assert dry_calls[0][1]["min_gap"] == 15
    # The runner owns the single dry-run completion line: the watcher must not
    # ask it to print (report=False) nor repeat anything itself.
    assert dry_calls[0][1]["report"] is False
    assert history[0]["target_user_id"] == 222
    assert history[0]["gap"] == 20
    assert history[0]["attacked"] is False
    # The shared preflight really ran, but the send did not.
    assert ApiAction.ARENA_CHECK_TARGET_RANGE.value in client.calls
    assert ApiAction.ARENA_ATTACK.value not in client.calls
    out = capsys.readouterr().out
    # Exactly the runner's dry-run line, and no live result line.
    message = "Dry-run: preflight passed; no arenaAttack was sent."
    assert out.count(message) == 1
    assert "Result:" not in out
    assert "target is rank 80, i.e. 20 rank(s) above you (required >= 15)" in out


def test_target_watch_dry_run_without_verified_target_raises(monkeypatch, capsys):
    """A dry-run where every preflight fails must fail the command (exit 1)."""
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status()],
        candidates=[_entry(80, 222)],
    )

    def failing_attack(*_args, **_kwargs):
        raise ArenaError("target is outside the range window")

    monkeypatch.setattr(arena_mod, "run_arena_attack", failing_attack)

    with pytest.raises(ArenaError, match="no target was verified"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            once=True,
        )

    out = capsys.readouterr().out
    assert "Attack preflight failed for" in out
    assert "(nothing was sent)" in out
    # No completion line pretends that the preflight passed.
    assert "Dry-run: preflight passed" not in out
    assert "Attack result" not in out


def test_target_watch_executes_once_and_verifies_defense(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status(), _status()],
        candidates=[_entry(80, 222)],
    )
    calls = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append((target, team, kwargs))
        return ArenaAttackResult(
            dry_run=False,
            accepted=True,
            win=True,
            old_place=100,
            new_place=80,
        )

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        execute=True,
        once=True,
    )

    assert len(calls) == 1
    target, team, kwargs = calls[0]
    assert target.user_id == 222
    assert team == ATTACK_TEAM
    assert kwargs["dry_run"] is False
    assert history[0]["attacked"] is True
    assert history[0]["win"] is True
    out = capsys.readouterr().out
    assert "Attack result: win=True" in out
    assert "Defense team changed" not in out


def test_target_watch_waits_when_gap_is_too_small(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(place=100), _status(place=100)],
        candidates=[_entry(90, 222)],
    )
    attacked = []
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *a, **k: attacked.append((a, k))
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert history == []
    assert attacked == []
    out = capsys.readouterr().out
    assert "10 rank(s) above you < 15" in out


def test_target_watch_never_targets_same_or_lower_rank(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(place=100), _status(place=100)],
        candidates=[_entry(110, 222)],
    )
    monitored = []
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *a, **k: monitored.append((a, k))
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        min_gap=0,
        once=True,
    )

    assert history == []
    assert monitored == []
    assert "is not above your rank 100" in capsys.readouterr().out


def test_target_watch_requires_preset(monkeypatch):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(80, 222)],
        presets={},
    )
    with pytest.raises(ArenaError, match="preset 'auto' was not found"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            once=True,
        )


def test_target_watch_uses_stored_default_when_team_omitted(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(80, 222)],
        presets={"auto": ATTACK_TEAM, "alt": ATTACK_TEAM},
    )
    monkeypatch.setattr(
        arena_mod, "get_default_team_name", lambda *_a, **_k: "alt"
    )
    monkeypatch.setattr(arena_mod, "run_arena_attack", lambda *_a, **_k: None)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert history
    assert "Attack team (alt)" in capsys.readouterr().out


def test_target_watch_uses_only_preset_when_team_omitted(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(80, 222)],
        presets={"solo": ATTACK_TEAM},
    )
    monkeypatch.setattr(arena_mod, "run_arena_attack", lambda *_a, **_k: None)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert history
    assert "Attack team (solo)" in capsys.readouterr().out


def test_target_watch_without_presets_omitted_team_guides_team_set(monkeypatch):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(80, 222)],
        presets={},
    )

    with pytest.raises(ArenaError, match="arena team set"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            target_heroes=TARGET_HEROES,
            once=True,
        )


def test_target_watch_with_several_presets_lists_names_and_guidance(monkeypatch):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(80, 222)],
        presets={"alpha": ATTACK_TEAM, "beta": ATTACK_TEAM},
    )

    with pytest.raises(ArenaError) as excinfo:
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            target_heroes=TARGET_HEROES,
            once=True,
        )

    message = str(excinfo.value)
    assert "alpha" in message and "beta" in message
    assert "--team" in message
    assert "arena team set <name> --default" in message


def test_multi_watch_resolves_team_per_account_when_omitted(monkeypatch):
    team_a = ArenaTeam(heroes=[11, 12, 13, 14, 15], favor={}, banners=[])
    team_b = ArenaTeam(heroes=[21, 22, 23, 24, 25], favor={}, banners=[])
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
    )
    monkeypatch.setattr(
        arena_mod,
        "load_arena_presets",
        lambda account, *_a, **_k: (
            {"a": team_a} if account == "Alice" else {"b": team_b}
        ),
    )
    monkeypatch.setattr(
        arena_mod,
        "get_default_team_name",
        lambda account, *_a, **_k: {"Alice": "a", "Bob": "b"}[account],
    )
    captured: dict[str, ArenaTeam] = {}

    def fake_snapshot_watch(_client, account, **kwargs):
        captured[account] = kwargs["team"]
        return []

    monkeypatch.setattr(
        arena_mod, "_run_snapshot_target_watch", fake_snapshot_watch
    )

    run_multi_arena_watch(
        MagicMock(), "Alice", target_heroes=None, once=True
    )
    run_multi_arena_watch(MagicMock(), "Bob", target_heroes=None, once=True)

    assert captured == {"Alice": team_a, "Bob": team_b}



def test_target_watch_from_snapshot_uses_loaded_snapshot_without_refreshing(
    monkeypatch,
):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        once=True,
    )

    assert history[0]["target_user_id"] == 222
    assert len(calls) == 1
    assert calls[0]["dry_run"] is True
    assert calls[0]["require_out_of_band"] is True
    assert calls[0]["force"] is True
    assert calls[0]["required_heroes"] == frozenset(TARGET_HEROES)


def test_target_watch_warns_when_defense_changed(monkeypatch, capsys):
    changed = ArenaTeam(heroes=[1, 2, 3, 4, 5], pet=6001, banners=[])
    _patch_watch(
        monkeypatch,
        statuses=[
            _status(defense=DEFENSE),
            _status(defense=DEFENSE),
            _status(defense=changed),
        ],
        candidates=[_entry(80, 222)],
    )
    monkeypatch.setattr(
        arena_mod,
        "run_arena_attack",
        lambda *a, **k: ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=80
        ),
    )

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        execute=True,
        once=True,
    )

    out = capsys.readouterr().out
    assert "Defense team changed during the attack" in out
    assert "No arenaSetHeroes call was made" in out


def test_target_watch_stops_without_attempts(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(attempts=0), _status(attempts=0)],
        candidates=[_entry(80, 222)],
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert history == []
    assert "No arena attack attempts left" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Snapshot watch abnormal exits and input guards
# ---------------------------------------------------------------------------


def test_snapshot_watch_stops_after_three_poll_failures(monkeypatch, capsys):
    reads = {"n": 0}

    def flaky_status(*_args, **_kwargs):
        reads["n"] += 1
        if reads["n"] == 1:
            return _status()
        raise ArenaError("status read failed")

    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        status_factory=flaky_status,
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
    )

    assert history == []
    out = capsys.readouterr().out
    assert "Poll 1 failed (status read failed)" in out
    assert "3/3 consecutive error(s)" in out


def test_snapshot_watch_stops_after_three_failed_attacks(monkeypatch, capsys):
    def failing_attack(client, status, target, team, **kwargs):
        raise ArenaError("target is outside the range window")

    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        attack=failing_attack,
    )

    # Three failed preflights for the same target stop the watch non-zero.
    with pytest.raises(
        ArenaError,
        match=(
            "Snapshot attack preflight failed 3 times for the same target; "
            "stopping. Nothing was sent."
        ),
    ):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            from_snapshot=True,
            execute=True,
        )

    assert len(calls) == 3
    out = capsys.readouterr().out
    assert "Resuming the watch (1/3)" in out
    assert "Resuming the watch (2/3)" in out
    # Preflight failures never reach arenaAttack, so they are reported as such
    # rather than as a rejected attack.
    assert "Snapshot attack preflight failed for" in out
    assert "(nothing was sent)" in out
    assert "was not sent" not in out
    assert "Attack result" not in out


def test_snapshot_watch_exits_cleanly_on_keyboard_interrupt(monkeypatch, capsys):
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222, heroes=[1, 2, 3, 4, 5])),
    )
    monkeypatch.setattr(arena_mod.time, "sleep", interrupt)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
    )

    assert history == []
    out = capsys.readouterr().out
    assert "does not match" in out
    assert "Stopped." in out


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"min_gap": -1}, "--min-gap"),
        ({"interval": 0}, "--interval"),
        ({"max_polls": 0}, "--max-polls"),
        ({"capture_retries": -1}, "--capture-retries"),
    ],
    ids=["min_gap", "interval", "max_polls", "capture_retries"],
)
def test_target_watch_rejects_invalid_parameters(overrides, match):
    with pytest.raises(ArenaError, match=match):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            **overrides,
        )


def test_target_watch_rejects_missing_user_id(monkeypatch):
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        statuses=[_status(user_id=None)],
    )

    with pytest.raises(ArenaError, match="Could not read your player id"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
        )


def test_target_watch_from_snapshot_requires_saved_snapshot(monkeypatch):
    _patch_snapshot_watch(monkeypatch, snapshot=None)

    with pytest.raises(ArenaError, match="No saved Arena snapshot"):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            from_snapshot=True,
        )


@pytest.mark.parametrize(
    ("heroes", "match"),
    [
        ([1, 2, 3, 4], "exactly 5 heroes"),
        ([1, 2, 3, 4, 4], "must be unique"),
        ([1, 2, 3, 4, 6000], "below 6000"),
    ],
    ids=["short", "duplicate", "pet_range"],
)
def test_target_watch_rejects_invalid_target_heroes(heroes, match):
    """``--target-heroes`` must be 5 distinct real hero ids (not pet ids)."""
    with pytest.raises(ArenaError, match=match):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=heroes,
        )


def test_target_watch_max_polls_bounds_polls_and_sleeps_interval(
    monkeypatch, capsys
):
    _patch_watch(
        monkeypatch,
        statuses=[_status()],
        candidates=[_entry(90, 222)],  # gap 10 < 15: never matches
    )
    status_reads: list[ArenaStatus] = []

    def counting_status(*_args, **_kwargs):
        status_reads.append(_status())
        return status_reads[-1]

    monkeypatch.setattr(arena_mod, "fetch_arena_status", counting_status)
    sleeps: list[int] = []
    monkeypatch.setattr(arena_mod.time, "sleep", sleeps.append)

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        max_polls=3,
        interval=7,
    )

    assert history == []
    # One initial status read plus exactly --max-polls loop polls.
    assert len(status_reads) == 4
    # Sleep happens between polls only; the last poll exits on the max check.
    assert sleeps == [7, 7]
    assert "Reached --max-polls 3" in capsys.readouterr().out


def test_snapshot_watch_poll_errors_reset_after_a_success(monkeypatch, capsys):
    """"Consecutive" is literal: a success clears the 3-error counter."""
    calls = {"n": 0}

    def flaky_status(*_args, **_kwargs):
        calls["n"] += 1
        # Call 1 is the initial status. Polls 1-2 and 4-5 fail; polls 3 and 6
        # succeed, so the fourth failure is the first of a new streak.
        if calls["n"] in (2, 3, 5, 6):
            raise ArenaError("status read failed")
        return _status()

    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(),
        status_factory=flaky_status,
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        max_polls=6,
    )

    assert history == []
    out = capsys.readouterr().out
    assert "Poll 4 failed (status read failed); 1/3 consecutive error(s)." in out
    assert "3/3 consecutive error(s)" not in out
    assert "Reached --max-polls 6" in out


def test_snapshot_watch_stops_without_attempts(monkeypatch, capsys):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        statuses=[_status(attempts=0)],
    )

    history = run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
    )

    assert history == []
    assert calls == []
    assert "No arena attack attempts left" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# multi arena-watch (per-account snapshot watch summary)
# ---------------------------------------------------------------------------


def test_multi_arena_watch_requires_saved_snapshot(monkeypatch):
    _patch_snapshot_watch(monkeypatch, snapshot=None)

    with pytest.raises(ArenaError, match="arena find-enemies"):
        run_multi_arena_watch(
            MagicMock(), "Alice", team_name="auto", target_heroes=None, once=True
        )


def test_multi_arena_watch_capture_fetches_and_saves_once(monkeypatch, capsys):
    entries = [_entry(20, 333)]
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=None,
        top=_top(_entry(20, 333), own_place=100),
    )
    monkeypatch.setattr(
        arena_mod,
        "load_arena_snapshot",
        lambda *_a, **_k: pytest.fail("--capture must not load a saved snapshot"),
    )
    monkeypatch.setattr(arena_mod, "fetch_own_place", lambda *_a, **_k: 100)
    find_calls = {"n": 0}

    def fake_candidates(*_args, **_kwargs):
        find_calls["n"] += 1
        return list(entries)

    # The snapshot watch itself must not call findEnemies; only the single
    # capture at start does.
    monkeypatch.setattr(arena_mod, "fetch_arena_candidates", fake_candidates)
    saved: list[tuple] = []
    monkeypatch.setattr(
        arena_mod,
        "save_arena_snapshot",
        lambda account, snapshot, mode=None: saved.append((account, snapshot))
        or snapshot,
    )

    summary = run_multi_arena_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=None,
        once=True,
        capture=True,
    )

    assert find_calls["n"] == 1
    assert len(saved) == 1
    assert saved[0][0] == "Alice"
    assert [entry.user_id for entry in saved[0][1].candidates] == [333]
    assert saved[0][1].own_place == 100
    assert "the watch does not re-fetch" in capsys.readouterr().out
    # The captured snapshot is the one watched, and the capture never attacks.
    assert [call["target"].user_id for call in calls] == [333]
    assert calls[0]["dry_run"] is True
    assert summary["state"] == "dry-run"
    assert summary["target_user_id"] == 333


def test_multi_arena_watch_capture_without_candidates_raises(monkeypatch):
    _patch_snapshot_watch(
        monkeypatch,
        snapshot=None,
        top=_top(_entry(20, 333), own_place=100),
    )
    monkeypatch.setattr(arena_mod, "fetch_own_place", lambda *_a, **_k: 100)
    monkeypatch.setattr(arena_mod, "fetch_arena_candidates", lambda *_a, **_k: [])
    saved: list[tuple] = []
    monkeypatch.setattr(
        arena_mod,
        "save_arena_snapshot",
        lambda account, snapshot, mode=None: saved.append((account, snapshot))
        or snapshot,
    )

    with pytest.raises(ArenaError, match="no saved 5-hero candidate"):
        run_multi_arena_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=None,
            once=True,
            capture=True,
        )

    # The empty capture is still saved before the existing candidate error.
    assert len(saved) == 1


def test_multi_arena_watch_omitted_heroes_watches_highest_and_dry_runs(
    monkeypatch,
):
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222), _entry(20, 333)),
        top=_top(_entry(20, 333), _entry(40, 222), own_place=100),
    )

    summary = run_multi_arena_watch(
        MagicMock(), "Bob", team_name="auto", target_heroes=None, once=True
    )

    # Highest saved candidate (place 20) is the only watched target.
    assert [call["target"].user_id for call in calls] == [333]
    assert calls[0]["dry_run"] is True
    assert calls[0]["required_heroes"] == frozenset(TARGET_HEROES)
    assert summary["account"] == "Bob"
    assert summary["state"] == "dry-run"
    assert summary["target_user_id"] == 333
    assert summary["target_place"] == 20
    assert summary["dry_run"] is True


def test_multi_arena_watch_target_heroes_watches_up_to_three(monkeypatch, capsys):
    entries = [_entry(place, 200 + place) for place in (10, 20, 30, 40)]
    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(*entries),
        top=_top(*entries, own_place=100),
    )

    summary = run_multi_arena_watch(
        MagicMock(),
        "Carol",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        once=True,
    )

    assert "Watching 3 saved target(s)" in capsys.readouterr().out
    # Out-of-band places 10/20/30 qualify; the lowest place is attacked first
    # and a verified dry-run ends the watch.
    assert [call["target"].user_id for call in calls] == [210]
    assert summary["state"] == "dry-run"
    assert summary["target_place"] == 10


def test_multi_arena_watch_rejected_is_not_an_error(monkeypatch):
    def reject(*_args, **_kwargs):
        raise ArenaAttackRejected("NotAvailable")

    _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(20, 333)),
        top=_top(_entry(20, 333), own_place=100),
        attack=reject,
    )

    summary = run_multi_arena_watch(
        MagicMock(),
        "Dave",
        team_name="auto",
        target_heroes=None,
        once=True,
        execute=True,
    )

    assert summary["state"] == "rejected"
    assert summary["target_user_id"] == 333
    assert "NotAvailable" in summary["message"]


def test_watch_loop_returns_without_polling_when_cancelled():
    history = arena_mod._watch_loop(
        targets=[_entry(20, 333)],
        team=ATTACK_TEAM,
        interval=1,
        once=True,
        max_polls=None,
        execute=True,
        record_mode="snapshot",
        attempts_check_first=True,
        load_poll=lambda _index: pytest.fail("cancelled loop must not poll"),
        read_status=lambda: pytest.fail("cancelled loop must not read status"),
        announce=None,
        evaluate=lambda *_args: pytest.fail("cancelled loop must not evaluate"),
        rank_check=lambda *_args: "",
        send=lambda *_args: pytest.fail("cancelled loop must not send"),
        attack_kind="Snapshot attack",
        should_stop=lambda: True,
        wait=lambda _timeout: False,
    )

    assert history == []


def test_watch_loop_skips_send_when_cancelled_before_attack(capsys):
    decisions = iter([False, True])
    sends: list = []

    def load_poll(_index):
        return arena_mod._WatchPoll(
            status=_status(),
            entries={333: _entry(20, 333)},
            own_place=100,
            excluded=set(),
        )

    def evaluate(_poll, _targets):
        return [
            arena_mod._WatchMatch(
                place=20,
                entry=_entry(20, 333),
                gap=80,
                record_extra={"max_gap": 30, "out_of_band": True},
            )
        ]

    history = arena_mod._watch_loop(
        targets=[_entry(20, 333)],
        team=ATTACK_TEAM,
        interval=1,
        once=True,
        max_polls=None,
        execute=True,
        record_mode="snapshot",
        attempts_check_first=True,
        load_poll=load_poll,
        read_status=lambda: _status(),
        announce=None,
        evaluate=evaluate,
        rank_check=lambda *_args: "",
        send=lambda *_args: sends.append(_args) or ArenaAttackResult(
            dry_run=False, accepted=True
        ),
        attack_kind="Snapshot attack",
        should_stop=lambda: next(decisions, True),
        wait=lambda _timeout: False,
    )

    assert sends == []
    assert history == []
    assert "stopped before sending" in capsys.readouterr().out


def test_multi_arena_watch_cancelled_returns_without_sending(monkeypatch):
    from hw_genie import runner

    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(20, 333)),
        top=_top(_entry(20, 333), own_place=100),
    )
    runner.request_cancel()
    try:
        summary = run_multi_arena_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=None,
            once=True,
            execute=True,
        )
    finally:
        runner.reset_cancel()

    assert calls == []
    assert summary["state"] == "no-attack"
    assert summary["message"] == (
        "No watched target reached out-of-band; nothing was sent."
    )


def test_multi_watch_summary_uses_the_terminal_outcome():
    history = [
        {
            "target_user_id": 111,
            "target_place": 40,
            "attacked": False,
            "win": None,
            "dry_run": False,
            "error": "preflight failed",
        },
        {
            "target_user_id": 222,
            "target_place": 20,
            "attacked": True,
            "win": True,
            "dry_run": False,
        },
    ]

    summary = arena_mod._multi_watch_summary("Alice", history, execute=True)

    assert summary["state"] == "attacked"
    assert summary["win"] is True
    assert summary["target_user_id"] == 222
    assert summary["target_place"] == 20


def test_live_watch_passes_a_callable_excluded_loader_that_rereads(monkeypatch):
    """The last gate must be the loader, not the set read before the poll."""
    user_id = 111
    reads = {"registered": 0, "clan": 0}
    # Off during setup (so the target is eligible), on once the loader is
    # called: this is the "guild invite / registration landed mid-poll" state
    # the loader must see.
    armed = {"on": False}

    def registered():
        reads["registered"] += 1
        return {222} if armed["on"] else set()

    def clan(*_args, **_kwargs):
        reads["clan"] += 1
        return {333} if armed["on"] else set()

    _patch_watch(
        monkeypatch,
        statuses=[_status(user_id=user_id), _status(user_id=user_id)],
        candidates=[_entry(80, 222)],
    )
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", registered)
    monkeypatch.setattr(arena_mod, "fetch_clan_member_ids", clan)

    captured = {}

    def fake_attack(client, status, target, team, **kwargs):
        captured.update(kwargs)
        return ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=80
        )

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        execute=True,
        once=True,
    )

    loader = captured["excluded_loader"]
    assert callable(loader)
    before = dict(reads)
    armed["on"] = True
    fresh = loader()
    # Calling the loader re-reads both sources (registered accounts + clan) and
    # still includes our own id, so a guild invite between poll and send is seen.
    assert isinstance(fresh, set)
    assert {user_id, 222, 333} <= fresh
    assert reads == {
        "registered": before["registered"] + 1,
        "clan": before["clan"] + 1,
    }


def test_snapshot_watch_passes_a_callable_excluded_loader_that_rereads(monkeypatch):
    user_id = 111
    reads = {"registered": 0, "clan": 0}
    armed = {"on": False}

    def registered():
        reads["registered"] += 1
        return {222} if armed["on"] else set()

    def clan(*_args, **_kwargs):
        reads["clan"] += 1
        return {333} if armed["on"] else set()

    def winning_attack(client, status, target, team, **kwargs):
        return ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=100, new_place=40
        )

    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        statuses=[_status(user_id=user_id), _status(user_id=user_id)],
        attack=winning_attack,
    )
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", registered)
    monkeypatch.setattr(arena_mod, "fetch_clan_member_ids", clan)

    run_arena_target_watch(
        MagicMock(),
        "Alice",
        team_name="auto",
        target_heroes=TARGET_HEROES,
        from_snapshot=True,
        execute=True,
    )

    assert len(calls) == 1
    loader = calls[0]["excluded_loader"]
    assert callable(loader)
    before = dict(reads)
    armed["on"] = True
    fresh = loader()
    assert isinstance(fresh, set)
    assert {user_id, 222, 333} <= fresh
    assert reads == {
        "registered": before["registered"] + 1,
        "clan": before["clan"] + 1,
    }


def test_live_watch_aborts_immediately_on_uncertain_attack(monkeypatch, capsys):
    _patch_watch(
        monkeypatch,
        statuses=[_status(), _status(), _status()],
        candidates=[_entry(80, 222)],
    )
    calls: list[int] = []

    def uncertain_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        raise ArenaAttackUncertain("outcome is unknown")

    monkeypatch.setattr(arena_mod, "run_arena_attack", uncertain_attack)

    with pytest.raises(ArenaAttackUncertain):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            execute=True,
            max_polls=3,
        )

    # The result is unknown: never resend and never report it as a preflight.
    assert calls == [222]
    out = capsys.readouterr().out
    assert "Resuming the watch" not in out
    assert "preflight failed" not in out


def test_snapshot_watch_aborts_immediately_on_uncertain_attack(monkeypatch, capsys):
    def uncertain_attack(client, status, target, team, **kwargs):
        raise ArenaAttackUncertain("outcome is unknown")

    calls = _patch_snapshot_watch(
        monkeypatch,
        snapshot=_snapshot(_entry(40, 222)),
        top=_top(_entry(40, 222)),
        statuses=[_status(), _status(), _status()],
        attack=uncertain_attack,
    )

    with pytest.raises(ArenaAttackUncertain):
        run_arena_target_watch(
            MagicMock(),
            "Alice",
            team_name="auto",
            target_heroes=TARGET_HEROES,
            from_snapshot=True,
            execute=True,
            max_polls=3,
        )

    assert len(calls) == 1
    out = capsys.readouterr().out
    assert "Resuming the watch" not in out
    assert "Snapshot attack preflight failed" not in out
