"""ゲームマスタ（Library ID）の取得・キャッシュ・名称解決。

Hero Wars のアイテム名・ヒーロー名・スキル名などは RPC 応答ではなく、
ゲームクライアントが CDN から取得する ``lib.json`` と locale JSON に
分かれて格納されている。lib 側は ID ごとのメタデータ（``nameLocaleId`` 等）を
持ち、表示名は locale 側の ``LIB_*_NAME_*`` キーで解決する。

このモジュールは index JSON から ``lib.json.gz`` / ``<locale>.json.gz`` を
取得して必要な名前だけを正規化し、``data/library.json`` にキャッシュする。
API 呼び出しや CLI 表示ではキャッシュを読み、未登録 ID は ``None`` を返して
呼び出し側で従来の ID 表示へフォールバックさせる。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1

# 入力の最低限の形（壊れたキャッシュで CLI 全体を落とさない）
_MAX_GZIP_LAYERS = 3


class LibraryError(Exception):
    """ライブラリの取得・解析・キャッシュに失敗したことを表す。"""


@dataclass(frozen=True)
class LibraryInfo:
    """キャッシュ済みの名称マップと取得元メタデータ。"""

    names: dict[str, dict[str, str]]
    locale: str
    fetched_at: str
    source: dict[str, str]

    def name(self, category: str, item_id: int | str) -> str | None:
        canonical = CATEGORY_ALIASES.get(category, category)
        entries = self.names.get(canonical)
        if not entries:
            return None
        key = str(item_id).strip()
        if key.endswith(".0"):
            key = key[:-2]
        return entries.get(key)


# 報酬・在庫カテゴリ名から名称マップのキーへの対応
CATEGORY_ALIASES: dict[str, str] = {
    "fragmentHero": "hero",
    "fragmentTitan": "hero",
    "hero": "hero",
    "titan": "hero",
    "pet": "hero",
    "fragmentGear": "gear",
    "gear": "gear",
    "fragmentScroll": "scroll",
    "scroll": "scroll",
    "fragmentArtifact": "artifact",
    "artifact": "artifact",
    "fragmentTitanArtifact": "titanArtifact",
    "titanArtifact": "titanArtifact",
    "consumable": "consumable",
    "coin": "coin",
    "petGear": "petGear",
    "ascensionGear": "ascensionGear",
    "pseudo": "pseudo",
    "shop": "shop",
    "mission": "mission",
    "skill": "skill",
    "banner": "banner",
}

# 在庫カテゴリごとの locale キーの接頭辞（フォールバック用）
_INVENTORY_PREFIXES: dict[str, str] = {
    "consumable": "LIB_CONSUMABLE_NAME_",
    "gear": "LIB_GEAR_NAME_",
    "scroll": "LIB_SCROLL_NAME_",
    "coin": "LIB_COIN_NAME_",
    "petGear": "LIB_PET_GEAR_NAME_",
    "ascensionGear": "LIB_ASCENSION_GEAR_NAME_",
}

_CACHE_LOCK = threading.Lock()
_cache_key: tuple[str, int] | None = None
_cache_info: LibraryInfo | None = None


def repo_root() -> Path:
    """リポジトリルート（``src/python/hw_genie/core/library.py`` から 4 階層上）。"""
    return Path(__file__).resolve().parents[4]


def cache_path() -> Path:
    """ライブラリキャッシュ JSON のパス。"""
    return repo_root() / "data" / "library.json"


def reset_cache() -> None:
    """プロセス内キャッシュをクリアする（テスト用）。"""
    global _cache_key, _cache_info
    with _CACHE_LOCK:
        _cache_key = None
        _cache_info = None


def load_library(path: Path | None = None) -> LibraryInfo | None:
    """ライブラリキャッシュを読み込む（未作成・破損時は ``None``）。"""
    global _cache_key, _cache_info
    target = path or cache_path()
    try:
        stat = target.stat()
    except OSError:
        return None
    try:
        key = (str(target), stat.st_mtime_ns)
    except OSError:
        return None
    with _CACHE_LOCK:
        if _cache_key == key and _cache_info is not None:
            return _cache_info
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("library cache could not be read (%s); ignoring", exc)
        return None
    info = _parse_cache_document(raw)
    if info is None:
        logger.warning("library cache has unexpected format; ignoring")
        return None
    with _CACHE_LOCK:
        _cache_key = key
        _cache_info = info
    return info


def _parse_cache_document(raw: Any) -> LibraryInfo | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != CACHE_SCHEMA_VERSION:
        return None
    names_raw = raw.get("names")
    if not isinstance(names_raw, dict):
        return None
    names: dict[str, dict[str, str]] = {}
    for category, entries in names_raw.items():
        if not isinstance(category, str) or not isinstance(entries, dict):
            return None
        clean: dict[str, str] = {}
        for key, value in entries.items():
            if isinstance(key, str) and isinstance(value, str) and value:
                clean[key] = value
        names[category] = clean
    locale = raw.get("locale")
    fetched_at = raw.get("fetched_at")
    source_raw = raw.get("source")
    source: dict[str, str] = {}
    if isinstance(source_raw, dict):
        source = {
            str(key): str(value)
            for key, value in source_raw.items()
            if isinstance(key, str) and isinstance(value, (str, int, float))
        }
    if not isinstance(locale, str):
        locale = "en"
    if not isinstance(fetched_at, str):
        fetched_at = ""
    return LibraryInfo(names=names, locale=locale, fetched_at=fetched_at, source=source)


def resolve_name(category: str, item_id: int | str, *, library: LibraryInfo | None = None) -> str | None:
    """カテゴリと ID から表示名を返す（未登録・キャッシュなしは ``None``）。"""
    info = library if library is not None else load_library()
    if info is None:
        return None
    return info.name(category, item_id)


def label_for(category: str, item_id: int | str, *, library: LibraryInfo | None = None) -> str:
    """名前が解決できれば ``名前 (libId N)``、なければ ``libId N`` を返す。"""
    name = resolve_name(category, item_id, library=library)
    return f"{name} (libId {item_id})" if name else f"libId {item_id}"


def _decode_payload(data: bytes, label: str) -> bytes:
    """gzip 圧縮されていれば展開する（未圧縮 JSON も許容）。"""
    decoded = data
    for _ in range(_MAX_GZIP_LAYERS):
        if not decoded.startswith(b"\x1f\x8b"):
            break
        try:
            decoded = gzip.decompress(decoded)
        except OSError as exc:
            raise LibraryError(f"failed to decompress {label}: {exc}") from exc
    return decoded


def _parse_json_object(data: bytes, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(_decode_payload(data, label).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise LibraryError(f"failed to parse {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LibraryError(f"{label} is not a JSON object")
    return parsed


def _http_get(url: str) -> bytes:
    try:
        response = requests.get(url, timeout=60, headers={"Accept-Encoding": "identity"})
        response.raise_for_status()
    except requests.RequestException as exc:
        raise LibraryError(f"failed to fetch {url}: {exc}") from exc
    return response.content


def _resource_url(index_url: str, path: str) -> str:
    parsed = urlsplit(index_url)
    directory = parsed.path.rsplit("/", 1)[0] + "/"
    base = urlunsplit((parsed.scheme, parsed.netloc, directory, "", ""))
    resolved = urljoin(base, path)
    if parsed.query and "?" not in resolved:
        resolved = f"{resolved}?{parsed.query}"
    return resolved


def _entry_for(index: dict[str, Any], keys: tuple[str, ...], label: str) -> dict[str, Any]:
    for key in keys:
        candidate = index.get(key)
        if isinstance(candidate, dict):
            return candidate
    raise LibraryError(f"{label} index has no entry for {keys[0]!r}")


def _fetch_indexed_resource(
    index_url: str,
    index_keys: tuple[str, ...],
    *,
    fetch: Callable[[str], bytes],
) -> dict[str, Any]:
    index = _parse_json_object(fetch(index_url), f"index {index_url}")
    entry = _entry_for(index, index_keys, index_url)
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        raise LibraryError(f"index entry {index_keys[0]!r} has no path")
    resource_url = _resource_url(index_url, path)
    raw = fetch(resource_url)
    expected_size = entry.get("size")
    if isinstance(expected_size, int) and expected_size >= 0 and len(raw) != expected_size:
        raise LibraryError(
            f"{path}: size mismatch (expected {expected_size}, got {len(raw)})"
        )
    expected_md5 = entry.get("md5")
    if isinstance(expected_md5, str) and expected_md5:
        actual_md5 = hashlib.md5(raw).hexdigest()
        if actual_md5.lower() != expected_md5.lower():
            raise LibraryError(
                f"{path}: md5 mismatch (expected {expected_md5}, got {actual_md5})"
            )
    return _parse_json_object(raw, path)


def _resolve_locale_key(
    entry: Mapping[str, Any],
    *,
    id_field: str,
    prefix: str,
    item_id: str,
    locale_map: Mapping[str, Any],
) -> str | None:
    """エントリの任意フィールド（nameLocaleId 等）→ prefix+id の順で名称を解決する。"""
    raw = entry.get(id_field)
    if isinstance(raw, str) and raw:
        candidates = [raw] if raw.startswith("LIB_") else [raw, f"{prefix}{raw}"]
        for candidate in candidates:
            value = locale_map.get(candidate)
            if isinstance(value, str) and value:
                return value
    value = locale_map.get(f"{prefix}{item_id}")
    return value if isinstance(value, str) and value else None


def build_names(lib: Mapping[str, Any], locale_map: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """lib.json と locale JSON からカテゴリ別の ID→名称マップを構築する。"""
    names: dict[str, dict[str, str]] = {}

    def add(category: str, item_id: Any, name: str | None) -> None:
        if name is None:
            return
        key = str(item_id).strip()
        if key:
            names.setdefault(category, {})[key] = name

    def add_entries(
        category: str,
        entries: Any,
        *,
        prefix: str,
        id_field: str | None = None,
    ) -> None:
        if not isinstance(entries, dict):
            return
        for raw_id, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            item_id = str(raw_id)
            if id_field is not None:
                name = _resolve_locale_key(
                    entry,
                    id_field=id_field,
                    prefix=prefix,
                    item_id=item_id,
                    locale_map=locale_map,
                )
            else:
                value = locale_map.get(f"{prefix}{item_id}")
                name = value if isinstance(value, str) and value else None
            add(category, item_id, name)

    # ヒーロー・タイタン・ペットはすべて LIB_HERO_NAME_<id> を使う
    hero_entries: dict[str, Any] = {}
    for section in ("hero", "titan", "pet"):
        section_entries = lib.get(section)
        if isinstance(section_entries, dict):
            hero_entries.update(section_entries)
    add_entries("hero", hero_entries, prefix="LIB_HERO_NAME_")

    add_entries("skill", lib.get("skill"), prefix="LIB_SKILL_")
    add_entries("shop", lib.get("shop"), prefix="LIB_SHOP_NAME_", id_field="name_localeKey")
    add_entries("mission", lib.get("mission"), prefix="LIB_MISSION_NAME_")

    artifact = lib.get("artifact")
    if isinstance(artifact, dict):
        add_entries("artifact", artifact.get("id"), prefix="LIB_ARTIFACT_NAME_")
    titan_artifact = lib.get("titanArtifact")
    if isinstance(titan_artifact, dict):
        add_entries("titanArtifact", titan_artifact.get("id"), prefix="LIB_TITAN_ARTIFACT_NAME_")
    add_entries("banner", lib.get("banner"), prefix="LIB_BANNER_NAME_")

    inventory = lib.get("inventoryItem")
    if isinstance(inventory, dict):
        add_entries(
            "consumable",
            inventory.get("consumable"),
            prefix="LIB_CONSUMABLE_NAME_",
            id_field="nameLocaleId",
        )
        add_entries(
            "coin",
            inventory.get("coin"),
            prefix="LIB_COIN_NAME_",
            id_field="name_localeKey",
        )
        for category in ("gear", "scroll", "petGear", "ascensionGear"):
            add_entries(category, inventory.get(category), prefix=_INVENTORY_PREFIXES[category])
        pseudo = inventory.get("pseudo")
        if isinstance(pseudo, dict):
            for raw_id, entry in pseudo.items():
                if not isinstance(entry, dict):
                    continue
                const_name = entry.get("constName")
                if isinstance(const_name, str) and const_name:
                    value = locale_map.get(f"LIB_PSEUDO_{const_name}")
                    if isinstance(value, str) and value:
                        add("pseudo", raw_id, value)

    return names


def _normalize_names(raw: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for category, entries in raw.items():
        if not isinstance(category, str) or not isinstance(entries, dict):
            continue
        result[category] = {
            str(key): value
            for key, value in entries.items()
            if isinstance(value, str) and value
        }
    return result


def save_library(
    names: Mapping[str, Any],
    *,
    locale: str,
    source: Mapping[str, str],
    path: Path | None = None,
) -> LibraryInfo:
    """名称マップをキャッシュへアトミックに保存する。"""
    target = path or cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fetched_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "version": CACHE_SCHEMA_VERSION,
        "locale": locale,
        "fetched_at": fetched_at,
        "source": dict(source),
        "names": _normalize_names(names),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(tmp_name, target)
    except OSError as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise LibraryError(f"failed to write library cache {target}: {exc}") from exc
    reset_cache()
    return LibraryInfo(
        names=_normalize_names(names),
        locale=locale,
        fetched_at=fetched_at,
        source=dict(source),
    )


def _load_cached_source() -> dict[str, str]:
    target = cache_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    source = raw.get("source")
    if not isinstance(source, dict):
        return {}
    return {str(k): str(v) for k, v in source.items() if isinstance(v, (str, int, float))}


def sync_library_from_index(
    lib_index_url: str,
    locales_index_url: str,
    *,
    locale: str = "en",
    fetch: Callable[[str], bytes] = _http_get,
) -> LibraryInfo:
    """lib / locales の index URL からマスタを取得してキャッシュする。"""
    lib_data = _fetch_indexed_resource(
        lib_index_url,
        ("lib.json.gz", "lib.json"),
        fetch=fetch,
    )
    locale_data = _fetch_indexed_resource(
        locales_index_url,
        (f"{locale}.json.gz", f"{locale}.json"),
        fetch=fetch,
    )
    names = build_names(lib_data, locale_data)
    return save_library(
        names,
        locale=locale,
        source={
            "lib_index_url": lib_index_url,
            "locales_index_url": locales_index_url,
            "locale": locale,
        },
    )


def sync_library_from_files(
    lib_file: str | Path,
    locale_file: str | Path,
    *,
    locale: str = "en",
) -> LibraryInfo:
    """ローカルに保存済みの lib / locale JSON（.gz 可）からキャッシュを作る。"""
    lib_path = Path(lib_file).expanduser().resolve()
    locale_path = Path(locale_file).expanduser().resolve()
    try:
        lib_raw = lib_path.read_bytes()
    except OSError as exc:
        raise LibraryError(f"failed to read {lib_path}: {exc}") from exc
    try:
        locale_raw = locale_path.read_bytes()
    except OSError as exc:
        raise LibraryError(f"failed to read {locale_path}: {exc}") from exc
    lib_data = _parse_json_object(lib_raw, str(lib_path))
    locale_data = _parse_json_object(locale_raw, str(locale_path))
    names = build_names(lib_data, locale_data)
    return save_library(
        names,
        locale=locale,
        source={
            "lib_file": str(lib_path),
            "locale_file": str(locale_path),
            "locale": locale,
        },
    )


def sync_library(
    *,
    lib_index_url: str | None = None,
    locales_index_url: str | None = None,
    locale: str | None = None,
    lib_file: str | None = None,
    locale_file: str | None = None,
    fetch: Callable[[str], bytes] = _http_get,
) -> LibraryInfo:
    """マスタを取得してキャッシュを更新する。

    引数省略時は前回保存した source（index URL またはファイルパス）を再利用する。
    """
    if (lib_file is not None) != (locale_file is not None):
        raise LibraryError("--lib-file and --locale-file must be specified together")
    if (lib_file is not None) and (lib_index_url is not None or locales_index_url is not None):
        raise LibraryError("use either index URLs or files, not both")

    if lib_file is not None and locale_file is not None:
        return sync_library_from_files(lib_file, locale_file, locale=locale or "en")

    if lib_index_url is not None or locales_index_url is not None:
        if not lib_index_url or not locales_index_url:
            raise LibraryError(
                "--lib-index-url and --locales-index-url must be specified together"
            )
        return sync_library_from_index(
            lib_index_url,
            locales_index_url,
            locale=locale or "en",
            fetch=fetch,
        )

    saved = _load_cached_source()
    saved_locale = locale or saved.get("locale") or "en"
    if saved.get("lib_index_url") and saved.get("locales_index_url"):
        return sync_library_from_index(
            saved["lib_index_url"],
            saved["locales_index_url"],
            locale=saved_locale,
            fetch=fetch,
        )
    if saved.get("lib_file") and saved.get("locale_file"):
        return sync_library_from_files(
            saved["lib_file"],
            saved["locale_file"],
            locale=saved_locale,
        )
    raise LibraryError(
        "No library source is configured. Pass --lib-index-url and --locales-index-url "
        "(or --lib-file and --locale-file) once to initialize the cache."
    )
