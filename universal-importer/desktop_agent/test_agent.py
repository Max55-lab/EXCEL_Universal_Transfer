"""Testovi Desktop Agent klijenta i lokalnog agenta (bez Windows UI zahtjeva)."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest
from flask import Flask, jsonify, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import desktop_agent as client  # noqa: E402

import agent as server  # noqa: E402  (isti folder)


class FakeServer:
    """Minimalni HTTP server koji imitira agent za test klijenta."""

    def __init__(self):
        self.app = Flask("fake-agent")
        self.requests: list[dict] = []

        @self.app.before_request
        def auth():
            token = request.headers.get("X-Agent-Token", "")
            if token == "wrong":
                return jsonify({"error": "Nevažeći X-Agent-Token."}), 401

        @self.app.get("/health")
        def health():
            return jsonify({"ok": True, "detail": "test agent", "version": "1.0"})

        @self.app.get("/windows")
        def windows():
            return jsonify({"windows": [
                {"hwnd": 123, "title": "ERP — Narudžbe", "process": "erp.exe"},
                {"hwnd": 456, "title": "Notepad", "process": "notepad.exe"},
            ]})

        @self.app.post("/scan")
        def scan():
            payload = request.get_json(silent=True) or {}
            self.requests.append(payload)
            return jsonify({"fields": [
                {"name": "Naziv", "automation_id": "txtNaziv", "type": "Edit",
                 "options": [], "runtime_id": "1.2.3"},
                {"name": "Status", "automation_id": "cbStatus", "type": "ComboBox",
                 "options": ["aktivan", "neaktivan"], "runtime_id": "1.2.4"},
            ]})

        @self.app.post("/fill")
        def fill():
            payload = request.get_json(silent=True) or {}
            self.requests.append(payload)
            results = []
            for row in payload.get("rows", []):
                values = row.get("values") or {}
                failed = [] if values.get("naziv") else [
                    {"field": "naziv", "error": "kontrola nije pronađena"}]
                results.append({"row_id": row.get("row_id"), "ok": not failed,
                                "failed": failed, "submitted": bool(payload.get("submit")),
                                "filled": values})
            return jsonify({"results": results})


@pytest.fixture
def fake_server():
    import werkzeug.serving

    fake = FakeServer()
    server = werkzeug.serving.make_server("127.0.0.1", 0, fake.app)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", fake
    server.shutdown()
    thread.join(timeout=5)


def test_agent_url_default():
    assert client.agent_url() == client.DEFAULT_AGENT_URL
    assert client.agent_url({"agent_url": "127.0.0.1:9999"}) == "http://127.0.0.1:9999"


def test_agent_url_rejects_remote():
    with pytest.raises(ValueError, match="lokalnom"):
        client.agent_url({"agent_url": "https://evil.example.com"})


def test_client_full_flow(fake_server):
    base, fake = fake_server
    cfg = {"agent_url": base}

    status, error = client.health(cfg)
    assert not error and status["ok"] is True

    wins, error = client.windows(cfg)
    assert not error and [w["title"] for w in wins] == ["ERP — Narudžbe", "Notepad"]

    fields, error = client.scan(cfg, window_title="ERP", hwnd=123)
    assert not error and len(fields) == 2
    assert fake.requests[-1]["hwnd"] == 123

    results, error = client.fill(cfg, rows=[
        {"row_id": 1, "values": {"naziv": "Cijev", "status": "aktivan"}},
        {"row_id": 2, "values": {}},
    ], submit=True)
    assert not error
    assert results[0]["ok"] is True and results[0]["submitted"] is True
    assert results[1]["ok"] is False


def test_client_token_error(fake_server):
    base, _ = fake_server
    _, error = client.health({"agent_url": base}, token="wrong")
    assert "Nevažeći" in error


def test_slug_and_match_control():
    assert server.slug("Ime i prezime!") == "ime_i_prezime"
    controls = [
        {"name": "Naziv artikla", "automation_id": "txtNaziv"},
        {"name": "Status", "automation_id": "cbStatus"},
    ]
    assert server._match_control(controls, "naziv artikla")["automation_id"] == "txtNaziv"
    assert server._match_control(controls, "cbStatus")["name"] == "Status"
    assert server._match_control(controls, "nepoznato") is None


def test_server_health_without_windows():
    # _load_windows() na ne-Windows okruženju vraća grešku, ali health i dalje radi.
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.get("/health")
        assert r.status_code == 200
        assert r.json["ok"] is True
        assert "windows_available" in r.json


def test_server_auth():
    server.TOKEN = "tajna"
    server.app.config["TESTING"] = True
    try:
        with server.app.test_client() as c:
            assert c.get("/health").status_code == 401
            assert c.get("/health", headers={"X-Agent-Token": "tajna"}).status_code == 200
    finally:
        server.TOKEN = ""


def test_server_scan_no_windows_returns_400():
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.post("/scan", json={"window_title": "ERP"})
        assert r.status_code == 400
        assert "error" in r.json


def test_server_fill_requires_rows():
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        assert c.post("/fill", json={}).status_code == 400


def test_set_value_uses_value_pattern(monkeypatch):
    class Pattern:
        def __init__(self):
            self.value = None

        def QueryInterface(self, _iface):
            return self

        def SetValue(self, text):
            self.value = text

    pattern = Pattern()

    class El:
        def GetCurrentPattern(self, pid):
            return pattern

    previous_const = server._uia_const
    server._uia_const = type("C", (), {
        "UIA_ValuePatternId": 1,
        "IUIAutomationValuePattern": object(),
    })()
    try:
        server._set_value(El(), {"type": "Edit"}, "Test")
        assert pattern.value == "Test"
    finally:
        server._uia_const = previous_const


# --- Dodatni testovi: profili, pauza, screenshot i koordinatni fallback ------

import base64  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def test_server_scan_uses_profile_controls(monkeypatch):
    def no_window(*_args, **_kwargs):
        raise RuntimeError("nema dostupnog Windows prozora")

    monkeypatch.setattr(server, "resolve_window", no_window)
    monkeypatch.setattr(server, "collect_controls", lambda hwnd: pytest.fail("ne smije skenirati"))

    profile = {
        "name": "ERP — Narudžbe",
        "controls": [{"name": "Naziv", "automation_id": "txtNaziv", "type": "Edit"}],
        "mode": "draft",
    }
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.post("/scan", json={"profile": profile})
    assert r.status_code == 200
    assert r.json["fields"] == profile["controls"]
    assert r.json["profile"] == profile
    assert r.json["window_title"] == "ERP — Narudžbe"


def test_ordered_controls_uses_tab_order():
    controls = [
        {"name": "Naziv"},
        {"name": "Status", "automation_id": "cbStatus"},
        {"name": "Ime"},
    ]
    ordered = server._ordered_controls(controls, ["cbStatus", "nepoznato"])
    assert [c["name"] for c in ordered] == ["Status", "Naziv", "Ime"]


def test_server_fill_uses_profile_controls_and_modes(monkeypatch):
    calls: dict[str, list] = {"find": [], "set": [], "submit": []}
    root = SimpleNamespace()

    def fake_find(_root, control):
        calls["find"].append(control.get("automation_id"))
        return SimpleNamespace()

    def fake_set_value(_el, control, value):
        calls["set"].append((control.get("automation_id"), value))

    def fake_submit(_root, label):
        calls["submit"].append(label)
        return True

    monkeypatch.setattr(server, "resolve_window", lambda *a, **k: (123, "ERP"))
    monkeypatch.setattr(server, "_load_windows", lambda: "test")
    monkeypatch.setattr(server, "_win32gui", None)
    monkeypatch.setattr(server, "_uia", SimpleNamespace(ElementFromHandle=lambda h: root))
    monkeypatch.setattr(server, "collect_controls", lambda hwnd: pytest.fail("ne smije skenirati"))
    monkeypatch.setattr(server, "_find_element", fake_find)
    monkeypatch.setattr(server, "_set_value", fake_set_value)
    monkeypatch.setattr(server, "_click_submit", fake_submit)
    monkeypatch.setattr(server, "_paused", False)

    profile = {
        "name": "ERP",
        "controls": [
            {"name": "Naziv", "automation_id": "txtNaziv", "type": "Edit"},
            {"name": "Status", "automation_id": "cbStatus", "type": "ComboBox"},
        ],
        "submit_label": "Spremi",
        "mode": "submit_each",
    }
    rows = [{"row_id": 1, "values": {"naziv": "Cijev", "status": "aktivan"}}]
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.post("/fill", json={"profile": profile, "rows": rows})
        assert r.status_code == 200
        assert r.json["results"][0]["ok"] is True
        assert r.json["results"][0]["submitted"] is True
        assert calls["set"] == [("txtNaziv", "Cijev"), ("cbStatus", "aktivan")]
        assert calls["submit"] == ["Spremi"]

        draft = dict(profile, mode="draft", name="Draft")
        r = c.post("/fill", json={"profile": draft, "rows": rows, "submit": True})
        assert r.status_code == 200
        assert r.json["results"][0]["submitted"] is False
        assert calls["submit"] == ["Spremi"]

        r = c.post("/fill", json={"profile": profile, "rows": rows, "submit": False})
        assert r.status_code == 200
        assert r.json["results"][0]["submitted"] is False
        assert calls["submit"] == ["Spremi"]


def test_control_point_and_coordinate_click_noop_on_other_platforms(monkeypatch):
    assert server._control_point({"click_x": 10, "click_y": 20}) == (10, 20)
    assert server._control_point({"rect": [0, 0, 20, 30]}) == (10, 15)
    assert server._control_point({"rect": "nope"}) is None
    assert server._control_point({}) is None

    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(server, "_win32api", object())
    monkeypatch.setattr(server, "_win32con", object())
    assert server._click_coordinates({"use_coordinates": True, "rect": [0, 0, 20, 30]}) is False
    assert server._click_coordinates({"rect": [0, 0, 20, 30]}) is False


def test_pause_resume_status_and_fill_conflict(monkeypatch):
    monkeypatch.setattr(server, "_paused", False)
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        assert c.get("/status").json["paused"] is False
        assert c.post("/pause").json["paused"] is True
        r = c.post("/fill", json={"rows": []})
        assert r.status_code == 409
        assert r.json == {"error": "Agent je pauziran."}
        assert c.get("/status").json["paused"] is True
        assert c.post("/resume").json["paused"] is False
        assert c.post("/fill", json={}).status_code == 400


def test_screenshot_returns_503_without_pil(monkeypatch):
    monkeypatch.setattr(server, "_pil_checked", True)
    monkeypatch.setattr(server, "_pil_grab", None)
    monkeypatch.setattr(server, "_pil_error", "PIL (Pillow) nije dostupan: test")
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.get("/screenshot", query_string={"hwnd": 123})
    assert r.status_code == 503
    assert "PIL" in r.json["error"]


def test_screenshot_returns_base64_png(monkeypatch):
    class FakeImage:
        def convert(self, _mode):
            return self

        def save(self, buffer, format=None):  # noqa: A002
            buffer.write(b"\x89PNG-test")

    class FakeGrab:
        def grab(self, bbox=None):
            assert bbox is None
            return FakeImage()

    monkeypatch.setattr(server, "_pil_checked", True)
    monkeypatch.setattr(server, "_pil_grab", FakeGrab())
    monkeypatch.setattr(server, "_win32gui", None)
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.get("/screenshot")
    assert r.status_code == 200
    assert base64.b64decode(r.json["image"]) == b"\x89PNG-test"


def test_server_ocr_is_not_built_in():
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.get("/ocr")
    assert r.status_code == 501
    assert "OCR" in r.json["error"]
    assert "UI Automation" in r.json["error"]


class ExtraFakeServer:
    """Drugi minimalni server za nove klijentske metode."""

    def __init__(self):
        self.app = Flask("extra-fake-agent")
        self.paused = False
        self.requests: list[dict] = []
        self.queries: list[dict] = []

        @self.app.get("/status")
        def status():
            return jsonify({"paused": self.paused})

        @self.app.post("/pause")
        def pause():
            self.paused = True
            return jsonify({"paused": True})

        @self.app.post("/resume")
        def resume():
            self.paused = False
            return jsonify({"paused": False})

        @self.app.post("/scan")
        def scan():
            payload = request.get_json(silent=True) or {}
            self.requests.append(payload)
            controls = (payload.get("profile") or {}).get("controls") or []
            return jsonify({"fields": controls})

        @self.app.post("/fill")
        def fill():
            payload = request.get_json(silent=True) or {}
            self.requests.append(payload)
            if self.paused:
                return jsonify({"error": "Agent je pauziran."}), 409
            results = [{"row_id": r.get("row_id"), "ok": True} for r in payload.get("rows", [])]
            return jsonify({"results": results})

        @self.app.get("/screenshot")
        def screenshot():
            self.queries.append(dict(request.args))
            if request.args.get("hwnd") == "missing":
                return jsonify({"error": "PIL (Pillow) nije dostupan"}), 503
            return jsonify({"image": "aGVsbG8="})

        @self.app.get("/ocr")
        def ocr():
            return jsonify({"error": "OCR nije ugrađen"}), 501


@pytest.fixture
def extra_server():
    import werkzeug.serving

    fake = ExtraFakeServer()
    httpd = werkzeug.serving.make_server("127.0.0.1", 0, fake.app)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}", fake
    httpd.shutdown()
    thread.join(timeout=5)


def test_client_new_methods_with_fake_server(extra_server):
    base, fake = extra_server
    cfg = {"agent_url": base}

    st, error = client.status(cfg)
    assert not error and st["paused"] is False
    st, error = client.pause(cfg)
    assert not error and st["paused"] is True
    st, error = client.resume(cfg)
    assert not error and st["paused"] is False

    image, error = client.screenshot(cfg, "", hwnd=123)
    assert not error and image == "aGVsbG8="
    assert fake.queries[-1] == {"hwnd": "123"}
    image, error = client.screenshot(cfg, "", hwnd="missing")
    assert image is None and "PIL" in error

    client.pause(cfg)
    results, error = client.fill(cfg, rows=[{"row_id": 1, "values": {}}])
    assert results == [] and "pauziran" in error
    client.resume(cfg)

    profile = {
        "name": "ERP",
        "controls": [{"name": "Naziv", "automation_id": "txtNaziv"}],
        "submit_label": "Spremi",
        "mode": "submit_each",
    }
    fields, error = client.scan(cfg, profile=profile)
    assert not error and len(fields) == 1
    assert fake.requests[-1]["profile"] == profile

    rows = [{"row_id": 1, "values": {"naziv": "Cijev"}}]
    results, error = client.fill(cfg, rows=rows, profile=profile)
    assert not error and results[0]["ok"] is True
    assert fake.requests[-1]["profile"] == profile
    assert "submit" not in fake.requests[-1]  # mode odlučuje na agentu

    client.fill(cfg, rows=rows, submit=False, profile=profile)
    assert fake.requests[-1]["submit"] is False
    client.fill(cfg, rows=rows)
    assert fake.requests[-1]["submit"] is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
