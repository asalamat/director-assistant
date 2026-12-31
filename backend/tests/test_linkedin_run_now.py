"""run-now endpoint: isolated temp DB, never touches the real autopilot."""
import sqlite3
from contextlib import contextmanager
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers import social


class FakeCache:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def _client(tmp_path):
    app = FastAPI()
    app.include_router(social.router)
    app.state.cache = FakeCache(str(tmp_path / "t.db"))
    social._ensure_tables(app.state.cache)
    return TestClient(app), app.state.cache


def test_run_now_404_when_not_configured(tmp_path):
    c, _ = _client(tmp_path)
    r = c.post("/api/social/linkedin/autopilot/run-now")
    assert r.status_code == 404 and r.json()["detail"] == "Autopilot not configured"


def test_run_now_enables_and_sets_due(tmp_path):
    c, cache = _client(tmp_path)
    with cache._conn() as conn:
        conn.execute("INSERT INTO linkedin_autopilot (topics, enabled, next_post_at) VALUES ('[\"a\"]', 0, '2026-11-15T09:00')")
    r = c.post("/api/social/linkedin/autopilot/run-now")
    assert r.status_code == 200
    with cache._conn() as conn:
        row = conn.execute("SELECT enabled, next_post_at FROM linkedin_autopilot").fetchone()
    assert row["enabled"] == 1
    assert row["next_post_at"] == r.json()["next_post_at"] > "2026-11-15T09:00"


def test_failure_is_recorded_backs_off_and_run_now_clears_it(tmp_path):
    from workers.social_workers import _linkedin_autopilot_failed
    c, cache = _client(tmp_path)
    with cache._conn() as conn:
        conn.execute("INSERT INTO linkedin_autopilot (topics, next_post_at) VALUES ('[\"a\"]', '2026-11-15T09:00')")

    def row():
        with cache._conn() as conn:
            return conn.execute("SELECT * FROM linkedin_autopilot").fetchone()

    _linkedin_autopilot_failed(cache, row()["id"], "EXPIRED_ACCESS_TOKEN")
    assert row()["last_error"] == "EXPIRED_ACCESS_TOKEN" and row()["next_post_at"] > "2026-11-15T09:00"
    c.post("/api/social/linkedin/autopilot/run-now")
    assert row()["last_error"] is None


def test_worker_migrates_old_schema_before_using_it(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from workers import social_workers
    cache = FakeCache(str(tmp_path / "old.db"))
    with cache._conn() as conn:  # table as shipped before last_error existed
        conn.execute("CREATE TABLE linkedin_autopilot (id INTEGER PRIMARY KEY, topics TEXT, enabled INTEGER, next_post_at TEXT)")

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(social_workers.asyncio, "sleep", stop)
    try:
        asyncio.run(social_workers._linkedin_autopilot_loop(SimpleNamespace(state=SimpleNamespace(cache=cache))))
    except asyncio.CancelledError:
        pass
    with cache._conn() as conn:
        assert "last_error" in [r["name"] for r in conn.execute("PRAGMA table_info(linkedin_autopilot)")]
