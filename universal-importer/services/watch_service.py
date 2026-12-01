"""Folder watcher for Universal Importer.

A daemon thread polls a configured folder for new files and forwards each new
file to ``Watcher.callback(path)`` exactly once.  Source files are never
moved, renamed or deleted.  Progress is logged with ``print``.

``config_getter()`` must return a dict with the keys ``enabled``, ``folder``,
``interval_sec`` (minimum 5 seconds), ``extensions`` and ``recursive``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

DEFAULT_EXTENSIONS = (".xlsx", ".xls", ".csv", ".tsv", ".pdf", ".txt")
MIN_INTERVAL_SEC = 5

# During a short warm-up right after start() we scan more often so files
# dropped into the folder immediately are picked up quickly.  Afterwards the
# configured interval applies.
_WARMUP_SEC = 2.5
_WARMUP_TICK_SEC = 0.25


class Watcher:
    """Poll a folder in the background and call ``callback`` for new files.

    ``processed`` contains the string paths of files already handed to the
    callback.  A signature ``(name, size, mtime_ns)`` is stored alongside it,
    so a file modified after import is recognised as changed and deliberately
    skipped instead of being imported a second time.
    """

    def __init__(self, config_getter: Callable[[], Mapping[str, Any] | None]) -> None:
        self.config_getter = config_getter
        self.callback: Callable[[str], None] | None = None
        self.processed: set[str] = set()
        self._signatures: dict[str, tuple[str, int, int]] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._disabled_notified = False

    @property
    def is_running(self) -> bool:
        """Whether the background polling thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Start the daemon polling thread (no-op if already running)."""
        if self.is_running:
            print("[Watcher] Already running.")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="universal-importer-watcher", daemon=True
        )
        self._thread.start()
        print(f"[Watcher] Started (polling interval >= {MIN_INTERVAL_SEC}s).")

    def stop(self) -> None:
        """Signal the polling thread to stop and wait briefly for it."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None
        print("[Watcher] Stopped.")

    def _config(self) -> Mapping[str, Any]:
        """Read configuration safely; an invalid getter disables polling."""
        try:
            config = self.config_getter()
        except Exception as exc:
            print(f"[Watcher] Could not read configuration: {exc}")
            return {}
        return config if isinstance(config, Mapping) else {}

    @staticmethod
    def _interval(config: Mapping[str, Any]) -> int:
        """Return the polling interval, clamped to at least 5 seconds."""
        try:
            value = int(config.get("interval_sec", MIN_INTERVAL_SEC))
        except (TypeError, ValueError):
            value = MIN_INTERVAL_SEC
        return max(MIN_INTERVAL_SEC, value)

    @staticmethod
    def _extensions(config: Mapping[str, Any]) -> tuple[str, ...]:
        """Normalise configured extensions to lowercase dotted strings."""
        raw = config.get("extensions", DEFAULT_EXTENSIONS)
        if isinstance(raw, str):
            raw = [raw]
        try:
            items = list(raw) if raw else []
        except TypeError:
            items = []
        if not items:
            items = list(DEFAULT_EXTENSIONS)
        extensions = []
        for item in items:
            extension = str(item).strip().lower()
            if not extension:
                continue
            extensions.append(extension if extension.startswith(".") else f".{extension}")
        return tuple(extensions) or tuple(DEFAULT_EXTENSIONS)

    @staticmethod
    def _signature(path: Path) -> tuple[str, int, int]:
        """Return the ``(name, size, mtime_ns)`` signature of a file."""
        stat = path.stat()
        return path.name, stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _candidates(folder: Path, recursive: bool) -> Iterator[Path]:
        """Yield files in ``folder`` (optionally including subfolders)."""
        if recursive:
            for root, dirs, files in os.walk(folder):
                dirs.sort()
                for name in sorted(files):
                    yield Path(root) / name
            return
        try:
            with os.scandir(folder) as entries:
                for entry in sorted(entries, key=lambda item: item.name):
                    if entry.is_file(follow_symlinks=False):
                        yield Path(entry.path)
        except OSError as exc:
            print(f"[Watcher] Cannot list folder {folder}: {exc}")

    def _poll_once(self) -> None:
        """Scan the folder once and forward any newly discovered files."""
        config = self._config()
        if not bool(config.get("enabled", False)):
            if not self._disabled_notified:
                print("[Watcher] Disabled; waiting for enabled=true.")
                self._disabled_notified = True
            return
        self._disabled_notified = False

        folder_value = str(config.get("folder") or "").strip()
        if not folder_value:
            print("[Watcher] No folder configured.")
            return
        folder = Path(folder_value).expanduser()
        if not folder.is_dir():
            print(f"[Watcher] Folder does not exist or is not a directory: {folder}")
            return

        extensions = self._extensions(config)
        recursive = bool(config.get("recursive", False))
        for path in self._candidates(folder, recursive):
            if not path.name.lower().endswith(extensions):
                continue
            try:
                signature = self._signature(path)
            except OSError as exc:
                print(f"[Watcher] Cannot inspect {path}: {exc}")
                continue

            key = str(path)
            with self._lock:
                already_processed = key in self.processed
                previous_signature = self._signatures.get(key)
            if already_processed:
                if previous_signature != signature:
                    print(
                        f"[Watcher] {path} changed since it was processed; "
                        "skipping to avoid a duplicate import."
                    )
                continue

            callback = self.callback
            if callback is None:
                print("[Watcher] No callback configured; nothing to do.")
                return
            try:
                callback(key)
            except Exception as exc:
                print(f"[Watcher] Callback failed for {path}: {exc}")
                continue  # retry on the next poll; do not mark as processed
            with self._lock:
                self.processed.add(key)
                self._signatures[key] = signature
            print(f"[Watcher] Processed {path}")

    def _run(self) -> None:
        """Thread body: poll immediately, then honour the configured interval."""
        warmup_until = time.monotonic() + _WARMUP_SEC
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as exc:
                print(f"[Watcher] Unexpected polling error: {exc}")
            delay = (
                _WARMUP_TICK_SEC
                if time.monotonic() < warmup_until
                else self._interval(self._config())
            )
            if self._stop_event.wait(delay):
                break
