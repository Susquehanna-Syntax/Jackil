"""Backup archives for `manage.py backup` (issue #22, phase 22.1).

One timestamped archive per run in BACKUP_DIR: the database dump, the
uploaded media, and a manifest (format, when, engine, app version, latest
applied migration per app). An off-site copy goes to S3 only when
BACKUP_S3_BUCKET is set; credentials come from the standard AWS environment.
Archives older than BACKUP_RETENTION_DAYS are pruned, always keeping the
newest so there is at least one thing for phase 22.2 to restore.

Archives are written as ``<name>.partial`` and renamed on success, so a
crash mid-write never leaves a truncated archive that looks complete. Only
the database and media go in — never ``.env`` or settings files — and
BACKUP_DIR stays out of MEDIA_ROOT and STATIC_ROOT.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from datetime import UTC, timedelta
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

logger = logging.getLogger(__name__)

NAME_RE = re.compile(r"^jackil-\d{8}T\d{6}Z\.tar\.gz$")
FORMAT_VERSION = 1
PG_DUMP_TIMEOUT = 3 * 3600


def backup_dir() -> Path:
    """BACKUP_DIR, refused when it sits inside MEDIA_ROOT or STATIC_ROOT: those
    are served over HTTP, and media is itself copied into every archive."""
    out = Path(settings.BACKUP_DIR).resolve()
    for name in ("MEDIA_ROOT", "STATIC_ROOT"):
        served = getattr(settings, name, None)
        if served and out.is_relative_to(Path(served).resolve()):
            raise RuntimeError(f"BACKUP_DIR must not be inside {name} ({served}).")
    return out


def archive_name(now) -> str:
    utc = now.astimezone(UTC)
    return f"jackil-{utc:%Y%m%dT%H%M%SZ}.tar.gz"


def dump_database(into: Path) -> str:
    """Write the database dump into directory `into`; return the engine name
    for the manifest (``"sqlite"`` or ``"postgresql"``)."""
    db = settings.DATABASES["default"]
    if db["ENGINE"].endswith("sqlite3"):
        import sqlite3

        # The live connection covers the file database in dev and the
        # in-memory one under tests; sqlite3's online backup API gives a
        # consistent snapshot without a stop-the-world copy of the file.
        connection.ensure_connection()
        dest = into / "database.sqlite3"
        dst = sqlite3.connect(str(dest))
        try:
            connection.connection.backup(dst)
        finally:
            dst.close()
        return "sqlite"
    if shutil.which("pg_dump") is None:
        raise RuntimeError(
            "pg_dump is not on PATH — install postgresql-client (the Docker image ships it)."
        )
    dest = into / "database.dump"
    env = dict(os.environ, PGPASSWORD=str(db.get("PASSWORD") or ""))
    cmd = [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--file",
        str(dest),
        "--host",
        str(db.get("HOST") or "localhost"),
        "--port",
        str(db.get("PORT") or 5432),
        "--username",
        str(db["USER"]),
        str(db["NAME"]),
    ]
    done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=PG_DUMP_TIMEOUT)
    if done.returncode != 0:
        raise RuntimeError(f"pg_dump failed ({done.returncode}): {done.stderr.strip()[-1500:]}")
    return "postgresql"


def _latest_applied_migrations() -> dict[str, str]:
    """Highest applied migration per app: lets a restore prove the archive
    matches a code tree that can migrate it forward."""
    recorder = MigrationRecorder(connection)
    latest: dict[str, str] = {}
    for row in recorder.Migration.objects.all().values("app", "name"):
        latest[row["app"]] = max(latest.get(row["app"], ""), row["name"])
    return latest


def _build_tar(work: Path, target: Path) -> None:
    """Pack the contents of `work` into a gzip tar at `target`, readable by its
    owner only from the first byte: the dump holds every password hash and
    stored secret."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for child in sorted(work.iterdir()):
            tar.add(str(child), arcname=child.name)


def write_archive(now=None) -> Path:
    """Create one archive in BACKUP_DIR and return its path."""
    now = now or timezone.now()
    name = archive_name(now)
    out = backup_dir()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    out.chmod(0o700)
    work = Path(tempfile.mkdtemp(prefix=".work-", dir=str(out)))
    partial = out / f"{name}.partial"
    try:
        database = dump_database(work)
        media_root = Path(settings.MEDIA_ROOT)
        if media_root.is_dir():
            # Links are archived as links: a symlink planted under media must
            # not pull the file it points at into the backup.
            shutil.copytree(media_root, work / "media", symlinks=True)
        manifest = {
            "format": FORMAT_VERSION,
            "created_at": now.astimezone(UTC).isoformat(),
            "database": database,
            "app_version": settings.APP_VERSION,
            "migrations": _latest_applied_migrations(),
        }
        (work / "manifest.json").write_text(json.dumps(manifest, indent=1))
        _build_tar(work, partial)
        final = out / name
        os.replace(partial, final)
        return final
    finally:
        shutil.rmtree(work, ignore_errors=True)
        partial.unlink(missing_ok=True)


def prune(max_age_days) -> list[str]:
    """Delete our archives whose mtime is older than `max_age_days` days. The
    newest archive is kept whatever its age — an install with no restore
    point is worse than an old one. Files whose names this module did not
    choose are never touched."""
    out = backup_dir()
    if not out.is_dir():
        return []
    archives = [p for p in out.iterdir() if p.is_file() and NAME_RE.match(p.name)]
    if not archives:
        return []
    newest = max(archives, key=lambda p: p.name)  # the UTC stamp sorts by hand
    cutoff = (timezone.now() - timedelta(days=max_age_days)).timestamp()
    removed = []
    for path in archives:
        if path == newest or path.stat().st_mtime >= cutoff:
            continue
        path.unlink(missing_ok=True)
        removed.append(path.name)
    return sorted(removed)


def _s3_client():
    import boto3  # lazy: only installs with the off-site copy on need it

    return boto3.client("s3")


def upload_s3(path: Path) -> None:
    """Copy one archive to the configured bucket; no-op when there is none.
    A failure raises: the caller logs it, keeps the local archive and exits
    non-zero."""
    bucket = settings.BACKUP_S3_BUCKET
    if not bucket:
        return
    key = f"{settings.BACKUP_S3_PREFIX}{path.name}"
    _s3_client().upload_file(str(path), bucket, key)
