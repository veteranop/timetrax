"""Database backups.

`run_backup()` dumps the database once, then copies the dump into every enabled backup
location and prunes old files there. It's used by the "Back up now" button in Settings and
by `python manage.py backup_db` (run nightly from a systemd timer or cron).

- Postgres: `pg_dump --format=custom` (restore with `pg_restore`).
- SQLite: the SQLite online backup API (a consistent copy while the app is running).
- If BACKUP_AGE_RECIPIENT is set, the dump is encrypted with `age` before it touches any
  location, so the server can write backups it can't read back.
- Locations are folders inside BACKUP_ROOT only; the path can't escape it.
- A lock file stops two backups running at once.

Google Drive / OneDrive locations are reserved in the model but not implemented yet; an
off-box sync (e.g. rclone) can copy files out of the server folder in the meantime.
"""

import fcntl
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .models import BackupLocation, BackupRun, SiteSettings

PREFIX = "timetrax-"


class BackupError(Exception):
    pass


def backup_root() -> Path:
    return Path(settings.BACKUP_ROOT).resolve()


def resolve_local(path: str) -> Path:
    """A folder inside BACKUP_ROOT. Raises BackupError if the path would leave it."""
    root = backup_root()
    rel = (path or "").strip().strip("/") or "local"
    if rel.startswith("~") or ".." in Path(rel).parts:
        raise BackupError("Use a simple folder name inside the backup root.")
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise BackupError("That folder is outside the backup root.")
    return target


def _dump(workdir: Path) -> Path:
    db = connection.settings_dict
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
    if db["ENGINE"].endswith("postgresql"):
        out = workdir / f"{PREFIX}{stamp}.pgdump"
        env = {**os.environ, "PGPASSWORD": db.get("PASSWORD") or ""}
        cmd = ["pg_dump", "--format=custom", "--no-owner", "--file", str(out),
               "--host", db.get("HOST") or "127.0.0.1", "--port", str(db.get("PORT") or 5432),
               "--username", db.get("USER") or "", db["NAME"]]
        try:
            subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=900)
        except FileNotFoundError:
            raise BackupError("pg_dump isn't installed on the server.")
        except subprocess.CalledProcessError as e:
            raise BackupError(f"pg_dump failed: {e.stderr.decode(errors='replace')[:300]}")
        return out
    if db["ENGINE"].endswith("sqlite3"):
        out = workdir / f"{PREFIX}{stamp}.sqlite3"
        connection.ensure_connection()
        dest = sqlite3.connect(out)
        try:
            if connection.in_atomic_block:
                # The online backup API waits on our own open transaction; copy via SQL instead.
                dest.executescript("\n".join(connection.connection.iterdump()))
            else:
                connection.connection.backup(dest)
        finally:
            dest.close()
        return out
    raise BackupError(f"Backups don't support the {db['ENGINE']} database engine.")


def _encrypt(path: Path, recipient: str) -> Path:
    out = path.with_name(path.name + ".age")
    try:
        subprocess.run(["age", "--encrypt", "--recipient", recipient, "--output", str(out), str(path)],
                       check=True, capture_output=True, timeout=600)
    except FileNotFoundError:
        raise BackupError("BACKUP_AGE_RECIPIENT is set but the age tool isn't installed.")
    except subprocess.CalledProcessError as e:
        raise BackupError(f"Encryption failed: {e.stderr.decode(errors='replace')[:300]}")
    path.unlink()
    return out


def _prune(folder: Path, keep: int):
    files = sorted((p for p in folder.iterdir() if p.is_file() and p.name.startswith(PREFIX)),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        old.unlink()


def run_backup(trigger="manual", user=None):
    """Back up to every enabled location. Returns the BackupRun rows created."""
    site = SiteSettings.load()
    if not site.backups_enabled:
        raise BackupError("Backups are turned off in Settings.")
    locations = list(BackupLocation.objects.filter(enabled=True, kind=BackupLocation.Kind.LOCAL))
    if not locations:
        raise BackupError("Add a backup location first.")

    root = backup_root()
    root.mkdir(parents=True, exist_ok=True)
    lock = open(root / ".backup.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise BackupError("A backup is already running.")

    runs = []
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix=".work-") as tmp:
            dump = _dump(Path(tmp))
            recipient = settings.BACKUP_AGE_RECIPIENT.strip()
            if recipient:
                dump = _encrypt(dump, recipient)
            os.chmod(dump, 0o600)
            for loc in locations:
                run = BackupRun(location=loc, location_label=loc.label, trigger=trigger,
                                started_by=user, encrypted=bool(recipient))
                try:
                    folder = resolve_local(loc.path)
                    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                    target = folder / dump.name
                    shutil.copy2(dump, target)
                    os.chmod(target, 0o600)
                    _prune(folder, max(site.backup_keep, 1))
                    run.status, run.filename, run.size_bytes = BackupRun.Status.OK, target.name, target.stat().st_size
                except (BackupError, OSError) as e:
                    run.status, run.error = BackupRun.Status.FAILED, str(e)[:1000]
                run.finished_at = timezone.now()
                run.save()
                runs.append(run)
    except BackupError as e:
        for loc in locations:
            runs.append(BackupRun.objects.create(location=loc, location_label=loc.label, trigger=trigger,
                                                 started_by=user, status=BackupRun.Status.FAILED,
                                                 error=str(e)[:1000], finished_at=timezone.now()))
        raise
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return runs
