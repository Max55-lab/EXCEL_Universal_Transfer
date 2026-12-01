# ---------------------------------------------------------------------------
# Universal Importer - container image
#
# wsgi.py reads UI_HOST / UI_PORT (defaults 127.0.0.1:5000). This image sets
# UI_HOST=0.0.0.0 so the published port is reachable from the host; local runs
# without Docker keep the safe loopback default. Production serving uses
# waitress via `python wsgi.py` (no Flask development server).
# ---------------------------------------------------------------------------
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UI_HOST=0.0.0.0

WORKDIR /app

# requirements.txt marks pywin32/comtypes as Windows-only, so the Desktop
# Agent dependencies are skipped on this Linux image.
COPY requirements.txt ./
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

# Non-root runtime user. /app/data is a named volume in docker-compose.yml;
# Docker seeds a fresh volume from the image directory, keeping this ownership.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

COPY --chown=appuser:appuser . .
RUN chmod +x /app/docker-entrypoint.sh

USER appuser

EXPOSE 5000

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python", "wsgi.py"]
