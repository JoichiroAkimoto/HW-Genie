from __future__ import annotations

import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone

import pytest

from hw_genie.core.database import WebGift, WebGiftClaim, get_session_local, get_write_session_local
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.web_gifts import (
    COMMUNITY_API_URL,
    HW_SIMULATOR_URL,
    LEVVVEL_URL,
    SOLFORS_URL,
    GiftRecord,
    collect_candidates,
    format_reward,
    gift_keep_days,
    get_pending_gifts,
    list_claims,
    merge_gifts,
    parse_community_posts,
    parse_expiry_text,
    parse_gift_datetime,
    parse_hw_simulator_html,
    parse_levvvel_html,
    parse_solfors_html,
    prune_web_gifts,
    record_claim,
    register_observed_gift,
    reward_for_display,
    sync_catalog,
    upsert_catalog,
)

NOW = datetime(2026, 12, 31, 8, 0, 0)


@pytest.fixture(autouse=True)
def _freeze_web_gift_clock(monkeypatch):
    from hw_genie.commands import web_gifts as commands_web_gifts
    from hw_genie.core import web_gifts as core_web_gifts

    monkeypatch.setattr(commands_web_gifts, "utcnow_naive", lambda: NOW)
    monkeypatch.setattr(core_web_gifts, "utcnow_naive", lambda: NOW)


def _official_payload():
    return {
        "data": [
            {
                "id": "5060",
                "attributes": {
                    "title": "Free Boxes & Spheres",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "type": "paragraph",
                            "data": {
                                "text": (
                                    'Claim here: <a href="https://www.hero-wars.com/?nx_source='
                                    'group_posting_boxweb&amp;gift_id=GIFT_UNTIL">link</a>. '
                                    "The link works until January 5, 2 AM UTC."
                                )
                            },
                        }
                    ],
                },
            },
            {
                "id": "5061",
                "attributes": {
                    "title": "24h Gift",
                    "created_at": int(
                        datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&"
                                    "gift_id=GIFT_24H -- works 24 hours"
                                )
                            }
                        }
                    ],
                },
            },
            {
                "id": "5062",
                "attributes": {
                    "title": "No Expiry Text",
                    "created_at": int(
                        datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&"
                                    "gift_id=GIFT_DEFAULT"
                                )
                            }
                        }
                    ],
                },
            },
        ]
    }


def _solfors_html(gifts):
    payload = json.dumps({"gifts": gifts}, separators=(",", ":"))
    escaped = payload.replace("\\", "\\\\").replace('"', '\\"')
    return (
        "<html><head><script>"
        f'self.__next_f.push([1,"{escaped}"])'
        "</script></head><body></body></html>"
    )


SOLFORS_GIFTS = [
    {
        "id": "1",
        "created": "2026-12-31T08:00:00Z",
        "text": "Official gift reward",
        "code": "GIFT_UNTIL",
        "type": "herowars",
        "status": "normal",
        "reward": [
            {"code": "starmoney", "name": "Emeralds", "amount": 2027},
            {"code": "consumable", "name": "Box", "amount": 2},
        ],
    },
    {
        "id": "2",
        "created": "2026-12-31T08:00:00Z",
        "text": "Affiliate",
        "code": "GIFT_AFFILIATE",
        "type": "herowars",
        "status": "affiliate",
        "reward": [],
    },
    {
        "id": "3",
        "created": "2026-12-31T08:00:00Z",
        "text": "Facebook gift",
        "code": "GIFT_FB",
        "type": "facebook",
        "status": "normal",
        "reward": [{"code": "starmoney", "name": "Emeralds", "amount": 100}],
    },
    {
        "id": "4",
        "created": "2026-12-31T08:00:00Z",
        "text": "Solfors only",
        "code": "GIFT_SOLFORS",
        "type": "herowars",
        "status": "normal",
        "reward": [{"code": "coin", "name": "Gold", "amount": 5000}],
    },
]


def test_parse_expiry_until_month_date_rolls_year():
    base = datetime(2026, 12, 31, 8, 0)
    expires, explicit = parse_expiry_text("works until January 5, 2 AM UTC", base)
    assert explicit is True
    assert expires == datetime(2027, 1, 5, 2, 0)


def test_parse_expiry_duration_hours():
    base = datetime(2026, 12, 30, 8, 0)
    expires, explicit = parse_expiry_text("The link works 24 hours", base)
    assert explicit is True
    assert expires == base + timedelta(hours=24)


def test_parse_community_posts_extracts_urls_and_expiry_priority():
    gifts = parse_community_posts(_official_payload(), now=NOW)
    by_id = {g.gift_id: g for g in gifts}
    assert set(by_id) == {"GIFT_UNTIL", "GIFT_24H", "GIFT_DEFAULT"}
    first = by_id["GIFT_UNTIL"]
    assert first.url == "https://www.hero-wars.com/?nx_source=group_posting_boxweb&gift_id=GIFT_UNTIL"
    assert first.expires_at == datetime(2027, 1, 5, 2, 0)
    assert first.title == "Free Boxes & Spheres"
    assert by_id["GIFT_24H"].expires_at == datetime(2026, 12, 31, 9, 0)
    assert by_id["GIFT_DEFAULT"].expires_at == datetime(2027, 1, 1, 8, 0)


def test_parse_solfors_filters_affiliate_and_keeps_facebook_platform():
    gifts = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    by_id = {g.gift_id: g for g in gifts}
    assert "GIFT_AFFILIATE" not in by_id
    assert by_id["GIFT_UNTIL"].platform == "web"
    assert by_id["GIFT_UNTIL"].reward == [
        {"code": "starmoney", "name": "Emeralds", "amount": 2027},
        {"code": "consumable", "name": "Box", "amount": 2},
    ]
    assert by_id["GIFT_FB"].platform == "facebook"
    assert "facebook.com" in by_id["GIFT_FB"].url
    assert by_id["GIFT_SOLFORS"].expires_at == datetime(2027, 1, 2, 8, 0)


def test_parse_levvvel_and_hw_simulator_auxiliary_sources():
    html = (
        '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUX1">'
        "gift</a> works until January 5, 2 AM UTC"
    )
    parsed = parse_levvvel_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].gift_id == "AUX1"
    assert parsed[0].expires_at == datetime(2027, 1, 5, 2, 0)
    assert parsed[0].source == "levvvel"

    sim_html = '<div data-gift="gift_id=SIM1">expires January 5, 2 AM UTC</div>'
    sim = parse_hw_simulator_html(sim_html, now=NOW)
    assert len(sim) == 1
    assert sim[0].gift_id == "SIM1"
    assert sim[0].source == "hw_simulator"
    assert sim[0].expires_at == datetime(2027, 1, 5, 2, 0)


def test_merge_priority_official_url_and_solfors_reward():
    community = parse_community_posts(_official_payload(), now=NOW)
    solfors = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    merged = merge_gifts(community + solfors, now=NOW)
    by_id = {(g.platform, g.gift_id): g for g in merged}
    official = by_id[("web", "GIFT_UNTIL")]
    assert official.primary_source == "community"
    assert "nx_source=group_posting_boxweb" in official.url
    assert official.reward == SOLFORS_GIFTS[0]["reward"]
    assert official.source == "community,solfors"

    solfors_only = by_id[("web", "GIFT_SOLFORS")]
    assert solfors_only.primary_source == "solfors"
    assert solfors_only.url.endswith("gift_id=GIFT_SOLFORS")
    assert solfors_only.reward == [{"code": "coin", "name": "Gold", "amount": 5000}]

    fb = by_id[("facebook", "GIFT_FB")]
    assert fb.platform == "facebook"


def test_official_title_is_used_as_reward_fallback_and_unknown_is_not_blank():
    gifts = parse_community_posts(_official_payload(), now=NOW)
    merged = merge_gifts(gifts, now=NOW)
    by_id = {g.gift_id: g for g in merged}
    assert by_id["GIFT_UNTIL"].reward == [
        {"code": None, "name": "Free Boxes & Spheres", "amount": None}
    ]
    assert format_reward(by_id["GIFT_UNTIL"].reward) == "Free Boxes & Spheres"
    assert reward_for_display([])[0]["name"] == "内容未確認"
    assert format_reward([]) == "内容未確認"


def test_merge_official_explicit_expiry_beats_solfors_created():
    community = parse_community_posts(_official_payload(), now=NOW)
    solfors = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    merged = merge_gifts(solfors + community, now=NOW)
    official = next(g for g in merged if g.gift_id == "GIFT_UNTIL")
    assert official.expires_at == datetime(2027, 1, 5, 2, 0)


def test_collect_candidates_survives_one_source_failure():
    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps({"data": []})
        if url == SOLFORS_URL:
            raise RuntimeError("solfors down")
        if url == LEVVVEL_URL:
            return '<a href="https://www.hero-wars.com/?gift_id=LV1">x</a> works until January 5, 2 AM UTC'
        if url == HW_SIMULATOR_URL:
            return '<div>gift_id=HS1 expires January 5, 2 AM UTC</div>'
        return "{}"

    candidates, warnings, counts, failures = collect_candidates(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert any("solfors" in w for w in warnings)
    assert {c.gift_id for c in candidates} == {"LV1", "HS1"}
    assert counts["solfors"] == 0
    assert counts["levvvel"] == 1
    assert failures == {"solfors": "solfors down"}


def test_sync_catalog_skips_community_post_with_bare_gift_url():
    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Bare URL",
                                "publication_date": int(
                                    datetime(
                                        2026, 12, 31, 8, 0, tzinfo=timezone.utc
                                    ).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?gift_id=G1"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert result.gifts == []
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "G1")) is None


def test_sync_catalog_dry_run_does_not_write():
    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(_official_payload())
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, dry_run=True, community_pages=1
    )
    assert result.upserted == 0
    assert len(result.gifts) == 3
    assert get_pending_gifts("Alice", now=NOW) == []


def test_sync_removes_stale_row_when_fresh_source_marks_gift_expired():
    upsert_catalog([_gift_record("STALE")], now=NOW)

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            payload = {
                "data": [
                    {
                        "attributes": {
                            "title": "Old Gift",
                            "publication_date": int(
                                datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                            ),
                            "body": [
                                {
                                    "data": {
                                        "text": (
                                            "https://www.hero-wars.com/?nx_source=group_posting&gift_id=STALE "
                                            "works 24 hours"
                                        )
                                    }
                                }
                            ],
                        }
                    }
                ]
            }
            return json.dumps(payload)
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert result.gifts == []
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 0


def _save_account(alias="Alice", player_id="a1"):
    SessionManager.save(
        alias,
        {"headers": {"x-auth-token": "t"}, "player": {"id": player_id, "name": alias}},
    )


def _gift_record(gift_id="G1", platform="web", expires_at=None, reward=None):
    return GiftRecord(
        platform=platform,
        gift_id=gift_id,
        url=f"https://www.hero-wars.com/?nx_source=group_posting&gift_id={gift_id}",
        source="community",
        primary_source="community",
        created_at=NOW - timedelta(hours=1),
        expires_at=expires_at or NOW + timedelta(hours=24),
        reward=reward or [],
        seen_at=NOW,
    )


def test_pending_filters_facebook_and_terminal_claims():
    _save_account()
    upsert_catalog(
        [
            _gift_record("G1"),
            _gift_record("G2"),
            _gift_record("G3"),
            _gift_record("G4"),
            _gift_record("FB1", platform="facebook"),
        ],
        now=NOW,
    )
    record_claim(account="Alice", platform="web", gift_id="G2", status="claimed", now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G3", status="expired", now=NOW)
    # prune removes expired G3 immediately
    record_claim(account="Alice", platform="web", gift_id="G4", status="error", error="timeout", now=NOW)
    pending = {g.gift_id for g in get_pending_gifts("Alice", now=NOW)}
    assert pending == {"G1", "G4"}
    record_claim(account="Alice", platform="web", gift_id="G4", status="error", now=NOW)
    assert {g.gift_id for g in get_pending_gifts("Alice", now=NOW)} == {"G1", "G4"}
    record_claim(account="Alice", platform="web", gift_id="G4", status="error", now=NOW)
    assert {g.gift_id for g in get_pending_gifts("Alice", now=NOW)} == {"G1"}


def test_record_claim_expired_deletes_gift_and_keeps_claim_history():
    _save_account()
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G1", status="expired", now=NOW)
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 0
        claims = db.query(WebGiftClaim).all()
        assert len(claims) == 1
        assert claims[0].status == "expired"
        assert claims[0].gift_id == "G1"


def test_register_observed_gift_creates_entry_without_overwriting_existing():
    _save_account()
    record = register_observed_gift(
        platform="web",
        gift_id="OBS1",
        url="https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS1",
        source="userscript",
        now=NOW,
    )
    assert record.primary_source == "observe"
    assert record.expires_at == NOW + timedelta(hours=24)
    assert {g.gift_id for g in get_pending_gifts("Alice", now=NOW)} == {"OBS1"}

    original_url = "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS2"
    original_expiry = NOW + timedelta(hours=12)
    original_reward = [{"code": "starmoney", "name": "Emeralds", "amount": 500}]
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="OBS2",
                url=original_url,
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(days=2),
                expires_at=original_expiry,
                reward=original_reward,
                seen_at=NOW - timedelta(days=1),
            )
        ],
        now=NOW - timedelta(days=1),
    )
    observed = register_observed_gift(
        platform="web",
        gift_id="OBS2",
        url="https://www.hero-wars.com/?gift_id=OBS2&other=1",
        source="registration",
        now=NOW,
    )
    assert observed.url == original_url
    assert observed.expires_at == original_expiry
    assert observed.reward == original_reward
    assert observed.seen_at == NOW
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "OBS2"))
        assert row is not None
        assert row.seen_at == NOW


def test_register_observed_gift_rejects_unknown_gift_without_nx_source_marker():
    _save_account()
    for platform, url in [
        ("web", "https://www.hero-wars.com/?gift_id=G1"),
        ("web", "https://www.hero-wars.com/?nx_source=&gift_id=G1"),
        ("facebook", "https://www.facebook.com/?gift_id=G1"),
    ]:
        with pytest.raises(ValueError, match="nx_source"):
            register_observed_gift(
                platform=platform,
                gift_id="G1",
                url=url,
                source="url",
                now=NOW,
            )

    # 既存行は nx_source の無い URL でも更新できる（未知の gift_id のみ拒否する）。
    upsert_catalog([_gift_record("G1")], now=NOW)
    updated = register_observed_gift(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="url",
        now=NOW + timedelta(hours=1),
    )
    assert updated.seen_at == NOW + timedelta(hours=1)


def test_retention_deletes_expired_immediately_and_old_seen_rows(monkeypatch):
    monkeypatch.delenv("HW_GIFT_KEEP_DAYS", raising=False)
    _save_account()
    upsert_catalog(
        [
            _gift_record("EXPIRED", expires_at=NOW - timedelta(seconds=1)),
            _gift_record("KEEP"),
        ],
        now=NOW,
    )
    record_claim(account="Alice", platform="web", gift_id="EXPIRED", status="claimed", now=NOW)
    record_claim(account="Alice", platform="web", gift_id="KEEP", status="claimed", now=NOW)
    with get_write_session_local()() as db:
        keep = db.get(WebGift, ("web", "KEEP"))
        keep.seen_at = NOW - timedelta(days=8)
        db.commit()
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 2
        assert {
            (claim.platform, claim.gift_id)
            for claim in db.query(WebGiftClaim).all()
        } == {("web", "EXPIRED"), ("web", "KEEP")}
    pruned = prune_web_gifts(now=NOW)
    assert pruned == 2
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 0
        assert db.query(WebGiftClaim).count() == 2


def test_retention_boundary_and_zero_disables(monkeypatch):
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "7")
    upsert_catalog([_gift_record("BOUNDARY"), _gift_record("OLD")], now=NOW)
    with get_write_session_local()() as db:
        db.get(WebGift, ("web", "BOUNDARY")).seen_at = NOW - timedelta(days=7)
        db.get(WebGift, ("web", "OLD")).seen_at = NOW - timedelta(days=7, seconds=1)
        db.commit()
    assert prune_web_gifts(now=NOW) == 1
    with get_session_local()() as db:
        ids = {row.gift_id for row in db.query(WebGift).all()}
    assert ids == {"BOUNDARY"}

    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "0")
    with get_write_session_local()() as db:
        db.get(WebGift, ("web", "BOUNDARY")).seen_at = NOW - timedelta(days=30)
        db.commit()
    assert prune_web_gifts(now=NOW) == 0
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 1
    # Expired rows are still removed immediately even when age pruning is off.
    upsert_catalog([_gift_record("EXPIRED0", expires_at=NOW - timedelta(seconds=1))], now=NOW)
    assert prune_web_gifts(now=NOW) == 1
    with get_session_local()() as db:
        assert {row.gift_id for row in db.query(WebGift).all()} == {"BOUNDARY"}


def test_gift_keep_days_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "not-a-number")
    assert gift_keep_days() == 7
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "-1")
    assert gift_keep_days() == 7
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "999999999999999999999")
    assert gift_keep_days() == 7
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "36501")
    assert gift_keep_days() == 7
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "3")
    assert gift_keep_days() == 3

def test_parse_solfors_created_handles_rsc_dollar_d_prefix():
    assert parse_gift_datetime("$D2026-12-31T08:06:42.000Z") == datetime(2026, 12, 31, 8, 6, 42)
    gifts = parse_solfors_html(
        _solfors_html([{**SOLFORS_GIFTS[0], "created": "$D2026-12-31T08:06:42.000Z"}]),
        now=NOW,
    )
    assert gifts[0].created_at == datetime(2026, 12, 31, 8, 6, 42)


def test_parse_community_posts_handles_till_end_of_event_and_html_tags():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Event Gift",
                    "publication_date": int(
                        datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    '⚡️ <a href="https://www.hero-wars.com/?nx_source=group_posting&amp;gift_id=TILL1">link</a> '
                                    "The link works till the end of the event on<b> January 3, 2 AM UTC</b>, "
                                    "and the Shop stays till <b>January 4, 2 AM UTC.</b>"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = parse_community_posts(payload, now=NOW)
    assert len(gifts) == 1
    assert gifts[0].expires_at == datetime(2027, 1, 3, 2, 0)


def test_auxiliary_prefers_exact_expiry_attribute_and_added_time_fallback():
    lev_html = (
        '<li><time datetime="2027-01-01T08:00:00.000Z" '
        'data-gift-expires-at="2027-01-01T08:00:00.000Z" title="Expires Jan 1, 8:00 AM UTC">'
        'Expires</time><button data-href="/go/hero-wars/?gift_id=LV1"></button></li>'
    )
    lev = parse_levvvel_html(lev_html, now=NOW)
    assert len(lev) == 1
    assert lev[0].expires_at == datetime(2027, 1, 1, 8, 0)
    assert lev[0].explicit_expiry is True

    sim_html = (
        '<li><time datetime="2026-12-30T08:00:26.461Z">Added</time>'
        '<a href="https://www.hero-wars.com/?gift_id=SIM1">Claim</a></li>'
    )
    sim = parse_hw_simulator_html(sim_html, now=NOW)
    assert len(sim) == 1
    assert sim[0].created_at == datetime(2026, 12, 30, 8, 0, 26, 461000)
    assert sim[0].expires_at == datetime(2027, 1, 1, 8, 0, 26, 461000)


def test_merge_uses_auxiliary_explicit_expiry_over_derived_defaults():
    solfors = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    lev = parse_levvvel_html(
        '<li><time data-gift-expires-at="2027-01-01T12:00:00.000Z">x</time>'
        '<a href="https://www.hero-wars.com/?gift_id=GIFT_SOLFORS">x</a></li>',
        now=NOW,
    )
    merged = merge_gifts(solfors + lev, now=NOW)
    record = next(g for g in merged if g.gift_id == "GIFT_SOLFORS")
    assert record.expires_at == datetime(2027, 1, 1, 12, 0)
    assert record.primary_source == "solfors"


def test_record_claim_late_error_after_claimed_keeps_terminal_claim():
    _save_account()
    upsert_catalog([_gift_record("G1")], now=NOW)
    first = record_claim(
        account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW
    )
    late = record_claim(
        account="Alice",
        platform="web",
        gift_id="G1",
        status="error",
        error="late timeout",
        now=NOW + timedelta(minutes=5),
    )
    assert first["status"] == "claimed"
    assert late["status"] == "claimed"
    assert late["error"] is None
    assert late["attempts"] == 0
    assert late["claimed_at"] == first["claimed_at"]
    assert get_pending_gifts("Alice", now=NOW + timedelta(minutes=5)) == []
    with get_session_local()() as db:
        claim = db.get(WebGiftClaim, (db.query(WebGiftClaim).one().account_id, "web", "G1"))
        assert claim.status == "claimed"
        assert claim.attempts == 0


def test_prune_keeps_active_gift_claim_even_when_claimed_at_is_old(monkeypatch):
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "7")
    _save_account()
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    with get_write_session_local()() as db:
        claim = db.query(WebGiftClaim).one()
        claim.claimed_at = NOW - timedelta(days=30)
        db.commit()
    assert prune_web_gifts(now=NOW) == 0
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 1
        claim = db.query(WebGiftClaim).one()
        assert claim.status == "claimed"
    assert get_pending_gifts("Alice", now=NOW) == []


def test_sync_preserves_structured_reward_when_solfors_fails_next_time():
    _save_account()
    def working_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(_official_payload())
        if url == SOLFORS_URL:
            return _solfors_html(SOLFORS_GIFTS)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    first = sync_catalog(
        fetch=working_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert any(g.gift_id == "GIFT_UNTIL" for g in first.gifts)
    expected = SOLFORS_GIFTS[0]["reward"]

    def solfors_down_fetch(url):
        if url == SOLFORS_URL:
            raise RuntimeError("solfors down")
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(_official_payload())
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    second = sync_catalog(
        fetch=solfors_down_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert second.warnings
    stored = next(
        g for g in get_pending_gifts("Alice", now=NOW) if g.gift_id == "GIFT_UNTIL"
    )
    assert stored.reward == expected


def test_parse_solfors_expires_fallback_is_explicit():
    base = {
        "created": "2026-12-31T08:00:00Z",
        "text": "Gift",
        "type": "herowars",
        "status": "normal",
        "reward": [],
    }
    gifts = parse_solfors_html(
        _solfors_html(
            [
                {
                    **base,
                    "code": "EXP_NULL",
                    "expires_at": None,
                    "expires": "2027-01-05T02:00:00Z",
                },
                {
                    **base,
                    "code": "EXP_ONLY",
                    "expires": "2027-01-06T03:00:00Z",
                },
            ]
        ),
        now=NOW,
    )
    by_id = {g.gift_id: g for g in gifts}
    assert by_id["EXP_NULL"].expires_at == datetime(2027, 1, 5, 2, 0)
    assert by_id["EXP_NULL"].explicit_expiry is True
    assert by_id["EXP_ONLY"].expires_at == datetime(2027, 1, 6, 3, 0)
    assert by_id["EXP_ONLY"].explicit_expiry is True


def test_sync_preserves_name_only_solfors_reward_when_solfors_fails_next_time():
    _save_account()
    community_payload = {
        "data": [
            {
                "attributes": {
                    "title": "Name Only Gift",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=GIFT_NAMEONLY"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    solfors_gifts = [
        {
            "id": "9",
            "created": "2026-12-31T08:00:00Z",
            "text": "Name only",
            "code": "GIFT_NAMEONLY",
            "type": "herowars",
            "status": "normal",
            "reward": [{"name": "Emeralds"}],
        }
    ]

    def working_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(community_payload)
        if url == SOLFORS_URL:
            return _solfors_html(solfors_gifts)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(
        fetch=working_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    expected = [{"code": None, "name": "Emeralds", "amount": None}]
    stored = next(
        g for g in get_pending_gifts("Alice", now=NOW) if g.gift_id == "GIFT_NAMEONLY"
    )
    assert stored.reward == expected

    def solfors_down_fetch(url):
        if url == SOLFORS_URL:
            raise RuntimeError("solfors down")
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(community_payload)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(
        fetch=solfors_down_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    stored = next(
        g for g in get_pending_gifts("Alice", now=NOW) if g.gift_id == "GIFT_NAMEONLY"
    )
    assert stored.reward == expected
    assert stored.reward_is_title_fallback is False
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "GIFT_NAMEONLY"))
        assert row is not None
        assert bool(row.reward_is_title_fallback) is False


def test_sync_updates_old_title_fallback_even_when_source_contains_solfors():
    solfors_gifts = [
        {
            "id": "10",
            "created": "2026-12-31T08:00:00Z",
            "text": "Title fallback gift",
            "code": "GIFT_TITLE",
            "type": "herowars",
            "status": "normal",
            "reward": [],
        }
    ]

    def community_payload(title):
        return {
            "data": [
                {
                    "attributes": {
                        "title": title,
                        "publication_date": int(
                            datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                        ),
                        "body": [
                            {
                                "data": {
                                    "text": (
                                        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=GIFT_TITLE"
                                    )
                                }
                            }
                        ],
                    }
                }
            ]
        }

    def make_fetch(title):
        def fake_fetch(url):
            if url.startswith(COMMUNITY_API_URL.format(page=1)):
                return json.dumps(community_payload(title))
            if url == SOLFORS_URL:
                return _solfors_html(solfors_gifts)
            if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
                return "<html></html>"
            return json.dumps({"data": []})

        return fake_fetch

    sync_catalog(
        fetch=make_fetch("Old Official Title"),
        sleep=lambda _s: None,
        now=NOW,
        community_pages=1,
    )
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "GIFT_TITLE"))
        assert row is not None
        assert "solfors" in row.source
        assert row.reward_json == [
            {"code": None, "name": "Old Official Title", "amount": None}
        ]
        assert bool(row.reward_is_title_fallback) is True

    sync_catalog(
        fetch=make_fetch("New Official Title"),
        sleep=lambda _s: None,
        now=NOW,
        community_pages=1,
    )
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "GIFT_TITLE"))
        assert row is not None
        assert "solfors" in row.source
        assert row.reward_json == [
            {"code": None, "name": "New Official Title", "amount": None}
        ]
        assert bool(row.reward_is_title_fallback) is True


def test_auxiliary_expiry_is_bounded_to_current_item_block():
    sim_html = (
        '<ul>'
        '<li class="gift-item">'
        '<time datetime="2027-01-01T08:00:00.000Z">Added</time>'
        '<div>expires January 2, 2 AM UTC</div>'
        '<ul><li class="reward">'
        '<a href="https://www.hero-wars.com/?gift_id=SIM_A">Claim</a>'
        '</li></ul>'
        '</li>'
        '<li class="gift-item">'
        '<time datetime="2027-01-01T09:00:00.000Z">Added</time>'
        '<div>expires January 3, 3 AM UTC</div>'
        '<ul><li class="reward">'
        '<a href="https://www.hero-wars.com/?gift_id=SIM_B">Claim</a>'
        '</li></ul>'
        '</li>'
        '</ul>'
    )
    sim = {g.gift_id: g for g in parse_hw_simulator_html(sim_html, now=NOW)}
    assert sim["SIM_A"].expires_at == datetime(2027, 1, 2, 2, 0)
    assert sim["SIM_B"].expires_at == datetime(2027, 1, 3, 3, 0)

    lev_html = (
        '<li class="gift-item">'
        '<time data-gift-expires-at="2027-01-02T08:00:00.000Z">x</time>'
        '<a href="https://www.hero-wars.com/?gift_id=LV_A">A</a>'
        '</li>'
        '<li class="gift-item">'
        '<time data-gift-expires-at="2027-01-03T08:00:00.000Z">x</time>'
        '<a href="https://www.hero-wars.com/?gift_id=LV_B">B</a>'
        '</li>'
    )
    lev = {g.gift_id: g for g in parse_levvvel_html(lev_html, now=NOW)}
    assert lev["LV_A"].expires_at == datetime(2027, 1, 2, 8, 0)
    assert lev["LV_B"].expires_at == datetime(2027, 1, 3, 8, 0)


def test_cmd_web_gift_status_raw_registered_and_unregistered_alias(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_status
    from hw_genie.core.client import AccountNotFoundError

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    cmd_web_gift_status(Namespace(account="alice", dry_run=True, raw=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"] == "Alice"
    assert [g["gift_id"] for g in payload["gifts"]] == ["G1"]

    with pytest.raises(AccountNotFoundError):
        cmd_web_gift_status(Namespace(account="Ghost", dry_run=True, raw=False))


def test_cmd_web_gift_status_accepts_registered_account_with_empty_config(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_status
    from hw_genie.core.database import Account

    with get_write_session_local()() as db:
        db.add(Account(player_id="dave-1", alias="Dave"))
        db.commit()
    assert SessionManager.load("Dave") == {}
    cmd_web_gift_status(Namespace(account="dave", dry_run=True, raw=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"account": "Dave", "gifts": []}


def test_cmd_web_gift_result_raw_registered_and_unregistered_alias(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_result
    from hw_genie.core.client import AccountNotFoundError

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    cmd_web_gift_result(Namespace(account="Alice", raw=True, limit=50))
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"] == "Alice"
    assert [c["gift_id"] for c in payload["claims"]] == ["G1"]

    with pytest.raises(AccountNotFoundError):
        cmd_web_gift_result(Namespace(account="Ghost", raw=True, limit=50))


def test_web_gift_display_sanitizes_account_and_claim_cells(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands

    bad_account = "C\x1b[31marol\n|X"
    commands.print_gift_table(bad_account, [], now=NOW)
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "[31m" not in out
    assert "\n|X" not in out
    assert "C arol \\|X" in out

    commands.print_gift_table(bad_account, [_gift_record("G1")], now=NOW)
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "[31m" not in out
    assert "C arol \\|X" in out

    monkeypatch.setattr(
        commands, "resolve_registered_account", lambda account: bad_account
    )
    monkeypatch.setattr(commands, "list_claims", lambda account, limit: [])
    commands.cmd_web_gift_result(Namespace(account=bad_account, raw=False, limit=50))
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "for C arol \\|X." in out

    monkeypatch.setattr(
        commands,
        "list_claims",
        lambda account, limit: [
            {
                "account": bad_account,
                "platform": "web",
                "gift_id": "G\x1b[31m1\n|P",
                "status": "error",
                "claimed_at": "2026-12-31T08:00:00Z",
                "attempts": 1,
                "error": "boom\x1b[31m\n|err",
            }
        ],
    )
    commands.cmd_web_gift_result(Namespace(account=bad_account, raw=False, limit=50))
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "[31m" not in out
    assert "\n|P" not in out
    assert "C arol \\|X" in out
    assert "G 1 \\|P" in out
    assert "boom  \\|err" in out


def test_cmd_web_gift_sync_dry_run_prints_counts_and_warnings(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(
            gifts=[_gift_record("G1")],
            warnings=["solfors: down"],
            source_counts={"community": 1, "solfors": 0, "levvvel": 0},
            source_failures={"solfors": "down"},
        ),
    )
    commands.cmd_web_gift_sync(Namespace(dry_run=True))
    out = capsys.readouterr().out
    assert "Warning: solfors: down" in out
    assert "Source warning" not in out
    assert "Dry-run" in out
    assert "community: success (1 gift(s))" in out
    assert "solfors: error (0 gift(s))" in out
    assert "levvvel: success (0 gift(s))" in out
    assert "skipped" not in out


def test_cmd_web_gift_status_handler_sync_warning_and_failure_exit(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(warnings=["levvvel: down"]),
    )
    commands.cmd_web_gift_status(Namespace(account="Alice", dry_run=False, raw=False))
    out = capsys.readouterr().out
    assert "Warning: levvvel: down" in out
    assert "Source warning" not in out
    assert "G1" in out

    def boom(*args, **kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(commands, "get_pending_gifts", boom)
    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_status(Namespace(account="Alice", dry_run=True, raw=False))
    assert exc.value.code == 1
    assert "db unavailable" in capsys.readouterr().out


def test_community_urls_only_accept_https_allowed_hosts():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Mixed URLs",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    '<a href="javascript:alert(1)?gift_id=BADJS">js</a> '
                                    '<a href="http://www.hero-wars.com/?gift_id=HTTP">http</a> '
                                    '<a href="https://evil.example.com/?gift_id=EVIL">evil</a> '
                                    '<a href="https://www.facebook.com.evil.example/?gift_id=EVIL2">evil2</a> '
                                    '<a href="https://user:pass@www.hero-wars.com/?gift_id=USERINFO">u</a> '
                                    '<a href="https://www.hero-wars.com:8443/?gift_id=PORT">p</a> '
                                    '<a href="https://www.facebook.com/?nx_source=group_posting&gift_id=FB1">fb</a> '
                                    '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=OK1">ok</a>'
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = parse_community_posts(payload, now=NOW)
    by_id = {g.gift_id: g for g in gifts}
    assert set(by_id) == {"FB1", "OK1"}
    assert by_id["FB1"].platform == "facebook"
    assert by_id["OK1"].platform == "web"


def test_register_observed_gift_rejects_invalid_url_and_platform():
    invalid_cases = [
        ("web", "javascript:alert(1)?gift_id=OBS"),
        ("web", "http://www.hero-wars.com/?gift_id=OBS"),
        ("web", "https://evil.example.com/?gift_id=OBS"),
        ("web", "https://www.facebook.com/?gift_id=OBS"),
        ("facebook", "https://www.hero-wars.com/?gift_id=OBS"),
        ("web", "https://www.hero-wars.com/?gift_id=OBS&pad=" + "a" * 1100),
        ("web", "https://user:pass@www.hero-wars.com/?gift_id=OBS"),
        ("web", "https://www.hero-wars.com:8443/?gift_id=OBS"),
        ("web", "https://www.hero-wars.com/?gift_id=OTHER"),
        ("web", "https://www.hero-wars.com/?nx_source=group_posting"),
    ]
    for platform, url in invalid_cases:
        with pytest.raises(ValueError):
            register_observed_gift(
                platform=platform,
                gift_id="OBS",
                url=url,
                source="userscript",
                now=NOW,
            )
    with pytest.raises(ValueError):
        register_observed_gift(
            platform="switch",
            gift_id="OBS",
            url="https://www.hero-wars.com/?gift_id=OBS",
            source="userscript",
            now=NOW,
        )
    fb = register_observed_gift(
        platform="facebook",
        gift_id="OBS_FB",
        url="https://www.facebook.com/?nx_source=group_posting&gift_id=OBS_FB",
        source="userscript",
        now=NOW,
    )
    assert fb.platform == "facebook"
    assert fb.url == "https://www.facebook.com/?nx_source=group_posting&gift_id=OBS_FB"


def test_parse_expiry_rejects_far_year_rollover_boundary():
    base = datetime(2026, 1, 1, 0, 0)
    ok_179, explicit_179 = parse_expiry_text("until June 29, 0 AM UTC", base)
    assert explicit_179 is True
    assert ok_179 == datetime(2026, 6, 29, 0, 0)
    ok_180, explicit_180 = parse_expiry_text("until June 30, 0 AM UTC", base)
    assert explicit_180 is True
    assert ok_180 == datetime(2026, 6, 30, 0, 0)
    assert parse_expiry_text("until July 1, 0 AM UTC", base) == (None, False)
    assert parse_expiry_text("expires December 28, 2 AM UTC", base) == (None, False)


def test_auxiliary_hw_simulator_uses_created_at_for_expiry_text_base():
    sim_html = (
        '<li><time datetime="2026-12-30T08:00:00.000Z">Added</time>'
        "<div>expires December 28, 2 AM UTC</div>"
        '<a href="https://www.hero-wars.com/?gift_id=SIM_OLD">Claim</a></li>'
    )
    sim = parse_hw_simulator_html(sim_html, now=NOW)
    assert len(sim) == 1
    assert sim[0].created_at == datetime(2026, 12, 30, 8, 0)
    assert sim[0].expires_at == datetime(2027, 1, 1, 8, 0)
    assert sim[0].explicit_expiry is False


def test_parse_community_posts_falls_back_when_publication_date_is_null():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Null Publication",
                    "publication_date": None,
                    "created_at": int(
                        datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=CREATED_FALLBACK"
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = parse_community_posts(payload, now=NOW)
    assert len(gifts) == 1
    assert gifts[0].created_at == datetime(2026, 12, 30, 9, 0)
    assert gifts[0].expires_at == datetime(2027, 1, 1, 9, 0)


def test_parse_solfors_dedupes_by_platform_and_code():
    gifts = parse_solfors_html(
        _solfors_html(
            [
                {
                    "id": "1",
                    "created": "2026-12-31T08:00:00Z",
                    "text": "web",
                    "code": "SAME_CODE",
                    "type": "herowars",
                    "status": "normal",
                    "reward": [],
                },
                {
                    "id": "2",
                    "created": "2026-12-31T08:00:00Z",
                    "text": "fb",
                    "code": "SAME_CODE",
                    "type": "facebook",
                    "status": "normal",
                    "reward": [],
                },
            ]
        ),
        now=NOW,
    )
    assert sorted((g.platform, g.gift_id) for g in gifts) == [
        ("facebook", "SAME_CODE"),
        ("web", "SAME_CODE"),
    ]


def test_sync_pruned_includes_deleted_expired_gifts():
    upsert_catalog([_gift_record("STALE_COUNT")], now=NOW)

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            payload = {
                "data": [
                    {
                        "attributes": {
                            "title": "Old Gift",
                            "publication_date": int(
                                datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                            ),
                            "body": [
                                {
                                    "data": {
                                        "text": (
                                            "https://www.hero-wars.com/?nx_source=group_posting&gift_id=STALE_COUNT "
                                            "works 24 hours"
                                        )
                                    }
                                }
                            ],
                        }
                    }
                ]
            }
            return json.dumps(payload)
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert result.pruned == 1


def test_multi_web_gift_routine_resolves_registered_alias_like_status():
    from hw_genie.core.client import AccountNotFoundError
    from hw_genie.runner import web_gift_status_routine

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    result = web_gift_status_routine(None, "alice")  # type: ignore[arg-type]
    assert result.account == "Alice"
    assert [g.gift_id for g in result.gifts] == ["G1"]
    with pytest.raises(AccountNotFoundError):
        web_gift_status_routine(None, "Ghost")  # type: ignore[arg-type]


def test_community_url_extraction_strips_trailing_punctuation():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Punctuated",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "See (https://www.hero-wars.com/?nx_source=group_posting&gift_id=TRAIL1). "
                                    "Also https://www.hero-wars.com/?nx_source=group_posting&gift_id=TRAIL2,"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = parse_community_posts(payload, now=NOW)
    by_id = {g.gift_id: g for g in gifts}
    assert set(by_id) == {"TRAIL1", "TRAIL2"}
    assert (
        by_id["TRAIL1"].url
        == "https://www.hero-wars.com/?nx_source=group_posting&gift_id=TRAIL1"
    )
    assert (
        by_id["TRAIL2"].url
        == "https://www.hero-wars.com/?nx_source=group_posting&gift_id=TRAIL2"
    )


def test_auxiliary_href_keeps_full_query_and_matches_gift_id():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUXQ&extra=1">'
        "x</a></li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=OTHER&extra=2">y</a>'
        "gift_id=AUXQ2"
        "</li>"
    )
    parsed = {g.gift_id: g for g in parse_levvvel_html(html, now=NOW)}
    assert (
        parsed["AUXQ"].url
        == "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUXQ&extra=1"
    )
    assert parsed["AUXQ2"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUXQ2"
    )


def test_auxiliary_normalizes_bare_urls_with_nx_source_and_preserves_query():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=AUXN&extra=1">web</a>'
        "</li>"
        '<li class="gift-item">'
        '<a href="https://www.facebook.com/?gift_id=AUX_FB2">fb</a>'
        "</li>"
    )
    parsed = {g.gift_id: g for g in parse_levvvel_html(html, now=NOW)}
    assert parsed["AUXN"].platform == "web"
    assert parsed["AUXN"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUXN&extra=1"
    )
    assert parsed["AUX_FB2"].platform == "facebook"
    assert parsed["AUX_FB2"].url == (
        "https://www.facebook.com/?nx_source=group_posting&gift_id=AUX_FB2"
    )


def test_auxiliary_long_bare_url_falls_back_to_canonical_url():
    base = "https://www.hero-wars.com/?gift_id=LONG_AUX&pad="
    long_url = base + "a" * (1020 - len(base))
    assert len(long_url) <= 1024
    assert len(long_url) + len("nx_source=group_posting&") > 1024
    html = (
        '<li class="gift-item">'
        f'<a href="{long_url}">long</a>'
        "</li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=AUX_OK">ok</a>'
        "</li>"
    )
    parsed = {g.gift_id: g for g in parse_levvvel_html(html, now=NOW)}
    assert set(parsed) == {"LONG_AUX", "AUX_OK"}
    assert parsed["LONG_AUX"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=LONG_AUX"
    )
    assert parsed["AUX_OK"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUX_OK"
    )


def test_auxiliary_replaces_blank_nx_source_without_duplicating():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=&gift_id=AUX_EMPTY">'
        "empty</a></li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=%20&gift_id=AUX_SPACE&extra=1">'
        "space</a></li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=group_posting_boxweb&gift_id=AUX_KEEP&extra=2">'
        "keep</a></li>"
    )
    parsed = {g.gift_id: g for g in parse_levvvel_html(html, now=NOW)}
    assert parsed["AUX_EMPTY"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUX_EMPTY"
    )
    assert parsed["AUX_SPACE"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUX_SPACE&extra=1"
    )
    assert parsed["AUX_KEEP"].url == (
        "https://www.hero-wars.com/?nx_source=group_posting_boxweb&gift_id=AUX_KEEP&extra=2"
    )


def test_auxiliary_does_not_fallback_to_canonical_on_non_length_validation_error(
    monkeypatch,
):
    from hw_genie.core import web_gifts

    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=AUX_BAD">'
        "bad</a></li>"
    )
    bad_urls = [
        "https://www.facebook.com/?nx_source=group_posting&gift_id=AUX_BAD",
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OTHER",
    ]
    for bad_url in bad_urls:
        monkeypatch.setattr(
            web_gifts,
            "_with_nx_source",
            lambda url, platform, *, default_nx_source, bad=bad_url: bad,
        )
        assert parse_levvvel_html(html, now=NOW) == []


def test_auxiliary_preserves_first_nx_source_position_when_normalizing():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=AUX_MID&nx_source=&extra=1">'
        "mid</a></li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=AUX_MID_DUP&nx_source=one&extra=1&nx_source=two">'
        "dup</a></li>"
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=AUX_MIX&nx_source=&nx_source=two&extra=1">'
        "mix</a></li>"
    )
    parsed = {g.gift_id: g for g in parse_levvvel_html(html, now=NOW)}
    assert set(parsed) == {"AUX_MID", "AUX_MID_DUP", "AUX_MIX"}
    assert parsed["AUX_MID"].url == (
        "https://www.hero-wars.com/?gift_id=AUX_MID&nx_source=group_posting&extra=1"
    )
    assert parsed["AUX_MID_DUP"].url == (
        "https://www.hero-wars.com/?gift_id=AUX_MID_DUP&nx_source=one&extra=1"
    )
    assert parsed["AUX_MIX"].url == (
        "https://www.hero-wars.com/?gift_id=AUX_MIX&nx_source=two&extra=1"
    )


def test_auxiliary_normalizes_duplicate_top_level_nx_source():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?nx_source=one&nx_source=two&gift_id=AUX_DUP">'
        "dup</a></li>"
    )
    parsed = parse_levvvel_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].url == (
        "https://www.hero-wars.com/?nx_source=one&gift_id=AUX_DUP"
    )


def test_auxiliary_normalizes_facebook_payload_nx_source_markers():
    import urllib.parse

    def encoded_payload(payload: dict) -> str:
        return urllib.parse.quote(
            json.dumps(payload, separators=(",", ":")), safe=""
        )

    def parse_fb_url(url: str) -> str:
        html = f'<li class="gift-item"><a href="{url}">fb</a></li>'
        parsed = parse_levvvel_html(html, now=NOW)
        assert len(parsed) == 1
        assert parsed[0].platform == "facebook"
        return parsed[0].url

    for raw_marker in ("", "   "):
        payload = {"nx_source": raw_marker, "gift_id": "FB_EMPTY"}
        url = "https://www.facebook.com/?payload=" + encoded_payload(payload)
        normalized = parse_fb_url(url)
        expected_payload = {"nx_source": "group_posting", "gift_id": "FB_EMPTY"}
        assert normalized == (
            "https://www.facebook.com/?payload="
            + encoded_payload(expected_payload)
        )

    payload_nonempty = {"nx_source": "from_payload", "gift_id": "FB_PAYLOAD"}
    payload_url = "https://www.facebook.com/?payload=" + encoded_payload(
        payload_nonempty
    )
    assert parse_fb_url(
        "https://www.facebook.com/?nx_source=&payload="
        + encoded_payload(payload_nonempty)
    ) == payload_url
    assert parse_fb_url(
        "https://www.facebook.com/?nx_source=from_top&payload="
        + encoded_payload(payload_nonempty)
    ) == payload_url
    assert parse_fb_url(
        "https://www.facebook.com/?nx_source=from_top&payload="
        + encoded_payload({"nx_source": "  ", "gift_id": "FB_PAYLOAD"})
    ) == (
        "https://www.facebook.com/?payload="
        + encoded_payload({"nx_source": "from_top", "gift_id": "FB_PAYLOAD"})
    )

    normal_payload = {"nx_source": "group_posting", "gift_id": "FB_NORMAL"}
    normal_payload_url = (
        "https://www.facebook.com/?payload=" + encoded_payload(normal_payload)
    )
    assert parse_fb_url(normal_payload_url) == normal_payload_url

    normal_top = "https://www.facebook.com/?nx_source=group_posting&gift_id=FB_TOP"
    assert parse_fb_url(normal_top) == normal_top


def test_auxiliary_facebook_payload_without_nx_source_is_normalized():
    import urllib.parse

    payload = json.dumps({"gift_id": "AUX_FB_PAYLOAD"}, separators=(",", ":"))
    fb_url = (
        "https://www.facebook.com/gaming/play/1701433570146040/"
        "?context_type=SOLO&source=fb_gg_url&payload="
        + urllib.parse.quote(payload, safe="")
    )
    html = f'<li class="gift-item"><a href="{fb_url}">fb</a></li>'
    parsed = parse_levvvel_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].platform == "facebook"
    assert parsed[0].gift_id == "AUX_FB_PAYLOAD"
    assert parsed[0].url == fb_url.replace(
        "?", "?nx_source=group_posting&", 1
    )


def test_parse_community_posts_skips_bare_urls_while_auxiliary_extracts_them():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Marker Required",
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?gift_id=COMM_BARE "
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=COMM_OK"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    parsed = parse_community_posts(payload, now=NOW)
    assert {g.gift_id for g in parsed} == {"COMM_OK"}


def test_parse_community_posts_resolves_expiry_per_url():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Multiple Links",
                    "publication_date": int(
                        datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=MULTI_A">A</a> '
                                    "works until January 5, 2 AM UTC. "
                                    '<a href="https://www.hero-wars.com/?nx_source=group_posting&gift_id=MULTI_B">B</a> '
                                    "works 36 hours."
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = {g.gift_id: g for g in parse_community_posts(payload, now=NOW)}
    assert gifts["MULTI_A"].expires_at == datetime(2027, 1, 5, 2, 0)
    assert gifts["MULTI_A"].explicit_expiry is True
    assert gifts["MULTI_B"].expires_at == datetime(2026, 12, 31, 20, 0)
    assert gifts["MULTI_B"].explicit_expiry is True


def test_levvvel_datetime_attribute_beats_derived_duration():
    html = (
        '<li><time datetime="2027-01-02T08:00:00.000Z">Added</time>'
        '<span>works 24 hours</span>'
        '<a href="https://www.hero-wars.com/?gift_id=LV_DUR">Claim</a></li>'
    )
    parsed = parse_levvvel_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].expires_at == datetime(2027, 1, 2, 8, 0)
    assert parsed[0].explicit_expiry is True


def test_auxiliary_expiry_text_is_not_double_unescaped():
    html = (
        '<div data-gift="gift_id=TXT1">'
        "works &amp;#117;ntil January 5, 2 AM UTC"
        "</div>"
    )
    parsed = parse_hw_simulator_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].explicit_expiry is False
    assert parsed[0].expires_at == NOW + timedelta(hours=24)


def test_parse_expiry_skips_invalid_until_match_and_falls_back():
    base = datetime(2026, 12, 31, 8, 0)
    expires, explicit = parse_expiry_text(
        "until December 28, 2 AM UTC and until January 5, 2 AM UTC", base
    )
    assert explicit is True
    assert expires == datetime(2027, 1, 5, 2, 0)
    duration_expires, duration_explicit = parse_expiry_text(
        "expires February 30, 2 AM UTC; works 24 hours", base
    )
    assert duration_explicit is True
    assert duration_expires == base + timedelta(hours=24)


def test_delete_gifts_keeps_claim_history():
    from hw_genie.core.web_gifts import delete_gifts

    _save_account()
    upsert_catalog([_gift_record("DEL1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="DEL1", status="claimed", now=NOW)
    assert delete_gifts([("web", "DEL1")]) == 1
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 0
        claim = db.query(WebGiftClaim).one()
        assert claim.status == "claimed"
        assert claim.gift_id == "DEL1"


def test_expired_claim_and_other_account_history_are_retained_and_displayed(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_result

    _save_account("Alice", "a1")
    _save_account("Bob", "b1")
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    record_claim(account="Bob", platform="web", gift_id="G1", status="expired", now=NOW)
    with get_session_local()() as db:
        assert db.query(WebGift).count() == 0
        statuses = {
            (claim.status, claim.gift_id) for claim in db.query(WebGiftClaim).all()
        }
    assert statuses == {("claimed", "G1"), ("expired", "G1")}

    cmd_web_gift_result(Namespace(account=None, raw=False, limit=50))
    out = capsys.readouterr().out
    assert "Alice" in out and "Bob" in out
    assert "claimed" in out and "expired" in out


def test_sync_updates_legacy_title_fallback_row_with_false_flag():
    with get_write_session_local()() as db:
        db.add(
            WebGift(
                platform="web",
                gift_id="GIFT_LEGACY",
                url="https://www.hero-wars.com/?gift_id=GIFT_LEGACY",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(hours=24),
                reward_json=[{"code": None, "name": "Old Official Title", "amount": None}],
                reward_is_title_fallback=False,
                seen_at=NOW - timedelta(hours=1),
                updated_at=NOW - timedelta(hours=1),
            )
        )
        db.commit()

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "New Official Title",
                                "publication_date": int(
                                    datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=GIFT_LEGACY"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "GIFT_LEGACY"))
        assert row is not None
        assert row.reward_json == [
            {"code": None, "name": "New Official Title", "amount": None}
        ]
        assert bool(row.reward_is_title_fallback) is True


def test_cmd_web_gift_status_ambiguous_case_alias_raises(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_status
    from hw_genie.core.client import AccountAmbiguityError

    _save_account("Carol", "c1")
    _save_account("carol", "c2")
    with pytest.raises(AccountAmbiguityError):
        cmd_web_gift_status(Namespace(account="CAROL", dry_run=True, raw=False))


def test_explicit_expiry_is_persisted_and_restored():
    _save_account()
    explicit = NOW + timedelta(hours=5)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXP_DB",
                url="https://www.hero-wars.com/?gift_id=EXP_DB",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
            ),
            _gift_record("DERIVED_DB"),
        ],
        now=NOW,
    )
    with get_session_local()() as db:
        assert bool(db.get(WebGift, ("web", "EXP_DB")).expires_explicit) is True
        assert bool(db.get(WebGift, ("web", "DERIVED_DB")).expires_explicit) is False
    records = {g.gift_id: g for g in get_pending_gifts("Alice", now=NOW)}
    assert records["EXP_DB"].explicit_expiry is True
    assert records["EXP_DB"].expires_at == explicit
    assert records["DERIVED_DB"].explicit_expiry is False


def test_merge_sets_explicit_expiry_from_candidates():
    community = parse_community_posts(_official_payload(), now=NOW)
    solfors = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    merged = {g.gift_id: g for g in merge_gifts(community + solfors, now=NOW)}
    assert merged["GIFT_UNTIL"].explicit_expiry is True
    assert merged["GIFT_24H"].explicit_expiry is True
    assert merged["GIFT_DEFAULT"].explicit_expiry is False
    assert merged["GIFT_SOLFORS"].explicit_expiry is False


def test_merge_existing_explicit_and_derived_expiry_precedence():
    from hw_genie.core.web_gifts import _merge_existing_record

    def record(platform_source, expires_at, explicit):
        return GiftRecord(
            platform="web",
            gift_id="G1",
            url="https://www.hero-wars.com/?gift_id=G1",
            source=platform_source,
            primary_source=platform_source,
            created_at=NOW,
            expires_at=expires_at,
            reward=[],
            seen_at=NOW,
            explicit_expiry=explicit,
        )

    existing = record("solfors", NOW + timedelta(hours=10), True)
    fresh = record("community", NOW + timedelta(hours=5), False)
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == existing.expires_at
    assert merged.explicit_expiry is True

    existing = record("community", NOW + timedelta(hours=5), False)
    fresh = record("solfors", NOW + timedelta(hours=10), True)
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == fresh.expires_at
    assert merged.explicit_expiry is True

    existing = record("community", NOW + timedelta(hours=5), True)
    fresh = record("solfors", NOW + timedelta(hours=10), True)
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == existing.expires_at
    assert merged.explicit_expiry is True

    existing = record("solfors", NOW + timedelta(hours=5), True)
    fresh = record("community", NOW + timedelta(hours=10), True)
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == fresh.expires_at
    assert merged.explicit_expiry is True

    existing = record("community", NOW + timedelta(hours=24), False)
    fresh = record("community", NOW + timedelta(hours=30), False)
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == NOW + timedelta(hours=24)
    assert merged.explicit_expiry is False


def test_repeated_sync_without_created_at_or_expiry_does_not_extend():
    _save_account()
    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "No Dates",
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=NO_DATE"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    first = {g.gift_id: g for g in get_pending_gifts("Alice", now=NOW)}["NO_DATE"]
    assert first.expires_at == NOW + timedelta(hours=24)
    assert first.explicit_expiry is False

    sync_catalog(
        fetch=fake_fetch,
        sleep=lambda _s: None,
        now=NOW + timedelta(hours=6),
        community_pages=1,
    )
    second = {
        g.gift_id: g for g in get_pending_gifts("Alice", now=NOW + timedelta(hours=6))
    }["NO_DATE"]
    assert second.expires_at == NOW + timedelta(hours=24)
    assert second.explicit_expiry is False


def test_auxiliary_facebook_url_sets_facebook_platform():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.facebook.com/?gift_id=AUX_FB">fb</a>'
        "</li>"
    )
    parsed = parse_levvvel_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].platform == "facebook"
    assert parsed[0].gift_id == "AUX_FB"
    assert (
        parsed[0].url
        == "https://www.facebook.com/?nx_source=group_posting&gift_id=AUX_FB"
    )


def test_facebook_payload_url_registers_as_observed_gift():
    from hw_genie.core.web_gifts import gift_id_from_url

    gifts = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    fb = next(g for g in gifts if g.gift_id == "GIFT_FB")
    assert gift_id_from_url(fb.url) == "GIFT_FB"
    record = register_observed_gift(
        platform="facebook",
        gift_id="GIFT_FB",
        url=fb.url,
        source="userscript",
        now=NOW,
    )
    assert record.platform == "facebook"
    assert record.url == fb.url
    with pytest.raises(ValueError):
        register_observed_gift(
            platform="facebook",
            gift_id="OTHER_FB",
            url=fb.url,
            source="userscript",
            now=NOW,
        )


def test_register_observed_gift_rejects_invalid_gift_id_and_source():
    valid_url = "https://www.hero-wars.com/?gift_id=OBS"
    for bad_id in ["bad|id", "bad id", "bad\nid", "x" * 129]:
        with pytest.raises(ValueError):
            register_observed_gift(
                platform="web",
                gift_id=bad_id,
                url=valid_url,
                source="userscript",
                now=NOW,
            )
    for bad_source in [123, "bad|src", "a" * 65, "bad\nsrc"]:
        with pytest.raises(ValueError):
            register_observed_gift(
                platform="web",
                gift_id="OBS",
                url=valid_url,
                source=bad_source,  # type: ignore[arg-type]
                now=NOW,
            )


def test_sync_continues_when_delete_gifts_fails(monkeypatch):
    _save_account()
    from hw_genie.core import web_gifts as core_web_gifts

    def boom(keys, *, _sync_read=True):
        raise RuntimeError("delete failed")

    monkeypatch.setattr(core_web_gifts, "delete_gifts", boom)

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Expired",
                                "publication_date": int(
                                    datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": (
                                                "https://www.hero-wars.com/?nx_source=group_posting&gift_id=DEL_FAIL "
                                                "works 24 hours"
                                            )
                                        }
                                    }
                                ],
                            }
                        },
                        {
                            "attributes": {
                                "title": "Active",
                                "publication_date": int(
                                    datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": (
                                                "https://www.hero-wars.com/?nx_source=group_posting&gift_id=KEEP_SYNC "
                                                "works 24 hours"
                                            )
                                        }
                                    }
                                ],
                            }
                        },
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert any(
        w.startswith("delete_gifts:") and "delete failed" in w
        for w in result.warnings
    )
    assert result.upserted == 1
    assert [g.gift_id for g in get_pending_gifts("Alice", now=NOW)] == ["KEEP_SYNC"]


def test_sync_preserves_future_explicit_expiry_against_derived_expired_candidate():
    explicit = NOW + timedelta(hours=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_KEEP",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_KEEP",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
            )
        ],
        now=NOW,
    )

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Derived Old",
                                "publication_date": int(
                                    datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": (
                                                "https://www.hero-wars.com/?nx_source=group_posting&gift_id=EXPLICIT_KEEP"
                                            )
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "EXPLICIT_KEEP"))
        assert row is not None
        assert row.expires_at == explicit
        assert bool(row.expires_explicit) is True
    assert result.gifts == []


def test_external_parsers_skip_invalid_gift_ids_and_duplicate_query_ids():
    community_payload = {
        "data": [
            {
                "attributes": {
                    "title": "Invalid",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1&gift_id=G2 "
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=bad%7Cid "
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=" + "x" * 129
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    assert parse_community_posts(community_payload, now=NOW) == []

    solfors_html = _solfors_html(
        [
            {
                "id": "1",
                "created": "2026-12-31T08:00:00Z",
                "text": "bad",
                "code": "BAD|ID",
                "type": "herowars",
                "status": "normal",
                "reward": [],
            },
            {
                "id": "2",
                "created": "2026-12-31T08:00:00Z",
                "text": "bad2",
                "code": "bad id",
                "type": "herowars",
                "status": "normal",
                "reward": [],
            },
        ]
    )
    assert parse_solfors_html(solfors_html, now=NOW) == []

    aux_html = (
        '<li class="gift"><div>gift_id=bad|id</div></li>'
        '<li class="gift"><div>gift_id=bad!id</div></li>'
        '<li class="gift"><div>gift_id=' + "x" * 129 + "</div></li>"
    )
    assert parse_levvvel_html(aux_html, now=NOW) == []


def test_facebook_payload_url_is_parsed_by_community_and_auxiliary_sources():
    gifts = parse_solfors_html(_solfors_html(SOLFORS_GIFTS), now=NOW)
    fb_url = next(g for g in gifts if g.gift_id == "GIFT_FB").url
    assert "gift_id=" not in fb_url

    community_payload = {
        "data": [
            {
                "attributes": {
                    "title": "FB Community",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": f'<a href="{fb_url}">fb</a>'
                            }
                        }
                    ],
                }
            }
        ]
    }
    community = parse_community_posts(community_payload, now=NOW)
    assert len(community) == 1
    assert community[0].platform == "facebook"
    assert community[0].gift_id == "GIFT_FB"
    assert community[0].url == fb_url

    aux_html = f'<li class="gift-item"><a href="{fb_url}">fb</a></li>'
    aux = parse_levvvel_html(aux_html, now=NOW)
    assert len(aux) == 1
    assert aux[0].platform == "facebook"
    assert aux[0].gift_id == "GIFT_FB"
    assert aux[0].url == fb_url


def test_parse_expiry_duration_overflow_returns_none():
    base = datetime(2026, 12, 31, 8, 0)
    assert parse_expiry_text("works 999999999999999999999 hours", base) == (
        None,
        False,
    )


def test_build_status_result_uses_exception_type_for_empty_message(monkeypatch):
    from hw_genie.commands import web_gifts as commands

    def boom(*args, **kwargs):
        raise ValueError("")

    monkeypatch.setattr(commands, "get_pending_gifts", boom)
    result = commands.build_status_result("Alice")
    assert result.account == "Alice"
    assert result.error == "ValueError"
    assert result.gifts == []


def test_cmd_web_gift_result_empty_account_is_rejected(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_result
    from hw_genie.core.client import AccountNotFoundError

    _save_account("Alice")
    with pytest.raises(AccountNotFoundError):
        cmd_web_gift_result(Namespace(account="", raw=False, limit=50))
    with pytest.raises(AccountNotFoundError):
        cmd_web_gift_result(Namespace(account="   ", raw=False, limit=50))
    capsys.readouterr()


def test_sync_explicit_expiry_priority_when_fresh_explicit_is_expired():
    # Existing lower-priority explicit future row is replaced by a higher-priority
    # fresh explicit-expired candidate.
    explicit = NOW + timedelta(hours=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_PRIORITY",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_PRIORITY",
                source="solfors",
                primary_source="solfors",
                created_at=NOW - timedelta(hours=1),
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
            )
        ],
        now=NOW,
    )

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Fresh Explicit Expired",
                                "publication_date": int(
                                    datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": (
                                                "https://www.hero-wars.com/?nx_source=group_posting&gift_id=EXPLICIT_PRIORITY "
                                                "works 24 hours"
                                            )
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "EXPLICIT_PRIORITY")) is None


def test_sync_protects_higher_priority_existing_explicit_future():
    explicit = NOW + timedelta(hours=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_KEEP_PRIORITY",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_KEEP_PRIORITY",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
            )
        ],
        now=NOW,
    )
    solfors_gifts = [
        {
            "id": "1",
            "created": "2026-12-20T08:00:00Z",
            "text": "works 24 hours",
            "code": "EXPLICIT_KEEP_PRIORITY",
            "type": "herowars",
            "status": "normal",
            "reward": [],
        }
    ]

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps({"data": []})
        if url == SOLFORS_URL:
            return _solfors_html(solfors_gifts)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "EXPLICIT_KEEP_PRIORITY"))
        assert row is not None
        assert row.expires_at == explicit
        assert bool(row.expires_explicit) is True


def test_auxiliary_time_after_link_is_parsed():
    sim_html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=SIM_AFTER">Claim</a>'
        '<time datetime="2026-12-30T08:00:00.000Z">Added</time>'
        "</li>"
    )
    sim = parse_hw_simulator_html(sim_html, now=NOW)
    assert len(sim) == 1
    assert sim[0].created_at == datetime(2026, 12, 30, 8, 0)
    assert sim[0].expires_at == datetime(2027, 1, 1, 8, 0)

    lev_html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=LV_AFTER">Claim</a>'
        '<time datetime="2027-01-02T08:00:00.000Z">Expires</time>'
        "</li>"
    )
    lev = parse_levvvel_html(lev_html, now=NOW)
    assert len(lev) == 1
    assert lev[0].expires_at == datetime(2027, 1, 2, 8, 0)
    assert lev[0].explicit_expiry is True


def test_auxiliary_dedupes_by_platform_and_gift_id():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=SAME_AUX">web</a>'
        "</li>"
        '<li class="gift-item">'
        '<a href="https://www.facebook.com/?gift_id=SAME_AUX">fb</a>'
        "</li>"
    )
    parsed = parse_levvvel_html(html, now=NOW)
    assert sorted((g.platform, g.gift_id) for g in parsed) == [
        ("facebook", "SAME_AUX"),
        ("web", "SAME_AUX"),
    ]


def test_register_observed_gift_recomputes_expired_derived_but_not_explicit():
    register_observed_gift(
        platform="web",
        gift_id="OBS_EXPIRED",
        url="https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS_EXPIRED",
        source="userscript",
        now=NOW,
    )
    with get_write_session_local()() as db:
        row = db.get(WebGift, ("web", "OBS_EXPIRED"))
        row.expires_at = NOW - timedelta(hours=1)
        row.expires_explicit = False
        db.commit()
    refreshed = register_observed_gift(
        platform="web",
        gift_id="OBS_EXPIRED",
        url="https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS_EXPIRED",
        source="userscript",
        now=NOW,
    )
    assert refreshed.expires_at == NOW + timedelta(hours=24)
    assert refreshed.explicit_expiry is False

    explicit = NOW - timedelta(hours=1)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="OBS_EXPLICIT_EXPIRED",
                url="https://www.hero-wars.com/?gift_id=OBS_EXPLICIT_EXPIRED",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(days=2),
                expires_at=explicit,
                reward=[],
                seen_at=NOW - timedelta(days=1),
                explicit_expiry=True,
            )
        ],
        now=NOW - timedelta(days=1),
    )
    kept = register_observed_gift(
        platform="web",
        gift_id="OBS_EXPLICIT_EXPIRED",
        url="https://www.hero-wars.com/?gift_id=OBS_EXPLICIT_EXPIRED",
        source="userscript",
        now=NOW,
    )
    assert kept.expires_at == explicit
    assert kept.explicit_expiry is True


def test_explicit_source_is_persisted_and_restored_from_db():
    _save_account()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_SOURCE_DB",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_SOURCE_DB",
                source="community,solfors",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(hours=10),
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
                explicit_source="solfors",
            )
        ],
        now=NOW,
    )
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "EXPLICIT_SOURCE_DB"))
        assert row is not None
        assert row.explicit_source == "solfors"
    record = next(
        g for g in get_pending_gifts("Alice", now=NOW) if g.gift_id == "EXPLICIT_SOURCE_DB"
    )
    assert record.explicit_source == "solfors"
    assert record.explicit_expiry is True


def test_merge_both_explicit_uses_explicit_source_priority():
    from hw_genie.core.web_gifts import _merge_existing_record

    def record(primary_source, explicit_source, expires_at):
        return GiftRecord(
            platform="web",
            gift_id="G1",
            url="https://www.hero-wars.com/?gift_id=G1",
            source=primary_source,
            primary_source=primary_source,
            created_at=NOW,
            expires_at=expires_at,
            reward=[],
            seen_at=NOW,
            explicit_expiry=True,
            explicit_source=explicit_source,
        )

    existing = record("solfors", "community", NOW + timedelta(hours=10))
    fresh = record("solfors", "solfors", NOW + timedelta(hours=5))
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == existing.expires_at
    assert merged.explicit_source == "community"

    existing = record("community", "solfors", NOW + timedelta(hours=10))
    fresh = record("community", "community", NOW + timedelta(hours=5))
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == fresh.expires_at
    assert merged.explicit_source == "community"


def test_sync_explicit_source_priority_regression_solfors_both():
    explicit = NOW + timedelta(hours=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_SOLFORS",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_SOLFORS",
                source="community,solfors",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
                explicit_source="solfors",
            )
        ],
        now=NOW,
    )
    solfors_gifts = [
        {
            "id": "1",
            "created": "2026-12-20T08:00:00Z",
            "text": "works 24 hours",
            "code": "EXPLICIT_SOLFORS",
            "type": "herowars",
            "status": "normal",
            "reward": [],
        }
    ]

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps({"data": []})
        if url == SOLFORS_URL:
            return _solfors_html(solfors_gifts)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        # Both explicit sources are solfors (equal priority), so fresh expired wins.
        assert db.get(WebGift, ("web", "EXPLICIT_SOLFORS")) is None


def test_sync_protected_explicit_row_updates_seen_at_and_survives_retention(monkeypatch):
    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "7")
    explicit = NOW + timedelta(hours=10)
    old_seen = NOW - timedelta(days=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EXPLICIT_TOUCH",
                url="https://www.hero-wars.com/?gift_id=EXPLICIT_TOUCH",
                source="community",
                primary_source="community",
                created_at=old_seen,
                expires_at=explicit,
                reward=[],
                seen_at=old_seen,
                explicit_expiry=True,
                explicit_source="community",
            )
        ],
        now=old_seen,
    )
    with get_write_session_local()() as db:
        row = db.get(WebGift, ("web", "EXPLICIT_TOUCH"))
        row.seen_at = old_seen
        row.updated_at = old_seen
        db.commit()

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Derived Old",
                                "publication_date": int(
                                    datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=EXPLICIT_TOUCH"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "EXPLICIT_TOUCH"))
        assert row is not None
        assert row.seen_at == NOW
        assert row.updated_at == NOW
    assert prune_web_gifts(now=NOW) == 0
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "EXPLICIT_TOUCH")) is not None


def test_prune_deletes_gift_expiring_exactly_at_now():
    upsert_catalog([_gift_record("AT_NOW", expires_at=NOW)], now=NOW)
    assert get_pending_gifts("Alice", now=NOW) == []
    assert prune_web_gifts(now=NOW) == 1
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "AT_NOW")) is None


def test_cmd_web_gift_status_raw_keeps_stdout_json_with_warnings(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(warnings=["solfors: down"]),
    )
    commands.cmd_web_gift_status(Namespace(account="Alice", dry_run=False, raw=True))
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["account"] == "Alice"
    assert [g["gift_id"] for g in payload["gifts"]] == ["G1"]
    assert "solfors: down" in captured.err


def test_record_claim_late_expired_and_already_after_claimed_keep_terminal():
    _save_account()
    upsert_catalog([_gift_record("G1", expires_at=NOW + timedelta(hours=10))], now=NOW)
    first = record_claim(
        account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW
    )
    late_expired = record_claim(
        account="Alice",
        platform="web",
        gift_id="G1",
        status="expired",
        now=NOW + timedelta(minutes=1),
    )
    assert late_expired["status"] == "claimed"
    assert late_expired["claimed_at"] == first["claimed_at"]
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "G1"))
        assert row is not None
        assert row.expires_at == NOW + timedelta(hours=10)
        claim = db.query(WebGiftClaim).one()
        assert claim.status == "claimed"
        assert claim.claimed_at == NOW

    late_already = record_claim(
        account="Alice",
        platform="web",
        gift_id="G1",
        status="already",
        now=NOW + timedelta(minutes=2),
    )
    assert late_already["status"] == "claimed"
    assert late_already["claimed_at"] == first["claimed_at"]

    same_claimed = record_claim(
        account="Alice",
        platform="web",
        gift_id="G1",
        status="claimed",
        now=NOW + timedelta(minutes=3),
    )
    assert same_claimed["status"] == "claimed"
    assert same_claimed["claimed_at"] == first["claimed_at"]
    with get_session_local()() as db:
        claim = db.query(WebGiftClaim).one()
        assert claim.claimed_at == NOW


def test_parse_community_posts_maps_prefixed_expiry_to_each_url_line():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Prefixed Expiries",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "Gift A (until January 5, 2 AM UTC): "
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=PRE_A\n"
                                    "Gift B (until January 6, 2 AM UTC): "
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=PRE_B"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    gifts = {g.gift_id: g for g in parse_community_posts(payload, now=NOW)}
    assert gifts["PRE_A"].expires_at == datetime(2027, 1, 5, 2, 0)
    assert gifts["PRE_A"].explicit_expiry is True
    assert gifts["PRE_B"].expires_at == datetime(2027, 1, 6, 2, 0)
    assert gifts["PRE_B"].explicit_expiry is True


def test_list_claims_limit_returns_newest_rows():
    _save_account("Alice")
    upsert_catalog(
        [_gift_record("G1"), _gift_record("G2"), _gift_record("G3")],
        now=NOW,
    )
    record_claim(
        account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW
    )
    record_claim(
        account="Alice",
        platform="web",
        gift_id="G2",
        status="claimed",
        now=NOW + timedelta(minutes=1),
    )
    record_claim(
        account="Alice",
        platform="web",
        gift_id="G3",
        status="already",
        now=NOW + timedelta(minutes=2),
    )
    from hw_genie.core.web_gifts import list_claims

    assert [c["gift_id"] for c in list_claims("Alice", limit=2)] == ["G3", "G2"]
    assert [c["gift_id"] for c in list_claims("Alice", limit=1)] == ["G3"]


def test_cmd_web_gift_result_limit_default_and_clamp(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands

    captured: list[int] = []
    monkeypatch.setattr(
        commands,
        "list_claims",
        lambda account, limit=100: captured.append(limit) or [],
    )
    for raw_limit, expected in [
        (None, 50),
        (1, 1),
        (0, 1),
        (-5, 1),
        (999999, 999999),
    ]:
        commands.cmd_web_gift_result(
            Namespace(account=None, raw=True, limit=raw_limit)
        )
        assert captured[-1] == expected
    capsys.readouterr()


def test_merge_expired_existing_derived_uses_fresh_active_expiry():
    from hw_genie.core.web_gifts import _merge_existing_record

    existing = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=NOW - timedelta(days=5),
        expires_at=NOW - timedelta(hours=1),
        reward=[],
        seen_at=NOW - timedelta(days=5),
        explicit_expiry=False,
    )
    fresh = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=48),
        reward=[],
        seen_at=NOW,
        explicit_expiry=False,
    )
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.expires_at == NOW + timedelta(hours=48)
    assert merged.explicit_expiry is False


def test_sync_updates_expired_derived_row_with_fresh_active_derived_row():
    _save_account()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="REFRESH_DERIVED",
                url="https://www.hero-wars.com/?gift_id=REFRESH_DERIVED",
                source="community",
                primary_source="community",
                created_at=NOW - timedelta(days=3),
                expires_at=NOW - timedelta(hours=1),
                reward=[],
                seen_at=NOW - timedelta(days=3),
                explicit_expiry=False,
            )
        ],
        now=NOW - timedelta(days=3),
    )

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Refreshed",
                                "publication_date": int(
                                    datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=REFRESH_DERIVED"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "REFRESH_DERIVED"))
        assert row is not None
        assert row.expires_at == NOW + timedelta(hours=48)
        assert bool(row.expires_explicit) is False


def test_title_fallback_keeps_existing_when_fresh_is_lower_priority():
    from hw_genie.core.web_gifts import _merge_existing_record

    def record(primary_source, name):
        return GiftRecord(
            platform="web",
            gift_id="G1",
            url="https://www.hero-wars.com/?gift_id=G1",
            source=primary_source,
            primary_source=primary_source,
            created_at=NOW,
            expires_at=NOW + timedelta(hours=48),
            reward=[{"code": None, "name": name, "amount": None}],
            seen_at=NOW,
            reward_is_title_fallback=True,
        )

    existing = record("community", "Old Community Title")
    fresh = record("solfors", "Solfors Text Only")
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.reward == existing.reward

    fresh_same = record("community", "New Community Title")
    merged = _merge_existing_record(existing, fresh_same, now=NOW)
    assert merged.reward == fresh_same.reward


def test_read_helpers_use_read_replica_updated_after_writes(
    isolated_web_gift_replica, capsys
):
    from hw_genie.commands.web_gifts import cmd_web_gift_status
    from hw_genie.core.web_gifts import (
        _touch_gifts,
        delete_gifts,
        list_claims,
        load_catalog,
    )

    replica = isolated_web_gift_replica
    _save_account("Alice")
    # The read replica starts stale/empty: writes keep it that way until a
    # web_gift write explicitly pulls it.
    assert load_catalog(now=NOW) == []
    assert list_claims("Alice", limit=10) == []

    upsert_catalog([_gift_record("G1")], now=NOW)
    assert [g.gift_id for g in load_catalog(now=NOW)] == ["G1"]
    assert replica.read_pull_count() >= 1

    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    assert [g.gift_id for g in get_pending_gifts("Alice", now=NOW)] == []
    assert [c["gift_id"] for c in list_claims("Alice", limit=10)] == ["G1"]

    register_observed_gift(
        platform="web",
        gift_id="OBS_RYW",
        url="https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS_RYW",
        source="userscript",
        now=NOW,
    )
    assert [g.gift_id for g in load_catalog(now=NOW)] == ["G1", "OBS_RYW"]

    _touch_gifts([("web", "G1")], now=NOW)
    delete_gifts([("web", "G1")])
    assert [g.gift_id for g in load_catalog(now=NOW)] == ["OBS_RYW"]

    upsert_catalog([_gift_record("G2")], now=NOW)
    cmd_web_gift_status(Namespace(account="Alice", dry_run=True, raw=True))
    payload = json.loads(capsys.readouterr().out)
    assert [g["gift_id"] for g in payload["gifts"]] == ["G2", "OBS_RYW"]
    replica.assert_write_engine_never_pulled()
    assert "read_push" not in replica.events


def test_web_gift_noop_writes_skip_read_replica_pull(isolated_web_gift_replica):
    from hw_genie.core.web_gifts import _touch_gifts, delete_gifts, prune_web_gifts

    replica = isolated_web_gift_replica
    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    before = replica.read_pull_count()
    record_claim(account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW)
    assert delete_gifts([("web", "MISSING")]) == 0
    assert _touch_gifts([("web", "MISSING")], now=NOW) == 0
    assert prune_web_gifts(now=NOW) == 0
    assert replica.read_pull_count() == before
    assert "read_push" not in replica.events


def test_pull_engine_once_never_calls_push(monkeypatch):
    from sqlalchemy.engine.url import make_url

    from hw_genie.core import database as db_module

    calls = []

    class Conn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        connection = type(
            "C", (), {"dbapi_connection": type("D", (), {
                "push": staticmethod(lambda: calls.append("push")),
                "pull": staticmethod(lambda: calls.append("pull")),
            })()}
        )()

    class Eng:
        url = make_url("sqlite+turso_sync:////tmp/r.db")
        def connect(self):
            return Conn()

    monkeypatch.setattr(db_module, "_is_embedded_replica", lambda eng: True)
    assert db_module.pull_engine_once(Eng()) is True
    assert calls == ["pull"]


def test_community_invalid_shape_and_partial_page_failure(monkeypatch):
    from hw_genie.core.web_gifts import collect_candidates

    candidates_bad, warnings_bad, counts_bad, failures_bad = collect_candidates(
        fetch=lambda url: json.dumps({"error": "bad"}),
        sleep=lambda _s: None,
        now=NOW,
        community_pages=1,
    )
    assert candidates_bad == []
    assert counts_bad["community"] == 0
    assert "unexpected response shape" in failures_bad["community"]

    calls = []

    def fake_fetch(url):
        calls.append(url)
        if "page=1" in url:
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "One",
                                "created_at": int(
                                    datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {"data": {"text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=P1"}}
                                ],
                            }
                        }
                    ]
                }
            )
        if "page=2" in url:
            raise RuntimeError("page2 down")
        return "<html></html>"

    candidates, warnings, counts, failures = collect_candidates(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=2
    )
    assert [c.gift_id for c in candidates if c.source == "community"] == ["P1"]
    assert any("page 2" in w for w in warnings)
    assert counts["community"] == 1
    assert "community" not in failures


def test_sync_catalog_pulls_read_replica_once_after_multiple_writes(
    isolated_web_gift_replica, monkeypatch
):
    from hw_genie.core import web_gifts as core_web_gifts

    replica = isolated_web_gift_replica
    _save_account("Alice")
    active = _gift_record("G_ACTIVE")
    expired = _gift_record("G_EXPIRED", expires_at=NOW - timedelta(hours=1))
    monkeypatch.setattr(
        core_web_gifts,
        "collect_candidates",
        lambda **kwargs: ([active, expired], [], {"community": 2}, {}),
    )
    monkeypatch.setattr(
        core_web_gifts,
        "merge_gifts",
        lambda candidates, **kwargs: [active, expired],
    )
    before = replica.read_pull_count()
    result = core_web_gifts.sync_catalog(now=NOW)
    assert result.upserted == 1
    assert replica.read_pull_count() == before + 1
    assert [g.gift_id for g in core_web_gifts.load_catalog(now=NOW)] == [
        "G_ACTIVE"
    ]
    replica.assert_write_engine_never_pulled()


def test_get_pending_gifts_unregistered_account_returns_empty():
    upsert_catalog([_gift_record("G1")], now=NOW)
    assert get_pending_gifts("Ghost", now=NOW) == []
    from hw_genie.commands.web_gifts import build_status_result

    result = build_status_result("Ghost", now=NOW)
    assert result.account == "Ghost"
    assert result.error is None
    assert result.gifts == []


def test_format_remaining_and_commands_output_branches(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    assert commands.format_remaining(90000) == "1d 1h"
    assert commands.format_remaining(3660) == "1h 1m"
    assert commands.format_remaining(125) == "2m"
    assert commands.format_remaining(-5) == "0m"

    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(
            gifts=[_gift_record("G1")],
            upserted=2,
            pruned=1,
            source_counts={"community": 2},
        ),
    )
    commands.cmd_web_gift_sync(Namespace(dry_run=False))
    out = capsys.readouterr().out
    assert "Web Gift catalog synced: 2 active gift(s), 1 pruned." in out

    _save_account("Alice")
    commands.cmd_web_gift_result(Namespace(account="Alice", raw=False, limit=50))
    out = capsys.readouterr().out
    assert "No Web Gift claim results for Alice." in out
    commands.cmd_web_gift_result(Namespace(account=None, raw=False, limit=50))
    out = capsys.readouterr().out
    assert "No Web Gift claim results." in out


def test_sync_catalog_load_and_touch_failures_are_warnings(monkeypatch):
    from hw_genie.core import web_gifts as core_web_gifts

    _save_account()
    explicit = NOW + timedelta(hours=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="TOUCH_FAIL",
                url="https://www.hero-wars.com/?gift_id=TOUCH_FAIL",
                source="community",
                primary_source="community",
                created_at=NOW,
                expires_at=explicit,
                reward=[],
                seen_at=NOW,
                explicit_expiry=True,
                explicit_source="community",
            )
        ],
        now=NOW,
    )

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Derived Old",
                                "publication_date": int(
                                    datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=TOUCH_FAIL"
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    def boom_load(*, now=None):
        raise RuntimeError("load failed")

    with monkeypatch.context() as m:
        m.setattr(core_web_gifts, "load_catalog", boom_load)
        result = sync_catalog(
            fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
        )
    assert any(
        w.startswith("load_catalog:") and "load failed" in w
        for w in result.warnings
    )
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "TOUCH_FAIL")) is not None

    monkeypatch.setattr(
        core_web_gifts,
        "_touch_gifts",
        lambda keys, *, now, _sync_read=True: (_ for _ in ()).throw(
            RuntimeError("touch failed")
        ),
    )
    result2 = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert any(
        w.startswith("touch_gifts:") and "touch failed" in w
        for w in result2.warnings
    )


def test_record_claim_validation_and_error_attempt_reset():
    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    with pytest.raises(ValueError):
        record_claim(
            account="Alice", platform="web", gift_id="G1", status="bogus", now=NOW
        )
    with pytest.raises(LookupError):
        record_claim(
            account="Ghost", platform="web", gift_id="G1", status="claimed", now=NOW
        )
    record_claim(
        account="Alice", platform="web", gift_id="G1", status="error", error="e1", now=NOW
    )
    second_error = record_claim(
        account="Alice", platform="web", gift_id="G1", status="error", error="e2", now=NOW
    )
    assert second_error["attempts"] == 2
    claimed = record_claim(
        account="Alice", platform="web", gift_id="G1", status="claimed", now=NOW
    )
    assert claimed["status"] == "claimed"
    assert claimed["attempts"] == 0


def test_register_observed_gift_fills_empty_existing_url():
    _save_account()
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="EMPTY_URL",
                url="https://www.hero-wars.com/?gift_id=EMPTY_URL",
                source="community",
                primary_source="community",
                created_at=NOW,
                expires_at=NOW + timedelta(hours=10),
                reward=[],
                seen_at=NOW,
            )
        ],
        now=NOW,
    )
    with get_write_session_local()() as db:
        db.get(WebGift, ("web", "EMPTY_URL")).url = ""
        db.commit()
    updated = register_observed_gift(
        platform="web",
        gift_id="EMPTY_URL",
        url="https://www.hero-wars.com/?nx_source=group_posting&gift_id=EMPTY_URL",
        source="userscript",
        now=NOW,
    )
    assert updated.url == "https://www.hero-wars.com/?nx_source=group_posting&gift_id=EMPTY_URL"


def test_validate_gift_id_and_source_types_whitespace_and_chars():
    from hw_genie.core.web_gifts import validate_gift_id, validate_gift_source

    for bad in [None, 123, [], "", "   ", "bad|id", "bad id", "bad\nid", "x" * 129]:
        with pytest.raises(ValueError):
            validate_gift_id(bad)
    assert validate_gift_id(" G1 ") == "G1"
    assert validate_gift_id("A_b-1") == "A_b-1"

    for bad in [None, 123, [], "", "   ", "bad|src", "bad src", "x" * 65]:
        with pytest.raises(ValueError):
            validate_gift_source(bad)
    assert validate_gift_source(" user_script-1.0:main ") == "user_script-1.0:main"


def test_parse_solfors_handles_nested_gifts_and_missing_created_reward():
    nested_empty = _solfors_html({"props": {"gifts": []}})
    assert parse_solfors_html(nested_empty, now=NOW) == []
    nested = _solfors_html(
        {"props": {"deep": {"gifts": [{"code": "NEST1", "type": "herowars", "status": "normal"}]}}}
    )
    gifts = parse_solfors_html(nested, now=NOW)
    assert [g.gift_id for g in gifts] == ["NEST1"]
    assert gifts[0].expires_at == NOW + timedelta(hours=24)


def test_merge_preserves_structured_reward_against_fresh_name_only():
    from hw_genie.core.web_gifts import _merge_existing_record

    existing = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        reward=[{"code": "coin", "name": "Gold", "amount": 5000}],
        seen_at=NOW,
    )
    fresh = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="solfors",
        primary_source="solfors",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        reward=[{"code": None, "name": "Gold", "amount": None}],
        seen_at=NOW,
    )
    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.reward == existing.reward
    assert merged.reward_is_title_fallback is False


def test_parse_solfors_rejects_missing_payload_or_gifts_data():
    assert parse_solfors_html(_solfors_html([]), now=NOW) == []
    with pytest.raises(ValueError):
        parse_solfors_html("<html></html>", now=NOW)
    with pytest.raises(ValueError):
        parse_solfors_html(
            '<script>self.__next_f.push([1,"{\\\"foo\\\":1}"])</script>',
            now=NOW,
        )


def test_broken_solfors_html_keeps_existing_catalog_and_warns():
    _save_account()
    upsert_catalog([_gift_record("KEEP_EXISTING")], now=NOW)

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps({"data": []})
        if url == SOLFORS_URL:
            return "<html>broken</html>"
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert "solfors" in result.source_failures
    assert any(w.startswith("solfors:") for w in result.warnings)
    with get_session_local()() as db:
        assert db.get(WebGift, ("web", "KEEP_EXISTING")) is not None


def test_cmd_web_gift_sync_all_sources_failed_raises_cli_error(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import HWCliError
    from hw_genie.core.web_gifts import SyncResult

    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(
            source_counts={
                "community": 0,
                "solfors": 0,
                "levvvel": 0,
                "hw_simulator": 0,
            },
            source_failures={
                "community": "down",
                "solfors": "down",
                "levvvel": "down",
                "hw_simulator": "down",
            },
            warnings=["community: down", "solfors: down"],
        ),
    )
    with pytest.raises(HWCliError, match="all sources failed"):
        commands.cmd_web_gift_sync(Namespace(dry_run=False))
    capsys.readouterr()


def test_auxiliary_double_entity_url_is_unescaped_once():
    html = (
        '<li class="gift-item">'
        '<a href="https://www.hero-wars.com/?gift_id=DBL&amp;amp;x=1">Claim</a>'
        "</li>"
    )
    parsed = parse_hw_simulator_html(html, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].gift_id == "DBL"
    assert parsed[0].url == (
        "https://www.hero-wars.com/?nx_source=group_posting&gift_id=DBL&amp;x=1"
    )


def test_parse_expiry_does_not_match_still_or_nearby_substrings():
    base = datetime(2026, 12, 31, 8, 0)
    assert parse_expiry_text("still January 5, 2 AM UTC", base) == (None, False)
    assert parse_expiry_text("nearby January 5, 2 AM UTC", base) == (None, False)
    assert parse_expiry_text("until January 5, 2 AM UTC", base) == (
        datetime(2027, 1, 5, 2, 0),
        True,
    )


def test_merge_preserves_solfors_name_only_flag_when_fresh_reward_empty():
    from hw_genie.core.web_gifts import _merge_existing_record

    existing = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community,solfors",
        primary_source="community",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        reward=[{"code": None, "name": "Emeralds", "amount": None}],
        seen_at=NOW,
        reward_is_title_fallback=False,
    )
    fresh = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        reward=[],
        seen_at=NOW,
        reward_is_title_fallback=False,
    )

    merged = _merge_existing_record(existing, fresh, now=NOW)
    assert merged.reward == existing.reward
    assert merged.reward_is_title_fallback is False

    legacy = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1",
        source="community",
        primary_source="community",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        reward=[{"code": None, "name": "Legacy Title", "amount": None}],
        seen_at=NOW,
        reward_is_title_fallback=False,
    )
    merged_legacy = _merge_existing_record(legacy, fresh, now=NOW)
    assert merged_legacy.reward_is_title_fallback is True


def test_url_gift_id_rejects_blank_duplicate_query_parameter():
    from hw_genie.core.web_gifts import gift_id_from_url, validate_gift_url

    url = "https://www.hero-wars.com/?gift_id=G1&gift_id="
    with pytest.raises(ValueError):
        validate_gift_url(url, "web", gift_id="G1")
    assert gift_id_from_url(url) is None


def test_parse_expiry_rejects_embedded_keywords_and_negated_durations():
    base = datetime(2026, 12, 31, 8, 0)
    assert parse_expiry_text("invalid for 24 hours", base) == (None, False)
    assert parse_expiry_text("not valid 24 hours", base) == (None, False)
    assert parse_expiry_text("x_until January 5, 2 AM UTC", base) == (None, False)
    assert parse_expiry_text("1until January 5, 2 AM UTC", base) == (None, False)
    assert parse_expiry_text("valid for 24 hours", base) == (
        base + timedelta(hours=24),
        True,
    )


def test_normalize_reward_edges_and_account_lookup_fallback():
    from hw_genie.core.web_gifts import _find_account_id, _normalize_reward

    assert _normalize_reward(["Emeralds", 123, None, {"name": "Gold", "quantity": "bad"}]) == [
        {"code": None, "name": "Emeralds", "amount": None},
        {"code": None, "name": "Gold", "amount": None},
    ]
    _save_account()
    with get_session_local()() as db:
        assert _find_account_id(db, "alice") is not None
        assert _find_account_id(db, "ghost") is None


def test_sync_read_refresh_handles_engine_and_pull_failures(monkeypatch):
    from hw_genie.core import database as db_module
    from hw_genie.core import web_gifts as core_web_gifts

    monkeypatch.setattr(
        db_module, "get_engine", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert core_web_gifts._sync_read_replica_after_write() is False

    read_engine = object()
    write_engine = object()
    monkeypatch.setattr(db_module, "get_engine", lambda: read_engine)
    monkeypatch.setattr(db_module, "get_write_engine", lambda: write_engine)
    monkeypatch.setattr(
        db_module,
        "pull_engine_once",
        lambda engine: (_ for _ in ()).throw(RuntimeError("pull failed")),
    )
    assert core_web_gifts._sync_read_replica_after_write() is False


def test_sync_catalog_pulls_read_replica_when_upsert_fails(
    isolated_web_gift_replica, monkeypatch
):
    from hw_genie.core import web_gifts as core_web_gifts

    replica = isolated_web_gift_replica
    _save_account("Alice")
    expired = _gift_record("OLD", expires_at=NOW - timedelta(hours=1))
    upsert_catalog([expired], now=NOW)
    monkeypatch.setattr(
        core_web_gifts,
        "collect_candidates",
        lambda **kwargs: ([expired], [], {"community": 1}, {}),
    )
    monkeypatch.setattr(core_web_gifts, "merge_gifts", lambda candidates, **kwargs: [expired])
    monkeypatch.setattr(
        core_web_gifts,
        "upsert_catalog",
        lambda records, **kwargs: (_ for _ in ()).throw(RuntimeError("upsert failed")),
    )
    before = replica.read_pull_count()
    with pytest.raises(RuntimeError, match="upsert failed"):
        core_web_gifts.sync_catalog(now=NOW)
    assert replica.read_pull_count() == before + 1


def test_validate_gift_url_rejects_invalid_port_and_platform():
    from hw_genie.core.web_gifts import validate_gift_url

    with pytest.raises(ValueError):
        validate_gift_url("https://www.hero-wars.com:8443/?gift_id=G1", "web", gift_id="G1")
    with pytest.raises(ValueError):
        validate_gift_url("https://www.hero-wars.com/?gift_id=G1", "unknown", gift_id="G1")


def test_external_boundary_edge_cases():
    from hw_genie.core.web_gifts import (
        parse_community_posts,
        parse_solfors_html,
        record_claim,
        validate_gift_url,
    )

    for bad in (None, 123, "", "   "):
        with pytest.raises(ValueError):
            validate_gift_url(bad)
    with pytest.raises(ValueError):
        validate_gift_url("https://www.hero-wars.com:abc/?gift_id=G1", "web", gift_id="G1")
    with pytest.raises(ValueError):
        validate_gift_url("https://www.hero-wars.com/?gift_id=G1&x=\\", "web", gift_id="G1")

    assert parse_expiry_text("until Foo 5, 2 AM UTC", NOW) == (None, False)
    assert parse_expiry_text("until January 5, 12 AM UTC", NOW) == (
        datetime(2027, 1, 5, 0, 0),
        True,
    )
    assert parse_expiry_text("until January 5, 1 PM UTC", NOW) == (
        datetime(2027, 1, 5, 13, 0),
        True,
    )
    assert parse_expiry_text("until January 40, 2 AM UTC", NOW) == (None, False)

    assert parse_community_posts([], now=NOW) == []
    assert parse_community_posts({}, now=NOW) == []
    assert parse_community_posts({"data": [None, "x"]}, now=NOW) == []
    payload_title_missing = {
        "data": [
            {
                "attributes": {
                    "created_at": int(NOW.replace(tzinfo=timezone.utc).timestamp()),
                    "body": [{"data": {"text": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=NT"}}],
                }
            }
        ]
    }
    parsed = parse_community_posts(payload_title_missing, now=NOW)
    assert parsed and parsed[0].title is None

    solfors_unknown_and_dupe = _solfors_html(
        [
            {"code": "A1", "type": "unknown", "status": "normal", "reward": []},
            {"code": "D1", "type": "herowars", "status": "normal", "reward": []},
            {"code": "D1", "type": "herowars", "status": "normal", "reward": []},
        ]
    )
    assert [g.gift_id for g in parse_solfors_html(solfors_unknown_and_dupe, now=NOW)] == [
        "D1"
    ]

    _save_account("Alice")
    claim = record_claim(
        account="Alice", platform="web", gift_id="NO_ROW", status="expired", now=NOW
    )
    assert claim["status"] == "expired"


def test_validate_gift_url_rejects_control_chars_and_whitespace():
    from hw_genie.commands.web_gifts import sanitize_table_cell
    from hw_genie.core.web_gifts import validate_gift_url

    base = "https://www.hero-wars.com/?gift_id=G1"
    invalid = [
        base + "\n",
        " " + base,
        base + " ",
        "https://www.hero-wars.com/?gift_id=G1\x00",
        "https://www.hero-wars.com/?gift_id=G1\x7f",
        "https://www.hero-wars.com/?gift_id=G1&x=a b",
        "https://www.hero-wars.com/?gift_id=G1\t",
        "https://www.hero-wars.com/?gift_id=G1&x=\x9b",
    ]
    for url in invalid:
        with pytest.raises(ValueError):
            validate_gift_url(url, "web", gift_id="G1")
    assert sanitize_table_cell("bad\x9b\x85cell") == "bad  cell"
    assert sanitize_table_cell("line1\nline2|a") == "line1 line2\\|a"
    assert validate_gift_url(base, "web", gift_id="G1") == base
    with pytest.raises(ValueError):
        register_observed_gift(
            platform="web",
            gift_id="G1",
            url=base + "\n",
            source="userscript",
            now=NOW,
        )


def test_merge_does_not_use_solfors_text_as_reward_name():
    gifts = parse_solfors_html(
        _solfors_html(
            [
                {
                    "id": "77",
                    "created": "2026-12-31T08:00:00Z",
                    "text": "Solfors text only",
                    "code": "SOLFORS_EMPTY",
                    "type": "herowars",
                    "status": "normal",
                    "reward": [],
                }
            ]
        ),
        now=NOW,
    )
    merged = merge_gifts(gifts, now=NOW)
    assert len(merged) == 1
    assert merged[0].reward == []
    assert merged[0].reward_is_title_fallback is False


def test_duration_without_created_at_is_derived_and_not_extended():
    payload = {
        "data": [
            {
                "attributes": {
                    "title": "Works 24h",
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=NO_CREATED_24H "
                                    "works 24 hours"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    parsed = parse_community_posts(payload, now=NOW)
    assert len(parsed) == 1
    assert parsed[0].expires_at == NOW + timedelta(hours=24)
    assert parsed[0].explicit_expiry is False

    _save_account()

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(payload)
        if url == SOLFORS_URL:
            return _solfors_html([])
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    first = {
        g.gift_id: g for g in get_pending_gifts("Alice", now=NOW)
    }["NO_CREATED_24H"]
    assert first.expires_at == NOW + timedelta(hours=24)
    assert first.explicit_expiry is False

    sync_catalog(
        fetch=fake_fetch,
        sleep=lambda _s: None,
        now=NOW + timedelta(hours=2),
        community_pages=1,
    )
    second = {
        g.gift_id: g
        for g in get_pending_gifts("Alice", now=NOW + timedelta(hours=2))
    }["NO_CREATED_24H"]
    assert second.expires_at == NOW + timedelta(hours=24)
    assert second.explicit_expiry is False


def test_normalize_reward_falls_back_from_none_and_blank_candidates():
    from hw_genie.core.web_gifts import _normalize_reward

    assert _normalize_reward([{"code": None, "item": "x"}]) == [
        {"code": "x", "name": "x", "amount": None}
    ]
    assert _normalize_reward(
        [
            {
                "code": "   ",
                "id": "id1",
                "name": "",
                "title": "Title",
                "amount": "",
                "count": "5",
            }
        ]
    ) == [{"code": "id1", "name": "Title", "amount": 5}]
    assert _normalize_reward(
        [{"name": "Gold", "amount": None, "quantity": 7}]
    ) == [{"code": None, "name": "Gold", "amount": 7}]


def test_cmd_web_gift_sync_db_warning_uses_common_warning_prefix(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(
            warnings=["load_catalog: db unavailable"],
            source_counts={"community": 0},
        ),
    )
    commands.cmd_web_gift_sync(Namespace(dry_run=True))
    out = capsys.readouterr().out
    assert "Warning: load_catalog: db unavailable" in out
    assert "Source warning" not in out


def test_table_output_sanitizes_control_chars_and_escapes_pipes(capsys):
    from hw_genie.commands.web_gifts import cmd_web_gift_result, print_gift_table

    gift = GiftRecord(
        platform="web",
        gift_id="G1",
        url="https://www.hero-wars.com/?gift_id=G1&x=a|b",
        source="community",
        primary_source="community",
        created_at=NOW - timedelta(hours=1),
        expires_at=NOW + timedelta(hours=24),
        reward=[{"code": None, "name": "Gold\n|Box", "amount": 1}],
        seen_at=NOW,
    )
    print_gift_table("Alice", [gift], now=NOW)
    out = capsys.readouterr().out
    assert "Gold \\|Box x1" in out
    assert "a\\|b" in out
    assert "\x00" not in out
    row_line = next(line for line in out.splitlines() if "Gold" in line)
    assert row_line.startswith("  G1 |")
    assert row_line.count(" | ") == 5

    _save_account()
    upsert_catalog([_gift_record("G1")], now=NOW)
    record_claim(
        account="Alice",
        platform="web",
        gift_id="G1",
        status="error",
        error="boom\n\x00|x",
        now=NOW,
    )
    cmd_web_gift_result(Namespace(account="Alice", raw=False, limit=50))
    out = capsys.readouterr().out
    assert "boom  \\|x" in out
    assert "\x00" not in out


def test_legacy_official_title_fallback_with_solfors_source_updates_title():
    _save_account()
    with get_write_session_local()() as db:
        db.add(
            WebGift(
                platform="web",
                gift_id="LEGACY_SOLFORS_TITLE",
                url="https://www.hero-wars.com/?gift_id=LEGACY_SOLFORS_TITLE",
                source="community,solfors",
                primary_source="community",
                created_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(hours=24),
                reward_json=[
                    {"code": None, "name": "Old Official Title", "amount": None}
                ],
                reward_is_title_fallback=False,
                seen_at=NOW - timedelta(hours=1),
                updated_at=NOW - timedelta(hours=1),
            )
        )
        db.commit()

    community_payload = {
        "data": [
            {
                "attributes": {
                    "title": "New Official Title",
                    "publication_date": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id="
                                    "LEGACY_SOLFORS_TITLE"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    solfors_gifts = [
        {
            "id": "10",
            "created": "2026-12-31T08:00:00Z",
            "text": "Solfors text",
            "code": "LEGACY_SOLFORS_TITLE",
            "type": "herowars",
            "status": "normal",
            "reward": [],
        }
    ]

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(community_payload)
        if url == SOLFORS_URL:
            return _solfors_html(solfors_gifts)
        if url in (LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    sync_catalog(fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1)
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "LEGACY_SOLFORS_TITLE"))
        assert row is not None
        assert "solfors" in row.source
        assert row.reward_json == [
            {"code": None, "name": "New Official Title", "amount": None}
        ]
        assert bool(row.reward_is_title_fallback) is True


def test_protected_explicit_row_survives_touch_failure_and_prune(monkeypatch):
    from hw_genie.core import web_gifts as core_web_gifts

    monkeypatch.setenv("HW_GIFT_KEEP_DAYS", "7")
    _save_account()
    explicit = NOW + timedelta(hours=10)
    old_seen = NOW - timedelta(days=10)
    upsert_catalog(
        [
            GiftRecord(
                platform="web",
                gift_id="PROTECTED_TOUCH",
                url="https://www.hero-wars.com/?gift_id=PROTECTED_TOUCH",
                source="community",
                primary_source="community",
                created_at=old_seen,
                expires_at=explicit,
                reward=[],
                seen_at=old_seen,
                explicit_expiry=True,
                explicit_source="community",
            )
        ],
        now=old_seen,
    )
    with get_write_session_local()() as db:
        row = db.get(WebGift, ("web", "PROTECTED_TOUCH"))
        assert row is not None
        row.seen_at = old_seen
        row.updated_at = old_seen
        db.commit()

    def fake_fetch(url):
        if url.startswith(COMMUNITY_API_URL.format(page=1)):
            return json.dumps(
                {
                    "data": [
                        {
                            "attributes": {
                                "title": "Derived Old",
                                "publication_date": int(
                                    datetime(
                                        2026, 12, 20, 8, 0, tzinfo=timezone.utc
                                    ).timestamp()
                                ),
                                "body": [
                                    {
                                        "data": {
                                            "text": (
                                                "https://www.hero-wars.com/?nx_source=group_posting&gift_id="
                                                "PROTECTED_TOUCH"
                                            )
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if url in (SOLFORS_URL, LEVVVEL_URL, HW_SIMULATOR_URL):
            return "<html></html>"
        return json.dumps({"data": []})

    def boom_touch(keys, *, now, _sync_read=True):
        raise RuntimeError("touch failed")

    monkeypatch.setattr(core_web_gifts, "_touch_gifts", boom_touch)
    result = sync_catalog(
        fetch=fake_fetch, sleep=lambda _s: None, now=NOW, community_pages=1
    )
    assert any(
        w.startswith("touch_gifts:") and "touch failed" in w
        for w in result.warnings
    )
    with get_session_local()() as db:
        row = db.get(WebGift, ("web", "PROTECTED_TOUCH"))
        assert row is not None
        assert row.seen_at == old_seen


def test_explicit_duration_and_auxiliary_explicit_expiry_precedence():
    created_payload = {
        "data": [
            {
                "attributes": {
                    "title": "Created Duration",
                    "created_at": int(
                        datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc).timestamp()
                    ),
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=DUR_CREATED "
                                    "works 24 hours"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    created_gift = parse_community_posts(created_payload, now=NOW)[0]
    assert created_gift.explicit_expiry is True
    assert created_gift.expires_at == NOW + timedelta(hours=24)

    no_created_payload = {
        "data": [
            {
                "attributes": {
                    "title": "Derived Duration",
                    "body": [
                        {
                            "data": {
                                "text": (
                                    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=DUR_NO_CREATED "
                                    "works 24 hours"
                                )
                            }
                        }
                    ],
                }
            }
        ]
    }
    derived = parse_community_posts(no_created_payload, now=NOW)[0]
    assert derived.explicit_expiry is False
    assert derived.expires_at == NOW + timedelta(hours=24)

    auxiliary = parse_levvvel_html(
        '<li><time data-gift-expires-at="2027-01-03T08:00:00.000Z">x</time>'
        '<a href="https://www.hero-wars.com/?gift_id=DUR_NO_CREATED">x</a></li>',
        now=NOW,
    )
    merged = merge_gifts([derived, auxiliary[0]], now=NOW)[0]
    assert merged.expires_at == datetime(2027, 1, 3, 8, 0)
    assert merged.explicit_expiry is True
    assert merged.explicit_source == "levvvel"


# --- Web Gift direct RPC claim -------------------------------------------


def _gift_fake_client(responses):
    class FakeClient:
        def __init__(self, items):
            self.responses = list(items)
            self.calls = []
            self.sleeps = 0

        def call(self, payload, *, max_retries=None):
            self.calls.append((payload, max_retries))
            item = self.responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def sleep(self):
            self.sleeps += 1

    return FakeClient(responses)


def _mail_get_all_response(letters):
    from hw_genie.core.client import HWResponse, ResponseStatus

    return HWResponse(
        status=ResponseStatus.SUCCESS, detail={"response": {"letters": letters}}
    )


def _registration_success():
    from hw_genie.core.client import HWResponse, ResponseStatus

    return HWResponse(
        status=ResponseStatus.SUCCESS,
        detail={"response": {"isNewUser": False, "userId": "a1"}},
    )


def _freebie_mail(mail_id, ctime="100", **extra):
    mail = {
        "id": mail_id,
        "type": "freebie",
        "senderId": "-306",
        "ctime": ctime,
        "reward": {"starmoney": 10},
    }
    mail.update(extra)
    return mail


def test_build_registration_call_uses_gift_url_nx_source():
    from hw_genie.commands.web_gifts import build_registration_call

    gift = _gift_record("G1")
    gift.url = (
        "https://www.hero-wars.com/?nx_source=group_posting_boxweb&gift_id=G1"
    )
    call = build_registration_call(gift)
    assert call == {
        "name": "registration",
        "args": {
            "giftId": "G1",
            "user": {
                "sex": "male",
                "email": None,
                "firstName": "",
                "lastName": "",
                "birthday": None,
                "photoUrl": None,
                "referrer": {
                    "type": "group_posting_boxweb",
                    "id": None,
                    "urlCustomParams": None,
                },
                "locale": "en",
                "timeZone": 9,
                "isDelayedUser": False,
                "deviceType": "desktop",
            },
        },
        "ident": "body",
    }

    gift.url = "https://www.hero-wars.com/?gift_id=G1"
    fallback = build_registration_call(gift)
    assert fallback["args"]["user"]["referrer"]["type"] == "group_posting"
    # Each call must return a fresh user dict so callers cannot mutate defaults.
    call["args"]["user"]["referrer"]["type"] = "changed"
    assert build_registration_call(gift)["args"]["user"]["referrer"]["type"] == "group_posting"


def test_build_registration_call_rejects_non_web_gift():
    from hw_genie.commands.web_gifts import build_registration_call

    gift = _gift_record("FB1", platform="facebook")
    with pytest.raises(
        ValueError, match="direct RPC registration claim supports web gifts only"
    ):
        build_registration_call(gift)


def test_nx_source_from_url_edge_cases():
    from hw_genie.core.web_gifts import DEFAULT_NX_SOURCE, nx_source_from_url

    assert DEFAULT_NX_SOURCE == "group_posting"
    assert nx_source_from_url(None) == DEFAULT_NX_SOURCE
    assert nx_source_from_url("") == DEFAULT_NX_SOURCE
    assert nx_source_from_url("https://www.hero-wars.com/?gift_id=G1") == DEFAULT_NX_SOURCE
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=&nx_source=%20&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=first&nx_source=second&gift_id=G1"
        )
        == "first"
    )
    assert nx_source_from_url("http://[bad") == DEFAULT_NX_SOURCE
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1"
        )
        == "group_posting"
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=bad%20value&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=bad%2Fslash&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            f"https://www.hero-wars.com/?nx_source={'a' * 65}&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            f"https://www.hero-wars.com/?nx_source={'a' * 64}&gift_id=G1"
        )
        == "a" * 64
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=%20foo%20&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=%20&nx_source=later&gift_id=G1"
        )
        == "later"
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=bad%20value&nx_source=valid&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=%67roup_posting&gift_id=G1"
        )
        == "group_posting"
    )
    assert (
        nx_source_from_url(
            "https://www.hero-wars.com/?nx_source=foo+bar&gift_id=G1"
        )
        == DEFAULT_NX_SOURCE
    )


@pytest.mark.parametrize("key", ["mail", "mails", "messages", "list", "letters"])
def test_mail_list_scanner_accepts_all_mail_list_keys(key):
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    details = (
        {"response": {key: [mail]}},
        {"results": [{"ident": "body", "result": {"response": {key: [mail]}}}]},
        {"response": {key: {"letters": [mail]}}},
        {"response": {"mail": {key: [mail]}}},
    )
    for detail in details:
        assert _mail_list_from_detail(detail) == [mail]
        assert parse_freebie_mail_keys(detail) == ["id:m1"]


@pytest.mark.parametrize("key", ["mail", "mails", "messages", "list", "letters"])
def test_mail_list_scanner_empty_candidates_for_all_keys(key):
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    other = "letters" if key != "letters" else "mail"
    for detail in (
        {"response": {key: []}},
        {"response": {key: [None]}},
        {"response": {key: {"letters": []}}},
    ):
        assert _mail_list_from_detail(detail) == []
        assert parse_freebie_mail_keys(detail) == []
    combined = {"response": {key: [], other: [mail]}}
    assert _mail_list_from_detail(combined) == [mail]
    assert parse_freebie_mail_keys(combined) == ["id:m1"]


@pytest.mark.parametrize("key", ["mail", "mails", "messages", "list", "letters"])
def test_mail_list_scanner_rejects_malformed_for_all_keys(key):
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    for detail in (
        {"response": {key: "bad"}},
        {"response": {key: ["not-a-mail"]}},
        {"response": {key: [{"foo": "bar"}]}},
        {"response": {key: [{"id": "x", "result": {}, "ident": "body"}]}},
        {"response": {key: {"foo": [mail]}}},
        {"response": {key: {"foo": []}}},
    ):
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            _mail_list_from_detail(detail)
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            parse_freebie_mail_keys(detail)


def test_mail_list_from_detail_supports_envelopes_and_rejects_malformed():
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    assert parse_freebie_mail_keys({"response": {"mail": [mail]}}) == ["id:m1"]
    assert parse_freebie_mail_keys({"response": {"letters": [mail]}}) == ["id:m1"]
    assert parse_freebie_mail_keys({"response": {"mails": []}}) == []
    assert parse_freebie_mail_keys({"letters": []}) == []
    assert parse_freebie_mail_keys({"response": {"mail": [], "letters": []}}) == []
    letters_mail = _freebie_mail("m-letter")
    assert parse_freebie_mail_keys(
        {"response": {"mail": [], "letters": [letters_mail]}}
    ) == ["id:m-letter"]
    assert _mail_list_from_detail(
        {"response": {"mail": [], "letters": [letters_mail]}}
    ) == [letters_mail]
    assert parse_freebie_mail_keys({"response": {"letters": [{"id": "m1"}]}}) == []
    assert _mail_list_from_detail({"response": {"letters": [{"id": "m1"}]}}) == [
        {"id": "m1"}
    ]
    assert _mail_list_from_detail({"response": {"mail": [mail]}}) == [mail]
    assert _mail_list_from_detail({"response": {"mails": []}}) == []
    assert parse_freebie_mail_keys(
        {"results": [{"ident": "body", "result": {"response": {"letters": [mail]}}}]}
    ) == ["id:m1"]
    assert parse_freebie_mail_keys(
        {"results": [{"ident": "body", "result": {"response": {"mail": [mail]}}}]}
    ) == ["id:m1"]
    assert parse_freebie_mail_keys(
        {
            "results": [
                {
                    "ident": "body",
                    "id": 1,
                    "result": {"response": {"letters": [mail]}},
                }
            ]
        }
    ) == ["id:m1"]
    assert _mail_list_from_detail(
        {"results": [{"ident": "body", "result": {"response": {"mail": [mail]}}}]}
    ) == [mail]
    assert parse_freebie_mail_keys(
        {"response": {"mail": [{"foo": "bar"}], "letters": [letters_mail]}}
    ) == ["id:m-letter"]
    assert _mail_list_from_detail(
        {"response": {"mail": [{"foo": "bar"}], "letters": [letters_mail]}}
    ) == [letters_mail]
    assert parse_freebie_mail_keys(
        {"response": {"mail": "bad", "letters": [letters_mail]}}
    ) == ["id:m-letter"]
    for bad in (
        {"response": {"mail": "bad"}},
        {"response": {"letters": ["not-a-mail"]}},
        {"response": {"mail": [{"foo": "bar"}]}},
        {"response": {"mail": [], "letters": [{"foo": "bar"}]}},
        {"response": {"mail": [], "letters": "bad"}},
        {"response": {"letters": [mail, "not-a-mail"]}},
        {
            "response": {
                "mail": [{"id": "x", "result": {}, "ident": "body"}]
            }
        },
        {"response": {"letters": [{"id": "x", "result": {}}]}},
        {"response": {"mails": [{"id": "x", "ident": "body"}]}},
        {"response": {"unrelated": []}},
        {"response": {"unrelated": [{"id": "x"}]}},
        {
            "results": [
                {
                    "ident": "body",
                    "result": {"response": {"mail": [{"foo": 1}]}},
                }
            ]
        },
    ):
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            _mail_list_from_detail(bad)


def test_mail_list_rejects_mail_key_flag_leak_into_nested_non_mail_keys():
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    assert _mail_list_from_detail(
        {"response": {"mail": {"letters": [mail]}}}
    ) == [mail]
    assert parse_freebie_mail_keys(
        {"response": {"mail": {"letters": [mail]}}}
    ) == ["id:m1"]
    for bad in (
        {"response": {"mail": {"foo": [mail]}}},
        {"response": {"mail": {"foo": []}}},
        {"response": {"mail": {"letters": "bad", "foo": [mail]}}},
        {"response": {"mail": {"foo": [mail], "letters": "bad"}}},
    ):
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            _mail_list_from_detail(bad)
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            parse_freebie_mail_keys(bad)


def test_mail_list_accepts_nested_mail_dict_and_ignores_none_elements():
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    assert _mail_list_from_detail(
        {"response": {"mail": {"letters": [{"id": "x"}]}}}
    ) == [{"id": "x"}]
    assert parse_freebie_mail_keys(
        {"response": {"mail": {"letters": [mail]}}}
    ) == ["id:m1"]
    assert _mail_list_from_detail({"letters": [{"id": "x"}, None]}) == [
        {"id": "x"}
    ]
    assert parse_freebie_mail_keys(
        {"response": {"letters": [mail, None]}}
    ) == ["id:m1"]
    assert _mail_list_from_detail(
        {"response": {"mail": [None], "letters": [mail]}}
    ) == [mail]
    assert parse_freebie_mail_keys(
        {"response": {"mail": [None], "letters": [mail]}}
    ) == ["id:m1"]
    assert _mail_list_from_detail({"response": {"mail": [None]}}) == []
    assert _mail_list_from_detail({"response": {"letters": [None, None]}}) == []
    assert _mail_list_from_detail(
        {"response": {"mail": {"letters": []}}}
    ) == []
    with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
        _mail_list_from_detail({"letters": [{"id": "x"}, "not-a-mail"]})


def test_mail_list_rejects_none_deep_nesting_and_nested_malformed_with_empty_array():
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    for detail in (None, {}, "bad"):
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            _mail_list_from_detail(detail)
        with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
            parse_freebie_mail_keys(detail)

    nested: object = [_freebie_mail("m1")]
    for _ in range(7):
        nested = {"wrap": nested}
    with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
        _mail_list_from_detail({"response": {"mail": nested}})

    with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
        _mail_list_from_detail({"response": {"mail": {"letters": "bad", "x": []}}})


def test_mail_list_depth_limit_ignores_unrelated_deep_siblings():
    from hw_genie.commands.web_gifts import _mail_list_from_detail

    unrelated: object = {"leaf": 1}
    for _ in range(8):
        unrelated = {"wrap": unrelated}
    assert _mail_list_from_detail({"response": {"letters": [], "unrelated": unrelated}}) == []
    unrelated_deep_primitive: object = 1
    for _ in range(8):
        unrelated_deep_primitive = {"wrap": unrelated_deep_primitive}
    assert (
        _mail_list_from_detail(
            {"response": {"letters": [], "unrelated": unrelated_deep_primitive}}
        )
        == []
    )


def test_mail_list_depth_limit_accepts_six_and_rejects_seven():
    from hw_genie.commands.web_gifts import _mail_list_from_detail, parse_freebie_mail_keys

    mail = _freebie_mail("m1")
    accepted: object = {"letters": [mail]}
    for _ in range(6):
        accepted = {"wrap": accepted}
    assert _mail_list_from_detail(accepted) == [mail]
    assert parse_freebie_mail_keys(accepted) == ["id:m1"]

    rejected: object = {"letters": [mail]}
    for _ in range(7):
        rejected = {"wrap": rejected}
    with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
        _mail_list_from_detail(rejected)
    with pytest.raises(ValueError, match="unexpected mailGetAll response shape"):
        parse_freebie_mail_keys(rejected)


def test_require_claim_session_headers_rejects_non_dict_or_empty_headers(monkeypatch):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import SessionNotFoundError, session_not_found_message

    _save_account("Alice")
    for stored in ([], "x", {}):
        monkeypatch.setattr(commands, "load_session_headers", lambda account: stored)
        with pytest.raises(SessionNotFoundError) as exc:
            commands.require_claim_session_headers("Alice")
        assert str(exc.value) == session_not_found_message("Alice")


def test_mail_key_falls_back_for_blank_id_and_none_reward():
    from hw_genie.commands.web_gifts import _mail_key

    assert _mail_key({"id": "", "ctime": "100", "reward": {"a": 1}}) == (
        'ctime:100:{"a":1}'
    )
    assert _mail_key({"id": "", "ctime": None, "reward": None}) == "ctime::null"
    assert _mail_key({"id": None, "ctime": 200, "reward": None}) == "ctime:200:null"
    assert _mail_key({"id": "m1", "ctime": "100", "reward": None}) == "id:m1"


def test_parse_freebie_mail_keys_filters_and_keys_mails():
    from hw_genie.commands.web_gifts import parse_freebie_mail_keys

    detail = {
        "response": {
            "letters": [
                {
                    "id": "1",
                    "type": "freebie",
                    "senderId": "-306",
                    "ctime": "100",
                    "reward": {"b": 2, "a": 1},
                },
                {"id": "2", "type": "dailyGift", "senderId": "-1", "ctime": "200"},
                {"type": "Freebie", "ctime": "200", "reward": {"starmoney": 5}},
                {"senderId": -306, "ctime": 300, "reward": {"consumable": {"1": 2}}},
            ]
        }
    }
    assert parse_freebie_mail_keys(detail) == [
        'id:1',
        'ctime:200:{"starmoney":5}',
        'ctime:300:{"consumable":{"1":2}}',
    ]

    for bad in ({}, {"response": {}}, {"response": {"letters": "bad"}}):
        with pytest.raises(ValueError):
            parse_freebie_mail_keys(bad)


def test_run_web_gift_claim_claims_and_marks_already():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    new_mail = _freebie_mail("new", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, new_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, new_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert result.failed == 0
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "claimed", None),
        ("G2", "already", None),
    ]
    assert result.claimed == 1
    assert result.already == 1
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    assert [call[1] for call in client.calls] == [None, 0, None, 0, None]
    reg_gift_ids = [
        call[0]["calls"][0]["args"]["giftId"]
        for call in client.calls
        if call[0]["calls"][0]["name"] == "registration"
    ]
    assert reg_gift_ids == ["G1", "G2"]
    assert client.sleeps == 4
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "claimed"
    assert claims["G2"]["status"] == "already"
    assert claims["G1"]["attempts"] == 0


@pytest.mark.parametrize(
    "detail",
    [
        {"response": {"unrelated": []}},
        {"response": {"letters": ["not-a-mail"]}},
    ],
)
def test_run_web_gift_claim_initial_baseline_malformed_is_account_error(detail):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client([HWResponse(status=ResponseStatus.SUCCESS, detail=detail)])
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is not None
    assert result.error.startswith("mailGetAll failed:")
    assert result.items == []
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == ["mailGetAll"]
    assert list_claims("Alice") == []


def test_run_web_gift_claim_post_registration_malformed_invalidates_baseline():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    delayed_mail = _freebie_mail("delayed", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            _registration_success(),
            HWResponse(
                status=ResponseStatus.SUCCESS,
                detail={"response": {"unrelated": []}},
            ),
            _mail_get_all_response([old_mail, delayed_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, delayed_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "mailGetAll failed: unexpected mailGetAll response shape"),
        ("G2", "already", None),
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G2"]["status"] == "already"


def test_run_web_gift_claim_empty_baseline_new_freebie_is_claimed():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    new_mail = _freebie_mail("new")
    client = _gift_fake_client(
        [
            _mail_get_all_response([]),
            _registration_success(),
            _mail_get_all_response([new_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "claimed", None)
    ]
    assert list_claims("Alice")[0]["status"] == "claimed"


def test_run_web_gift_claim_empty_baseline_still_empty_is_already():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            _mail_get_all_response([]),
            _registration_success(),
            _mail_get_all_response([]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "already", None)
    ]
    assert list_claims("Alice")[0]["status"] == "already"


@pytest.mark.parametrize("letters", ["nonempty", "empty"])
@pytest.mark.parametrize(
    "error_detail",
    [
        {"error": {"name": "Boom"}},
        {"result": {"error": {"name": "Boom"}}},
    ],
)
def test_fetch_freebie_mail_keys_raises_on_success_detail_error(
    letters, error_detail
):
    from hw_genie.commands.web_gifts import _fetch_freebie_mail_keys
    from hw_genie.core.client import HWResponse, ResponseStatus

    detail = {
        "response": {
            "letters": [_freebie_mail("old")] if letters == "nonempty" else []
        },
        **error_detail,
    }

    def call_rpc(payload):
        assert payload == {
            "calls": [{"name": "mailGetAll", "args": {}, "ident": "body"}]
        }
        return HWResponse(status=ResponseStatus.SUCCESS, detail=detail)

    with pytest.raises(RuntimeError, match="^Boom$"):
        _fetch_freebie_mail_keys(call_rpc)


def test_run_web_gift_claim_baseline_success_detail_error_is_account_error():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            HWResponse(
                status=ResponseStatus.SUCCESS,
                detail={
                    "response": {"letters": [_freebie_mail("old")]},
                    "error": {"name": "Boom"},
                },
            )
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == "mailGetAll failed: Boom"
    assert result.items == []
    assert list_claims("Alice") == []


def test_run_web_gift_claim_dry_run_plans_without_client_calls():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client([])
    result = run_web_gift_claim(client, account_alias="Alice", dry_run=True, now=NOW)
    assert [(item.gift_id, item.status) for item in result.items] == [
        ("G1", "planned")
    ]
    assert client.calls == []
    assert list_claims("Alice") == []


def test_run_web_gift_claim_skips_rpc_when_no_pending_gifts():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    client = _gift_fake_client([])
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.items == []
    assert result.failed == 0
    assert client.calls == []


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("db down"), "db down"),
        (RuntimeError(), "RuntimeError"),
    ],
)
def test_run_web_gift_claim_pending_gifts_failure_records_account_error(
    monkeypatch, exc, expected
):
    from hw_genie.commands import web_gifts as commands

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)

    def boom(*args, **kwargs):
        raise exc

    monkeypatch.setattr(commands, "get_pending_gifts", boom)
    client = _gift_fake_client([_registration_success()])
    result = commands.run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == expected
    assert result.items == []
    assert client.calls == []
    assert list_claims("Alice") == []


def test_run_web_gift_claim_records_registration_error_and_continues():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    new_mail = _freebie_mail("new", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            HWResponse(status=ResponseStatus.ERROR, error_name="NotAvailable"),
            _mail_get_all_response([old_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, new_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "NotAvailable"),
        ("G2", "claimed", None),
    ]
    assert result.failed == 1
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    assert client.sleeps == 4
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G1"]["error"] == "NotAvailable"
    assert claims["G1"]["attempts"] == 1
    assert claims["G2"]["status"] == "claimed"


def test_registration_error_name_success_detail_shapes():
    from hw_genie.commands.web_gifts import _registration_error_name
    from hw_genie.core.client import HWResponse, ResponseStatus

    for detail in (None, [], "unexpected", 123):
        response = HWResponse(status=ResponseStatus.SUCCESS, detail=detail)
        assert _registration_error_name(response) is None
    assert (
        _registration_error_name(
            HWResponse(
                status=ResponseStatus.SUCCESS,
                detail={"error": {"name": "NotAvailable"}},
            )
        )
        == "NotAvailable"
    )
    assert (
        _registration_error_name(
            HWResponse(
                status=ResponseStatus.SUCCESS,
                detail={"error": "NotAvailable"},
            )
        )
        == "NotAvailable"
    )


def test_success_detail_error_name_inspects_results_envelope():
    from hw_genie.commands.web_gifts import _success_detail_error_name

    assert (
        _success_detail_error_name(
            {
                "results": [
                    {"ident": "body", "result": {"error": {"name": "NotAvailable"}}}
                ]
            },
            fallback="registration error",
        )
        == "NotAvailable"
    )
    assert (
        _success_detail_error_name(
            {"results": [{"error": "  Boom  "}]}, fallback="registration error"
        )
        == "Boom"
    )
    assert (
        _success_detail_error_name(
            {"results": [{"result": {"response": {}}}]}, fallback="registration error"
        )
        is None
    )
    assert (
        _success_detail_error_name(
            {"results": [{"error": {"name": "   "}}]}, fallback="mailGetAll error"
        )
        == "mailGetAll error"
    )




@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ({"error": {"name": "NotAvailable"}}, "NotAvailable"),
        ({"error": "NotAvailable"}, "NotAvailable"),
        ({"error": "  Boom  "}, "Boom"),
        ({"error": {"name": "  Boom  "}}, "Boom"),
        ({"error": {"name": "   "}}, "registration error"),
        ({"error": {}}, "registration error"),
        ({"error": {"message": "denied"}}, "registration error"),
        ({"error": ""}, "registration error"),
        ({"error": 123}, "registration error"),
        ({"result": {"error": {"name": "NotAvailable"}}}, "NotAvailable"),
        ({"result": {"error": {}}}, "registration error"),
        ({"result": {"error": {"message": "denied"}}}, "registration error"),
        ({"result": {"error": ""}}, "registration error"),
        ({"result": {"error": 123}}, "registration error"),
    ],
)
def test_run_web_gift_claim_registration_success_detail_error(detail, expected):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            HWResponse(status=ResponseStatus.SUCCESS, detail=detail),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", expected)
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == ["mailGetAll", "registration"]
    assert client.sleeps == 1
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G1"]["error"] == expected
    assert claims["G1"]["attempts"] == 1


@pytest.mark.parametrize("status_name", ["ERROR", "UNEXPECTED"])
@pytest.mark.parametrize("error_name", [None, ""])
def test_run_web_gift_claim_non_success_registration_falls_back_to_registration_error(
    status_name, error_name
):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    status = getattr(ResponseStatus, status_name)
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            HWResponse(status=status, error_name=error_name),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "registration error")
    ]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G1"]["error"] == "registration error"


def test_run_web_gift_claim_non_success_registration_trims_error_name():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            HWResponse(status=ResponseStatus.ERROR, error_name="  NotAvailable  "),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "NotAvailable")
    ]


@pytest.mark.parametrize(
    "detail",
    [
        {"error": {}},
        {"error": ""},
        {"error": 123},
        {"result": {"error": {}}},
    ],
)
def test_fetch_freebie_mail_keys_success_detail_error_fallback_label(detail):
    from hw_genie.commands.web_gifts import _fetch_freebie_mail_keys
    from hw_genie.core.client import HWResponse, ResponseStatus

    def call_rpc(payload):
        return HWResponse(status=ResponseStatus.SUCCESS, detail=detail)

    with pytest.raises(RuntimeError, match="^mailGetAll error$"):
        _fetch_freebie_mail_keys(call_rpc)


@pytest.mark.parametrize("status_name", ["ERROR", "UNEXPECTED"])
@pytest.mark.parametrize("error_name", [None, "", "   ", 123, {"name": "X"}])
def test_fetch_freebie_mail_keys_non_success_error_name_fallback(
    status_name, error_name
):
    from hw_genie.commands.web_gifts import _fetch_freebie_mail_keys
    from hw_genie.core.client import HWResponse, ResponseStatus

    def call_rpc(payload):
        return HWResponse(
            status=getattr(ResponseStatus, status_name), error_name=error_name
        )

    with pytest.raises(RuntimeError, match="^mailGetAll error$"):
        _fetch_freebie_mail_keys(call_rpc)


def test_run_web_gift_claim_mail_get_all_malformed_detail_error_fallback_label():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [HWResponse(status=ResponseStatus.SUCCESS, detail={"error": {}})]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == "mailGetAll failed: mailGetAll error"
    assert result.items == []
    assert list_claims("Alice") == []


@pytest.mark.parametrize(
    ("registration_result", "expected_error"),
    [
        (RuntimeError("network"), "registration failed: network"),
        (
            "UNEXPECTED",
            "Timeout",
        ),
    ],
)
def test_run_web_gift_claim_registration_failure_invalidates_baseline(
    registration_result, expected_error
):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    delayed_mail = _freebie_mail("delayed", ctime="200")
    if registration_result == "UNEXPECTED":
        registration_result = HWResponse(
            status=ResponseStatus.UNEXPECTED, error_name="Timeout"
        )
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            registration_result,
            _mail_get_all_response([old_mail, delayed_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, delayed_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", expected_error),
        ("G2", "already", None),
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G2"]["status"] == "already"


def test_run_web_gift_claim_success_detail_error_refreshes_baseline_before_next_gift():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    delayed_mail = _freebie_mail("delayed", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            HWResponse(
                status=ResponseStatus.SUCCESS,
                detail={"error": {"name": "NotAvailable"}},
            ),
            _mail_get_all_response([old_mail, delayed_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, delayed_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "NotAvailable"),
        ("G2", "already", None),
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G2"]["status"] == "already"


def test_run_web_gift_claim_baseline_refresh_failure_stops_before_unattempted_gift():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2", expires_at=NOW + timedelta(hours=3)),
            _gift_record("G3"),
        ],
        now=NOW,
    )
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            _registration_success(),
            HWResponse(status=ResponseStatus.ERROR, error_name="mailFail"),
            HWResponse(status=ResponseStatus.ERROR, error_name="refreshFail"),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == "mailGetAll failed: refreshFail"
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "mailGetAll failed: mailFail")
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == ["mailGetAll", "registration", "mailGetAll", "mailGetAll"]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert set(claims) == {"G1"}


@pytest.mark.parametrize("stage", ["registration", "post_mail"])
def test_run_web_gift_claim_propagates_auth_error_at_each_stage(stage):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWAuthError

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    responses = [_mail_get_all_response([_freebie_mail("old")])]
    if stage == "registration":
        responses.append(HWAuthError("expired"))
    else:
        responses.extend([_registration_success(), HWAuthError("expired")])
    client = _gift_fake_client(responses)
    with pytest.raises(HWAuthError):
        run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert list_claims("Alice") == []


@pytest.mark.parametrize("stage", ["registration_failure", "post_mail_failure"])
def test_run_web_gift_claim_baseline_refresh_auth_error_propagates(stage):
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWAuthError, HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    responses = [_mail_get_all_response([old_mail])]
    if stage == "registration_failure":
        responses.append(HWResponse(status=ResponseStatus.ERROR, error_name="regFail"))
    else:
        responses.extend(
            [
                _registration_success(),
                HWResponse(status=ResponseStatus.ERROR, error_name="mailFail"),
            ]
        )
    responses.append(HWAuthError("expired"))
    client = _gift_fake_client(responses)
    with pytest.raises(HWAuthError):
        run_web_gift_claim(client, account_alias="Alice", now=NOW)
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    expected_names = (
        ["mailGetAll", "registration", "mailGetAll"]
        if stage == "registration_failure"
        else ["mailGetAll", "registration", "mailGetAll", "mailGetAll"]
    )
    assert names == expected_names
    reg_gift_ids = [
        call[0]["calls"][0]["args"]["giftId"]
        for call in client.calls
        if call[0]["calls"][0]["name"] == "registration"
    ]
    assert reg_gift_ids == ["G1"]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert set(claims) == {"G1"}
    assert claims["G1"]["status"] == "error"


def test_run_web_gift_claim_counts_duplicate_no_id_freebie_mails():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    no_id = {
        "type": "freebie",
        "senderId": "-306",
        "ctime": "100",
        "reward": {"starmoney": 10},
    }
    duplicated = dict(no_id)
    client = _gift_fake_client(
        [
            _mail_get_all_response([no_id]),
            _registration_success(),
            _mail_get_all_response([no_id, duplicated]),
            _registration_success(),
            _mail_get_all_response([no_id, duplicated]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status) for item in result.items] == [
        ("G1", "claimed"),
        ("G2", "already"),
    ]


def test_run_web_gift_claim_baseline_mail_failure_is_account_error():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [HWResponse(status=ResponseStatus.ERROR, error_name="boom")]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == "mailGetAll failed: boom"
    assert result.items == []
    assert len(client.calls) == 1
    assert client.sleeps == 0
    assert list_claims("Alice") == []


def test_run_web_gift_claim_post_registration_mail_failure_records_error():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            _registration_success(),
            HWResponse(status=ResponseStatus.ERROR, error_name="mailFail"),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "mailGetAll failed: mailFail")
    ]
    assert result.failed == 1
    assert client.sleeps == 2
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G1"]["error"] == "mailGetAll failed: mailFail"
    assert claims["G1"]["attempts"] == 1


def test_fetch_freebie_mail_keys_propagates_call_rpc_exception():
    from hw_genie.commands.web_gifts import _fetch_freebie_mail_keys

    def call_rpc(payload):
        raise RuntimeError("transport down")

    with pytest.raises(RuntimeError, match="transport down"):
        _fetch_freebie_mail_keys(call_rpc)


def test_run_web_gift_claim_initial_baseline_exception_is_account_error():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client([RuntimeError("transport down")])
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error == "mailGetAll failed: transport down"
    assert result.items == []
    assert len(client.calls) == 1
    assert list_claims("Alice") == []


def test_run_web_gift_claim_post_registration_mail_exception_invalidates_baseline():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    delayed_mail = _freebie_mail("delayed", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            _registration_success(),
            RuntimeError("transport down"),
            _mail_get_all_response([old_mail, delayed_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, delayed_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "mailGetAll failed: transport down"),
        ("G2", "already", None),
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G2"]["status"] == "already"


def test_run_web_gift_claim_propagates_auth_error():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWAuthError

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client([HWAuthError("expired")])
    with pytest.raises(HWAuthError):
        run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert list_claims("Alice") == []


def test_run_web_gift_claim_refreshes_baseline_after_post_mail_failure():
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import HWResponse, ResponseStatus

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    delayed_mail = _freebie_mail("delayed", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            _registration_success(),
            HWResponse(status=ResponseStatus.ERROR, error_name="mailFail"),
            _mail_get_all_response([old_mail, delayed_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, delayed_mail]),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert result.error is None
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "mailGetAll failed: mailFail"),
        ("G2", "already", None),
    ]
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    assert client.sleeps == 5
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert claims["G1"]["status"] == "error"
    assert claims["G2"]["status"] == "already"


def test_run_web_gift_claim_record_claim_failure_stops_and_keeps_items(monkeypatch):
    import hw_genie.commands.web_gifts as commands
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog(
        [
            _gift_record("G1", expires_at=NOW + timedelta(hours=2)),
            _gift_record("G2", expires_at=NOW + timedelta(hours=3)),
            _gift_record("G3"),
        ],
        now=NOW,
    )
    old_mail = _freebie_mail("old")
    new_mail = _freebie_mail("new", ctime="200")
    client = _gift_fake_client(
        [
            _mail_get_all_response([old_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, new_mail]),
            _registration_success(),
            _mail_get_all_response([old_mail, new_mail]),
        ]
    )
    real_record_claim = commands.record_claim

    def fake_record_claim(**kwargs):
        if kwargs["gift_id"] == "G2":
            raise RuntimeError("db down")
        return real_record_claim(**kwargs)

    monkeypatch.setattr(commands, "record_claim", fake_record_claim)
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status) for item in result.items] == [
        ("G1", "claimed"),
        ("G2", "already"),
    ]
    assert result.error == "failed to record claim for G2: db down"
    names = [call[0]["calls"][0]["name"] for call in client.calls]
    assert names == [
        "mailGetAll",
        "registration",
        "mailGetAll",
        "registration",
        "mailGetAll",
    ]
    assert client.sleeps == 4
    claims = {row["gift_id"]: row for row in list_claims("Alice")}
    assert set(claims) == {"G1"}


def test_run_web_gift_claim_registration_exception_sleep_count():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    client = _gift_fake_client(
        [
            _mail_get_all_response([_freebie_mail("old")]),
            RuntimeError("network"),
        ]
    )
    result = run_web_gift_claim(client, account_alias="Alice", now=NOW)
    assert [(item.gift_id, item.status, item.error) for item in result.items] == [
        ("G1", "error", "registration failed: network")
    ]
    assert client.sleeps == 1


def test_cmd_web_gift_claim_dry_run_raw_does_not_sync_or_require_session(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.database import Account

    with get_write_session_local()() as db:
        db.add(Account(player_id="dave-1", alias="Dave"))
        db.commit()
    upsert_catalog([_gift_record("G1")], now=NOW)
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not sync")),
    )
    commands.cmd_web_gift_claim(
        Namespace(account="dave", dry_run=True, raw=True)
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "account": "Dave",
        "dry_run": True,
        "error": None,
        "items": [{"gift_id": "G1", "status": "planned", "error": None}],
    }


def test_cmd_web_gift_claim_dry_run_non_raw_renders_plan(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.database import Account

    with get_write_session_local()() as db:
        db.add(Account(player_id="dave-1", alias="Dave"))
        db.commit()
    upsert_catalog([_gift_record("G1")], now=NOW)
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not sync")),
    )
    commands.cmd_web_gift_claim(
        Namespace(account="dave", dry_run=True, raw=False)
    )
    out = capsys.readouterr().out
    assert "Web Gift claim (dry-run)" in out
    assert "Gift ID | Status | Error" in out
    assert "| planned |" in out
    assert "No pending" not in out


def test_cmd_web_gift_claim_live_syncs_renders_and_raises_on_failure(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import HWCliError, SessionNotFoundError
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    calls = []
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: calls.append("sync")
        or SyncResult(warnings=["levvvel: down"]),
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: (
            calls.append(("run", kwargs["account_alias"], kwargs["dry_run"]))
            or commands.WebGiftClaimResult(
                account="Alice",
                items=[commands.WebGiftClaimItem(gift_id="G1", status="claimed")],
            )
        ),
    )
    commands.cmd_web_gift_claim(
        Namespace(account="Alice", dry_run=False, raw=False)
    )
    out = capsys.readouterr().out
    assert "Warning: levvvel: down" in out
    assert "G1" in out
    assert "claimed" in out
    assert calls == ["sync", ("run", "Alice", False)]

    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice",
            items=[commands.WebGiftClaimItem(gift_id="G1", status="error", error="boom")],
        ),
    )
    with pytest.raises(HWCliError, match="1 claim"):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )

    monkeypatch.setattr(commands, "load_session_headers", lambda account: None)
    with pytest.raises(SessionNotFoundError):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )


def test_web_gift_claim_routine_live_calls_run_with_resolved_alias(monkeypatch):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.runner import web_gift_claim_routine

    _save_account("Alice")
    calls = []

    def fake_run(client, **kwargs):
        calls.append((client, kwargs))
        return commands.WebGiftClaimResult(account=kwargs["account_alias"])

    monkeypatch.setattr(commands, "run_web_gift_claim", fake_run)
    sentinel = object()
    routine = web_gift_claim_routine(dry_run=False)
    result = routine(sentinel, "alice")
    assert result.account == "Alice"
    assert calls == [(sentinel, {"account_alias": "Alice", "dry_run": False})]


def test_run_web_gift_claim_requires_client_when_not_dry_run():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    with pytest.raises(ValueError, match="client is required unless dry_run"):
        run_web_gift_claim(None, account_alias="Alice", now=NOW)


def test_run_web_gift_claim_requires_client_even_with_no_pending_gifts():
    from hw_genie.commands.web_gifts import run_web_gift_claim

    _save_account("Alice")
    with pytest.raises(ValueError, match="client is required unless dry_run"):
        run_web_gift_claim(None, account_alias="Alice", now=NOW)


def test_formatted_claim_error_line_identical_for_raw_and_non_raw(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice", error="mailGetAll failed: boom"
        ),
    )
    expected = commands._format_web_gift_claim_error_line(
        "Alice", "mailGetAll failed: boom"
    )
    with pytest.raises(SystemExit):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )
    non_raw_lines = capsys.readouterr().out.splitlines()
    with pytest.raises(SystemExit):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=True)
        )
    raw_lines = capsys.readouterr().err.splitlines()
    assert non_raw_lines.count(expected) == 1
    assert raw_lines == [expected]


def test_web_gift_claim_routine_and_multi_summary(capsys):
    from hw_genie.commands.web_gifts import (
        WebGiftClaimItem,
        WebGiftClaimResult,
    )
    from hw_genie.runner import summarize_web_gifts, web_gift_claim_routine

    _save_account("Alice")
    upsert_catalog([_gift_record("G1")], now=NOW)
    routine = web_gift_claim_routine(dry_run=True)
    assert getattr(routine, "requires_session", True) is False
    assert getattr(web_gift_claim_routine(dry_run=False), "requires_session", True) is True
    result = routine(None, "alice")  # type: ignore[arg-type]
    assert result.account == "Alice"
    assert [(item.gift_id, item.status) for item in result.items] == [
        ("G1", "planned")
    ]

    ok = WebGiftClaimResult(
        account="Alice",
        items=[
            WebGiftClaimItem(gift_id="G1", status="claimed"),
            WebGiftClaimItem(gift_id="G2", status="already"),
        ],
    )
    failed = WebGiftClaimResult(
        account="Bob",
        items=[WebGiftClaimItem(gift_id="G3", status="error", error="boom")],
    )
    broken = WebGiftClaimResult(account="Carol", error="db unavailable")
    failed_count = summarize_web_gifts(
        [("Alice", (ok, None)), ("Bob", (failed, None)), ("Carol", (broken, None))],
        claim=True,
    )
    assert failed_count == 2
    out = capsys.readouterr().out
    assert "Alice" in out
    assert "Bob" in out
    assert "Carol" in out
    assert "❌ Failed (2): Bob, Carol" in out

    planned = WebGiftClaimResult(
        account="Carol",
        dry_run=True,
        items=[WebGiftClaimItem(gift_id="G1", status="planned")],
    )
    assert summarize_web_gifts([("Carol", (planned, None))], claim=True, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "Multi web-gift claim summary (dry-run)" in out
    assert "Planned gifts" in out
    assert "G1" in out
    assert "account(s) planned" in out

    partial = WebGiftClaimResult(
        account="Dave",
        items=[
            WebGiftClaimItem(gift_id="G4", status="claimed"),
            WebGiftClaimItem(gift_id="G5", status="error", error="boom"),
        ],
        error="failed to record claim for G5: db down",
    )
    assert summarize_web_gifts([("Dave", (partial, None))], claim=True) == 1
    out = capsys.readouterr().out
    assert "account(s) succeeded" in out
    dave_line = next(line for line in out.splitlines() if line.startswith("Dave"))
    assert "1" in dave_line
    assert "0" in dave_line
    assert "failed to record claim for G5: db down" in out
    assert "G5: boom" in out
    assert "Failed (1): Dave" in out


def test_web_gift_claim_run_log_failure_mapping():
    from hw_genie.commands.web_gifts import (
        WebGiftClaimItem,
        WebGiftClaimResult,
    )
    from hw_genie.main import _run_log_account_failure

    ok = WebGiftClaimResult(
        account="a",
        items=[WebGiftClaimItem(gift_id="G1", status="claimed")],
    )
    failed = WebGiftClaimResult(
        account="a",
        items=[WebGiftClaimItem(gift_id="G1", status="error", error="boom")],
    )
    broken = WebGiftClaimResult(account="a", error="db unavailable")
    assert _run_log_account_failure("web-gift", ok, None) is None
    assert _run_log_account_failure("web-gift", failed, None) == "1 claim(s) failed"
    assert _run_log_account_failure("web-gift", broken, None) == "db unavailable"


def test_print_web_gift_claim_result_status_labels(capsys):
    from hw_genie.commands import web_gifts as commands

    result = commands.WebGiftClaimResult(
        account="Alice",
        items=[
            commands.WebGiftClaimItem(gift_id="G1", status="claimed"),
            commands.WebGiftClaimItem(gift_id="G2", status="already"),
            commands.WebGiftClaimItem(gift_id="G3", status="error", error="boom"),
            commands.WebGiftClaimItem(gift_id="G4", status="planned"),
        ],
    )
    commands.print_web_gift_claim_result(result)
    out = capsys.readouterr().out
    assert "success (claimed)" in out
    assert "| already |" in out
    assert "| error | boom" in out
    assert "| planned |" in out

    commands.print_web_gift_claim_result(
        commands.WebGiftClaimResult(account="Alice", error="secret error")
    )
    out = capsys.readouterr().out
    error_line = (
        f"{commands.Emojis.ERROR}[Alice] Failed to claim Web Gift links: "
        "secret error"
    )
    assert out.count(error_line) == 1
    assert "No pending Web Gift links." not in out
    assert "Gift ID | Status" not in out

    commands.print_web_gift_claim_result(
        commands.WebGiftClaimResult(
            account="Alice",
            items=[commands.WebGiftClaimItem(gift_id="G1", status="claimed")],
            error="failed to record claim for G2: db down",
        )
    )
    out = capsys.readouterr().out
    assert "Gift ID | Status" in out
    assert "G1" in out
    assert "success (claimed)" in out
    error_line = (
        f"{commands.Emojis.ERROR}[Alice] Failed to claim Web Gift links: "
        "failed to record claim for G2: db down"
    )
    assert out.count(error_line) == 1
    assert out.count("Web Gift claim") == 1
    assert "No pending Web Gift links." not in out

    commands.print_web_gift_claim_result(commands.WebGiftClaimResult(account="Alice"))
    out = capsys.readouterr().out
    assert "No pending Web Gift links." in out
    assert out.count("Web Gift claim") == 1


def test_cmd_web_gift_claim_result_error_output_contract(monkeypatch, capsys):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice", error="mailGetAll failed: boom"
        ),
    )
    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )
    assert exc.value.code == 1
    captured = capsys.readouterr()
    line = "[Alice] Failed to claim Web Gift links: mailGetAll failed: boom"
    assert captured.out.count(line) == 1
    assert captured.err == ""
    assert "Gift ID | Status" not in captured.out
    assert "No pending Web Gift links." not in captured.out
    assert captured.out.count("Web Gift claim") == 1

    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=True)
        )
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count(line) == 1


def test_cmd_web_gift_claim_raw_account_error_with_items_prints_only_error(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice",
            items=[commands.WebGiftClaimItem(gift_id="G1", status="claimed")],
            error="failed to record claim for G1: db down",
        ),
    )
    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=True)
        )
    assert exc.value.code == 1
    captured = capsys.readouterr()
    line = (
        f"{commands.Emojis.ERROR}[Alice] Failed to claim Web Gift links: "
        "failed to record claim for G1: db down"
    )
    assert captured.out == ""
    assert captured.err == line + "\n"
    assert captured.err.count(line) == 1


def test_cmd_web_gift_claim_partial_error_prints_items_then_error_once(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice",
            items=[commands.WebGiftClaimItem(gift_id="G1", status="claimed")],
            error="failed to record claim for G2: db down",
        ),
    )
    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "Gift ID | Status" in captured.out
    assert "G1" in captured.out
    assert "success (claimed)" in captured.out
    line = "[Alice] Failed to claim Web Gift links: failed to record claim for G2: db down"
    assert captured.out.count(line) == 1
    assert captured.out.count("Web Gift claim") == 1
    assert captured.out.count("Gift ID | Status") == 1
    assert "No pending Web Gift links." not in captured.out

    with pytest.raises(SystemExit) as exc:
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=True)
        )
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    raw_line = (
        f"{commands.Emojis.ERROR}[Alice] Failed to claim Web Gift links: "
        "failed to record claim for G2: db down"
    )
    assert captured.err == raw_line + "\n"


def test_cmd_web_gift_claim_item_error_exits_after_output_and_raw_warnings_stderr(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import HWCliError
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: SyncResult(warnings=["levvvel: down"]),
    )
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice",
            items=[
                commands.WebGiftClaimItem(
                    gift_id="G1", status="error", error="boom"
                )
            ],
        ),
    )
    with pytest.raises(HWCliError, match="1 claim"):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=False)
        )
    captured = capsys.readouterr()
    assert "G1" in captured.out
    assert "Warning: levvvel: down" in captured.out

    with pytest.raises(HWCliError, match="1 claim"):
        commands.cmd_web_gift_claim(
            Namespace(account="Alice", dry_run=False, raw=True)
        )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["items"] == [
        {"gift_id": "G1", "status": "error", "error": "boom"}
    ]
    assert "Warning: levvvel: down" in captured.err
    assert "Warning" not in captured.out


def test_cmd_web_gift_claim_rejects_missing_or_partial_session_before_sync(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.core.database import Account
    from hw_genie.core.session_manager import SessionManager

    SessionManager.save(
        "Bob",
        {
            "headers": {"content-type": "application/json"},
            "player": {"id": "b1", "name": "Bob"},
        },
    )
    with get_write_session_local()() as db:
        db.add(Account(player_id="c1", alias="Carol"))
        db.commit()
    sync_calls: list[str] = []
    monkeypatch.setattr(
        commands,
        "sync_catalog",
        lambda **kwargs: sync_calls.append("sync"),
    )
    for alias, canonical in (("bob", "Bob"), ("Carol", "Carol")):
        with pytest.raises(SessionNotFoundError) as exc:
            commands.cmd_web_gift_claim(
                Namespace(account=alias, dry_run=False, raw=False)
            )
        assert str(exc.value) == (
            f"Session not found for account '{canonical}'. "
            "Re-sync via auth-server/curl, then retry."
        )
    assert sync_calls == []
    capsys.readouterr()


def test_cmd_web_gift_claim_accepts_single_x_auth_header_and_rejects_other_headers(
    monkeypatch, capsys
):
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.core.database import Account, get_write_session_local
    from hw_genie.core.web_gifts import SyncResult

    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "a1", "name": "Alice"}},
    )
    with get_write_session_local()() as db:
        if db.query(Account).filter(Account.alias == "Bob").first() is None:
            db.add(Account(player_id="b1", alias="Bob"))
            db.commit()
    SessionManager.save(
        "Bob",
        {"headers": {"foo": "bar"}, "player": {"id": "b1", "name": "Bob"}},
    )
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    seen_headers = []
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: seen_headers.append(client.headers)
        or commands.WebGiftClaimResult(account="Alice"),
    )
    commands.cmd_web_gift_claim(Namespace(account="Alice", dry_run=False, raw=False))
    assert seen_headers == [{"x-auth-token": "t"}]
    with pytest.raises(SessionNotFoundError) as exc:
        commands.cmd_web_gift_claim(Namespace(account="Bob", dry_run=False, raw=False))
    assert str(exc.value) == (
        "Session not found for account 'Bob'. "
        "Re-sync via auth-server/curl, then retry."
    )
    capsys.readouterr()


@pytest.mark.parametrize("raw", [False, True])
def test_main_web_gift_claim_item_error_prints_stderr_error_once(
    monkeypatch, capsys, raw
):
    from hw_genie import main as main_mod
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.web_gifts import SyncResult

    _save_account("Alice")
    monkeypatch.setattr(main_mod, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    monkeypatch.setattr("hw_genie.core.database.ensure_env_loaded", lambda: None)
    monkeypatch.setattr(
        commands, "sync_catalog", lambda **kwargs: SyncResult(warnings=[])
    )
    monkeypatch.setattr(commands, "HWClient", lambda headers: object())
    monkeypatch.setattr(
        commands,
        "run_web_gift_claim",
        lambda client, **kwargs: commands.WebGiftClaimResult(
            account="Alice",
            items=[commands.WebGiftClaimItem(gift_id="G1", status="error", error="boom")],
        ),
    )
    argv = ["web-gift", "claim", "-a", "Alice"]
    if raw:
        argv.append("--raw")
    with pytest.raises(SystemExit) as exc:
        main_mod.main(argv)
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.err.count("1 claim(s) failed") == 1
    assert captured.err.count(f"{commands.Emojis.ERROR}1 claim(s) failed") == 1
    assert "Unexpected Error" not in captured.err
    if raw:
        payload = json.loads(captured.out)
        assert payload["items"] == [
            {"gift_id": "G1", "status": "error", "error": "boom"}
        ]
    else:
        assert "| error | boom" in captured.out
    capsys.readouterr()


def test_preflight_web_gift_accounts_session_boundaries(monkeypatch):
    from hw_genie import main
    from hw_genie.commands import web_gifts as commands
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.core.database import Account, get_write_session_local

    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "t"}, "player": {"id": "a1", "name": "Alice"}},
    )
    SessionManager.save(
        "Bob",
        {"headers": {"foo": "bar"}, "player": {"id": "b1", "name": "Bob"}},
    )
    for alias, pid in (("Alice", "a1"), ("Bob", "b1"), ("Carol", "c1")):
        with get_write_session_local()() as db:
            if db.query(Account).filter(Account.alias == alias).first() is None:
                db.add(Account(player_id=pid, alias=alias))
                db.commit()

    ready, prefailed, canonical_by_input = main._preflight_web_gift_accounts(
        ["Alice", "Bob", "Carol"], require_session=True
    )
    assert ready == ["Alice"]
    assert canonical_by_input == {"Alice": "Alice", "Bob": "Bob", "Carol": "Carol"}
    assert set(prefailed) == {"Bob", "Carol"}
    for alias in ("Bob", "Carol"):
        err = prefailed[alias][1]
        assert isinstance(err, SessionNotFoundError)
        assert str(err) == (
            f"Session not found for account '{alias}'. "
            "Re-sync via auth-server/curl, then retry."
        )

    def boom(account):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(commands, "load_session_headers", boom)
    with pytest.raises(RuntimeError, match="db unavailable"):
        main._preflight_web_gift_accounts(["Alice"], require_session=True)
