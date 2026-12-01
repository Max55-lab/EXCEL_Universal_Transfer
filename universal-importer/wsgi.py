"""Production WSGI entry point for Universal Importer.

    python wsgi.py                     # Waitress (Flask dev server as fallback)
    gunicorn -w 4 -b 0.0.0.0:5000 wsgi:app

Importing this module exposes the Flask ``app`` object without starting the
scheduler, watcher or job queue. ``main()`` starts them under a database lease
via ``app.start_background_workers()``; gunicorn users should call the same
hook from a ``post_fork`` handler.
"""
from __future__ import annotations

import os

from app import app

__all__ = ["app", "main"]


def main() -> None:
    """Serve ``app`` with Waitress, falling back to Flask if it is missing."""
    host = os.environ.get("UI_HOST", "127.0.0.1")
    port = int(os.environ.get("UI_PORT", "5000"))

    # Start scheduler/watcher/queue under DB leases. Under gunicorn call the
    # same hook from a post_fork handler instead of main().
    import app as backend
    issues = backend.production_security_issues(host)
    if issues:
        message = "; ".join(issues)
        if os.environ.get("UI_STRICT_SECURITY", "0") == "1":
            raise SystemExit(f"[wsgi] Produkcijska sigurnosna provjera nije prošla: {message}")
        print(f"[wsgi] UPOZORENJE: {message}")
    backend.start_background_workers()

    try:
        from waitress import serve
    except ImportError:
        print("[wsgi] waitress nije dostupan — koristim Flask server.")
        app.run(host=host, port=port, debug=False, threaded=True)
        return

    # Waitress is single-process and thread-based; UI_WORKERS is a gunicorn
    # concept, so use UI_THREADS (or 2x UI_WORKERS as a sensible default).
    try:
        threads = int(os.environ.get("UI_THREADS") or max(4, 2 * int(os.environ.get("UI_WORKERS", "2"))))
    except ValueError:
        threads = 8
    print(f"[wsgi] waitress na {host}:{port} ({threads} threadova)")
    serve(app, host=host, port=port, threads=max(1, threads))


if __name__ == "__main__":
    main()
