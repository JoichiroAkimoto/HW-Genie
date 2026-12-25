"""Tests for `arena auto` (guild exclusion, highest target, gated attack)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Callable
from unittest.mock import MagicMock

import pytest

from hw_genie.commands import arena as arena_mod
from hw_genie.commands.arena import (
    ArenaAttackResult,
    ArenaAttackUncertain,
    ArenaError,
    ArenaStatus,
    ArenaTeam,
    ArenaTopEntry,
    fetch_clan_member_ids,
    run_arena_auto,
    select_auto_targets,
)
from hw_genie.core.battle_log import PlanCandidate, lineup_key_from_ids
from hw_genie.core.client import ApiAction

PLAN_HEROES = [1, 2, 3, 4, 5]
PLAN_PET = 6001
PLAN_BANNER = 2


def _entry(
    place: int,
    user_id: int,
    *,
    heroes: list[int] | None = None,
    pet: int | None = PLAN_PET,
    banner: int | None = PLAN_BANNER,
) -> ArenaTopEntry:
    return ArenaTopEntry(
        place=place,
        user_id=user_id,
        heroes=heroes if heroes is not None else list(PLAN_HEROES),
        pet=pet,
        banner=banner,
    )


def _plan(
    *,
    recommended: bool = True,
    heroes: list[int] | None = None,
    pet: int | None = PLAN_PET,
    banner: int | None = PLAN_BANNER,
    key: str | None = None,
    favor: dict[int, int] | None = None,
    tier: str = "same_defender",
) -> PlanCandidate:
    lineup = list(heroes if heroes is not None else PLAN_HEROES)
    return PlanCandidate(
        attacker_lineup_key=(
            key if key is not None else lineup_key_from_ids(lineup, pet, banner)
        ),
        heroes_summary=",".join(str(hero) for hero in lineup),
        pet_id=pet,
        banner_id=banner,
        battles=3,
        wins=3,
        win_rate=1.0,
        wilson_low=0.4,
        last_seen=None,
        tier=tier,
        recommended=recommended,
        favor=dict(favor or {}),
    )


def _status(
    saved_team: ArenaTeam | None = None,
    attempts: int | None = 5,
    user_id: int | None = 111,
) -> ArenaStatus:
    return ArenaStatus(
        place=10,
        grand_place=20,
        user_id=user_id,
        name="Alice",
        attempts=attempts,
        cooldown=0,
        saved_team=saved_team,
    )


def _patch_attack(
    monkeypatch, *, win: bool | None | Callable = True, accepted: bool = True
) -> list[dict]:
    """Patch ``run_arena_attack`` and record every call's arguments.

    Dry-run calls return ``accepted=False`` like the real preflight so callers
    cannot mistake a verified plan for a sent attack.
    """
    calls: list[dict] = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append({"target": target, "team": team, **kwargs})
        if kwargs.get("dry_run"):
            return ArenaAttackResult(dry_run=True, accepted=False)
        resolved_win = win(target) if callable(win) else win
        return ArenaAttackResult(
            dry_run=False,
            accepted=accepted,
            win=resolved_win,
            old_place=10,
            new_place=target.place,
        )

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)
    return calls


def _patch_auto(
    monkeypatch,
    *,
    candidates: list[ArenaTopEntry],
    saved_team: ArenaTeam | None = None,
    clan_member_ids: set[int] | None = None,
    plans=None,
) -> list[dict]:
    """Patch the read-only helpers and return the captured query_plans kwargs."""
    monkeypatch.setattr(
        arena_mod, "fetch_arena_status", lambda *a, **k: _status(saved_team)
    )
    monkeypatch.setattr(
        arena_mod,
        "fetch_clan_member_ids",
        lambda *a, **k: set(clan_member_ids or ()),
    )
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", lambda: set())
    monkeypatch.setattr(
        arena_mod, "fetch_arena_candidates", lambda *a, **k: list(candidates)
    )
    plan_calls: list[dict] = []

    def fake_query_plans(**kwargs):
        plan_calls.append(kwargs)
        if plans is None:
            return [_plan()]
        return plans(kwargs["defender_id"])

    monkeypatch.setattr(arena_mod, "query_plans", fake_query_plans)
    return plan_calls


class FakeClanClient:
    def __init__(self, detail: dict, *, ok: bool = True, error: str | None = None):
        self.detail = detail
        self.ok = ok
        self.error = error

    def clan_get_info(self):
        return SimpleNamespace(
            is_success=self.ok,
            detail=self.detail,
            error_name=self.error,
            status=SimpleNamespace(value="ERROR"),
        )

    def sleep(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Clan parsing
# ---------------------------------------------------------------------------


def test_fetch_clan_member_ids_parses_members():
    client = FakeClanClient(
        {
            "response": {
                "clan": {
                    "members": {
                        "111": {"id": "111"},
                        "222": {"id": "222"},
                    }
                }
            }
        }
    )
    assert fetch_clan_member_ids(client) == {111, 222}


def test_fetch_clan_member_ids_empty_clan_aborts():
    """An empty ``clan`` object is unverified, not a known no-clan response."""
    with pytest.raises(ArenaError, match="empty 'clan'"):
        fetch_clan_member_ids(FakeClanClient({"response": {"clan": {}}}))


def test_fetch_clan_member_ids_empty_members_aborts():
    client = FakeClanClient({"response": {"clan": {"id": "1", "members": {}}}})
    with pytest.raises(ArenaError, match="without members"):
        fetch_clan_member_ids(client)


@pytest.mark.parametrize(
    "members",
    [
        {"111": {"id": "111"}, "bad-member": {}},
        {"not-an-id": {"name": "Bob"}},
    ],
    ids=["mixed", "single"],
)
def test_fetch_clan_member_ids_unparseable_entry_aborts(members):
    client = FakeClanClient({"response": {"clan": {"id": "1", "members": members}}})
    with pytest.raises(ArenaError, match="without a valid player id"):
        fetch_clan_member_ids(client)


def test_fetch_clan_member_ids_missing_clan_aborts():
    with pytest.raises(ArenaError, match="missing 'clan'"):
        fetch_clan_member_ids(FakeClanClient({"response": {}}))


def test_fetch_clan_member_ids_malformed_members_aborts():
    client = FakeClanClient({"response": {"clan": {"members": ["111"]}}})
    with pytest.raises(ArenaError, match="members"):
        fetch_clan_member_ids(client)


@pytest.mark.parametrize("error_name", ["NotFound", "NotAvailable"])
def test_fetch_clan_member_ids_no_clan_error_is_empty(error_name):
    client = FakeClanClient({}, ok=False, error=error_name)
    assert fetch_clan_member_ids(client) == set()


def test_fetch_clan_member_ids_real_error_aborts():
    client = FakeClanClient({}, ok=False, error="NetworkError")
    with pytest.raises(ArenaError):
        fetch_clan_member_ids(client)


# ---------------------------------------------------------------------------
# Target selection
# ---------------------------------------------------------------------------


def test_select_auto_targets_excludes_guild_below_and_incomplete():
    candidates = [
        _entry(5, 100),
        _entry(3, 200),  # guild
        _entry(4, 300),
        _entry(1, 400, heroes=[1, 2, 3]),  # incomplete lineup
        _entry(20, 500),  # below own rank
    ]
    selected = select_auto_targets(candidates, own_place=10, blocked_user_ids={200})

    assert [entry.user_id for entry in selected] == [300, 100]


def test_select_auto_targets_excludes_own_and_attempted_ids():
    candidates = [_entry(3, 100), _entry(4, 200), _entry(5, 300)]
    selected = select_auto_targets(
        candidates,
        own_place=10,
        blocked_user_ids={100},
        exclude_user_ids={200},
    )

    assert [entry.user_id for entry in selected] == [300]


# ---------------------------------------------------------------------------
# run_arena_auto
# ---------------------------------------------------------------------------


def test_run_arena_auto_excludes_registered_own_accounts(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    monkeypatch.setattr(
        arena_mod, "fetch_registered_account_ids", lambda: {222}
    )
    attacked = []
    monkeypatch.setattr(
        arena_mod, "run_arena_attack", lambda *a, **k: attacked.append((a, k))
    )

    history = run_arena_auto(MagicMock(), execute=True)

    assert history == []
    assert attacked == []
    assert "No eligible target" in capsys.readouterr().out


def test_run_arena_auto_rereads_registered_accounts_before_send(
    monkeypatch, capsys
):
    """A second registration read must add the target and stop the send."""
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    reads = {"n": 0}

    def registered_accounts():
        reads["n"] += 1
        # The candidate-selection read is empty; only the pre-send re-read
        # (the second read) reports the target as a registered account.
        return {222} if reads["n"] == 2 else set()

    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", registered_accounts)
    client = _RecordingClient()

    with pytest.raises(ArenaError, match="live preflight"):
        run_arena_auto(client, execute=True, max_attacks=1)

    assert reads["n"] >= 2
    assert ApiAction.ARENA_ATTACK.value not in client.calls
    out = capsys.readouterr().out
    assert "is now an own/guild account; skipping. No attack was sent." in out
    assert "now an own/guild account" in out


def test_run_arena_auto_rereads_clan_members_before_send(monkeypatch, capsys):
    """A guild invite accepted during the preflight must stop the send."""
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    reads = {"n": 0}

    def clan_members(*_args, **_kwargs):
        reads["n"] += 1
        return {222} if reads["n"] == 2 else set()

    monkeypatch.setattr(arena_mod, "fetch_clan_member_ids", clan_members)
    client = _RecordingClient()

    with pytest.raises(ArenaError, match="live preflight"):
        run_arena_auto(client, execute=True, max_attacks=1)

    assert reads["n"] >= 2
    assert ApiAction.ARENA_ATTACK.value not in client.calls
    out = capsys.readouterr().out
    assert "is now an own/guild account; skipping. No attack was sent." in out
    assert "now an own/guild account" in out


def test_run_arena_auto_aborts_without_user_id(monkeypatch):
    plan_calls = _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    monkeypatch.setattr(
        arena_mod, "fetch_arena_status", lambda *a, **k: _status(user_id=None)
    )
    calls = _patch_attack(monkeypatch)

    with pytest.raises(ArenaError, match="player id"):
        run_arena_auto(MagicMock(), execute=True)

    assert plan_calls == []
    assert calls == []


def test_run_arena_auto_dry_run_chooses_highest_non_guild(monkeypatch, capsys):
    _patch_auto(
        monkeypatch,
        candidates=[_entry(4, 200), _entry(5, 222)],
        clan_member_ids={200},
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=False)

    assert len(calls) == 1
    assert calls[0]["target"].user_id == 222
    assert calls[0]["dry_run"] is True
    assert len(history) == 1
    assert history[0]["target_user_id"] == 222
    assert history[0]["dry_run"] is True
    assert history[0]["attacked"] is False
    # The pre-send exclusion set is re-read and forwarded to the attack gate.
    assert 111 in calls[0]["excluded_user_ids"]
    assert 222 not in calls[0]["excluded_user_ids"]
    # The completion line itself is printed by ``run_arena_attack`` (covered by
    # the real-client dry-run test); the runner must not add a second one.
    out = capsys.readouterr().out
    assert "Dry-run" not in out


def test_run_arena_auto_team_matches_plan_and_uses_plan_favor(
    monkeypatch, capsys
):
    saved = ArenaTeam(
        heroes=list(PLAN_HEROES),
        pet=6009,
        favor={1: 6002, 9: 6003},
        banners=[7],
    )
    plan_favor = {1: 6011}
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        saved_team=saved,
        plans=lambda _defender_id: [_plan(favor=plan_favor)],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert len(calls) == 1
    target, team = calls[0]["target"], calls[0]["team"]
    assert target.user_id == 222
    assert team.pet == PLAN_PET
    assert team.banner == PLAN_BANNER
    banner = team.banners[0] if team.banners else None
    assert lineup_key_from_ids(team.heroes, team.pet, banner) == (
        lineup_key_from_ids(PLAN_HEROES, PLAN_PET, PLAN_BANNER)
    )
    # The observed plan's favor wins; saved favor is not inherited.
    assert team.favor == plan_favor
    assert history[0]["attacked"] is True
    assert history[0]["favor"] == plan_favor
    assert history[0]["pet"] == PLAN_PET
    assert history[0]["banner"] == PLAN_BANNER
    out = capsys.readouterr().out
    assert "The observed plan has no favor for hero(es) [2, 3, 4, 5]" in out
    assert "Favor: 1=6011" in out


def test_run_arena_auto_does_not_fall_back_to_saved_favor(monkeypatch, capsys):
    saved = ArenaTeam(
        heroes=list(PLAN_HEROES),
        pet=6009,
        favor={1: 6002},
        banners=[7],
    )
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        saved_team=saved,
        plans=lambda _defender_id: [_plan(favor={})],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=False)

    assert len(calls) == 1
    assert calls[0]["dry_run"] is True
    assert history[0]["favor"] == {}
    out = capsys.readouterr().out
    assert "The observed plan has no favor for hero(es) [1, 2, 3, 4, 5]" in out
    assert "Favor: -" in out


def test_run_arena_auto_does_not_inherit_saved_pet_or_banner(monkeypatch):
    """A plan with no pet/banner must not borrow the saved team's pet/banner."""
    saved = ArenaTeam(
        heroes=list(PLAN_HEROES),
        pet=6009,
        favor={},
        banners=[7],
    )
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        saved_team=saved,
        plans=lambda _defender_id: [_plan(pet=None, banner=None)],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=False)

    assert len(calls) == 1
    team = calls[0]["team"]
    assert team.pet is None
    assert team.banners == []
    assert history[0]["pet"] is None
    assert history[0]["banner"] is None


def test_run_arena_auto_executes_once(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert len(calls) == 1
    target, team, kwargs = calls[0]["target"], calls[0]["team"], calls[0]
    assert target.user_id == 222
    assert team.heroes == PLAN_HEROES
    assert kwargs["dry_run"] is False
    assert history[0]["dry_run"] is False
    assert history[0]["attacked"] is True
    assert history[0]["win"] is True
    assert "Attack result: win=True" in capsys.readouterr().out


def test_run_arena_auto_skips_team_that_does_not_match_plan(
    monkeypatch, capsys
):
    plan_calls = _patch_auto(
        monkeypatch,
        candidates=[_entry(4, 333), _entry(5, 222)],
        plans=lambda defender_id: [
            _plan(key="not-the-resolved-lineup")
            if defender_id == "333"
            else _plan()
        ],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert [call["target"].user_id for call in calls] == [222]
    assert [call["defender_id"] for call in plan_calls] == ["333", "222"]
    assert history[0]["target_user_id"] == 222
    assert "does not match the plan lineup" in capsys.readouterr().out


def test_run_arena_auto_does_not_attack_without_gate(monkeypatch, capsys):
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        plans=lambda _defender_id: [_plan(recommended=False)],
    )
    attacked = []
    monkeypatch.setattr(
        arena_mod,
        "run_arena_attack",
        lambda *a, **k: attacked.append((a, k)),
    )

    history = run_arena_auto(MagicMock(), execute=True)

    assert history == []
    assert attacked == []
    assert "No target has a plan that meets the gate" in capsys.readouterr().out


def test_run_arena_auto_uses_next_recommended_plan(monkeypatch, capsys):
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        plans=lambda _defender_id: [
            _plan(key="not-the-resolved-lineup"),
            _plan(),
        ],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert len(calls) == 1
    target, team = calls[0]["target"], calls[0]["team"]
    assert target.user_id == 222
    assert team.heroes == PLAN_HEROES
    assert team.pet == PLAN_PET
    assert team.banner == PLAN_BANNER
    assert history[0]["attacker_heroes"] == PLAN_HEROES
    assert "trying the next recommended plan" in capsys.readouterr().out


def test_run_arena_auto_falls_back_to_next_target_without_plan(
    monkeypatch, capsys
):
    plan_calls = _patch_auto(
        monkeypatch,
        candidates=[_entry(4, 333), _entry(5, 222)],
        plans=lambda defender_id: (
            [_plan(recommended=False)] if defender_id == "333" else [_plan()]
        ),
    )
    calls = _patch_attack(monkeypatch)

    run_arena_auto(MagicMock(), execute=True, max_attacks=2)

    assert [call["target"].user_id for call in calls] == [222]
    # 333 (no plan) and 222 (attacked) are both excluded from later loops.
    assert [call["defender_id"] for call in plan_calls] == ["333", "222"]
    assert plan_calls[0]["defender_lineup_key"] == lineup_key_from_ids(
        PLAN_HEROES, PLAN_PET, PLAN_BANNER
    )
    assert "No eligible target" in capsys.readouterr().out


def test_run_arena_auto_requires_same_defender_by_default(
    monkeypatch, capsys
):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    seen_tiers: list = []

    def fake_query_plans(**kwargs):
        # The gate itself is the corpus query's job: this fake only records the
        # tier filter the runner asked for and returns nothing.
        seen_tiers.append(kwargs["tiers"])
        return []

    monkeypatch.setattr(arena_mod, "query_plans", fake_query_plans)
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True)

    assert seen_tiers == [("same_defender",)]
    assert history == []
    assert calls == []
    assert "same-lineup history ignored; use --allow-same-lineup" in (
        capsys.readouterr().out
    )


def test_run_arena_auto_allows_same_lineup_when_requested(monkeypatch):
    plan_calls = _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        plans=lambda _defender_id: [_plan(tier="same_lineup")],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=False, allow_same_lineup=True)

    assert history[0]["target_user_id"] == 222
    assert plan_calls[0]["tiers"] is None
    assert calls[0]["dry_run"] is True


def test_run_arena_auto_refreshes_candidates_until_plan(monkeypatch, capsys):
    calls = {"n": 0}
    monkeypatch.setattr(
        arena_mod, "fetch_arena_status", lambda *a, **k: _status(None)
    )
    monkeypatch.setattr(arena_mod, "fetch_clan_member_ids", lambda *a, **k: set())
    monkeypatch.setattr(arena_mod, "fetch_registered_account_ids", lambda: set())

    def fake_candidates(*_args, **_kwargs):
        calls["n"] += 1
        return [_entry(5, 333)] if calls["n"] == 1 else [_entry(6, 222)]

    monkeypatch.setattr(arena_mod, "fetch_arena_candidates", fake_candidates)
    plan_calls: list[dict] = []

    def fake_query_plans(**kwargs):
        plan_calls.append(kwargs)
        return [_plan(recommended=False)] if kwargs["defender_id"] == "333" else [_plan()]

    monkeypatch.setattr(arena_mod, "query_plans", fake_query_plans)
    attack_calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=False, candidate_retries=2)

    assert calls["n"] == 2
    assert len(attack_calls) == 1
    assert attack_calls[0]["dry_run"] is True
    assert history[0]["target_user_id"] == 222
    # History comes only from this account's own attacks.
    assert {call["attacker_player_id"] for call in plan_calls} == {111}
    assert "refreshing candidates (1/2)" in capsys.readouterr().out


def test_run_arena_auto_forwards_gate_kwargs(monkeypatch):
    plan_calls = _patch_auto(
        monkeypatch, candidates=[_entry(5, 222)], saved_team=None
    )
    _patch_attack(monkeypatch)

    run_arena_auto(
        MagicMock(),
        execute=False,
        min_samples=4,
        min_win_rate=0.75,
        game_version="1.2.3",
    )

    assert len(plan_calls) == 1
    kwargs = plan_calls[0]
    assert kwargs["min_samples"] == 4
    assert kwargs["min_win_rate"] == 0.75
    assert kwargs["game_version"] == "1.2.3"
    assert kwargs["battle_type"] == "arena"
    assert kwargs["defender_id"] == "222"
    assert kwargs["attacker_player_id"] == 111
    assert kwargs["tiers"] == ("same_defender",)


def test_run_arena_auto_dry_run_moves_to_next_candidate(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls: list[int] = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        if target.user_id == 333:
            raise ArenaError("target is outside the range window")
        return ArenaAttackResult(dry_run=True, accepted=False)

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_auto(MagicMock(), execute=False)

    assert calls == [333, 222]
    assert [record["target_user_id"] for record in history] == [333, 222]
    assert history[0]["attacked"] is False
    assert "error" in history[0]
    out = capsys.readouterr().out
    assert "trying the next candidate" in out


def test_run_arena_auto_dry_run_raises_when_every_candidate_fails(monkeypatch):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls: list[int] = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        raise ArenaError("target is outside the range window")

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    with pytest.raises(ArenaError, match="failed the dry-run preflight"):
        run_arena_auto(MagicMock(), execute=False)

    assert calls == [333, 222]


def test_run_arena_auto_stops_after_loss_by_default(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls = _patch_attack(monkeypatch, win=False)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=2)

    assert [call["target"].user_id for call in calls] == [333]
    assert len(history) == 1
    assert history[0]["win"] is False
    assert "Stopping after a loss" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_attacks": 0}, "--max-attacks"),
        ({"min_win_rate": -0.1}, "--min-win-rate"),
        ({"min_win_rate": 1.1}, "--min-win-rate"),
    ],
    ids=["max_attacks", "win_rate_low", "win_rate_high"],
)
def test_run_arena_auto_rejects_invalid_gate_params(kwargs, match):
    with pytest.raises(ArenaError, match=match):
        run_arena_auto(MagicMock(), **kwargs)


def test_run_arena_auto_no_stop_on_loss_skips_attempted_target(
    monkeypatch, capsys
):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls = _patch_attack(monkeypatch, win=lambda target: target.user_id == 222)

    history = run_arena_auto(
        MagicMock(), execute=True, max_attacks=2, stop_on_loss=False
    )

    assert [call["target"].user_id for call in calls] == [333, 222]
    assert [record["target_user_id"] for record in history] == [333, 222]
    assert history[0]["win"] is False
    assert history[1]["win"] is True
    assert "Stopping after a loss" not in capsys.readouterr().out


def test_run_arena_auto_not_enough_does_not_count_as_attack(
    monkeypatch, capsys
):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        return ArenaAttackResult(
            dry_run=False,
            accepted=False,
            warning="Arena attack not sent: not enough attack attempts (NotEnough).",
        )

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=2)

    # Break after the unsent attack: no second target and no budget consumed.
    assert calls == [333]
    assert len(history) == 1
    assert history[0]["attacked"] is False
    assert history[0]["win"] is None
    assert history[0]["warning"].startswith("Arena attack not sent")
    out = capsys.readouterr().out
    assert "Attack result" not in out
    assert "loss" not in out.lower()
    # The warning is printed exactly once (the runner owns the output line for
    # the automated path and ``run_arena_attack`` is called with report=False).
    assert out.count("not enough attack attempts") == 1


def test_run_arena_auto_propagates_uncertain_attack(monkeypatch):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])

    def fake_attack(*_args, **_kwargs):
        raise ArenaAttackUncertain("outcome is unknown")

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    with pytest.raises(ArenaAttackUncertain):
        run_arena_auto(MagicMock(), execute=True)


def test_run_arena_auto_presend_error_falls_through_to_next_target(
    monkeypatch, capsys
):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls: list[int] = []

    def fake_attack(client, status, target, team, **kwargs):
        calls.append(target.user_id)
        if target.user_id == 333:
            raise ArenaError("target did not appear in the candidate list")
        return ArenaAttackResult(
            dry_run=False, accepted=True, win=True, old_place=10, new_place=5
        )

    monkeypatch.setattr(arena_mod, "run_arena_attack", fake_attack)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert calls == [333, 222]
    assert [record["target_user_id"] for record in history] == [333, 222]
    assert history[0]["attacked"] is False
    assert "target did not appear" in history[0]["error"]
    assert history[1]["attacked"] is True
    assert "skip rank 4" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Safety stops and RPC boundary
# ---------------------------------------------------------------------------


class _RecordingClient:
    """Client stub that records every RPC name it is asked to send."""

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
            res.detail = {"response": {"arenaPlace": "10"}}
        elif ApiAction.ARENA_CHECK_TARGET_RANGE.value in names:
            res.detail = {"response": {"222": True}}
        else:
            res.detail = {}
        return res

    def sleep(self) -> None:
        return None


def test_run_arena_auto_dry_run_never_sends_arena_attack(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    client = _RecordingClient()

    history = run_arena_auto(client, execute=False)

    assert ApiAction.ARENA_CHECK_TARGET_RANGE.value in client.calls
    assert ApiAction.ARENA_ATTACK.value not in client.calls
    assert history[0]["attacked"] is False
    out = capsys.readouterr().out
    # The dry-run completion line reports that nothing was sent, and it is the
    # only one (the runner does not repeat it).
    message = "Dry-run: preflight passed; no arenaAttack was sent."
    assert message in out
    assert out.count(message) == 1


def test_run_arena_auto_defaults_to_dry_run_without_execute(monkeypatch, capsys):
    """Omitting ``execute`` must behave as a dry run, never ``arenaAttack``."""
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    client = _RecordingClient()

    history = run_arena_auto(client)

    assert ApiAction.ARENA_CHECK_TARGET_RANGE.value in client.calls
    assert ApiAction.ARENA_ATTACK.value not in client.calls
    assert history[0]["dry_run"] is True
    assert history[0]["attacked"] is False
    message = "Dry-run: preflight passed; no arenaAttack was sent."
    assert capsys.readouterr().out.count(message) == 1


def test_run_arena_auto_stops_when_no_attempts_left(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(5, 222)])
    monkeypatch.setattr(
        arena_mod, "fetch_arena_status", lambda *a, **k: _status(None, attempts=0)
    )
    candidate_calls: list[int] = []
    monkeypatch.setattr(
        arena_mod,
        "fetch_arena_candidates",
        lambda *a, **k: candidate_calls.append(1) or [],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True)

    assert history == []
    assert candidate_calls == []
    assert calls == []
    assert "No arena attack attempts left" in capsys.readouterr().out


def test_run_arena_auto_stops_when_attack_outcome_is_unknown(monkeypatch, capsys):
    _patch_auto(monkeypatch, candidates=[_entry(4, 333), _entry(5, 222)])
    calls = _patch_attack(monkeypatch, win=None)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=2)

    # Stop after the first accepted attack instead of trying the next target.
    assert [call["target"].user_id for call in calls] == [333]
    assert len(history) == 1
    assert history[0]["attacked"] is True
    assert history[0]["win"] is None
    assert "Attack result is unknown; stopping" in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_heroes", [[1, 2, 3, 4], [1, 2, 3, 4, 4]], ids=["short", "duplicate"]
)
def test_run_arena_auto_skips_plan_with_invalid_lineup(
    monkeypatch, capsys, bad_heroes
):
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        plans=lambda _defender_id: [_plan(heroes=bad_heroes), _plan()],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert len(calls) == 1
    assert calls[0]["team"].heroes == PLAN_HEROES
    assert history[0]["attacker_heroes"] == PLAN_HEROES
    out = capsys.readouterr().out
    assert "has an invalid lineup" in out
    assert "trying the next recommended plan" in out


def test_run_arena_auto_skips_plan_when_team_resolution_fails(monkeypatch, capsys):
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        plans=lambda _defender_id: [_plan(pet=1234), _plan()],
    )
    calls = _patch_attack(monkeypatch)

    history = run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    assert len(calls) == 1
    assert history[0]["pet"] == PLAN_PET
    out = capsys.readouterr().out
    assert "could not build the plan team" in out
    assert "trying the next recommended plan" in out

def test_run_arena_auto_shows_library_names(monkeypatch, capsys):
    from hw_genie.core.library import save_library

    save_library(
        {
            "hero": {
                "1": "Aurora",
                "2": "Galahad",
                "3": "Keira",
                "4": "Thea",
                "5": "Astrid",
                "6001": "Oliver",
                "6011": "Patron",
            },
            "banner": {"2": "Banner Two"},
        },
        locale="en",
        source={},
    )
    saved = ArenaTeam(
        heroes=list(PLAN_HEROES), pet=6009, favor={}, banners=[7]
    )
    _patch_auto(
        monkeypatch,
        candidates=[_entry(5, 222)],
        saved_team=saved,
        plans=lambda _defender_id: [_plan(favor={1: 6011})],
    )
    _patch_attack(monkeypatch)

    run_arena_auto(MagicMock(), execute=True, max_attacks=1)

    out = capsys.readouterr().out
    assert "Plan: 1 (Aurora),2 (Galahad),3 (Keira),4 (Thea),5 (Astrid)" in out
    assert "pet 6001 (Oliver) banner 2 (Banner Two)" in out
    assert (
        "hero(es) [2 (Galahad), 3 (Keira), 4 (Thea), 5 (Astrid)]" in out
    )
    assert "Favor: 1 (Aurora)=6011 (Patron)" in out
