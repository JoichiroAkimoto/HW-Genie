"""Tests for ``init_db``'s schema-version tracking and light migrations.

The production DB path is replaced by an isolated temp-file DB via the
autouse ``setup_db`` fixture in ``conftest.py``.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url

from hw_genie.core import database as db_module


def _set_schema_meta_version(engine, value) -> None:
    """Force a version (including an older one) into ``schema_meta``."""
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO schema_meta(key, value) VALUES('version', :v) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            {"v": str(value)},
        )


def _stored_schema_version(engine) -> int | None:
    """Read the stored version through the production read path."""
    from hw_genie.core.database import _read_schema_version

    return _read_schema_version(engine)


_CREATED_ENGINES: list[object] = []


@pytest.fixture(autouse=True)
def _dispose_created_engines():
    """Dispose every engine created through the helpers after each test."""
    yield
    while _CREATED_ENGINES:
        _CREATED_ENGINES.pop().dispose()


def _track(engine):
    """Register ``engine`` for deterministic disposal by the autouse fixture."""
    _CREATED_ENGINES.append(engine)
    return engine


def _make_versioned_engine(tmp_path, name: str, version: int):
    """Build an isolated local engine carrying ``version`` in ``schema_meta``."""
    eng = _track(create_engine(f"sqlite:///{tmp_path / name}"))
    db_module.schema_meta.create(eng)
    _set_schema_meta_version(eng, version)
    return eng


def _make_syncable_engine(tmp_path, name: str, sync):
    """Build a real SQLAlchemy engine whose DBAPI connection exposes push/pull.

    ``sync`` is a zero-arg callable run by each explicit replica sync step
    (push then pull). The engine starts with an empty pool so tests exercise a
    fresh connection.
    """
    db_path = tmp_path / name

    class SyncableConnection(sqlite3.Connection):
        def push(self) -> None:
            sync()

        def pull(self) -> None:
            sync()

    return _track(
        create_engine(
            f"sqlite:///{db_path}",
            creator=lambda: sqlite3.connect(
                str(db_path), factory=SyncableConnection
            ),
        )
    )


def _spy_migrations(monkeypatch):
    engines: list[object] = []
    monkeypatch.setattr(
        db_module, "_apply_light_migrations", lambda engine: engines.append(engine)
    )
    return engines


def _spy_version_writes(monkeypatch):
    calls: list[tuple[object, int]] = []
    monkeypatch.setattr(
        db_module,
        "_write_schema_version",
        lambda engine, version: calls.append((engine, version)) or True,
    )
    return calls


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


def test_light_migration_adds_web_gift_reward_is_title_fallback(tmp_path):
    """既存 web_gift（フラグ列なし）に reward_is_title_fallback が追加される。"""
    from hw_genie.core.database import _apply_light_migrations

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'legacy_web_gift.db'}"))
    db_module.schema_meta.create(eng)
    _set_schema_meta_version(eng, 2)
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE web_gift ("
            "platform VARCHAR(16) NOT NULL, "
            "gift_id VARCHAR(128) NOT NULL, "
            "url VARCHAR(1024) NOT NULL, "
            "source VARCHAR(128) NOT NULL, "
            "primary_source VARCHAR(64) NOT NULL, "
            "created_at DATETIME, "
            "expires_at DATETIME NOT NULL, "
            "reward_json JSON NOT NULL, "
            "seen_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, "
            "PRIMARY KEY (platform, gift_id)"
            ")"
        )
        conn.exec_driver_sql(
            "INSERT INTO web_gift ("
            "platform, gift_id, url, source, primary_source, created_at, "
            "expires_at, reward_json, seen_at, updated_at"
            ") VALUES ("
            "'web', 'G1', 'https://www.hero-wars.com/?gift_id=G1', "
            "'community', 'community', NULL, '2027-01-01 00:00:00', "
            "'[]', '2026-12-31 00:00:00', '2026-12-31 00:00:00'"
            ")"
        )

    _apply_light_migrations(eng)
    _apply_light_migrations(eng)  # 冪等

    with eng.connect() as conn:
        columns = {
            row[1]: row
            for row in conn.exec_driver_sql("PRAGMA table_info(web_gift)")
        }
        for column_name in ("reward_is_title_fallback", "expires_explicit"):
            assert column_name in columns
            column = columns[column_name]
            assert column[2].upper() == "BOOLEAN"
            assert column[3] == 1
            assert str(column[4]) == "0"
        assert "explicit_source" in columns
        explicit_source = columns["explicit_source"]
        assert explicit_source[2].upper() == "VARCHAR(64)"
        assert explicit_source[3] == 0
        rows = conn.exec_driver_sql(
            "SELECT reward_is_title_fallback, expires_explicit, explicit_source "
            "FROM web_gift WHERE gift_id='G1'"
        ).all()
        index_names = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(web_gift)")
        }
    assert rows == [(0, 0, None)]
    assert {
        "ix_web_gift_expires_at",
        "ix_web_gift_seen_at",
    } <= index_names


def test_light_migration_adds_web_gift_claim_index():
    """web_gift_claim の claimed_at 索引がモデルどおり後付けされる。"""
    from sqlalchemy import text

    from hw_genie.core.database import _apply_light_migrations, get_engine

    eng = get_engine()
    with eng.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_web_gift_claim_claimed_at"))
        conn.execute(text("DROP INDEX IF EXISTS ix_web_gift_expires_at"))
        conn.execute(text("DROP INDEX IF EXISTS ix_web_gift_seen_at"))

    _apply_light_migrations(eng)
    _apply_light_migrations(eng)  # 冪等

    with eng.connect() as conn:
        web_gift_indexes = {
            row[1] for row in conn.execute(text("PRAGMA index_list(web_gift)"))
        }
        claim_indexes = {
            row[1]
            for row in conn.execute(text("PRAGMA index_list(web_gift_claim)"))
        }
    assert {
        "ix_web_gift_expires_at",
        "ix_web_gift_seen_at",
    } <= web_gift_indexes
    assert "ix_web_gift_claim_claimed_at" in claim_indexes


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
    """``schema_meta`` のバージョンが ``SCHEMA_VERSION`` なら DDL を発行しない。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    _set_schema_meta_version(eng, SCHEMA_VERSION)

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
    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_init_db_migrates_stale_schema_and_writes_version(monkeypatch):
    """バージョンが古ければ migration を実行し、成功後にバージョンを書く。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    _set_schema_meta_version(eng, SCHEMA_VERSION - 1)

    calls: list[object] = []
    monkeypatch.setattr(
        db_module, "_apply_light_migrations", lambda engine: calls.append(engine)
    )

    init_db()

    assert calls == [eng]
    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_init_db_creates_missing_db_directory(monkeypatch, tmp_path):
    """新規端末（DB も親ディレクトリも無い）でも init_db が成功する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    db_path = tmp_path / "fresh" / "nested" / "hw_genie.db"
    assert not db_path.parent.exists()
    fresh_engine = _track(create_engine(f"sqlite:///{db_path}"))
    monkeypatch.setattr(db_module, "get_engine", lambda: fresh_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: fresh_engine)

    init_db()

    assert db_path.parent.is_dir()
    assert db_path.exists()
    assert _stored_schema_version(fresh_engine) == SCHEMA_VERSION


def test_init_db_fast_path_skips_authoritative_read_and_sync(
    monkeypatch, tmp_path
):
    """ローカル一致の高速パスでは権威値の読み取りも replica sync もしない。

    レプリカのローカル値が一致していれば、primary が新しい版に上がっていても
    検出されない（接続時 pull で新スキーマを引き込む窓がある）。ローカル
    ファイルを持たない engine の読み取り値が既知の場合は高速パスで確認する
    （``test_init_db_detects_newer_remote_write_version``）。
    """
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    eng = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION)
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)

    authoritative_calls: list[object] = []
    sync_calls: list[object] = []
    monkeypatch.setattr(
        db_module,
        "_read_schema_version_via_engine",
        lambda engine: authoritative_calls.append(engine) or SCHEMA_VERSION,
    )
    monkeypatch.setattr(
        db_module,
        "_sync_replica_for_version_check",
        lambda engine: sync_calls.append(engine),
    )
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    init_db()

    assert authoritative_calls == []
    assert sync_calls == []
    assert migrations == []
    assert writes == []


def test_init_db_detects_newer_remote_write_version(monkeypatch, tmp_path):
    """リモート write engine が新しい版なら実エンジン読みで検出して停止する。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION + 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    real_local_path = db_module._local_db_file_path
    monkeypatch.setattr(
        db_module,
        "_local_db_file_path",
        lambda engine: None if engine is write_engine else real_local_path(engine),
    )
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="newer than this client"):
        init_db()

    assert migrations == []


def test_read_schema_version_uses_local_snapshot_over_engine(
    monkeypatch, tmp_path
):
    """ローカルだけ旧値・エンジンは新しい状況で、ローカル値を返す。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine

    eng = get_engine()
    _set_schema_meta_version(eng, SCHEMA_VERSION)
    _make_versioned_engine(tmp_path, "local.db", SCHEMA_VERSION - 1)
    monkeypatch.setattr(
        db_module,
        "_local_db_file_path",
        lambda engine: str(tmp_path / "local.db"),
    )

    assert db_module._read_schema_version(eng) == SCHEMA_VERSION - 1
    # エンジン経由（保存値）は新しいまま。
    assert (
        db_module._read_schema_version_via_engine(eng) == SCHEMA_VERSION
    )


def test_init_db_repairs_null_schema_version(monkeypatch):
    """``value`` が NULL の行でも init_db が現在の版へ修復する。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    with eng.begin() as conn:
        # A legacy table can have a nullable ``value`` column even though the
        # model now declares NOT NULL.
        conn.exec_driver_sql("DROP TABLE schema_meta")
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key VARCHAR PRIMARY KEY, value VARCHAR)"
        )
        conn.exec_driver_sql(
            "INSERT INTO schema_meta(key, value) VALUES('version', NULL)"
        )

    assert _stored_schema_version(eng) == 0

    migrations = _spy_migrations(monkeypatch)
    init_db()

    assert migrations == [eng]
    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_init_db_stops_when_migration_reread_is_newer(
    monkeypatch, tmp_path
):
    """migration 直前の再読が新しすぎるなら、他端末が先に更新しているので停止する。

    TOCTOU: 初回読みの後に別端末が新しい版へ上げた場合、旧 DDL を実行しては
    ならない。再読値が ``> SCHEMA_VERSION`` なら migration を0件で停止する。
    """
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)

    reads: dict[object, int] = {}

    def fake_read(engine):
        reads[engine] = reads.get(engine, 0) + 1
        if engine is read_engine and reads[engine] > 1:
            # migration ループの再読でだけ、他端末が先に上げた新値を返す。
            return SCHEMA_VERSION + 1
        return SCHEMA_VERSION - 1

    monkeypatch.setattr(db_module, "_read_schema_version", fake_read)
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(SchemaVersionError, match="newer than this client"):
        init_db()

    assert migrations == []
    assert writes == []
    assert reads[read_engine] == 2


def test_init_db_raises_when_local_schema_is_newer(monkeypatch, tmp_path):
    """ローカル版が新しすぎる場合も migration 前に起動を止める。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    read_engine = _make_versioned_engine(
        tmp_path, "read.db", SCHEMA_VERSION + 1
    )
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(SchemaVersionError, match="newer than this client"):
        init_db()

    assert migrations == []
    assert writes == []
    assert _stored_schema_version(read_engine) == SCHEMA_VERSION + 1


def test_init_db_reads_each_engine_once(monkeypatch, tmp_path):
    """通常経路では各 engine の版読みは1回で、権威値の再読をしない。

    migration ループの再読だけが TOCTOU 用に残る。
    """
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)

    calls: list[object] = []
    authority_calls: list[object] = []
    real_read = db_module._read_schema_version

    def _read(engine):
        calls.append(engine)
        return real_read(engine)

    monkeypatch.setattr(db_module, "_read_schema_version", _read)
    monkeypatch.setattr(
        db_module,
        "_read_schema_version_via_engine",
        lambda engine: authority_calls.append(engine),
    )
    migrations = _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)

    init_db()

    # 初回に read/write を1回ずつ、migration ループで read を TOCTOU 用に1回。
    assert calls == [read_engine, write_engine, read_engine]
    assert authority_calls == []
    assert migrations == [read_engine]


def test_init_db_migrates_stale_local_even_when_authoritative_matches(
    monkeypatch, tmp_path
):
    """権威値が一致してもローカルが古い engine は migration する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    init_db()

    # read replica は古いので migration、write は一致しているのでスキップ。
    # 権威値が既に一致しているためバージョン書き込みもしない。
    assert migrations == [read_engine]
    assert writes == []


def test_init_db_migrates_when_authoritative_is_older(monkeypatch, tmp_path):
    """権威値が古ければ migration を実行し、schema_meta を更新する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(
        tmp_path, "read.db", SCHEMA_VERSION - 2
    )
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)

    applied: list[object] = []
    original = db_module._apply_light_migrations

    def spy(engine):
        applied.append(engine)
        original(engine)

    monkeypatch.setattr(db_module, "_apply_light_migrations", spy)

    init_db()

    assert applied == [read_engine, write_engine]
    assert _stored_schema_version(write_engine) == SCHEMA_VERSION


def test_init_db_migrates_when_local_version_is_unreadable(
    monkeypatch, tmp_path
):
    """ローカルファイル engine の版が読めない（None）なら安全側で migration する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    real_read = db_module._read_schema_version
    monkeypatch.setattr(
        db_module,
        "_read_schema_version",
        lambda engine: None if engine is write_engine else real_read(engine),
    )
    monkeypatch.setattr(
        db_module, "_read_schema_version_via_engine", lambda engine: None
    )
    migrations = _spy_migrations(monkeypatch)

    init_db()

    assert migrations == [read_engine, write_engine]
    assert real_read(write_engine) == SCHEMA_VERSION


def test_init_db_rechecks_local_after_unreadable_authoritative(
    monkeypatch, tmp_path
):
    """権威値が読めないとき、migration 前にローカル値を再読して新しすぎを検出する。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    read_engine, _write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION - 1,
    )
    monkeypatch.setattr(
        db_module, "_read_schema_version_via_engine", lambda engine: None
    )

    reads: list[str] = []
    read_calls = {"n": 0}

    def fake_read(engine):
        if engine is not read_engine:
            return None
        reads.append("read")
        read_calls["n"] += 1
        # 権威値が不明になった後のローカル再読でだけ新しすぎる値を返す。
        if read_calls["n"] > 1:
            return SCHEMA_VERSION + 1
        return SCHEMA_VERSION - 1

    monkeypatch.setattr(db_module, "_read_schema_version", fake_read)
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(SchemaVersionError, match="newer than this client"):
        init_db()

    assert migrations == []
    assert writes == []
    # 権威値が不明になった後のローカル再読で停止している。
    assert read_calls["n"] >= 2
    assert reads[-1] == "read"


def test_init_db_writes_version_to_write_engine(monkeypatch, tmp_path):
    """read と write が別 engine ならバージョンは write engine に書く。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    init_db()

    assert writes == [(write_engine, SCHEMA_VERSION)]


def test_init_db_keeps_newer_schema_version_without_migrating(monkeypatch):
    """保存値がこのクライアントより新しければ何も書かずに起動を止める。"""
    from hw_genie.core.database import (
        SCHEMA_VERSION,
        SchemaVersionError,
        get_engine,
        init_db,
    )

    eng = get_engine()
    newer = SCHEMA_VERSION + 1
    _set_schema_meta_version(eng, newer)

    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)
    monkeypatch.setattr(
        db_module.Base.metadata,
        "create_all",
        lambda *args, **kwargs: migrations.append("create_all"),
    )

    with pytest.raises(SchemaVersionError, match="newer than this client"):
        init_db()

    assert migrations == []
    assert writes == []
    assert _stored_schema_version(eng) == newer


@pytest.mark.parametrize("drop_table", [False, True])
def test_init_db_migrates_when_version_row_or_table_missing(
    monkeypatch, drop_table
):
    """``schema_meta`` の行が無い／テーブルが無い場合も migration を実行する。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    with eng.begin() as conn:
        if drop_table:
            conn.exec_driver_sql("DROP TABLE schema_meta")
        else:
            conn.exec_driver_sql("DELETE FROM schema_meta")

    calls: list[object] = []
    monkeypatch.setattr(
        db_module, "_apply_light_migrations", lambda engine: calls.append(engine)
    )

    init_db()

    assert calls == [eng]
    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_init_db_raises_when_schema_meta_has_no_value_column(monkeypatch, tmp_path):
    """``schema_meta`` に ``value`` 列が無い異常形は毎起動 migration にせず停止する。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'broken.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key VARCHAR PRIMARY KEY)"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="no 'value' column") as excinfo:
        init_db()

    assert migrations == []
    assert str(tmp_path / "broken.db") in str(excinfo.value)


def test_init_db_raises_when_schema_meta_has_no_key_column(monkeypatch, tmp_path):
    """``schema_meta`` に ``key`` 列が無い異常形も fail closed にする。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'broken.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (value VARCHAR)"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="no 'key' column") as excinfo:
        init_db()

    assert migrations == []
    assert str(tmp_path / "broken.db") in str(excinfo.value)


def test_init_db_raises_when_schema_meta_key_is_not_primary_key(
    monkeypatch, tmp_path
):
    """``key`` が PK でない形は ``ON CONFLICT(key)`` が失敗するため停止する。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'nopk.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key VARCHAR NOT NULL, value VARCHAR)"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="PRIMARY KEY") as excinfo:
        init_db()

    assert migrations == []
    assert str(tmp_path / "nopk.db") in str(excinfo.value)


def test_init_db_accepts_integer_value_column(monkeypatch, tmp_path):
    """``value`` は INTEGER でも ``CAST`` で読めるため許容する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'intval.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key VARCHAR PRIMARY KEY, value INTEGER)"
        )
        conn.exec_driver_sql(
            "INSERT INTO schema_meta(key, value) VALUES('version', :v)",
            {"v": SCHEMA_VERSION},
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    assert _stored_schema_version(eng) == SCHEMA_VERSION

    migrations = _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)
    init_db()

    assert migrations == []


def test_is_memory_engine_checks_database_component():
    """``:memory:`` を含むファイルパスを in-memory と誤判定しない。"""
    memory = SimpleNamespace(url=make_url("sqlite:///:memory:"))
    file_path = SimpleNamespace(
        url=make_url("sqlite:////tmp/:memory:/hw_genie.db")
    )
    empty_database = SimpleNamespace(url=make_url("sqlite://"))
    shared_memory = SimpleNamespace(
        url=make_url(
            "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true"
        )
    )

    assert db_module._is_memory_engine(memory) is True
    assert db_module._is_memory_engine(file_path) is False
    assert db_module._is_memory_engine(empty_database) is True
    assert db_module._is_memory_engine(shared_memory) is True


def test_read_schema_version_casts_numeric_prefix(monkeypatch):
    """``"2abc"`` のような値も UPSERT と同じ数値解釈で読む（恒久 migration を防ぐ）。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine, init_db

    eng = get_engine()
    _set_schema_meta_version(eng, f"{SCHEMA_VERSION}abc")

    assert _stored_schema_version(eng) == SCHEMA_VERSION

    migrations = _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)
    init_db()

    assert migrations == []


def test_local_db_file_path_none_for_remote():
    """remote (host 持ち) engine はローカルファイル経由で読まない。"""
    class RemoteEngine:
        url = make_url("sqlite+libsql://db.turso.io/my-db")

    assert db_module._local_db_file_path(RemoteEngine()) is None


def test_read_schema_version_reads_through_engine_for_remote(monkeypatch):
    """``_local_db_file_path`` が None なら engine 経由で読む。"""
    from hw_genie.core.database import SCHEMA_VERSION, get_engine

    eng = get_engine()
    _set_schema_meta_version(eng, SCHEMA_VERSION)
    monkeypatch.setattr(db_module, "_local_db_file_path", lambda engine: None)

    assert db_module._read_schema_version(eng) == SCHEMA_VERSION


def test_is_missing_schema_meta_does_not_hide_no_such_column():
    """``no such column`` は未作成扱いにしない（別の警告経路へ回す）。"""
    from hw_genie.core.database import _is_missing_schema_meta

    assert _is_missing_schema_meta(Exception("no such table: schema_meta"))
    assert not _is_missing_schema_meta(Exception("no such column: value"))


def test_is_missing_schema_meta_accepts_qualified_table_name():
    """``main.schema_meta`` のような修飾名でも未作成と判定する。"""
    from hw_genie.core.database import _is_missing_schema_meta

    assert _is_missing_schema_meta(Exception("no such table: main.schema_meta"))
    assert not _is_missing_schema_meta(Exception("no such table: accounts"))


def test_is_missing_schema_meta_does_not_match_lookalike_table():
    """``schema_meta_old`` のような別テーブルを未作成扱いにしない。"""
    from hw_genie.core.database import _is_missing_schema_meta

    assert not _is_missing_schema_meta(
        Exception("no such table: schema_meta_old")
    )


def test_read_schema_version_treats_non_numeric_value_as_zero(caplog):
    """数値接頭辞の無い保存値は CAST で 0 になり、migration 対象になる。"""
    from hw_genie.core.database import get_engine

    eng = get_engine()
    _set_schema_meta_version(eng, "not-a-number")

    with caplog.at_level(logging.WARNING):
        assert _stored_schema_version(eng) == 0

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_read_schema_version_missing_table_logs_debug_only(caplog):
    """``schema_meta`` 未作成は正常系なので warning を出さない。"""
    from hw_genie.core.database import get_engine

    eng = get_engine()
    with eng.begin() as conn:
        conn.exec_driver_sql("DROP TABLE schema_meta")

    with caplog.at_level(logging.WARNING):
        assert _stored_schema_version(eng) == 0

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_read_schema_version_returns_none_when_read_fails(monkeypatch):
    """判別できない読み取り失敗は ``None``（不明）を返す。"""
    def boom(fn, **kwargs):
        raise RuntimeError("read failed")

    monkeypatch.setattr(db_module, "retry_on_wal_contention", boom)

    assert db_module._read_schema_version(db_module.get_engine()) is None


def test_write_schema_version_retries_wal_contention(monkeypatch):
    """バージョン書き込みが1回 ``wal_insert_begin failed`` でも再試行で成功する。"""
    from sqlalchemy.exc import OperationalError

    eng = db_module.get_engine()
    original_begin = eng.begin
    attempts: list[int] = []

    def flaky_begin():
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError(
                "BEGIN", {}, Exception("wal_insert_begin failed")
            )
        return original_begin()

    monkeypatch.setattr(eng, "begin", flaky_begin)
    # バックオフ待機はテストでは不要。stdlib の time.sleep だけを差し替える。
    monkeypatch.setattr(db_module.time, "sleep", lambda *_: None)

    db_module._write_schema_version(eng, db_module.SCHEMA_VERSION)

    assert len(attempts) > 1
    assert _stored_schema_version(eng) == db_module.SCHEMA_VERSION


def test_write_schema_version_does_not_roll_back():
    """古いクライアントからの書き込みで保存値を巻き戻さない。"""
    from hw_genie.core.database import SCHEMA_VERSION

    eng = db_module.get_engine()
    _set_schema_meta_version(eng, SCHEMA_VERSION)

    db_module._write_schema_version(eng, SCHEMA_VERSION - 1)

    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_light_migration_retries_wal_contention(monkeypatch):
    """1回目だけ ``wal_insert_begin failed`` でも再試行して成功する。"""
    from sqlalchemy.exc import OperationalError

    eng = db_module.get_engine()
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
    # バックオフ待機はテストでは不要。stdlib の time.sleep だけを差し替える。
    monkeypatch.setattr(db_module.time, "sleep", lambda *_: None)

    db_module._apply_light_migrations(eng)

    assert len(attempts) > 1
    with eng.connect() as conn:
        indexes = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list(battle_records)")
        }
    assert "ix_battle_records_type_defender_lineup" in indexes


class _FakeDBAPIConnection:
    """Minimal DBAPI connection exposing optional ``push()`` / ``pull()``."""

    def __init__(self, push=None, pull=None):
        if push is not None:
            self.push = push
        if pull is not None:
            self.pull = pull


class _FakeSQLAlchemyConnection:
    def __init__(self, raw):
        self.connection = SimpleNamespace(dbapi_connection=raw)
        self.statements: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def exec_driver_sql(self, statement):
        self.statements.append(statement)
        return None


def _replica_url():
    return make_url("sqlite+turso_sync:////tmp/replica.db")


class _FakeEngine:
    def __init__(self, raw=None, pull=None, *, url=None):
        self.url = url or _replica_url()
        self.dbapi_connection = _FakeSQLAlchemyConnection(
            _FakeDBAPIConnection(raw, pull)
        )
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1
        return self.dbapi_connection


def test_sync_engine_once_calls_sync_even_with_empty_pool(monkeypatch):
    """非空レプリカでは接続時 pull に委ねず明示 push→pull を1回実行する。"""
    monkeypatch.setattr(db_module, "_empty_local_db_file", lambda path: False)
    calls: list[str] = []
    eng = _FakeEngine(
        lambda: calls.append("push"), lambda: calls.append("pull")
    )

    assert db_module.sync_engine_once(eng) is True
    assert calls == ["push", "pull"]
    assert eng.connect_calls == 1


def test_sync_engine_once_empty_replica_bootstraps_with_pull_before_push(monkeypatch):
    """空/未作成のレプリカでは bootstrap pull を push より先に実行する。"""
    monkeypatch.setattr(db_module, "_empty_local_db_file", lambda path: True)
    calls: list[str] = []
    eng = _FakeEngine(
        lambda: calls.append("push"), lambda: calls.append("pull")
    )

    assert db_module.sync_engine_once(eng) is True
    assert calls == ["pull", "push"]


def test_sync_engine_once_returns_false_when_sync_fails(caplog):
    """sync 失敗は False（成功扱いにしない）で warning を出す。"""
    def boom():
        raise RuntimeError("network error")

    eng = _FakeEngine(boom, boom)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        assert db_module.sync_engine_once(eng) is False

    assert "Failed to sync a local replica" in caplog.text


def test_sync_engine_once_returns_false_without_sync_method(monkeypatch, caplog):
    """``push``/``pull`` を持たない接続は同期不能として False を返す。"""
    monkeypatch.setattr(db_module, "_empty_local_db_file", lambda path: False)
    eng = _FakeEngine(None)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        assert db_module.sync_engine_once(eng) is False

    assert "does not expose push" in caplog.text


def test_sync_engine_once_real_engine_empty_pool(monkeypatch, tmp_path):
    """実 Engine（空プール）でも TURSO_SYNC_ON_CONNECT=false で明示同期が走る。"""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    syncs: list[int] = []
    engine = _make_syncable_engine(
        tmp_path, "replica.db", lambda: syncs.append(1)
    )
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)

    assert db_module.sync_engine_once(engine) is True
    assert syncs == [1, 1]


def test_sync_engine_once_suspends_on_connect_sync(monkeypatch, tmp_path):
    """明示同期の間だけ自動同期を抑止し、環境変数は変更しない。"""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    observed: list[bool] = []

    def sync() -> None:
        observed.append(db_module._sync_on_connect_enabled())

    engine = _make_syncable_engine(tmp_path, "replica.db", sync)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)

    assert db_module.sync_engine_once(engine) is True
    assert observed == [False, False]
    assert os.environ.get("TURSO_SYNC_ON_CONNECT") == "true"
    assert db_module._sync_on_connect_enabled() is True


def test_sync_engine_once_non_replica_returns_without_connecting():
    """非レプリカは接続を開かず False を返す。"""
    eng = _FakeEngine(url=make_url("sqlite:////tmp/plain.db"))

    assert db_module.sync_engine_once(eng) is False
    assert eng.connect_calls == 0
    assert eng.dbapi_connection.statements == []


def test_sync_replica_for_version_check_skips_non_replica():
    class PlainEngine:
        url = make_url("sqlite:////tmp/plain.db")

    assert db_module._sync_replica_for_version_check(PlainEngine()) is False


def test_sync_replica_for_version_check_disabled_skips_sync(monkeypatch):
    """``TURSO_SYNC_ON_CONNECT=false`` では明示 sync も行わない。"""
    class ReplicaEngine:
        url = _replica_url()

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    calls: list[object] = []
    monkeypatch.setattr(
        db_module,
        "sync_engine_once",
        lambda engine: calls.append(engine),
    )

    assert db_module._sync_replica_for_version_check(ReplicaEngine()) is False
    assert calls == []


def test_sync_replica_for_version_check_warns_on_failure(monkeypatch, caplog):
    """sync 失敗は False を返し、共有スキーマを検証できない旨を warning で出す。"""
    class ReplicaEngine:
        url = _replica_url()

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    monkeypatch.setattr(db_module, "sync_engine_once", lambda engine: False)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        assert db_module._sync_replica_for_version_check(ReplicaEngine()) is False

    assert "cannot be verified" in caplog.text


def test_init_db_continues_when_schema_version_write_fails(
    monkeypatch, tmp_path, caplog
):
    """読み取り専用 engine ではバージョンを書けないが起動は継続する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    eng = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    monkeypatch.setattr(
        db_module.Base.metadata, "create_all", lambda *args, **kwargs: None
    )
    _spy_migrations(monkeypatch)

    def deny_begin():
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(eng, "begin", deny_begin)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        init_db()

    assert "Failed to persist schema version" in caplog.text


def test_init_db_retries_migrations_when_authoritative_write_fails(
    monkeypatch, tmp_path, caplog
):
    """権威書込が失敗したら版を残さず、次回も migration する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module, "_write_schema_version", lambda engine, version: False
    )
    first_migrations = _spy_migrations(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        init_db()

    assert first_migrations == [read_engine, write_engine]
    assert "Failed to persist the authoritative schema version" in caplog.text
    assert _stored_schema_version(write_engine) == SCHEMA_VERSION - 1

    # 権威値は古いままなので、次回も migration する。
    second_migrations = _spy_migrations(monkeypatch)
    init_db()

    assert second_migrations == [read_engine, write_engine]


def test_init_db_warns_when_post_write_sync_fails(
    monkeypatch, tmp_path, caplog
):
    """post-write sync の失敗は warning を出して起動を継続する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(tmp_path, "write.db", SCHEMA_VERSION)
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is read_engine
    )

    monkeypatch.setattr(
        db_module, "sync_engine_once", lambda engine: False
    )
    _spy_migrations(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        init_db()

    assert "Failed to sync a local replica" in caplog.text


def test_init_db_warns_when_replica_still_stale_after_sync(
    monkeypatch, tmp_path, caplog
):
    """sync 後もローカル値が古い場合は warning を出す。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(tmp_path, "write.db", SCHEMA_VERSION)
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is read_engine
    )
    monkeypatch.setattr(
        db_module, "sync_engine_once", lambda engine: True
    )
    # sync が版を更新しない状況を作り、古いままのケースを検証する。
    _spy_migrations(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        init_db()

    assert "still reports schema version" in caplog.text


def test_init_db_no_sync_skips_post_sync(monkeypatch, tmp_path):
    """``--no-sync`` 相当（TURSO_SYNC_ON_CONNECT=false）では post-sync しない。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is read_engine
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    syncs: list[object] = []
    monkeypatch.setattr(
        db_module,
        "sync_engine_once",
        lambda engine: syncs.append(engine) or True,
    )
    _spy_migrations(monkeypatch)

    init_db()

    assert syncs == []


def test_init_db_does_not_write_version_when_migration_fails(
    monkeypatch, tmp_path
):
    """migration が例外で失敗したらバージョンを書かない。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    eng = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    monkeypatch.setattr(
        db_module.Base.metadata, "create_all", lambda *args, **kwargs: None
    )

    def boom(engine):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(db_module, "_apply_light_migrations", boom)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(RuntimeError, match="migration failed"):
        init_db()

    assert writes == []


def test_init_db_syncs_version_engine_before_authoritative_read(
    monkeypatch, tmp_path
):
    """pre-read sync は version_engine だけを対象に、権威読みより前に行う。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is write_engine
    )

    events: list[tuple[str, object]] = []
    monkeypatch.setattr(
        db_module,
        "_sync_replica_for_version_check",
        lambda engine: events.append(("sync", engine)) or True,
    )
    authority_calls: list[object] = []
    monkeypatch.setattr(
        db_module,
        "_read_schema_version_via_engine",
        lambda engine: authority_calls.append(engine),
    )
    _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)

    init_db()

    assert events == [("sync", write_engine)]
    assert authority_calls == []


def test_main_reports_schema_version_error_and_exits(
    monkeypatch, capsys
):
    """``SchemaVersionError`` は main でメッセージを出して exit code 1 にする。"""
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import SchemaVersionError

    message = (
        "Database schema version 3 in /tmp/hw_genie.db is newer than this "
        "client's 2; upgrade HW-Genie."
    )

    def boom(*, enforce_version=True):
        raise SchemaVersionError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    # main() のログ設定・トークンマスクは他のテストの logging 状態を変えるため
    # no-op にして、例外ハンドラだけを検証する。
    monkeypatch.setattr(main_module, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert "/tmp/hw_genie.db" in captured.err
    assert "Upgrade HW-Genie" in captured.err


def _set_replica_env_for_guidance(monkeypatch):
    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "token")


def test_main_reports_corrupt_replica_error_and_exits(
    monkeypatch, capsys
):
    """``ReplicaRecoveryError`` は main で復旧手順を出して exit code 1 にする。"""
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import CorruptReplicaError

    _set_replica_env_for_guidance(monkeypatch)
    message = (
        "local Turso Sync replica appears corrupt "
        "(database disk image is malformed)."
    )

    def boom(*, enforce_version=True):
        raise CorruptReplicaError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert "hw-genie sync --rebuild" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "Unexpected Error" not in captured.err


def test_main_reports_stale_replica_error_and_exits(monkeypatch, capsys):
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import StaleReplicaError

    _set_replica_env_for_guidance(monkeypatch)
    message = (
        "local Turso Sync replica is stale: its WAL cannot be checkpointed."
    )

    def boom(*, enforce_version=True):
        raise StaleReplicaError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert "hw-genie sync --rebuild" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "Unexpected Error" not in captured.err


def test_main_replica_error_does_not_duplicate_guidance(
    monkeypatch, capsys
):
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import CorruptReplicaError

    _set_replica_env_for_guidance(monkeypatch)
    message = (
        "local Turso Sync replica appears corrupt "
        "(database disk image is malformed). "
        "Rebuild it with `hw-genie sync --rebuild`."
    )

    def boom(*, enforce_version=True):
        raise CorruptReplicaError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit):
        main_module.main()

    captured = capsys.readouterr()
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert captured.err.count("Rebuild it with") == 1


def test_main_corrupt_replica_exception_prints_rebuild_guidance(
    monkeypatch, capsys
):
    import sys

    from hw_genie import main as main_module

    _set_replica_env_for_guidance(monkeypatch)

    def boom(*, enforce_version=True):
        raise RuntimeError(
            "freelist leaf page 13406 is in use by a b-tree"
        )

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "freelist leaf page 13406 is in use by a b-tree" in captured.err
    assert "hw-genie sync --rebuild" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1


def test_main_reports_base_replica_recovery_error(monkeypatch, capsys):
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import ReplicaRecoveryError

    message = "arbitrary replica failure"

    def boom(*, enforce_version=True):
        raise ReplicaRecoveryError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert "hw-genie sync --rebuild" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "Unexpected Error" not in captured.err


def test_main_existing_rebuild_command_not_duplicated(monkeypatch, capsys):
    import sys

    from hw_genie import main as main_module

    _set_replica_env_for_guidance(monkeypatch)

    def boom(*, enforce_version=True):
        raise RuntimeError(
            "database disk image is malformed; run hw-genie sync --rebuild manually"
        )

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit):
        main_module.main()

    captured = capsys.readouterr()
    assert "database disk image is malformed" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert captured.err.count("Rebuild it with") == 0


def test_main_plain_sqlite_message_with_rebuild_command_keeps_restore_advice(
    monkeypatch, capsys
):
    import sys

    from hw_genie import main as main_module

    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    message = (
        "database disk image is malformed; do not run hw-genie sync --rebuild"
    )

    def boom(*, enforce_version=True):
        raise RuntimeError(message)

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit):
        main_module.main()

    captured = capsys.readouterr()
    assert message in captured.err
    assert "Restore the database from a backup or recreate it" in captured.err
    assert captured.err.count("hw-genie sync --rebuild") == 1
    assert "Rebuild it with" not in captured.err


def test_main_plain_sqlite_corrupt_error_does_not_suggest_rebuild(
    monkeypatch, capsys
):
    import sys

    from hw_genie import main as main_module

    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)

    def boom(*, enforce_version=True):
        raise RuntimeError("database disk image is malformed")

    monkeypatch.setattr(db_module, "init_db", boom)
    monkeypatch.setattr(
        main_module, "setup_logging", lambda debug=False, quiet=False: None
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "auth", "--list"])

    with pytest.raises(SystemExit) as excinfo:
        main_module.main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "database disk image is malformed" in captured.err
    assert "hw-genie sync --rebuild" not in captured.err
    assert "Restore the database from a backup or recreate it" in captured.err


def test_main_sync_recovers_from_fail_closed_schema_version(
    monkeypatch, tmp_path
):
    """``hw-genie sync`` は fail closed 中でも動き、成功後は init_db が通る。"""
    import sys

    from hw_genie import main as main_module
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError

    db_path = tmp_path / "replica.db"

    def sync() -> None:
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            conn.execute(
                "UPDATE schema_meta SET value=? WHERE key='version'",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
        finally:
            conn.close()

    engine = _make_syncable_engine(tmp_path, "replica.db", sync)
    db_module.schema_meta.create(engine)
    _set_schema_meta_version(engine, SCHEMA_VERSION + 1)
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: engine)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")
    monkeypatch.setattr(main_module, "setup_logging", lambda debug=False, quiet=False: None)
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr(sys, "argv", ["hw-genie", "sync"])

    with pytest.raises(SchemaVersionError):
        db_module.init_db()

    main_module.main()

    # sync が現在の版を取り込んだため、通常の起動判定を通る。
    db_module.init_db()
    assert _stored_schema_version(engine) == SCHEMA_VERSION


def test_remote_write_fails_closed_when_authoritative_is_unreadable(
    monkeypatch, tmp_path
):
    """リモート write engine の版が読めないときは migration せず停止する。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    read_engine, write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION - 1,
    )
    real_read = db_module._read_schema_version
    monkeypatch.setattr(
        db_module,
        "_read_schema_version",
        lambda engine: None if engine is write_engine else real_read(engine),
    )
    monkeypatch.setattr(
        db_module, "_read_schema_version_via_engine", lambda engine: None
    )
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(
        SchemaVersionError, match="authoritative schema version"
    ) as excinfo:
        init_db()

    assert migrations == []
    assert writes == []
    assert "Check the connection" in excinfo.value.hint
    assert "hw-genie sync" not in excinfo.value.hint


def test_no_sync_stale_replica_fails_closed(monkeypatch, tmp_path):
    """``--no-sync`` で stale なレプリカは fallback migration せず停止する。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    _read_engine, _write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION,
    )
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(SchemaVersionError, match="sync is disabled") as excinfo:
        init_db()

    assert migrations == []
    assert writes == []
    assert "hw-genie sync" in excinfo.value.hint
    assert "hw-genie sync --rebuild" in excinfo.value.hint
    assert "Check your network" not in excinfo.value.hint


def test_no_sync_stale_version_engine_reports_no_sync(
    monkeypatch, tmp_path
):
    """レプリカ単体構成の ``--no-sync`` stale は sync 失敗と区別した文言にする。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    engine = _make_versioned_engine(tmp_path, "replica.db", SCHEMA_VERSION - 1)
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: engine)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)
    monkeypatch.setattr(
        db_module, "_sync_replica_for_version_check", lambda eng: False
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(
        SchemaVersionError, match=r"sync is disabled \(--no-sync\)"
    ):
        init_db()

    assert migrations == []
    assert writes == []


def test_init_db_fast_path_warns_when_remote_version_unknown(
    monkeypatch, tmp_path, caplog
):
    """高速パスで remote の版を確認できなければ、ローカルを信頼する旨を警告する。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION)
    write_engine = _make_versioned_engine(tmp_path, "write.db", SCHEMA_VERSION)
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    real_local_path = db_module._local_db_file_path
    monkeypatch.setattr(
        db_module,
        "_local_db_file_path",
        lambda engine: None if engine is write_engine else real_local_path(engine),
    )
    monkeypatch.setattr(
        db_module,
        "_read_schema_version",
        lambda engine: None if engine is write_engine else SCHEMA_VERSION,
    )
    migrations = _spy_migrations(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=db_module.__name__):
        init_db()

    assert migrations == []
    assert "trusting the local snapshot" in caplog.text


def test_init_db_second_start_is_fast_after_syncing_local_replica(
    monkeypatch, tmp_path
):
    """書込＋sync 後の2回目の init_db は権威読みも migration もしない。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine = _make_versioned_engine(tmp_path, "read.db", SCHEMA_VERSION - 1)
    write_engine = _make_versioned_engine(
        tmp_path, "write.db", SCHEMA_VERSION - 1
    )
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    # read.db をレプリカとして扱い、post-write sync の対象にする。
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is read_engine
    )

    syncs: list[object] = []

    def fake_sync(engine):
        syncs.append(engine)
        # 権威側に新しい版が書かれた後の sync だけがローカルへ取り込む。
        if (
            engine is read_engine
            and _stored_schema_version(write_engine) == SCHEMA_VERSION
        ):
            _set_schema_meta_version(read_engine, SCHEMA_VERSION)
        return True

    monkeypatch.setattr(db_module, "sync_engine_once", fake_sync)
    _spy_migrations(monkeypatch)

    init_db()

    assert syncs == [read_engine]
    assert _stored_schema_version(write_engine) == SCHEMA_VERSION
    assert _stored_schema_version(read_engine) == SCHEMA_VERSION

    authoritative_calls: list[object] = []
    monkeypatch.setattr(
        db_module,
        "_read_schema_version_via_engine",
        lambda engine: authoritative_calls.append(engine) or SCHEMA_VERSION,
    )
    migrations = _spy_migrations(monkeypatch)

    init_db()

    assert authoritative_calls == []
    assert migrations == []


def _remote_write_engines(monkeypatch, tmp_path, *, read_version, write_version):
    """Wire a read replica plus a remote (no local file) write engine."""
    read_engine = _make_versioned_engine(tmp_path, "read.db", read_version)
    write_engine = _make_versioned_engine(tmp_path, "write.db", write_version)
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    real_local_path = db_module._local_db_file_path
    monkeypatch.setattr(
        db_module,
        "_local_db_file_path",
        lambda engine: None if engine is write_engine else real_local_path(engine),
    )
    monkeypatch.setattr(
        db_module, "_is_embedded_replica", lambda engine: engine is read_engine
    )
    return read_engine, write_engine


def test_remote_write_migrates_primary_and_raises_when_post_sync_fails(
    monkeypatch, tmp_path
):
    """リモート write 構成で post-sync が失敗したら warning ではなく停止する。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    _read_engine, write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION - 1,
    )
    migrations = _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)
    monkeypatch.setattr(db_module, "sync_engine_once", lambda engine: False)

    with pytest.raises(
        SchemaVersionError, match="Cannot verify the shared schema"
    ):
        init_db()

    # migration の対象はリモート write engine だけ（レプリカには実行しない）。
    assert migrations == [write_engine]


def test_remote_write_raises_when_replica_still_stale_after_sync(
    monkeypatch, tmp_path
):
    """post-sync 後もレプリカが現在の版でなければ SchemaVersionError。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    _read_engine, _write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION - 1,
    )
    _spy_migrations(monkeypatch)
    _spy_version_writes(monkeypatch)
    monkeypatch.setattr(db_module, "sync_engine_once", lambda engine: True)

    with pytest.raises(
        SchemaVersionError, match="still reports schema version"
    ):
        init_db()


def test_init_db_missing_replica_file_requires_sync(monkeypatch, tmp_path):
    """未作成のレプリカは version 0 ではなく不明として扱い、sync 失敗で停止する。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    db_path = tmp_path / "missing.db"
    engine = _track(create_engine(f"sqlite:///{db_path}"))
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: engine)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: eng is engine)
    monkeypatch.setattr(
        db_module, "_sync_replica_for_version_check", lambda eng: False
    )
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(
        SchemaVersionError, match="Cannot verify the shared schema"
    ) as excinfo:
        init_db()

    assert migrations == []
    # migration が空のレプリカ DB を作っていない。
    assert not db_path.exists()
    assert "hw-genie sync --rebuild" in excinfo.value.hint


def test_cmd_sync_raises_cli_error_when_real_replica_sync_fails(monkeypatch, tmp_path, capsys):
    """実 Engine の明示 sync が失敗したら ``hw-genie sync`` は HWCliError を送出する。"""
    from types import SimpleNamespace

    from hw_genie import main as cli
    from hw_genie.core.client import HWCliError

    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")

    def fail_sync():
        raise RuntimeError("remote down")

    engine = _make_syncable_engine(tmp_path, "replica.db", fail_sync)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)

    with pytest.raises(HWCliError, match="replica sync failed"):
        cli.cmd_sync(SimpleNamespace())

    captured = capsys.readouterr()
    assert "Sync failed" in captured.err
    assert "Local replica synced" not in captured.out


def test_init_db_rejects_composite_primary_key(monkeypatch, tmp_path):
    """複合 PK は ``ON CONFLICT(key)`` が失敗するため形状エラーにする。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'composite.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta ("
            "key VARCHAR NOT NULL, value VARCHAR NOT NULL, "
            "PRIMARY KEY (key, value))"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match=r"PRIMARY KEY over \(key, value\)"):
        init_db()

    assert migrations == []


def test_init_db_accepts_uppercase_column_names(monkeypatch, tmp_path):
    """``KEY`` / ``VALUE`` のような大文字列名も同じ形として受け入れる。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'uppercase.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            'CREATE TABLE schema_meta ("KEY" VARCHAR PRIMARY KEY, "VALUE" VARCHAR)'
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    _spy_migrations(monkeypatch)

    init_db()

    assert _stored_schema_version(eng) == SCHEMA_VERSION


def test_init_db_rejects_extra_not_null_column(monkeypatch, tmp_path):
    """``key`` / ``value`` 以外の NOT NULL 無デフォルト列は INSERT 不能として拒否する。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'extra.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta ("
            "key VARCHAR PRIMARY KEY, value VARCHAR, extra VARCHAR NOT NULL)"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="NOT NULL column 'extra'"):
        init_db()

    assert migrations == []


def test_init_db_raises_when_stale_version_has_no_primary_key(monkeypatch, tmp_path):
    """migration に進む古い版でも形状を検証し、PK 欠落なら migration しない。"""
    from hw_genie.core.database import SCHEMA_VERSION, SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'stale-nopk.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key VARCHAR NOT NULL, value VARCHAR)"
        )
        conn.exec_driver_sql(
            "INSERT INTO schema_meta(key, value) VALUES('version', ?)",
            (str(SCHEMA_VERSION - 1),),
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="PRIMARY KEY"):
        init_db()

    assert migrations == []
    with sqlite3.connect(tmp_path / "stale-nopk.db") as conn:
        stored = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'"
        ).fetchone()[0]
    assert stored == str(SCHEMA_VERSION - 1)


def test_init_db_raises_when_key_is_integer_primary_key(monkeypatch, tmp_path):
    """``key INTEGER PRIMARY KEY`` は rowid 別名で 'version' を挿入できないため拒否する。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'intpk.db'}"))
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE schema_meta (key INTEGER PRIMARY KEY, value VARCHAR)"
        )
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    migrations = _spy_migrations(monkeypatch)

    with pytest.raises(SchemaVersionError, match="declares 'key'"):
        init_db()

    assert migrations == []


def test_suspend_on_connect_sync_reference_counts_nested_calls(monkeypatch):
    """入れ子の明示同期は最後の exit まで現在スレッドの自動同期を抑止する。"""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    observed: list[bool] = []

    with db_module._suspend_on_connect_sync():
        observed.append(db_module._sync_on_connect_enabled())
        with db_module._suspend_on_connect_sync():
            observed.append(db_module._sync_on_connect_enabled())
        observed.append(db_module._sync_on_connect_enabled())
    observed.append(db_module._sync_on_connect_enabled())

    assert observed == [False, False, False, True]
    assert os.environ.get("TURSO_SYNC_ON_CONNECT") == "true"


def test_suspend_on_connect_sync_is_thread_local(monkeypatch):
    """別スレッドの自動同期抑止は他スレッドへ波及せず、env も変更しない。"""
    import threading

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    worker_suspended = threading.Event()
    release_worker = threading.Event()
    observed: dict[str, bool] = {}

    def worker() -> None:
        observed["worker_before_own_suspend"] = db_module._sync_on_connect_enabled()
        with db_module._suspend_on_connect_sync():
            observed["worker_while_own_suspend"] = db_module._sync_on_connect_enabled()
            worker_suspended.set()
            release_worker.wait(5)

    with db_module._suspend_on_connect_sync():
        observed["main_while_suspended"] = db_module._sync_on_connect_enabled()
        thread = threading.Thread(target=worker)
        thread.start()
        assert worker_suspended.wait(5)
        observed["main_while_worker_suspended"] = db_module._sync_on_connect_enabled()
    release_worker.set()
    thread.join(5)

    assert observed == {
        "main_while_suspended": False,
        "worker_before_own_suspend": True,
        "worker_while_own_suspend": False,
        "main_while_worker_suspended": False,
    }
    assert db_module._sync_on_connect_enabled() is True
    assert os.environ.get("TURSO_SYNC_ON_CONNECT") == "true"


def test_init_db_uses_resolved_remote_authority_for_migration(monkeypatch, tmp_path):
    """初回読みが不明でも再読で権威値が分かれば、remote を migration しない。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    read_engine, write_engine = _remote_write_engines(
        monkeypatch,
        tmp_path,
        read_version=SCHEMA_VERSION - 1,
        write_version=SCHEMA_VERSION - 1,
    )
    real_read = db_module._read_schema_version
    monkeypatch.setattr(
        db_module,
        "_read_schema_version",
        lambda engine: None if engine is write_engine else real_read(engine),
    )
    authoritative_calls: list[object] = []
    monkeypatch.setattr(
        db_module,
        "_read_schema_version_via_engine",
        lambda engine: authoritative_calls.append(engine) or SCHEMA_VERSION,
    )

    def fake_sync(engine):
        # 権威値の書き込み後の sync がローカルレプリカへ版を取り込む。
        _set_schema_meta_version(read_engine, SCHEMA_VERSION)
        return True

    monkeypatch.setattr(db_module, "sync_engine_once", fake_sync)
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    init_db()

    assert authoritative_calls == [write_engine]
    # 権威値が SCHEMA_VERSION と分かったので remote を migration しない。
    assert migrations == []
    assert writes == []


def test_engine_uses_shared_database_distinguishes_local_and_replica():
    """共有 DB（remote / replica）と plain ローカルを復旧ヒント用に区別する。"""
    plain = SimpleNamespace(url=make_url("sqlite:////tmp/plain.db"))
    replica = SimpleNamespace(url=_replica_url())
    remote = SimpleNamespace(url=make_url("sqlite+libsql://db.turso.io/my-db"))

    assert db_module._engine_uses_shared_database(plain) is False
    assert db_module._engine_uses_shared_database(replica) is True
    assert db_module._engine_uses_shared_database(remote) is True


def test_schema_meta_shape_error_hints_match_cause(monkeypatch):
    """replica 構成は共有 DB の修復、plain ローカルは再作成を案内する。"""
    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.delenv("TURSO_REMOTE_ONLY", raising=False)
    shared = db_module._schema_meta_shape_error("db", "is broken", shared=True)
    local = db_module._schema_meta_shape_error("db", "is broken")

    assert "turso db shell" in shared.hint
    assert "hw-genie sync" in shared.hint
    assert "local database" in local.hint
    assert "turso db shell" not in local.hint


def test_sync_only_init_does_not_create_tables(monkeypatch, tmp_path):
    """``sync`` 相当（版判定スキップ）はテーブルを作らない。"""
    from hw_genie.core.database import init_db

    db_path = tmp_path / "fresh.db"
    eng = _track(create_engine(f"sqlite:///{db_path}"))
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)

    init_db(enforce_version=False)

    with eng.connect() as conn:
        tables = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert tables == set()


def test_init_db_deduplicates_migration_by_local_file(monkeypatch, tmp_path):
    """read / write engine が同じファイルを指す場合、migration は1回だけ。"""
    from hw_genie.core.database import SCHEMA_VERSION, init_db

    db_path = tmp_path / "shared.db"
    read_engine = _track(create_engine(f"sqlite:///{db_path}"))
    write_engine = _track(create_engine(f"sqlite:///{db_path}"))
    db_module.schema_meta.create(read_engine)
    _set_schema_meta_version(read_engine, SCHEMA_VERSION - 1)
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    migrations = _spy_migrations(monkeypatch)

    init_db()

    assert migrations == [read_engine]
    assert _stored_schema_version(read_engine) == SCHEMA_VERSION


def test_is_schema_meta_missing_value_column_accepts_qualified_name():
    """複合修飾（``main.schema_meta.value``）の ``no such column`` も判定する。"""
    assert db_module._is_schema_meta_missing_value_column(
        Exception("no such column: main.schema_meta.value")
    )


def test_ensure_env_loaded_reads_dotenv_once(tmp_path, monkeypatch):
    """.env は初回呼び出し時にのみ読み込み、以降は再読み込みしない。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HWGENIE_TEST_KEY=from-dotenv\n# comment\n\nOTHER_KEY=1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(db_module, "env_path", str(env_file))
    monkeypatch.setattr(db_module, "_env_loaded", False)
    monkeypatch.setenv("HWGENIE_TEST_KEY", "from-shell")
    monkeypatch.setenv("OTHER_KEY", "sentinel")

    db_module.ensure_env_loaded()
    assert os.environ["HWGENIE_TEST_KEY"] == "from-dotenv"
    assert os.environ["OTHER_KEY"] == "1"

    env_file.write_text("HWGENIE_TEST_KEY=changed\n", encoding="utf-8")
    db_module.ensure_env_loaded()
    assert os.environ["HWGENIE_TEST_KEY"] == "from-dotenv"


def test_build_database_config_without_env_loads_dotenv(tmp_path, monkeypatch):
    """env 省略時は .env を読み込み、明示した場合は読み込まない。"""
    env_file = tmp_path / ".env"
    env_file.write_text("HWGENIE_TEST_KEY=from-dotenv\n", encoding="utf-8")
    monkeypatch.setattr(db_module, "env_path", str(env_file))
    monkeypatch.setattr(db_module, "_env_loaded", False)
    monkeypatch.setenv("HWGENIE_TEST_KEY", "from-shell")

    db_module.build_database_config(env={})
    assert os.environ["HWGENIE_TEST_KEY"] == "from-shell"

    db_module.build_database_config()
    assert os.environ["HWGENIE_TEST_KEY"] == "from-dotenv"


def test_import_main_has_no_env_side_effects():
    """``import hw_genie.main`` が環境変数を変更しない（fresh subprocess で検証）。"""
    import subprocess
    import sys
    from pathlib import Path

    code = (
        "import os; before = dict(os.environ); "
        "import hw_genie.main; "
        "import hw_genie.core.database as db; "
        "assert not db._env_loaded, 'env loaded at import'; "
        "changed = sorted(k for k in set(before) | set(os.environ) "
        "if before.get(k) != os.environ.get(k)); "
        "print(','.join(changed))"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""


def test_main_no_sync_flag_wins_over_dotenv(tmp_path, monkeypatch):
    """--no-sync は .env の TURSO_SYNC_ON_CONNECT=true より優先される。"""
    env_file = tmp_path / ".env"
    env_file.write_text("TURSO_SYNC_ON_CONNECT=true\n", encoding="utf-8")
    monkeypatch.setattr(db_module, "env_path", str(env_file))
    monkeypatch.setattr(db_module, "_env_loaded", False)
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "sentinel")
    seen = {}
    monkeypatch.setattr(
        db_module, "init_db", lambda enforce_version=True: seen.update(
            value=os.environ.get("TURSO_SYNC_ON_CONNECT")
        )
    )
    monkeypatch.setattr(db_module, "install_token_masking_filter", lambda: None)
    monkeypatch.setattr("hw_genie.main.cmd_battle_import", lambda args: None)

    import logging

    from hw_genie.main import main

    monkeypatch.setattr(logging, "basicConfig", lambda *args, **kwargs: None)
    root_level = logging.getLogger().level
    try:
        main(["battle", "import", "--no-sync"])
    finally:
        logging.getLogger().setLevel(root_level)
    assert seen["value"] == "false"


def test_get_write_engine_loads_dotenv(tmp_path, monkeypatch):
    """get_write_engine は TURSO_WRITE_REMOTE を読む前に .env を読み込む。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HWGENIE_TEST_KEY=from-dotenv\nTURSO_WRITE_REMOTE=false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(db_module, "env_path", str(env_file))
    monkeypatch.setattr(db_module, "_env_loaded", False)
    monkeypatch.setattr(db_module, "_write_engine", None)
    monkeypatch.setenv("HWGENIE_TEST_KEY", "from-shell")
    monkeypatch.setenv("TURSO_WRITE_REMOTE", "sentinel")
    sentinel = object()
    monkeypatch.setattr(db_module, "get_engine", lambda: sentinel)

    assert db_module.get_write_engine() is sentinel
    assert os.environ["HWGENIE_TEST_KEY"] == "from-dotenv"


def test_init_db_embedded_replica_unreadable_version_message(monkeypatch, tmp_path):
    """Turso Sync レプリカで live 再読も None のときレプリカ/remote 両対応の文言で fail closed。"""
    from hw_genie.core.database import SchemaVersionError, init_db

    eng = _track(create_engine(f"sqlite:///{tmp_path / 'replica.db'}"))
    monkeypatch.setattr(db_module, "get_engine", lambda: eng)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: eng)
    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda e: True)
    monkeypatch.setattr(
        db_module, "_sync_replica_for_version_check", lambda e: True
    )
    monkeypatch.setattr(db_module, "_read_schema_version", lambda e: None)
    monkeypatch.setattr(
        db_module, "_read_schema_version_via_engine", lambda e: None
    )
    migrations = _spy_migrations(monkeypatch)
    writes = _spy_version_writes(monkeypatch)

    with pytest.raises(SchemaVersionError) as excinfo:
        init_db()

    message = str(excinfo.value)
    assert "Turso Sync replica or remote database" in message
    assert str(tmp_path / "replica.db") in message
    assert "Network" not in message
    assert migrations == []
    assert writes == []


def test_index_predicate_normalizes_not_equal_operators():
    """pyturso が sqlite_master に保存する != と model の <> を同一視する。"""
    from hw_genie.core.database import _normalize_sql_fragment

    assert _normalize_sql_fragment("source <> 'sim'") == _normalize_sql_fragment(
        "source != 'sim'"
    )


def test_normalize_sql_fragment_preserves_quoted_operators():
    """引用符内の <> / != は書き換えず、演算子の <> だけ != と同一視する。"""
    from hw_genie.core.database import _normalize_sql_fragment

    assert _normalize_sql_fragment("note <> 'a<>b'") == "note!='a<>b'"
    assert _normalize_sql_fragment("note != 'a<>b'") == "note!='a<>b'"
    assert _normalize_sql_fragment("note <> 'a!=b'") == "note!='a!=b'"
    assert _normalize_sql_fragment("note <> 'a<>b'") != _normalize_sql_fragment(
        "note != 'a!=b'"
    )
    # 全体を包む対応する外側括弧だけを剥がす（(a) and (b) を壊さない）
    assert _normalize_sql_fragment("(a) and (b)") == "(a)and(b)"
    assert _normalize_sql_fragment("((a) and (b))") == "(a)and(b)"
    assert _normalize_sql_fragment("(a)") == "a"


def test_sync_engine_once_bootstrap_pull_decided_before_connect_creates_file(
    tmp_path, monkeypatch
):
    """connect() がファイルを作成しても空レプリカ判定は事前評価の pull→push を維持する。"""
    from types import SimpleNamespace

    db_path = tmp_path / "replica.db"
    calls: list[str] = []
    empty_checks: list[str] = []
    original_empty_check = db_module._empty_local_db_file

    def tracking_empty_check(path):
        empty_checks.append(path)
        return original_empty_check(path)

    class Raw:
        def pull(self):
            calls.append("pull")

        def push(self):
            calls.append("push")

    class SAConn:
        def __init__(self):
            self.connection = SimpleNamespace(dbapi_connection=Raw())

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    class Engine:
        url = make_url(
            f"sqlite+turso_sync:////{str(db_path).lstrip('/')}"
        )

        def connect(self):
            db_path.write_text("created by connect")
            return SAConn()

    monkeypatch.setattr(db_module, "_empty_local_db_file", tracking_empty_check)
    assert db_module.sync_engine_once(Engine()) is True
    assert calls == ["pull", "push"]
    assert empty_checks == [str(db_path)]
