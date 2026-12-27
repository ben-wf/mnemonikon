"""Verify shared FTS indexes without taking the live archive's writer lock for the scan."""

from contextlib import closing
import shutil
import sqlite3
import tempfile
import time

from . import db_bootstrap as fts
from .config import DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS
from .dag import build_nodes_fts_spec
from .store import build_message_fts_spec


def _identity(db):
    return db.execute("SELECT value FROM metadata WHERE key='mnemonikon_archive_id'").fetchone()


def check_snapshot(path, archive_id, stop):
    """Return only a health state. A skipped or interrupted scan never counts as a pass."""
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
            return _scan(db, archive_id, stop)
    except (OSError, sqlite3.Error):
        return "deferred"


def _scan(db, archive_id, stop):
    interval = DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS
    specs = [build_message_fts_spec(db, integrity_interval_hours=interval),
             build_nodes_fts_spec(integrity_interval_hours=interval)]
    if _identity(db) != (archive_id,) or stop.is_set():
        return "deferred"
    if any(fts.load_integrity_failed(db, spec) for spec in specs):
        return "failed"  # only an explicit repair clears a known fault
    started = time.time()
    due = [s for s in specs if fts._should_run_integrity_check(db, s, now=started)]
    if not due:
        return "current"
    # Pin a single WAL snapshot only for the backup, not for the long FTS
    # checks. SQLite's unnamed temporary DB is private and deleted on close.
    def progress(status, remaining, total):
        if stop.is_set() or status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("backup interrupted")

    with closing(sqlite3.connect("")) as snapshot:
        db.execute("BEGIN")
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        size = db.execute("PRAGMA page_count").fetchone()[0] * page_size
        if shutil.disk_usage(tempfile.gettempdir()).free < size + max(size // 4, 512 * 1024**2):
            return "deferred"
        snapshot.execute(f"PRAGMA page_size={page_size}")
        db.backup(snapshot, pages=512, progress=progress)
        db.rollback()
        if _identity(snapshot) != (archive_id,):
            return "deferred"
        snapshot.set_progress_handler(stop.is_set, 1000)
        results = [(spec, fts.check_external_content_fts_integrity(snapshot, spec)) for spec in due]
    if stop.is_set():
        return "deferred"
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _identity(db) != (archive_id,):
            return "deferred"
        # Never overwrite evidence from a newer explicit check or repair.
        if any((fts._load_integrity_checked_at(db, s) or 0) > started for s in due):
            return "deferred"
        if any(fts.load_integrity_failed(db, s) for s in specs):
            return "failed"
        for spec, result in results:
            if result["status"] == "fail":
                fts._record_integrity_failed(db, spec, detail="snapshot check failed", now=started)
            elif result["status"] == "pass":
                fts._record_integrity_checked(db, spec, now=started)
    if any(r["status"] == "fail" for _, r in results):
        return "failed"
    return "current" if all(r["status"] == "pass" for _, r in results) else "deferred"
