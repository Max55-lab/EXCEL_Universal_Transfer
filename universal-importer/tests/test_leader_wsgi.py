"""Testovi za DB lease leader election i WSGI ulaznu točku."""
from __future__ import annotations

import importlib
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import db_backend, leader as leader_mod  # noqa: E402
from services.leader import Leader, leader_loop  # noqa: E402


@pytest.fixture
def temp_db(monkeypatch, tmp_path):
    """Svaki test koristi vlastitu SQLite bazu (nema dodira s pravom bazom)."""
    url = "sqlite:///" + str(tmp_path / "leader_test.db")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("UI_DATABASE_URL", raising=False)
    return url


def _lease(name: str) -> dict:
    conn = db_backend.connect()
    try:
        row = conn.execute(
            "SELECT name, owner, expires_at FROM process_leaders WHERE name = ?", (name,)
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def test_acquire_is_exclusive_and_release(temp_db):
    first, second = Leader(), Leader()
    assert first.try_acquire("scheduler", ttl_seconds=60) is True
    assert second.try_acquire("scheduler", ttl_seconds=60) is False
    assert first.is_leader("scheduler") is True
    assert second.is_leader("scheduler") is False

    assert first.release("scheduler") is True
    assert second.try_acquire("scheduler", ttl_seconds=60) is True
    assert first.is_leader("scheduler") is False
    assert second.release("scheduler") is True
    assert _lease("scheduler") == {}


def test_renew_extends_own_lease_but_not_others(temp_db, monkeypatch):
    clock = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    monkeypatch.setattr(leader_mod, "_utc_now", lambda: clock["now"])

    first = Leader()
    assert first.try_acquire("queue", ttl_seconds=10) is True
    before = _lease("queue")["expires_at"]

    clock["now"] += timedelta(seconds=6)
    assert first.renew() is True
    after = _lease("queue")["expires_at"]
    assert after > before

    clock["now"] += timedelta(seconds=8)  # prvotni istek je prošao, obnovljeni nije
    assert first.is_leader("queue") is True
    second = Leader()
    assert second.try_acquire("queue", ttl_seconds=10) is False

    clock["now"] += timedelta(seconds=3)  # i obnovljeni lease je istekao
    assert first.is_leader("queue") is False
    assert second.try_acquire("queue", ttl_seconds=10) is True
    assert first.renew() is False  # bivši vlasnik ne smije obnoviti tuđi lease
    assert second.is_leader("queue") is True


def test_expired_lease_is_taken_over(temp_db):
    first = Leader()
    assert first.try_acquire("watcher", ttl_seconds=60) is True
    conn = db_backend.connect()
    try:
        conn.execute(
            "UPDATE process_leaders SET expires_at = ? WHERE name = ?",
            ("2000-01-01T00:00:00.000+00:00", "watcher"),
        )
        conn.commit()
    finally:
        conn.close()

    second = Leader()
    assert second.try_acquire("watcher", ttl_seconds=60) is True
    assert second.is_leader("watcher") is True
    assert first.is_leader("watcher") is False


def test_leader_loop_calls_callback_only_for_leader(temp_db):
    winner = Leader()
    assert winner.try_acquire("loop", ttl_seconds=60) is True
    stop_leader = threading.Event()
    stop_follower = threading.Event()
    calls: list[str] = []

    def on_leader():
        calls.append("leader")
        stop_follower.set()
        stop_leader.set()

    def on_follower():
        calls.append("follower")
        stop_follower.set()

    threads = [
        threading.Thread(
            target=leader_loop, args=("loop", on_leader, 0.01),
            kwargs={"leader": winner, "stop": stop_leader}, daemon=True,
        ),
        threading.Thread(
            target=leader_loop, args=("loop", on_follower, 0.01),
            kwargs={"leader": Leader(), "stop": stop_follower}, daemon=True,
        ),
    ]
    for thread in threads:
        thread.start()
    threads[0].join(timeout=5)
    stop_follower.set()
    for thread in threads:
        thread.join(timeout=5)

    assert not any(thread.is_alive() for thread in threads)
    assert calls == ["leader"]
    assert _lease("loop") == {}  # leader_loop oslobađa lease pri izlasku


def test_wsgi_import_exposes_flask_app(temp_db):
    sys.modules.pop("wsgi", None)
    wsgi = importlib.import_module("wsgi")
    backend = importlib.import_module("app")

    assert isinstance(wsgi.app, Flask)
    assert wsgi.app is backend.app
    assert callable(wsgi.main)
    assert "/api/health" in {rule.rule for rule in wsgi.app.url_map.iter_rules()}
    assert wsgi.app.test_client().get("/").status_code == 200
