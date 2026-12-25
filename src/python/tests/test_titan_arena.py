from unittest.mock import MagicMock

import pytest

from hw_genie.battle.engine import (
    BattleEstimate,
    PythonBattleEngine,
    battle_estimate_from_bridge_result,
    config_getter_for,
    get_default_engine,
)
from hw_genie.core.client import ResponseStatus


def _ok(detail: dict) -> MagicMock:
    res = MagicMock()
    res.is_success = True
    res.detail = detail
    return res


def _err(name: str = "NotAvailable", detail: dict | None = None) -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.error_name = name
    res.detail = detail or {}
    return res


# ---------------------------------------------------------------------------
# Battle engine
# ---------------------------------------------------------------------------


def test_dummy_remedy_matches_diagnostic_cause():
    """Each dummy cause maps to the remedy that actually fixes it."""
    from hw_genie.commands.titan_arena import _dummy_remedy

    assert "game tab active" in _dummy_remedy("in-page calc timed out after 10s")
    assert "open or reload" in _dummy_remedy("no engine in this frame")
    assert "update the Dev userscript" in _dummy_remedy(
        "BattleInstantPlay completion signal not found (prototype ordinal drift)"
    )


def test_python_engine_estimates_win_for_stronger_attackers():
    battle = {
        "attackers": {
            "4003": {"id": 4003, "power": 200_000, "hp": 10_000_000},
        },
        "defenders": [
            {
                "4000": {"id": 4000, "power": 10_000, "hp": 1_000_000},
            }
        ],
    }
    est = PythonBattleEngine().calc(battle)
    assert isinstance(est, BattleEstimate)
    assert est.win is True
    assert est.stars == 3
    assert est.progress[0]["attackers"]["heroes"]["4003"]["isDead"] is False
    assert est.progress[0]["defenders"]["heroes"]["4000"]["isDead"] is True


def test_python_engine_estimates_loss_for_weaker_attackers():
    battle = {
        "attackers": {
            "4003": {"id": 4003, "power": 5_000, "hp": 500_000},
        },
        "defenders": [
            {
                "4000": {"id": 4000, "power": 200_000, "hp": 30_000_000},
            }
        ],
    }
    est = PythonBattleEngine().calc(battle)
    assert est.win is False
    assert est.stars == 0
    assert est.progress[0]["defenders"]["heroes"]["4000"]["isDead"] is False


def test_get_default_engine_returns_python_for_estimate():
    engine = get_default_engine("estimate")
    assert isinstance(engine, PythonBattleEngine)


def test_get_default_engine_returns_js_bridge_for_hybrid():
    # Construct the JS bridge without exercising the network. We only
    # verify that the class is selected; actual HTTP interaction is
    # covered by the auth-server /toe/* tests.
    engine = get_default_engine("hybrid", auth_server_url="http://127.0.0.1:1", user_id="x")
    assert engine.__class__.__name__ == "JsBridgeBattleEngine"


def test_select_auto_rivals_sorts():
    from hw_genie.commands.titan_arena import _select_auto_rivals

    status = {
        "rivals": {
            "-480511": {"attackScore": 167, "power": "1800000"},
            "-480711": {"attackScore": 120, "power": "1800000"},
            "49301300": {"attackScore": 0, "power": "495427"},
            "19913600": {"attackScore": 250, "power": "545611"},
        }
    }
    res = _select_auto_rivals(status)
    assert res == ["49301300", "-480711", "-480511"]  # 0 < 120 < 167, wall優先は同score時


def test_select_auto_rivals_threshold_boundary():
    from hw_genie.commands.titan_arena import _select_auto_rivals

    status = {
        "rivals": {
            "a": {"attackScore": 249, "power": "1"},
            "b": {"attackScore": 250, "power": "1"},
            "c": {"attackScore": 251, "power": "1"},
        }
    }
    assert _select_auto_rivals(status) == ["a"]
    assert _select_auto_rivals(status, threshold=251) == ["a", "b"]


def test_battle_estimate_from_bridge_result_unwraps_envelope():
    """Regression: the userscript posts {progress, result:{win,stars}} and the
    auth server stores it verbatim. The engine must unwrap one level —
    previously it read win/stars off the envelope (always False/0) while
    sending the real progress, which the server rejected as Invalid battle."""
    progress = [{"attackers": {"heroes": {}}, "defenders": {"heroes": {}}}]
    est = battle_estimate_from_bridge_result(
        {"progress": progress, "result": {"win": True, "stars": 2}}
    )
    assert est.win is True
    assert est.stars == 2
    assert est.progress == progress


def test_battle_estimate_from_bridge_result_accepts_flat_dict():
    est = battle_estimate_from_bridge_result(
        {"win": True, "stars": 3, "progress": [{"r": 1}]}
    )
    assert (est.win, est.stars, est.progress) == (True, 3, [{"r": 1}])


def test_battle_estimate_from_bridge_result_safe_int():
    """stars=None/str never raises; non-list progress coerces to []."""
    est = battle_estimate_from_bridge_result({"win": True, "stars": None, "progress": [{"r": 1}]})
    assert est.stars == 0
    est2 = battle_estimate_from_bridge_result({"win": False, "stars": "3", "progress": "nope"})
    assert est2.stars == 3
    assert est2.progress == []
    est3 = battle_estimate_from_bridge_result({"progress": [], "result": {"win": True, "stars": None}})
    assert est3.stars == 0


def test_battle_estimate_from_bridge_result_preserves_diag():
    """Dummy submissions carry the userscript's calc-failure reason."""
    est = battle_estimate_from_bridge_result(
        {
            "progress": [{"attackers": {"heroes": {}}, "defenders": {"heroes": {}}}],
            "result": {"win": False, "stars": 0},
            "error": "BattleInstantPlay completion signal not found (prototype ordinal drift)",
        }
    )
    assert est.diag == "BattleInstantPlay completion signal not found (prototype ordinal drift)"
    assert battle_estimate_from_bridge_result({"win": False, "stars": 0, "progress": []}).diag is None


def test_bridge_dead_error_carries_partial_results():
    from hw_genie.battle.engine import BridgeDeadError

    err = BridgeDeadError("dead", partial_results=[{"rivalId": "1"}])
    assert err.partial_results == [{"rivalId": "1"}]
    assert isinstance(err, Exception)


def test_fmt_duration():
    from hw_genie.commands.titan_arena import _fmt_duration

    assert _fmt_duration(5) == "5s"
    assert _fmt_duration(59) == "59s"
    assert _fmt_duration(65) == "1m05s"
    assert _fmt_duration(600) == "10m00s"
    assert _fmt_duration(-3) == "0s"
    assert _fmt_duration(float("inf")) == "?"
    assert _fmt_duration(float("-inf")) == "?"
    assert _fmt_duration(float("nan")) == "?"


def test_js_bridge_heartbeat_while_waiting(monkeypatch, capsys):
    """Bridge waits print periodic heartbeats so long calcs don't look hung."""
    import json as _json

    from hw_genie.battle.engine import JsBridgeBattleEngine

    polls = {"n": 0}

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return _json.dumps(self._payload).encode()

    def fake_urlopen(req, timeout=5):
        if req.full_url.endswith("/toe/job"):
            return FakeResp({"id": "abcdef1234567890"})
        polls["n"] += 1
        if polls["n"] < 3:
            return FakeResp({"status": "pending"})
        return FakeResp({"status": "done", "result": {"progress": [], "result": {"win": True, "stars": 3}}})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.01, timeout=5, heartbeat_interval=0.02)
    msgs: list = []
    est = eng.calc({"attackers": {}, "defenders": [{}]}, on_progress=msgs.append)
    assert est.win is True and est.stars == 3
    assert any("waiting for userscript job abcdef12" in m for m in msgs)
    # Default (no on_progress) stays silent.
    polls["n"] = 0
    est2 = eng.calc({"attackers": {}, "defenders": [{}]})
    assert est2.win is True
    out = capsys.readouterr().out
    assert "waiting for userscript job" not in out


def test_playwright_battle_js_helpers_throw_descriptive_errors():
    """Embedded Playwright JS must name the missing key on resolution failure.

    Regression: an unguarded `.pop()[0]` surfaced only as
    `TypeError: Cannot read properties of undefined` after a game update.
    """
    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    assert "not found in Haxe class prototype" in PLAYWRIGHT_BATTLE_JS
    assert "out of range in Haxe class keys" in PLAYWRIGHT_BATTLE_JS
    assert "out of range in Haxe prototype keys" in PLAYWRIGHT_BATTLE_JS
    # The old unguarded one-liner must not come back.
    assert "filter(e => e[1] === name).pop()[0]" not in PLAYWRIGHT_BATTLE_JS


def test_playwright_battle_js_resolves_signal_with_drift_fallback():
    """The snippet must resolve the completion signal, not pin ordinal 9.

    Regression: the game's 2026-11-20 update moved the BattleInstantPlay
    completion signal from prototype ordinal 9 to 10 (HerowarsHelper 2.476+
    uses 10). A pinned ordinal makes every headless battle a dummy.
    """
    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    assert "getProtoFn(game.BattleInstantPlay, 10)" in PLAYWRIGHT_BATTLE_JS
    assert "getProtoFn(game.BattleInstantPlay, 9)" not in PLAYWRIGHT_BATTLE_JS
    assert "signal not found" in PLAYWRIGHT_BATTLE_JS
    # Real game signals (signals.Signal1) expose add+subscribe; ``dispatch``
    # is minified per build, so the shape check must accept either.
    assert "typeof v.subscribe === 'function'" in PLAYWRIGHT_BATTLE_JS


def test_playwright_battle_js_uses_titan_clan_pvp_and_instant_presets():
    """ToE must simulate with the client's battle config.

    Regression: the 2026-11-26 update (serverVersion 302) rejects
    ``get_titanPvpManual`` progress as ``Invalid battle``. The game's
    TitanArenaBattleThread uses ``get_titanClanPvp``; the offline instant sim
    uses ``isReplay=false`` (the client's instant/skip path) because
    ``isReplay=true`` enables the ``effects.ultReseed`` session, whose
    battleSeed_next proof cannot be produced offline.
    """
    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    # Scope the getter check to the config lookup so unrelated mentions of
    # ``get_titanPvpManual`` elsewhere in the script cannot make it brittle.
    # The getter is passed in by the caller (Python default: get_titanClanPvp).
    assert "getF(game.BattleConfigStorage, configGetter)" in PLAYWRIGHT_BATTLE_JS
    assert "game.BattleConfigStorage, 'get_titanPvpManual'" not in PLAYWRIGHT_BATTLE_JS
    assert "new game.BattlePresets(false, false, true, config, false)" in PLAYWRIGHT_BATTLE_JS
    assert config_getter_for("titan_arena") == "get_titanClanPvp"
    assert config_getter_for("toe") == "get_titanClanPvp"


def test_playwright_browser_headers_keep_only_auth_headers():
    """``new_context(extra_http_headers=...)`` must not leak non-auth headers.

    Playwright applies those headers to every page request (HTML/JS/images),
    so a stored ``Content-Type`` must be dropped before handing them over.
    """
    from hw_genie.battle.engine import _browser_headers

    headers = {
        "X-Request-Id": "3",
        "x-auth-token": "t",
        "X-Auth-Session-Id": "s",
        "Content-Type": "application/json; charset=UTF-8",
        "User-Agent": "Mozilla/5.0",
        "Accept": "*/*",
    }

    assert _browser_headers(headers) == {
        "X-Request-Id": "3",
        "x-auth-token": "t",
        "X-Auth-Session-Id": "s",
    }
    # 元の dict は変更しない
    assert "Content-Type" in headers


def test_playwright_browser_headers_none_when_empty():
    """空 dict / None / 対象ヘッダーなしは ``None``（Playwright の既定動作）。"""
    from hw_genie.battle.engine import _browser_headers

    assert _browser_headers(None) is None
    assert _browser_headers({}) is None
    assert _browser_headers({"Content-Type": "application/json"}) is None


def _fake_bridge_fetch(monkeypatch, *, done_after=2, timeout_jobs=(), now=None):
    """Install a fake urlopen that records POST/poll order for the job queue."""
    import json as _json
    import time as _time

    stamp = now if now is not None else _time.time()
    events: list[tuple[str, str]] = []
    jobs: dict[str, dict] = {}

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return _json.dumps(self._payload).encode()

    def fake_urlopen(req, timeout=5):
        if req.full_url.endswith("/toe/job"):
            job_id = f"job{len(jobs) + 1}"
            jobs[job_id] = {"polls": 0}
            events.append(("post", job_id))
            return FakeResp({"id": job_id})
        job_id = req.full_url.split("/toe/job/")[1].split("?")[0]
        events.append(("poll", job_id))
        state = jobs[job_id]
        state["polls"] += 1
        if state["polls"] < done_after:
            return FakeResp({"status": "pending", "id": job_id})
        if job_id in timeout_jobs:
            return FakeResp({"status": "pending", "id": job_id})
        return FakeResp(
            {
                "status": "done",
                "id": job_id,
                "result": {"progress": [], "result": {"win": True, "stars": 3}},
                "created_at": stamp - 1.0,
                "claimed_at": stamp - 0.5,
                "finished_at": stamp,
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return events, jobs


def test_js_bridge_calc_batch_posts_all_jobs_before_polling(monkeypatch):
    """calc_batch queues every battle first so the browser can drain them."""
    from hw_genie.battle.engine import JsBridgeBattleEngine

    events, _jobs = _fake_bridge_fetch(monkeypatch, done_after=2)
    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.001, timeout=5)
    out = eng.calc_batch([{"seed": 1}, {"seed": 2}, {"seed": 3}])
    assert [e.win for e in out] == [True, True, True]
    assert [e for e in events if e[0] == "post"] == [
        ("post", "job1"),
        ("post", "job2"),
        ("post", "job3"),
    ]
    # No poll may interleave with the submissions.
    assert events.index(("poll", "job1")) > events.index(("post", "job3"))

    summary = eng.timing_summary()
    assert summary is not None
    assert summary.startswith("ToE bridge timing (3 jobs, avg)")
    # queue_wait = claimed_at - created_at, sim = finished_at - claimed_at
    assert "queue 0.50s" in summary
    assert "sim 0.50s" in summary


def test_js_bridge_calc_batch_reports_per_job_timeout(monkeypatch):
    """A stalled (never claimed) job times out via the queue watchdog.

    The unclaimed job has no per-job clock; completions of the other jobs
    keep the queue alive until the whole queue goes quiet for ``timeout``.
    """
    from hw_genie.battle.engine import BridgeTimeoutError, JsBridgeBattleEngine

    _fake_bridge_fetch(monkeypatch, done_after=2, timeout_jobs=("job2",))
    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.001, timeout=0.01)
    out = eng.calc_batch([{"seed": 1}, {"seed": 2}])
    assert out[0].win is True
    assert isinstance(out[1], BridgeTimeoutError)
    assert "did not finish battle within" in str(out[1])
    # Only the finished job contributes a timing sample.
    assert len(eng.timings) == 1


def test_js_bridge_calc_batch_queued_job_does_not_time_out(monkeypatch):
    """A job waiting in the queue has no per-job clock while others progress."""
    import time

    from hw_genie.battle.engine import JsBridgeBattleEngine

    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.005, timeout=0.5)
    start = time.monotonic()
    monkeypatch.setattr(
        eng, "_post_job", lambda battle: (f"job{battle['seed']}", time.time(), 0.0)
    )
    done = {"status": "done", "result": {"progress": [], "result": {"win": True, "stars": 3}}}
    claimed: dict[str, float] = {}

    def fake_fetch(job_id):
        elapsed = time.monotonic() - start
        if job_id == "job1":
            if elapsed >= 0.15:
                return done
            return {"status": "pending", "claimed_at": claimed.setdefault(job_id, time.time())}
        if job_id == "job2":
            if elapsed >= 0.45:
                return done
            return {"status": "pending", "claimed_at": claimed.setdefault(job_id, time.time())}
        # job3 sits in the queue for longer than the 0.5s timeout; jobs 1-2
        # finishing refresh the watchdog until it is finally claimed.
        if elapsed < 0.75:
            return {"status": "pending"}
        return {"status": "pending", "claimed_at": claimed.setdefault(job_id, time.time())} \
            if elapsed < 0.85 else done

    monkeypatch.setattr(eng, "_fetch_job", fake_fetch)
    out = eng.calc_batch([{"seed": 1}, {"seed": 2}, {"seed": 3}])
    assert [item.win for item in out] == [True, True, True]
    assert "job3" in claimed


def test_js_bridge_timing_summary_empty_without_jobs():
    from hw_genie.battle.engine import JsBridgeBattleEngine

    assert JsBridgeBattleEngine("http://127.0.0.1:1", "u").timing_summary() is None


def test_js_bridge_calc_batch_empty_list_makes_no_request(monkeypatch):
    from hw_genie.battle.engine import JsBridgeBattleEngine

    def fake_urlopen(req, timeout=5):
        raise AssertionError("calc_batch([]) must not touch the network")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u")
    assert eng.calc_batch([]) == []


def test_js_bridge_calc_batch_timeout_uses_claimed_at(monkeypatch):
    """A long-queued job's clock starts when claimed, not when posted."""
    import time

    from hw_genie.battle.engine import BridgeTimeoutError, JsBridgeBattleEngine

    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.001, timeout=5)
    posted_at = time.time()
    monkeypatch.setattr(
        eng, "_post_job", lambda battle: (f"job{battle['seed']}", posted_at, 0.0)
    )

    def fake_fetch(job_id):
        if job_id == "job1":
            # Queued for a while, claimed 10s ago → already past the 5s clock.
            return {"status": "pending", "claimed_at": time.time() - 10}
        return {
            "status": "done",
            "result": {"progress": [], "result": {"win": True, "stars": 3}},
        }

    monkeypatch.setattr(eng, "_fetch_job", fake_fetch)
    start = time.monotonic()
    out = eng.calc_batch([{"seed": 1}, {"seed": 2}])
    elapsed = time.monotonic() - start
    assert isinstance(out[0], BridgeTimeoutError)
    assert out[1].win is True
    assert elapsed < 2.0


def test_js_bridge_calc_batch_decode_error_is_per_job(monkeypatch):
    """A malformed result fails only that job, never the whole batch."""
    import time

    import hw_genie.battle.engine as engine_module
    from hw_genie.battle.engine import BattleEstimate, BridgeError, JsBridgeBattleEngine

    eng = JsBridgeBattleEngine("http://127.0.0.1:1", "u", poll_interval=0.001, timeout=5)
    monkeypatch.setattr(
        eng, "_post_job", lambda battle: (f"job{battle['seed']}", time.time(), 0.0)
    )
    monkeypatch.setattr(
        eng,
        "_fetch_job",
        lambda job_id: {
            "status": "done",
            "result": {"progress": [], "result": {"win": True, "stars": 3}},
        },
    )
    calls = []

    def fake_decode(envelope):
        calls.append(envelope)
        if len(calls) == 2:
            raise ValueError("boom")
        return BattleEstimate(True, 3, [])

    monkeypatch.setattr(engine_module, "battle_estimate_from_bridge_result", fake_decode)
    out = eng.calc_batch([{"seed": 1}, {"seed": 2}])
    assert isinstance(out[0], BattleEstimate)
    assert isinstance(out[1], BridgeError)


def test_playwright_result_parser_handles_unexpected_shapes():
    """Playwright 結果が想定外でもクラッシュせず安全な値へ正規化する。"""
    from hw_genie.battle.engine import BridgeError, _estimate_from_playwright_result

    est = _estimate_from_playwright_result(
        {"result": {"win": True, "stars": 2}, "progress": "not-a-list"}
    )
    assert est.win is True
    assert est.stars == 2
    assert est.progress == []

    est2 = _estimate_from_playwright_result({"result": "bad", "progress": []})
    assert est2.win is False
    assert est2.stars == 0

    est3 = _estimate_from_playwright_result(
        {
            "result": {"win": "false", "stars": float("inf")},
            "progress": ["bad", {"r": 1}],
        }
    )
    assert est3.progress == [{"r": 1}]
    assert est3.win is False
    assert est3.stars == 0

    est4 = _estimate_from_playwright_result(
        {"result": {"win": True, "stars": True}, "progress": []}
    )
    assert est4.win is True
    assert est4.stars == 0

    with pytest.raises(BridgeError, match="invalid oracle response"):
        _estimate_from_playwright_result(["not", "a", "dict"])


@pytest.mark.parametrize(
    "detail",
    [
        {"response": ["bad-shape"]},
        {"response": {"battle": "bad"}},
        {"response": None},
        ["not-a-dict"],
    ],
)
def test_run_titan_arena_handles_unexpected_start_response(detail):
    """titanArenaStartBattle の response/battle が想定外でも battle={} で継続する。"""
    from hw_genie.commands.titan_arena import run_titan_arena

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.status = "success"
            res.error_name = None
            res.detail = detail
            return res

    result = run_titan_arena(
        FakeClient(),
        rival_id="1",
        titans=[1, 2, 3, 4, 5],
        dry_run=True,
    )

    assert result["status"] == ResponseStatus.SUCCESS
    assert result["battle"] == {}


@pytest.mark.parametrize("response", [None, ["bad"], "bad", 5])
def test_fetch_titan_arena_status_non_dict_response_returns_empty(response):
    """titanArenaGetStatus の response が非 dict でも {} を返す。"""
    from hw_genie.commands.titan_arena import fetch_titan_arena_status

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.detail = {"response": response}
            return res

    assert fetch_titan_arena_status(FakeClient()) == {}


@pytest.mark.parametrize(
    "detail",
    [
        None,
        ["bad"],
        {"response": None},
        {"response": 5},
        {"response": ["bad"]},
        {"response": {"titan_arena": "bad"}},
        {"response": {"titan_arena": [1, 2, 3, 4, "x"]}},
        {"response": {"titan_arena": [1, 2, 3, 4, float("inf")]}},
        {"response": {"titan_arena": [True, 2, 3, 4, 5]}},
        {"response": {"titan_arena": [1, 2, 3, 4]}},
    ],
)
def test_resolve_titans_malformed_team_response_falls_back_to_runtime_error(detail):
    """teamGetAll の malformed 応答は例外漏れせず既存の RuntimeError に落ちる。"""
    from hw_genie.commands.titan_arena import _resolve_titans

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.detail = detail
            return res

    with pytest.raises(RuntimeError, match="Could not resolve titan team"):
        _resolve_titans(FakeClient(), None)


@pytest.mark.parametrize(
    "detail,expected",
    [
        ({"tier": 1}, {"tier": 1}),
        (None, {}),
        (["bad"], {}),
        ("bad", {}),
    ],
)
def test_fetch_titan_arena_status_detail_shapes(detail, expected):
    """response キーなしの detail はそのまま、非 dict detail は {} を返す。"""
    from hw_genie.commands.titan_arena import fetch_titan_arena_status

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.detail = detail
            return res

    assert fetch_titan_arena_status(FakeClient()) == expected


@pytest.mark.parametrize(
    "titans",
    [
        [True, 2, 3, 4, 5],
        [1, 2, 3, 4, float("inf")],
        [1, 2, 3, 4, None],
        [1, 2, 3, 4, 1.9],
        [1, 2, 3],
        {1: 1, 2: 2, 3: 3, 4: 4, 5: 5},
        (1, 2, 3, 4, 5),
        ["1", "2", "3", "4", "5"],
    ],
)
def test_resolve_titans_rejects_invalid_explicit_titans(titans):
    """明示 --titans も bool/非 int/inf/長さ不一致を ValueError に正規化する。"""
    from hw_genie.commands.titan_arena import _resolve_titans

    class FakeClient:
        def call(self, payload):  # pragma: no cover - fetch must not run
            raise AssertionError("teamGetAll must not be called")

    with pytest.raises(ValueError, match="titans must be 5 integer ids"):
        _resolve_titans(FakeClient(), titans)


@pytest.mark.parametrize("win", ["false", "0", 1, 0, None, []])
def test_battle_estimate_from_bridge_result_win_requires_bool(win):
    """bridge result の win が bool でなければ False として扱う。"""
    est = battle_estimate_from_bridge_result({"win": win, "stars": 0, "progress": []})
    assert est.win is False


def test_battle_estimate_from_bridge_result_filters_non_dict_progress():
    """progress リスト内の非 dict 要素を除外する。"""
    est = battle_estimate_from_bridge_result(
        {"win": True, "stars": 1, "progress": ["bad", {"r": 1}, 2, None]}
    )
    assert est.progress == [{"r": 1}]


@pytest.mark.parametrize("envelope", ["bad", ["bad"], 5])
def test_battle_estimate_from_bridge_result_rejects_non_dict_envelope(envelope):
    """bridge 結果が非 dict でも AttributeError ではなく BridgeError にする。"""
    from hw_genie.battle.engine import BridgeError

    with pytest.raises(BridgeError, match="invalid oracle response"):
        battle_estimate_from_bridge_result(envelope)


@pytest.mark.parametrize("value", [10**400, float("inf"), float("nan"), "inf", "nan", True])
def test_safe_float_rejects_non_finite_and_overflow(value):
    """_safe_float は巨大整数・非有限値・bool を None にする。"""
    from hw_genie.battle.engine import _safe_float

    assert _safe_float(value) is None


def test_safe_float_accepts_finite_numbers_and_strings():
    """_safe_float は有限の数値・数値文字列を float として受理する。"""
    from hw_genie.battle.engine import _safe_float

    assert _safe_float(3) == 3.0
    assert _safe_float("2.5") == 2.5


def test_resolve_titans_accepts_numeric_strings_from_team_response():
    """teamGetAll の titan_arena が数値文字列でも int へ正規化して解決する。"""
    from hw_genie.commands.titan_arena import _resolve_titans

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.detail = {"response": {"titan_arena": ["1", "2", "3", "4", "5"]}}
            return res

    assert _resolve_titans(FakeClient(), None) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, None),
        (False, None),
        (float("inf"), None),
        (float("nan"), None),
        ("inf", None),
        (10**400, None),
        ("5", 5.0),
        (5, 5.0),
        (3, 3.0),
    ],
)
def test_end_battle_earned_filters_invalid_values(value, expected):
    """_end_battle_earned は bool/非有限/Overflow を None、数値は float にする。"""
    from hw_genie.commands.titan_arena import _end_battle_earned

    assert _end_battle_earned({"attackScoreEarned": value}) == expected


@pytest.mark.parametrize(
    "stars,expected",
    [
        (True, 0),
        (float("inf"), 0),
        (float("nan"), 0),
        (10**400, 10**400),
        (2.9, 2),
        (3, 3),
    ],
)
def test_loss_stars_handles_bool_inf_and_large_int(stars, expected):
    """_loss_stars は bool/inf/nan を 0、巨大 int を保持する。"""
    from hw_genie.commands.titan_arena import _loss_stars

    assert _loss_stars(MagicMock(stars=stars)) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ({"attackScore": True}, 0),
        ({"attackScore": float("inf")}, 0),
        ({"attackScore": float("nan")}, 0),
        ({"attackScore": "300"}, 300),
        ({"attackScore": 10**400}, 10**400),
        ("not-dict", 0),
    ],
)
def test_attack_score_handles_invalid_and_string_values(value, expected):
    """_attack_score は bool/inf/nan/非 dict を 0、数値文字列/巨大 int を整数化する。"""
    from hw_genie.commands.titan_arena import _attack_score

    assert _attack_score(value) == expected


@pytest.mark.parametrize(
    "info,expected",
    [
        (None, True),
        ({}, False),
        ({"attackScore": "250"}, True),
        ({"attackScore": True}, False),
        ({"attackScore": float("inf")}, False),
        ({"attackScore": 300}, True),
    ],
)
def test_is_already_cleared_handles_attack_score_types(monkeypatch, info, expected):
    """_is_already_cleared は文字列/bool/inf の attackScore でも落ちない。"""
    import hw_genie.commands.titan_arena as ta

    monkeypatch.setattr(
        ta,
        "fetch_titan_arena_status",
        lambda client: {"rivals": {"1": info}},
    )
    assert ta._is_already_cleared(object(), "1", 250) is expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2.5", 2),
        ("1e3", 1000),
        ("inf", 0),
        ("nan", 0),
        (float("inf"), 0),
        (10**400, 10**400),
        ("10**400", 0),
        (None, 0),
        (True, 0),
    ],
)
def test_safe_int_handles_numeric_strings_and_non_finite(value, expected):
    """_safe_int は小数・指数文字列を変換し非有限/bool/None を 0 にする。"""
    from hw_genie.battle.engine import _safe_int

    assert _safe_int(value) == expected

def test_run_titan_arena_shows_library_names(monkeypatch, capsys):
    from hw_genie.commands import titan_arena as mod
    from hw_genie.core.library import save_library

    save_library(
        {"hero": {"1": "Aurora", "2": "Galahad", "6001": "Oliver"}},
        locale="en",
        source={},
    )
    monkeypatch.setattr(mod, "_resolve_titans", lambda client, titans: [1, 2, 6001, 4, 5])
    monkeypatch.setattr(
        mod,
        "fetch_titan_arena_status",
        lambda client: {"rivals": {"7": {"attackScore": 0, "power": 100}}},
    )

    class FakeClient:
        def call(self, payload):
            res = MagicMock()
            res.is_success = True
            res.status = ResponseStatus.SUCCESS
            res.error_name = None
            res.detail = {"response": {"battle": {}}}
            return res

    result = mod.run_titan_arena(
        FakeClient(), rival_id=None, titans=None, dry_run=True
    )

    assert result["status"] == ResponseStatus.SUCCESS
    out = capsys.readouterr().out
    expected = "titans=[1 (Aurora), 2 (Galahad), 6001 (Oliver), 4, 5]"
    assert "Auto-selected rival 7" in out and expected in out
    assert "Titan Arena: rivalId=7" in out
    assert out.count(expected) >= 2
