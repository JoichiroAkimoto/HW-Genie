"""Tests for the auth server module."""
import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from hw_genie.commands.auth_server import _get_allowed_origins, create_app, AuthServer, run_server, validate_auth_headers
from hw_genie.core.client import PlayerStatus


VALID_HEADERS = {
    "x-auth-application-id": "3",
    "x-auth-network-ident": "web",
    "x-auth-session-id": "abc",
    "x-auth-signature": "sig",
    "x-auth-token": "token",
    "x-auth-user-id": "67890",
    "x-request-id": "100",
}


class TestAuthServerNonce:
    """Test nonce generation and validation."""

    def test_generate_nonce_returns_string(self):
        server = AuthServer()
        nonce = server.generate_nonce()
        assert isinstance(nonce, str)
        assert len(nonce) == 32

    def test_nonce_is_unique(self):
        server = AuthServer()
        nonce1 = server.generate_nonce()
        nonce2 = server.generate_nonce()
        assert nonce1 != nonce2

    def test_validate_nonce_valid(self):
        server = AuthServer()
        server.current_nonce = "abc123"
        assert server.validate_nonce("abc123") is True

    def test_validate_nonce_invalid(self):
        server = AuthServer()
        server.current_nonce = "abc123"
        assert server.validate_nonce("wrong") is False

    def test_validate_nonce_consumed(self):
        server = AuthServer()
        server.current_nonce = "abc123"
        server.validate_nonce("abc123")
        assert server.current_nonce is None  # Nonce consumed


class TestAuthServerEndpoints:
    """Test FastAPI endpoints."""

    @pytest.fixture
    def client(self):
        app = create_app()
        return TestClient(app)

    def test_get_nonce_returns_nonce_and_origins(self, client):
        response = client.get("/nonce")
        assert response.status_code == 200
        data = response.json()
        assert "nonce" in data
        assert "allowed_origins" in data
        assert "https://www.hero-wars.com" in data["allowed_origins"]

    def test_get_health_returns_ok(self, client):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_post_auth_missing_nonce(self, client):
        response = client.post("/auth", json={"headers": {}})
        assert response.status_code == 422  # Validation error

    def test_post_auth_invalid_nonce(self, client):
        response = client.post("/auth", json={
            "nonce": "invalid",
            "headers": VALID_HEADERS
        })
        assert response.status_code == 401

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_success(self, mock_update, client):
        mock_update.return_value = {
            "status": "success",
            "player": PlayerStatus(
                name="TestPlayer",
                level=100,
                gold=1000,
                gems=500,
                energy=120,
                arena_rank=10,
                grand_rank=5,
            ),
        }

        nonce_resp = client.get("/nonce")
        nonce = nonce_resp.json()["nonce"]

        response = client.post("/auth", json={
            "nonce": nonce,
            "headers": VALID_HEADERS
        })

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["player"]["name"] == "TestPlayer"
        # userscript は account を送らないため None が渡され、実名で保存される
        mock_update.assert_called_once_with(VALID_HEADERS, None)

    @patch("hw_genie.commands.auth_server.build_reload_schedule")
    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_success_includes_reload_schedule(
        self, mock_update, mock_build, client
    ):
        player = PlayerStatus(name="TestPlayer", level=100, next_day_ts=1786287600)
        mock_update.return_value = {"status": "success", "player": player}
        schedule = {
            "game_day_reset_at": 1786287600,
            "event_update_at": 1786327200,
            "margin_seconds": 90,
            "server_now": 1786320000,
        }
        mock_build.return_value = schedule

        nonce = client.get("/nonce").json()["nonce"]
        response = client.post("/auth", json={"nonce": nonce, "headers": VALID_HEADERS})

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["reload_schedule"] == schedule
        mock_build.assert_called_once_with(player)

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_success_builds_real_reload_schedule(
        self, mock_update, client
    ):
        next_day = 4102444800  # 2100-01-01, safely in the future
        player = PlayerStatus(name="TestPlayer", level=100, next_day_ts=next_day)
        mock_update.return_value = {"status": "success", "player": player}

        nonce = client.get("/nonce").json()["nonce"]
        response = client.post("/auth", json={"nonce": nonce, "headers": VALID_HEADERS})

        assert response.status_code == 200
        schedule = response.json()["reload_schedule"]
        assert schedule is not None
        assert schedule["game_day_reset_at"] == next_day
        assert isinstance(schedule["event_update_at"], int)
        assert schedule["event_update_at"] > 0

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_api_error(self, mock_update, client, caplog):
        mock_update.return_value = {
            "status": "error",
            "message": "API connection failed"
        }

        nonce_resp = client.get("/nonce")
        nonce = nonce_resp.json()["nonce"]

        with caplog.at_level("WARNING", logger="hw_genie.commands.auth_server"):
            response = client.post("/auth", json={
                "nonce": nonce,
                "headers": VALID_HEADERS
            })

        assert response.status_code == 500
        data = response.json()
        assert data["detail"] == "API connection failed"
        # 500 の理由が常駐ログにも残ること（userscript 側のログにしか出ないと
        # docker compose logs から原因を追えない）
        assert "API connection failed" in caplog.text
        assert VALID_HEADERS["x-auth-user-id"] in caplog.text

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_success_invokes_once_callback(self, mock_update):
        calls: list[bool] = []
        app = create_app(on_auth_success=lambda: calls.append(True))
        client = TestClient(app)
        mock_update.return_value = {
            "status": "success",
            "player": PlayerStatus(
                name="TestPlayer",
                level=100,
                gold=1000,
                gems=500,
                energy=120,
                arena_rank=10,
                grand_rank=5,
            ),
        }
        nonce = client.get("/nonce").json()["nonce"]
        response = client.post(
            "/auth", json={"nonce": nonce, "headers": VALID_HEADERS}
        )
        assert response.status_code == 200
        assert calls == [True]

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_post_auth_failure_does_not_invoke_once_callback(self, mock_update):
        calls: list[bool] = []
        app = create_app(on_auth_success=lambda: calls.append(True))
        client = TestClient(app)
        mock_update.return_value = {"status": "error", "message": "failed"}
        nonce = client.get("/nonce").json()["nonce"]
        response = client.post(
            "/auth", json={"nonce": nonce, "headers": VALID_HEADERS}
        )
        assert response.status_code == 500
        assert calls == []


class TestValidateHeaders:
    """Test header validation."""

    def test_valid_headers_pass(self):
        assert validate_auth_headers(VALID_HEADERS) is True

    def test_missing_required_header_fails(self):
        headers = {"x-auth-token": "test"}
        assert validate_auth_headers(headers) is False

    def test_empty_header_fails(self):
        assert validate_auth_headers({}) is False

    def test_headers_without_player_id_pass(self):
        """x-auth-player-id is optional and should not cause validation failure."""
        headers = {
            "x-auth-application-id": "3",
            "x-auth-network-ident": "web",
            "x-auth-session-id": "abc",
            "x-auth-signature": "sig",
            "x-auth-token": "token",
            "x-auth-user-id": "67890",
        }
        assert validate_auth_headers(headers) is True


class TestAuthServerStartup:
    @patch("uvicorn.run")
    @patch("hw_genie.commands.auth_server.init_db")
    def test_run_server_does_not_enable_reload_from_environment(self, mock_init_db, mock_uvicorn_run, monkeypatch):
        monkeypatch.setenv("HW_GENIE_AUTH_RELOAD", "true")

        run_server()

        args, kwargs = mock_uvicorn_run.call_args
        assert not isinstance(args[0], str)
        assert kwargs.get("reload") is None

    @patch("hw_genie.commands.auth_server.update_session_with_headers")
    def test_run_server_once_stops_after_auth_capture(
        self, mock_update, monkeypatch
    ):
        import uvicorn

        from hw_genie.commands import auth_server

        created_servers: list[object] = []

        class FakeConfig:
            def __init__(self, app, **kwargs):
                self.app = app
                self.kwargs = kwargs

        class FakeServer:
            def __init__(self, config):
                self.config = config
                self.should_exit = False
                created_servers.append(self)

            def run(self):
                return None

        monkeypatch.setattr(uvicorn, "Config", FakeConfig)
        monkeypatch.setattr(uvicorn, "Server", FakeServer)
        monkeypatch.setattr(auth_server, "init_db", lambda: None)
        auth_server.run_server(once=True)
        server = created_servers[0]
        assert isinstance(server, FakeServer)
        mock_update.return_value = {
            "status": "success",
            "player": PlayerStatus(
                name="TestPlayer",
                level=100,
                gold=1000,
                gems=500,
                energy=120,
                arena_rank=10,
                grand_rank=5,
            ),
        }
        client = TestClient(server.config.app)
        nonce = client.get("/nonce").json()["nonce"]
        response = client.post(
            "/auth", json={"nonce": nonce, "headers": VALID_HEADERS}
        )
        assert response.status_code == 200
        assert server.should_exit is True

    def test_run_server_once_exits_after_real_http_auth(
        self, monkeypatch
    ):
        import http.client
        import json
        import threading
        import time

        import uvicorn

        real_server_cls = uvicorn.Server
        servers: list[uvicorn.Server] = []

        class CapturingServer(real_server_cls):
            def __init__(self, config):
                super().__init__(config)
                servers.append(self)

        monkeypatch.setattr(uvicorn, "Server", CapturingServer)
        monkeypatch.setattr("hw_genie.commands.auth_server.init_db", lambda: None)
        with (
            patch("hw_genie.commands.auth_server.update_session_with_headers") as mock_update,
            patch("hw_genie.commands.auth_server.build_reload_schedule", return_value=None),
        ):
            mock_update.return_value = {
                "status": "success",
                "player": PlayerStatus(
                    name="TestPlayer",
                    level=100,
                    gold=1000,
                    gems=500,
                    energy=120,
                    arena_rank=10,
                    grand_rank=5,
                ),
            }
            thread = threading.Thread(
                target=run_server,
                kwargs={"host": "127.0.0.1", "port": 0, "once": True},
                daemon=True,
            )
            thread.start()

            def request(method: str, path: str, payload: dict | None = None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    body = None if payload is None else json.dumps(payload)
                    headers = (
                        {} if body is None else {"Content-Type": "application/json"}
                    )
                    conn.request(method, path, body=body, headers=headers)
                    response = conn.getresponse()
                    data = response.read()
                    return response.status, json.loads(data)
                finally:
                    conn.close()

            port: int | None = None
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if port is None and servers:
                        asyncio_servers = getattr(servers[0], "servers", [])
                        if asyncio_servers:
                            sockets = getattr(asyncio_servers[0], "sockets", [])
                            if sockets:
                                port = sockets[0].getsockname()[1]
                    if port is not None:
                        try:
                            status, data = request("GET", "/nonce")
                            if status == 200:
                                nonce = data["nonce"]
                                break
                        except OSError:
                            pass
                    time.sleep(0.05)
                else:
                    raise AssertionError(
                        "auth server did not serve /nonce before the deadline"
                    )
                status, data = request(
                    "POST",
                    "/auth",
                    {"nonce": nonce, "headers": VALID_HEADERS},
                )
                assert status == 200
                assert data["status"] == "success"
                thread.join(timeout=5)
                assert not thread.is_alive(), "--once server did not exit after auth"
            finally:
                if servers:
                    servers[0].should_exit = True
                thread.join(timeout=5)


class TestAllowedOriginsResolution:
    def test_get_allowed_origins_reflects_runtime_env(self, monkeypatch):
        monkeypatch.setattr("hw_genie.core.database._env_loaded", True)
        monkeypatch.setenv("HW_GENIE_AUTH_ALLOWED_ORIGINS", "https://example.com")
        assert _get_allowed_origins() == ["https://example.com"]

    def test_create_app_uses_runtime_allowed_origins(self, monkeypatch):
        monkeypatch.setattr("hw_genie.core.database._env_loaded", True)
        monkeypatch.setenv("HW_GENIE_AUTH_ALLOWED_ORIGINS", "https://example.com")
        app = create_app()
        cors = next(m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware")
        assert cors.kwargs["allow_origins"] == ["https://example.com"]


class TestManagementUi:
    """管理画面（読み取り専用・ループバック限定）のテスト。"""

    @pytest.fixture
    def client(self):
        return TestClient(
            create_app(),
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )

    def test_ui_page_served(self, client):
        response = client.get("/ui")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "HW-Genie 管理画面" in response.text
        assert "innerHTML" not in response.text

    def test_ui_accounts_omit_headers(self, client):
        from hw_genie.core.session_manager import SessionManager

        SessionManager.save(
            "Alice",
            {
                "headers": {"x-auth-token": "secret-token-value"},
                "player": {
                    "id": "a1", "name": "Alice", "level": 130,
                    "energy": 39, "arena_rank": 2, "grand_rank": 5,
                },
            },
        )
        response = client.get("/api/ui/accounts")
        assert response.status_code == 200
        assert "secret-token-value" not in response.text
        assert "x-auth-token" not in response.text
        accounts = response.json()
        assert accounts == [
            {
                "name": "Alice",
                "player": {
                    "name": "Alice", "level": 130,
                    "energy": 39, "arena_rank": 2, "grand_rank": 5,
                },
            }
        ]

    def test_ui_run_logs_and_detail(self, client):
        from datetime import datetime, timezone

        from hw_genie.core.run_log import record_run_log

        now = datetime.now(timezone.utc)
        run_id = record_run_log(
            started_at=now,
            finished_at=now,
            mode="daily",
            status="success",
            exit_code=0,
            accounts=[{"account": "Alice", "ok": True}],
            error_summary=None,
            log_text="hello log",
        )
        assert run_id is not None

        listing = client.get("/api/ui/run-logs")
        assert listing.status_code == 200
        rows = [r for r in listing.json() if r["id"] == run_id]
        assert len(rows) == 1
        assert rows[0]["mode"] == "daily"
        assert rows[0]["ok"] == 1 and rows[0]["total"] == 1
        assert "log_text" not in rows[0]

        detail = client.get(f"/api/ui/run-logs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["log_text"] == "hello log"

        missing = client.get("/api/ui/run-logs/424242")
        assert missing.status_code == 404

    def test_ui_rejects_non_loopback_client(self):
        app = create_app()
        remote = TestClient(app, client=("8.8.8.8", 50000))
        assert remote.get("/api/ui/accounts").status_code == 403
        assert remote.get("/ui").status_code == 403
        assert remote.get("/api/ui/run-logs").status_code == 403
        assert remote.get("/api/ui/run-logs/1").status_code == 403

    def test_ui_rejects_non_loopback_host_header(self, client):
        response = client.get("/api/ui/accounts", headers={"Host": "evil.example.com"})
        assert response.status_code == 403

    def test_ui_api_responses_have_no_cors_origin_header(self, client):
        response = client.get(
            "/api/ui/accounts", headers={"Origin": "https://www.hero-wars.com"}
        )
        assert response.status_code == 200
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers
        assert response.headers.get("cache-control") == "no-store"
        assert response.headers.get("x-content-type-options") == "nosniff"

        page = client.get("/ui", headers={"Origin": "https://www.hero-wars.com"})
        assert page.status_code == 200
        assert "access-control-allow-origin" not in page.headers
        assert "access-control-allow-credentials" not in page.headers
        assert page.headers.get("cache-control") == "no-store"

    def test_ui_run_logs_limit_validation(self, client):
        assert client.get("/api/ui/run-logs?limit=0").status_code == 422
        assert client.get("/api/ui/run-logs?limit=-1").status_code == 422
        assert client.get("/api/ui/run-logs?limit=201").status_code == 422

    def test_ui_run_log_detail_masks_tokens(self, client):
        from datetime import datetime, timezone

        from hw_genie.core.run_log import record_run_log

        now = datetime.now(timezone.utc)
        run_id = record_run_log(
            started_at=now,
            finished_at=now,
            mode="daily",
            status="failed",
            exit_code=1,
            accounts=[{"account": "Alice", "ok": False, "error": "auth_token=SECRET123"}],
            error_summary="failed auth_token=SECRET123",
            log_text="connect auth_token=SECRET123 done",
        )
        assert run_id is not None
        detail = client.get(f"/api/ui/run-logs/{run_id}")
        assert detail.status_code == 200
        assert "SECRET123" not in detail.text
        assert "auth_token=***" in detail.text


class TestAutoBuyTargets:
    """自動購入対象の設定保存・取得APIのテスト。"""

    @pytest.fixture
    def client(self):
        return TestClient(
            create_app(),
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )

    def _register_alice(self):
        from hw_genie.core.session_manager import SessionManager

        SessionManager.save(
            "Alice",
            {
                "headers": {"x-auth-token": "t"},
                "player": {"id": "a1", "name": "Alice"},
            },
        )

    def test_get_defaults_to_empty_targets(self, client):
        self._register_alice()
        response = client.get("/auto-buy/targets", params={"account": "Alice"})
        assert response.status_code == 200
        assert response.json() == {"account": "Alice", "targets": []}

    def test_put_then_get_roundtrip_with_dedupe_and_strip(self, client):
        self._register_alice()
        payload = {
            "account": "alice",
            "targets": [
                {"shop_id": " soul ", "item_id": " 100 "},
                {"shop_id": "soul", "item_id": "100"},
                {"shop_id": "town", "item_id": "200"},
            ],
        }
        put = client.put("/auto-buy/targets", json=payload)
        assert put.status_code == 200
        expected = [
            {"shop_id": "soul", "item_id": "100"},
            {"shop_id": "town", "item_id": "200"},
        ]
        assert put.json() == {"account": "Alice", "targets": expected}

        got = client.get("/auto-buy/targets", params={"account": "Alice"})
        assert got.json() == {"account": "Alice", "targets": expected}

    def test_unknown_account_is_404(self, client):
        self._register_alice()
        assert client.get("/auto-buy/targets", params={"account": "Ghost"}).status_code == 404
        response = client.put(
            "/auto-buy/targets", json={"account": "Ghost", "targets": []}
        )
        assert response.status_code == 404

    def test_missing_account_is_422(self, client):
        assert client.get("/auto-buy/targets").status_code == 422
        response = client.put("/auto-buy/targets", json={"targets": []})
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "targets",
        [
            "not-a-list",
            ["not-an-object"],
            [{"shop_id": "soul"}],
            [{"shop_id": " ", "item_id": "100"}],
            [{"shop_id": "soul", "item_id": 100}],
        ],
    )
    def test_put_invalid_targets_is_422(self, client, targets):
        self._register_alice()
        response = client.put(
            "/auto-buy/targets", json={"account": "Alice", "targets": targets}
        )
        assert response.status_code == 422

    def test_put_too_many_targets_is_422(self, client):
        self._register_alice()
        targets = [{"shop_id": "soul", "item_id": str(i)} for i in range(201)]
        response = client.put(
            "/auto-buy/targets", json={"account": "Alice", "targets": targets}
        )
        assert response.status_code == 422

    def test_put_many_duplicates_under_cap_after_dedupe(self, client):
        self._register_alice()
        targets = [{"shop_id": "soul", "item_id": "100"}] * 201
        response = client.put(
            "/auto-buy/targets", json={"account": "Alice", "targets": targets}
        )
        assert response.status_code == 200
        assert response.json()["targets"] == [{"shop_id": "soul", "item_id": "100"}]

    def test_put_overlong_shop_id_is_422(self, client):
        self._register_alice()
        response = client.put(
            "/auto-buy/targets",
            json={
                "account": "Alice",
                "targets": [{"shop_id": "x" * 257, "item_id": "100"}],
            },
        )
        assert response.status_code == 422

    def test_put_replaces_previous_targets(self, client):
        self._register_alice()
        client.put(
            "/auto-buy/targets",
            json={
                "account": "Alice",
                "targets": [{"shop_id": "soul", "item_id": "100"}],
            },
        )
        response = client.put(
            "/auto-buy/targets",
            json={
                "account": "Alice",
                "targets": [{"shop_id": "town", "item_id": "200"}],
            },
        )
        assert response.json()["targets"] == [{"shop_id": "town", "item_id": "200"}]

    def test_put_missing_targets_field_is_422(self, client):
        self._register_alice()
        response = client.put("/auto-buy/targets", json={"account": "Alice"})
        assert response.status_code == 422

    def test_unknown_account_wins_over_invalid_targets(self, client):
        self._register_alice()
        response = client.put(
            "/auto-buy/targets", json={"account": "Ghost", "targets": "bad"}
        )
        assert response.status_code == 404

    def test_corrupt_stored_targets_get_422_and_put_recovers(self, client):
        from hw_genie.core.session_manager import SessionManager

        self._register_alice()
        SessionManager.save(
            "Alice",
            {
                "headers": {"x-auth-token": "t"},
                "player": {"id": "a1", "name": "Alice"},
                "auto_buy_targets": [{"shop_id": "soul", "item_id": 100}],
            },
        )
        assert client.get(
            "/auto-buy/targets", params={"account": "Alice"}
        ).status_code == 500

        put = client.put(
            "/auto-buy/targets",
            json={
                "account": "Alice",
                "targets": [{"shop_id": "soul", "item_id": "100"}],
            },
        )
        assert put.status_code == 200
        got = client.get("/auto-buy/targets", params={"account": "Alice"})
        assert got.json()["targets"] == [{"shop_id": "soul", "item_id": "100"}]


class TestWebGifts:
    """Web Gift link API (/gifts/latest, /gifts/result, /gifts/observe)."""

    @pytest.fixture
    def client(self):
        return TestClient(
            create_app(),
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )

    def _register(self, alias="Alice", player_id="a1"):
        from hw_genie.core.session_manager import SessionManager

        SessionManager.save(
            alias,
            {
                "headers": {"x-auth-token": "t"},
                "player": {"id": player_id, "name": alias},
            },
        )

    def _add_gift(self, gift_id="G1", platform="web", hours=24, reward=None):
        from datetime import datetime, timedelta, timezone

        from hw_genie.core.web_gifts import GiftRecord, upsert_catalog

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        upsert_catalog(
            [
                GiftRecord(
                    platform=platform,
                    gift_id=gift_id,
                    url=f"https://www.hero-wars.com/?nx_source=group_posting&gift_id={gift_id}",
                    source="community",
                    primary_source="community",
                    created_at=now,
                    expires_at=now + timedelta(hours=hours),
                    reward=reward or [{"code": "starmoney", "name": "Emeralds", "amount": 100}],
                    seen_at=now,
                )
            ],
            now=now,
        )

    def test_latest_returns_only_valid_web_gifts_with_display_fields(self, client):
        self._register()
        self._add_gift("G1")
        self._add_gift("FB1", platform="facebook")
        self._add_gift("OLD", hours=-1)
        response = client.get("/gifts/latest", params={"account": "alice"})
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["account"] == "Alice"
        ids = [g["gift_id"] for g in data["gifts"]]
        assert ids == ["G1"]
        gift = data["gifts"][0]
        assert gift["is_valid"] is True
        assert gift["remaining_seconds"] > 0
        assert gift["expires_at"].endswith("Z")
        assert gift["reward"] == [{"code": "starmoney", "name": "Emeralds", "amount": 100}]

    def test_latest_unknown_or_missing_account(self, client):
        self._register()
        assert client.get("/gifts/latest", params={"account": "Ghost"}).status_code == 404

    def test_latest_ambiguous_player_name_returns_409(self, client):
        from hw_genie.core.session_manager import SessionManager

        SessionManager.save(
            "Alice",
            {"headers": {"x-auth-token": "t"}, "player": {"id": "a1", "name": "Shared"}},
        )
        SessionManager.save(
            "Bob",
            {"headers": {"x-auth-token": "t"}, "player": {"id": "b2", "name": "Shared"}},
        )
        response = client.get("/gifts/latest", params={"account": "Shared"})
        assert response.status_code == 409
        assert client.get("/gifts/latest").status_code == 422

    def test_result_records_claim_and_excludes_from_latest(self, client):
        self._register()
        self._add_gift("G1")
        response = client.post(
            "/gifts/result",
            json={"account": "Alice", "gift_id": "G1", "status": "claimed"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["claim"]["status"] == "claimed"
        latest = client.get("/gifts/latest", params={"account": "Alice"}).json()
        assert latest["gifts"] == []

    def test_result_validates_status_and_unknown_gift(self, client):
        self._register()
        self._add_gift("G1")
        bad = client.post(
            "/gifts/result",
            json={"account": "Alice", "gift_id": "G1", "status": "bogus"},
        )
        assert bad.status_code == 400
        assert "expired" not in bad.json()["detail"]
        unknown = client.post(
            "/gifts/result",
            json={"account": "Alice", "gift_id": "NOPE", "status": "claimed"},
        )
        assert unknown.status_code == 200
        assert unknown.json()["claim"]["status"] == "claimed"
        ghost = client.post(
            "/gifts/result",
            json={"account": "Ghost", "gift_id": "G1", "status": "claimed"},
        )
        assert ghost.status_code == 404

    def test_result_accepts_unknown_gift_id_and_keeps_claim_history(self, client):
        self._register()
        for gift_id, status in (("GONE1", "claimed"), ("GONE2", "already")):
            response = client.post(
                "/gifts/result",
                json={"account": "Alice", "gift_id": gift_id, "status": status},
            )
            assert response.status_code == 200
            assert response.json()["claim"]["status"] == status
        from hw_genie.core.database import WebGiftClaim, get_session_local

        with get_session_local()() as db:
            claims = db.query(WebGiftClaim).order_by(WebGiftClaim.gift_id).all()
            assert [(c.gift_id, c.status) for c in claims] == [
                ("GONE1", "claimed"),
                ("GONE2", "already"),
            ]

    def test_result_lookup_race_returns_404(self, client, monkeypatch):
        import hw_genie.commands.auth_server as auth_server

        self._register()

        def boom(**kwargs):
            raise LookupError("gone")

        monkeypatch.setattr(auth_server, "record_claim", boom)
        response = client.post(
            "/gifts/result",
            json={"account": "Alice", "gift_id": "G1", "status": "claimed"},
        )
        assert response.status_code == 404

    def test_result_truncates_long_error_to_500_chars(self, client):
        self._register()
        response = client.post(
            "/gifts/result",
            json={
                "account": "Alice",
                "gift_id": "G1",
                "status": "error",
                "error": "x" * 600,
            },
        )
        assert response.status_code == 200
        assert len(response.json()["claim"]["error"]) == 500

    def test_result_error_retries_up_to_three_then_hides(self, client):
        self._register()
        self._add_gift("G1")
        for _ in range(3):
            response = client.post(
                "/gifts/result",
                json={
                    "account": "Alice",
                    "gift_id": "G1",
                    "status": "error",
                    "error": "timeout",
                },
            )
            assert response.status_code == 200
        latest = client.get("/gifts/latest", params={"account": "Alice"}).json()
        assert latest["gifts"] == []

    def test_result_rejects_expired_and_keeps_gift_row(self, client):
        self._register()
        self._add_gift("G1")
        response = client.post(
            "/gifts/result",
            json={"account": "Alice", "gift_id": "G1", "status": "expired"},
        )
        assert response.status_code == 400
        assert "expired is not accepted" in response.json()["detail"]
        from hw_genie.core.database import WebGift, get_session_local

        with get_session_local()() as db:
            assert db.query(WebGift).count() == 1

    def test_observe_registers_only_allowed_hosts_and_validates_account(self, client):
        self._register()
        ok = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS1",
                "source": "userscript",
            },
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["gift"]["gift_id"] == "OBS1"
        latest = client.get("/gifts/latest", params={"account": "Alice"}).json()
        assert [g["gift_id"] for g in latest["gifts"]] == ["OBS1"]

        bad_host = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS2",
                "url": "https://evil.example.com/?gift_id=OBS2",
            },
        )
        assert bad_host.status_code == 400
        ghost = client.post(
            "/gifts/observe",
            json={
                "account": "Ghost",
                "gift_id": "OBS3",
                "url": "https://www.facebook.com/?gift_id=OBS3",
                "platform": "facebook",
            },
        )
        assert ghost.status_code == 404

    def test_observe_rejects_unknown_gift_without_nx_source_but_updates_existing(self, client):
        self._register()
        rejected = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "G1",
                "url": "https://www.hero-wars.com/?gift_id=G1",
                "source": "url",
            },
        )
        assert rejected.status_code == 400
        assert "nx_source" in rejected.json()["detail"]
        from hw_genie.core.database import WebGift, get_session_local

        with get_session_local()() as db:
            assert db.get(WebGift, ("web", "G1")) is None

        self._add_gift("G1")
        updated = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "G1",
                "url": "https://www.hero-wars.com/?gift_id=G1",
                "source": "url",
            },
        )
        assert updated.status_code == 200, updated.text

    @pytest.mark.parametrize(
        "method,path,payload",
        [
            ("get", "/gifts/latest?account=Alice", None),
            (
                "post",
                "/gifts/result",
                {"account": "Alice", "gift_id": "G1", "status": "claimed"},
            ),
            (
                "post",
                "/gifts/observe",
                {
                    "account": "Alice",
                    "gift_id": "G1",
                    "url": "https://www.hero-wars.com/?gift_id=G1",
                },
            ),
        ],
    )
    def test_gifts_reject_non_local_host_header(self, client, method, path, payload):
        self._register()
        kwargs = {"headers": {"Host": "evil.example.com"}}
        if payload is not None:
            kwargs["json"] = payload
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 403

    def test_gifts_cors_restricted_to_allowed_origins(self, client):
        self._register()
        allowed = client.get(
            "/gifts/latest",
            params={"account": "Alice"},
            headers={"Origin": "https://www.hero-wars.com"},
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("access-control-allow-origin") == "https://www.hero-wars.com"
        denied = client.get(
            "/gifts/latest",
            params={"account": "Alice"},
            headers={"Origin": "https://evil.example.com"},
        )
        assert denied.status_code == 200
        assert "access-control-allow-origin" not in denied.headers

    @pytest.mark.parametrize(
        "payload",
        [
            {"account": "Alice", "gift_id": "G1", "status": "claimed", "platform": "switch"},
            {"account": "Alice", "status": "claimed"},
            {"account": "Alice", "gift_id": "x" * 129, "status": "claimed"},
            {"account": "Alice", "gift_id": "G1", "status": "claimed", "error": 123},
        ],
    )
    def test_result_validates_platform_gift_id_and_error_types(self, client, payload):
        self._register()
        self._add_gift("G1")
        response = client.post("/gifts/result", json=payload)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "platform": "switch",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
            },
            {
                "account": "Alice",
                "gift_id": "x" * 129,
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
            },
            {
                "account": "Alice",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
            },
        ],
    )
    def test_observe_validates_platform_url_and_gift_id(self, client, payload):
        self._register()
        response = client.post("/gifts/observe", json=payload)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "javascript:alert(1)?gift_id=OBS1",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "http://www.hero-wars.com/?gift_id=OBS1",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.facebook.com/?gift_id=OBS1",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "platform": "facebook",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1&pad=" + "a" * 1100,
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OTHER",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?nx_source=group_posting",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://user:pass@www.hero-wars.com/?gift_id=OBS1",
                "platform": "web",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com:8443/?gift_id=OBS1",
                "platform": "web",
            },
        ],
    )
    def test_observe_rejects_bad_scheme_host_platform_and_long_url(self, client, payload):
        self._register()
        response = client.post("/gifts/observe", json=payload)
        assert response.status_code == 400

    def test_observe_accepts_matching_facebook_url(self, client):
        self._register()
        response = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "FB1",
                "url": "https://www.facebook.com/?nx_source=group_posting&gift_id=FB1",
                "platform": "facebook",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["gift"]["platform"] == "facebook"
        from hw_genie.core.database import WebGift, get_session_local

        with get_session_local()() as db:
            row = db.get(WebGift, ("facebook", "FB1"))
            assert row is not None
            assert row.url == "https://www.facebook.com/?nx_source=group_posting&gift_id=FB1"

    def test_observe_facebook_payload_requires_nx_source_for_unknown_gift(self, client):
        import json as _json
        import urllib.parse

        self._register()

        def fb_url(payload):
            encoded = urllib.parse.quote(
                _json.dumps(payload, separators=(",", ":")), safe=""
            )
            return (
                "https://www.facebook.com/gaming/play/1701433570146040/"
                f"?context_type=SOLO&source=fb_gg_url&payload={encoded}"
            )

        rejected = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "FB_NO_NX",
                "platform": "facebook",
                "url": fb_url({"gift_id": "FB_NO_NX"}),
                "source": "userscript",
            },
        )
        assert rejected.status_code == 400
        assert "nx_source" in rejected.json()["detail"]
        from hw_genie.core.database import WebGift, get_session_local

        with get_session_local()() as db:
            assert db.get(WebGift, ("facebook", "FB_NO_NX")) is None

        accepted = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "FB_WITH_NX",
                "platform": "facebook",
                "url": fb_url(
                    {"nx_source": "group_posting", "gift_id": "FB_WITH_NX"}
                ),
                "source": "userscript",
            },
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["gift"]["gift_id"] == "FB_WITH_NX"

    def test_gifts_ambiguous_case_alias_is_409(self, client):
        self._register("Carol", "c1")
        self._register("carol", "c2")
        response = client.get("/gifts/latest", params={"account": "CAROL"})
        assert response.status_code == 409
        exact = client.get("/gifts/latest", params={"account": "Carol"})
        assert exact.status_code == 200

    def test_observe_accepts_generated_facebook_payload_url(self, client):
        import json as _json
        from datetime import datetime

        from hw_genie.core.web_gifts import parse_solfors_html

        self._register()
        payload = _json.dumps(
            {
                "gifts": [
                    {
                        "id": "1",
                        "created": "2026-12-31T08:00:00Z",
                        "text": "fb",
                        "code": "FB1",
                        "type": "facebook",
                        "status": "normal",
                        "reward": [],
                    }
                ]
            },
            separators=(",", ":"),
        )
        escaped = payload.replace("\\", "\\\\").replace('"', '\\"')
        html = f'<script>self.__next_f.push([1,"{escaped}"])</script>'
        fb_url = parse_solfors_html(
            html, now=datetime(2026, 12, 31, 8, 0)
        )[0].url
        response = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "FB1",
                "platform": "facebook",
                "url": fb_url,
                "source": "userscript",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["gift"]["platform"] == "facebook"
        assert response.json()["gift"]["url"] == fb_url

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "account": "Alice",
                "gift_id": "bad|id",
                "url": "https://www.hero-wars.com/?gift_id=bad%7Cid",
            },
            {
                "account": "Alice",
                "gift_id": "bad\nid",
                "url": "https://www.hero-wars.com/?gift_id=bad%0Aid",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "source": 123,
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "source": "bad|src",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "source": "a" * 65,
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "source": "bad\nsrc",
            },
            {
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "source": "community",
            },
        ],
    )
    def test_observe_rejects_invalid_gift_id_and_source(self, client, payload):
        self._register()
        response = client.post("/gifts/observe", json=payload)
        assert response.status_code == 400

    def test_result_checks_gift_on_read_replica_after_observe(
        self, client, isolated_web_gift_replica
    ):
        replica = isolated_web_gift_replica
        self._register()
        # Seed the read replica with the registered account only; gifts remain
        # absent until the observe write refreshes the read side.
        replica.sync_read_from_write()
        replica.events.clear()

        observe = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS_RYW",
                "url": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS_RYW",
                "source": "userscript",
            },
        )
        assert observe.status_code == 200, observe.text
        latest = client.get("/gifts/latest", params={"account": "Alice"})
        assert latest.status_code == 200, latest.text
        assert [g["gift_id"] for g in latest.json()["gifts"]] == ["OBS_RYW"]
        result = client.post(
            "/gifts/result",
            json={
                "account": "Alice",
                "gift_id": "OBS_RYW",
                "status": "claimed",
            },
        )
        assert result.status_code == 200, result.text
        assert replica.read_pull_count() >= 1
        replica.assert_write_engine_never_pulled()

    @pytest.mark.parametrize("platform", [0, False, [], {}])
    def test_observe_and_result_reject_non_string_falsey_platform(self, client, platform):
        self._register()
        observe = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "platform": platform,
            },
        )
        assert observe.status_code == 400
        result = client.post(
            "/gifts/result",
            json={
                "account": "Alice",
                "gift_id": "OBS1",
                "platform": platform,
                "status": "claimed",
            },
        )
        assert result.status_code == 400

    def test_duplicate_claimed_result_is_idempotent_and_keeps_zero_attempts(self, client):
        self._register()
        self._add_gift("G1")
        for _ in range(2):
            response = client.post(
                "/gifts/result",
                json={
                    "account": "Alice",
                    "gift_id": "G1",
                    "status": "claimed",
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["claim"]["attempts"] == 0
        from hw_genie.core.database import WebGiftClaim, get_session_local

        with get_session_local()() as db:
            claims = db.query(WebGiftClaim).all()
            assert len(claims) == 1
            assert claims[0].status == "claimed"
            assert claims[0].attempts == 0

    @pytest.mark.parametrize("platform", ["", "   "])
    def test_observe_and_result_reject_blank_platform(self, client, platform):
        self._register()
        observe = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS1",
                "url": "https://www.hero-wars.com/?gift_id=OBS1",
                "platform": platform,
            },
        )
        assert observe.status_code == 400
        result = client.post(
            "/gifts/result",
            json={
                "account": "Alice",
                "gift_id": "OBS1",
                "platform": platform,
                "status": "claimed",
            },
        )
        assert result.status_code == 400

    def test_observe_accepts_explicit_none_platform(self, client):
        self._register()
        response = client.post(
            "/gifts/observe",
            json={
                "account": "Alice",
                "gift_id": "OBS_NONE",
                "url": "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OBS_NONE",
                "platform": None,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["gift"]["platform"] == "web"

    def test_resolve_registered_account_falls_back_to_player_id_and_name(self, client):
        from hw_genie.core.session_manager import SessionManager

        self._register("Alice", "12345")
        SessionManager.save(
            "Bob",
            {
                "headers": {"x-auth-token": "t"},
                "player": {"id": "b1", "name": "BobPlayer"},
            },
        )
        by_id = client.get("/gifts/latest", params={"account": "12345"})
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()["account"] == "Alice"
        by_name = client.get("/gifts/latest", params={"account": "BobPlayer"})
        assert by_name.status_code == 200, by_name.text
        assert by_name.json()["account"] == "Bob"

    def test_auto_buy_targets_resolve_alias_only_not_player_ref(self, client):
        self._register("Alice", "12345")
        get_missing = client.get("/auto-buy/targets", params={"account": "12345"})
        assert get_missing.status_code == 404
        put_missing = client.put(
            "/auto-buy/targets",
            json={
                "account": "12345",
                "targets": [{"shop_id": "soul", "item_id": "100"}],
            },
        )
        assert put_missing.status_code == 404
        ok = client.get("/auto-buy/targets", params={"account": "Alice"})
        assert ok.status_code == 200
