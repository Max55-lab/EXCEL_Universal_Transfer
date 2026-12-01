"""Eksplicitni undo ugovor po ciljnom driveru.

Svaki driver javno deklarira:

* ``level`` — ``automatic`` (server može vratiti cilj), ``conditional`` (samo
  uz dodatnu konfiguraciju ili snimku), ``manual`` (korisnik/ekstenzija mora
  intervenirati) ili ``none``;
* ``requires_snapshot`` — treba li snimku stanja prije upisa;
* ``method`` — strojno čitljiv identifikator kompenzacijske radnje;
* ``guidance`` — kratko objašnjenje za korisnika/API klijenta.

Backend ne obećava undo tamo gdje ga tehnički ne može izvršiti: umjesto
tihe poruke "lokalni statusi su vraćeni", sada se vraća struktuiran ugovor.
Modul nema Flask ni DB ovisnosti — funkcije dobivaju callbackove iz app.py.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable

LEVELS = ("automatic", "conditional", "manual", "none")


@dataclass(frozen=True)
class UndoCapability:
    driver: str
    level: str
    supported: bool
    requires_snapshot: bool
    method: str
    guidance: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


CONTRACTS: dict[str, UndoCapability] = {
    "demo_form": UndoCapability(
        "demo_form", "automatic", True, True, "restore_demo_form_values",
        "Vrijednosti demo forme i statusi redaka vraćaju se iz snimke.",
    ),
    "google_sheets": UndoCapability(
        "google_sheets", "automatic", True, True, "sheets_compensating_write",
        "Brisanje novog dokumenta, povrat upsertiranih redaka ili čišćenje dodanog raspona.",
    ),
    "api": UndoCapability(
        "api", "conditional", True, True, "post_undo_endpoint",
        "Postavi target_config.undo_endpoint; tamo se šalje {job_id, row_ids, idempotency_key}.",
    ),
    "browser_extension": UndoCapability(
        "browser_extension", "manual", False, True, "extension_undo_last_batch",
        "Ekstenzija vraća vrijednosti lokalno (UNDO_LAST_BATCH); server vraća samo statusne redove.",
    ),
    "desktop_agent": UndoCapability(
        "desktop_agent", "none", False, False, "manual_form_revert",
        "Agent nema undo API-ja; koristi draft način ili ručno vrati polja u prozoru.",
    ),
    "webhook": UndoCapability(
        "webhook", "manual", False, False, "connector_compensating_action",
        "Definiraj kompenzacijsku radnju u konektoru (DELETE na isti resurs).",
    ),
}

# Connector driveri dijele isti REST ugovor.
for _driver in ("rest", "postgres", "mysql", "airtable", "notion", "salesforce"):
    CONTRACTS[_driver] = UndoCapability(
        _driver, "manual", False, False, "connector_compensating_action",
        "Konektor nema automatski undo; definiraj kompenzacijsku radnju na cilju.",
    )

DEFAULT = UndoCapability(
    "unknown", "manual", False, False, "none",
    "Nepoznat driver — nema automatskog undo-a; ručno vrati cilj.",
)


def contract(driver: str) -> UndoCapability:
    """Vrati ugovor za driver (nepoznat driver → sigurni default)."""
    return CONTRACTS.get(str(driver or "").strip().lower(), DEFAULT)


def contracts() -> list[dict[str, Any]]:
    """Svi javni ugovori, sortirani po imenu drivera."""
    return [CONTRACTS[key].as_dict() for key in sorted(CONTRACTS)]


def plan(driver: str, snapshot: dict[str, Any] | None = None,
         target_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Konkretan plan za posao: ugovor + razlog zašto (ne) može izvršiti."""
    cap = contract(driver)
    cfg = target_config if isinstance(target_config, dict) else {}
    snap = snapshot if isinstance(snapshot, dict) else {}
    issues: list[str] = []
    method = cap.method
    level = cap.level

    if cap.requires_snapshot and not snap:
        issues.append("Nema snimke stanja prije upisa.")

    if cap.driver == "google_sheets":
        sheets = snap.get("sheets") or {}
        if sheets.get("created_url"):
            method = "delete_spreadsheet"
        elif sheets.get("previous"):
            method = "restore_upserted_rows"
        elif sheets.get("start_row"):
            method = "clear_appended_range"
        elif snap:
            method = "none"
            level = "manual"
            issues.append("Snimka nema dovoljno Google Sheets podataka za undo.")

    if cap.driver == "api" and not str(cfg.get("undo_endpoint") or "").strip():
        level = "manual"
        method = "restore_local_rows_only"
        issues.append("Nije postavljen target_config.undo_endpoint.")

    data = cap.as_dict()
    data.update({"level": level, "method": method, "issues": issues,
                 "actionable": level in ("automatic", "conditional") and not issues})
    return data


def undo(
    driver: str,
    snapshot: dict[str, Any],
    target_config: dict[str, Any] | None,
    callbacks: dict[str, Callable[..., Any]],
) -> dict[str, str]:
    """Izvršava kompenzacijsku radnju. Vraća ``ok/note/error/method``.

    ``callbacks`` mora sadržavati ``restore_demo``; za Sheets dodatno
    ``resolve_token``, ``sheets_delete``, ``sheets_upsert``, ``sheets_clear``
    i ``sheets_config``; za API ``api_undo``.
    """
    cap = contract(driver)
    cfg = target_config if isinstance(target_config, dict) else {}
    detail = plan(driver, snapshot, cfg)
    result = {"ok": True, "note": "", "error": "", "method": detail["method"]}

    if cap.driver == "demo_form":
        callbacks["restore_demo"](snapshot.get("demo_form_values") or [])
        result["note"] = "Vrijednosti demo forme vraćene su na stanje prije upisa."
        return result

    if cap.driver == "google_sheets":
        info = snapshot.get("sheets") or {}
        token, error = "", ""
        if callbacks.get("resolve_token"):
            token, error = callbacks["resolve_token"]()
        if error:
            result.update({"ok": False, "error": error, "note": "Nedostaju credentials za Google Sheets."})
            return result
        sheets_cfg = callbacks["sheets_config"]() if callbacks.get("sheets_config") else {}
        if info.get("created_url"):
            error = callbacks["sheets_delete"](sheets_cfg, token)
            result["note"] = "Novoizrađena tablica izbrisana je."
        elif info.get("previous"):
            first = info["previous"][0] if isinstance(info["previous"][0], dict) else {}
            key_field = str(next(iter(first.keys()), ""))
            _, updated, error = callbacks["sheets_upsert"](sheets_cfg, token, key_field,
                                                           info["previous"], False)
            result["note"] = f"Vraćeno {updated} postojećih redaka."
        elif info.get("start_row"):
            error = callbacks["sheets_clear"](sheets_cfg, token, int(info["start_row"]),
                                              int(info.get("end_row") or info["start_row"]))
            result["note"] = "Dodani redovi u tablici su očišćeni."
        else:
            result["note"] = "Nema dovoljno podataka za automatski undo u Google Sheetsu."
            result["method"] = "none"
        if error:
            result.update({"ok": False, "error": str(error)[:300]})
        return result

    if cap.driver == "api":
        if detail["method"] == "post_undo_endpoint" and callbacks.get("api_undo"):
            ok, note = callbacks["api_undo"](cfg, snapshot)
            result.update({"ok": bool(ok), "note": note})
            if not ok:
                result["error"] = note
            return result
        result["note"] = ("API cilj nema undo endpoint; lokalni statusi su vraćeni. "
                          "Postavi target_config.undo_endpoint za automatski undo.")
        return result

    result["note"] = cap.guidance + " Lokalni statusi su vraćeni."
    return result
