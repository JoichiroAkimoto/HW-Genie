"""Web Gift link catalog: source fetchers, normalizers, merging, and retention.

External gift links are collected from the official community API, Solfors
(Next.js RSC payload), and auxiliary aggregators (levvvel / hw-simulator).
Records are merged by ``(platform, gift_id)`` with the official API taking
precedence, stored in ``web_gift`` / ``web_gift_claim``, and served to the
userscript via the auth server.

Design notes:
- All timestamps are handled as naive UTC for SQLite parity (matching
  ``core/run_log.py``) and serialized as ISO-8601 ``...Z`` at API boundaries.
- Network failures for one source are warnings; other sources still update the
  catalog.
- Retention runs in a separate best-effort transaction (``_wal_io_lock`` +
  ``get_write_session_local`` + ``retry_on_wal_contention``), so pruning can
  never abort a sync or result write.
"""

from __future__ import annotations

import html as html_module
import json
import logging
import os
import re
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from collections.abc import Iterable
from typing import Any, Callable

import requests

from . import database as _database
from .database import (
    Account,
    WebGift,
    WebGiftClaim,
    _wal_io_lock,
    retry_on_transient_db_error,
    retry_on_wal_contention,
)

logger = logging.getLogger(__name__)

COMMUNITY_API_URL = "https://community.hero-wars.com/api/posts/published?page={page}"
SOLFORS_URL = "https://www.solfors.com/"
LEVVVEL_URL = "https://levvvel.com/hero-wars/free-gifts/"
HW_SIMULATOR_URL = "https://hw-simulator.com/guide/gifts"

DEFAULT_COMMUNITY_PAGES = 3
HTTP_TIMEOUT_SECONDS = 15
REQUEST_INTERVAL_SECONDS = 0.3
USER_AGENT = "HW-Genie/1.0 (+https://github.com/JoichiroAkimoto/HW-Genie)"

CLAIM_STATUSES = ("claimed", "expired", "already", "error")
TERMINAL_CLAIM_STATUSES = ("claimed", "expired", "already")
MAX_ERROR_ATTEMPTS = 3
UNKNOWN_REWARD_LABEL = "内容未確認"

SOURCE_PRIORITY = {
    "community": 0,
    "solfors": 1,
    "levvvel": 2,
    "hw_simulator": 3,
    "observe": 4,
}

_MONTHS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_UNTIL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:until|till|through|thru|by|expires?)\b[^\n]{0,100}?\b"
    r"(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,)?\s*(?:at\s+)?(?P<hour>\d{1,2})"
    r"(?::(?P<minute>\d{2}))?\s*(?P<ampm>AM|PM)?\s*UTC",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?<!not )(?:works?|valid|expires?)\s+(?:for\s+)?(\d+)\s*hours?",
    re.IGNORECASE,
)
_ANY_GIFT_ID_RE = re.compile(r"gift_id=([^\s\"'<>&#]+)")
_HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.IGNORECASE)

GIFT_URL_MAX_LENGTH = 1024
ALLOWED_GIFT_URL_HOSTS = ("www.hero-wars.com", "www.facebook.com")
PLATFORM_GIFT_HOSTS = {
    "web": "www.hero-wars.com",
    "facebook": "www.facebook.com",
}
PLATFORM_BY_HOST = {host: platform for platform, host in PLATFORM_GIFT_HOSTS.items()}
URL_TRAILING_PUNCTUATION = ".,;:!?)]}"
MAX_EXPIRY_ROLLOVER_DAYS = 180
MAX_GIFT_KEEP_DAYS = 36500
DEFAULT_GIFT_KEEP_DAYS = 7
GIFT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
GIFT_SOURCE_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
DEFAULT_NX_SOURCE = "group_posting"


def nx_source_from_url(url: str | None) -> str:
    """Return the first non-blank ``nx_source`` query value if valid.

    Query values are percent-decoded with ``urllib.parse.parse_qs`` (so ``+``
    becomes a space) and are not trimmed. Only empty or whitespace-only
    decoded values are skipped. The first non-blank decoded value is validated
    raw against ``GIFT_SOURCE_PATTERN`` (padded non-blank values fail). If it
    does not match, or no non-blank value exists, ``DEFAULT_NX_SOURCE`` is
    returned. Later duplicate ``nx_source`` values after the first non-blank
    one are not inspected.
    """
    if not url:
        return DEFAULT_NX_SOURCE
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    except ValueError:
        return DEFAULT_NX_SOURCE
    for value in query.get("nx_source", []):
        if value.strip():
            if GIFT_SOURCE_PATTERN.fullmatch(value):
                return value
            return DEFAULT_NX_SOURCE
    return DEFAULT_NX_SOURCE


def validate_gift_id(value: Any) -> str:
    """Validate a gift id (``[A-Za-z0-9_-]{1,128}``) and return it stripped."""
    if not isinstance(value, str):
        raise ValueError("gift_id must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("gift_id is required")
    if not GIFT_ID_PATTERN.fullmatch(cleaned):
        raise ValueError("gift_id must match ^[A-Za-z0-9_-]{1,128}$")
    return cleaned


def is_control_character(ch: str) -> bool:
    """True for Unicode control or format characters (Cc/Cf, including C1)."""
    return unicodedata.category(ch) in ("Cc", "Cf")


def validate_gift_source(value: Any) -> str:
    """Validate a gift source label (``[A-Za-z0-9_.:-]{1,64}``)."""
    if not isinstance(value, str):
        raise ValueError("source must be a string")
    cleaned = value.strip()
    if not GIFT_SOURCE_PATTERN.fullmatch(cleaned):
        raise ValueError("source must match ^[A-Za-z0-9_.:-]{1,64}$")
    return cleaned


def _gift_ids_from_url(parsed: urllib.parse.ParseResult, host: str) -> list[str]:
    """Extract gift ids from the ``gift_id`` query or Facebook ``payload``."""
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    values = [str(value) for value in query.get("gift_id", [])]
    if host == PLATFORM_GIFT_HOSTS["facebook"]:
        for raw_payload in query.get("payload", []):
            try:
                payload = json.loads(raw_payload)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and isinstance(payload.get("gift_id"), str):
                values.append(payload["gift_id"])
    return values


def _has_official_source_marker(url: str, platform: str) -> bool:
    """True when the gift URL carries an official ``nx_source`` marker.

    Official community / Solfors / auxiliary gift links include ``nx_source``
    in the query string (or inside the Facebook ``payload`` JSON). Requiring
    the marker before creating a new catalog row keeps arbitrary or mistyped
    ``?gift_id=...`` URLs from polluting the shared catalog.
    """
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if any(str(value).strip() for value in query.get("nx_source", [])):
        return True
    if platform == "facebook":
        for raw_payload in query.get("payload", []):
            try:
                payload = json.loads(raw_payload)
            except (TypeError, ValueError):
                continue
            if (
                isinstance(payload, dict)
                and isinstance(payload.get("nx_source"), str)
                and payload["nx_source"].strip()
            ):
                return True
    return False


def _with_nx_source(url: str, platform: str, *, default_nx_source: str) -> str:
    """Return ``url`` with exactly one non-empty ``nx_source`` marker.

    A URL whose only marker is a single non-empty ``nx_source`` is returned
    unchanged. Blank or duplicate top-level ``nx_source`` parameters are
    normalized in place (the first ``nx_source`` position is preserved), and
    for Facebook URLs an empty/whitespace ``payload`` ``nx_source`` is
    replaced with the chosen marker. A non-empty ``payload`` marker takes
    precedence so top-level duplicates are removed while the order of the
    other query parameters is preserved.
    """
    platform_key = str(platform).strip().lower()
    parsed = urllib.parse.urlparse(url)
    raw_segments = parsed.query.split("&") if parsed.query else []

    top_values: list[str] = []
    payload_entries: list[tuple[int, str, dict[str, Any]]] = []
    payload_nx_values: list[Any] = []

    for idx, segment in enumerate(raw_segments):
        key_raw, sep, raw_value = segment.partition("=")
        key = urllib.parse.unquote_plus(key_raw)
        if key == "nx_source":
            top_values.append(
                urllib.parse.unquote_plus(raw_value) if sep else ""
            )
            continue
        if platform_key == "facebook" and key == "payload":
            try:
                decoded = urllib.parse.unquote_plus(raw_value) if sep else ""
                payload_obj = json.loads(decoded)
            except (TypeError, ValueError):
                payload_obj = None
            if isinstance(payload_obj, dict) and "nx_source" in payload_obj:
                payload_nx_values.append(payload_obj.get("nx_source"))
                payload_entries.append((idx, key_raw, payload_obj))

    if len(top_values) + len(payload_nx_values) == 1:
        if top_values:
            if top_values[0].strip():
                return url
        else:
            value = payload_nx_values[0]
            if isinstance(value, str) and value.strip():
                return url

    top_marker = next(
        (value for value in top_values if value.strip()),
        None,
    )
    payload_marker = next(
        (
            value
            for value in payload_nx_values
            if isinstance(value, str) and value.strip()
        ),
        None,
    )

    modified_payloads: dict[int, dict[str, Any]] = {}
    add_top_marker: str | None = None
    if platform_key == "facebook" and payload_entries:
        chosen = payload_marker or top_marker or default_nx_source
        for position, (idx, _key_raw, payload_obj) in enumerate(payload_entries):
            current = payload_obj.get("nx_source")
            if position == 0:
                if not (
                    isinstance(current, str)
                    and current.strip()
                    and current == chosen
                ):
                    updated = dict(payload_obj)
                    updated["nx_source"] = chosen
                    modified_payloads[idx] = updated
            else:
                updated = dict(payload_obj)
                updated.pop("nx_source", None)
                modified_payloads[idx] = updated
    else:
        add_top_marker = top_marker or default_nx_source

    rebuilt: list[str] = []
    marker = (
        urllib.parse.urlencode({"nx_source": add_top_marker})
        if add_top_marker is not None
        else None
    )
    marker_added = False
    for idx, segment in enumerate(raw_segments):
        key_raw, _sep, _raw_value = segment.partition("=")
        key = urllib.parse.unquote_plus(key_raw)
        if key == "nx_source":
            if marker is not None and not marker_added:
                rebuilt.append(marker)
                marker_added = True
            continue
        if idx in modified_payloads:
            encoded_payload = urllib.parse.quote(
                json.dumps(modified_payloads[idx], separators=(",", ":")),
                safe="",
            )
            rebuilt.append(f"{key_raw}={encoded_payload}")
        else:
            rebuilt.append(segment)

    if marker is not None and not marker_added:
        rebuilt.insert(0, marker)
    query = "&".join(rebuilt)
    return urllib.parse.urlunparse(parsed._replace(query=query))


def gift_id_from_url(url: str) -> str | None:
    """Return the gift id encoded in a gift URL query or Facebook payload."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    values = _gift_ids_from_url(parsed, host)
    return values[0] if len(values) == 1 else None


def validate_gift_url(
    url: Any,
    platform: str | None = None,
    *,
    gift_id: str | None = None,
) -> str:
    """Validate a gift link URL (https + allowed host, optionally platform-bound).

    Userinfo and non-standard ports are rejected. When ``gift_id`` is given,
    the URL must contain exactly one matching gift id (from the ``gift_id``
    query parameter or Facebook ``payload`` JSON).
    Returns the validated URL or raises ``ValueError``.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url is required")
    if any(
        ch.isspace() or ch == "\\" or is_control_character(ch)
        for ch in url
    ):
        raise ValueError("url must not contain whitespace or control characters")
    cleaned = url
    if len(cleaned) > GIFT_URL_MAX_LENGTH:
        raise ValueError(f"url is too long (max {GIFT_URL_MAX_LENGTH} chars)")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("url scheme must be https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url must not contain userinfo")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("url has an invalid port") from None
    if port is not None and port != 443:
        raise ValueError("url port must be the standard https port 443")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_GIFT_URL_HOSTS:
        raise ValueError(
            "url host must be www.hero-wars.com or www.facebook.com"
        )
    if platform is not None:
        normalized = str(platform).strip().lower()
        expected_host = PLATFORM_GIFT_HOSTS.get(normalized)
        if expected_host is None:
            raise ValueError("platform must be web or facebook")
        if host != expected_host:
            raise ValueError(
                f"url host {host} does not match platform {normalized}"
            )
    if gift_id is not None:
        url_gift_ids = _gift_ids_from_url(parsed, host)
        if not url_gift_ids:
            raise ValueError("url must contain a matching gift_id parameter")
        if len(url_gift_ids) != 1 or url_gift_ids[0] != gift_id:
            raise ValueError("url gift_id does not match gift_id")
    return cleaned


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def parse_gift_datetime(value: Any) -> datetime | None:
    """Parse a timestamp from unix seconds or ISO-8601 into naive UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("$D"):
            # Solfors RSC serializes dates as "$D<ISO-8601>".
            text = text[2:]
        if not text:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            try:
                return datetime.fromtimestamp(float(text), tz=timezone.utc).replace(tzinfo=None)
            except (OverflowError, OSError, ValueError):
                return None
        normalized = text.replace("Z", "+00:00")
        try:
            return _as_naive_utc(datetime.fromisoformat(normalized))
        except ValueError:
            return None
    return None


def parse_expiry_text(
    text: str | None,
    base_time: datetime | None = None,
    *,
    duration_is_explicit: bool = True,
    already_unescaped: bool = False,
) -> tuple[datetime | None, bool]:
    """Extract an expiry from gift text.

    Returns ``(expires_at, explicit)``. ``until/till ... <Month> <day>, <time>
    UTC`` / ``expires <Month> <day>, <time> UTC`` is parsed first, then
    ``works 24 hours`` style durations relative to ``base_time``. The explicit
    flag for a duration is controlled by ``duration_is_explicit`` (default
    ``True`` for standalone parsing; parsers pass ``False`` when no
    ``created_at`` anchors the duration). When nothing is found returns
    ``(None, False)``. ``already_unescaped`` skips a second HTML entity decode
    when the caller already unescaped the source markup.
    """
    if not isinstance(text, str) or not text.strip():
        return None, False
    stripped_tags = re.sub(r"<[^>]+>", " ", text)
    cleaned = (
        stripped_tags
        if already_unescaped
        else html_module.unescape(stripped_tags)
    )

    for match in _UNTIL_RE.finditer(cleaned):
        month_name = match.group("month").lower()
        month = _MONTHS.get(month_name)
        if month is None:
            continue
        day = int(match.group("day"))
        hour = int(match.group("hour"))
        minute = int(match.group("minute") or 0)
        ampm = (match.group("ampm") or "").upper()
        if ampm == "PM" and hour < 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        if not (1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59):
            continue
        base = base_time or utcnow_naive()
        year = base.year
        for _ in range(3):
            try:
                candidate = datetime(year, month, day, hour, minute)
            except ValueError:
                candidate = None
            if candidate is not None and candidate >= base:
                if candidate - base > timedelta(days=MAX_EXPIRY_ROLLOVER_DAYS):
                    break
                return candidate, True
            year += 1

    duration = _DURATION_RE.search(cleaned)
    if duration:
        base = base_time or utcnow_naive()
        hours = int(duration.group(1))
        try:
            return base + timedelta(hours=hours), duration_is_explicit
        except (OverflowError, ValueError):
            return None, False
    return None, False


def _parse_expiry_from_parts(
    parts: list[str],
    base_time: datetime,
    *,
    duration_is_explicit: bool,
    already_unescaped: bool = False,
) -> tuple[datetime | None, bool]:
    """Return the first explicit expiry, else the first derived duration."""
    derived: datetime | None = None
    for part in parts:
        candidate, explicit = parse_expiry_text(
            part,
            base_time,
            duration_is_explicit=duration_is_explicit,
            already_unescaped=already_unescaped,
        )
        if candidate is None:
            continue
        if explicit:
            return candidate, True
        if derived is None:
            derived = candidate
    return derived, False


def _first_non_blank(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first candidate value that is not None or blank text."""
    for key in keys:
        if key not in item:
            continue
        value = item[key]
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _normalize_reward(items: Any) -> list[dict[str, Any]]:
    """Normalize a Solfors-style reward list into ``{code,name,amount}`` dicts."""
    if not isinstance(items, list):
        return []
    rewards: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            name = item.strip()
            if name:
                rewards.append({"code": None, "name": name, "amount": None})
            continue
        if not isinstance(item, dict):
            continue
        raw_code = _first_non_blank(item, ("code", "item", "id"))
        code = str(raw_code).strip() if raw_code is not None and str(raw_code).strip() else None
        raw_name = _first_non_blank(item, ("name", "title", "label"))
        name = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() else (code or "")
        if not name:
            continue
        raw_amount = _first_non_blank(item, ("amount", "count", "quantity"))
        amount: int | None = None
        if raw_amount is not None and not isinstance(raw_amount, bool):
            try:
                amount = int(raw_amount)
            except (TypeError, ValueError):
                amount = None
        rewards.append({"code": code, "name": name, "amount": amount})
    return rewards


@dataclass
class ParsedGift:
    """One gift candidate from a single source."""

    platform: str
    gift_id: str
    url: str
    source: str
    created_at: datetime | None
    expires_at: datetime
    reward: list[dict[str, Any]] = field(default_factory=list)
    title: str | None = None
    explicit_expiry: bool = False


@dataclass
class GiftRecord:
    """Merged catalog record (serializable to/from the DB)."""

    platform: str
    gift_id: str
    url: str
    source: str
    primary_source: str
    created_at: datetime | None
    expires_at: datetime
    reward: list[dict[str, Any]]
    seen_at: datetime | None = None
    reward_is_title_fallback: bool = False
    explicit_expiry: bool = False
    explicit_source: str | None = None

    def to_api(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or utcnow_naive()
        remaining = max(0, int((self.expires_at - now).total_seconds()))
        return {
            "platform": self.platform,
            "gift_id": self.gift_id,
            "url": self.url,
            "expires_at": self.expires_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
            "is_valid": self.expires_at > now,
            "remaining_seconds": remaining,
            "reward": reward_for_display(self.reward),
            "source": self.primary_source,
        }


@dataclass
class SyncResult:
    gifts: list[GiftRecord] = field(default_factory=list)
    upserted: int = 0
    pruned: int = 0
    warnings: list[str] = field(default_factory=list)
    source_counts: dict[str, int] = field(default_factory=dict)
    source_failures: dict[str, str] = field(default_factory=dict)


def reward_for_display(reward: Any) -> list[dict[str, Any]]:
    """Return a non-empty reward list for presentation (falls back to a label)."""
    normalized = _normalize_reward(reward)
    if normalized:
        return normalized
    return [{"code": None, "name": UNKNOWN_REWARD_LABEL, "amount": None}]


def format_reward(reward: Any) -> str:
    parts: list[str] = []
    for item in reward_for_display(reward):
        name = str(item.get("name") or UNKNOWN_REWARD_LABEL)
        amount = item.get("amount")
        parts.append(f"{name} x{amount}" if amount is not None else name)
    return ", ".join(parts)


def _parse_community_body_texts(body: Any) -> list[str]:
    texts: list[str] = []

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict):
            data = node.get("data")
            if isinstance(data, dict) and isinstance(data.get("text"), str):
                texts.append(data["text"])
                return
            if isinstance(node.get("text"), str):
                texts.append(node["text"])
                return
            for key in ("body", "content", "children"):
                if key in node:
                    visit(node[key])
        elif isinstance(node, str):
            texts.append(node)

    visit(body)
    return texts


def _strip_url_trailing_punctuation(url: str) -> str:
    return url.rstrip(URL_TRAILING_PUNCTUATION)


def _validated_url_gift_id(url: str, *, require_marker: bool = True) -> str | None:
    """Return the single valid gift id in an allowed gift URL, else ``None``.

    When ``require_marker`` is true, URLs without an official ``nx_source``
    marker are ignored.
    """
    try:
        validated = validate_gift_url(url)
        parsed = urllib.parse.urlparse(validated)
        host = (parsed.hostname or "").lower()
        platform = PLATFORM_BY_HOST.get(host)
        if platform is None:
            return None
        if require_marker and not _has_official_source_marker(validated, platform):
            return None
        gift_ids = _gift_ids_from_url(parsed, host)
        if len(gift_ids) != 1:
            return None
        return validate_gift_id(gift_ids[0])
    except ValueError:
        return None


def _extract_gift_url_entries(
    text: str,
    *,
    already_unescaped: bool = False,
    require_marker: bool = True,
) -> list[tuple[int, int, str]]:
    """Return unique ``(start, end, url)`` gift URL matches in ``text``."""
    unescaped = text if already_unescaped else html_module.unescape(text)
    raw_entries: list[tuple[int, int, str]] = []
    for match in _HREF_RE.finditer(unescaped):
        candidate = _strip_url_trailing_punctuation(match.group(1).strip())
        if _validated_url_gift_id(candidate, require_marker=require_marker) is None:
            continue
        raw_entries.append((match.start(), match.end(), candidate))
    for match in re.finditer(r"https://[^\s\"'<>]+", unescaped):
        candidate = _strip_url_trailing_punctuation(match.group(0))
        if _validated_url_gift_id(candidate, require_marker=require_marker) is None:
            continue
        raw_entries.append((match.start(), match.end(), candidate))
    raw_entries.sort(key=lambda entry: (entry[0], entry[1]))
    seen: set[str] = set()
    unique: list[tuple[int, int, str]] = []
    for start, end, url in raw_entries:
        if url in seen:
            continue
        seen.add(url)
        unique.append((start, end, url))
    return unique


def parse_community_posts(payload: Any, *, now: datetime | None = None) -> list[ParsedGift]:
    """Parse official community API JSON into gift candidates."""
    now = now or utcnow_naive()
    if not isinstance(payload, dict):
        return []
    posts = payload.get("data")
    if not isinstance(posts, list):
        return []
    results: list[ParsedGift] = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        attrs = post.get("attributes")
        if not isinstance(attrs, dict):
            attrs = {}
        title = attrs.get("title")
        if isinstance(title, str):
            title = html_module.unescape(re.sub(r"<[^>]+>", " ", title)).strip() or None
        else:
            title = None
        created_at = parse_gift_datetime(
            attrs.get("publication_date")
        ) or parse_gift_datetime(attrs.get("created_at"))
        texts = _parse_community_body_texts(attrs.get("body"))
        if not texts:
            for key in ("text", "content", "description"):
                if isinstance(attrs.get(key), str):
                    texts.append(attrs[key])
        combined = "\n".join(texts)
        entries = _extract_gift_url_entries(combined)
        if not entries:
            continue
        unescaped = html_module.unescape(combined)
        expiry_base = created_at or now
        for start, end, url in entries:
            parsed = urllib.parse.urlparse(url)
            try:
                gift_id = validate_gift_id(gift_id_from_url(url))
            except ValueError:
                continue
            line_start = unescaped.rfind("\n", 0, start) + 1
            line_end = unescaped.find("\n", end)
            if line_end == -1:
                line_end = len(unescaped)
            entries_on_line = [
                (entry_start, entry_end)
                for entry_start, entry_end, _entry_url in entries
                if entry_start >= line_start and entry_end <= line_end
            ]
            if len(entries_on_line) == 1:
                parts = [unescaped[end:line_end], unescaped[line_start:start]]
            else:
                next_starts = [
                    entry_start
                    for entry_start, _entry_end, _entry_url in entries
                    if entry_start > start and entry_start <= line_end
                ]
                segment_end = min(next_starts) if next_starts else line_end
                parts = [unescaped[end:segment_end]]
                has_previous_on_line = any(
                    entry_end <= start and entry_end >= line_start
                    for entry_start, entry_end, _entry_url in entries
                    if entry_start != start
                )
                if not has_previous_on_line:
                    parts.append(unescaped[line_start:start])
            parsed_expiry, parsed_explicit = _parse_expiry_from_parts(
                parts,
                expiry_base,
                duration_is_explicit=created_at is not None,
                already_unescaped=True,
            )
            host = (parsed.hostname or "").lower()
            platform = PLATFORM_BY_HOST.get(host)
            if platform is None:
                continue
            try:
                url = validate_gift_url(url, platform, gift_id=gift_id)
            except ValueError:
                continue
            has_explicit = parsed_expiry is not None and parsed_explicit
            if parsed_expiry is not None:
                expires_at = parsed_expiry
            elif created_at is not None:
                expires_at = created_at + timedelta(hours=48)
            else:
                expires_at = now + timedelta(hours=24)
            results.append(
                ParsedGift(
                    platform=platform,
                    gift_id=gift_id,
                    url=url,
                    source="community",
                    created_at=created_at,
                    expires_at=expires_at,
                    reward=[],
                    title=title,
                    explicit_expiry=has_explicit,
                )
            )
    return results


def _extract_next_f_payloads(html: str) -> list[str]:
    payloads: list[str] = []
    pattern = re.compile(
        r"self\.__next_f\.push\(\[1,\s*\"((?:\\.|[^\"\\])*)\"\]\)",
        re.DOTALL,
    )
    for match in pattern.finditer(html):
        raw = match.group(1)
        try:
            decoded = json.loads(f'"{raw}"')
        except (json.JSONDecodeError, ValueError):
            decoded = raw.replace('\\"', '"').replace("\\\\", "\\")
        if isinstance(decoded, str):
            payloads.append(decoded)
    return payloads


def _scan_gift_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    index = 0
    length = len(text)
    while index < length:
        start = text.find("{", index)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            index = start + 1
            continue
        if (
            isinstance(obj, dict)
            and "code" in obj
            and "type" in obj
        ):
            found.append(obj)
            index = max(start + 1, end)
        else:
            # The outer payload is often a wrapper object containing the gift
            # array, so keep scanning inside it instead of skipping past it.
            index = start + 1
    return found


def _facebook_gift_url(gift_id: str) -> str:
    payload = json.dumps(
        {"nx_source": DEFAULT_NX_SOURCE, "gift_id": gift_id},
        separators=(",", ":"),
    )
    return (
        "https://www.facebook.com/gaming/play/1701433570146040/"
        "?context_type=SOLO&source=fb_gg_url&payload="
        + urllib.parse.quote(payload, safe="")
    )


def _has_solfors_gifts_container(text: str) -> bool:
    """True when ``text`` contains a JSON object with a ``gifts`` list."""
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)
    while index < length:
        start = text.find("{", index)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            index = start + 1
            continue
        if isinstance(obj, dict) and isinstance(obj.get("gifts"), list):
            return True
        index = start + 1
    return False


def parse_solfors_html(html: str, *, now: datetime | None = None) -> list[ParsedGift]:
    """Parse Solfors Next.js RSC payload into gift candidates.

    Affiliate rows (``status != "normal"``) are excluded. Facebook gifts are
    kept with ``platform="facebook"`` for identification but never served to
    web tabs. Missing RSC payload or missing gifts data raises ``ValueError``;
    an explicit empty ``gifts`` array is a valid empty result.
    """
    now = now or utcnow_naive()
    payloads = _extract_next_f_payloads(html)
    if not payloads:
        raise ValueError("solfors HTML is missing a Next.js RSC payload")
    combined = "\n".join(payloads)
    gift_objects = _scan_gift_objects(combined)
    if not gift_objects and not _has_solfors_gifts_container(combined):
        raise ValueError("solfors HTML does not contain gift data")
    results: list[ParsedGift] = []
    seen: set[tuple[str, str]] = set()
    for obj in gift_objects:
        status = str(obj.get("status") or "normal").strip().lower()
        if status != "normal":
            continue
        gift_type = str(obj.get("type") or "").strip().lower()
        if gift_type in ("herowars", "hero_wars", "hero-wars", "web"):
            platform = "web"
        elif gift_type == "facebook":
            platform = "facebook"
        else:
            continue
        try:
            code = validate_gift_id(obj.get("code"))
        except ValueError:
            continue
        if (platform, code) in seen:
            continue
        seen.add((platform, code))
        created_at = parse_gift_datetime(obj.get("created"))
        text = obj.get("text") if isinstance(obj.get("text"), str) else None
        expires_candidate = parse_gift_datetime(obj.get("expires_at"))
        if expires_candidate is None:
            expires_candidate = parse_gift_datetime(obj.get("expires"))
        explicit = expires_candidate is not None
        if expires_candidate is None:
            expires_candidate, explicit = parse_expiry_text(
                text,
                created_at or now,
                duration_is_explicit=created_at is not None,
            )
        if expires_candidate is not None:
            expires_at = expires_candidate
        elif created_at is not None:
            expires_at = created_at + timedelta(hours=48)
        else:
            expires_at = now + timedelta(hours=24)
        url = (
            _facebook_gift_url(code)
            if platform == "facebook"
            else f"https://www.hero-wars.com/?nx_source={DEFAULT_NX_SOURCE}&gift_id="
            + urllib.parse.quote(code, safe="")
        )
        try:
            url = validate_gift_url(url, platform, gift_id=code)
        except ValueError:
            continue
        results.append(
            ParsedGift(
                platform=platform,
                gift_id=code,
                url=url,
                source="solfors",
                created_at=created_at,
                expires_at=expires_at,
                reward=_normalize_reward(obj.get("reward")),
                title=text,
                explicit_expiry=explicit,
            )
        )
    return results


_LI_TAG_RE = re.compile(r"<(/?)(li)\b([^>]*)>", re.IGNORECASE)
_LI_CLASS_RE = re.compile(r"""class\s*=\s*["']([^"']*)["']""", re.IGNORECASE)


def _li_blocks(html: str) -> list[tuple[int, int, str]]:
    """Return ``(start, end, attrs)`` for each ``<li>`` block (including nested)."""
    stack: list[tuple[int, str]] = []
    blocks: list[tuple[int, int, str]] = []
    for tag in _LI_TAG_RE.finditer(html):
        if tag.group(1) == "/":
            if stack:
                open_start, attrs = stack.pop()
                blocks.append((open_start, tag.end(), attrs))
        else:
            stack.append((tag.start(), tag.group(3) or ""))
    for open_start, attrs in stack:
        blocks.append((open_start, len(html), attrs))
    return blocks


@dataclass(frozen=True)
class _GiftIdOccurrence:
    """Lightweight match-like gift id occurrence (``gift_id=...`` or URL)."""

    start_pos: int
    end_pos: int
    gift_id: str

    def start(self) -> int:
        return self.start_pos

    def end(self) -> int:
        return self.end_pos

    def group(self, index: int = 1) -> str:
        return self.gift_id


def _select_item_block(
    html: str,
    match: _GiftIdOccurrence,
    matches: list[_GiftIdOccurrence],
    blocks: list[tuple[int, int, str]],
) -> tuple[int, int]:
    """Bound expiry lookup to the current item block containing ``match``."""
    enclosing = [
        block for block in blocks if block[0] <= match.start() and block[1] >= match.end()
    ]
    single_gift: list[tuple[int, int, str]] = []
    for block_start, block_end, attrs in enclosing:
        ids = {
            other.group(1).strip()
            for other in matches
            if block_start <= other.start() and other.end() <= block_end
        }
        if len(ids) == 1:
            single_gift.append((block_start, block_end, attrs))
    qualified = [
        block
        for block in single_gift
        if (
            (class_match := _LI_CLASS_RE.search(block[2])) is not None
            and (
                "gift" in class_match.group(1).lower()
                or "reward" in class_match.group(1).lower()
            )
        )
    ]
    pool = qualified or single_gift
    if pool:
        best = max(pool, key=lambda block: block[1] - block[0])
        return best[0], best[1]
    # Fallback for markup without list items: bound lookup to a +/-500 char
    # window around the match, clamped between neighboring gift_id occurrences
    # so adjacent items cannot bleed into each other.
    index = next(i for i, item in enumerate(matches) if item.start() == match.start())
    window_start = max(0, match.start() - 500)
    window_end = min(len(html), match.end() + 500)
    if index > 0:
        window_start = max(window_start, matches[index - 1].end())
    if index + 1 < len(matches):
        window_end = min(window_end, matches[index + 1].start())
    return window_start, window_end


def _find_block_gift_url(
    block: str, gift_id: str, *, already_unescaped: bool = False
) -> str | None:
    """Return the first allowed URL in ``block`` whose gift id matches."""
    text_block = block if already_unescaped else html_module.unescape(block)
    candidates: list[str] = []
    for match in _HREF_RE.finditer(text_block):
        candidates.append(match.group(1).strip())
    for match in re.finditer(r"https?://[^\s\"'<>]+", text_block):
        candidates.append(match.group(0))
    for raw in candidates:
        candidate = _strip_url_trailing_punctuation(raw)
        try:
            parsed = urllib.parse.urlparse(candidate)
            host = (parsed.hostname or "").lower()
            platform = PLATFORM_BY_HOST.get(host)
            if platform is None:
                continue
            return validate_gift_url(candidate, platform, gift_id=gift_id)
        except ValueError:
            continue
    return None


def _parse_auxiliary_html(
    html: str,
    *,
    source: str,
    now: datetime | None = None,
    default_nx_source: str = DEFAULT_NX_SOURCE,
) -> list[ParsedGift]:
    now = now or utcnow_naive()
    results: list[ParsedGift] = []
    seen: set[tuple[str, str]] = set()
    unescaped = html_module.unescape(html)
    occurrences: list[_GiftIdOccurrence] = [
        _GiftIdOccurrence(
            match.start(),
            match.end(),
            _strip_url_trailing_punctuation(match.group(1).strip()),
        )
        for match in _ANY_GIFT_ID_RE.finditer(unescaped)
    ]
    for start, end, url in _extract_gift_url_entries(
        unescaped, already_unescaped=True, require_marker=False
    ):
        url_gift_id = gift_id_from_url(url)
        if not url_gift_id:
            continue
        if any(
            occurrence.gift_id == url_gift_id
            and not (occurrence.end() <= start or occurrence.start() >= end)
            for occurrence in occurrences
        ):
            continue
        occurrences.append(_GiftIdOccurrence(start, end, url_gift_id))
    occurrences.sort(key=lambda occurrence: occurrence.start())
    matches = occurrences
    blocks = _li_blocks(unescaped)
    for match in matches:
        try:
            gift_id = validate_gift_id(match.group(1))
        except ValueError:
            continue
        block_start, block_end = _select_item_block(unescaped, match, matches, blocks)
        block = unescaped[block_start:block_end]
        prefix = unescaped[block_start : match.end()]
        suffix = unescaped[match.end() : block_end]
        block_url = _find_block_gift_url(block, gift_id, already_unescaped=True)
        raw_url = block_url if block_url is not None else (
            f"https://www.hero-wars.com/?nx_source={default_nx_source}&gift_id={gift_id}"
        )
        host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
        platform = PLATFORM_BY_HOST.get(host, "web")
        url = _with_nx_source(
            raw_url, platform, default_nx_source=default_nx_source
        )
        if len(url) > GIFT_URL_MAX_LENGTH:
            host = PLATFORM_GIFT_HOSTS[platform]
            canonical_url = (
                f"https://{host}/"
                f"?nx_source={urllib.parse.quote(default_nx_source, safe='')}"
                f"&gift_id={urllib.parse.quote(gift_id, safe='')}"
            )
            url = canonical_url
        try:
            url = validate_gift_url(url, platform, gift_id=gift_id)
        except ValueError:
            continue
        if (platform, gift_id) in seen:
            continue
        seen.add((platform, gift_id))
        created_at: datetime | None = None
        if source != "levvvel":
            for dt_match in reversed(
                list(
                    re.finditer(
                        r"""datetime\s*=\s*["']([^"']+)["']""",
                        block,
                        re.IGNORECASE,
                    )
                )
            ):
                parsed = parse_gift_datetime(dt_match.group(1))
                if parsed is not None:
                    created_at = parsed
                    break
        expiry_base = created_at or now
        expires_at: datetime | None = None
        explicit = False
        attr_match = re.search(
            r"""data-gift-expires-at\s*=\s*["']([^"']+)["']""",
            block,
            re.IGNORECASE,
        )
        if attr_match:
            parsed = parse_gift_datetime(attr_match.group(1))
            if parsed is not None:
                expires_at = parsed
                explicit = True
        parsed_text: datetime | None = None
        explicit_text = False
        if expires_at is None:
            parsed_text, explicit_text = _parse_expiry_from_parts(
                [prefix, suffix],
                expiry_base,
                duration_is_explicit=created_at is not None,
                already_unescaped=True,
            )
            if parsed_text is not None and (
                explicit_text or source != "levvvel"
            ):
                expires_at = parsed_text
                explicit = explicit_text
        if (
            expires_at is None
            and source == "levvvel"
            and (parsed_text is None or not explicit_text)
        ):
            for dt_match in reversed(
                list(
                    re.finditer(
                        r"""datetime\s*=\s*["']([^"']+)["']""",
                        block,
                        re.IGNORECASE,
                    )
                )
            ):
                parsed = parse_gift_datetime(dt_match.group(1))
                if parsed is not None:
                    expires_at = parsed
                    explicit = True
                    break
        if expires_at is None and parsed_text is not None:
            expires_at = parsed_text
            explicit = explicit_text
        if expires_at is None:
            if created_at is not None:
                expires_at = created_at + timedelta(hours=48)
            else:
                expires_at = now + timedelta(hours=24)
        results.append(
            ParsedGift(
                platform=platform,
                gift_id=gift_id,
                url=url,
                source=source,
                created_at=created_at,
                expires_at=expires_at,
                reward=[],
                title=None,
                explicit_expiry=explicit,
            )
        )
    return results

def parse_levvvel_html(html: str, *, now: datetime | None = None) -> list[ParsedGift]:
    return _parse_auxiliary_html(html, source="levvvel", now=now)


def parse_hw_simulator_html(html: str, *, now: datetime | None = None) -> list[ParsedGift]:
    return _parse_auxiliary_html(html, source="hw_simulator", now=now)


def merge_gifts(
    candidates: list[ParsedGift],
    *,
    now: datetime | None = None,
) -> list[GiftRecord]:
    """Merge candidates by ``(platform, gift_id)`` using source priority.

    Priority: community (official URL/expiry/created_at) > Solfors
    (created/reward) > auxiliary sources. A fallback title from the official
    post is used as a reward label when no structured reward is known.
    """
    now = now or utcnow_naive()
    grouped: dict[tuple[str, str], list[ParsedGift]] = {}
    for candidate in candidates:
        if not candidate.gift_id:
            continue
        grouped.setdefault((candidate.platform, candidate.gift_id), []).append(candidate)

    records: list[GiftRecord] = []
    for (platform, gift_id), items in grouped.items():
        ordered = sorted(
            items,
            key=lambda c: (SOURCE_PRIORITY.get(c.source, 99), not c.explicit_expiry),
        )
        primary = ordered[0]
        source_names: list[str] = []
        for item in ordered:
            if item.source not in source_names:
                source_names.append(item.source)
        url = primary.url
        created_at = next((c.created_at for c in ordered if c.created_at is not None), None)
        reward: list[dict[str, Any]] = []
        for item in ordered:
            if item.reward:
                reward = item.reward
                break
        title = next(
            (c.title for c in ordered if c.source == "community" and c.title),
            None,
        )
        reward_is_title_fallback = False
        if not reward and title:
            reward = [{"code": None, "name": title, "amount": None}]
            reward_is_title_fallback = True
        # Explicit expiry text (official "until/till/works 24 hours", or an
        # auxiliary source's exact expiry such as levvvel's attribute) wins
        # over derived defaults. Otherwise use the highest-priority source's
        # created_at + 48h, then its seen_at + 24h fallback.
        explicit = next((c for c in ordered if c.explicit_expiry), None)
        expires_explicit = explicit is not None
        if explicit is not None:
            expires_at = explicit.expires_at
        elif primary.source == "community" and primary.created_at is not None:
            expires_at = primary.created_at + timedelta(hours=48)
        else:
            expires_at = primary.expires_at
        if expires_at.tzinfo is not None:
            expires_at = _as_naive_utc(expires_at)
        records.append(
            GiftRecord(
                platform=platform,
                gift_id=gift_id,
                url=url,
                source=",".join(source_names),
                primary_source=primary.source,
                created_at=created_at,
                expires_at=expires_at,
                reward=reward,
                seen_at=now,
                reward_is_title_fallback=reward_is_title_fallback,
                explicit_expiry=expires_explicit,
                explicit_source=explicit.source if explicit is not None else None,
            )
        )
    records.sort(key=lambda r: (r.expires_at, r.platform, r.gift_id))
    return records


def _default_fetch(url: str, *, timeout: float = HTTP_TIMEOUT_SECONDS) -> str:
    response = requests.get(
        url,
        timeout=timeout,
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
    )
    response.raise_for_status()
    return response.text


def _default_sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _fetch_community_candidates(
    fetch: Callable[[str], str],
    sleep: Callable[[float], None],
    now: datetime,
    pages: int,
    *,
    warnings: list[str] | None = None,
) -> list[ParsedGift]:
    results: list[ParsedGift] = []
    first = True
    total_pages = max(1, pages)
    for page in range(1, total_pages + 1):
        if not first:
            sleep(REQUEST_INTERVAL_SECONDS)
        first = False
        try:
            text = fetch(COMMUNITY_API_URL.format(page=page))
        except Exception as exc:  # noqa: BLE001 - keep earlier pages
            if page == 1:
                raise
            if warnings is not None:
                warnings.append(f"community: page {page}: {exc}")
            break
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            if page == 1:
                raise ValueError(
                    f"community API returned invalid JSON: {exc}"
                ) from exc
            if warnings is not None:
                warnings.append(f"community: page {page}: invalid JSON: {exc}")
            break
        posts = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(posts, list):
            if page == 1:
                raise ValueError(
                    "community API returned an unexpected response shape"
                )
            if warnings is not None:
                warnings.append(
                    f"community: page {page}: unexpected response shape"
                )
            break
        if not posts:
            break
        results.extend(parse_community_posts(payload, now=now))
    return results


def collect_candidates(
    *,
    fetch: Callable[[str], str] | None = None,
    sleep: Callable[[float], None] | None = None,
    now: datetime | None = None,
    community_pages: int = DEFAULT_COMMUNITY_PAGES,
) -> tuple[list[ParsedGift], list[str], dict[str, int], dict[str, str]]:
    """Fetch every source independently.

    Returns ``(candidates, warnings, counts, source_failures)`` where
    ``source_failures`` maps each failed source name to its error message.
    """
    fetch = fetch or _default_fetch
    sleep = sleep or _default_sleep
    now = now or utcnow_naive()
    candidates: list[ParsedGift] = []
    warnings: list[str] = []
    counts: dict[str, int] = {}
    source_failures: dict[str, str] = {}
    def run_source(name: str, fn: Callable[[], list[ParsedGift]]) -> None:
        try:
            items = fn()
            counts[name] = len(items)
            candidates.extend(items)
        except Exception as exc:  # noqa: BLE001 - one source failure must not abort
            message = str(exc) or type(exc).__name__
            source_failures[name] = message
            warnings.append(f"{name}: {message}")
            counts[name] = 0

    def community() -> list[ParsedGift]:
        # The helper paces its own page requests; the first request is immediate.
        return _fetch_community_candidates(
            fetch, sleep, now, community_pages, warnings=warnings
        )

    run_source("community", community)

    def secondary(url: str, parser: Callable[[str], list[ParsedGift]]) -> list[ParsedGift]:
        sleep(REQUEST_INTERVAL_SECONDS)
        text = fetch(url)
        return parser(text)

    run_source("solfors", lambda: secondary(SOLFORS_URL, lambda t: parse_solfors_html(t, now=now)))
    run_source("levvvel", lambda: secondary(LEVVVEL_URL, lambda t: parse_levvvel_html(t, now=now)))
    run_source(
        "hw_simulator",
        lambda: secondary(HW_SIMULATOR_URL, lambda t: parse_hw_simulator_html(t, now=now)),
    )
    return candidates, warnings, counts, source_failures


def gift_keep_days() -> int:
    """Retention days for Web Gift rows (``HW_GIFT_KEEP_DAYS``).

    Default 7; ``0`` disables only the age-based ``seen_at`` pruning (expired
    rows are still deleted immediately). Invalid, negative, or overly large
    values (``> MAX_GIFT_KEEP_DAYS``) fall back to the default to avoid date
    overflow.
    """
    raw = os.environ.get("HW_GIFT_KEEP_DAYS", str(DEFAULT_GIFT_KEEP_DAYS))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_GIFT_KEEP_DAYS
    if value < 0 or value > MAX_GIFT_KEEP_DAYS:
        return DEFAULT_GIFT_KEEP_DAYS
    return value


def _gift_from_row(row: WebGift, *, now: datetime | None = None) -> GiftRecord:
    return GiftRecord(
        platform=row.platform,
        gift_id=row.gift_id,
        url=row.url,
        source=row.source,
        primary_source=row.primary_source,
        created_at=row.created_at,
        expires_at=row.expires_at,
        reward=_normalize_reward(row.reward_json),
        seen_at=row.seen_at or now,
        reward_is_title_fallback=bool(row.reward_is_title_fallback),
        explicit_expiry=bool(row.expires_explicit),
        explicit_source=row.explicit_source,
    )


def _is_title_fallback_reward(reward: list[dict[str, Any]] | None) -> bool:
    """True when ``reward`` is a single name-only placeholder."""
    if not isinstance(reward, list) or len(reward) != 1:
        return False
    item = reward[0]
    if not isinstance(item, dict):
        return False
    return item.get("code") is None and item.get("amount") is None


def _merge_existing_record(
    existing: GiftRecord,
    fresh: GiftRecord,
    *,
    now: datetime | None = None,
) -> GiftRecord:
    """Keep higher-priority metadata when a source temporarily fails."""
    now = now or utcnow_naive()
    existing_priority = SOURCE_PRIORITY.get(existing.primary_source, 99)
    fresh_priority = SOURCE_PRIORITY.get(fresh.primary_source, 99)
    primary = fresh if fresh_priority <= existing_priority else existing
    sources: list[str] = []
    fresh_sources: list[str] = []
    for names in (existing.source.split(","), fresh.source.split(",")):
        for name in names:
            name = name.strip()
            if name and name not in sources:
                sources.append(name)
    for name in fresh.source.split(","):
        name = name.strip()
        if name and name not in fresh_sources:
            fresh_sources.append(name)
    fresh_title_fallback = fresh.reward_is_title_fallback or (
        _is_title_fallback_reward(fresh.reward)
        and fresh.primary_source == "community"
        and "solfors" not in fresh_sources
    )
    existing_sources = {name.strip() for name in existing.source.split(",") if name.strip()}
    existing_title_fallback = existing.reward_is_title_fallback or _is_title_fallback_reward(
        existing.reward
    )
    preserve_solfors_name_only = (
        "solfors" in existing_sources
        and not existing.reward_is_title_fallback
        and _is_title_fallback_reward(existing.reward)
        and not (fresh_title_fallback and "solfors" in fresh_sources)
    )
    reward_is_title_fallback: bool
    if fresh.reward and existing.reward and fresh_title_fallback:
        if preserve_solfors_name_only:
            reward = existing.reward
            reward_is_title_fallback = existing.reward_is_title_fallback
        elif not existing_title_fallback:
            reward = existing.reward
            reward_is_title_fallback = existing_title_fallback
        else:
            existing_meta_priority = SOURCE_PRIORITY.get(existing.primary_source, 99)
            fresh_meta_priority = SOURCE_PRIORITY.get(fresh.primary_source, 99)
            if fresh_meta_priority > existing_meta_priority:
                reward = existing.reward
                reward_is_title_fallback = existing_title_fallback
            else:
                reward = fresh.reward
                reward_is_title_fallback = fresh.reward_is_title_fallback
    elif fresh.reward:
        fresh_is_placeholder = _is_title_fallback_reward(fresh.reward)
        existing_is_structured = bool(existing.reward) and not _is_title_fallback_reward(
            existing.reward
        )
        if fresh_is_placeholder and existing_is_structured:
            reward = existing.reward
            reward_is_title_fallback = existing.reward_is_title_fallback
        else:
            reward = fresh.reward
            reward_is_title_fallback = fresh.reward_is_title_fallback
    else:
        reward = existing.reward
        reward_is_title_fallback = (
            existing.reward_is_title_fallback
            if preserve_solfors_name_only
            else existing_title_fallback
        )
    existing_explicit_source = existing.explicit_source or existing.primary_source
    fresh_explicit_source = fresh.explicit_source or fresh.primary_source
    expires_explicit_source: str | None = None
    if existing.explicit_expiry and fresh.explicit_expiry:
        existing_explicit_priority = SOURCE_PRIORITY.get(existing_explicit_source, 99)
        fresh_explicit_priority = SOURCE_PRIORITY.get(fresh_explicit_source, 99)
        expires_explicit = True
        if fresh_explicit_priority <= existing_explicit_priority:
            expires_at = fresh.expires_at
            expires_explicit_source = fresh_explicit_source
        else:
            expires_at = existing.expires_at
            expires_explicit_source = existing_explicit_source
    elif existing.explicit_expiry:
        expires_at = existing.expires_at
        expires_explicit = True
        expires_explicit_source = existing_explicit_source
    elif fresh.explicit_expiry:
        expires_at = fresh.expires_at
        expires_explicit = True
        expires_explicit_source = fresh_explicit_source
    else:
        if existing.expires_at <= now:
            expires_at = fresh.expires_at
        else:
            expires_at = min(existing.expires_at, fresh.expires_at)
        expires_explicit = False
    return GiftRecord(
        platform=existing.platform,
        gift_id=existing.gift_id,
        url=primary.url,
        source=",".join(sources),
        primary_source=primary.primary_source,
        created_at=primary.created_at or existing.created_at or fresh.created_at,
        expires_at=expires_at,
        reward=reward,
        seen_at=fresh.seen_at,
        reward_is_title_fallback=reward_is_title_fallback,
        explicit_expiry=expires_explicit,
        explicit_source=expires_explicit_source,
    )


def _sync_read_replica_after_write() -> bool:
    """Refresh the read replica after a web_gift write on an isolated writer.

    In ``TURSO_WRITE_REMOTE=true`` configurations, writes go to the isolated
    writer replica and are pushed to the remote on commit. The read replica
    must then explicitly sync (pull) so reads through ``get_session_local``
    observe the write. When read and write engines are the same engine this is
    a no-op; the write engine is never asked to pull.
    """
    from .database import get_engine, get_write_engine, pull_engine_once

    try:
        read_engine = get_engine()
        write_engine = get_write_engine()
    except Exception:  # noqa: BLE001 - read refresh is best-effort
        logger.warning(
            "Failed to resolve read/write engines for web_gift read sync",
            exc_info=True,
        )
        return False
    if read_engine is write_engine:
        return True
    try:
        return pull_engine_once(read_engine)
    except Exception:  # noqa: BLE001 - read refresh is best-effort
        logger.warning(
            "Failed to sync the read replica after a web_gift write",
            exc_info=True,
        )
        return False


def load_catalog(*, now: datetime | None = None) -> list[GiftRecord]:
    """Return every stored gift row (ordered by expiry)."""

    def _read() -> list[GiftRecord]:
        with _database.get_session_local()() as db:
            rows = db.query(WebGift).order_by(WebGift.expires_at, WebGift.platform, WebGift.gift_id).all()
            return [_gift_from_row(row, now=now) for row in rows]

    return retry_on_transient_db_error(_read, logger=logger, read_only=True)


def upsert_catalog(
    records: list[GiftRecord],
    *,
    now: datetime | None = None,
    _sync_read: bool = True,
) -> int:
    """Upsert merged records, preserving higher-priority existing metadata."""
    if not records:
        return 0
    now = now or utcnow_naive()

    def _attempt() -> int:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                count = 0
                for record in records:
                    existing_row = db.get(WebGift, (record.platform, record.gift_id))
                    if existing_row is not None:
                        existing = _gift_from_row(existing_row, now=now)
                        merged = _merge_existing_record(existing, record, now=now)
                        existing_row.url = merged.url
                        existing_row.source = merged.source
                        existing_row.primary_source = merged.primary_source
                        existing_row.created_at = merged.created_at
                        existing_row.expires_at = merged.expires_at
                        existing_row.reward_json = merged.reward
                        existing_row.reward_is_title_fallback = (
                            merged.reward_is_title_fallback
                        )
                        existing_row.expires_explicit = merged.explicit_expiry
                        existing_row.explicit_source = merged.explicit_source
                        existing_row.seen_at = now
                        existing_row.updated_at = now
                    else:
                        db.add(
                            WebGift(
                                platform=record.platform,
                                gift_id=record.gift_id,
                                url=record.url,
                                source=record.source,
                                primary_source=record.primary_source,
                                created_at=record.created_at,
                                expires_at=record.expires_at,
                                reward_json=record.reward,
                                reward_is_title_fallback=record.reward_is_title_fallback,
                                expires_explicit=record.explicit_expiry,
                                explicit_source=record.explicit_source,
                                seen_at=now,
                                updated_at=now,
                            )
                        )
                    count += 1
                db.commit()
                return count

    count = retry_on_wal_contention(_attempt, logger=logger)
    if _sync_read and count:
        _sync_read_replica_after_write()
    return count


def delete_gifts(
    keys: list[tuple[str, str]], *, _sync_read: bool = True
) -> int:
    """Delete specific catalog rows (claims are retained as claim history)."""
    unique_keys = sorted(set(keys))
    if not unique_keys:
        return 0

    def _attempt() -> int:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                removed = 0
                for platform, gift_id in unique_keys:
                    row = db.get(WebGift, (platform, gift_id))
                    if row is not None:
                        db.delete(row)
                        removed += 1
                db.commit()
                return removed

    removed = retry_on_wal_contention(_attempt, logger=logger)
    if _sync_read and removed:
        _sync_read_replica_after_write()
    return removed


def _touch_gifts(
    keys: list[tuple[str, str]],
    *,
    now: datetime,
    _sync_read: bool = True,
) -> int:
    """Refresh ``seen_at`` / ``updated_at`` for protected catalog rows."""
    unique_keys = sorted(set(keys))
    if not unique_keys:
        return 0

    def _attempt() -> int:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                touched = 0
                for platform, gift_id in unique_keys:
                    row = db.get(WebGift, (platform, gift_id))
                    if row is not None:
                        row.seen_at = now
                        row.updated_at = now
                        touched += 1
                db.commit()
                return touched

    touched = retry_on_wal_contention(_attempt, logger=logger)
    if _sync_read and touched:
        _sync_read_replica_after_write()
    return touched


def prune_web_gifts(
    *,
    now: datetime | None = None,
    exclude_keys: Iterable[tuple[str, str]] | None = None,
    _sync_read: bool = True,
) -> int:
    """Physically delete expired / old gift rows (best-effort).

    ``web_gift_claim`` rows are claim history and are never deleted here.
    Expired rows are removed immediately regardless of ``HW_GIFT_KEEP_DAYS``.
    ``HW_GIFT_KEEP_DAYS=0`` disables the age-based ``seen_at`` pruning only.
    ``exclude_keys`` are protected rows that must survive even when expired or
    older than the retention window (for example explicit rows whose
    ``_touch_gifts`` failed).
    """
    keep_days = gift_keep_days()
    now = now or utcnow_naive()
    cutoff = now - timedelta(days=keep_days) if keep_days > 0 else None
    excluded = set(exclude_keys or ())

    def _attempt() -> int:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                expired_rows = (
                    db.query(WebGift)
                    .filter(WebGift.expires_at <= now)
                    .all()
                )
                old_rows = (
                    db.query(WebGift)
                    .filter(WebGift.seen_at < cutoff)
                    .all()
                    if cutoff is not None
                    else []
                )
                keys: set[tuple[str, str]] = set()
                for row in expired_rows:
                    key = (row.platform, row.gift_id)
                    if key in excluded:
                        continue
                    keys.add(key)
                    db.delete(row)
                for row in old_rows:
                    key = (row.platform, row.gift_id)
                    if key in keys or key in excluded:
                        continue
                    keys.add(key)
                    db.delete(row)
                removed = len(keys)
                db.commit()
                return removed

    try:
        removed = retry_on_wal_contention(_attempt, logger=logger)
    except Exception as exc:  # pragma: no cover - best-effort
        logger.warning("Failed to prune web gifts: %s", exc)
        return 0
    if _sync_read and removed:
        _sync_read_replica_after_write()
    return removed


def sync_catalog(
    *,
    fetch: Callable[[str], str] | None = None,
    sleep: Callable[[float], None] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    community_pages: int = DEFAULT_COMMUNITY_PAGES,
) -> SyncResult:
    """Fetch all sources, merge, upsert (unless dry-run), then apply retention."""
    now = now or utcnow_naive()
    candidates, warnings, counts, source_failures = collect_candidates(
        fetch=fetch, sleep=sleep, now=now, community_pages=community_pages
    )
    merged = merge_gifts(candidates, now=now)
    active = [record for record in merged if record.expires_at > now]
    expired = [record for record in merged if record.expires_at <= now]
    result = SyncResult(
        gifts=active,
        warnings=warnings,
        source_counts=counts,
        source_failures=source_failures,
    )
    if dry_run:
        return result
    # If a fresh source marks a known gift expired, remove the stored row even
    # when an older stored expires_at was still in the future (e.g. a previous
    # fallback estimate). Remaining expired/stale rows are handled by prune.
    deleted_expired = 0
    protected_keys: list[tuple[str, str]] = []
    touched = 0
    wrote = False
    try:
        if expired:
            existing_by_key: dict[tuple[str, str], GiftRecord] = {}
            load_failed = False
            try:
                for existing_record in load_catalog(now=now):
                    existing_by_key[
                        (existing_record.platform, existing_record.gift_id)
                    ] = existing_record
            except Exception as exc:  # noqa: BLE001 - do not delete when unreadable
                result.warnings.append(f"load_catalog: {exc}")
                load_failed = True
            keys_to_delete: list[tuple[str, str]] = []
            if not load_failed:
                for record in expired:
                    key = (record.platform, record.gift_id)
                    existing = existing_by_key.get(key)
                    if (
                        existing is not None
                        and existing.explicit_expiry
                        and existing.expires_at > now
                    ):
                        if not record.explicit_expiry:
                            protected_keys.append(key)
                            continue
                        existing_priority = SOURCE_PRIORITY.get(
                            existing.explicit_source or existing.primary_source, 99
                        )
                        fresh_priority = SOURCE_PRIORITY.get(
                            record.explicit_source or record.primary_source, 99
                        )
                        if existing_priority < fresh_priority:
                            protected_keys.append(key)
                            continue
                    keys_to_delete.append(key)
            if keys_to_delete:
                try:
                    deleted_expired = delete_gifts(
                        keys_to_delete, _sync_read=False
                    )
                    wrote = wrote or bool(deleted_expired)
                except Exception as exc:  # noqa: BLE001 - pruning must not abort sync
                    result.warnings.append(f"delete_gifts: {exc}")
            if protected_keys:
                try:
                    touched = _touch_gifts(
                        protected_keys, now=now, _sync_read=False
                    )
                    wrote = wrote or bool(touched)
                except Exception as exc:  # noqa: BLE001 - touch must not abort sync
                    touched = 0
                    result.warnings.append(f"touch_gifts: {exc}")
            else:
                touched = 0
        result.upserted = upsert_catalog(active, now=now, _sync_read=False)
        wrote = wrote or bool(result.upserted)
        result.pruned = deleted_expired + prune_web_gifts(
            now=now, exclude_keys=protected_keys, _sync_read=False
        )
        wrote = wrote or bool(result.pruned)
    finally:
        if wrote:
            _sync_read_replica_after_write()
    return result


def _find_account_id(db: Any, alias: str) -> int | None:
    row = db.query(Account.id).filter(Account.alias == alias).order_by(Account.id).first()
    if row is not None:
        return int(row[0])
    lowered = alias.strip().lower()
    for account_id, candidate in db.query(Account.id, Account.alias).order_by(Account.id).all():
        if isinstance(candidate, str) and candidate.strip().lower() == lowered:
            return int(account_id)
    return None


def get_pending_gifts(
    account: str,
    *,
    platform: str = "web",
    now: datetime | None = None,
) -> list[GiftRecord]:
    """Return valid, not-yet-terminal links for an account."""
    now = now or utcnow_naive()

    def _read() -> list[GiftRecord]:
        with _database.get_session_local()() as db:
            account_id = _find_account_id(db, account)
            if account_id is None:
                return []
            terminal: set[tuple[str, str]] = set()
            for claim in db.query(WebGiftClaim).filter(
                WebGiftClaim.account_id == account_id
            ).all():
                if claim.status in TERMINAL_CLAIM_STATUSES:
                    terminal.add((claim.platform, claim.gift_id))
                elif claim.status == "error" and (claim.attempts or 0) >= MAX_ERROR_ATTEMPTS:
                    terminal.add((claim.platform, claim.gift_id))
            rows = (
                db.query(WebGift)
                .filter(WebGift.platform == platform, WebGift.expires_at > now)
                .order_by(WebGift.expires_at, WebGift.gift_id)
                .all()
            )
            return [
                _gift_from_row(row, now=now)
                for row in rows
                if (row.platform, row.gift_id) not in terminal
            ]

    return retry_on_transient_db_error(_read, logger=logger, read_only=True)


def list_claims(account: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """Return recorded gift claims (newest first), optionally for one account."""

    def _read() -> list[dict[str, Any]]:
        with _database.get_session_local()() as db:
            query = db.query(WebGiftClaim)
            if account:
                account_id = _find_account_id(db, account)
                if account_id is None:
                    return []
                query = query.filter(WebGiftClaim.account_id == account_id)
            rows = query.order_by(WebGiftClaim.claimed_at.desc()).limit(limit).all()
            account_names = {
                row[0]: row[1]
                for row in db.query(Account.id, Account.alias).all()
            }
            return [
                {
                    "account": account_names.get(row.account_id),
                    "platform": row.platform,
                    "gift_id": row.gift_id,
                    "status": row.status,
                    "claimed_at": row.claimed_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
                    "error": row.error,
                    "attempts": row.attempts,
                }
                for row in rows
            ]

    return retry_on_transient_db_error(_read, logger=logger, read_only=True)


def register_observed_gift(
    *,
    platform: str,
    gift_id: str,
    url: str,
    source: str,
    now: datetime | None = None,
    _sync_read: bool = True,
) -> GiftRecord:
    """Refresh an observed gift, creating it only for an official gift URL.

    Existing catalog rows are updated (``seen_at``/``updated_at``, empty URL,
    derived expiry). Unknown gift ids are registered only when the URL carries
    an ``nx_source`` marker so arbitrary ``?gift_id=...`` URLs cannot add
    catalog entries.
    """
    now = now or utcnow_naive()
    gift_id = validate_gift_id(gift_id)
    platform = str(platform).strip().lower()
    if platform not in PLATFORM_GIFT_HOSTS:
        raise ValueError("platform must be web or facebook")
    source = validate_gift_source(source)
    url = validate_gift_url(url, platform, gift_id=gift_id)

    def _attempt() -> GiftRecord:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                existing = db.get(WebGift, (platform, gift_id))
                if existing is not None:
                    existing.seen_at = now
                    existing.updated_at = now
                    if not existing.url:
                        existing.url = url
                    if existing.expires_at <= now:
                        if not existing.expires_explicit:
                            # Derived/observe expiry: recompute from the new observation.
                            existing.expires_at = now + timedelta(hours=24)
                            existing.expires_explicit = False
                            existing.explicit_source = None
                        # An explicitly expired gift is intentionally not revived.
                    db.commit()
                    return _gift_from_row(existing, now=now)
                if not _has_official_source_marker(url, platform):
                    raise ValueError(
                        "unknown gift URL must include an nx_source marker"
                    )
                record = GiftRecord(
                    platform=platform,
                    gift_id=gift_id,
                    url=url,
                    source=source,
                    primary_source="observe",
                    created_at=now,
                    expires_at=now + timedelta(hours=24),
                    reward=[],
                    seen_at=now,
                    explicit_expiry=False,
                )
                db.add(
                    WebGift(
                        platform=platform,
                        gift_id=gift_id,
                        url=url,
                        source=source,
                        primary_source="observe",
                        created_at=now,
                        expires_at=record.expires_at,
                        reward_json=[],
                        reward_is_title_fallback=False,
                        expires_explicit=False,
                        explicit_source=None,
                        seen_at=now,
                        updated_at=now,
                    )
                )
                db.commit()
                return record

    record = retry_on_wal_contention(_attempt, logger=logger)
    if _sync_read:
        _sync_read_replica_after_write()
    return record


def record_claim(
    *,
    account: str,
    platform: str,
    gift_id: str,
    status: str,
    error: str | None = None,
    now: datetime | None = None,
    _sync_read: bool = True,
) -> dict[str, Any]:
    """Upsert one account claim; ``expired`` deletes only the gift row.

    Claim rows are retained as history even when the gift row is removed.
    Once a claim is terminal (``claimed`` / ``already`` / ``expired``), later
    incoming results (including ``error`` and conflicting statuses) are
    ignored without changing ``claimed_at`` or applying ``expired`` side
    effects.
    """
    if status not in CLAIM_STATUSES:
        raise ValueError(f"invalid status: {status}")
    now = now or utcnow_naive()

    def _attempt() -> tuple[dict[str, Any], bool, bool]:
        with _wal_io_lock:
            with _database.get_write_session_local()() as db:
                account_id = _find_account_id(db, account)
                if account_id is None:
                    raise LookupError(f"account not found: {account}")
                claim = db.get(WebGiftClaim, (account_id, platform, gift_id))
                if claim is not None and claim.status in TERMINAL_CLAIM_STATUSES:
                    return (
                        {
                            "account": account,
                            "platform": platform,
                            "gift_id": gift_id,
                            "status": claim.status,
                            "claimed_at": claim.claimed_at.replace(
                                tzinfo=timezone.utc
                            )
                            .isoformat()
                            .replace("+00:00", "Z"),
                            "error": claim.error,
                            "attempts": claim.attempts,
                        },
                        False,
                        False,
                    )
                if claim is None:
                    attempt_count = 1 if status == "error" else 0
                    claim = WebGiftClaim(
                        account_id=account_id,
                        platform=platform,
                        gift_id=gift_id,
                        status=status,
                        claimed_at=now,
                        error=error,
                        attempts=attempt_count,
                    )
                    db.add(claim)
                else:
                    if status == "error":
                        claim.attempts = int(claim.attempts or 0) + 1
                    else:
                        claim.attempts = 0
                    claim.status = status
                    claim.claimed_at = now
                    claim.error = error
                applied_expired = status == "expired"
                if applied_expired:
                    gift_row = db.get(WebGift, (platform, gift_id))
                    if gift_row is not None:
                        gift_row.expires_at = now - timedelta(seconds=1)
                        gift_row.updated_at = now
                db.commit()
                return (
                    {
                        "account": account,
                        "platform": platform,
                        "gift_id": gift_id,
                        "status": status,
                        "claimed_at": now.replace(tzinfo=timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "error": error,
                        "attempts": claim.attempts,
                    },
                    applied_expired,
                    True,
                )

    result, applied_expired, wrote = retry_on_wal_contention(_attempt, logger=logger)
    if applied_expired:
        prune_web_gifts(now=now, _sync_read=False)
    if _sync_read and wrote:
        _sync_read_replica_after_write()
    return result
