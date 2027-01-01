"""ライブラリマスタ（Library ID 名称解決）の取得・キャッシュ・表示テスト。"""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
from unittest.mock import MagicMock

import pytest

from hw_genie.commands import hero_shopping, quests
from hw_genie.commands.consumables import run_inventory
from hw_genie.core import library
from hw_genie.core.consumables import display_name, item_label
from hw_genie.core.library import (
    LibraryError,
    build_names,
    format_reward_key,
    label_for,
    load_library,
    resolve_name,
    save_library,
    sync_library,
    sync_library_from_files,
    sync_library_from_index,
)


def _sample_lib() -> dict:
    return {
        "hero": {"17": {"id": 17}},
        "titan": {"4000": {"id": 4000}},
        "pet": {"6000": {"id": 6000}},
        "skill": {"82": {"id": 82}, "999": {"id": 999}},
        "shop": {"1": {"id": 1, "name_localeKey": "", "desc_localeKey": ""}},
        "mission": {"1": {"id": 1}},
        "artifact": {"id": {"1001": {"id": 1001}}},
        "titanArtifact": {"id": {"1001": {"id": 1001}}},
        "banner": {"1": {"id": 1}},
        "inventoryItem": {
            "consumable": {
                "17": {"id": 17, "nameLocaleId": None},
                "513": {"id": 513, "nameLocaleId": "493"},
                "514": {"id": 514, "nameLocaleId": 493},
            },
            "gear": {"1": {"id": 1}},
            "scroll": {"141": {"id": 141}},
            "coin": {"1": {"id": 1, "name_localeKey": None}},
            "petGear": {"1": {"id": 1}},
            "ascensionGear": {"1": {"id": 1}},
            "pseudo": {"1": {"id": 1, "constName": "STARMONEY"}},
        },
    }


def _sample_locale() -> dict:
    return {
        "LIB_HERO_NAME_17": "Mojo",
        "LIB_HERO_NAME_4000": "Sigurd",
        "LIB_HERO_NAME_6000": "Fenris",
        "LIB_SKILL_82": "Totem of Wrath",
        "LIB_SHOP_NAME_1": "Town Shop",
        "LIB_MISSION_NAME_1": "Ashen Road",
        "LIB_CONSUMABLE_NAME_17": "Bottled Energy",
        "LIB_CONSUMABLE_NAME_493": "Titan Upgrade Chest",
        "LIB_GEAR_NAME_1": "Orcish Knuckles",
        "LIB_SCROLL_NAME_141": "Screaming blade - Recipe",
        "LIB_COIN_NAME_1": "Arena coin",
        "LIB_PET_GEAR_NAME_1": "Small Duskstone",
        "LIB_ASCENSION_GEAR_NAME_1": "Strength Crystal",
        "LIB_PSEUDO_STARMONEY": "Emeralds",
        "LIB_ARTIFACT_NAME_1001": "Weapon X",
        "LIB_TITAN_ARTIFACT_NAME_1001": "Siungur's Aegis",
        "LIB_BANNER_NAME_1": "War Flag of Fervor",
    }


def _seed_cache() -> library.LibraryInfo:
    return save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="en",
        source={"lib_index_url": "https://example.test/lib", "locales_index_url": "https://example.test/locales"},
    )


def _gzip_json(payload: dict) -> bytes:
    return gzip.compress(json.dumps(payload).encode("utf-8"))



# --- 名称解決 ---


def test_build_names_resolves_ids_and_aliases():
    info = _seed_cache()

    assert info.name("hero", 17) == "Mojo"
    assert info.name("hero", "4000") == "Sigurd"
    assert info.name("fragmentHero", 6000) == "Fenris"
    assert info.name("skill", 82) == "Totem of Wrath"
    assert info.name("skill", 999) is None
    assert info.name("shop", 1) == "Town Shop"
    assert info.name("mission", 1) == "Ashen Road"
    assert info.name("consumable", 17) == "Bottled Energy"
    assert info.name("consumable", 513) == "Titan Upgrade Chest"
    assert info.name("consumable", 514) == "Titan Upgrade Chest"
    assert info.name("fragmentGear", 1) == "Orcish Knuckles"
    assert info.name("scroll", 141) == "Screaming blade - Recipe"
    assert info.name("coin", 1) == "Arena coin"
    assert info.name("petGear", 1) == "Small Duskstone"
    assert info.name("ascensionGear", 1) == "Strength Crystal"
    assert info.name("pseudo", 1) == "Emeralds"
    assert info.name("artifact", 1001) == "Weapon X"
    assert info.name("fragmentTitanArtifact", 1001) == "Siungur's Aegis"
    assert info.name("banner", 1) == "War Flag of Fervor"
    assert label_for("consumable", 17) == "Bottled Energy (libId 17)"
    assert label_for("consumable", 9999) == "libId 9999"
    assert format_reward_key("consumable:513") == "Titan Upgrade Chest"
    assert format_reward_key("consumable:9999") == "consumable:9999"
    assert format_reward_key("gold") == "gold"


def test_build_names_emits_pet_category_without_changing_hero_merge():
    names = build_names(_sample_lib(), _sample_locale())

    assert names["pet"] == {"6000": "Fenris"}
    assert names["heroMaster"] == {"17": "Mojo"}
    assert names["hero"] == {"17": "Mojo", "4000": "Sigurd", "6000": "Fenris"}
    assert library.CATEGORY_ALIASES["pet"] == "pet"

    info = library.LibraryInfo(
        names=names, locale="en", fetched_at="", source={}
    )
    assert info.name("pet", 6000) == "Fenris"
    assert info.name("pet", 17) is None
    assert info.name("heroMaster", 17) == "Mojo"
    assert info.name("heroMaster", 6000) is None
    assert info.name("heroMaster", 4000) is None
    assert info.name("hero", 17) == "Mojo"
    assert info.name("hero", 4000) == "Sigurd"
    assert info.name("hero", 6000) == "Fenris"


def test_cache_without_pet_key_falls_back_to_hero_map():
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": library.CACHE_SCHEMA_VERSION,
                "locale": "en",
                "fetched_at": "",
                "source": {},
                "names": {"hero": {"17": "Mojo", "6000": "Fenris"}},
            }
        ),
        encoding="utf-8",
    )

    info = load_library()
    assert info is not None
    assert info.name("pet", 6000) == "Fenris"
    assert info.name("hero", 17) == "Mojo"


def test_missing_cache_falls_back_without_error():
    assert load_library() is None
    assert resolve_name("consumable", 17) is None
    assert label_for("gear", 1) == "libId 1"
    assert display_name(215) == "Equipment Fragment Chest"
    assert item_label(9999) == "libId 9999"


# --- 取得・キャッシュ ---


def test_sync_library_from_index_downloads_and_reuses_saved_source():
    lib_raw = _gzip_json(_sample_lib())
    locale_raw = _gzip_json(_sample_locale())
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.deadbeef.json.gz?js=1"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.cafebabe.json.gz?js=1"
    lib_index = {"lib.json.gz": {"path": "lib.0001.json.gz", "size": len(lib_raw), "md5": hashlib.md5(lib_raw).hexdigest()}}
    locales_index = {"en.json.gz": {"path": "en.0002.json.gz", "size": len(locale_raw), "md5": hashlib.md5(locale_raw).hexdigest()}}
    resources = {
        lib_index_url: _gzip_json(lib_index),
        locales_index_url: _gzip_json(locales_index),
        "https://cdn.example.test/wb/lib/lib.0001.json.gz?js=1": lib_raw,
        "https://cdn.example.test/wb/locales/en.0002.json.gz?js=1": locale_raw,
    }
    calls: list[str] = []

    def fake_fetch(url: str) -> bytes:
        calls.append(url)
        return resources[url]

    info = sync_library_from_index(
        lib_index_url,
        locales_index_url,
        locale="en",
        fetch=fake_fetch,
    )

    assert info.name("consumable", 513) == "Titan Upgrade Chest"
    assert info.source["lib_index_url"] == lib_index_url
    assert len(calls) == 4

    # 引数なしの再 sync は保存済み source を使う
    calls.clear()
    info2 = sync_library(fetch=fake_fetch)
    assert info2.name("hero", 17) == "Mojo"
    assert calls == [
        lib_index_url,
        "https://cdn.example.test/wb/lib/lib.0001.json.gz?js=1",
        locales_index_url,
        "https://cdn.example.test/wb/locales/en.0002.json.gz?js=1",
    ]


def test_sync_library_rejects_checksum_mismatch():
    raw = _gzip_json(_sample_lib())
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.1.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.1.json.gz"
    lib_index = {"lib.json.gz": {"path": "lib.json.gz", "size": len(raw), "md5": "0" * 32}}
    locales_raw = _gzip_json(_sample_locale())
    locales_index = {"en.json.gz": {"path": "en.json.gz", "size": len(locales_raw), "md5": hashlib.md5(locales_raw).hexdigest()}}
    resources = {
        lib_index_url: _gzip_json(lib_index),
        locales_index_url: _gzip_json(locales_index),
        "https://cdn.example.test/wb/lib/lib.json.gz": raw,
    }

    with pytest.raises(LibraryError, match="md5 mismatch"):
        sync_library_from_index(lib_index_url, locales_index_url, fetch=lambda url: resources[url])


def test_sync_library_from_local_files_and_corrupt_cache(tmp_path):
    lib_path = tmp_path / "lib.json.gz"
    locale_path = tmp_path / "en.json"
    lib_path.write_bytes(_gzip_json(_sample_lib()))
    locale_path.write_text(json.dumps(_sample_locale()), encoding="utf-8")

    info = sync_library_from_files(lib_path, locale_path)
    assert info.name("gear", 1) == "Orcish Knuckles"
    assert info.source["lib_file"] == str(lib_path)

    # 保存済みファイルソースの再利用
    info2 = sync_library()
    assert info2.name("hero", 17) == "Mojo"

    # 壊れたキャッシュは無視してフォールバック
    library.reset_cache()
    library.cache_path().write_text("{broken", encoding="utf-8")
    assert load_library() is None
    assert resolve_name("consumable", 17) is None


def test_sync_library_requires_source_or_complete_pair():
    with pytest.raises(LibraryError, match="No library source"):
        sync_library()
    with pytest.raises(LibraryError, match="together"):
        sync_library(lib_index_url="https://example.test/lib")
    with pytest.raises(LibraryError, match="together"):
        sync_library(lib_file="a")


# --- 既存表示との統合 ---


def test_reward_formatters_show_master_names_with_id_fallback():
    _seed_cache()

    assert (
        quests.format_reward(
            {
                "consumable": {"17": 1, "999": 2},
                "fragmentHero": {"17": 1},
                "starmoney": 50,
            }
        )
        == "consumable[Bottled Energy×1, 999×2] + fragmentHero[Mojo×1] + starmoney 50"
    )
    assert (
        hero_shopping.format_reward_desc({"fragmentHero": {"17": 1}, "coin": {"1": 30}})
        == "Mojo (x1), Arena coin (x30)"
    )
    assert (
        hero_shopping.format_reward_desc({"gear": {"999": 2}})
        == "gear:999 (x2)"
    )


def test_display_name_prefers_master_and_falls_back_to_registry():
    _seed_cache()
    assert display_name(17) == "Bottled Energy"
    assert display_name(9999) is None
    assert item_label(215) == "Equipment Fragment Chest (libId 215)"


def test_run_inventory_labels_categories_with_master_names(capsys):
    _seed_cache()
    client = MagicMock()
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "response": {
            "consumable": {"17": 3},
            "gear": {"1": 5},
            "scroll": {"141": 2},
        }
    }
    client.call.return_value = res

    run_inventory(client, show_all=True)

    out = capsys.readouterr().out
    assert "Bottled Energy (libId 17)" in out
    assert "Orcish Knuckles (libId 1)" in out
    assert "Screaming blade - Recipe (libId 141)" in out


# --- 入力検証・異常系 ---


@pytest.mark.parametrize(
    "entry",
    [
        {"path": "lib.json.gz", "md5": "a" * 32},
        {"path": "lib.json.gz", "size": True, "md5": "a" * 32},
        {"path": "lib.json.gz", "size": -1, "md5": "a" * 32},
        {"path": "lib.json.gz", "size": "10", "md5": "a" * 32},
        {"path": "lib.json.gz", "size": 10},
        {"path": "lib.json.gz", "size": 10, "md5": ""},
        {"path": "lib.json.gz", "size": 10, "md5": "xyz"},
        {"path": "lib.json.gz", "size": 10, "md5": 123},
    ],
)
def test_sync_library_index_rejects_invalid_checksum_metadata(entry):
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.1.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.1.json.gz"
    index = {"lib.json.gz": entry}

    def fake_fetch(url: str) -> bytes:
        if url == lib_index_url:
            return _gzip_json(index)
        raise AssertionError(f"unexpected fetch: {url}")

    with pytest.raises(LibraryError, match="invalid (size|md5)"):
        sync_library_from_index(lib_index_url, locales_index_url, fetch=fake_fetch)


def test_sync_library_index_rejects_size_mismatch():
    raw = _gzip_json(_sample_lib())
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.1.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.1.json.gz"
    entry = {"path": "lib.json.gz", "size": len(raw) + 1, "md5": hashlib.md5(raw).hexdigest()}
    index = {"lib.json.gz": entry}
    resources = {
        lib_index_url: _gzip_json(index),
        "https://cdn.example.test/wb/lib/lib.json.gz": raw,
    }

    with pytest.raises(LibraryError, match="size mismatch"):
        sync_library_from_index(lib_index_url, locales_index_url, fetch=lambda url: resources[url])


@pytest.mark.parametrize(
    "index_url,path,message",
    [
        ("ftp://cdn.example.test/lib/index.json.gz", "lib.json.gz", "invalid index URL"),
        ("https://cdn.example.test/lib/index.json.gz", "https://evil.test/lib.json.gz", "absolute URL"),
        ("https://cdn.example.test/lib/index.json.gz", "//evil.test/lib.json.gz", "absolute URL"),
        ("https://cdn.example.test/lib/index.json.gz", "../lib.json.gz", "invalid resource path"),
        ("https://cdn.example.test/lib/index.json.gz", "dir/../../lib.json.gz", "invalid resource path"),
        ("https://cdn.example.test/lib/index.json.gz", "lib.json.gz?x=1", "query or fragment"),
        ("https://cdn.example.test/lib/index.json.gz", "http://[::1", "invalid resource path"),
    ],
)
def test_resource_url_rejects_unsafe_paths(index_url, path, message):
    with pytest.raises(LibraryError, match=message):
        library._resource_url(index_url, path)


@pytest.mark.parametrize(
    "bad_index_url",
    [
        "ftp://cdn.example.test/lib/index.json.gz",
        "https:///lib/index.json.gz",
        "https://[::1/lib/index.json.gz",
        "https://cdn.example.test:bad/lib/index.json.gz",
        "https://bad host/lib/index.json.gz",
        "not-a-url",
    ],
)
def test_sync_library_rejects_invalid_index_url_before_fetch(bad_index_url):
    called: list[str] = []

    def fake_fetch(url: str) -> bytes:
        called.append(url)
        raise AssertionError(f"fetch should not be called: {url}")

    with pytest.raises(LibraryError, match="invalid index URL"):
        sync_library_from_index(
            bad_index_url,
            "https://cdn.example.test/wb/locales/index.locales.1.json.gz",
            fetch=fake_fetch,
        )
    assert called == []


def test_resource_url_preserves_index_query():
    url = library._resource_url(
        "https://cdn.example.test/wb/lib/index.lib.deadbeef.json.gz?js=1",
        "lib.0001.json.gz",
    )
    assert url == "https://cdn.example.test/wb/lib/lib.0001.json.gz?js=1"


def test_decode_rejects_truncated_and_invalid_gzip():
    good = gzip.compress(b'{"a":1}')
    with pytest.raises(LibraryError, match="failed to decompress"):
        library._parse_json_object(good[:-5], "truncated")
    with pytest.raises(LibraryError, match="failed to decompress"):
        library._parse_json_object(b"\x1f\x8bnot-gzip", "invalid")


def test_decode_rejects_oversized_payload(monkeypatch):
    monkeypatch.setattr(library, "MAX_PAYLOAD_BYTES", 50)
    with pytest.raises(LibraryError, match="exceeds"):
        library._parse_json_object(gzip.compress(b"x" * 100), "gzip-bomb")
    with pytest.raises(LibraryError, match="exceeds"):
        library._parse_json_object(b"x" * 100, "plain-too-large")


class _FakeResponse:
    def __init__(self, content: bytes, headers: dict[str, str] | None = None):
        self.content = content
        self.headers = headers or {}

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int = 8192):
        for index in range(0, len(self.content), chunk_size):
            yield self.content[index : index + chunk_size]


def test_http_get_rejects_content_length_over_limit(monkeypatch):
    monkeypatch.setattr(library, "MAX_HTTP_RESPONSE_BYTES", 10)
    monkeypatch.setattr(
        library.requests,
        "get",
        lambda *args, **kwargs: _FakeResponse(b"", headers={"Content-Length": "11"}),
    )
    with pytest.raises(LibraryError, match="content length 11 exceeds"):
        library._http_get("https://cdn.example.test/lib/index.json.gz")


def test_http_get_rejects_stream_over_limit(monkeypatch):
    monkeypatch.setattr(library, "MAX_HTTP_RESPONSE_BYTES", 10)
    monkeypatch.setattr(
        library.requests,
        "get",
        lambda *args, **kwargs: _FakeResponse(b"x" * 11),
    )
    with pytest.raises(LibraryError, match="response exceeds 10 bytes"):
        library._http_get("https://cdn.example.test/lib/index.json.gz")


def test_sync_library_from_files_rejects_oversized_file(tmp_path, monkeypatch):
    monkeypatch.setattr(library, "MAX_PAYLOAD_BYTES", 10)
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "en.json"
    lib_path.write_bytes(b"x" * 11)
    locale_path.write_text("{}", encoding="utf-8")

    with pytest.raises(LibraryError, match="payload exceeds 10 bytes"):
        sync_library_from_files(lib_path, locale_path)


def test_save_library_wraps_errors_and_keeps_existing_cache(tmp_path, monkeypatch):
    _seed_cache()
    cache_file = library.cache_path()
    before = cache_file.read_bytes()

    def fail_replace(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(library.os, "replace", fail_replace)
    with pytest.raises(LibraryError, match="failed to write library cache"):
        save_library({"hero": {"1": "X"}}, locale="en", source={})
    assert cache_file.read_bytes() == before
    assert list(cache_file.parent.glob(".library.json.*")) == []


def test_save_library_wraps_parent_directory_error(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(LibraryError, match="failed to write library cache"):
        save_library(
            {"hero": {"1": "X"}},
            locale="en",
            source={},
            path=blocker / "library.json",
        )


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        '{"version": 999, "names": {}}',
        '{"version": 1, "names": []}',
        "{broken",
    ],
)
def test_load_library_ignores_invalid_cache_documents(raw, caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert load_library() is None
        # 同一内容では再パース・再警告しない
        assert load_library() is None
    assert len([record for record in caplog.records if "library cache" in record.message]) == 1


def test_container_layout_resolves_cache_path(tmp_path, monkeypatch):
    from hw_genie.core.utils import find_pkg_root

    app = tmp_path / "app"
    module_file = app / "hw_genie" / "core" / "library.py"
    module_file.parent.mkdir(parents=True)
    module_file.write_text("", encoding="utf-8")
    assert find_pkg_root(str(module_file)) == str(app)

    monkeypatch.setattr(library, "PKG_ROOT", str(app))
    assert library.cache_path() == app / "data" / "library.json"


def test_resync_with_new_index_urls_keeps_saved_locale():
    lib_raw = _gzip_json(_sample_lib())
    locale_raw = _gzip_json(_sample_locale())
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.deadbeef.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.cafebabe.json.gz"
    lib_index = {
        "lib.json.gz": {
            "path": "lib.0001.json.gz",
            "size": len(lib_raw),
            "md5": hashlib.md5(lib_raw).hexdigest(),
        }
    }
    ja_index = {
        "ja.json.gz": {
            "path": "ja.0002.json.gz",
            "size": len(locale_raw),
            "md5": hashlib.md5(locale_raw).hexdigest(),
        }
    }
    resources = {
        lib_index_url: _gzip_json(lib_index),
        locales_index_url: _gzip_json(ja_index),
        "https://cdn.example.test/wb/lib/lib.0001.json.gz": lib_raw,
        "https://cdn.example.test/wb/locales/ja.0002.json.gz": locale_raw,
    }
    save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="ja",
        source={
            "lib_index_url": "https://old.example.test/lib/index.json.gz",
            "locales_index_url": "https://old.example.test/locales/index.json.gz",
            "locale": "ja",
        },
    )

    info = sync_library(
        lib_index_url=lib_index_url,
        locales_index_url=locales_index_url,
        fetch=lambda url: resources[url],
    )
    assert info.locale == "ja"
    assert info.name("hero", 17) == "Mojo"


def test_resync_saved_files_rejects_locale_change_without_files():
    _seed_cache()
    save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="en",
        source={"lib_file": "/tmp/lib.json", "locale_file": "/tmp/en.json", "locale": "en"},
    )
    with pytest.raises(LibraryError, match="requires --lib-file and --locale-file"):
        sync_library(locale="ja")


def test_runner_and_fates_wish_reward_labels_resolve_cached_names():
    from hw_genie.commands.fates_wish import _format_reward_dict
    from hw_genie.runner import _reward_note_lines

    _seed_cache()
    note = "\n".join(_reward_note_lines({"consumable:513": 2, "coin:1": 3}))
    assert "Titan Upgrade Chest x2" in note
    assert "Arena coin x3" in note
    assert _format_reward_dict({"consumable:513": 2}) == "Titan Upgrade Chest x2"

# --- 異常系・境界値 ---


def test_load_library_rejects_bool_version_and_filters_bool_source(tmp_path):
    version_path = tmp_path / "bool-version.json"
    version_path.write_text(json.dumps({"version": True, "names": {}}), encoding="utf-8")
    assert load_library(version_path) is None

    source_path = tmp_path / "bool-source.json"
    source_path.write_text(
        json.dumps(
            {
                "version": 1,
                "names": {"hero": {"1": "Aurora"}},
                "source": {
                    "locale": True,
                    "lib_file": "lib.json",
                    "retries": 3,
                    "ok": 1.5,
                },
            }
        ),
        encoding="utf-8",
    )
    info = load_library(source_path)
    assert info is not None
    assert info.source == {"lib_file": "lib.json", "retries": "3", "ok": "1.5"}


def test_load_library_ignores_deeply_nested_cache(tmp_path, caplog):
    path = tmp_path / "library.json"
    path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert load_library(path) is None
    assert any("library cache" in record.message for record in caplog.records)


def test_load_cached_source_ignores_deeply_nested_cache(caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert library._load_cached_source() == {}


def test_load_library_handles_json_recursion_error(tmp_path, monkeypatch, caplog):
    path = tmp_path / "library.json"
    path.write_text('{"version": 1, "names": {}}', encoding="utf-8")

    def raise_recursion_error(*args, **kwargs):
        raise RecursionError("too deeply nested")

    monkeypatch.setattr(library.json, "loads", raise_recursion_error)
    with caplog.at_level("WARNING"):
        assert load_library(path) is None
    assert any("library cache could not be read" in record.message for record in caplog.records)


def test_load_cached_source_handles_json_recursion_error(monkeypatch, caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 1, "names": {}}', encoding="utf-8")

    def raise_recursion_error(*args, **kwargs):
        raise RecursionError("too deeply nested")

    monkeypatch.setattr(library.json, "loads", raise_recursion_error)
    with caplog.at_level("WARNING"):
        assert library._load_cached_source() == {}
    assert any(
        "library cache source could not be read" in record.message for record in caplog.records
    )


def test_load_library_ignores_oversized_cache(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(library, "MAX_PAYLOAD_BYTES", 20)
    path = tmp_path / "library.json"
    path.write_text('{"version": 1, "names": {}}' + " " * 100, encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert load_library(path) is None
    assert any("library cache could not be read" in record.message for record in caplog.records)


def test_load_cached_source_ignores_oversized_cache(monkeypatch, caplog):
    monkeypatch.setattr(library, "MAX_PAYLOAD_BYTES", 20)
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"source": {"locale": "en"}}' + " " * 100, encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert library._load_cached_source() == {}
    assert any(
        "library cache source could not be read" in record.message for record in caplog.records
    )


def test_load_library_warns_once_for_corrupt_cache_across_threads(caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    library.reset_cache()
    workers = 8
    barrier = threading.Barrier(workers)
    results: list[object] = []

    def worker() -> None:
        barrier.wait()
        results.append(load_library())

    with caplog.at_level("WARNING"):
        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert results == [None] * workers
    warnings = [
        record
        for record in caplog.records
        if "library cache could not be read" in record.message
    ]
    assert len(warnings) == 1


def test_sync_library_from_files_rejects_invalid_path(tmp_path):
    with pytest.raises(LibraryError, match="invalid lib-file"):
        sync_library_from_files("bad\0path", tmp_path / "en.json")


def test_parse_json_object_rejects_non_object(tmp_path):
    for raw in (b"[]", b"null", b'"text"', b"123"):
        with pytest.raises(LibraryError, match="not a JSON object"):
            library._parse_json_object(raw, "payload")


def test_http_get_wraps_http_error(monkeypatch):
    class ErrorResponse(_FakeResponse):
        def raise_for_status(self) -> None:
            raise library.requests.HTTPError("404 Not Found")

    monkeypatch.setattr(library.requests, "get", lambda *args, **kwargs: ErrorResponse(b""))
    with pytest.raises(LibraryError, match="failed to fetch"):
        library._http_get("https://cdn.example.test/lib/index.json.gz")


def test_http_get_hints_outdated_url_on_403(monkeypatch):
    class ForbiddenResponse(_FakeResponse):
        def raise_for_status(self) -> None:
            response = MagicMock(status_code=403)
            raise library.requests.HTTPError("403 Client Error", response=response)

    monkeypatch.setattr(library.requests, "get", lambda *args, **kwargs: ForbiddenResponse(b""))
    with pytest.raises(LibraryError, match="The index URL may be outdated") as exc_info:
        library._http_get("https://cdn.example.test/lib/index.json.gz")
    assert "NXFlashVars.index_url" in str(exc_info.value)
    assert "saved index URL" not in str(exc_info.value)


def test_http_get_wraps_request_exception(monkeypatch):
    def raise_request_error(*args, **kwargs):
        raise library.requests.ConnectionError("network down")

    monkeypatch.setattr(library.requests, "get", raise_request_error)
    with pytest.raises(LibraryError, match="failed to fetch"):
        library._http_get("https://cdn.example.test/lib/index.json.gz")


def test_sync_library_rejects_index_and_file_together(tmp_path):
    with pytest.raises(LibraryError, match="either index URLs or files"):
        sync_library(
            lib_index_url="https://cdn.example.test/lib/index.json.gz",
            locales_index_url="https://cdn.example.test/locales/index.json.gz",
            lib_file=str(tmp_path / "lib.json"),
            locale_file=str(tmp_path / "en.json"),
        )


def test_resync_saved_source_missing_one_index_url_fails():
    save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="en",
        source={"lib_index_url": "https://cdn.example.test/lib/index.json.gz"},
    )
    with pytest.raises(LibraryError, match="No library source"):
        sync_library()


def test_resync_saved_index_source_allows_explicit_locale_override():
    lib_raw = _gzip_json(_sample_lib())
    locale_raw = _gzip_json(_sample_locale())
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.deadbeef.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.cafebabe.json.gz"
    lib_index = {
        "lib.json.gz": {
            "path": "lib.0001.json.gz",
            "size": len(lib_raw),
            "md5": hashlib.md5(lib_raw).hexdigest(),
        }
    }
    locales_index = {
        "en.json.gz": {
            "path": "en.0001.json.gz",
            "size": len(locale_raw),
            "md5": hashlib.md5(locale_raw).hexdigest(),
        },
        "ja.json.gz": {
            "path": "ja.0002.json.gz",
            "size": len(locale_raw),
            "md5": hashlib.md5(locale_raw).hexdigest(),
        },
    }
    resources = {
        lib_index_url: _gzip_json(lib_index),
        locales_index_url: _gzip_json(locales_index),
        "https://cdn.example.test/wb/lib/lib.0001.json.gz": lib_raw,
        "https://cdn.example.test/wb/locales/en.0001.json.gz": locale_raw,
        "https://cdn.example.test/wb/locales/ja.0002.json.gz": locale_raw,
    }
    calls: list[str] = []

    def fake_fetch(url: str) -> bytes:
        calls.append(url)
        return resources[url]

    save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="en",
        source={
            "lib_index_url": lib_index_url,
            "locales_index_url": locales_index_url,
            "locale": "en",
        },
    )

    info = sync_library(locale="ja", fetch=fake_fetch)

    assert info.locale == "ja"
    assert "https://cdn.example.test/wb/locales/ja.0002.json.gz" in calls
    assert "https://cdn.example.test/wb/locales/en.0001.json.gz" not in calls


def test_resync_saved_file_source_without_locale_rejects_locale_change(tmp_path):
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "en.json"
    lib_path.write_text(json.dumps(_sample_lib()), encoding="utf-8")
    locale_path.write_text(json.dumps(_sample_locale()), encoding="utf-8")
    save_library(
        build_names(_sample_lib(), _sample_locale()),
        locale="en",
        source={"lib_file": str(lib_path), "locale_file": str(locale_path)},
    )
    with pytest.raises(LibraryError, match="requires --lib-file and --locale-file"):
        sync_library(locale="ja")


# --- 表示統合（キャッシュあり / フォールバック） ---


def test_run_inventory_aligns_fullwidth_library_labels(capsys):
    from hw_genie.core.utils import display_width, pad

    _seed_cache()
    save_library(
        {"gear": {"1": "剣", "2": "ABC"}},
        locale="ja",
        source={},
    )
    client = MagicMock()
    res = MagicMock()
    res.is_success = True
    res.detail = {"response": {"gear": {"1": 5, "2": 3}}}
    client.call.return_value = res

    run_inventory(client, show_all=True)

    out = capsys.readouterr().out
    labels = ["剣 (libId 1)", "ABC (libId 2)"]
    width = max(display_width(label) for label in labels)
    assert f"  {pad(labels[0], width)} : 5" in out
    assert f"  {pad(labels[1], width)} : 3" in out


def test_team_display_formatters_resolve_library_names():
    from hw_genie.commands import arena as arena_mod
    from hw_genie.commands import asgard_raid as asgard_mod
    from hw_genie.commands import challenge as challenge_mod
    from hw_genie.commands import invasion as invasion_mod
    from hw_genie.commands import toe_live as toe_mod

    _seed_cache()
    arena_team = arena_mod.ArenaTeam(
        heroes=[17, 4000],
        pet=6000,
        favor={17: 6000},
        banners=[1],
    )
    assert arena_mod._format_team(arena_team) == (
        "heroes [17 (Mojo), 4000 (Sigurd)], pet 6000 (Fenris), "
        "banner 1 (War Flag of Fervor), favor 17 (Mojo)->6000 (Fenris)"
    )
    assert arena_mod._format_heroes_summary("17,4000,9999") == "17 (Mojo),4000 (Sigurd),9999"

    asgard_team = asgard_mod.AsgardTeam(
        boss=asgard_mod.BOSS_OSH,
        slot=1,
        heroes=(17, 4000),
        pet=6000,
        favor={17: 6000},
    )
    assert asgard_mod.format_team(asgard_team) == (
        "heroes=[17 (Mojo), 4000 (Sigurd)] pet=6000 (Fenris) "
        "favor=17 (Mojo)=6000 (Fenris)"
    )

    assert challenge_mod._format_team_ids((17, 9999)) == "17 (Mojo), 9999"
    assert challenge_mod._format_team_list([17, 9999]) == "[17 (Mojo), 9999]"
    assert invasion_mod._format_team_ids((17, 9999)) == "17 (Mojo),9999"
    assert toe_mod._format_team_ids([17, 9999]) == "17 (Mojo), 9999"

def test_failed_index_sync_keeps_existing_cache_bytes_unchanged():
    _seed_cache()
    path = library.cache_path()
    before = path.read_bytes()
    lib_index_url = "https://cdn.example.test/wb/lib/index.lib.1.json.gz"
    locales_index_url = "https://cdn.example.test/wb/locales/index.locales.1.json.gz"
    lib_raw = _gzip_json(_sample_lib())
    locale_raw = _gzip_json(_sample_locale())
    resources = {
        lib_index_url: _gzip_json(
            {
                "lib.json.gz": {
                    "path": "lib.json.gz",
                    "size": len(lib_raw),
                    "md5": "0" * 32,
                }
            }
        ),
        locales_index_url: _gzip_json(
            {
                "en.json.gz": {
                    "path": "en.json.gz",
                    "size": len(locale_raw),
                    "md5": hashlib.md5(locale_raw).hexdigest(),
                }
            }
        ),
        "https://cdn.example.test/wb/lib/lib.json.gz": lib_raw,
    }

    with pytest.raises(LibraryError, match="md5 mismatch"):
        sync_library_from_index(
            lib_index_url, locales_index_url, fetch=lambda url: resources[url]
        )
    assert path.read_bytes() == before

    def failing_fetch(url: str) -> bytes:
        raise LibraryError(f"failed to fetch {url}: boom")

    with pytest.raises(LibraryError, match="failed to fetch"):
        sync_library_from_index(lib_index_url, locales_index_url, fetch=failing_fetch)
    assert path.read_bytes() == before
    assert load_library().name("hero", 17) == "Mojo"


def test_load_library_missing_cache_is_silent(caplog):
    with caplog.at_level("WARNING"):
        assert load_library() is None
    assert caplog.records == []


def test_load_library_stat_oserror_warns_once(monkeypatch, caplog):
    import hw_genie.core.library as lib

    calls: list[object] = []

    def failing_stat(self, *args, **kwargs):
        calls.append(self)
        raise PermissionError("stat denied")

    monkeypatch.setattr(lib.Path, "stat", failing_stat)
    with caplog.at_level("WARNING"):
        assert load_library() is None
        assert load_library() is None
    warnings = [
        record
        for record in caplog.records
        if "library cache could not be read" in record.message
    ]
    assert len(warnings) == 1
    assert len(calls) == 1


def test_load_library_read_oserror_warns_once(monkeypatch, caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 1, "names": {}}', encoding="utf-8")
    original_open = library.Path.open

    def failing_open(self, *args, **kwargs):
        if self == path:
            raise PermissionError("read denied")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(library.Path, "open", failing_open)
    with caplog.at_level("WARNING"):
        assert load_library() is None
        assert load_library() is None
    warnings = [
        record
        for record in caplog.records
        if "library cache could not be read" in record.message
    ]
    assert len(warnings) == 1

def test_first_sync_with_explicit_sources_is_silent_about_missing_cache(tmp_path, caplog):
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "en.json"
    lib_path.write_text(json.dumps(_sample_lib()), encoding="utf-8")
    locale_path.write_text(json.dumps(_sample_locale()), encoding="utf-8")

    with caplog.at_level("WARNING"):
        with pytest.raises(LibraryError, match="No library source"):
            sync_library()
        info = sync_library(lib_file=str(lib_path), locale_file=str(locale_path))

    assert info.name("hero", 17) == "Mojo"
    assert not [
        record
        for record in caplog.records
        if "library cache source could not be read" in record.message
    ]


def test_load_library_missing_file_race_is_silent(monkeypatch, caplog):
    path = library.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 1, "names": {}}', encoding="utf-8")
    original_open = library.Path.open

    def missing_open(self, *args, **kwargs):
        if self == path:
            raise FileNotFoundError("disappeared")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(library.Path, "open", missing_open)
    with caplog.at_level("WARNING"):
        assert load_library() is None
    assert caplog.records == []


def test_failed_local_file_sync_keeps_existing_cache_bytes(tmp_path):
    _seed_cache()
    path = library.cache_path()
    before = path.read_bytes()
    lib_path = tmp_path / "lib.json"
    locale_path = tmp_path / "en.json"
    lib_path.write_text("{broken", encoding="utf-8")
    locale_path.write_text(json.dumps(_sample_locale()), encoding="utf-8")

    with pytest.raises(LibraryError, match="failed to parse"):
        sync_library_from_files(lib_path, locale_path)
    assert path.read_bytes() == before

    with pytest.raises(LibraryError, match="failed to read"):
        sync_library_from_files(tmp_path / "missing-lib.json", locale_path)
    assert path.read_bytes() == before
    assert load_library().name("hero", 17) == "Mojo"
