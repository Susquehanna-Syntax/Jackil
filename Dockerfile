# ── Builder: wheels only ─────────────────────────────────────────────────────
# Every pinned dependency ships a manylinux wheel for 3.12 (see the
# xmlsec/lxml note in requirements.txt), so no apt packages and no compiler
# are needed here — and nothing from this stage's toolchain reaches the
# runtime image.
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

COPY requirements-lock.txt .
RUN pip install --only-binary=:all: --require-hashes -r requirements-lock.txt

# ── Runtime: no compiler, runs as non-root ───────────────────────────────────
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

# pg_dump, pg_restore and psql, for manage.py backup and restore_backup.
RUN apt-get update && \
    apt-get install -y --no-install-recommends postgresql-client && \
    rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid 10001 jackil && \
    useradd --system --uid 10001 --gid jackil --home /app --shell /usr/sbin/nologin jackil

# Same base image in both stages, so the copied venv's interpreter links resolve.
COPY --from=builder /opt/venv /opt/venv

# Code stays root-owned; the app user only reads it.
COPY . .

# The only paths the app writes to (collectstatic, uploads, and /app/data
# for the later sqlite/backup work).
RUN mkdir -p /app/staticfiles /app/media /app/data && \
    chown -R jackil:jackil /app/staticfiles /app/media /app/data

# Marks the image as a release build: apps/licensing/keys.py then ignores
# JACKIL_LICENSE_PUBLIC_KEY and trusts only the production key.
RUN touch /app/RELEASE_BUILD

RUN chmod +x /app/entrypoint.sh

USER jackil

EXPOSE 8000

# entrypoint runs migrate + collectstatic, then hands off to the CMD
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
