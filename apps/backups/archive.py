"""Backup archives for `manage.py backup` and `restore_backup` (issue #22).

One timestamped archive per run in BACKUP_DIR: the database dump, the uploaded
media, and a manifest (format, when, engine, app version, latest applied
migration per app). An off-site copy goes to S3 only when BACKUP_S3_BUCKET is
set; credentials come from the standard AWS environment.

Archives are written as ``<name>.partial`` and renamed on success, so a crash
never leaves a truncated archive that looks complete. ``.env`` and the
encryption key are not in them, but password hashes and customer data are.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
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
PG_RESTORE_TIMEOUT = 3 * 3600
# Folders a restore works in, directly under MEDIA_ROOT; never backed up.
MEDIA_SCRATCH = ".restore-"


def current_database_engine() -> str:
    """Engine the restore must match against a manifest's ``database``."""
    engine = settings.DATABASES["default"]["ENGINE"]
    return "sqlite" if engine.endswith("sqlite3") else "postgresql"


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
    dest = into / "database.dump"
    env = _pg_env(db)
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
    _run(cmd, env, PG_DUMP_TIMEOUT)
    return "postgresql"


def _latest_applied_migrations() -> dict[str, str]:
    """Highest applied migration per app: lets a restore prove the archive
    matches a code tree that can migrate it forward."""
    recorder = MigrationRecorder(connection)
    latest: dict[str, str] = {}
    for row in recorder.Migration.objects.all().values("app", "name"):
        latest[row["app"]] = max(latest.get(row["app"], ""), row["name"])
    return latest


def _add_media(tar, media_root: Path) -> None:
    """Add the uploads. Links are left out: Jackil never makes any, one could
    point at a file outside media, and restoring refuses them. A file deleted
    while the backup runs is skipped."""
    tar.add(str(media_root), arcname="media", recursive=False)
    for folder, dirs, files in os.walk(media_root):
        here = Path(folder)
        if here == media_root:
            dirs[:] = [d for d in dirs if not d.startswith(MEDIA_SCRATCH)]
        for name in sorted(dirs) + sorted(files):
            path = here / name
            if path.is_symlink():
                logger.warning("backup leaves out the link %s", path)
                continue
            try:
                tar.add(
                    str(path),
                    arcname=str(Path("media") / path.relative_to(media_root)),
                    recursive=False,
                )
            except FileNotFoundError:
                continue


def _build_tar(work: Path, target: Path) -> None:
    """Pack the contents of `work` and the media into a gzip tar at `target`,
    readable by its owner only from the first byte."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for child in sorted(work.iterdir()):
            tar.add(str(child), arcname=child.name)
        media_root = Path(settings.MEDIA_ROOT)
        if media_root.is_dir():
            _add_media(tar, media_root.resolve())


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


def extract_archive(archive_path: Path, dest: Path) -> dict:
    """Unpack a backup archive into `dest` (a fresh temp dir inside BACKUP_DIR)
    and return its manifest. ``filter="data"`` refuses absolute paths, ``..``
    and links that escape the destination, so a hostile archive writes nothing
    outside `dest` before it raises. Format is checked before the caller trusts
    anything else."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(path=str(dest), filter="data")
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError("archive has no manifest.json")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("format") != FORMAT_VERSION:
        raise RuntimeError(
            f"archive format {manifest.get('format')!r} is not supported "
            f"(this build writes format {FORMAT_VERSION})"
        )
    return manifest


# Tables the backup does not know (added by a newer release) would stay behind
# and collide with the migration that creates them, so every table goes first.
PG_RESET = """
SET LOCAL lock_timeout = '60s';
DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('DROP TABLE public.%I CASCADE', t.tablename);
  END LOOP;
END $$;
"""


def _without_newer_settings(script: Path) -> Path:
    """pg_restore 17 opens its script with a setting PostgreSQL 16 rejects.
    Drop that line from the preamble; everything after it is copied as is."""
    out = script.with_name("restore.sql")
    with script.open("rb") as src, out.open("wb") as dst:
        for line in src:
            if line.startswith(b"SET transaction_timeout"):
                break
            dst.write(line)
            if line.startswith((b"CREATE", b"COPY")):
                break
        shutil.copyfileobj(src, dst)
    return out


def _require_restricted(script: Path, key: str) -> None:
    """psql runs shell commands it finds in a script, and an archive may have
    been tampered with. ``\\restrict <key>`` turns those commands off until the
    same key comes back. The key is ours and random, so an archive cannot forge
    the line; it has to come before anything psql would act on."""
    with script.open("rb") as handle:
        for line in handle:
            if not line.strip() or line.startswith(b"--"):
                continue
            if line.rstrip(b"\r\n") == b"\\restrict " + key.encode():
                return
            break
    raise RuntimeError("the restore script does not start with our \\restrict line")


def _pg_env(db) -> dict[str, str]:
    """Only what the PostgreSQL tools need: no Jackil or AWS secrets."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TZ")}
    env.update({k: v for k, v in os.environ.items() if k.startswith(("PG", "LC_"))})
    return env | {"PGPASSWORD": str(db.get("PASSWORD") or "")}


def _run(cmd, env, timeout):
    if shutil.which(cmd[0]) is None:
        raise RuntimeError(
            f"{cmd[0]} is not on PATH. Install postgresql-client (the Docker image ships it)."
        )
    done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({done.returncode}): {done.stderr.strip()[-1500:]}")


def _pg_restore(work: Path, db) -> None:
    """Replace every table in one transaction: a restore that fails leaves the
    database as it was."""
    script = work / "dump.sql"
    reset = work / "reset.sql"
    reset.write_text(PG_RESET)
    env = _pg_env(db)
    key = secrets.token_hex(32)
    _run(
        [
            "pg_restore",
            "--no-owner",
            # Refused by versions before 17.6, 16.10 and 15.14, which cannot
            # restore a tampered dump safely.
            f"--restrict-key={key}",
            "--file",
            str(script),
            str(work / "database.dump"),
        ],
        env,
        PG_RESTORE_TIMEOUT,
    )
    _require_restricted(script, key)
    connection.close()
    cmd = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction"]
    cmd += ["--host", str(db.get("HOST") or "localhost"), "--port", str(db.get("PORT") or 5432)]
    cmd += ["--username", str(db["USER"]), "--dbname", str(db["NAME"])]
    cmd += ["-f", str(reset), "-f", str(_without_newer_settings(script))]
    _run(cmd, env, PG_RESTORE_TIMEOUT)


def check_dump(work: Path, engine: str) -> None:
    """Refuse an archive without its database before anything is replaced."""
    name = "database.sqlite3" if engine == "sqlite" else "database.dump"
    if not (work / name).is_file():
        raise RuntimeError(f"archive has no {name}")


def restore_database(work: Path) -> None:
    """Replace the live database with the dump already extracted into `work`.
    The caller must have checked the manifest engine against the current one."""
    if current_database_engine() != "sqlite":
        _pg_restore(work, settings.DATABASES["default"])
        return
    import sqlite3

    connection.ensure_connection()
    # The online backup API rewrites the live database in place, in one
    # transaction, with no file swap to race an open handle or a stale WAL.
    src = sqlite3.connect(str(work / "database.sqlite3"))
    try:
        src.backup(connection.connection)
    finally:
        src.close()


def stage_media(work: Path) -> Path:
    """Copy the archive's media next to the live files, inside MEDIA_ROOT: that
    is often a mounted volume, which cannot itself be renamed or swapped."""
    media_root = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=f"{MEDIA_SCRATCH}new-", dir=str(media_root)))
    if (work / "media").is_dir():
        shutil.copytree(work / "media", staged, dirs_exist_ok=True)
    return staged


def swap_media(staged: Path) -> Path:
    """Put the staged files in place of the live ones, by renames only. Returns
    the folder the previous files were moved to."""
    media_root = staged.parent
    old = Path(tempfile.mkdtemp(prefix=f"{MEDIA_SCRATCH}old-", dir=str(media_root)))
    for child in list(media_root.iterdir()):
        if not child.name.startswith(MEDIA_SCRATCH):
            child.rename(old / child.name)
    for child in list(staged.iterdir()):
        child.rename(media_root / child.name)
    staged.rmdir()
    return old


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
    newest = max(archives, key=lambda p: p.name)  # the UTC stamp sorts by name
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
