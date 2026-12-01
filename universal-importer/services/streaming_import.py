"""Streaming readers for large tabular imports.

The readers in this module never materialise a whole workbook, CSV file or PDF
in memory. They yield bounded batches of dictionaries, so callers can feed an
import pipeline (review, validation, SQLite staging) with constant memory.

Records use the same shape as ``app.parse_table``: empty values are omitted and
a sequential ``source_row`` counter is added to every emitted row. Values are
not coerced to a domain type; native spreadsheet numbers stay numeric and
dates become ``YYYY-MM-DD`` strings, as in the rest of the application.
"""

from __future__ import annotations

import csv
import io
import itertools
import os
import re
import sqlite3
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator, Sequence

from openpyxl import load_workbook
from pypdf import PdfReader

from services import pdf_import

Row = dict[str, Any]
Batch = list[Row]

_DEFAULT_ENCODING = "utf-8-sig"
_SNIFF_DELIMITERS = ",;\t|"
_SNIFF_CHARS = 2000
_HEADER_LOOKAHEAD = 20
_PDF_HEADER_PAGES = 5
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DIMENSION = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?dimension\b[^>]*\bref=\"([^\"]+)\"")
_ROW_TAG = re.compile(r"<row[\s>]")


def _batch_size(batch_size: int) -> int:
    """Validate and normalise a batch size."""
    try:
        size = int(batch_size)
    except (TypeError, ValueError) as exc:
        raise ValueError("batch_size must be a positive integer") from exc
    if size < 1:
        raise ValueError("batch_size must be a positive integer")
    return size


def _empty(value: Any) -> bool:
    """True for values treated as missing by ``app.parse_table``."""
    return value is None or value == ""


def _normalize(value: Any) -> Any:
    """Match the app's value normalisation (dates to ISO, numbers untouched)."""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    return value


def _with_source_row(row: Row, number: int) -> Row:
    """Return a copy of ``row`` with the sequential source row number."""
    result = dict(row)
    result["source_row"] = number
    return result


def _records_from_rows(raw_rows: Iterable[list[Any]], size: int) -> Iterator[Batch]:
    """Turn raw cell rows into batches, skipping notes and empty rows."""
    lookahead = list(itertools.islice(raw_rows, _HEADER_LOOKAHEAD))
    header_idx: int | None = None
    for idx, raw in enumerate(lookahead):
        if sum(1 for value in raw if not _empty(value)) >= 2:
            header_idx = idx
            break
    if header_idx is None:
        return

    headers: list[str] = []
    for idx, value in enumerate(lookahead[header_idx]):
        text = "" if _empty(value) else str(value).strip()
        headers.append(text or f"stupac_{idx + 1}")

    source = itertools.chain(lookahead[header_idx + 1:], raw_rows)
    counter = 0
    batch: Batch = []
    for raw in source:
        if not raw or all(_empty(value) for value in raw):
            continue
        record: Row = {}
        for idx, header in enumerate(headers):
            if idx >= len(raw):
                break
            value = raw[idx]
            if not _empty(value):
                record[header] = value
        if not record:
            continue
        counter += 1
        batch.append(_with_source_row(record, counter))
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _xlsx_values(row: Sequence[Any]) -> list[Any]:
    """Map spreadsheet cells by column address, tolerating sparse/merged rows."""
    values: list[Any] = []
    for position, cell in enumerate(row):
        column = getattr(cell, "column", None)
        try:
            index = int(column) - 1 if column else position
        except (TypeError, ValueError):
            index = position
        if index < 0:
            index = position
        value = _normalize(getattr(cell, "value", cell))
        if index < len(values):
            values[index] = value
        else:
            values.extend([None] * (index - len(values)))
            values.append(value)
    return values


def iter_xlsx_rows(
    path_or_fileobj: str | Path | BinaryIO,
    sheet: str | None = None,
    batch_size: int = 1000,
) -> Iterator[Batch]:
    """Yield batches of rows from an XLSX/XLSM sheet in read-only mode.

    The workbook is opened with ``read_only=True, data_only=True`` and closed
    when the generator is exhausted or closed. Blank header cells (including
    merged header continuations) get the fallback name ``stupac_N``.
    """
    size = _batch_size(batch_size)
    workbook = load_workbook(path_or_fileobj, read_only=True, data_only=True)
    try:
        names = list(workbook.sheetnames)
        if not names:
            return
        worksheet = workbook[sheet] if sheet and sheet in names else workbook[names[0]]
        raw_rows = (_xlsx_values(row) for row in worksheet.iter_rows())
        yield from _records_from_rows(raw_rows, size)
    finally:
        close = getattr(workbook, "close", None)
        if close is not None:
            close()


def _text_lines(path_or_fileobj: Any, encoding: str) -> Iterator[str]:
    """Yield text lines without taking ownership of a caller's stream."""
    if isinstance(path_or_fileobj, (bytes, bytearray, memoryview)):
        path_or_fileobj = io.BytesIO(bytes(path_or_fileobj))
    if isinstance(path_or_fileobj, (str, os.PathLike)):
        with open(path_or_fileobj, "r", encoding=encoding, errors="replace", newline="") as handle:
            yield from handle
        return

    first = path_or_fileobj.readline()
    if not first:
        return
    if isinstance(first, bytes):
        wrapper = io.TextIOWrapper(
            path_or_fileobj, encoding=encoding, errors="replace", newline=""
        )
        try:
            yield first.decode(encoding, errors="replace")
            yield from wrapper
        finally:
            # Keep the caller's binary stream usable after the generator ends.
            try:
                wrapper.detach()
            except (ValueError, OSError):
                pass
    else:
        yield first
        yield from path_or_fileobj


def iter_csv_rows(
    path_or_fileobj: str | Path | BinaryIO,
    encoding: str | None = None,
    delimiter: str | None = None,
    batch_size: int = 1000,
) -> Iterator[Batch]:
    """Yield batches from CSV/TSV text using sniffing with a safe fallback.

    Only a small prefix is buffered for dialect detection. ``encoding``
    defaults to ``utf-8-sig`` (matching the upload path in ``app.py``) and
    undecodable bytes are replaced rather than raising.
    """
    size = _batch_size(batch_size)
    lines = _text_lines(path_or_fileobj, encoding or _DEFAULT_ENCODING)
    sample_lines: list[str] = []
    sample_length = 0
    for line in lines:
        sample_lines.append(line)
        sample_length += len(line)
        if sample_length >= _SNIFF_CHARS or len(sample_lines) >= _HEADER_LOOKAHEAD:
            break

    source = itertools.chain(sample_lines, lines)
    if delimiter:
        reader = csv.reader(source, delimiter=delimiter)
    else:
        try:
            dialect = csv.Sniffer().sniff("".join(sample_lines), delimiters=_SNIFF_DELIMITERS)
        except csv.Error:
            dialect = csv.excel
        reader = csv.reader(source, dialect)

    try:
        yield from _records_from_rows(reader, size)
    finally:
        close = getattr(lines, "close", None)
        if close is not None:
            close()


def _remaining_page_lines(reader: PdfReader, skip: int) -> Iterator[list[str]]:
    """Yield lines of pages not covered by the header sample."""
    for index, page in enumerate(reader.pages):
        if index >= skip:
            yield pdf_import._page_lines(page)


def _positional_batches(lines: Iterable[list[str]], size: int) -> Iterator[Batch]:
    """Batch PDF lines without a detectable header into positional columns."""
    counter = 0
    batch: Batch = []
    for page_lines in lines:
        for line in page_lines:
            if pdf_import._is_skippable(line, ()):
                continue
            texts = [cell[2].strip() for cell in pdf_import._cells(line)]
            if not texts:
                continue
            record = {f"Stupac {idx + 1}": text for idx, text in enumerate(texts)}
            counter += 1
            batch.append(_with_source_row(record, counter))
            if len(batch) >= size:
                yield batch
                batch = []
    if batch:
        yield batch


def _all_pdf_bytes(path_or_fileobj: Any) -> bytes:
    """Fallback for environments where pdf_import helpers are unavailable."""
    if isinstance(path_or_fileobj, (bytes, bytearray, memoryview)):
        return bytes(path_or_fileobj)
    if isinstance(path_or_fileobj, (str, os.PathLike)):
        return Path(path_or_fileobj).read_bytes()
    position = path_or_fileobj.tell() if hasattr(path_or_fileobj, "tell") else None
    data = path_or_fileobj.read()
    if position is not None and hasattr(path_or_fileobj, "seek"):
        path_or_fileobj.seek(position)
    return data


def iter_pdf_rows(path_or_fileobj: str | Path | BinaryIO, batch_size: int = 1000) -> Iterator[Batch]:
    """Yield batches of table rows from a PDF, one page at a time.

    Layout detection, header matching and column assignment are reused from
    ``services.pdf_import``. Only a small page sample is kept for header
    discovery; if the helpers change or are missing, the module falls back to
    ``pdf_import.parse_pdf``.
    """
    size = _batch_size(batch_size)
    helpers = ("_page_lines", "_find_header", "_cells", "_signature", "_is_skippable",
               "_assign", "_boundaries", "_is_data_row", "_merge")
    if not all(hasattr(pdf_import, name) for name in helpers):
        records = pdf_import.parse_pdf(_all_pdf_bytes(path_or_fileobj))
        for start in range(0, len(records), size):
            yield [
                _with_source_row(record, start + idx + 1)
                for idx, record in enumerate(records[start:start + size])
            ]
        return

    if isinstance(path_or_fileobj, (bytes, bytearray, memoryview)):
        path_or_fileobj = io.BytesIO(bytes(path_or_fileobj))
    reader = PdfReader(path_or_fileobj)
    try:
        sample: list[list[str]] = []
        for page in reader.pages:
            if len(sample) >= _PDF_HEADER_PAGES:
                break
            sample.append(pdf_import._page_lines(page))

        lines = itertools.chain(sample, _remaining_page_lines(reader, len(sample)))
        header = pdf_import._find_header(sample) if sample else None
        if header is None:
            yield from _positional_batches(lines, size)
            return

        signature, header_cells, header_signatures = header
        headers = [cell[2].strip() for cell in header_cells]
        bounds = pdf_import._boundaries(header_cells)
        pending: list[Row] = []
        previous: Row | None = None
        ready: Batch = []
        counter = 0

        for page_lines in lines:
            for line in page_lines:
                cells = pdf_import._cells(line)
                line_signature = pdf_import._signature([cell[2] for cell in cells])
                if line_signature == signature:
                    # Repeated headers can use slightly different spacing.
                    bounds = pdf_import._boundaries(cells)
                    continue
                if line_signature in header_signatures or pdf_import._is_skippable(line, signature):
                    continue
                row = pdf_import._assign(line, headers, bounds)
                filled = sum(1 for value in row.values() if value)
                if not filled:
                    continue
                if pdf_import._is_data_row(row, headers, filled):
                    for continuation in pending:
                        pdf_import._merge(row, continuation, headers, prepend=True)
                    pending.clear()
                    if previous is not None:
                        counter += 1
                        ready.append(_with_source_row(previous, counter))
                    previous = row
                    if len(ready) >= size:
                        yield ready
                        ready = []
                elif previous is not None:
                    # Wrapped text belongs to the row held back for merging.
                    pdf_import._merge(previous, row, headers)
                else:
                    pending.append(row)

        if previous is not None:
            counter += 1
            ready.append(_with_source_row(previous, counter))
        if ready:
            yield ready
    finally:
        close = getattr(reader, "close", None)
        if close is not None:
            close()


def iter_table_rows(path_or_fileobj: Any, filename: str, **kwargs: Any) -> Iterator[Batch]:
    """Dispatch to the parser matching ``filename``'s extension.

    Supported extensions: ``.xlsx``, ``.xlsm``, ``.csv``, ``.tsv``, ``.txt``
    and ``.pdf``. Relevant keyword arguments are ``sheet``, ``encoding``,
    ``delimiter`` and ``batch_size``; unrelated ones are ignored so callers can
    pass one shared options dictionary for every format.
    """
    lower = str(filename).lower()
    size = kwargs.pop("batch_size", 1000)
    sheet = kwargs.pop("sheet", None)
    encoding = kwargs.pop("encoding", None)
    delimiter = kwargs.pop("delimiter", None)

    if lower.endswith((".xlsx", ".xlsm")):
        return iter_xlsx_rows(path_or_fileobj, sheet=sheet, batch_size=size)
    if lower.endswith(".pdf"):
        return iter_pdf_rows(path_or_fileobj, batch_size=size)
    if lower.endswith(".tsv"):
        return iter_csv_rows(
            path_or_fileobj, encoding=encoding, delimiter=delimiter or "\t", batch_size=size
        )
    if lower.endswith((".csv", ".txt")):
        return iter_csv_rows(
            path_or_fileobj, encoding=encoding, delimiter=delimiter, batch_size=size
        )
    raise ValueError(f"Unsupported file type: {filename!r}")


def _identifier(value: Any, label: str) -> str:
    """Validate an SQL identifier against a strict whitelist."""
    name = str(value)
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"Invalid {label} identifier: {name!r}")
    return name


def _sqlite_value(value: Any) -> Any:
    """Convert uncommon Python values into SQLite-bindable ones."""
    if isinstance(value, bool):
        return int(value)
    if value is None or isinstance(value, (int, float, str, bytes)):
        return value
    return str(value)


def stream_to_sqlite(
    rows_iterable: Iterable[Any],
    db_path: str | Path,
    table: str,
    columns: Sequence[str],
    batch_size: int = 1000,
    on_progress: Any = None,
) -> int:
    """Insert streaming rows (batches or single dicts) into SQLite.

    Table and column names are validated with a strict regex and quoted;
    values are always bound as parameters. Each batch is committed on its own
    transaction and the number of inserted rows is returned.
    """
    size = _batch_size(batch_size)
    safe_table = _identifier(table, "table")
    safe_columns = [_identifier(column, "column") for column in columns]
    if not safe_columns:
        raise ValueError("At least one column is required")
    if len(set(safe_columns)) != len(safe_columns):
        raise ValueError("Duplicate column identifiers are not allowed")

    db_path = Path(db_path)
    if db_path.parent and str(db_path.parent) != ".":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    column_sql = ", ".join(f'"{column}" TEXT' for column in safe_columns)
    placeholders = ", ".join("?" for _ in safe_columns)
    quoted_columns = ", ".join(f'"{column}"' for column in safe_columns)
    insert_sql = f'INSERT INTO "{safe_table}" ({quoted_columns}) VALUES ({placeholders})'

    connection = sqlite3.connect(db_path)
    count = 0
    pending: Batch = []
    try:
        connection.execute(f'CREATE TABLE IF NOT EXISTS "{safe_table}" ({column_sql})')
        for item in rows_iterable:
            if isinstance(item, dict):
                incoming = [item]
            elif isinstance(item, (list, tuple)):
                incoming = list(item)
            else:
                raise TypeError("rows_iterable must yield dict rows or batches of dict rows")
            pending.extend(incoming)
            if len(pending) < size:
                continue
            with connection:
                connection.executemany(
                    insert_sql,
                    [[_sqlite_value(row.get(column)) for column in safe_columns] for row in pending],
                )
            count += len(pending)
            pending = []
            if on_progress is not None:
                on_progress(count)
        if pending:
            with connection:
                connection.executemany(
                    insert_sql,
                    [[_sqlite_value(row.get(column)) for column in safe_columns] for row in pending],
                )
            count += len(pending)
            pending = []
            if on_progress is not None:
                on_progress(count)
    finally:
        connection.close()
    return count


def estimate_row_count(path: str | Path | BinaryIO, filename: str) -> int:
    """Cheaply estimate data rows (header excluded) without a full parse.

    XLSX/XLSM uses the worksheet dimension from the ZIP XML; CSV/TSV/TXT
    counts lines. The result is an estimate because blank and wrapped rows
    are not filtered here.
    """
    lower = str(filename).lower()
    if isinstance(path, (bytes, bytearray, memoryview)):
        path = io.BytesIO(bytes(path))

    if lower.endswith((".xlsx", ".xlsm")):
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            target = "xl/worksheets/sheet1.xml"
            if target not in names:
                candidates = sorted(
                    name for name in names
                    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
                )
                if not candidates:
                    return 0
                target = candidates[0]
            with archive.open(target) as handle:
                head = handle.read(8192).decode("utf-8", errors="replace")
            match = _DIMENSION.search(head)
            if match is not None:
                end = match.group(1).replace("$", "").split(":")[-1]
                digits = re.search(r"(\d+)$", end)
                if digits is not None:
                    return max(0, int(digits.group(1)) - 1)
            # No dimension element: count row tags in streaming chunks.
            total = 0
            tail = ""
            with archive.open(target) as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    text = tail + chunk.decode("utf-8", errors="replace")
                    total += len(_ROW_TAG.findall(text))
                    tail = text[-10:]
            return max(0, total - 1)

    if lower.endswith((".csv", ".tsv", ".txt")):
        if hasattr(path, "read"):
            position = path.tell() if hasattr(path, "tell") else None
            count = sum(1 for _ in path)
            if position is not None and hasattr(path, "seek"):
                path.seek(position)
            return max(0, count - 1)
        with open(path, "rb") as handle:
            return max(0, sum(1 for _ in handle) - 1)

    raise ValueError(f"Unsupported file type: {filename!r}")
