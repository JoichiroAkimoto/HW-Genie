"""Hero skill point auto-spend (`commands/hero_skill.py`, runner skill-up)."""

import json
from unittest.mock import MagicMock

import pytest

from hw_genie.commands.hero_skill import (
    ASCENSION_SKILL_ID_FLOOR,
    SKILL_POINTS_MAX,
    SKILL_POINTS_REFILLABLE_ID,
    SKILL_TIER_COLORS,
    SKILL_WATCH_DEFAULT_INTERVAL_MINUTES,
    HeroSkillState,
    SkillLevel,
    SkillReadError,
    SkillRunResult,
    SkillSnapshot,
    SkillUpAction,
    fetch_snapshot,
    format_skill_points,
    parse_gold,
    parse_heroes,
    parse_skill_points,
    plan_up,
    print_status,
    run_skill_up,
    run_skill_up_watch,
    skill_up_payload,
    tier_unlocked,
    total_deficit,
    unmaxed_skills,
)
from hw_genie.core.client import ApiAction, HWAuthError, ResponseStatus
from hw_genie.core.utils import display_width


_DUMMY_NORMAL_SKILL_IDS = (7001, 7002, 7003, 7004)
_ALLOWED_SKILL_RPC_NAMES = {
    ApiAction.USER_GET_INFO,
    ApiAction.HERO_GET_ALL,
    ApiAction.HERO_UPGRADE_SKILL,
}


def _raw_hero(
    hero_id,
    level=130,
    color=7,
    skills=None,
    hero_type="hero",
):
    return {
        "id": hero_id,
        "level": level,
        "color": color,
        "type": hero_type,
        "skills": {str(k): v for k, v in (skills or {}).items()},
    }


def _hero(
    hero_id,
    level=130,
    color=7,
    skills=None,
    hero_type="hero",
):
    """Build a valid hero entry padded to exactly four normal skills.

    Missing normal slots are filled with maxed dummy ids (<8000) so plan
    tests stay focused on the supplied skills while satisfying the fail-closed
    four-normal-skill contract. Malformed-shape tests use ``_raw_hero``.
    """
    if skills is None:
        skills = {100 + hero_id * 4: level}
    padded = dict(skills)
    normal_count = sum(
        1 for sid in padded if isinstance(sid, int) and 0 <= sid < ASCENSION_SKILL_ID_FLOOR
    )
    for dummy_id in _DUMMY_NORMAL_SKILL_IDS:
        if normal_count >= 4:
            break
        if dummy_id not in padded:
            padded[dummy_id] = level
            normal_count += 1
    return _raw_hero(hero_id, level=level, color=color, skills=padded, hero_type=hero_type)


def _heroes_payload(*entries):
    return {str(entry["id"]): entry for entry in entries}


def _user_response(points=11, gold=14_204_710_245):
    return {
        "id": "61405392",
        "name": "Alice",
        "gold": gold,
        "refillable": [
            {"id": 1, "amount": 48},
            {"id": SKILL_POINTS_REFILLABLE_ID, "amount": points},
        ],
    }


def _state_detail(heroes, points=11, gold=14_204_710_245):
    return {
        "user": {"result": {"response": _user_response(points, gold)}},
        "heroes": {"result": {"response": heroes}},
    }


def _res(detail, status=ResponseStatus.SUCCESS, error_name=None):
    res = MagicMock()
    res.detail = detail
    res.status = status
    res.error_name = error_name
    res.is_success = status == ResponseStatus.SUCCESS
    return res


def _upgrade_ok():
    return _res({"response": None, "quests": []})


def _upgrade_error(error_name="NotEnough"):
    return _res(error_name, status=ResponseStatus.ERROR, error_name=error_name)


def _write_calls(mock_call):
    out = []
    for call in mock_call.call_args_list:
        payload = call.args[0]
        if payload["calls"] and payload["calls"][0]["name"] == ApiAction.HERO_UPGRADE_SKILL:
            out.append((payload, call.kwargs))
    return out


def _sent_call_names(mock_call):
    names = []
    for call in mock_call.call_args_list:
        payload = call.args[0]
        names.extend(item["name"] for item in payload.get("calls", []))
    return names


# --- parse ---


def test_parse_skill_points_reads_refillable_id_2():
    assert parse_skill_points(_user_response(11)) == 11
    assert parse_skill_points(_user_response(20)) == 20
    assert parse_skill_points({"refillable": [{"id": "2", "amount": "7"}]}) == 7


@pytest.mark.parametrize("amount", [0, 20, 21, 35])
def test_parse_skill_points_accepts_nonnegative_amounts_beyond_natural_cap(amount):
    assert parse_skill_points(_user_response(amount)) == amount


@pytest.mark.parametrize(
    "payload,match",
    [
        (None, "not an object"),
        ({}, "no refillable list"),
        ({"refillable": "x"}, "no refillable list"),
        ({"refillable": [{"id": 1, "amount": 5}]}, "no refillable id 2"),
        ({"refillable": [{"id": 2}]}, "amount is unreadable"),
        ({"refillable": [{"id": 2, "amount": "abc"}]}, "amount is unreadable"),
        ({"refillable": [{"id": 2, "amount": -1}]}, "amount is unreadable"),
        ({"refillable": [{"id": 2, "amount": True}]}, "amount is unreadable"),
    ],
)
def test_parse_skill_points_rejects_bad_shapes(payload, match):
    with pytest.raises(SkillReadError, match=match):
        parse_skill_points(payload)


def test_parse_gold_returns_none_when_unreadable():
    assert parse_gold({"gold": 123}) == 123
    assert parse_gold({"gold": "456"}) == 456
    assert parse_gold({}) is None
    assert parse_gold({"gold": "n/a"}) is None
    assert parse_gold({"gold": -1}) is None
    assert parse_gold(None) is None


def test_parse_heroes_maps_response_order_to_tiers_and_ignores_ascension_skills():
    payload = _heroes_payload(
        _hero(
            16,
            color=7,
            skills={
                350: 99,
                301: 130,
                302: 100,
                303: 99,
                ASCENSION_SKILL_ID_FLOOR + 265: 1,
            },
        ),
        _hero(3, level=120, color=4, skills={432: 111, 433: 122, 434: 105, 435: 90}),
    )

    heroes = parse_heroes(payload)

    assert [h.hero_id for h in heroes] == [3, 16]
    # キー順が tier 1..4（ソート順ではない）。上限はヒーローレベル。
    assert [(s.tier, s.skill_id, s.level, s.max_level) for s in heroes[1].skills] == [
        (1, 350, 99, 130),
        (2, 301, 130, 130),
        (3, 302, 100, 130),
        (4, 303, 99, 130),
    ]
    assert [s.skill_id for s in heroes[1].skills] == [350, 301, 302, 303]
    assert [(s.tier, s.skill_id, s.level, s.max_level) for s in heroes[0].skills] == [
        (1, 432, 111, 120),
        (2, 433, 122, 120),
        (3, 434, 105, 120),
        (4, 435, 90, 120),
    ]


def test_parse_heroes_skips_non_hero_and_non_dict_entries():
    payload = _heroes_payload(_hero(1, skills={10: 100}), _hero(2, hero_type="pet"))
    payload["bad"] = "not a dict"
    heroes = parse_heroes(payload)
    assert [h.hero_id for h in heroes] == [1]


def _raw_entry(skills=None, **overrides):
    entry = {
        "id": 1,
        "level": 130,
        "color": 7,
        "type": "hero",
        "skills": {"1": 1, "2": 1, "3": 1, "4": 1} if skills is None else skills,
    }
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    "entry,match",
    [
        (_raw_entry(level=0), "level is unreadable"),
        (_raw_entry(color=None), "color is unreadable"),
        (_raw_entry(skills=[]), "skills is not an object"),
        (_raw_entry(skills={"x": 1, "2": 1, "3": 1, "4": 1}), "unreadable skill id"),
        (_raw_entry(skills={"1": "x", "2": 1, "3": 1, "4": 1}), "level is unreadable"),
    ],
)
def test_parse_heroes_rejects_unreadable_shapes(entry, match):
    with pytest.raises(SkillReadError, match=match):
        parse_heroes({"1": entry})


@pytest.mark.parametrize(
    "skills",
    [
        {},
        {"1": 1},
        {"1": 1, "2": 1},
        {"1": 1, "2": 1, "3": 1},
        {"1": 1, "2": 1, "3": 1, "4": 1, "5": 1},
        {"1": 1, "2": 1, "3": 1, "8265": 1},
    ],
)
def test_parse_heroes_requires_exactly_four_normal_skills(skills):
    with pytest.raises(SkillReadError, match=r"normal skills \(expected 4\)"):
        parse_heroes({"1": _raw_entry(skills=skills)})


def test_parse_heroes_rejects_omitted_normal_skill_with_three_keys():
    entry = _raw_hero(16, skills={350: 99, 301: 130, 302: 100})
    with pytest.raises(SkillReadError, match=r"has 3 normal skills \(expected 4\)"):
        parse_heroes({"16": entry})


def test_parse_heroes_rejects_unreadable_hero_id():
    with pytest.raises(SkillReadError, match="hero id is unreadable"):
        parse_heroes({"x": {"level": 130, "color": 7, "skills": {"1": 1, "2": 1, "3": 1, "4": 1}}})


def test_parse_heroes_accepts_numeric_strings_and_rejects_non_object_payload():
    with pytest.raises(SkillReadError, match="not an object"):
        parse_heroes(None)
    heroes = parse_heroes(
        {
            "1": {
                "id": "1",
                "level": "130",
                "color": "7",
                "skills": {"10": "100", "11": "101", "12": "102", "13": "103"},
            }
        }
    )
    assert heroes[0].hero_id == 1
    assert heroes[0].skills[0].level == 100
    assert [s.skill_id for s in heroes[0].skills] == [10, 11, 12, 13]


def test_tier_unlocked_uses_color_thresholds():
    assert SKILL_TIER_COLORS == (1, 2, 4, 7)
    assert tier_unlocked(1, 1)
    assert not tier_unlocked(2, 1)
    assert tier_unlocked(2, 2)
    assert tier_unlocked(3, 4)
    assert not tier_unlocked(3, 2)
    assert tier_unlocked(4, 7)
    assert not tier_unlocked(4, 4)
    assert not tier_unlocked(0, 99)
    assert not tier_unlocked(5, 99)


# --- plan ---


def _snapshot(points=11, gold=1000, heroes=()):
    return SkillSnapshot(points=points, gold=gold, heroes=tuple(heroes))


def _hero_state(hero_id, level=130, color=7, skills=()):
    return HeroSkillState(
        hero_id=hero_id,
        level=level,
        color=color,
        skills=tuple(
            SkillLevel(skill_id=sid, tier=tier, level=lvl, max_level=level)
            for tier, (sid, lvl) in enumerate(skills, start=1)
        ),
    )


def test_unmaxed_skills_filters_locked_maxed_and_sorts():
    snap = _snapshot(
        heroes=[
            _hero_state(2, color=7, skills=[(20, 130), (21, 100), (22, 90), (23, 110)]),
            _hero_state(1, color=2, skills=[(10, 80), (11, 70), (12, 50), (13, 1)]),
            _hero_state(3, color=7, skills=[(30, 129)]),
        ]
    )

    pairs = unmaxed_skills(snap)

    # tier 3/4 は hero 1 の color=2 では未解放なので除外。現在レベル昇順。
    assert [(h.hero_id, s.tier, s.level) for h, s in pairs] == [
        (1, 2, 70),
        (1, 1, 80),
        (2, 3, 90),
        (2, 2, 100),
        (2, 4, 110),
        (3, 1, 129),
    ]
    assert total_deficit(snap) == sum(s.deficit for _h, s in pairs)


def test_plan_up_spends_existing_points_only_and_aggregates_per_skill():
    snap = _snapshot(
        points=5,
        heroes=[
            _hero_state(2, skills=[(20, 130), (21, 128), (22, 130), (23, 130)]),
            _hero_state(1, skills=[(10, 126), (11, 130), (12, 130), (13, 130)]),
        ],
    )

    actions = plan_up(snap)

    assert [(a.hero_id, a.skill_id, a.tier, a.levels, a.from_level, a.to_level) for a in actions] == [
        (1, 10, 1, 4, 126, 130),
        (2, 21, 2, 1, 128, 129),
    ]


def test_plan_up_honours_limit_and_zero_points():
    snap = _snapshot(
        points=10,
        heroes=[_hero_state(1, skills=[(10, 120), (11, 125), (12, 130), (13, 130)])],
    )
    assert [(a.skill_id, a.levels) for a in plan_up(snap, limit=3)] == [(10, 3)]
    assert plan_up(snap, limit=0) == []
    assert plan_up(_snapshot(points=0, heroes=[_hero_state(1, skills=[(10, 120)])])) == []
    assert plan_up(_snapshot(points=20, heroes=[_hero_state(1, skills=[(10, 129)])])) == [
        SkillUpAction(hero_id=1, skill_id=10, tier=1, levels=1, from_level=129, to_level=130)
    ]


def test_plan_up_spends_all_reported_points_above_natural_cap():
    snap = _snapshot(
        points=21,
        heroes=[_hero_state(1, level=130, skills=[(10, 100), (11, 130), (12, 130), (13, 130)])],
    )

    actions = plan_up(snap)

    assert [(a.skill_id, a.levels, a.from_level, a.to_level) for a in actions] == [
        (10, 21, 100, 121)
    ]


@pytest.mark.parametrize(
    "points,expected",
    [
        (0, "0/20"),
        (11, "11/20"),
        (20, "20/20"),
        (21, "21 (natural cap 20)"),
    ],
)
def test_format_skill_points_reports_natural_cap_truthfully(points, expected):
    assert format_skill_points(points) == expected


# --- fetch_snapshot ---


def test_fetch_snapshot_reads_user_and_heroes_in_one_batch(mock_client):
    client, mock_call = mock_client
    mock_call.return_value = _res(_state_detail(_heroes_payload(_hero(1, skills={10: 100})), points=11))

    snapshot = fetch_snapshot(client)

    assert snapshot.points == 11
    assert snapshot.gold == 14_204_710_245
    assert snapshot.heroes[0].hero_id == 1
    names = [call["name"] for call in mock_call.call_args[0][0]["calls"]]
    assert names == [ApiAction.USER_GET_INFO, ApiAction.HERO_GET_ALL]


def test_fetch_snapshot_errors_on_empty_heroes_or_api_error(mock_client):
    client, mock_call = mock_client
    mock_call.return_value = _res(_state_detail({}, points=11))
    with pytest.raises(SkillReadError, match="no heroes"):
        fetch_snapshot(client)

    mock_call.return_value = _res({}, status=ResponseStatus.ERROR, error_name="boom")
    with pytest.raises(SkillReadError, match="boom"):
        fetch_snapshot(client)


def test_fetch_snapshot_maps_per_call_auth_error_to_auth_error(mock_client):
    client, mock_call = mock_client
    mock_call.return_value = _res(
        {
            "user": {"error": {"name": "InvalidSession"}},
            "heroes": {"result": {"response": _heroes_payload(_hero(1))}},
        }
    )
    with pytest.raises(HWAuthError):
        fetch_snapshot(client)


def test_fetch_snapshot_keeps_non_auth_per_call_error_as_read_error(mock_client):
    client, mock_call = mock_client
    mock_call.return_value = _res(
        {
            "user": {"error": {"name": "NotAvailable"}},
            "heroes": {"result": {"response": _heroes_payload(_hero(1))}},
        }
    )
    with pytest.raises(SkillReadError, match="NotAvailable"):
        fetch_snapshot(client)


def test_fetch_snapshot_propagates_global_auth_error(mock_client):
    client, mock_call = mock_client
    mock_call.side_effect = HWAuthError("expired")
    with pytest.raises(HWAuthError):
        fetch_snapshot(client)


@pytest.mark.parametrize(
    "detail,match",
    [
        (None, "unexpected response format"),
        ({"user": None}, "missing user"),
        ({"user": {"result": None}}, "no result"),
        ({"user": {"result": {"response": None}}}, "no response"),
    ],
)
def test_unwrap_rejects_bad_batch_shapes(detail, match):
    from hw_genie.commands.hero_skill import _unwrap

    with pytest.raises(SkillReadError, match=match):
        _unwrap(detail, "user")


# --- status ---


def test_print_status_reports_counts_and_plan(mock_client, capsys):
    client, mock_call = mock_client
    mock_call.return_value = _res(
        _state_detail(
            _heroes_payload(
                _hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}),
                _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130}),
            ),
            points=11,
        )
    )

    print_status(client, "Alice")

    out = capsys.readouterr().out
    assert "skill points (refillable id 2): 11/20" in out
    assert "unmaxed: 1 skill(s) on 1 hero(es) | total levels needed: 2" in out
    assert "up    : 2 level(s) on 1 skill(s) / 1 hero(es) planned now" in out
    assert "hero 1" in out and "skill 10" in out and "128/130" in out
    assert len(_write_calls(mock_call)) == 0


def test_print_status_reports_points_above_natural_cap(mock_client, capsys):
    client, mock_call = mock_client
    mock_call.return_value = _res(
        _state_detail(
            _heroes_payload(
                _hero(1, skills={10: 100, 11: 130, 12: 130, 13: 130}),
            ),
            points=21,
            gold=1000,
        )
    )

    print_status(client, "Alice")

    out = capsys.readouterr().out
    assert "skill points (refillable id 2): 21 (natural cap 20) | gold: 1,000" in out
    assert "unmaxed: 1 skill(s) on 1 hero(es) | total levels needed: 30" in out
    assert "up    : 21 level(s) on 1 skill(s) / 1 hero(es) planned now" in out
    assert "0 point(s) left after plan" in out
    assert len(_write_calls(mock_call)) == 0


def test_print_status_raw_returns_json_without_writing(mock_client, capsys):
    client, mock_call = mock_client
    mock_call.return_value = _res(
        _state_detail(_heroes_payload(_hero(1, color=7, skills={10: 100})), points=11)
    )

    assert print_status(client, "Alice", raw=True) is None

    data = json.loads(capsys.readouterr().out)
    assert data["account"] == "Alice"
    assert data["skillPoints"] == 11
    assert data["maxSkillPoints"] == SKILL_POINTS_MAX
    assert data["heroes"][0]["skills"][0]["tier"] == 1
    assert data["heroes"][0]["skills"][0]["skillId"] == 10
    assert len(_write_calls(mock_call)) == 0


def test_print_status_propagates_read_error(mock_client):
    client, mock_call = mock_client
    mock_call.return_value = _res(_state_detail({}, points=11))
    with pytest.raises(SkillReadError, match="no heroes"):
        print_status(client, "Alice")


# --- payload / execution ---


def test_skill_up_payload_uses_tier_and_ident_body():
    payload = skill_up_payload(17, 1)
    assert payload == {
        "calls": [
            {
                "name": ApiAction.HERO_UPGRADE_SKILL,
                "args": {"heroId": 17, "skill": 1},
                "context": {"actionTs": 0},
                "ident": "body",
            }
        ]
    }


def test_run_skill_up_spends_points_sequentially_and_reports_measured_state(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130}),
        _hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}),
    )
    after = _heroes_payload(
        _hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=3, gold=1000)),
        _upgrade_ok(),
        _upgrade_ok(),
        _res(_state_detail(after, points=1, gold=930)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 2
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_before == 3
    assert result.points_after == 1
    assert result.gold_before == 1000
    assert result.gold_after == 930
    assert result.gold_spent == 70
    assert not result.is_failure
    writes = _write_calls(mock_call)
    assert len(writes) == 2
    for payload, kwargs in writes:
        assert payload["calls"][0]["args"] == {"heroId": 1, "skill": 1}
        assert kwargs == {"max_retries": 0}
    assert mock_sleep.call_count == 2
    out = capsys.readouterr().out
    assert "plan: 2 level(s) on 1 skill(s)" in out
    assert "skill up done: 2 level(s) on 1 skill(s) / 1 hero(es)" in out
    assert "skill points 3 -> 1" in out
    assert "gold spent 70" in out


def test_run_skill_up_uses_lowest_level_order_across_heroes(mock_client, mock_sleep):
    client, mock_call = mock_client
    # hero 2 の tier1 は 127/128（不足1）、hero 1 の tier1 は 128/130（不足2）。
    # points=2 なら 127 の hero 2 を 1 上げてから hero 1 へ 1 上げる。
    heroes = _heroes_payload(
        _hero(2, level=128, skills={20: 127, 21: 128, 22: 128, 23: 128}),
        _hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}),
    )
    after = _heroes_payload(
        _hero(2, level=128, skills={20: 128, 21: 128, 22: 128, 23: 128}),
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=0)),
        _upgrade_ok(),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=0)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 2
    assert [p["calls"][0]["args"]["heroId"] for p, _ in _write_calls(mock_call)] == [2, 1]


def test_run_skill_up_dry_run_sends_no_write(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 127, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=11, gold=1000))

    result = run_skill_up(client, account_alias="Alice", dry_run=True)

    assert result.upgrades == 3
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_after == 8
    assert result.gold_spent is None
    assert not result.is_failure
    assert _write_calls(mock_call) == []
    assert "dry-run: nothing executed" in capsys.readouterr().out


def test_run_skill_up_nothing_to_run_is_not_failure(mock_client, capsys):
    client, mock_call = mock_client
    all_max = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(all_max, points=11))

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert not result.is_failure
    assert result.upgrades == 0
    assert result.points_after == 11
    assert result.gold_spent == 0
    assert result.deficit_before == 0
    assert result.deficit_after == result.deficit_before
    assert mock_call.call_count == 1
    assert "Nothing to run: no unmaxed skill" in capsys.readouterr().out


def test_run_skill_up_zero_points_does_not_write_or_confirm(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 1, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=0))

    result = run_skill_up(client, account_alias="Alice", confirm=False)

    assert not result.is_failure
    assert result.upgrades == 0
    assert result.gold_spent == 0
    assert result.deficit_before == 129
    assert result.deficit_after == result.deficit_before
    assert mock_call.call_count == 1
    assert "Nothing to run: no skill points" in capsys.readouterr().out


def test_run_skill_up_without_confirm_does_not_write(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=1, gold=1000))

    result = run_skill_up(client, account_alias="Alice", confirm=False)

    assert result.error == "skipped by user"
    assert result.is_failure
    assert result.points_before == 1
    assert result.points_after == 1
    assert result.gold_before == 1000
    assert result.gold_after == 1000
    assert result.gold_spent == 0
    assert result.deficit_before == 1
    assert result.deficit_after == result.deficit_before
    assert _write_calls(mock_call) == []
    assert "Cancelled by user" in capsys.readouterr().out


def test_run_skill_up_cancellation_keeps_unknown_gold_as_none(mock_client):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=1, gold="n/a"))

    result = run_skill_up(client, account_alias="Alice", confirm=False)

    assert result.error == "skipped by user"
    assert result.points_after == 1
    assert result.gold_after is None
    assert result.gold_spent is None
    assert _write_calls(mock_call) == []


def test_run_skill_up_limit_zero_reports_nothing_within_limit(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=5, gold=1000))

    result = run_skill_up(client, account_alias="Alice", confirm=True, limit=0)

    assert not result.is_failure
    assert result.upgrades == 0
    assert result.points_after == 5
    assert result.gold_after == 1000
    assert result.gold_spent == 0
    assert _write_calls(mock_call) == []
    assert "Nothing to run: nothing to upgrade within limit" in capsys.readouterr().out


def test_run_skill_up_stops_on_error_without_retrying_next_target(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 130, 21: 129, 22: 130, 23: 130}),
    )
    after = _heroes_payload(
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 130, 21: 129, 22: 130, 23: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=3, gold=1000)),
        _upgrade_ok(),
        _upgrade_error("NotEnough"),
        _res(_state_detail(after, points=2, gold=970)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 1
    assert result.targets == 1
    assert result.heroes == 1
    assert result.failed == 1
    assert result.is_failure
    assert "NotEnough" in (result.error or "")
    assert result.points_after == 2
    assert result.gold_spent == 30
    writes = _write_calls(mock_call)
    assert len(writes) == 2  # hero 2 には送らない（最初のエラーで停止）
    assert [p["calls"][0]["args"]["heroId"] for p, _ in writes] == [1, 1]
    out = capsys.readouterr().out
    assert "stopping" in out
    assert "Re-run" in out


def test_run_skill_up_treats_unexpected_response_as_error_after_one_attempt(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 129, 21: 130, 22: 130, 23: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=1000)),
        _res("timeout", status=ResponseStatus.UNEXPECTED, error_name="network_or_parse_error"),
        _res(_state_detail(heroes, points=2, gold=1000)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 0
    assert result.failed == 1
    assert "network_or_parse_error" in (result.error or "")
    writes = _write_calls(mock_call)
    assert len(writes) == 1
    assert writes[0][1] == {"max_retries": 0}


def test_run_skill_up_auth_error_prints_partial_report_and_reraises(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        HWAuthError("expired"),
    ]

    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)

    out = capsys.readouterr().out
    assert "auth error; stopping" in out
    assert "skill up done: 0 level(s)" in out
    assert "skill points 1 -> ?" in out
    assert len(_write_calls(mock_call)) == 1
    # 書き込み中の認証切れ後は最終再読を送らない（初回読み取り + 書き込みのみ）。
    assert mock_call.call_count == 2


def test_run_skill_up_batch_auth_error_name_becomes_auth_error(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_error("InvalidSession"),
        _res(_state_detail(heroes, points=1, gold=1000)),
    ]

    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)

    assert len(_write_calls(mock_call)) == 1
    out = capsys.readouterr().out
    assert "partial: 0/1" in out
    assert "0/1 level(s) applied" in out
    assert "auth error; stopping" in out
    assert mock_call.call_count == 2


def test_run_skill_up_auth_error_after_partial_action_includes_count(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=1000)),
        _upgrade_ok(),
        HWAuthError("expired"),
    ]

    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)

    out = capsys.readouterr().out
    assert "partial: 1/2" in out
    assert "1/2 level(s) applied" in out
    assert "auth error; stopping" in out
    assert "skill up done: 1 level(s) on 1 skill(s) / 1 hero(es)" in out
    assert len(_write_calls(mock_call)) == 2
    assert mock_call.call_count == 3


def test_run_skill_up_batch_auth_error_after_partial_action_includes_count(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=1000)),
        _upgrade_ok(),
        _upgrade_error("InvalidSession"),
    ]

    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)

    out = capsys.readouterr().out
    assert "partial: 1/2" in out
    assert "1/2 level(s) applied" in out
    assert "auth error; stopping" in out
    assert "skill up done: 1 level(s) on 1 skill(s) / 1 hero(es)" in out
    assert len(_write_calls(mock_call)) == 2
    assert mock_call.call_count == 3


def test_run_skill_up_final_read_failure_reports_unknown_points(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        _res({}, status=ResponseStatus.ERROR, error_name="boom"),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 1
    assert result.points_after is None
    assert result.gold_after is None
    assert result.gold_spent is None
    assert result.deficit_before == 1
    assert result.deficit_after is None
    assert not result.is_failure
    out = capsys.readouterr().out
    assert "final state read failed" in out
    assert "skill points 1 -> ?" in out
    assert "gold spent ?" in out


def test_run_skill_up_final_read_auth_error_prints_partial_report_and_reraises(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        HWAuthError("expired"),
    ]

    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)

    out = capsys.readouterr().out
    assert "final state read failed" in out
    assert "skill up done: 1 level(s) on 1 skill(s) / 1 hero(es)" in out
    assert "skill points 1 -> ?" in out
    assert "gold spent ?" in out
    assert len(_write_calls(mock_call)) == 1


def test_run_skill_up_measured_mismatch_is_failure_with_measured_values(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    # RPC は成功したが、最終再読でスキルレベルが上がっていない。
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    unchanged = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        _res(_state_detail(unchanged, points=0, gold=900)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.is_failure
    assert result.error is not None and "mismatch" in result.error
    assert "mismatch" in (result.details[-1] if result.details else "")
    # 計画/確認回数ではなく最終再読の実測値（0 件）を使う。
    assert result.upgrades == 0
    assert result.targets == 0
    assert result.heroes == 0
    assert result.points_after == 0
    out = capsys.readouterr().out
    assert "measured skill changes mismatch" in out
    assert "Verification failed:" in out
    assert "Stopped early" not in out
    assert "Re-run" not in out
    assert "skill up done: 0 level(s) on 0 skill(s) / 0 hero(es)" in out


def test_run_skill_up_measured_negative_delta_is_mismatch_without_upgrades(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    lower = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        _res(_state_detail(lower, points=0, gold=900)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.is_failure
    assert result.error is not None and "mismatch" in result.error
    assert result.upgrades == 0
    assert result.targets == 0
    assert result.heroes == 0
    out = capsys.readouterr().out
    assert "hero 1 skill 10 -1" in out
    assert "Verification failed:" in out
    assert "Stopped early" not in out


def test_run_skill_up_final_read_missing_normal_skill_falls_back_to_confirmed(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    # 通常スキルが 3 件しかない最終再読は parse_heroes が SkillReadError にする。
    incomplete = _heroes_payload(
        _raw_hero(1, skills={10: 130, 11: 130, 12: 130})
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        _res(_state_detail(incomplete, points=0, gold=900)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert not result.is_failure
    assert result.upgrades == 1
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_after is None
    assert result.gold_after is None
    assert result.gold_spent is None
    out = capsys.readouterr().out
    assert "final state read failed" in out
    assert "skill up done: 1 level(s) on 1 skill(s) / 1 hero(es)" in out
    assert "skill points 1 -> ?" in out


def test_run_skill_up_final_snapshot_omitting_written_hero_is_mismatch(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130}),
    )
    # パースは通るが書き込み対象ヒーロー 1 が最終再読に存在しない。
    without_hero_1 = _heroes_payload(
        _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130})
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=1000)),
        _upgrade_ok(),
        _res(_state_detail(without_hero_1, points=0, gold=900)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.is_failure
    assert result.error is not None and "mismatch" in result.error
    assert result.upgrades == 0
    assert result.targets == 0
    assert result.heroes == 0
    out = capsys.readouterr().out
    assert "Verification failed:" in out
    assert "Stopped early" not in out


def test_run_skill_up_state_read_failure_is_reported(mock_client, capsys):
    client, mock_call = mock_client
    mock_call.return_value = _res({}, status=ResponseStatus.ERROR, error_name="boom")

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.is_failure
    assert "state read failed" in (result.error or "")
    assert _write_calls(mock_call) == []
    assert "state read failed" in capsys.readouterr().out


def test_run_skill_up_state_read_auth_error_propagates(mock_client):
    client, mock_call = mock_client
    mock_call.side_effect = HWAuthError("expired")
    with pytest.raises(HWAuthError):
        run_skill_up(client, account_alias="Alice", confirm=True)
    assert _write_calls(mock_call) == []


def test_run_skill_up_spends_all_points_above_natural_cap(mock_client, mock_sleep, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 100, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 121, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=21, gold=1000)),
        *[_upgrade_ok() for _ in range(21)],
        _res(_state_detail(after, points=0, gold=580)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 21
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_before == 21
    assert result.points_after == 0
    assert result.gold_spent == 420
    assert not result.is_failure
    assert len(_write_calls(mock_call)) == 21
    out = capsys.readouterr().out
    assert "skill points 21 (natural cap 20)" in out
    assert "skill points 21 -> 0" in out


def test_run_skill_up_limit_caps_points_spent(mock_client, mock_sleep):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 125, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=5, gold=1000)),
        _upgrade_ok(),
        _upgrade_ok(),
        _upgrade_ok(),
        _res(_state_detail(after, points=2, gold=700)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True, limit=3)

    assert result.upgrades == 3
    assert result.points_before == 5
    assert result.points_after == 2
    assert len(_write_calls(mock_call)) == 3


def test_run_skill_up_ignores_locked_tier_and_ascension_skills(mock_client, mock_sleep):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(
            1,
            color=2,
            skills={10: 129, 11: 129, 12: 1, 13: 1, 8500: 1},
        )
    )
    after = _heroes_payload(
        _hero(
            1,
            color=2,
            skills={10: 130, 11: 129, 12: 1, 13: 1, 8500: 1},
        )
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=0)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=0)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 1
    # Locked tiers 12/13 count toward deficit; ascension skill 8500 is excluded.
    assert result.deficit_before == 1 + 1 + 129 + 129
    assert result.deficit_after == 1 + 129 + 129
    writes = _write_calls(mock_call)
    assert writes[0][0]["calls"][0]["args"] == {"heroId": 1, "skill": 1}


def test_run_skill_up_only_sends_read_and_upgrade_calls(mock_client, mock_sleep):
    client, mock_call = mock_client
    before = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    all_names = []

    # 成功実行
    mock_call.side_effect = [
        _res(_state_detail(before, points=1, gold=1000)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=970)),
    ]
    result = run_skill_up(client, account_alias="Alice", confirm=True)
    assert not result.is_failure
    all_names.extend(_sent_call_names(mock_call))

    # 書き込み失敗で停止
    mock_call.reset_mock()
    mock_call.side_effect = [
        _res(_state_detail(before, points=1, gold=1000)),
        _upgrade_error("NotEnough"),
        _res(_state_detail(before, points=1, gold=1000)),
    ]
    result = run_skill_up(client, account_alias="Alice", confirm=True)
    assert result.is_failure
    all_names.extend(_sent_call_names(mock_call))

    # ポイント 0（何も送らない）
    mock_call.reset_mock()
    mock_call.side_effect = None
    mock_call.return_value = _res(_state_detail(before, points=0, gold=1000))
    result = run_skill_up(client, account_alias="Alice", confirm=True)
    assert not result.is_failure
    all_names.extend(_sent_call_names(mock_call))

    # 状態読み取り失敗（何も送らない）
    mock_call.reset_mock()
    mock_call.side_effect = None
    mock_call.return_value = _res({}, status=ResponseStatus.ERROR, error_name="boom")
    result = run_skill_up(client, account_alias="Alice", confirm=True)
    assert result.is_failure
    all_names.extend(_sent_call_names(mock_call))

    assert all_names
    assert set(all_names) <= _ALLOWED_SKILL_RPC_NAMES
    assert ApiAction.HERO_UPGRADE_SKILL in all_names
    assert ApiAction.USER_GET_INFO in all_names
    assert ApiAction.HERO_GET_ALL in all_names


# --- runner / summary ---


def test_skill_up_routine_runs_non_interactively(mock_client, mock_sleep):
    from hw_genie.runner import skill_up_routine

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]

    result = skill_up_routine(limit=1)(client, "Alice")

    assert isinstance(result, SkillRunResult)
    assert result.upgrades == 1
    assert result.points_after == 0
    assert not result.is_failure


def test_skill_watch_default_interval_is_10_minutes():
    assert SKILL_WATCH_DEFAULT_INTERVAL_MINUTES == 10


def test_run_skill_up_watch_stops_when_all_skills_are_maxed(mock_client, mock_sleep):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: waits.append(seconds) or False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.points_before == 1
    assert result.points_after == 0
    assert result.gold_spent == 30
    assert result.stop_reason == "nothing left to upgrade"
    assert not result.is_failure
    assert waits == []


def test_run_skill_up_watch_stops_on_session_expired_without_waiting(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 127, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
        HWAuthError("expired"),
    ]
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: waits.append(seconds) or False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 1
    assert result.points_before == 1
    assert result.points_after == 0
    assert result.gold_before == 100
    assert result.gold_after == 70
    assert result.gold_spent == 30
    assert result.deficit_before == 3
    assert result.deficit_after == 2
    assert result.spendable_deficit == 2
    assert result.stop_reason == "session expired"
    assert result.error is None
    assert result.failed == 0
    assert not result.is_failure
    assert waits == [600.0]
    assert "session expired; stopping watch." in capsys.readouterr().out


def test_run_skill_up_watch_preserves_state_after_later_read_failure(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
        _res({}, status=ResponseStatus.ERROR, error_name="boom"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 1
    assert result.points_before == 1
    assert result.points_after == 0
    assert result.gold_before == 100
    assert result.gold_after == 70
    assert result.gold_spent == 30
    assert result.deficit_before == 2
    assert result.deficit_after == 1
    assert result.spendable_deficit == 1
    assert result.stop_reason == "max runs reached (2)"
    assert result.is_failure
    assert "state read failed" in (result.error or "")
    assert result.failed == 0


def test_run_skill_up_watch_auth_during_write_keeps_partial_upgrade(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        HWAuthError("expired"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.stop_reason == "session expired"
    assert result.error is None
    assert result.failed == 0
    assert not result.is_failure
    assert result.points_before == 2
    assert result.points_after == 1
    assert result.deficit_before == 2
    assert result.deficit_after == 1
    # Gold cost of the partial upgrade cannot be known without a re-read, so
    # the unmeasured first-round values stay unknown rather than fabricated.
    assert result.gold_after is None
    assert result.gold_spent is None


def test_run_skill_up_watch_continues_after_state_read_failure(
    mock_client, mock_sleep
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res({}, status=ResponseStatus.ERROR, error_name="boom"),
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 1
    assert result.points_before == 1
    assert result.points_after == 0
    assert result.gold_spent == 30
    assert result.gold_after == 70
    assert result.stop_reason == "nothing left to upgrade"
    assert result.is_failure
    assert "state read failed" in (result.error or "")
    assert summarize_skill([("Alice", (result, None))]) == 1


def test_run_skill_up_watch_continues_after_write_error_and_accumulates(
    mock_client, mock_sleep
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 129, 21: 130, 22: 130, 23: 130}),
    )
    after = _heroes_payload(
        _hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=1000)),
        _upgrade_error("NotEnough"),
        _res(_state_detail(heroes, points=2, gold=1000)),
        _res(_state_detail(heroes, points=2, gold=1000)),
        _upgrade_ok(),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=940)),
    ]
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: waits.append(seconds) or False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.failed == 1
    assert result.details
    assert "NotEnough" in (result.error or "")
    assert result.stop_reason == "nothing left to upgrade"
    assert result.is_failure
    assert waits == [600.0]
    assert summarize_skill([("Alice", (result, None))]) == 1


def test_run_skill_up_watch_records_unexpected_exception_and_continues(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        RuntimeError("boom"),
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 1
    assert result.failed == 1
    assert result.error == "boom"
    assert result.details == ["unexpected error: boom"]
    assert result.stop_reason == "nothing left to upgrade"
    assert result.is_failure


def test_run_skill_up_watch_stops_between_upgrades_when_cancelled(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=1, gold=70)),
    ]
    calls = {"count": 0}

    def should_stop():
        calls["count"] += 1
        return calls["count"] >= 3

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: False,
        should_stop=should_stop,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_after == 1
    assert result.gold_spent == 30
    assert result.stop_reason == "cancelled"
    assert result.cancelled is True
    assert len(_write_calls(mock_call)) == 1
    assert not result.is_failure


def test_run_skill_up_watch_rejects_non_positive_interval(mock_client):
    client, mock_call = mock_client
    with pytest.raises(ValueError, match="interval_minutes"):
        run_skill_up_watch(client, interval_minutes=0)
    assert mock_call.call_count == 0


def test_run_skill_up_watch_rejects_non_positive_max_runs(mock_client):
    client, mock_call = mock_client
    with pytest.raises(ValueError, match="max_runs"):
        run_skill_up_watch(client, max_runs=0)
    assert mock_call.call_count == 0


def test_run_skill_up_watch_counts_unique_targets_across_rounds(mock_client):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    after_one = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after_two = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after_one, points=1, gold=70)),
        _res(_state_detail(after_one, points=1, gold=70)),
        _upgrade_ok(),
        _res(_state_detail(after_two, points=0, gold=40)),
    ]
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        limit=1,
        wait=lambda seconds: waits.append(seconds) or False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.targets == 1
    assert result.heroes == 1
    assert result.deficit_before == 2
    assert result.deficit_after == 0
    assert result.points_before == 2
    assert result.points_after == 0
    assert result.gold_spent == 60
    assert result.gold_after == 40
    assert result.stop_reason == "nothing left to upgrade"
    assert waits == [600.0]
    assert not result.is_failure


def test_run_skill_up_watch_waits_interval_and_stops_at_max_runs(mock_client):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=0, gold=100)),
        _res(_state_detail(heroes, points=0, gold=100)),
    ]
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        interval_minutes=10,
        max_runs=2,
        wait=lambda seconds: waits.append(seconds) or False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 0
    assert result.spendable_deficit == 2
    assert result.stop_reason == "max runs reached (2)"
    assert result.error is None
    assert not result.is_failure
    assert waits == [600.0]


def test_run_skill_up_watch_uses_drift_free_deadline(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=0, gold=100))
    ticks = iter([100.0, 160.0])
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        interval_minutes=10,
        wait=lambda seconds: waits.append(seconds) or True,
        should_stop=lambda: False,
        clock=lambda: next(ticks),
    )

    assert result.rounds == 1
    assert result.stop_reason == "cancelled"
    assert waits == [540.0]
    assert "waiting 9m for the next round..." in capsys.readouterr().out


def test_run_skill_up_watch_cancelled_during_wait(mock_client):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=0, gold=100))
    waits = []

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: waits.append(seconds) or True,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.stop_reason == "cancelled"
    assert result.error is None
    assert not result.is_failure
    assert waits == [600.0]


def test_run_skill_up_watch_cancelled_before_first_round(mock_client):
    client, mock_call = mock_client

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: False,
        should_stop=lambda: True,
        clock=lambda: 0.0,
    )

    assert result.rounds == 0
    assert result.stop_reason == "cancelled"
    assert not result.is_failure
    assert mock_call.call_count == 0


def test_run_skill_up_watch_refreshes_headers_each_round(mock_client):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=0, gold=100)),
        _res(_state_detail(heroes, points=0, gold=100)),
    ]
    refreshed = []

    def refresh():
        token = f"t{len(refreshed) + 1}"
        refreshed.append(token)
        return {"x-auth-token": token}

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
        refresh_headers=refresh,
    )

    assert result.rounds == 2
    assert refreshed == ["t1", "t2"]
    assert client.headers["x-auth-token"] == "t2"


def test_skill_up_watch_routine_reloads_fresh_headers_and_defaults(monkeypatch):
    from hw_genie import runner
    from hw_genie.core.client import HWClient

    calls = []

    def fake_load(account, fresh=False):
        calls.append((account, fresh))
        return {"x-auth-token": "fresh-token"}

    captured = {}

    def fake_watch(client, account_alias=None, **kwargs):
        captured["account_alias"] = account_alias
        captured.update(kwargs)
        fresh = kwargs["refresh_headers"]()
        if fresh:
            client.update_headers(fresh)
        return SkillRunResult()

    monkeypatch.setattr(runner, "load_session_headers", fake_load)
    monkeypatch.setattr("hw_genie.commands.hero_skill.run_skill_up_watch", fake_watch)
    client = HWClient({"x-auth-token": "old-token"})

    result = runner.skill_up_watch_routine(limit=2, max_runs=3)(client, "Alice")

    assert isinstance(result, SkillRunResult)
    assert calls == [("Alice", True)]
    assert captured["account_alias"] == "Alice"
    assert captured["limit"] == 2
    assert captured["max_runs"] == 3
    assert captured["interval_minutes"] == SKILL_WATCH_DEFAULT_INTERVAL_MINUTES
    assert client.headers["x-auth-token"] == "fresh-token"


def test_skill_up_watch_routine_refresh_failure_records_round_failure(
    monkeypatch, mock_sleep
):
    from hw_genie import runner
    from hw_genie.core.client import HWClient

    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    load_calls = []

    def flaky_load(account, fresh=False):
        load_calls.append((account, fresh))
        if len(load_calls) == 1:
            raise RuntimeError("db down")
        return {"x-auth-token": "t2"}

    monkeypatch.setattr(runner, "load_session_headers", flaky_load)
    monkeypatch.setattr(runner, "wait_for_cancel", lambda seconds: False)
    client = HWClient({"x-auth-token": "old-token"})
    call_mock = MagicMock(return_value=_res(_state_detail(heroes, points=0, gold=100)))
    monkeypatch.setattr(client, "call", call_mock)
    update_calls = []
    orig_update = client.update_headers

    def tracking_update(headers):
        update_calls.append(dict(headers))
        orig_update(headers)

    monkeypatch.setattr(client, "update_headers", tracking_update)

    result = runner.skill_up_watch_routine(interval_minutes=5, max_runs=2)(client, "Alice")

    assert isinstance(result, SkillRunResult)
    assert result.rounds == 2
    assert result.failed == 1
    assert result.error == "db down"
    assert result.is_failure
    assert result.stop_reason == "max runs reached (2)"
    assert update_calls == [{"x-auth-token": "t2"}]
    assert client.headers["x-auth-token"] == "t2"
    assert load_calls == [("Alice", True), ("Alice", True)]
    # Round 1 aborts at refresh_headers before the core state read runs.
    assert call_mock.call_count == 1


def test_summarize_skill_watch_uses_stop_reason_in_note(capsys):
    from hw_genie.runner import summarize_skill

    result = SkillRunResult(
        upgrades=2,
        targets=1,
        heroes=1,
        deficit_before=10,
        deficit_after=8,
        points_before=2,
        points_after=0,
        gold_spent=60,
        rounds=2,
        stop_reason="session expired",
    )
    assert summarize_skill([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[6] == "session expired"


def test_summarize_skill_counts_failures_and_prints_columns(capsys):
    from hw_genie.runner import summarize_skill

    results = {
        "Alice": (
            SkillRunResult(
                upgrades=3,
                targets=2,
                heroes=2,
                deficit_before=120,
                deficit_after=117,
                points_before=5,
                points_after=2,
                gold_spent=1234,
            ),
            None,
        ),
        "Bob": (
            SkillRunResult(
                deficit_before=50,
                deficit_after=50,
                points_before=11,
                points_after=11,
                error="state read failed",
            ),
            None,
        ),
        "Carol": (None, HWAuthError("expired")),
    }

    failed = summarize_skill(results.items(), dry_run=False)

    out = capsys.readouterr().out
    assert failed == 2
    assert "Multi skill-up summary" in out
    header = next(line for line in out.splitlines() if "Account" in line and "|" in line)
    headers = [cell.strip() for cell in header.split("|")]
    assert headers == [
        "Account",
        "✅ Done",
        "🧩 Deficit",
        "🔮 Points",
        "💰 Gold",
        "❌ Failed",
        "ℹ️ Note",
    ]
    assert "🎯 Skills" not in out and "👤 Heroes" not in out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[1] == "3"
    assert cells[2] == "120 -> 117"
    assert cells[3] == "5/20 -> 2/20"
    assert cells[5] == "0"
    assert cells[6] == "-"
    assert "Bob" in out and "Carol" in out


def test_summarize_skill_dry_run_shows_plan_and_dash_gold(capsys):
    from hw_genie.runner import summarize_skill

    planned = SkillRunResult(
        upgrades=5,
        targets=1,
        heroes=1,
        deficit_before=40,
        deficit_after=35,
        points_before=11,
        points_after=6,
    )
    assert summarize_skill([("Alice", (planned, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[2] == "40 -> 35"
    assert cells[3] == "11/20 -> 6/20"
    assert cells[4] == "-"
    assert "planned" in out


def test_summarize_skill_unavailable_result_is_failure(capsys):
    from hw_genie.runner import summarize_skill

    assert summarize_skill([("Alice", ("junk", None))]) == 1
    assert summarize_skill([("Bob", (SkillRunResult(failed=1, error="boom"), None))]) == 1
    out = capsys.readouterr().out
    assert "skill result unavailable" in out


def test_summarize_skill_state_read_failure_shows_unknown_points(capsys):
    from hw_genie.runner import summarize_skill

    result = SkillRunResult(error="state read failed")

    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[2] == "? -> ?"
    assert cells[3] == "? -> ?"
    assert cells[4] == "?"
    assert cells[5] == "0"
    assert cells[6] == "state read failed"
    assert "❌ Failed (1): Alice" in out
    assert "❌ 1 failed" in out


def test_summarize_skill_cancelled_shows_unchanged_points_and_zero_gold(capsys):
    from hw_genie.runner import summarize_skill

    result = SkillRunResult(
        deficit_before=12,
        deficit_after=12,
        points_before=7,
        points_after=7,
        gold_before=100,
        gold_after=100,
        gold_spent=0,
        error="skipped by user",
    )

    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[2] == "12 -> 12"
    assert cells[3] == "7/20 -> 7/20"
    assert cells[4] == "0"
    assert cells[5] == "0"
    assert cells[6] == "skipped by user"


def test_summarize_skill_final_read_failure_shows_before_unknown_after_and_gold(
    capsys,
):
    from hw_genie.runner import summarize_skill

    result = SkillRunResult(
        upgrades=1,
        targets=1,
        heroes=1,
        deficit_before=5,
        deficit_after=None,
        points_before=5,
        points_after=None,
        gold_spent=None,
    )

    assert summarize_skill([("Alice", (result, None))], dry_run=False) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[2] == "5 -> ?"
    assert cells[3] == "5/20 -> ?"
    assert cells[4] == "?"
    assert cells[5] == "0"
    assert cells[6] == "-"


def test_summarize_skill_truncates_long_note_and_prints_full_text(capsys):
    from hw_genie.runner import _SKILL_NOTE_MAX_WIDTH, summarize_skill

    long_note = "state read failed: heroGetAll hero 1 skills is not an object (detail)"
    result = SkillRunResult(error=long_note)
    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[6].endswith("…")
    assert display_width(cells[6]) <= _SKILL_NOTE_MAX_WIDTH
    assert long_note not in row
    assert f"ℹ️ Alice: {long_note}" in out


def test_summarize_skill_truncates_wide_note_within_display_width(capsys):
    from hw_genie.runner import _SKILL_NOTE_MAX_WIDTH, summarize_skill

    long_note = "あ" * 40
    result = SkillRunResult(error=long_note)
    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[6].endswith("…")
    assert display_width(cells[6]) <= _SKILL_NOTE_MAX_WIDTH
    assert long_note not in row
    assert f"ℹ️ Alice: {long_note}" in out


@pytest.mark.parametrize("length,truncated", [(32, False), (33, True)])
def test_summarize_skill_note_boundary_at_max_width(length, truncated, capsys):
    from hw_genie.runner import _SKILL_NOTE_MAX_WIDTH, summarize_skill

    assert _SKILL_NOTE_MAX_WIDTH == 32
    note = "n" * length
    result = SkillRunResult(error=note)
    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert display_width(cells[6]) <= _SKILL_NOTE_MAX_WIDTH
    if truncated:
        assert cells[6] == "n" * 30 + "…"
        assert display_width(cells[6]) == _SKILL_NOTE_MAX_WIDTH
        assert f"ℹ️ Alice: {note}" in out
    else:
        assert cells[6] == note
        assert f"ℹ️ Alice: {note}" not in out


def test_summarize_skill_colors_ok_partial_and_failed(monkeypatch, capsys):
    from hw_genie.runner import summarize_skill

    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    results = [
        (
            "Alice",
            (
                SkillRunResult(
                    upgrades=2,
                    targets=1,
                    heroes=1,
                    deficit_before=10,
                    deficit_after=8,
                    points_before=2,
                    points_after=0,
                    gold_spent=60,
                ),
                None,
            ),
        ),
        (
            "Bob",
            (
                SkillRunResult(
                    upgrades=1,
                    targets=1,
                    heroes=1,
                    deficit_before=5,
                    deficit_after=4,
                    points_before=2,
                    points_after=1,
                    gold_spent=30,
                    failed=1,
                    error="NotEnough",
                ),
                None,
            ),
        ),
        (
            "Carol",
            (
                SkillRunResult(
                    deficit_before=3,
                    deficit_after=3,
                    points_before=0,
                    points_after=0,
                    error="state read failed",
                ),
                None,
            ),
        ),
    ]

    assert summarize_skill(results) == 2
    out = capsys.readouterr().out
    rows = {
        name: next(line for line in out.splitlines() if name in line and "|" in line)
        for name in ("Alice", "Bob", "Carol")
    }
    expected_codes = {"Alice": "32", "Bob": "33", "Carol": "31"}
    for name, code in expected_codes.items():
        cells = rows[name].split("|")
        assert f"\033[1;{code}m" in cells[0]
        assert f"\033[{code}m" in cells[1]
        for other in ("31", "32", "33"):
            if other == code:
                continue
            for cell in cells:
                assert f"\033[{other}m" not in cell
                assert f"\033[1;{other}m" not in cell
        for cell in cells[2:]:
            assert f"\033[{code}m" not in cell
            assert f"\033[1;{code}m" not in cell


def test_summarize_skill_formats_points_above_natural_cap(capsys):
    from hw_genie.runner import summarize_skill

    result = SkillRunResult(
        upgrades=21,
        targets=1,
        heroes=1,
        deficit_before=30,
        deficit_after=9,
        points_before=21,
        points_after=0,
        gold_spent=420,
    )
    assert summarize_skill([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[3] == "21 (natural cap 20) -> 0/20"


def test_total_deficit_excludes_ascension_skills():
    snap = _snapshot(
        heroes=[
            _hero_state(
                1,
                color=7,
                skills=[(8500, 1), (11, 130), (12, 130), (13, 130)],
            )
        ]
    )
    assert total_deficit(snap) == 0
    assert total_deficit(snap, include_locked=True) == 0


def test_total_deficit_can_include_locked_tiers():
    snap = _snapshot(
        heroes=[
            _hero_state(
                1,
                color=2,
                skills=[(10, 129), (11, 129), (12, 1), (13, 1)],
            )
        ]
    )
    assert total_deficit(snap) == 2
    assert total_deficit(snap, include_locked=True) == 2 + 129 + 129


def test_run_skill_up_reports_deficit_including_locked_tiers(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(
            1,
            color=2,
            skills={10: 129, 11: 129, 12: 1, 13: 1},
        )
    )
    after = _heroes_payload(
        _hero(
            1,
            color=2,
            skills={10: 130, 11: 129, 12: 1, 13: 1},
        )
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=0)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=0)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.deficit_before == 2 + 129 + 129
    assert result.deficit_after == 1 + 129 + 129
    assert result.upgrades == 1


def test_run_skill_up_dry_run_reports_planned_deficit(mock_client, capsys):
    client, mock_call = mock_client
    heroes = _heroes_payload(
        _hero(1, color=2, skills={10: 127, 11: 129, 12: 1, 13: 1})
    )
    mock_call.return_value = _res(_state_detail(heroes, points=11, gold=1000))

    result = run_skill_up(client, account_alias="Alice", dry_run=True)

    # unlocked deficits: 3 + 1, locked: 129 + 129
    assert result.deficit_before == 4 + 129 + 129
    assert result.deficit_after == result.deficit_before - result.upgrades
    assert result.upgrades == 4


def test_run_log_account_failure_skill_branch():
    from hw_genie.main import _run_log_account_failure

    assert _run_log_account_failure("skill-up", SkillRunResult(upgrades=2, points_after=0), None) is None
    assert _run_log_account_failure("skill-up", SkillRunResult(error="state read failed"), None) == "state read failed"
    assert _run_log_account_failure("skill-up", SkillRunResult(failed=1), None) == "1 RPC failure(s)"
    assert _run_log_account_failure("skill-up", "junk", None) == "skill result unavailable"
    assert _run_log_account_failure("skill-up", None, HWAuthError("expired\nmore")) == "expired"


# --- multi CLI ---


def _multi_skill_args(**overrides):
    base = {
        "mode": "skill-up",
        "accounts": ["Alice"],
        "parallel": 1,
        "debug": False,
        "dry_run": False,
        "limit": None,
        "yes": False,
        "watch": False,
        "interval": None,
        "max_runs": None,
    }
    base.update(overrides)
    return type("A", (), base)()


def _patch_multi_skill_workers(monkeypatch, results_fn):
    from hw_genie import main

    monkeypatch.setattr(main, "_preflight_multi_accounts", lambda accounts: (list(accounts), {}))
    monkeypatch.setattr("hw_genie.runner.load_session_headers", lambda acc: {"x-auth-token": "t"})
    monkeypatch.setattr("hw_genie.main.run_all_accounts", results_fn)
    records = {}
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: records.update(k))
    return records


def test_multi_skill_up_write_without_yes_exits_2_before_workers(monkeypatch, capsys):
    from hw_genie import main

    called = []
    monkeypatch.setattr(main, "run_all_accounts", lambda *a, **k: called.append(1) or {})
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args())
    assert exc.value.code == 2
    assert called == []
    assert "--yes" in capsys.readouterr().err


def test_multi_skill_up_watch_without_yes_does_not_suggest_dry_run(monkeypatch, capsys):
    from hw_genie import main

    called = []
    monkeypatch.setattr(main, "run_all_accounts", lambda *a, **k: called.append(1) or {})
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args(watch=True))
    assert exc.value.code == 2
    assert called == []
    err = capsys.readouterr().err
    assert "--yes" in err
    assert "--watch" in err
    assert "--dry-run" not in err


def test_multi_skill_up_dry_run_without_yes_is_allowed_and_sequential(monkeypatch):
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["max_parallel"] = max_parallel
        return {
            acc: (SkillRunResult(upgrades=2, targets=1, heroes=1, points_before=5, points_after=3), None)
            for acc in (accounts or [])
        }

    records = _patch_multi_skill_workers(monkeypatch, fake_run)
    main.cmd_multi(_multi_skill_args(dry_run=True))

    assert captured["max_parallel"] == 1
    assert records["status"] == "ok"
    assert records["mode"] == "skill-up"


def test_multi_skill_up_yes_with_parallel_runs_parallel_and_records_rows(monkeypatch):
    from hw_genie import main

    captured = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["accounts"] = list(accounts or [])
        captured["max_parallel"] = max_parallel
        return {
            acc: (
                SkillRunResult(
                    upgrades=1,
                    targets=1,
                    heroes=1,
                    points_before=2,
                    points_after=1,
                    gold_before=100,
                    gold_after=70,
                    gold_spent=30,
                ),
                None,
            )
            for acc in (accounts or [])
        }

    records = _patch_multi_skill_workers(monkeypatch, fake_run)
    main.cmd_multi(
        _multi_skill_args(yes=True, parallel=2, accounts=["Alice", "Bob"])
    )

    assert captured["accounts"] == ["Alice", "Bob"]
    assert captured["max_parallel"] == 2
    assert records["status"] == "ok"
    assert records["mode"] == "skill-up"
    rows = {entry["account"]: entry for entry in records["accounts"]}
    assert set(rows) == {"Alice", "Bob"}
    for entry in rows.values():
        assert entry["ok"] is True
        assert entry["error"] is None


def test_multi_skill_up_rejects_invalid_limit_before_workers(monkeypatch, capsys):
    from hw_genie import main

    monkeypatch.setattr(main, "run_all_accounts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args(yes=True, limit=0))
    assert exc.value.code == 2
    assert "--limit" in capsys.readouterr().err


def test_multi_skill_up_dry_run_rejects_invalid_limit_before_workers(monkeypatch, capsys):
    from hw_genie import main

    called = []
    monkeypatch.setattr(main, "run_all_accounts", lambda *a, **k: called.append(1) or {})
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args(dry_run=True, yes=False, limit=0))
    assert exc.value.code == 2
    assert called == []
    assert "--limit" in capsys.readouterr().err


@pytest.mark.parametrize(
    "overrides,needle",
    [
        ({"yes": True, "watch": True, "dry_run": True}, "--watch"),
        ({"yes": True, "interval": 5}, "--interval"),
        ({"yes": True, "max_runs": 2}, "--max-runs"),
        ({"yes": True, "watch": True, "interval": 0}, "--interval"),
        ({"yes": True, "watch": True, "max_runs": 0}, "--max-runs"),
    ],
)
def test_multi_skill_up_watch_rejects_invalid_options_before_workers(
    monkeypatch, capsys, overrides, needle
):
    from hw_genie import main

    called = []
    monkeypatch.setattr(main, "run_all_accounts", lambda *a, **k: called.append(1) or {})
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args(**overrides))
    assert exc.value.code == 2
    assert called == []
    assert needle in capsys.readouterr().err


def test_multi_skill_up_watch_forwards_options_and_enables_cooperative_wait(monkeypatch):
    from hw_genie import main, runner

    captured = {}

    def fake_watch(**kwargs):
        captured["routine_kwargs"] = kwargs
        return lambda client, account: SkillRunResult()

    monkeypatch.setattr(runner, "skill_up_watch_routine", fake_watch)

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["accounts"] = list(accounts or [])
        captured["max_parallel"] = max_parallel
        captured["cooperative_wait"] = cooperative_wait
        return {
            acc: (
                SkillRunResult(
                    upgrades=1,
                    rounds=2,
                    stop_reason="session expired",
                    spendable_deficit=0,
                ),
                None,
            )
            for acc in (accounts or [])
        }

    records = _patch_multi_skill_workers(monkeypatch, fake_run)
    main.cmd_multi(
        _multi_skill_args(
            yes=True,
            watch=True,
            interval=5,
            max_runs=4,
            limit=2,
            parallel=2,
            accounts=["Alice", "Bob"],
        )
    )

    assert captured["routine_kwargs"] == {
        "limit": 2,
        "interval_minutes": 5,
        "max_runs": 4,
    }
    assert captured["accounts"] == ["Alice", "Bob"]
    assert captured["max_parallel"] == 2
    assert captured["cooperative_wait"] is True
    assert records["status"] == "ok"


def test_multi_skill_up_watch_defers_default_interval_to_routine(monkeypatch):
    from hw_genie import main, runner

    captured = {}

    def fake_watch(**kwargs):
        captured.update(kwargs)
        return lambda client, account: SkillRunResult()

    monkeypatch.setattr(runner, "skill_up_watch_routine", fake_watch)
    _patch_multi_skill_workers(
        monkeypatch,
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: {
            acc: (SkillRunResult(), None) for acc in (accounts or [])
        },
    )
    main.cmd_multi(_multi_skill_args(yes=True, watch=True))

    assert captured["interval_minutes"] is None
    assert captured["max_runs"] is None
    assert captured["limit"] is None


def test_multi_skill_up_records_failure_with_reason(monkeypatch):
    from hw_genie import main

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        return {
            "Alice": (SkillRunResult(points_before=11, points_after=11, error="state read failed"), None),
            "Bob": (SkillRunResult(upgrades=1, targets=1, heroes=1, points_before=1, points_after=0, gold_spent=10), None),
        }

    records = _patch_multi_skill_workers(monkeypatch, fake_run)
    with pytest.raises(SystemExit) as exc:
        main.cmd_multi(_multi_skill_args(yes=True, accounts=["Alice", "Bob"]))
    assert exc.value.code == 1
    assert records["status"] == "failed"
    entries = {e["account"]: e for e in records["accounts"]}
    assert entries["Alice"]["ok"] is False
    assert entries["Alice"]["error"] == "state read failed"
    assert entries["Bob"]["ok"] is True


# --- single CLI ---


def _skill_cmd_args(action, **overrides):
    base = {
        "action": action,
        "account": "Alice",
        "raw": False,
        "dry_run": False,
        "yes": True,
        "limit": None,
    }
    base.update(overrides)
    return type("A", (), base)()


def _patch_skill_cmd(monkeypatch):
    from hw_genie import main

    monkeypatch.setattr(main, "resolve_account", lambda alias=None: alias or "Alice")
    monkeypatch.setattr(main, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"})
    monkeypatch.setattr(main, "HWClient", lambda headers: object())


def test_cmd_skill_validates_limit_before_loading_session(monkeypatch, capsys):
    from hw_genie import main

    def _no_session(args, account=None):
        raise AssertionError("flags must be validated before the session is loaded")

    monkeypatch.setattr(main, "_ensure_session", _no_session)
    with pytest.raises(SystemExit) as exc:
        main.cmd_skill(_skill_cmd_args("up", limit=0))
    assert exc.value.code == 2
    assert "--limit" in capsys.readouterr().err


def test_cmd_skill_status_read_failure_raises_read_error(monkeypatch):
    from hw_genie import main

    _patch_skill_cmd(monkeypatch)

    def _boom(client, account, raw=False):
        raise SkillReadError("skill state read failed (boom)")

    monkeypatch.setattr("hw_genie.commands.hero_skill.print_status", _boom)
    with pytest.raises(SkillReadError, match="skill state read failed"):
        main.cmd_skill(_skill_cmd_args("status"))


def test_main_skill_status_read_failure_exits_1(monkeypatch, capsys):
    from hw_genie import main

    _patch_skill_cmd(monkeypatch)

    def _boom(client, account, raw=False):
        raise SkillReadError("skill state read failed (boom)")

    monkeypatch.setattr("hw_genie.commands.hero_skill.print_status", _boom)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr("hw_genie.core.database.install_token_masking_filter", lambda: None)
    monkeypatch.setattr(main, "setup_logging", lambda debug=False, quiet=False: None)

    with pytest.raises(SystemExit) as exc:
        main.main(["skill", "status", "-a", "Alice"])

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "skill state read failed" in err
    assert "Unexpected Error" not in err


def test_cmd_skill_up_failure_raises_cli_error(monkeypatch):
    from hw_genie import main
    from hw_genie.core.client import HWCliError

    _patch_skill_cmd(monkeypatch)
    monkeypatch.setattr(
        "hw_genie.commands.hero_skill.run_skill_up",
        lambda client, account_alias=None, **kwargs: SkillRunResult(error="skipped by user"),
    )
    with pytest.raises(HWCliError, match="skill up failed: skipped by user"):
        main.cmd_skill(_skill_cmd_args("up"))


def test_cmd_skill_up_no_targets_does_not_exit(monkeypatch):
    from hw_genie import main

    _patch_skill_cmd(monkeypatch)
    monkeypatch.setattr(
        "hw_genie.commands.hero_skill.run_skill_up",
        lambda client, account_alias=None, **kwargs: SkillRunResult(points_before=11, points_after=11),
    )
    assert main.cmd_skill(_skill_cmd_args("up")) is None


def test_cmd_skill_forwards_dry_run_yes_limit_to_run_skill_up(monkeypatch):
    from hw_genie import main

    _patch_skill_cmd(monkeypatch)
    captured = {}

    def fake_run(client, account_alias=None, **kwargs):
        captured["account_alias"] = account_alias
        captured.update(kwargs)
        return SkillRunResult()

    monkeypatch.setattr("hw_genie.commands.hero_skill.run_skill_up", fake_run)
    main.cmd_skill(_skill_cmd_args("up", dry_run=True, yes=True, limit=3))

    assert captured == {
        "account_alias": "Alice",
        "dry_run": True,
        "confirm": True,
        "limit": 3,
    }


def test_cmd_skill_passes_resolved_alias_when_account_is_omitted(monkeypatch):
    from hw_genie import main

    captured = {}
    monkeypatch.setattr(main, "resolve_account", lambda alias=None: alias or "Alice")
    monkeypatch.setattr(main, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"})
    monkeypatch.setattr(main, "HWClient", lambda headers: object())
    monkeypatch.setattr(
        "hw_genie.commands.hero_skill.print_status",
        lambda client, account, raw=False: captured.update(status_account=account),
    )
    main.cmd_skill(_skill_cmd_args("status", account=None))
    assert captured["status_account"] == "Alice"

    monkeypatch.setattr(
        "hw_genie.commands.hero_skill.run_skill_up",
        lambda client, account_alias=None, **kwargs: captured.update(up_alias=account_alias) or SkillRunResult(),
    )
    main.cmd_skill(_skill_cmd_args("up", account=None))
    assert captured["up_alias"] == "Alice"


def test_run_skill_up_prints_hero_and_skill_names_when_library_is_cached(
    mock_client, mock_sleep, capsys
):
    from hw_genie.core.library import build_names, save_library

    save_library(
        build_names(
            {
                "hero": {"1": {"id": 1}},
                "skill": {
                    "10": {"id": 10},
                    "11": {"id": 11},
                    "12": {"id": 12},
                    "13": {"id": 13},
                },
            },
            {
                "LIB_HERO_NAME_1": "Mojo",
                "LIB_SKILL_10": "Tornado",
            },
        ),
        locale="en",
        source={},
    )
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert not result.is_failure
    out = capsys.readouterr().out
    assert "hero 1 (Mojo)" in out
    assert "skill 10 (Tornado)" in out
    assert "✅ [1/1] hero 1 (Mojo) skill 10 (Tornado)" in out
    assert result.summary == "1 (Mojo):10 (Tornado) +1"

def test_print_status_shows_library_names_for_hero_and_skill(mock_client, capsys):
    from hw_genie.core.library import save_library

    save_library(
        {"hero": {"1": "オーロラ"}, "skill": {"10": "全幅スキル"}},
        locale="ja",
        source={},
    )
    client, mock_call = mock_client
    mock_call.return_value = _res(
        _state_detail(_heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130})))
    )

    print_status(client, "Alice")

    out = capsys.readouterr().out
    assert "hero 1 (オーロラ)" in out
    assert "skill 10 (全幅スキル)" in out

def test_print_status_aligns_fullwidth_hero_and_skill_names(mock_client, capsys):
    from hw_genie.core.library import save_library

    save_library(
        {
            "hero": {"1": "オーロラ", "2": "Al"},
            "skill": {"10": "全幅スキル", "20": "Short"},
        },
        locale="ja",
        source={},
    )
    client, mock_call = mock_client
    mock_call.return_value = _res(
        _state_detail(
            _heroes_payload(
                _hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}),
                _hero(2, skills={20: 128, 21: 130, 22: 130, 23: 130}),
            )
        )
    )

    print_status(client, "Alice")

    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.lstrip().startswith("hero ")
    ]
    assert len(lines) == 2
    lv_positions = [display_width(line.split(" lv ")[0]) for line in lines]
    tier_positions = [display_width(line.split(" (tier ")[0]) for line in lines]
    assert len(set(lv_positions)) == 1
    assert len(set(tier_positions)) == 1

def test_parse_heroes_error_messages_use_library_names():
    from hw_genie.core.library import save_library

    save_library(
        {"hero": {"1": "Aurora"}, "skill": {"10": "Skill Ten"}},
        locale="en",
        source={},
    )
    with pytest.raises(SkillReadError, match=r"hero 1 \(Aurora\) level is unreadable"):
        parse_heroes(_heroes_payload(_raw_hero(1, level=0)))
    with pytest.raises(
        SkillReadError,
        match=r"hero 1 \(Aurora\) skill 10 \(Skill Ten\) level is unreadable",
    ):
        parse_heroes(
            _heroes_payload(_raw_hero(1, skills={10: "bad", 11: 1, 12: 1, 13: 1}))
        )


def test_run_skill_up_dry_run_summary_and_multi_note_use_library_names(
    mock_client, capsys
):
    from hw_genie.core.library import save_library
    from hw_genie.runner import summarize_skill

    save_library(
        {"hero": {"1": "Aurora"}, "skill": {"10": "全幅スキル"}},
        locale="ja",
        source={},
    )
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 127, 11: 130, 12: 130, 13: 130}))
    mock_call.return_value = _res(_state_detail(heroes, points=11, gold=1000))

    result = run_skill_up(client, account_alias="Alice", dry_run=True)

    assert result.summary == "1 (Aurora):10 (全幅スキル) +3"
    capsys.readouterr()
    assert summarize_skill([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "1 (Aurora):10 (全幅スキル) +3" in out

    save_library({}, locale="en", source={})
    mock_call.return_value = _res(_state_detail(heroes, points=11, gold=1000))
    fallback = run_skill_up(client, account_alias="Alice", dry_run=True)
    assert fallback.summary == "1:10 +3"
    capsys.readouterr()
    assert summarize_skill([("Alice", (fallback, None))], dry_run=True) == 0
    assert "1:10 +3" in capsys.readouterr().out


def test_run_skill_up_watch_auth_during_write_multi_round_marks_gold_unknown(
    mock_client, mock_sleep
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 127, 11: 130, 12: 130, 13: 130}))
    after_one = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after_one, points=0, gold=70)),
        _res(_state_detail(after_one, points=3, gold=70)),
        _upgrade_ok(),
        HWAuthError("expired"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.points_before == 1
    assert result.points_after == 2
    assert result.deficit_before == 3
    assert result.deficit_after == 1
    assert result.gold_before == 100
    assert result.gold_after is None
    assert result.gold_spent is None
    assert result.stop_reason == "session expired"
    assert result.failed == 0
    assert result.error is None
    assert not result.is_failure
    assert summarize_skill([("Alice", (result, None))]) == 0


def test_merge_watch_round_final_read_skipped_gold_depends_on_upgrades():
    from hw_genie.commands.hero_skill import _WatchTracking, _merge_watch_round

    aggregate = SkillRunResult()
    tracking = _WatchTracking()
    _merge_watch_round(
        aggregate,
        SkillRunResult(
            points_before=3,
            deficit_before=3,
            gold_before=100,
            points_after=2,
            deficit_after=2,
            spendable_deficit=2,
            gold_after=70,
            gold_spent=30,
            upgrades=1,
        ),
        tracking=tracking,
    )

    # 書き込み成功 0 レベルでスキップした周回は確定残高・累計消費を維持する。
    _merge_watch_round(
        aggregate,
        SkillRunResult(
            points_before=2,
            deficit_before=2,
            spendable_deficit=2,
            points_after=2,
            deficit_after=2,
            final_read_skipped=True,
        ),
        tracking=tracking,
    )
    assert aggregate.points_after == 2
    assert aggregate.deficit_after == 2
    assert aggregate.gold_after == 70
    assert aggregate.gold_spent == 30
    assert aggregate.spendable_deficit == 2

    # 1 レベル以上成功してスキップした周回は残高・累計消費を不明（None）にする。
    _merge_watch_round(
        aggregate,
        SkillRunResult(
            points_before=2,
            deficit_before=2,
            upgrades=1,
            final_read_skipped=True,
        ),
        tracking=tracking,
    )
    assert aggregate.points_after == 1
    assert aggregate.deficit_after == 1
    assert aggregate.gold_after is None
    assert aggregate.gold_spent is None
    assert aggregate.spendable_deficit == 2

    # 後続の周回が実測成功しても累計 gold_spent は None（?）のまま。
    _merge_watch_round(
        aggregate,
        SkillRunResult(
            points_before=1,
            deficit_before=1,
            gold_before=50,
            points_after=0,
            deficit_after=0,
            spendable_deficit=0,
            gold_after=20,
            gold_spent=30,
            upgrades=1,
        ),
        tracking=tracking,
    )
    assert aggregate.gold_spent is None
    assert aggregate.gold_after == 20
    assert aggregate.points_after == 0


def test_run_skill_up_watch_non_auth_write_error_then_final_auth_error_is_failure(
    mock_client, mock_sleep
):
    from hw_genie.main import _run_log_account_failure
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_error("NotEnough"),
        HWAuthError("expired"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.stop_reason == "session expired"
    assert result.failed == 1
    assert "NotEnough" in (result.error or "")
    assert result.details
    assert result.is_failure
    assert summarize_skill([("Alice", (result, None))]) == 1
    assert _run_log_account_failure("skill-up", result, None) is not None


def test_run_skill_up_watch_unexpected_write_exception_keeps_measured_partial(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 129, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 129, 11: 129, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        RuntimeError("connection reset"),
        _res(_state_detail(after, points=1, gold=70)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=1,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.targets == 1
    assert result.heroes == 1
    assert result.points_before == 2
    assert result.points_after == 1
    assert result.gold_before == 100
    assert result.gold_after == 70
    assert result.gold_spent == 30
    assert result.failed == 1
    assert result.error is not None and "connection reset" in result.error
    assert result.stop_reason == "max runs reached (1)"
    assert result.is_failure
    assert len(_write_calls(mock_call)) == 2


def test_run_skill_up_unexpected_write_exception_keeps_measured_partial(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 129, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 129, 11: 129, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        RuntimeError("connection reset"),
        _res(_state_detail(after, points=1, gold=70)),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.upgrades == 1
    assert result.gold_spent == 30
    assert result.points_after == 1
    assert result.gold_after == 70
    assert result.failed == 1
    assert result.error is not None and "connection reset" in result.error
    assert result.is_failure


def test_run_skill_up_watch_unexpected_write_exception_falls_back_when_reread_fails(
    mock_client, mock_sleep
):
    from hw_genie.main import _run_log_account_failure

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 129, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        RuntimeError("connection reset"),
        _res({}, status=ResponseStatus.ERROR, error_name="read boom"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=1,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.upgrades == 1
    assert result.points_after is None
    assert result.gold_after is None
    assert result.gold_spent is None
    assert result.failed >= 1
    assert result.error is not None and "final state read failed" in result.error
    assert result.error == result.details[-1]
    assert any("connection reset" in detail for detail in result.details)
    assert _run_log_account_failure("skill-up", result, None) == result.error
    assert result.is_failure


def test_run_skill_up_watch_refresh_auth_error_stops_session_expired(
    mock_client, mock_sleep
):
    client, mock_call = mock_client

    def refresh():
        raise HWAuthError("expired")

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        refresh_headers=refresh,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 0
    assert result.stop_reason == "session expired"
    assert result.failed == 0
    assert result.error is None
    assert not result.is_failure
    assert mock_call.call_count == 0


def test_run_skill_up_watch_refresh_auth_error_on_later_round_keeps_prior_round(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 128, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]
    calls = {"count": 0}

    def refresh():
        calls["count"] += 1
        if calls["count"] == 2:
            raise HWAuthError("expired")
        return {"x-auth-token": "t1"}

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        refresh_headers=refresh,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.points_after == 0
    assert result.gold_spent == 30
    assert result.stop_reason == "session expired"
    assert result.failed == 0
    assert not result.is_failure
    assert len(_write_calls(mock_call)) == 1


def test_run_skill_up_watch_refresh_runtime_error_fails_round_and_continues(
    mock_client, mock_sleep
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    after = _heroes_payload(_hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res(_state_detail(after, points=0, gold=70)),
    ]
    calls = {"count": 0}

    def refresh():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("db down")
        return {"x-auth-token": "t2"}

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        refresh_headers=refresh,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.failed == 1
    assert result.error == "db down"
    assert result.upgrades == 1
    assert result.points_after == 0
    assert result.gold_spent == 30
    assert result.stop_reason == "nothing left to upgrade"
    assert result.is_failure
    assert client.headers["x-auth-token"] == "t2"
    assert summarize_skill([("Alice", (result, None))]) == 1


def test_skill_up_watch_routine_refresh_auth_error_reraises_into_watch(
    monkeypatch, mock_sleep
):
    from hw_genie import runner
    from hw_genie.core.client import HWClient

    def auth_boom(account, fresh=False):
        raise HWAuthError("expired")

    monkeypatch.setattr(runner, "load_session_headers", auth_boom)
    client = HWClient({"x-auth-token": "old-token"})

    result = runner.skill_up_watch_routine(interval_minutes=5)(client, "Alice")

    assert isinstance(result, SkillRunResult)
    assert result.stop_reason == "session expired"
    assert result.rounds == 0
    assert not result.is_failure


def test_run_skill_up_final_read_skill_error_marks_flag_without_failure(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res({}, status=ResponseStatus.ERROR, error_name="read boom"),
    ]

    result = run_skill_up(client, account_alias="Alice", confirm=True)

    assert result.final_read_failed is True
    assert result.final_read_error is not None and "read boom" in result.final_read_error
    assert result.points_after is None
    assert result.gold_after is None
    assert result.gold_spent is None
    assert not result.is_failure


def test_run_skill_up_watch_final_read_skill_error_after_unknown_and_exit_one(
    mock_client, mock_sleep
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res({}, status=ResponseStatus.ERROR, error_name="read boom"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=1,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 1
    assert result.upgrades == 1
    assert result.points_before == 1
    assert result.points_after is None
    assert result.deficit_after is None
    assert result.gold_after is None
    assert result.gold_spent is None
    assert result.error is not None and "final state read failed" in result.error
    assert result.is_failure
    assert summarize_skill([("Alice", (result, None))]) == 1


def test_run_skill_up_watch_final_read_skill_error_still_fails_after_later_success(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.runner import summarize_skill

    client, mock_call = mock_client
    monkeypatch.setattr("hw_genie.runner.wait_for_cancel", lambda seconds: False)
    heroes = _heroes_payload(
        _hero(1, skills={10: 129, 11: 128, 12: 130, 13: 130})
    )
    after_one = _heroes_payload(
        _hero(1, skills={10: 129, 11: 129, 12: 130, 13: 130})
    )
    after_two = _heroes_payload(
        _hero(1, skills={10: 130, 11: 129, 12: 130, 13: 130})
    )
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res({}, status=ResponseStatus.ERROR, error_name="read boom"),
        _res(_state_detail(after_one, points=1, gold=70)),
        _upgrade_ok(),
        _res(_state_detail(after_two, points=0, gold=40)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.points_after == 0
    assert result.stop_reason == "max runs reached (2)"
    assert result.error is not None and "final state read failed" in result.error
    assert result.is_failure
    assert summarize_skill([("Alice", (result, None))]) == 1


def test_run_skill_up_watch_note_reflects_latest_failure_across_rounds(
    mock_client, mock_sleep, capsys
):
    from hw_genie.runner import summarize_skill

    """先の周回の失敗が残っていても Note 列に最新のエラー理由を出す。"""
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        # Round 1: write failure recorded in details, final read succeeds.
        _res(_state_detail(heroes, points=1, gold=100)),
        _res({}, status=ResponseStatus.ERROR, error_name="upgrade boom"),
        _res(_state_detail(heroes, points=1, gold=100)),
        # Round 2: initial read failure has error only (no round details).
        _res({}, status=ResponseStatus.ERROR, error_name="init boom"),
        # Round 3: final read SkillReadError sets final_read_failed.
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        _res({}, status=ResponseStatus.ERROR, error_name="final boom"),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        limit=1,
        max_runs=3,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )
    capsys.readouterr()

    assert result.error is not None and "final state read failed" in result.error
    assert result.details[-1] == result.error
    assert any("init boom" in d for d in result.details)
    assert summarize_skill([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert "final state read failed" in out


def test_merge_watch_round_write_error_and_final_read_failure_records_both():
    from hw_genie.commands.hero_skill import _merge_watch_round

    """同一周回の最終再読失敗を error に採用し、書き込みエラーは details と failed に残す。"""
    aggregate = SkillRunResult()
    round_result = SkillRunResult(
        points_before=1,
        upgrades=1,
        failed=1,
        error="write boom",
        details=["write boom detail"],
        final_read_failed=True,
        final_read_error="final boom",
    )
    _merge_watch_round(aggregate, round_result)

    assert aggregate.failed == 1
    assert aggregate.error is not None and "final state read failed" in aggregate.error
    assert "final boom" in aggregate.error
    assert aggregate.error == aggregate.details[-1]
    assert len(aggregate.details) == 2
    assert aggregate.details[0] == "write boom detail"
    assert any("write boom" in detail for detail in aggregate.details)


def test_run_skill_up_final_read_unexpected_exception_propagates(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=1, gold=100)),
        _upgrade_ok(),
        RuntimeError("final boom"),
    ]

    with pytest.raises(RuntimeError, match="final boom"):
        run_skill_up(client, account_alias="Alice", confirm=True)


def test_run_skill_up_watch_final_read_unexpected_exception_keeps_partial_and_continues(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    heroes = _heroes_payload(_hero(1, skills={10: 129, 11: 128, 12: 130, 13: 130}))
    mid = _heroes_payload(_hero(1, skills={10: 129, 11: 129, 12: 130, 13: 130}))
    after_two = _heroes_payload(_hero(1, skills={10: 130, 11: 129, 12: 130, 13: 130}))
    mock_call.side_effect = [
        _res(_state_detail(heroes, points=2, gold=100)),
        _upgrade_ok(),
        RuntimeError("final boom"),
        _res(_state_detail(mid, points=1, gold=70)),
        _upgrade_ok(),
        _res(_state_detail(after_two, points=0, gold=40)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        limit=1,
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.points_before == 2
    assert result.points_after == 0
    assert result.failed == 1
    assert result.error is not None and "final boom" in result.error
    assert result.is_failure


def test_run_skill_up_watch_final_read_exception_tracks_confirmed_targets_across_rounds(
    mock_client, mock_sleep
):
    client, mock_call = mock_client
    snap_one = _heroes_payload(
        _hero(1, skills={10: 129, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 129, 21: 130, 22: 130, 23: 130}),
    )
    snap_two = _heroes_payload(
        _hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 129, 21: 130, 22: 130, 23: 130}),
    )
    after_two = _heroes_payload(
        _hero(1, skills={10: 130, 11: 130, 12: 130, 13: 130}),
        _hero(2, skills={20: 130, 21: 130, 22: 130, 23: 130}),
    )
    mock_call.side_effect = [
        _res(_state_detail(snap_one, points=2, gold=100)),
        _upgrade_ok(),
        RuntimeError("final boom"),
        _res(_state_detail(snap_two, points=1, gold=70)),
        _upgrade_ok(),
        _res(_state_detail(after_two, points=0, gold=40)),
    ]

    result = run_skill_up_watch(
        client,
        account_alias="Alice",
        limit=1,
        max_runs=2,
        wait=lambda seconds: False,
        should_stop=lambda: False,
        clock=lambda: 0.0,
    )

    assert result.rounds == 2
    assert result.upgrades == 2
    assert result.targets == 2
    assert result.heroes == 2
    assert result.points_before == 2
    assert result.points_after == 0
    assert result.failed == 1
    assert result.error is not None and "final boom" in result.error
    assert result.is_failure


def test_skill_up_pending_interrupt_opt_in_only(capsys):
    from hw_genie import runner
    from hw_genie.main import _build_run_log_summary, _run_log_account_failure
    from hw_genie.runner import _PendingInterruptError

    marker = _PendingInterruptError()
    assert _run_log_account_failure("skill-up", None, marker) == "interrupted by user"
    assert (
        _run_log_account_failure(
            "skill-up", None, marker, allow_pending_interrupt=True
        )
        is None
    )
    results = {"Bob": (None, marker)}
    entries, summary = _build_run_log_summary(
        "skill-up", results, allow_pending_interrupt=True
    )
    assert entries == [
        {"account": "Bob", "ok": True, "error": None, "interrupted": True}
    ]
    assert summary is None

    assert runner.summarize_skill([("Bob", (None, marker))]) == 1
    assert (
        runner.summarize_skill(
            [("Bob", (None, marker))], allow_pending_interrupt=True
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "❌ Failed (1): Bob" in out
    assert "❌ Failed (" not in out.split("❌ Failed (1): Bob")[-1]


def test_multi_skill_up_watch_ctrl_c_parallel_one_cooperative_cancel_exits_zero(
    monkeypatch, capsys
):
    import threading
    import time

    from hw_genie import main, runner

    runner.reset_cancel()
    accounts = ["Alice", "Bob", "Carol"]
    started = threading.Event()
    records = {}

    try:
        def fake_watch_routine(**kwargs):
            def run(client, account):
                started.set()
                deadline = time.monotonic() + 5.0
                while not runner.is_cancelled() and time.monotonic() < deadline:
                    time.sleep(0.005)
                return SkillRunResult(
                    upgrades=1,
                    targets=1,
                    heroes=1,
                    points_before=2,
                    points_after=1,
                    gold_before=100,
                    gold_after=70,
                    gold_spent=30,
                    rounds=1,
                    stop_reason="cancelled",
                    cancelled=True,
                )

            return run

        def interrupting_as_completed(futures, *args, **kwargs):
            # Deliver one Ctrl+C on the main thread once the single running
            # worker is in flight (pending futures have not started).
            if not started.wait(timeout=5.0):
                raise AssertionError("worker did not start in time")
            raise KeyboardInterrupt()

        monkeypatch.setattr(main, "_preflight_multi_accounts", lambda accs: (list(accs), {}))
        monkeypatch.setattr(runner, "load_session_headers", lambda acc, fresh=False: {"x-auth-token": "t"})
        monkeypatch.setattr(runner, "skill_up_watch_routine", fake_watch_routine)
        monkeypatch.setattr(runner, "as_completed", interrupting_as_completed)
        monkeypatch.setattr(
            "hw_genie.core.run_log.record_run_log", lambda **k: records.update(k)
        )

        main.cmd_multi(
            _multi_skill_args(
                yes=True, watch=True, parallel=1, accounts=list(accounts)
            )
        )

        assert records["mode"] == "skill-up"
        assert records["status"] == "ok"
        assert records["exit_code"] == 0
        assert records["error_summary"] is None
        entries = {e["account"]: e for e in records["accounts"]}
        assert set(entries) == set(accounts)
        assert entries["Alice"] == {
            "account": "Alice",
            "ok": True,
            "error": None,
            "interrupted": False,
        }
        for pending in ("Bob", "Carol"):
            assert entries[pending] == {
                "account": pending,
                "ok": True,
                "error": None,
                "interrupted": True,
            }
        out = capsys.readouterr().out
        assert "❌ Failed (" not in out
        assert "interrupted" in out
    finally:
        runner.reset_cancel()
