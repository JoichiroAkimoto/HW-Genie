"""ゲームマスタ（Library ID）の取得・キャッシュ・名称解決。

Hero Wars のアイテム名・ヒーロー名・スキル名などは RPC 応答ではなく、
ゲームクライアントが CDN から取得する ``lib.json`` と locale JSON に
分かれて格納されている。lib 側は ID ごとのメタデータ（``nameLocaleId`` 等）を
持ち、表示名は locale 側の ``LIB_*_NAME_*`` キーで解決する。

このモジュールは index JSON から ``lib.json.gz`` / ``<locale>.json.gz`` を
取得して必要な名前だけを正規化し、``data/library.json`` にキャッシュする。
API 呼び出しや CLI 表示ではキャッシュを読み、未登録 ID は ``None`` を返して
呼び出し側で ID 表示（``libId N``）へフォールバックさせる。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from hw_genie.core.utils import PKG_ROOT

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1

# 入力サイズの上限（壊れたキャッシュや gzip bomb で CLI 全体を落とさない）
_MAX_GZIP_LAYERS = 3
MAX_PAYLOAD_BYTES = 128 * 1024 * 1024
MAX_HTTP_RESPONSE_BYTES = 64 * 1024 * 1024
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SAFE_RELATIVE_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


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
        if canonical == "pet":
            # "pet" キーを持たないキャッシュでは統合 "hero" マップへフォールバック
            entries = self.names.get("pet") or self.names.get("hero")
        elif canonical == "heroMaster":
            # "heroMaster" キーを持たないキャッシュでは統合 "hero" マップへフォールバック
            entries = self.names.get("heroMaster") or self.names.get("hero")
        else:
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
    "pet": "pet",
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
    "gear": "LIB_GEAR_NAME_",
    "scroll": "LIB_SCROLL_NAME_",
    "petGear": "LIB_PET_GEAR_NAME_",
    "ascensionGear": "LIB_ASCENSION_GEAR_NAME_",
}

_CACHE_LOCK = threading.Lock()
_cache_key: tuple[str, int | None] | None = None
_cache_info: LibraryInfo | None = None
_cache_loaded = False


def cache_path() -> Path:
    """ライブラリキャッシュ JSON のパス。"""
    return Path(PKG_ROOT) / "data" / "library.json"


def reset_cache() -> None:
    """プロセス内キャッシュをクリアする（テスト用）。"""
    global _cache_key, _cache_info, _cache_loaded
    with _CACHE_LOCK:
        _cache_key = None
        _cache_info = None
        _cache_loaded = False


def _read_limited_file(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_PAYLOAD_BYTES + 1)
    except OSError as exc:
        raise LibraryError(f"failed to read {path}: {exc}") from exc
    if len(data) > MAX_PAYLOAD_BYTES:
        raise LibraryError(f"{path}: payload exceeds {MAX_PAYLOAD_BYTES} bytes")
    return data


def _is_missing_path_error(exc: BaseException) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    return isinstance(exc, LibraryError) and isinstance(exc.__cause__, FileNotFoundError)


def load_library(path: Path | None = None) -> LibraryInfo | None:
    """ライブラリキャッシュを読み込む（未作成・破損時は ``None``）。"""
    global _cache_key, _cache_info, _cache_loaded
    target = path or cache_path()
    error_key = (str(target), None)
    with _CACHE_LOCK:
        if _cache_loaded and _cache_key == error_key:
            return _cache_info
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        error_key = (str(target), None)
        with _CACHE_LOCK:
            if _cache_loaded and _cache_key == error_key:
                return _cache_info
            logger.warning("library cache could not be read (%s); ignoring", exc)
            _cache_key = error_key
            _cache_info = None
            _cache_loaded = True
            return None
    key = (str(target), stat.st_mtime_ns)
    with _CACHE_LOCK:
        if _cache_loaded and _cache_key == key:
            return _cache_info
        try:
            raw = json.loads(_read_limited_file(target).decode("utf-8"))
        except (LibraryError, OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
            if _is_missing_path_error(exc):
                return None
            logger.warning("library cache could not be read (%s); ignoring", exc)
            _cache_key = key
            _cache_info = None
            _cache_loaded = True
            return None
        info = _parse_cache_document(raw)
        if info is None:
            logger.warning("library cache has unexpected format; ignoring")
            _cache_key = key
            _cache_info = None
            _cache_loaded = True
            return None
        _cache_key = key
        _cache_info = info
        _cache_loaded = True
        return info


def _parse_cache_document(raw: Any) -> LibraryInfo | None:
    if not isinstance(raw, dict):
        return None
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != CACHE_SCHEMA_VERSION:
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
            if isinstance(key, str)
            and isinstance(value, (str, int, float))
            and not isinstance(value, bool)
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


def id_label(category: str, item_id: int | str, *, library: LibraryInfo | None = None) -> str:
    """名前が解決できれば ``ID (名前)``、なければ ``ID`` を返す。"""
    name = resolve_name(category, item_id, library=library)
    return f"{item_id} ({name})" if name else str(item_id)


def format_reward_key(key: str) -> str:
    """``category:id`` 形式の報酬キーを名称へ解決する（未解決はキーのまま）。"""
    category, sep, raw_id = key.partition(":")
    if not sep:
        return key
    name = resolve_name(category, raw_id.strip())
    return name if name else key


def _decode_payload(data: bytes, label: str) -> bytes:
    """gzip 圧縮されていれば上限付きで展開する（未圧縮 JSON も許容）。"""
    decoded = data
    for _ in range(_MAX_GZIP_LAYERS):
        if not decoded.startswith(b"\x1f\x8b"):
            break
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(decoded)) as handle:
                out = handle.read(MAX_PAYLOAD_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise LibraryError(f"failed to decompress {label}: {exc}") from exc
        if len(out) > MAX_PAYLOAD_BYTES:
            raise LibraryError(
                f"{label}: decompressed payload exceeds {MAX_PAYLOAD_BYTES} bytes"
            )
        decoded = out
    if len(decoded) > MAX_PAYLOAD_BYTES:
        raise LibraryError(f"{label}: payload exceeds {MAX_PAYLOAD_BYTES} bytes")
    return decoded


def _parse_json_object(data: bytes, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(_decode_payload(data, label).decode("utf-8"))
    except LibraryError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise LibraryError(f"failed to parse {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LibraryError(f"{label} is not a JSON object")
    return parsed


def _http_get(url: str) -> bytes:
    try:
        with requests.get(
            url,
            timeout=60,
            headers={"Accept-Encoding": "identity"},
            stream=True,
        ) as response:
            response.raise_for_status()
            content_length_raw = response.headers.get("Content-Length")
            if content_length_raw is not None:
                try:
                    content_length = int(content_length_raw)
                except (TypeError, ValueError):
                    content_length = None
                if content_length is not None and content_length > MAX_HTTP_RESPONSE_BYTES:
                    raise LibraryError(
                        f"failed to fetch {url}: content length {content_length} exceeds "
                        f"{MAX_HTTP_RESPONSE_BYTES} bytes"
                    )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_HTTP_RESPONSE_BYTES:
                    raise LibraryError(
                        f"failed to fetch {url}: response exceeds {MAX_HTTP_RESPONSE_BYTES} bytes"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
    except LibraryError:
        raise
    except requests.HTTPError as exc:
        status = getattr(exc.response, "status_code", None)
        if status == 403:
            raise LibraryError(
                f"failed to fetch {url}: {exc}. The saved index URL may be outdated; "
                "check window.NXFlashVars.index_url on the game page and pass "
                "--lib-index-url/--locales-index-url"
            ) from exc
        raise LibraryError(f"failed to fetch {url}: {exc}") from exc
    except requests.RequestException as exc:
        raise LibraryError(f"failed to fetch {url}: {exc}") from exc


def _validate_index_url(index_url: str) -> None:
    try:
        parsed = urlsplit(index_url)
    except ValueError as exc:
        raise LibraryError(f"invalid index URL: {index_url!r}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LibraryError(f"invalid index URL: {index_url!r}")
    try:
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise LibraryError(f"invalid index URL: {index_url!r}") from exc
    if not hostname or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in parsed.netloc
    ):
        raise LibraryError(f"invalid index URL: {index_url!r}")


def _resource_url(index_url: str, path: str) -> str:
    _validate_index_url(index_url)
    parsed = urlsplit(index_url)
    try:
        relative = urlsplit(path)
    except ValueError as exc:
        raise LibraryError(f"invalid resource path: {path!r}") from exc
    if relative.scheme or relative.netloc:
        raise LibraryError(f"invalid resource path (absolute URL not allowed): {path!r}")
    if relative.query or relative.fragment:
        raise LibraryError(f"invalid resource path (query or fragment not allowed): {path!r}")
    rel_path = relative.path
    if not rel_path or not _SAFE_RELATIVE_PATH_RE.fullmatch(rel_path):
        raise LibraryError(f"invalid resource path: {path!r}")
    if any(segment in ("", ".", "..") for segment in rel_path.split("/")):
        raise LibraryError(f"invalid resource path: {path!r}")
    directory = parsed.path.rsplit("/", 1)[0] + "/"
    return urlunsplit((parsed.scheme, parsed.netloc, directory + rel_path, parsed.query, ""))


def _entry_for(index: dict[str, Any], keys: tuple[str, ...], label: str) -> dict[str, Any]:
    for key in keys:
        candidate = index.get(key)
        if isinstance(candidate, dict):
            return candidate
    raise LibraryError(f"{label} index has no entry for {keys[0]!r}")


def _validate_entry_checksums(entry: Mapping[str, Any], path: str) -> tuple[int, str]:
    expected_size = entry.get("size")
    if (
        isinstance(expected_size, bool)
        or not isinstance(expected_size, int)
        or expected_size < 0
    ):
        raise LibraryError(f"{path}: index entry has invalid size")
    expected_md5 = entry.get("md5")
    if not isinstance(expected_md5, str) or not _MD5_RE.fullmatch(expected_md5):
        raise LibraryError(f"{path}: index entry has invalid md5")
    return expected_size, expected_md5


def _fetch_indexed_resource(
    index_url: str,
    index_keys: tuple[str, ...],
    *,
    fetch: Callable[[str], bytes],
) -> dict[str, Any]:
    _validate_index_url(index_url)
    index = _parse_json_object(fetch(index_url), f"index {index_url}")
    entry = _entry_for(index, index_keys, index_url)
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        raise LibraryError(f"index entry {index_keys[0]!r} has no path")
    expected_size, expected_md5 = _validate_entry_checksums(entry, path)
    resource_url = _resource_url(index_url, path)
    raw = fetch(resource_url)
    if len(raw) != expected_size:
        raise LibraryError(
            f"{path}: size mismatch (expected {expected_size}, got {len(raw)})"
        )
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
    text = ""
    if isinstance(raw, str):
        text = raw.strip()
    elif isinstance(raw, int) and not isinstance(raw, bool):
        text = str(raw)
    if text:
        candidates = [text] if text.startswith("LIB_") else [text, f"{prefix}{text}"]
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
    # ("hero" は統合マップ、"pet" はペット専用、"heroMaster" はヒーロー専用マップ)
    hero_entries: dict[str, Any] = {}
    for section in ("hero", "titan", "pet"):
        section_entries = lib.get(section)
        if isinstance(section_entries, dict):
            hero_entries.update(section_entries)
    add_entries("hero", hero_entries, prefix="LIB_HERO_NAME_")
    add_entries("pet", lib.get("pet"), prefix="LIB_HERO_NAME_")
    add_entries("heroMaster", lib.get("hero"), prefix="LIB_HERO_NAME_")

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
    fetched_at = datetime.now(timezone.utc).isoformat()
    normalized = _normalize_names(names)
    payload = {
        "version": CACHE_SCHEMA_VERSION,
        "locale": locale,
        "fetched_at": fetched_at,
        "source": dict(source),
        "names": normalized,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd: int | None = None
    tmp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(encoded)
        os.replace(tmp_name, target)
        tmp_name = None
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise LibraryError(f"failed to write library cache {target}: {exc}") from exc
    reset_cache()
    return LibraryInfo(
        names=normalized,
        locale=locale,
        fetched_at=fetched_at,
        source=dict(source),
    )


def _load_cached_source() -> dict[str, str]:
    target = cache_path()
    try:
        raw = json.loads(_read_limited_file(target).decode("utf-8"))
    except (LibraryError, OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
        if _is_missing_path_error(exc):
            return {}
        logger.warning("library cache source could not be read (%s); ignoring", exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    source = raw.get("source")
    if not isinstance(source, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in source.items()
        if isinstance(k, str)
        and isinstance(v, (str, int, float))
        and not isinstance(v, bool)
    }


def sync_library_from_index(
    lib_index_url: str,
    locales_index_url: str,
    *,
    locale: str = "en",
    fetch: Callable[[str], bytes] = _http_get,
) -> LibraryInfo:
    """lib / locales の index URL からマスタを取得してキャッシュする。"""
    _validate_index_url(lib_index_url)
    _validate_index_url(locales_index_url)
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


def _resolve_local_path(value: str | Path, label: str) -> Path:
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise LibraryError(f"invalid {label}: {value!r} ({exc})") from exc


def sync_library_from_files(
    lib_file: str | Path,
    locale_file: str | Path,
    *,
    locale: str = "en",
) -> LibraryInfo:
    """ローカルに保存済みの lib / locale JSON（.gz 可）からキャッシュを作る。"""
    lib_path = _resolve_local_path(lib_file, "lib-file")
    locale_path = _resolve_local_path(locale_file, "locale-file")
    lib_raw = _read_limited_file(lib_path)
    locale_raw = _read_limited_file(locale_path)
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

    saved = _load_cached_source()
    saved_locale = saved.get("locale") or "en"
    effective_locale = locale or saved_locale

    if lib_file is not None and locale_file is not None:
        return sync_library_from_files(lib_file, locale_file, locale=effective_locale)

    if lib_index_url is not None or locales_index_url is not None:
        if not lib_index_url or not locales_index_url:
            raise LibraryError(
                "--lib-index-url and --locales-index-url must be specified together"
            )
        return sync_library_from_index(
            lib_index_url,
            locales_index_url,
            locale=effective_locale,
            fetch=fetch,
        )

    if saved.get("lib_index_url") and saved.get("locales_index_url"):
        return sync_library_from_index(
            saved["lib_index_url"],
            saved["locales_index_url"],
            locale=effective_locale,
            fetch=fetch,
        )
    if saved.get("lib_file") and saved.get("locale_file"):
        if locale is not None and locale != saved_locale:
            raise LibraryError(
                "changing --locale for a saved local file source requires "
                "--lib-file and --locale-file"
            )
        return sync_library_from_files(
            saved["lib_file"],
            saved["locale_file"],
            locale=effective_locale,
        )
    raise LibraryError(
        "No library source is configured. Pass --lib-index-url and --locales-index-url "
        "(or --lib-file and --locale-file) once to initialize the cache."
    )
