"""Cloud mode, CloudGuard fail-closed boundary, and /api/health cache isolation."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switch_tracker import paths, settings
from switch_tracker.core import db
from switch_tracker.events.writer import EventWriter
from switch_tracker.web import deps
from switch_tracker.web.app import create_app
from switch_tracker.web.cache import CACHE_CONTROL, PRIVATE_CACHE_CONTROL
from switch_tracker.web.guard import PUBLIC_GET, _is_public
from switch_tracker.web.runs import PidLock, RunLauncher

CLOUD_HOST = "prices.example.org"
CLOUD_ORIGIN = f"https://{CLOUD_HOST}"
ADMIN_TOKEN = "0123456789abcdefghijklmnopqrstuvwxyzABCD"


def _fill_path_params(path: str) -> str:
    replacements = {
        "{store_id}": "amazon_in",
        "{run_id}": "1",
    }
    for token, value in replacements.items():
        path = path.replace(token, value)
    return re.sub(r"\{[^}]+\}", "1", path)


@pytest.fixture
def cloud_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_MODE", "cloud")
    monkeypatch.setenv("TRACKER_PUBLIC_HOST", CLOUD_HOST)
    monkeypatch.setenv("TRACKER_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def spawned() -> list[list[str]]:
    return []


@pytest.fixture
def cloud_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cloud_env: None,
    spawned: list[list[str]],
) -> Iterator[tuple[TestClient, sqlite3.Connection]]:
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    deps.reset()

    conn = db.connect(tmp_path / "tracker.db")
    db.ensure_schema(conn)
    # Seed a finished run + store health row with detail for /api/health and SSE tests.
    conn.execute(
        "INSERT INTO run (id, started_at, finished_at) "
        "VALUES (1, '2026-01-01T00:00:00Z', '2026-01-01T00:05:00Z')"
    )
    conn.execute(
        "INSERT INTO store VALUES ('amazon_in', 'Amazon India', 'https://amazon.in', 'BROWSER', 'INR', 1, 1)"
    )
    conn.execute(
        "INSERT INTO run_store (run_id, store_id, status, listings_found, duration_ms, detail) "
        "VALUES (1, 'amazon_in', 'failed', 0, 1234, 'internal stack trace detail')"
    )
    EventWriter(conn, 1).run_finished("done")

    def fake_spawn(command: list[str]) -> int:
        spawned.append(command)
        return os.getpid()

    launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=fake_spawn)

    app = create_app(4173)
    app.dependency_overrides[deps.get_conn] = lambda: conn
    app.dependency_overrides[deps.get_launcher] = lambda: launcher

    with TestClient(app, base_url=CLOUD_ORIGIN) as test_client:
        yield test_client, conn

    conn.close()
    deps.reset()
    paths.data_dir.cache_clear()


@pytest.fixture
def client(cloud_app: tuple[TestClient, sqlite3.Connection]) -> TestClient:
    return cloud_app[0]


class TestPublicEndpoints:
    @pytest.mark.parametrize(
        "path",
        sorted("/api/history?id=1" if p == "/api/history" else p for p in PUBLIC_GET),
    )
    def test_each_public_get_returns_200_anonymously(self, client: TestClient, path: str) -> None:
        resp = client.get(path)
        assert resp.status_code == 200

    def test_game_history_returns_200_anonymously(self, client: TestClient) -> None:
        resp = client.get("/api/game-history?game=zelda&platform=SWITCH")
        assert resp.status_code == 200


class TestOpenApiFailClosedBoundary:
    def test_every_non_public_route_requires_admin(self, client: TestClient) -> None:
        schema = client.app.openapi()  # type: ignore[union-attr]
        cloud_disabled = {"/actions/inspect/{store_id}", "/actions/probe"}

        for raw_path, ops in schema["paths"].items():
            if raw_path in PUBLIC_GET:
                continue
            url = _fill_path_params(raw_path)
            for method in ops:
                verb = method.upper()
                if verb == "GET":
                    anon = client.get(url)
                    assert anon.status_code == 404, f"GET {raw_path} leaked anonymously"
                else:
                    anon = client.request(verb, url, headers={"Origin": CLOUD_ORIGIN})
                    assert anon.status_code == 404, f"{verb} {raw_path} allowed anonymously"

                if raw_path in cloud_disabled:
                    continue

                admin_headers = {"X-Tracker-Admin": ADMIN_TOKEN, "Origin": CLOUD_ORIGIN}
                admin_resp = client.request(verb, url, headers=admin_headers)
                assert admin_resp.status_code not in (403, 404), (
                    f"{verb} {raw_path} unexpectedly rejected admin with {admin_resp.status_code}"
                )

    def test_covers_action_blocked_anonymously_and_allowed_for_admin(
        self, client: TestClient, spawned: list[list[str]]
    ) -> None:
        anon = client.post("/actions/covers", headers={"Origin": CLOUD_ORIGIN})
        assert anon.status_code == 404
        assert spawned == []

        admin = client.post(
            "/actions/covers",
            headers={"X-Tracker-Admin": ADMIN_TOKEN, "Origin": CLOUD_ORIGIN},
        )
        assert admin.status_code == 200
        assert len(spawned) == 1 and "covers" in spawned[0]


class TestAdminTokenAndHeaders:
    @pytest.mark.parametrize(
        "token",
        [
            "wrong-token-entirely",
            ADMIN_TOKEN[:-1] + ("X" if ADMIN_TOKEN[-1] != "X" else "Y"),
            "",
        ],
    )
    def test_bad_or_empty_token_gets_404(self, client: TestClient, token: str) -> None:
        resp = client.get("/api/watchlist", headers={"X-Tracker-Admin": token})
        assert resp.status_code == 404

    def test_non_ascii_token_returns_404_not_500(self, client: TestClient) -> None:
        resp = client.get("/api/watchlist", headers=[(b"x-tracker-admin", "é…".encode())])
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "origin",
        [
            "https://evil.example",
            None,
            f"http://{CLOUD_HOST}",
        ],
    )
    def test_write_with_bad_or_missing_origin_gets_403(self, client: TestClient, origin: str | None) -> None:
        headers = {"X-Tracker-Admin": ADMIN_TOKEN}
        if origin is not None:
            headers["Origin"] = origin
        resp = client.post("/actions/fx", headers=headers)
        assert resp.status_code == 403

    def test_evil_host_header_gets_403(self, client: TestClient) -> None:
        resp = client.get("/api/summary", headers={"Host": "evil.example"})
        assert resp.status_code == 403

    def test_static_path_traversal_does_not_leak_watchlist(self, client: TestClient) -> None:
        assert _is_public("GET", "/static/../api/watchlist") is False
        resp = client.get("/static/../api/watchlist")
        assert resp.status_code == 404


class TestHealthDetailAndCacheIsolation:
    def test_anonymous_health_strips_detail_and_admin_keeps_it(self, client: TestClient) -> None:
        anon = client.get("/api/health")
        assert anon.status_code == 200
        assert anon.headers.get("cache-control") == CACHE_CONTROL
        anon_stores = anon.json()["stores"]
        assert len(anon_stores) == 1
        assert "detail" not in anon_stores[0]

        admin = client.get("/api/health", headers={"X-Tracker-Admin": ADMIN_TOKEN})
        assert admin.status_code == 200
        assert admin.headers.get("cache-control") == PRIVATE_CACHE_CONTROL
        admin_stores = admin.json()["stores"]
        assert len(admin_stores) == 1
        assert admin_stores[0]["detail"] == "internal stack trace detail"

    def test_admin_first_health_never_poisons_public_cache(self, client: TestClient) -> None:
        """Admin primes /api/health first; subsequent anonymous request must NOT see detail."""
        admin = client.get("/api/health", headers={"X-Tracker-Admin": ADMIN_TOKEN})
        assert admin.status_code == 200
        assert admin.headers.get("cache-control") == PRIVATE_CACHE_CONTROL
        assert admin.json()["stores"][0]["detail"] == "internal stack trace detail"

        anon = client.get("/api/health")
        assert anon.status_code == 200
        assert anon.headers.get("cache-control") == CACHE_CONTROL
        assert "detail" not in anon.json()["stores"][0]
        assert anon.headers.get("etag") != admin.headers.get("etag")


class TestCloudDisabledActions:
    def test_inspect_and_probe_return_404_even_for_admin_and_spawn_nothing(
        self, client: TestClient, spawned: list[list[str]]
    ) -> None:
        headers = {"X-Tracker-Admin": ADMIN_TOKEN, "Origin": CLOUD_ORIGIN}
        assert client.post("/actions/inspect/amazon_in", headers=headers).status_code == 404
        assert client.post("/actions/probe", headers=headers).status_code == 404
        assert spawned == []

        admin_page = client.get("/", headers={"X-Tracker-Admin": ADMIN_TOKEN}).text
        assert "fixStore" not in admin_page
        assert 'data-action="probe"' not in admin_page


class TestCloudConfigFailClosed:
    @pytest.mark.parametrize(
        ("host", "token"),
        [
            ("", ADMIN_TOKEN),
            (CLOUD_HOST, "0123456789abcdefghijkLMNOPQRSTU"),  # 31 chars
            (CLOUD_HOST, "a" * 40),  # low variety
        ],
    )
    def test_create_app_raises_on_invalid_cloud_config(
        self, monkeypatch: pytest.MonkeyPatch, host: str, token: str
    ) -> None:
        monkeypatch.setenv("TRACKER_MODE", "cloud")
        monkeypatch.setenv("TRACKER_PUBLIC_HOST", host)
        monkeypatch.setenv("TRACKER_ADMIN_TOKEN", token)
        with pytest.raises(RuntimeError):
            create_app(4173)

    @pytest.mark.parametrize("raw_mode", ["Cloud", "clould"])
    def test_mode_raises_on_typo(self, monkeypatch: pytest.MonkeyPatch, raw_mode: str) -> None:
        monkeypatch.setenv("TRACKER_MODE", raw_mode)
        with pytest.raises(RuntimeError):
            settings.mode()

    def test_mode_raises_when_cloud_var_set_without_cloud_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TRACKER_MODE", raising=False)
        monkeypatch.setenv("TRACKER_PUBLIC_HOST", CLOUD_HOST)
        with pytest.raises(RuntimeError):
            settings.mode()


class TestDashboardHtmlModes:
    """C3/R10 HTML contract across local, anonymous cloud, and admin cloud views."""

    def test_anonymous_cloud_hides_admin_controls_and_shows_local_watchlist(self, client: TestClient) -> None:
        body = client.get("/").text
        assert "data-admin='false'" in body
        assert 'data-base=""' in body
        assert "data-active-run='null'" in body
        assert "data-action=" not in body
        assert 'aria-labelledby="watchHead" hidden' not in body
        assert 'aria-labelledby="watchHead">' in body
        assert 'id="watchLocalBar"' in body
        assert 'id="watchExport"' in body
        assert 'id="watchImport"' in body
        assert 'id="collectorHead"' not in body
        assert 'id="runStatus"' not in body
        assert 'id="progress"' not in body
        assert 'href="/static/app.css?v=' in body
        assert 'src="/static/js/main.js?v=' in body
        assert 'href="/admin/' not in body
        assert "window.ACTIVE_RUN" not in body
        assert "<script>" not in body
        assert "style=" not in body

    def test_admin_cloud_prefixes_assets_and_shows_controls(self, client: TestClient) -> None:
        body = client.get("/", headers={"X-Tracker-Admin": ADMIN_TOKEN}).text
        assert "data-admin='true'" in body
        assert 'data-base="/admin"' in body
        assert 'data-action="collect"' in body
        assert 'data-action="covers"' in body
        assert 'aria-labelledby="watchHead" hidden' not in body
        assert 'id="watchLocalBar"' not in body
        assert 'id="collectorHead"' in body
        assert 'id="runStatus"' in body
        assert 'href="/admin/static/app.css?v=' in body
        assert 'src="/admin/static/js/main.js?v=' in body

    def test_local_page_is_admin_without_base_or_inline_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in ("TRACKER_MODE", "TRACKER_PUBLIC_HOST", "TRACKER_ADMIN_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        conn = db.connect(tmp_path / "local.db")
        db.ensure_schema(conn)
        launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=lambda _cmd: 99999)
        app = create_app(4173)
        app.dependency_overrides[deps.get_conn] = lambda: conn
        app.dependency_overrides[deps.get_launcher] = lambda: launcher
        try:
            with TestClient(app, base_url="http://127.0.0.1:4173") as local_client:
                body = local_client.get("/").text
        finally:
            conn.close()
        assert "data-admin='true'" in body
        assert 'data-base=""' in body
        assert 'data-action="collect"' in body
        assert 'id="collectorHead"' in body
        assert 'id="runStatus"' in body
        assert "window.ACTIVE_RUN" not in body
        assert "<script>" not in body


class TestCloudSpawnSanitization:
    def test_default_spawn_strips_admin_token_in_cloud_mode(
        self, monkeypatch: pytest.MonkeyPatch, cloud_env: None
    ) -> None:
        import subprocess
        from types import SimpleNamespace

        from switch_tracker.web.runs import _default_spawn

        captured: dict[str, object] = {}

        def fake_popen(command: list[str], **kwargs: object) -> SimpleNamespace:
            captured["command"] = command
            captured["kwargs"] = kwargs
            return SimpleNamespace(pid=4321)

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        pid = _default_spawn(["echo", "hi"])
        assert pid == 4321
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        assert kwargs["stdout"] is None
        assert kwargs["stderr"] is None
        env = kwargs["env"]
        assert isinstance(env, dict)
        assert "TRACKER_ADMIN_TOKEN" not in env
        assert env.get("TRACKER_MODE") == "cloud"
