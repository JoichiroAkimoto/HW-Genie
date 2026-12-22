import pytest
from fastapi.testclient import TestClient

from hw_genie.commands.auth_server import ToeJobStore, create_app


@pytest.fixture
def client():
    return TestClient(create_app())


def test_toe_job_round_trip(client):
    """A posted job can be claimed via /toe/next and a result POST resolves it."""
    account = "Dave"
    battle = {
        "type": "titan_arena",
        "seed": 1,
        "userId": "1",
        "typeId": "-470711",
        "attackers": {"4003": {"id": 4003, "power": 100, "hp": 1000}},
        "defenders": [{"4000": {"id": 4000, "power": 1, "hp": 100}}],
    }
    push = client.post("/toe/job", json={"account": account, "battle": battle})
    assert push.status_code == 200, push.text
    job_id = push.json()["id"]

    poll = client.get(f"/toe/next?account={account}")
    assert poll.status_code == 200
    assert poll.json()["id"] == job_id
    # Re-claim is allowed because /toe/next pops the queue
    poll2 = client.get(f"/toe/next?account={account}")
    assert poll2.status_code == 204

    result_payload = {
        "progress": [
            {
                "attackers": {"heroes": {"4003": {"hp": 100, "energy": 0, "isDead": False}}},
                "defenders": {"heroes": {"4000": {"hp": 0, "energy": 0, "isDead": True}}},
            }
        ],
        "result": {"win": True, "stars": 3},
    }
    submit = client.post(
        f"/toe/job/{job_id}/result",
        json={"account": account, "result": result_payload},
    )
    assert submit.status_code == 200
    fetch = client.get(f"/toe/job/{job_id}?account={account}")
    assert fetch.status_code == 200
    payload = fetch.json()
    assert payload["status"] == "done"
    # The submitted ``result`` is stored verbatim on the job, so the
    # outer ``result`` field of the job IS the payload we sent.
    assert payload["result"]["result"]["win"] is True
    assert payload["result"]["progress"][0]["attackers"]["heroes"]["4003"]["hp"] == 100


def test_toe_job_isolated_by_account(client):
    """Jobs for one account are not visible to another."""
    client.post("/toe/job", json={"account": "A", "battle": {"a": 1}})
    other = client.get("/toe/next?account=B")
    assert other.status_code == 204


def test_toe_job_unknown_id_returns_404(client):
    push = client.post("/toe/job", json={"account": "A", "battle": {"a": 1}})
    job_id = push.json()["id"]
    miss = client.get(f"/toe/job/{job_id}?account=B")
    assert miss.status_code == 404


def test_toe_job_in_flight_reclaim_after_timeout():
    """A job claimed but never finished becomes reclaimable after the timeout.

    Prevents head-of-line blocking when a non-engine frame (or a crashed tab)
    claims a job without submitting a result: the next poll recovers it.
    """
    import time

    store = ToeJobStore(ttl_seconds=300, in_flight_timeout_seconds=100)
    job_id = store.add("A", {"x": 1})
    first = store.claim("A")
    assert first is not None and first["id"] == job_id
    # Still in-flight: immediate reclaim must not return it.
    assert store.claim("A") is None
    # Simulate a stale claim (tab closed mid-calc).
    store._jobs[job_id]["claimed_at"] = time.time() - 200
    second = store.claim("A")
    assert second is not None and second["id"] == job_id


def test_toe_submit_after_done_rejected():
    """A submit on a done job is rejected so the first result is preserved."""
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    assert store.claim("A") is not None
    assert store.submit(job_id, "A", {"win": True}) is True
    assert store.submit(job_id, "A", {"win": False}) is False
    assert store.get(job_id, "A")["result"] == {"win": True}


def test_toe_reclaim_submit_second_submit_rejected():
    """Reclaim -> submit -> a slow first claimant's late submit is rejected."""
    import time

    store = ToeJobStore(ttl_seconds=300, in_flight_timeout_seconds=60)
    job_id = store.add("A", {"x": 1})
    assert store.claim("A") is not None
    # Simulate a stale claim (first tab died mid-calc); second tab reclaims.
    store._jobs[job_id]["claimed_at"] = time.time() - 61
    assert store.claim("A") is not None
    assert store.submit(job_id, "A", {"r": 1}) is True
    # Slow first claimant finally answers: must not clobber.
    assert store.submit(job_id, "A", {"r": 2}) is False
    assert store.get(job_id, "A")["result"] == {"r": 1}


def test_toe_fallback_claim_reclaim_isolation():
    """An in-flight job stays isolated even via the account-less fallback."""
    store = ToeJobStore(ttl_seconds=300, in_flight_timeout_seconds=60)
    job_id = store.add("A", {"x": 1})
    first = store.claim("")
    assert first is not None and first["id"] == job_id
    # Still in-flight: immediate second claim via fallback or account → None.
    assert store.claim("") is None
    assert store.claim("A") is None


def test_toe_job_store_cleanup():
    """Cleanup removes jobs older than the TTL."""
    import time

    store = ToeJobStore(ttl_seconds=0)
    store.add("A", {"x": 1})
    time.sleep(0.01)
    removed = store.cleanup()
    assert removed == 1
    # The fresh job is also gone because TTL=0 plus sleep > 0
    assert store.add("A", {"x": 2})  # post-cleanup insert


def test_toe_submit_mismatch_rejected_without_fallback_claim():
    """Cross-account submit without a fallback claim is rejected."""
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    assert store.claim("A") is not None
    # Foreign account never claimed it → reject.
    assert store.submit(job_id, "B", {"win": True}) is False
    assert store.get(job_id, "A")["status"] == "in_flight"


def test_toe_submit_mismatch_accepted_after_fallback_claim():
    """Fallback-claimed (claimed_by == '') jobs accept any submit account."""
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    claimed = store.claim("")
    assert claimed is not None and claimed["id"] == job_id
    # Userscript couldn't read Game (empty) but submits with its account.
    assert store.submit(job_id, "B", {"win": True}) is True
    assert store.get(job_id, "A")["result"] == {"win": True}


def test_toe_submit_exact_match_accepted():
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    assert store.claim("A") is not None
    assert store.submit(job_id, "A", {"win": True}) is True


def test_toe_submit_unclaimed_mismatch_rejected():
    """Pending job submitted by a foreign account (never claimed) is rejected."""
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    assert store.submit(job_id, "B", {"win": True}) is False


def test_toe_get_and_claim_return_copies():
    """Mutating a returned dict must not tear the store's live job."""
    store = ToeJobStore()
    job_id = store.add("A", {"x": 1})
    fetched = store.get(job_id, "A")
    assert fetched is not None
    fetched["status"] = "MUTATED"
    assert store.get(job_id, "A")["status"] == "pending"
    claimed = store.claim("A")
    assert claimed is not None
    claimed["status"] = "MUTATED"
    assert store._jobs[job_id]["status"] == "in_flight"


def test_toe_submit_mismatch_http_404(client):
    """HTTP layer rejects a foreign submit (no fallback claim)."""
    push = client.post("/toe/job", json={"account": "A", "battle": {"x": 1}})
    job_id = push.json()["id"]
    bad = client.post(f"/toe/job/{job_id}/result", json={"account": "B", "result": {"win": True}})
    assert bad.status_code == 404


def test_toe_live_job_requires_matching_account():
    """Live jobs act on the tab's own game state: no fallback, exact account only."""
    store = ToeJobStore()
    job_id = store.add("A", {"kind": "live", "action": "battle", "rivalId": "7", "titans": [1, 2, 3, 4, 5]})
    assert store.claim("") is None
    assert store.claim("B") is None
    job = store.claim("A")
    assert job is not None and job["kind"] == "live" and job["rivalId"] == "7"
    assert store.submit(job_id, "B", {"ok": True}) is False
    assert store.submit(job_id, "A", {"ok": True, "win": True}) is True
    assert store.get(job_id, "A")["result"]["win"] is True


def test_toe_live_in_flight_timeout_is_longer():
    """A real live battle may take minutes; the reclaim window is extended."""
    import time

    store = ToeJobStore(ttl_seconds=600, in_flight_timeout_seconds=60)
    job_id = store.add("A", {"kind": "live", "action": "reload"})
    assert store.claim("A") is not None
    store._jobs[job_id]["claimed_at"] = time.time() - 70
    assert store.claim("A") is None  # still inside the 300s live window
    store._jobs[job_id]["claimed_at"] = time.time() - 301
    assert store.claim("A") is not None


def test_toe_live_reload_job_is_accepted_and_claimable(client):
    """The tier-transition reload is an allowlisted live action."""
    push = client.post(
        "/toe/job",
        json={"account": "Alice", "kind": "live", "action": "reload"},
    )
    assert push.status_code == 200, push.text
    job_id = push.json()["id"]
    claim = client.get("/toe/next", params={"account": "Alice"})
    assert claim.status_code == 200
    job = claim.json()
    assert job["id"] == job_id
    assert job["kind"] == "live" and job["action"] == "reload"


def test_toe_job_add_ignores_control_fields():
    """A caller cannot set status/result/id/claimed_by through the body."""
    store = ToeJobStore()
    job_id = store.add(
        "Alice",
        {
            "kind": "live",
            "action": "reload",
            "status": "done",
            "result": {"ok": True},
            "id": "forged",
            "claimed_by": "Alice",
            "finished_at": 1,
        },
    )
    job = store.get(job_id, "Alice")
    assert job is not None
    assert job["id"] == job_id != "forged"
    assert job["status"] == "pending"
    assert job["result"] is None
    assert job["claimed_by"] is None
    assert "finished_at" not in job
    # The allowlisted live fields still arrive.
    assert job["action"] == "reload"

    claimed = store.claim("Alice")
    assert claimed is not None and claimed["id"] == job_id


def test_toe_live_http_roundtrip(client):
    push = client.post(
        "/toe/job",
        json={"account": "LIVE", "kind": "live", "action": "battle", "rivalId": "42", "titans": [1, 2, 3, 4, 5]},
    )
    assert push.status_code == 200
    job_id = push.json()["id"]
    claim = client.get("/toe/next", params={"account": "LIVE"})
    assert claim.status_code == 200
    job = claim.json()
    assert job["kind"] == "live" and job["rivalId"] == "42"
    done = client.post(f"/toe/job/{job_id}/result", json={"account": "LIVE", "result": {"ok": True, "win": True}})
    assert done.status_code == 200
    got = client.get(f"/toe/job/{job_id}", params={"account": "LIVE"})
    assert got.json()["result"]["ok"] is True


def test_toe_sim_job_preserves_config_getter(client):
    """An explicit BattleConfigStorage getter survives /toe/job -> /toe/next."""
    push = client.post(
        "/toe/job",
        json={
            "account": "Dave",
            "battle": {"type": "invasion_boss_2623"},
            "configGetter": "get_invasion",
        },
    )
    assert push.status_code == 200
    poll = client.get("/toe/next?account=Dave")
    assert poll.status_code == 200
    assert poll.json()["configGetter"] == "get_invasion"
