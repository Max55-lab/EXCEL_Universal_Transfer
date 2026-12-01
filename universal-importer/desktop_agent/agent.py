"""Lokalni Desktop Agent za Universal Importer (Windows).

Pokretanje na korisnikovom računalu:

    pip install flask pywin32 comtypes
    python desktop_agent/agent.py

Agent sluša SAMO na 127.0.0.1:8765. Backend mu šalje već odobrene retke;
agent skenira UI Automation stablo ciljnog prozora i upisuje vrijednosti.
Ako je postavljen UI_DESKTOP_AGENT_TOKEN, svaki zahtjev mora imati
``X-Agent-Token`` zaglavlje.

Opcionalno (samo za screenshot dokaz preko ``GET /screenshot``):

    pip install pillow

PIL/Pillow nije obavezan — agent i bez njega radi preko UI Automationa.

Napomena: ovo nije OCR ni "screenshot automation". Koristi se pravi Windows
UI Automation (ista tehnologija koju koriste alati za pristupačnost), pa
radovi ovise o tome koliko ciljna aplikacija izlaže svoje kontrole. Kada
aplikacija ne izlaže kontrole, profil može navesti ``click_x``/``click_y``
ili ``rect`` s ``use_coordinates: true`` za koordinatni upis (samo Windows).
OCR nije ugrađen; ``GET /ocr`` vraća 501 s uputom za UI Automation.
"""

from __future__ import annotations

import base64
import hmac
import io
import os
import re
import sys
import traceback
from typing import Any

from flask import Flask, jsonify, request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HOST = os.environ.get("UI_DESKTOP_AGENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("UI_DESKTOP_AGENT_PORT", "8765"))
TOKEN = os.environ.get("UI_DESKTOP_AGENT_TOKEN", "")
MAX_CONTROLS = int(os.environ.get("UI_DESKTOP_AGENT_MAX_CONTROLS", "400"))

app = Flask(__name__)

_win32gui = None
_win32api = None
_win32con = None
_win32process = None
_uia = None
_uia_const = None
_uia_error = ""

# Globalna pauza: agent ne smije upisivati dok je pauziran.
_paused = False

# PIL se učitava lijeno jer nije obavezan (screenshot je samo dokaz).
_pil_checked = False
_pil_grab: Any = None
_pil_error = ""


def _load_windows() -> str:
    """Lijeno učitavanje Windows modula — agent se može pokrenuti i za test na Linuxu."""
    global _win32gui, _win32api, _win32con, _win32process, _uia, _uia_const, _uia_error
    if _win32gui is not None or _uia is not None:
        return _uia_error
    try:
        import win32api
        import win32con
        import win32gui
        import win32process

        _win32api, _win32con, _win32gui, _win32process = win32api, win32con, win32gui, win32process
    except Exception as exc:  # pywin32 nije instaliran
        _uia_error = f"pywin32 nije dostupan: {exc}"
        return _uia_error
    try:
        from comtypes.client import GetModule

        GetModule("UIAutomationClient")
        from comtypes.gen import UIAutomationClient as const

        _uia = const.CUIAutomation()
        _uia_const = const
    except Exception as exc:  # UI Automation nije dostupan
        _uia_error = f"UI Automation nije dostupan: {exc}"
    return _uia_error


def slug(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")


def _token_ok() -> bool:
    if not TOKEN:
        return True
    supplied = request.headers.get("X-Agent-Token", "")
    return hmac.compare_digest(supplied, TOKEN)


@app.before_request
def auth():
    if not _token_ok():
        return jsonify({"error": "Nevažeći X-Agent-Token."}), 401
    return None


def _load_pil() -> tuple[Any, str]:
    """Vraća (PIL.ImageGrab, greška); Pillow nije obavezan dio agenta."""
    global _pil_checked, _pil_grab, _pil_error
    if not _pil_checked:
        _pil_checked = True
        try:
            from PIL import ImageGrab
            _pil_grab = ImageGrab
        except Exception as exc:
            _pil_error = f"PIL (Pillow) nije dostupan: {exc}. Instaliraj pillow za screenshot dokaz."
    return _pil_grab, _pil_error


@app.get("/status")
def status():
    return jsonify({"agent": "Universal Importer Desktop Agent", "paused": bool(_paused)})


@app.post("/pause")
def pause():
    global _paused
    _paused = True
    return jsonify({"paused": True})


@app.post("/resume")
def resume():
    global _paused
    _paused = False
    return jsonify({"paused": False})


def _screenshot_rect(hwnd: Any) -> tuple[int, int, int, int] | None:
    """Vraća (left, top, right, bottom) za prozor ili None za cijeli ekran."""
    if hwnd in (None, "", 0) or not _win32gui:
        return None
    try:
        left, top, right, bottom = (int(v) for v in _win32gui.GetWindowRect(int(hwnd)))
        return left, top, right, bottom
    except Exception:
        return None


@app.get("/screenshot")
def screenshot():
    grab, error = _load_pil()
    if grab is None:
        return jsonify({"error": error or "PIL (Pillow) nije dostupan; instaliraj pillow."}), 503
    try:
        bbox = _screenshot_rect(request.args.get("hwnd"))
        image = grab.grab(bbox=bbox) if bbox else grab.grab()
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="PNG")
        return jsonify({"image": base64.b64encode(buffer.getvalue()).decode("ascii")})
    except Exception as exc:
        return jsonify({"error": f"Screenshot nije uspio: {exc}"}), 503


@app.get("/ocr")
def ocr():
    return jsonify({
        "error": "OCR nije ugrađen u Desktop Agent. Koristi Windows UI Automation "
                 "ili koordinatni način (click_x/click_y ili rect s use_coordinates).",
    }), 501


@app.get("/health")
def health():
    error = _load_windows()
    return jsonify({
        "ok": True,
        "agent": "Universal Importer Desktop Agent",
        "version": "1.0",
        "host": HOST,
        "port": PORT,
        "windows_available": bool(_win32gui),
        "uia_available": bool(_uia),
        "detail": error or "Windows UI Automation spreman.",
        "max_controls": MAX_CONTROLS,
    })


def _process_name(pid: int) -> str:
    try:
        handle = _win32api.OpenProcess(_win32con.PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        try:
            return os.path.basename(_win32process.GetModuleFileNameEx(handle, 0))
        finally:
            _win32api.CloseHandle(handle)
    except Exception:
        return ""


def list_windows() -> list[dict[str, Any]]:
    error = _load_windows()
    if error or not _win32gui:
        raise RuntimeError(error or "Windows API nije dostupan.")
    found: list[dict[str, Any]] = []

    def visit(hwnd, _):
        if not _win32gui.IsWindowVisible(hwnd):
            return
        title = _win32gui.GetWindowText(hwnd)
        if not title.strip():
            return
        _, pid = _win32process.GetWindowThreadProcessId(hwnd)
        rect = _win32gui.GetWindowRect(hwnd)
        found.append({
            "hwnd": int(hwnd),
            "title": title[:200],
            "class_name": _win32gui.GetClassName(hwnd),
            "pid": pid,
            "process": _process_name(pid),
            "rect": list(rect),
        })

    _win32gui.EnumWindows(visit, None)
    try:
        active = _win32gui.GetForegroundWindow()
        for item in found:
            item["active"] = item["hwnd"] == int(active)
    except Exception:
        pass
    return found


@app.get("/windows")
def windows():
    try:
        items = list_windows()
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503
    return jsonify({"windows": items, "count": len(items)})


def resolve_window(hwnd: Any = None, title: str = "") -> tuple[int, str]:
    """Vraća (hwnd, ime); hwnd ima prednost, zatim exact/contains naslov."""
    items = list_windows()
    if hwnd not in (None, "", 0):
        wanted = int(hwnd)
        for item in items:
            if item["hwnd"] == wanted:
                return wanted, item["title"]
        # handle može pripadati skrivenom djetetu — pokušavamo izravno
        try:
            if _win32gui.IsWindow(int(hwnd)):
                return wanted, _win32gui.GetWindowText(int(hwnd)) or f"prozor {wanted}"
        except Exception:
            pass
        raise ValueError(f"Prozor s hwnd={hwnd} nije pronađen ili nije vidljiv.")
    if title:
        needle = str(title).strip().lower()
        for item in items:
            if item["title"].lower() == needle:
                return item["hwnd"], item["title"]
        for item in items:
            if needle in item["title"].lower():
                return item["hwnd"], item["title"]
        raise ValueError(f"Nema otvorenog prozora koji sadrži '{title}'.")
    active = next((i for i in items if i.get("active")), None)
    if active:
        return active["hwnd"], active["title"]
    raise ValueError("Nema aktivnog prozora. Odaberi hwnd ili naslov prozora.")


def _profile_from(data: dict[str, Any]) -> dict[str, Any]:
    """Profil iz payloada; neprofajl payload i dalje radi kao prije."""
    profile = data.get("profile")
    return dict(profile) if isinstance(profile, dict) else {}


def _profile_controls(profile: dict[str, Any]) -> list[dict[str, Any]]:
    controls = profile.get("controls")
    if not isinstance(controls, list):
        return []
    return [dict(c) for c in controls if isinstance(c, dict)]


def _ordered_controls(
    controls: list[dict[str, Any]], tab_order: Any
) -> list[dict[str, Any]]:
    """Poreda kontrole prema ``tab_order`` (po imenu, ID-u ili selectoru)."""
    if not isinstance(tab_order, list) or not tab_order:
        return list(controls)
    remaining = list(enumerate(controls))
    used: set[int] = set()
    ordered: list[dict[str, Any]] = []
    for item in tab_order:
        key = slug(item)
        if not key:
            continue
        for idx, control in remaining:
            if idx in used:
                continue
            if (slug(control.get("name")) == key
                    or slug(control.get("automation_id")) == key
                    or slug(control.get("selector")) == key):
                ordered.append(control)
                used.add(idx)
                break
    ordered.extend(control for idx, control in remaining if idx not in used)
    return ordered


def _runtime_id(el: Any) -> str:
    try:
        return ".".join(str(int(x)) for x in (el.Current.RuntimeId or ()))
    except Exception:
        return ""


def _element_desc(el: Any, index: int) -> dict[str, Any]:
    cur = el.Current
    control = str(getattr(cur.ControlType, "ProgrammaticName", "")).replace("ControlType.", "")
    name = str(cur.Name or "").strip()
    aid = str(cur.AutomationId or "").strip()
    options: list[str] = []
    if control in ("ComboBox", "List", "ListBox"):
        try:
            items = el.FindAll(_uia_const.TreeScope_Descendants,
                               _uia.CreatePropertyCondition(
                                   _uia_const.UIA_ControlTypePropertyId,
                                   _uia_const.UIA_ListItemControlTypeId))
            options = [str(i.Current.Name) for i in range(min(items.Length, 60))
                       if (it := items.GetElement(i)) and str(it.Current.Name).strip()]
        except Exception:
            options = []
    rect = cur.BoundingRectangle
    return {
        "index": index,
        "name": name[:200],
        "label": name[:200],
        "automation_id": aid[:200],
        "class_name": str(cur.ClassName or "")[:100],
        "type": control or "custom",
        "input_type": control.lower(),
        "selector": f"uia:{aid or control}:{slug(name) or index}",
        "runtime_id": _runtime_id(el),
        "native_hwnd": int(cur.NativeWindowHandle or 0),
        "rect": [int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top)],
        "enabled": bool(cur.IsEnabled),
        "focusable": bool(cur.IsKeyboardFocusable),
        "options": options,
        "required": False,
        "kind": "control",
    }


def collect_controls(hwnd: int) -> list[dict[str, Any]]:
    error = _load_windows()
    if error:
        raise RuntimeError(error)
    root = _uia.ElementFromHandle(hwnd)
    if not root:
        raise ValueError("UI Automation nije pronašao prozor.")
    elements = root.FindAll(_uia_const.TreeScope_Descendants, _uia.CreateTrueCondition())
    controls: list[dict[str, Any]] = []
    for i in range(min(elements.Length, MAX_CONTROLS)):
        el = elements.GetElement(i)
        if not el:
            continue
        try:
            cur = el.Current
            if not cur.IsEnabled or not cur.IsKeyboardFocusable:
                continue
            desc = _element_desc(el, i)
            if not (desc["name"] or desc["automation_id"]):
                continue
            controls.append(desc)
        except Exception:
            continue
    return controls


@app.post("/scan")
def scan():
    data = request.get_json(silent=True) or {}
    profile = _profile_from(data)
    fields = _profile_controls(profile)
    if fields:
        # Profil donosi već poznate kontrole — skeniranje nije potrebno.
        fields = _ordered_controls(fields, profile.get("tab_order"))
        hwnd: Any = data.get("hwnd")
        title = str(data.get("window_title") or profile.get("name") or "")
        try:
            hwnd, resolved_title = resolve_window(hwnd, title)
            title = resolved_title or title
        except Exception:
            pass  # profil je koristan i bez dostupnog Windows prozora
        return jsonify({
            "hwnd": hwnd, "window_title": title, "fields": fields,
            "count": len(fields), "profile": profile,
        })
    try:
        hwnd, title = resolve_window(data.get("hwnd"), str(data.get("window_title") or ""))
        fields = collect_controls(hwnd)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"hwnd": hwnd, "window_title": title, "fields": fields,
                    "count": len(fields), "profile": profile})


def _find_element(root: Any, control: dict[str, Any]) -> Any:
    """Pronalazi kontrolu prema runtime ID-u (najpouzdanije), zatim ID-u/imenu."""
    wanted = control.get("runtime_id") or ""
    aid = str(control.get("automation_id") or "").strip().lower()
    name = slug(control.get("name") or "")
    wanted_type = str(control.get("type") or "")

    elements = root.FindAll(_uia_const.TreeScope_Descendants, _uia.CreateTrueCondition())
    fallback = None
    for i in range(min(elements.Length, MAX_CONTROLS)):
        el = elements.GetElement(i)
        if not el:
            continue
        try:
            cur = el.Current
            if not cur.IsEnabled:
                continue
            this_id = ".".join(str(int(x)) for x in (cur.RuntimeId or ()))
            this_name = slug(cur.Name)
            this_aid = str(cur.AutomationId or "").strip().lower()
            this_type = str(getattr(cur.ControlType, "ProgrammaticName", "")).replace("ControlType.", "")
            if wanted and this_id == wanted:
                return el
            if fallback is None and this_type == wanted_type and (
                (aid and this_aid == aid) or (name and this_name == name)
            ):
                fallback = el
        except Exception:
            continue
    return fallback


def _set_value(el: Any, control: dict[str, Any], value: Any) -> None:
    text = str(value if value is not None else "")
    typ = str(control.get("type") or "")
    try:
        pattern = el.GetCurrentPattern(_uia_const.UIA_ValuePatternId)
        pattern.QueryInterface(_uia_const.IUIAutomationValuePattern).SetValue(text)
        return
    except Exception:
        pass
    try:
        if typ in ("ComboBox", "List", "ListBox"):
            items = el.FindAll(
                _uia_const.TreeScope_Descendants,
                _uia.CreatePropertyCondition(_uia_const.UIA_ControlTypePropertyId,
                                             _uia_const.UIA_ListItemControlTypeId))
            for i in range(items.Length):
                item = items.GetElement(i)
                if item and str(item.Current.Name).strip() == text:
                    sel = item.GetCurrentPattern(_uia_const.UIA_SelectionItemPatternId)
                    sel.QueryInterface(_uia_const.IUIAutomationSelectionItemPattern).Select()
                    return
    except Exception:
        pass
    hwnd = int(control.get("native_hwnd") or 0)
    if hwnd and _win32gui:
        _win32gui.SendMessage(hwnd, _win32con.WM_SETTEXT, 0, text)
        return
    raise RuntimeError("Kontrola ne podržava upis vrijednosti.")


def _control_point(control: dict[str, Any]) -> tuple[int, int] | None:
    """Točka klika: izravne koordinate ili središte ``rect`` (x, y, w, h)."""
    raw_x, raw_y = control.get("click_x"), control.get("click_y")
    if raw_x not in (None, "") and raw_y not in (None, ""):
        try:
            return int(raw_x), int(raw_y)
        except (TypeError, ValueError):
            pass
    rect = control.get("rect")
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        try:
            left, top, width, height = (int(v) for v in rect)
        except (TypeError, ValueError):
            return None
        return left + width // 2, top + height // 2
    return None


def _click_coordinates(control: dict[str, Any]) -> bool:
    """Koordinatni klik prije upisa; na ne-Windowsu je sigurni no-op."""
    if not control.get("use_coordinates"):
        return False
    point = _control_point(control)
    if point is None or sys.platform != "win32":
        return False
    if not _win32api or not _win32con:
        _load_windows()
    if not _win32api or not _win32con:
        return False
    try:
        _win32api.SetCursorPos(point)
        _win32api.mouse_event(_win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        _win32api.mouse_event(_win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return True
    except Exception:
        return False


def _click_submit(root: Any, label: str) -> bool:
    if not label or root is None:
        return False
    elements = root.FindAll(_uia_const.TreeScope_Descendants, _uia.CreateTrueCondition())
    needle = slug(label)
    for i in range(min(elements.Length, MAX_CONTROLS)):
        el = elements.GetElement(i)
        if not el:
            continue
        try:
            cur = el.Current
            if slug(cur.Name) != needle:
                continue
            pat = el.GetCurrentPattern(_uia_const.UIA_InvokePatternId)
            pat.QueryInterface(_uia_const.IUIAutomationInvokePattern).Invoke()
            return True
        except Exception:
            continue
    return False


def _match_control(controls: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    wanted = slug(key)
    for control in controls:
        if slug(control.get("name")) == wanted or slug(control.get("automation_id")) == wanted:
            return control
    for control in controls:
        if wanted and wanted in slug(control.get("name")):
            return control
    return None


@app.post("/fill")
def fill():
    if _paused:
        return jsonify({"error": "Agent je pauziran."}), 409
    data = request.get_json(silent=True) or {}
    rows = data.get("rows")
    if not isinstance(rows, list):
        return jsonify({"error": "Nedostaje 'rows' lista."}), 400
    profile = _profile_from(data)
    profile_controls = _ordered_controls(
        _profile_controls(profile), profile.get("tab_order")
    )
    try:
        hwnd, title = resolve_window(data.get("hwnd"), str(data.get("window_title") or ""))
        _load_windows()
        if _win32gui:
            _win32gui.SetForegroundWindow(hwnd)
        # Profil ima prednost; bez njega se kontrole skeniraju kao i prije.
        controls = profile_controls or collect_controls(hwnd)
        root = _uia.ElementFromHandle(hwnd) if _uia else None
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

    mode = str(profile.get("mode") or "").strip().lower()
    if "submit" in data:
        should_submit = bool(data.get("submit"))
    else:
        should_submit = mode == "submit_each"
    if mode == "draft" or not should_submit:
        should_submit = False
    submit_label = str(profile.get("submit_label") or data.get("submit_label") or "")

    results: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_id = row.get("row_id")
        values = row.get("values") if isinstance(row.get("values"), dict) else {}
        filled, failed = [], []
        for key, value in values.items():
            if value is None or value == "":
                continue
            control = _match_control(controls, str(key))
            if not control:
                failed.append({"field": str(key), "error": "kontrola nije pronađena"})
                continue
            try:
                if control.get("use_coordinates"):
                    _click_coordinates(control)
                el = _find_element(root, control) if root is not None else None
                if not el and not control.get("use_coordinates"):
                    raise RuntimeError("kontrola više nije dostupna")
                # el može biti None u koordinatnom načinu; _set_value tada
                # koristi native_hwnd ako je dostupan.
                _set_value(el, control, value)
                filled.append({"field": str(key), "name": control.get("name")})
            except Exception as exc:
                failed.append({"field": str(key), "error": str(exc)[:160]})
        submitted = False
        if should_submit and not failed:
            submitted = bool(_click_submit(root, submit_label))
        results.append({
            "row_id": row_id,
            "ok": not failed,
            "filled": filled,
            "failed": failed,
            "submitted": submitted,
        })
    return jsonify({"hwnd": hwnd, "window_title": title, "results": results,
                    "profile": profile})


if __name__ == "__main__":
    error = _load_windows()
    if error:
        print(f"UPOZORENJE: {error}")
    if HOST not in ("127.0.0.1", "localhost", "::1"):
        print("UPOZORENJE: agent sluša na ne-loopback adresi — ograniči pristup firewallom!")
    print(f"Desktop Agent: http://{HOST}:{PORT}  (token: {'da' if TOKEN else 'bez tokena'})")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
