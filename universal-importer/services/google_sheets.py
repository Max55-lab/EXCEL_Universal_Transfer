"""Generički Google Sheets konektor za Universal Importer.

HTTP radimo isključivo preko stdlib ``urllib.request`` (kao i ostatak aplikacije).
Podržana su dva oblika credentialsa:

1. sirovi OAuth pristupni token koji počinje s ``ya29.`` — koristi se direktno,
   bez mrežnog poziva;
2. JSON servisnog računa — lokalno složimo RS256 JWT i pošaljemo ga na token
   endpoint u zamjenu za pristupni token.

``cryptography`` uvozimo lijeno, unutar access_token(), tako da se ovaj modul
može učitati i kada paket još nije instaliran.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
DEFAULT_TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = "https://www.googleapis.com/auth/spreadsheets"

_ID_U_URL = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_ID_SAM = re.compile(r"[A-Za-z0-9_-]+")


# ---------------------------------------------------------------------------
# Pomoćne funkcije
# ---------------------------------------------------------------------------

def _otisak(value: str) -> str:
    """Kratki otisak tajne za poruku greške — bez otkrivanja samog ključa."""
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:8]


def _b64url(data: bytes) -> str:
    """Base64url bez '=' znakova, kako JWT očekuje."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _http_error(status: int, raw: str) -> str:
    """Googleov JSON error pretvaramo u kratku poruku na hrvatskom."""
    poruka = ""
    try:
        podaci = json.loads(raw)
        if isinstance(podaci, dict):
            err = podaci.get("error")
            if isinstance(err, dict):
                poruka = str(err.get("message") or "")
            elif isinstance(err, str):
                poruka = str(podaci.get("error_description") or err)
    except (json.JSONDecodeError, TypeError):
        poruka = ""
    if not poruka:
        poruka = raw.strip().replace("\n", " ")[:200]
    return f"Google API greška (HTTP {status}): {poruka}"


def _http(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict[str, Any] | None = None,
    form: bool = False,
    timeout: int = 20,
) -> tuple[Any, str]:
    """Jednostavan HTTP poziv; vraća (parsirani odgovor, greška)."""
    data: bytes | None = None
    headers: dict[str, str] = {"User-Agent": "Universal-Importer/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        if form:
            data = urllib.parse.urlencode(payload).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        # HTTPError je podklasa URLError pa ga moramo hvatrati prije nje.
        try:
            tijelo = exc.read().decode("utf-8", "replace")
        except OSError:
            tijelo = ""
        return None, _http_error(exc.code, tijelo)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, f"Mrežna greška pri pristupu Google API-ju: {exc}"

    if not raw.strip():
        return {}, ""
    try:
        return json.loads(raw), ""
    except json.JSONDecodeError:
        return None, "Google API je vratio neispravan JSON odgovor."


def _api_base(config: dict) -> str:
    return str(config.get("api_base") or DEFAULT_API_BASE).strip().rstrip("/")


def _range(config: dict) -> str:
    """A1 raspon iz konfiguracije; podrazumijevano čitamo prvi redak."""
    sheet = str(config.get("sheet") or "").strip()
    if not sheet:
        return "A1:ZZ1"
    # Već je zadan puni raspon ili navodnik — ne diramo ga.
    if "!" in sheet or ":" in sheet or sheet.startswith("'"):
        return sheet
    # Razmaci, navodnici i nestandardni znakovi zahtijevaju navodnike u A1.
    if any(ch.isspace() for ch in sheet) or not sheet.isascii():
        return "'" + sheet.replace("'", "''") + "'"
    return sheet


def _values_url(
    config: dict,
    spreadsheet_id: str,
    *,
    suffix: str = "",
    query: str = "",
) -> str:
    sid = spreadsheet_id_from(str(spreadsheet_id)) or str(spreadsheet_id).strip()
    url = (
        f"{_api_base(config)}/{urllib.parse.quote(sid, safe='')}"
        f"/values/{urllib.parse.quote(_range(config), safe='')}{suffix}"
    )
    return f"{url}?{query}" if query else url


def _as_cell(value: Any) -> str:
    """Ćelija šaljemo kao tekst jer koristimo valueInputOption=USER_ENTERED."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _effective_header(
    header: list[str],
    rows: list[dict],
    out_header: list[str] | None = None,
) -> tuple[list[str], str]:
    """Koristi zadano zaglavlje ili izvedi uniju ključeva po redu pojavljivanja."""
    if header:
        effective = [str(name) for name in header]
    else:
        effective = []
        for row in rows:
            if not isinstance(row, dict):
                return [], "Svaki redak mora biti rječnik (dict)."
            for key in row:
                name = str(key)
                if name not in effective:
                    effective.append(name)
    if out_header is not None:
        # Upis u postojeći list (ne zamjena reference) da pozivatelj dobije
        # izvedeno zaglavlje i kada je prazno.
        out_header[:] = effective
    return effective, ""


def _values_from_rows(header: list[str], rows: list[dict]) -> tuple[list[list[str]], str]:
    values: list[list[str]] = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            return [], f"{index}. redak nije rječnik (dict)."
        # Nedostajući ključ → prazna ćelija, redoslijed prati zaglavlje.
        values.append([_as_cell(row.get(name, "")) for name in header])
    return values, ""


# ---------------------------------------------------------------------------
# Javni API
# ---------------------------------------------------------------------------

def spreadsheet_id_from(value: str) -> str:
    """Iz pune Google Sheets URL adrese ili sirovog ID-a vraća ID tablice."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    match = _ID_U_URL.search(text)
    if match:
        return match.group(1)
    if _ID_SAM.fullmatch(text):
        return text
    return ""


def access_token(
    credentials: str,
    api_base_token: str = DEFAULT_TOKEN_URL,
) -> tuple[str, str]:
    """Vraća (token, greška) iz sirovog tokena ili JSON-a servisnog računa."""
    if isinstance(credentials, dict):
        podaci: Any = credentials
        tekst = ""
    elif isinstance(credentials, (str, bytes, bytearray)):
        tekst = (
            credentials.decode("utf-8", "replace")
            if isinstance(credentials, (bytes, bytearray))
            else credentials.strip()
        )
        # 1. već imamo pristupni token — bez ikakvog mrežnog poziva.
        if tekst.startswith("ya29."):
            return tekst.strip(), ""
        podaci = None
        try:
            podaci = json.loads(tekst)
        except (json.JSONDecodeError, TypeError):
            return "", (
                "Neispravni credentials: očekivani su OAuth token (ya29...) "
                f"ili JSON servisnog računa (otisak: {_otisak(tekst)})."
            )
    else:
        return "", "Neispravni credentials: očekivan je tekst ili rječnik."

    if not isinstance(podaci, dict):
        return "", "Neispravni credentials: JSON mora biti objekt."

    client_email = str(podaci.get("client_email") or "").strip()
    private_key = podaci.get("private_key")
    if not client_email or not isinstance(private_key, str) or not private_key.strip():
        return "", (
            "Nedostaje client_email ili private_key u JSON-u servisnog računa "
            "(otisak: " + _otisak(tekst or json.dumps(podaci, sort_keys=True)) + ")."
        )

    # Lijeni uvoz: modul se učitava i bez cryptography, a korisnik dobiva
    # jasnu uputu umjesto ImportErrora.
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError:
        return "", "Instaliraj cryptography: pip install cryptography"

    try:
        key = serialization.load_pem_private_key(
            private_key.encode("utf-8"), password=None
        )
        if not isinstance(key, rsa.RSAPrivateKey):
            return "", "Privatni ključ nije RSA ključ (očekivan je RS256)."
    except (TypeError, ValueError) as exc:
        return "", f"Neispravan privatni ključ u JSON-u servisnog računa: {exc}"
    except Exception as exc:  # cryptography zna bacati i vlastite iznimke
        return "", f"Ne mogu učitati privatni ključ: {exc}"

    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
    claims = _b64url(
        json.dumps(
            {
                "iss": client_email,
                "scope": SCOPES,
                "aud": api_base_token,
                "iat": now,
                "exp": now + 3600,
            }
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}"
    try:
        signature = key.sign(
            signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
        )
    except Exception as exc:
        return "", f"Ne mogu potpisati JWT privatnim ključem: {exc}"
    jwt = f"{signing_input}.{_b64url(signature)}"

    odgovor, greška = _http(
        str(api_base_token),
        method="POST",
        payload={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt,
        },
        form=True,
    )
    if greška:
        return "", f"Ne mogu dobiti pristupni token: {greška}"
    if not isinstance(odgovor, dict):
        return "", "Token endpoint nije vratio očekivani JSON objekt."
    token = str(odgovor.get("access_token") or "").strip()
    if not token:
        return "", "Token endpoint nije vratio access_token."
    return token, ""


def read_header(config: dict, token: str) -> tuple[list[str], str]:
    """Vraća prvi redak tablice kao listu tekstualnih vrijednosti."""
    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if not sid:
        return [], "Nedostaje valjani ID tablice (spreadsheet_id)."

    odgovor, greška = _http(_values_url(config, sid), token=token)
    if greška:
        return [], greška
    if not isinstance(odgovor, dict):
        return [], "Neočekivani odgovor Google Sheets API-ja pri čitanju zaglavlja."

    redovi = odgovor.get("values")
    if not isinstance(redovi, list) or not redovi or not isinstance(redovi[0], list):
        return [], "Tablica nema podataka u prvom retku (nema zaglavlja)."
    return [_as_cell(ćelija) for ćelija in redovi[0]], ""


def append_rows(
    config: dict,
    token: str,
    header: list[str],
    rows: list[dict],
    out_header: list[str] | None = None,
    write_header_if_missing: bool = False,
) -> tuple[int, str]:
    """Dodaje redove tablice; vrijednosti su poredane prema ``header``.

    Ako je ``header`` prazan, izvodi se unija ključeva redaka po redu
    pojavljivanja i upisuje u ``out_header`` (ako je proslijeđen). Uz
    ``write_header_if_missing`` izvedeno zaglavlje upisuje se kao prvi redak
    prije podataka — korisno za prazan Google Sheets list.
    """
    effective, greška = _effective_header(list(header or []), list(rows or []), out_header)
    if greška:
        return 0, greška
    if not effective:
        return 0, "Nema zaglavlja ni ključeva u redcima — nema što dodati."

    values, greška = _values_from_rows(effective, list(rows or []))
    if greška:
        return 0, greška
    if not values:
        return 0, ""

    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if not sid:
        return 0, "Nedostaje valjani ID tablice (spreadsheet_id)."

    url = _values_url(
        config,
        sid,
        suffix=":append",
        query="valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
    )
    if write_header_if_missing and not header:
        head_response, greška = _http(url, method="POST", token=token, payload={"values": [effective]})
        if greška:
            return 0, greška
        if not isinstance(head_response, dict):
            return 0, "Neočekivani odgovor Google Sheets API-ja pri upisu zaglavlja."
    odgovor, greška = _http(url, method="POST", token=token, payload={"values": values})
    if greška:
        return 0, greška
    if not isinstance(odgovor, dict):
        return 0, "Neočekivani odgovor Google Sheets API-ja pri dodavanju redaka."
    return len(values), ""


def write_document(
    config: dict,
    token: str,
    header: list[str],
    rows: list[dict],
    title: str = "",
) -> tuple[str, str]:
    """Stvara novu tablicu i upisuje zaglavlje i retke; vraća URL nove tablice."""
    effective, greška = _effective_header(list(header or []), list(rows or []))
    if greška:
        return "", greška
    values, greška = _values_from_rows(effective, list(rows or []))
    if greška:
        return "", greška

    naziv = str(title or config.get("title") or "Uvezeno iz Universal Importera")
    payload: dict[str, Any] = {"properties": {"title": naziv}}
    sheet = str(config.get("sheet") or "").strip()
    if sheet and "!" not in sheet and ":" not in sheet:
        # Novi dokument dobiva isti list pa kasniji pozivi koriste isti raspon.
        payload["sheets"] = [{"properties": {"title": sheet.replace("'", "''")}}]

    odgovor, greška = _http(_api_base(config), method="POST", token=token, payload=payload)
    if greška:
        return "", f"Ne mogu stvoriti novu tablicu: {greška}"
    if not isinstance(odgovor, dict):
        return "", "Neočekivani odgovor pri stvaranju nove tablice."
    sid = spreadsheet_id_from(str(odgovor.get("spreadsheetId") or ""))
    if not sid:
        return "", "Google nije vratio ID novostvorene tablice."

    url = _values_url(
        config, sid, query="valueInputOption=USER_ENTERED"
    )
    sve_vrijednosti = ([effective] if effective else []) + values
    _, greška = _http(
        url,
        method="PUT",
        token=token,
        payload={"values": sve_vrijednosti},
    )
    if greška:
        # Dokument je stvoren — vraćamo ga kako korisnik ne bi izgubio pristup.
        return f"https://docs.google.com/spreadsheets/d/{sid}/edit", (
            f"Tablica je stvorena, ali upis nije uspio: {greška}"
        )
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit", ""


def _data_range(config: dict, start_row: int, end_row: int) -> str:
    """A1 raspon podatkovnih redaka za zadani list (bez zaglavlja)."""
    sheet = str(config.get("sheet") or "").strip()
    prefix = ""
    if sheet and "!" not in sheet and ":" not in sheet:
        if any(ch.isspace() for ch in sheet) or not sheet.isascii():
            prefix = "'" + sheet.replace("'", "''") + "'!"
        else:
            prefix = sheet + "!"
    elif "!" in sheet:
        prefix = sheet.split("!", 1)[0] + "!"
    return f"{prefix}A{start_row}:ZZ{end_row}"


def read_rows(
    config: dict,
    token: str,
    max_rows: int = 10000,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Čita cijeli list kao (zaglavlje, redovi, greška)."""
    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if not sid:
        return [], [], "Nedostaje valjani ID tablice (spreadsheet_id)."
    url = (
        f"{_api_base(config)}/{urllib.parse.quote(sid, safe='')}"
        f"/values/{urllib.parse.quote(_data_range(config, 1, max_rows), safe='')}"
        "?valueRenderOption=UNFORMATTED_VALUE"
    )
    odgovor, greška = _http(url, token=token)
    if greška:
        return [], [], greška
    if not isinstance(odgovor, dict):
        return [], [], "Neočekivani odgovor Google Sheets API-ja pri čitanju redaka."
    raw_rows = odgovor.get("values")
    if not isinstance(raw_rows, list) or not raw_rows:
        return [], [], ""
    header = [_as_cell(c) for c in raw_rows[0]]
    rows: list[dict[str, Any]] = []
    for raw in raw_rows[1:]:
        if not isinstance(raw, list):
            continue
        rows.append({header[i]: raw[i] for i in range(min(len(header), len(raw)))})
    return header, rows, ""


def upsert_rows(
    config: dict,
    token: str,
    key_field: str,
    rows: list[dict],
    write_header_if_missing: bool = True,
) -> tuple[int, int, str]:
    """Ažurira postojeće retke po ključu, a nove dodaje na kraj.

    Vraća (broj_dodanih, broj_ažuriranih, greška).
    """
    key_field = str(key_field or "").strip()
    if not key_field:
        return 0, 0, "Nedostaje ključno polje za update/upsert."
    header, existing, greška = read_rows(config, token)
    if greška:
        return 0, 0, greška
    if not header:
        effective, greška = _effective_header([], list(rows or []), header)
        if greška or not effective:
            return 0, 0, greška or "Nema zaglavlja ni ključeva u redcima."
        header = effective
    if key_field not in header:
        header = [key_field] + [h for h in header if h != key_field]

    index: dict[str, int] = {}
    for pos, row in enumerate(existing, start=2):
        value = str(row.get(key_field, "")).strip()
        if value:
            index[value] = pos

    updates: list[dict[str, Any]] = []
    additions: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get(key_field, "")).strip()
        line = [_as_cell(row.get(h, "")) for h in header]
        if key and key in index:
            updates.append({
                "range": _data_range(config, index[key], index[key]),
                "values": [line],
            })
        else:
            additions.append(row)

    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if updates:
        url = (
            f"{_api_base(config)}/{urllib.parse.quote(sid, safe='')}"
            "/values:batchUpdate"
        )
        _, greška = _http(url, method="POST", token=token,
                          payload={"valueInputOption": "USER_ENTERED", "data": updates})
        if greška:
            return 0, 0, greška

    created = 0
    if additions:
        created, greška = append_rows(
            config, token, header, additions,
            write_header_if_missing=write_header_if_missing and not existing,
        )
        if greška:
            return created, len(updates), greška
    return created, len(updates), ""


def clear_range(
    config: dict,
    token: str,
    start_row: int,
    end_row: int,
) -> str:
    """Briše vrijednosti iz raspona (koristi se za undo dodanih redaka)."""
    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if not sid:
        return "Nedostaje valjani ID tablice (spreadsheet_id)."
    url = (
        f"{_api_base(config)}/{urllib.parse.quote(sid, safe='')}"
        f"/values/{urllib.parse.quote(_data_range(config, start_row, end_row), safe='')}:clear"
    )
    _, greška = _http(url, method="POST", token=token, payload={})
    return greška


def delete_spreadsheet(config: dict, token: str) -> str:
    """Briše cijelu tablicu (undo za 'nova tablica'). Treba Drive scope."""
    sid = spreadsheet_id_from(str(config.get("spreadsheet_id") or ""))
    if not sid:
        return "Nedostaje valjani ID tablice (spreadsheet_id)."
    drive_base = str(config.get("drive_api_base") or "https://www.googleapis.com/drive/v3").rstrip("/")
    url = f"{drive_base}/files/{urllib.parse.quote(sid, safe='')}"
    _, greška = _http(url, method="DELETE", token=token)
    return greška


def test_connector(
    credentials: str,
    config: dict,
    api_base_token: str = DEFAULT_TOKEN_URL,
) -> dict[str, Any]:
    """Provjera konekcije: dohvaćanje tokena i čitanje zaglavlja."""
    token, greška = access_token(credentials, api_base_token)
    if greška:
        return {"ok": False, "token_ok": False, "header": [], "error": greška}
    header, greška = read_header(config, token)
    if greška:
        return {"ok": False, "token_ok": True, "header": [], "error": greška}
    return {
        "ok": True,
        "token_ok": True,
        "header": header,
        "error": "",
    }
