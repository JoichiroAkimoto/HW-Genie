"""multi daily/full のステータス一括保存のテスト。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hw_genie.core import repository as repo_module
from hw_genie.core.client import PlayerStatus
from hw_genie.core.repository import AccountData, SessionRepository
from hw_genie.core.session_manager import SessionManager
from hw_genie.main import _persist_multi_player_statuses
from hw_genie.runner import DailyRunResult

EXISTING_LAST_UPDATED = "2020-01-01T00:00:00+00:00"


def _status(name: str, gold: int, *, level: int = 130) -> PlayerStatus:
    return PlayerStatus(
        id=f"id-{name}",
        name=name,
        level=level,
        gold=gold,
        gems=99,
        energy=42,
        arena_rank=3,
        grand_rank=7,
    )


def _full_existing_data(alias: str) -> AccountData:
    return {
        "headers": {"x-auth-token": f"{alias.lower()}-token"},
        "player": {
            "id": f"id-{alias}",
            "name": alias,
            "level": 120,
            "gold": 10,
            "gems": 5,
            "energy": 20,
            "arena_rank": 4,
            "grand_rank": 6,
        },
        "status": "stale",
        "last_updated": EXISTING_LAST_UPDATED,
        "memo": f"memo-{alias}",
        "last_item_raid_mission_id": 100 + len(alias),
    }


def _seed_full(alias: str) -> AccountData:
    repo = SessionRepository()
    repo.update_config(alias, _full_existing_data(alias))
    return repo.get_data(alias)


def test_persist_multi_player_statuses_updates_status_without_touching_headers():
    repo = SessionRepository()
    alice_headers = {
        "x-auth-token": "alice-token",
        "content-type": "application/json",
        "x-auth-signature": "legacy-signature",
    }
    repo.update_config(
        "Alice",
        {
            "headers": alice_headers,
            "player": {
                "id": "id-Alice",
                "name": "Alice",
                "level": 120,
                "gold": 1,
            },
            "memo": "alice memo",
            "last_item_raid_mission_id": 123,
        },
    )
    repo.update_config(
        "Bob",
        {
            "player": {
                "id": "id-Bob",
                "name": "Bob",
                "level": 120,
                "gold": 2,
            },
            "memo": "bob memo",
            "last_item_raid_mission_id": 456,
        },
    )

    before = datetime.now(timezone.utc)
    _persist_multi_player_statuses(
        {
            "Alice": (DailyRunResult(status=_status("Alice", 12345)), None),
            "Bob": (DailyRunResult(status=_status("Bob", 67890)), None),
        }
    )
    after = datetime.now(timezone.utc)

    raw_alice = repo.get_data("Alice")
    alice = SessionManager.load("Alice")
    assert alice["player"]["gold"] == 12345
    assert alice["player"]["energy"] == 42
    assert alice["player"]["arena_rank"] == 3
    # 既存 headers（legacy 署名を含む）は物理行でも一切変化しない。
    assert raw_alice["headers"] == alice_headers
    # 読み取り境界では従来どおり署名だけが除外される。
    assert alice["headers"] == {
        "x-auth-token": "alice-token",
        "content-type": "application/json",
    }
    assert alice["memo"] == "alice memo"
    assert alice["last_item_raid_mission_id"] == 123

    raw_bob = repo.get_data("Bob")
    bob = SessionManager.load("Bob")
    assert bob["player"]["gold"] == 67890
    assert "headers" not in raw_bob
    assert "headers" not in bob
    assert bob["memo"] == "bob memo"
    assert bob["last_item_raid_mission_id"] == 456

    assert alice["status"] == "success"
    assert bob["status"] == "success"
    assert alice["last_updated"] == bob["last_updated"]
    saved_at = datetime.fromisoformat(alice["last_updated"])
    assert saved_at.tzinfo is not None
    assert "T" in alice["last_updated"]
    assert before <= saved_at <= after


def test_persist_multi_player_statuses_skips_invalid_and_failed_results():
    repo = SessionRepository()
    accounts = ("Alice", "Bob", "Carol")
    before = {alias: _seed_full(alias) for alias in accounts}

    def _valid(alias: str) -> DailyRunResult:
        return DailyRunResult(status=_status(alias, 999))

    cases = {
        "invalid": lambda alias: (
            DailyRunResult(status=_status(alias, 999, level=0)),
            None,
        ),
        "error tuple": lambda alias: (
            _valid(alias),
            RuntimeError("failed"),
        ),
        "status=None": lambda alias: (DailyRunResult(status=None), None),
        "result=None": lambda alias: (None, None),
        "InterruptedError": lambda alias: (
            _valid(alias),
            InterruptedError("interrupted"),
        ),
    }

    for case_name, make_result in cases.items():
        _persist_multi_player_statuses(
            {alias: make_result(alias) for alias in accounts}
        )
        for alias in accounts:
            after = repo.get_data(alias)
            assert after == before[alias], f"{case_name} changed {alias}"
            assert after["status"] == "stale", f"{case_name} updated status for {alias}"
            assert after["last_updated"] == EXISTING_LAST_UPDATED, (
                f"{case_name} updated last_updated for {alias}"
            )


def test_persist_multi_player_statuses_updates_only_valid_accounts_in_mixed_batch():
    repo = SessionRepository()
    accounts = ("Alice", "Bob", "Carol", "Dave")
    before = {alias: _seed_full(alias) for alias in accounts}

    _persist_multi_player_statuses(
        {
            "Alice": (DailyRunResult(status=_status("Alice", 12345)), None),
            "Bob": (
                DailyRunResult(status=_status("Bob", 222, level=0)),
                None,
            ),
            "Carol": (
                DailyRunResult(status=_status("Carol", 333)),
                RuntimeError("failed"),
            ),
            "Dave": (DailyRunResult(status=None), None),
        }
    )

    alice = repo.get_data("Alice")
    assert alice["player"]["gold"] == 12345
    assert alice["status"] == "success"
    saved_at = datetime.fromisoformat(alice["last_updated"])
    assert saved_at.tzinfo is not None
    for alias in ("Bob", "Carol", "Dave"):
        after = repo.get_data(alias)
        assert after == before[alias], f"changed {alias}"
        assert after["status"] == "stale"
        assert after["last_updated"] == EXISTING_LAST_UPDATED


def test_persist_multi_player_statuses_saves_all_valid_accounts_in_one_call(
    monkeypatch,
):
    repo = SessionRepository()
    accounts = ("Alice", "Bob", "Carol")
    for alias in accounts:
        repo.update_config(alias, _full_existing_data(alias))

    calls: list[tuple[dict[str, dict[str, object]], str]] = []
    original = SessionManager.update_player_statuses

    def spy(cls, statuses, updated_at):
        calls.append(({account: dict(data) for account, data in statuses.items()}, updated_at))
        return original(statuses, updated_at)

    monkeypatch.setattr(SessionManager, "update_player_statuses", classmethod(spy))

    results = {
        alias: (DailyRunResult(status=_status(alias, 1000 + index)), None)
        for index, alias in enumerate(accounts)
    }
    _persist_multi_player_statuses(results)

    assert len(calls) == 1
    statuses, updated_at = calls[0]
    assert set(statuses) == set(accounts)
    for index, alias in enumerate(accounts):
        assert statuses[alias] == _status(alias, 1000 + index).to_dict()
    parsed = datetime.fromisoformat(updated_at)
    assert parsed.tzinfo is not None
    assert "T" in updated_at
    for alias in accounts:
        after = repo.get_data(alias)
        assert after["last_updated"] == updated_at
        assert after["status"] == "success"


def test_repository_update_player_statuses_skips_commit_when_all_aliases_unknown(
    monkeypatch,
):
    repo = SessionRepository()
    _seed_full("Alice")
    before = repo.get_data("Alice")
    commits = {"n": 0}
    real_sm = repo_module.get_session_local()

    class CountingFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_commit = session.commit

            def commit():
                commits["n"] += 1
                return orig_commit()

            session.commit = commit
            return session

    monkeypatch.setattr(
        repo_module, "get_write_session_local", lambda: CountingFactory()
    )

    repo.update_player_statuses(
        {
            "Ghost": _status("Ghost", 111).to_dict(),
            "Unknown": _status("Unknown", 222).to_dict(),
        },
        updated_at="2026-01-01T00:00:00+00:00",
    )

    assert commits["n"] == 0
    assert repo.get_data("Alice") == before


def test_repository_update_player_statuses_rolls_back_all_on_mid_failure(monkeypatch):
    repo = SessionRepository()
    accounts = ("Alice", "Bob")
    before = {alias: _seed_full(alias) for alias in accounts}

    original_upsert = repo._upsert_config
    status_calls = {"n": 0}

    def flaky_upsert(db, account_id, key, value):
        if key == "status":
            status_calls["n"] += 1
            if status_calls["n"] == 2:
                raise RuntimeError("boom")
        return original_upsert(db, account_id, key, value)

    monkeypatch.setattr(repo, "_upsert_config", flaky_upsert)

    with pytest.raises(RuntimeError, match="boom"):
        repo.update_player_statuses(
            {
                "Alice": _status("Alice", 111).to_dict(),
                "Bob": _status("Bob", 222).to_dict(),
            },
            updated_at="2026-01-01T00:00:00+00:00",
        )

    assert status_calls["n"] == 2
    for alias in accounts:
        assert repo.get_data(alias) == before[alias]


@pytest.mark.parametrize(
    "transient_message",
    [
        "wal_insert_begin failed",
        (
            "sync engine operation failed: database sync engine error: "
            "network error: [Errno 61] Connection refused"
        ),
    ],
)
def test_repository_update_player_statuses_retries_transient_error(
    monkeypatch, mock_sleep, transient_message
):
    repo = SessionRepository()
    _seed_full("Alice")
    attempts = {"n": 0}
    real_sm = repo_module.get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_commit = session.commit

            def commit():
                if attempts["n"] == 0:
                    attempts["n"] += 1
                    raise ValueError(transient_message)
                return orig_commit()

            session.commit = commit
            return session

    monkeypatch.setattr(
        repo_module, "get_write_session_local", lambda: FlakyFactory()
    )

    repo.update_player_statuses(
        {"Alice": _status("Alice", 321).to_dict()},
        updated_at="2026-01-01T00:00:00+00:00",
    )

    assert attempts["n"] == 1
    assert mock_sleep.call_count == 1
    after = repo.get_data("Alice")
    assert after["player"]["gold"] == 321
    assert after["status"] == "success"
    assert after["last_updated"] == "2026-01-01T00:00:00+00:00"


def test_update_player_statuses_resolves_aliases_and_keeps_case_variants_separate():
    repo = SessionRepository()
    repo.update_config(
        "Alice",
        {"player": {"id": "id-Alice", "name": "Alice", "level": 120, "gold": 10}},
    )
    repo.update_config(
        "Carol",
        {"player": {"id": "id-Carol", "name": "Carol", "level": 120, "gold": 20}},
    )
    repo.update_config(
        "carol",
        {"player": {"id": "id-carol", "name": "carol", "level": 120, "gold": 30}},
    )
    assert SessionManager.list_accounts() == ["Alice", "Carol", "carol"]

    repo.update_player_statuses(
        {"alice": _status("Alice", 111).to_dict()},
        updated_at="2026-01-01T00:00:00+00:00",
    )
    assert repo.get_data("Alice")["player"]["gold"] == 111
    assert SessionManager.list_accounts() == ["Alice", "Carol", "carol"]

    repo.update_player_statuses(
        {"Alice ": _status("Alice", 222).to_dict()},
        updated_at="2026-01-01T00:00:01+00:00",
    )
    assert repo.get_data("Alice")["player"]["gold"] == 222
    assert SessionManager.list_accounts() == ["Alice", "Carol", "carol"]

    # 同一 alias を指す複数の表記を含むバッチでも 1 行へ解決される。
    repo.update_player_statuses(
        {
            "alice": _status("Alice", 333).to_dict(),
            "Alice ": _status("Alice", 444).to_dict(),
        },
        updated_at="2026-01-01T00:00:02+00:00",
    )
    assert repo.get_data("Alice")["player"]["gold"] == 444
    assert SessionManager.list_accounts() == ["Alice", "Carol", "carol"]

    repo.update_player_statuses(
        {
            "Carol": _status("Carol", 555).to_dict(),
            "carol": _status("carol", 666).to_dict(),
        },
        updated_at="2026-01-01T00:00:03+00:00",
    )
    assert repo.get_data("Alice")["player"]["gold"] == 444
    assert repo.get_data("Carol")["player"]["gold"] == 555
    assert repo.get_data("carol")["player"]["gold"] == 666
    assert SessionManager.list_accounts() == ["Alice", "Carol", "carol"]


def _ready_account(alias: str, *, gold: int = 10) -> None:
    SessionRepository().update_config(
        alias,
        {
            "headers": {"x-auth-token": f"{alias.lower()}-token"},
            "player": {
                "id": f"id-{alias}",
                "name": alias,
                "level": 120,
                "gold": gold,
            },
        },
    )


def _run_cmd_multi(monkeypatch, mode, results, *, record=None, extra=None):
    from hw_genie import main

    monkeypatch.setattr(
        "hw_genie.main.run_all_accounts",
        lambda routine, accounts=None, max_parallel=None, cooperative_wait=False: results,
    )
    monkeypatch.setattr("hw_genie.main.summarize", lambda items: 0)
    monkeypatch.setattr(
        "hw_genie.core.run_log.record_run_log",
        record or (lambda **kwargs: 1),
    )
    attrs = {
        "mode": mode,
        "accounts": list(results),
        "parallel": 1,
        "debug": False,
    }
    attrs.update(extra or {})
    main.cmd_multi(type("A", (), attrs)())


@pytest.mark.parametrize("mode", ["daily", "full"])
def test_cmd_multi_persists_player_statuses_for_daily_and_full(monkeypatch, mode):
    _ready_account("Alice", gold=10)
    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return 1

    results = {"Alice": (DailyRunResult(status=_status("Alice", 12345)), None)}
    _run_cmd_multi(monkeypatch, mode, results, record=fake_record)

    after = SessionRepository().get_data("Alice")
    assert after["player"]["gold"] == 12345
    assert after["status"] == "success"
    assert after["headers"] == {"x-auth-token": "alice-token"}
    assert records["status"] == "ok"
    assert records["exit_code"] == 0


@pytest.mark.parametrize(
    ("mode", "extra"),
    [
        ("quests", {"dry_run": False}),
        ("asgard-shop", {"gold_buffs": False}),
    ],
)
def test_cmd_multi_does_not_persist_player_statuses_outside_daily_and_full(
    monkeypatch, mode, extra
):
    _ready_account("Alice", gold=10)
    repo = SessionRepository()
    before = repo.get_data("Alice")
    monkeypatch.setattr(
        "hw_genie.runner.summarize_quests", lambda items, dry_run=False: 0
    )
    monkeypatch.setattr(
        "hw_genie.runner.summarize_asgard_shop", lambda items: 0
    )

    results = {"Alice": (DailyRunResult(status=_status("Alice", 999)), None)}
    _run_cmd_multi(monkeypatch, mode, results, extra=extra)

    assert repo.get_data("Alice") == before


def test_cmd_multi_daily_persists_only_successful_accounts(monkeypatch):
    repo = SessionRepository()
    before = {
        alias: _seed_full(alias) for alias in ("Alice", "Bob", "Carol")
    }

    results = {
        "Alice": (DailyRunResult(status=_status("Alice", 12345)), None),
        "Bob": (
            DailyRunResult(status=_status("Bob", 67890)),
            RuntimeError("routine failed"),
        ),
        "Carol": (
            DailyRunResult(status=_status("Carol", 11111)),
            InterruptedError("interrupted"),
        ),
    }
    _run_cmd_multi(monkeypatch, "daily", results)

    alice = repo.get_data("Alice")
    assert alice["player"]["gold"] == 12345
    assert alice["status"] == "success"
    assert alice["last_updated"] != EXISTING_LAST_UPDATED
    for alias in ("Bob", "Carol"):
        after = repo.get_data(alias)
        assert after == before[alias], f"changed {alias}"
        assert after["status"] == "stale"
        assert after["last_updated"] == EXISTING_LAST_UPDATED


def test_cmd_multi_persist_failure_is_best_effort(monkeypatch, capsys):
    _ready_account("Alice", gold=10)
    records = {}

    def fake_record(**kwargs):
        records.update(kwargs)
        return 1

    def fail(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(SessionManager, "update_player_statuses", classmethod(fail))

    results = {"Alice": (DailyRunResult(status=_status("Alice", 999)), None)}
    _run_cmd_multi(monkeypatch, "daily", results, record=fake_record)

    captured = capsys.readouterr()
    assert "Warning: failed to save player statuses: db unavailable" in captured.err
    assert SessionRepository().get_data("Alice")["player"]["gold"] == 10
    assert records["status"] == "ok"
    assert records["exit_code"] == 0


def test_persist_multi_player_statuses_is_best_effort(monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(SessionManager, "update_player_statuses", classmethod(fail))
    _persist_multi_player_statuses(
        {"Alice": (DailyRunResult(status=_status("Alice", 1)), None)}
    )
    captured = capsys.readouterr()
    assert "Warning: failed to save player statuses: db unavailable" in captured.err


def test_persist_multi_player_statuses_ignores_unknown_alias():
    SessionManager.save(
        "Alice",
        {"player": {"id": "id-Alice", "name": "Alice", "level": 130, "gold": 100}},
    )
    _persist_multi_player_statuses(
        {
            "Alice": (DailyRunResult(status=_status("Alice", 200)), None),
            "Ghost": (DailyRunResult(status=_status("Ghost", 300)), None),
        }
    )
    assert SessionManager.load("Alice")["player"]["gold"] == 200
    assert SessionManager.load("Ghost") == {}
