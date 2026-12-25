"""``hw_genie.commands.quests`` のテスト。

モックデータは questGetAll レスポンス形式の抜粋を元に
作成している。ID・state・progress・報酬の形状は実際の API レスポンスに従う。
"""

import json
from unittest.mock import MagicMock

from hw_genie.commands.quests import (
    classify_quest,
    format_create_time,
    format_reward,
    parse_quests,
    run_quest_status,
)
from hw_genie.core.client import HWClient, ResponseStatus


# --- 実レスポンスを模したモックデータ ---
MOCK_QUESTS = [
    {"id": 10004, "state": 1, "progress": 2, "reward": {"consumable": {"56": 1}, "gold": 6400}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10006, "state": 1, "progress": 0, "reward": {"consumable": {"56": 1}, "gold": 4500}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10007, "state": 1, "progress": 0, "reward": {"consumable": {"56": 1}, "gold": 6000}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10024, "state": 2, "progress": 1, "reward": {"consumable": {"45": 1}}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10028, "state": 2, "progress": 1, "reward": {"consumable": {"53": 400}}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10030, "state": 2, "progress": 1, "reward": {"coin": {"4": 100}}, "createTime": 1783046661, "farmCount": 0},
    {"id": 10050, "state": 2, "progress": 1858, "reward": {"consumable": {"3": 10}, "gold": 10000}, "createTime": 1783046661, "farmCount": 0, "order": 4},
    {"id": 10033, "state": 1, "progress": 0, "reward": {"consumable": {"81": 15}, "dungeonActivity": 150}, "createTime": 1783046661, "farmCount": 0},
    {"id": 20000010, "state": 1, "progress": 12, "reward": {"clanQuestsPoints": 4, "prestige": 20}, "createTime": 1783046661, "farmCount": 0},
    {"id": 20010002, "state": 3, "progress": 948, "reward": {"stamina": 200}, "createTime": 1783046661, "farmCount": 0},
    {"id": 232010, "state": 1, "progress": 1900, "reward": {"coin": {"24": "500"}}, "createTime": 1783046661, "farmCount": 0},
    {"id": 398703, "state": 1, "progress": 0, "reward": {"consumable": {"215": "3"}}, "createTime": 1783046661, "farmCount": 0},
    {"id": "2609007064", "state": 1, "progress": 1, "reward": {"battlePassExp": {"2608000109": 350}}, "createTime": 1783046661, "farmCount": 0},
    {"id": 11004, "state": 1, "progress": 0, "reward": {"consumable": {"172": 2, "173": 1}}, "createTime": 1783046661, "farmCount": 0, "order": 1},
    {"id": 784, "state": 1, "progress": 0, "reward": {"starmoney": 50}, "createTime": 1705763533, "farmCount": 0},
]


def _make_client(quests: list[dict] | None = None) -> HWClient:
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.status = ResponseStatus.SUCCESS
    res.error_name = None
    res.detail = {"response": quests if quests is not None else MOCK_QUESTS}
    setattr(client, "quest_get_all", MagicMock(return_value=res))
    return client


# --- parse_quests ---


def test_parse_quests_normalizes_fields():
    quests = parse_quests(MOCK_QUESTS)
    assert len(quests) == 15

    by_id = {q.id: q for q in quests}
    # id が int/str 混在でも int に正規化される
    assert by_id[2609007064].name.startswith("Battle Pass")
    assert by_id[10004].progress == 2
    assert by_id[10004].state == 1
    # state=2 は「報酬受取可能（未受領）」であり完了ではない
    assert by_id[10050].is_claimable
    assert not by_id[10050].is_done
    assert by_id[10050].target == 1750
    # state=3 は受領済み
    assert by_id[20010002].is_done
    assert not by_id[20010002].is_claimable
    assert by_id[10004].reward == {"consumable": {"56": 1}, "gold": 6400}
    # マスタから target が引き継がれる
    assert by_id[10004].target == 3
    assert by_id[20000010].target is None


def test_parse_quests_ignores_invalid_entries():
    assert parse_quests("not-a-list") == []
    assert parse_quests([{"state": 1}, None, 42, {"id": "x"}]) == []


# --- classify_quest ---


def test_classify_quest_master_entries():
    category, name = classify_quest(10004)
    assert category == "daily"
    assert "Arena" in name
    # 召喚 / エメラルド交換の対応（gacha_open のレスポンスで確定済み）
    assert classify_quest(10007)[1] == "Perform 1 summon in the Soul Atrium"
    assert classify_quest(10006)[1] == "Use emerald exchange"


def test_classify_quest_family_rules():
    assert classify_quest(20000010)[0] == "guild"
    assert classify_quest(20010002)[0] == "guild"
    assert classify_quest(11004)[0] == "weekly"
    assert classify_quest(232010)[0] == "main"
    assert classify_quest(398703)[0] == "event"
    assert classify_quest(2609007064)[0] == "battlepass"
    assert classify_quest(2735007330)[0] == "battlepass"
    assert classify_quest(784)[0] == "one_time"
    assert classify_quest(30658)[0] == "one_time"


# --- format helpers ---


def test_format_reward_nested_dict():
    assert format_reward({"starmoney": 50}) == "starmoney 50"
    assert format_reward({"consumable": {"56": 1}, "gold": 6400}) == "consumable[56×1] + gold 6400"
    assert format_reward(None) == "-"
    assert format_reward({}) == "-"


def test_format_reward_non_dict_returns_dash():
    assert format_reward(["stamina", 200]) == "-"
    assert format_reward("stamina") == "-"
    assert format_reward(200) == "-"


def test_parse_quests_normalizes_non_dict_reward():
    quests = parse_quests(
        [
            {"id": 10004, "state": 2, "reward": ["stamina", 200]},
            {"id": 10006, "state": 2, "reward": "stamina"},
            {"id": 10007, "state": 2, "reward": None},
        ]
    )
    assert [q.reward for q in quests] == [{}, {}, {}]
    for q in quests:
        assert format_reward(q.reward) == "-"


def test_format_create_time(monkeypatch):
    # エポック秒を表示タイムゾーン（既定 UTC）の ISO に変換する
    monkeypatch.setenv("HWGENIE_TZ", "UTC")
    out = format_create_time(1705763533)
    assert out.startswith("2024-01-20 15:12:13")
    # HWGENIE_TZ に従って変換される
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    assert format_create_time(1705763533).startswith("2024-01-21 00:12:13")
    monkeypatch.delenv("HWGENIE_TZ")
    assert format_create_time(0) == "-"


# --- run_quest_status ---


def test_run_quest_status_default_shows_only_uncompleted(capsys):
    client = _make_client()
    quests = run_quest_status(client, account_alias="Dave")
    out = capsys.readouterr().out

    # 未完了デイリーが名称付きで表示される
    assert "Fight 3 times in the Arena or Grand Arena" in out
    assert "10004" in out
    # 報酬受取可能（state=2）も未完了として表示される（🎁 マーク）
    assert "Earn 1750 Guild Activity points" in out
    assert "🎁" in out
    # 受領済み（state=3）はデフォルトで非表示
    assert "20010002" not in out
    # カテゴリ別表示
    assert "Daily Quests" in out
    assert "Guild Quests" in out
    # 戻り値は全件
    assert len(quests) == len(MOCK_QUESTS)


def test_run_quest_status_show_all_includes_state3(capsys):
    client = _make_client()
    run_quest_status(client, account_alias="Dave", show_all=True)
    out = capsys.readouterr().out
    assert "20010002" in out
    assert "claimable" in out


def test_run_quest_status_category_filter(capsys):
    client = _make_client()
    run_quest_status(client, account_alias="Dave", category="daily")
    out = capsys.readouterr().out
    assert "Daily Quests" in out
    assert "Guild Quests" not in out
    assert "20000010" not in out


def test_run_quest_status_raw(capsys):
    client = _make_client()
    run_quest_status(client, account_alias="Dave", raw=True)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert isinstance(payload, list)
    assert payload[0]["id"] == 10004


def test_run_quest_status_json(capsys):
    client = _make_client()
    quests = run_quest_status(client, account_alias="Alice", as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"] == "Alice"
    assert payload["total"] == 15
    ids = [q["id"] for q in payload["quests"]]
    assert 10004 in ids
    # state=3（受領済み）は既定で除外される
    assert 20010002 not in ids
    assert len(quests) == 15


def test_run_quest_status_json_failure_includes_error(capsys):
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.status = ResponseStatus.ERROR
    res.error_name = "InvalidSession"
    client.quest_get_all = MagicMock(return_value=res)
    quests = run_quest_status(client, account_alias="Alice", as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert quests == []
    assert payload["quests"] == []
    assert "error" in payload
    assert "Failed to fetch quests" in payload["error"]


def test_run_quest_status_json_empty_success_has_no_error_key(capsys):
    client = _make_client([])
    quests = run_quest_status(client, account_alias="Alice", as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert quests == []
    assert payload == {"account": "Alice", "total": 0, "quests": []}
    assert "error" not in payload


def test_run_quest_status_json_empty_category_has_no_error_key(capsys):
    client = _make_client([MOCK_QUESTS[0]])
    quests = run_quest_status(
        client, account_alias="Alice", category="event", as_json=True
    )
    payload = json.loads(capsys.readouterr().out)
    assert quests == []
    assert payload == {"account": "Alice", "total": 0, "quests": []}
    assert "error" not in payload


def test_run_quest_status_failure(capsys):
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.status = ResponseStatus.ERROR
    res.error_name = "InvalidSession"
    client.quest_get_all = MagicMock(return_value=res)
    quests = run_quest_status(client, account_alias="Dave")
    out = capsys.readouterr().out
    assert quests == []
    assert "Failed to fetch quests" in out


# --- ensure_* のエイリアス正規化（run_logs failed の回帰防止） ---


def test_ensure_defaults_resolve_casing_variant_alias():
    """小文字エイリアスでも ensure_quest_defaults / guild が成功し、
    正規（登録済み）エイリアスの行に保存されること。"""
    from hw_genie.commands.quests import (
        ensure_quest_defaults,
        ensure_quest_guild_defaults,
    )
    from hw_genie.core.session_manager import SessionManager

    SessionManager.repo.save_data(
        "Carol",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "c1", "name": "Carol"}},
    )

    defaults = ensure_quest_defaults("carol")
    assert defaults and all("enabled" in conf for conf in defaults.values())

    guild = ensure_quest_guild_defaults("Carol ")
    assert guild["enabled"] is False

    # 正規エイリアス Carol の行に保存され、別行は作られていないこと
    # （DB 保存時に JSON キーが文字列化されるため int 化して比較）
    data = SessionManager.repo.get_data("Carol")
    assert {int(k): v for k, v in data["quest_defaults"].items()} == defaults
    assert data["quest_guild_defaults"] == guild
    assert SessionManager.list_accounts() == ["Carol"]
