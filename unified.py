"""One packed profile, explicit historical membership and scoped SQLite readers."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .packed_archive import is_packed


def unified(db):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='mnemonikon_history'"
    ).fetchone())


def check_profile(directory, expected=None):
    """Refuse a new, empty or swapped database before opening a writable handle."""
    marker = directory / "archive-id"
    if expected is None and not marker.exists() and not marker.is_symlink():
        return
    identity = marker.read_text().strip()
    if not identity or (expected is not None and identity != expected):
        raise ValueError("archive identity mismatch")
    path = directory / "lcm.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if (not unified(db) or not db.execute(
                "SELECT 1 FROM metadata WHERE key='mnemonikon_archive_id' AND value=?",
                (identity,)).fetchone()):
            raise ValueError("unbound archive")
        if db.execute("""SELECT count(*) FROM sqlite_schema WHERE type='trigger'
                AND name IN ('mnemonikon_guard_lcm_message_rows','mnemonikon_guard_summary_nodes',
                             'mnemonikon_guard_move_lcm_message_rows','mnemonikon_guard_move_summary_nodes',
                             'mnemonikon_forget')""").fetchone()[0] != 5:
            raise ValueError("missing retirement guards")


def binding(home):
    path = Path(home) / "mnemonikon-archive.json"
    if not path.exists() and not path.is_symlink():
        return None
    data = json.loads(path.read_text())
    directory = Path(data["directory"])
    if not directory.is_absolute() or not data["archive_id"]:
        raise ValueError("invalid archive binding")
    check_profile(directory, data["archive_id"])
    return directory


def enable(db):
    """Caller has verified both archives and holds an exclusive migration transaction."""
    from .retention import guard_native
    if not db.in_transaction or not is_packed(db) or unified(db):
        raise ValueError("expected an isolated packed archive")
    if db.execute("""SELECT 1 FROM mnemonikon_items i LEFT JOIN lcm_message_rows m
            ON i.store_id=m.store_id WHERE i.source!='codex' OR m.source IS NOT 'codex'
            OR m.session_id IS NOT 'codex:'||i.thread_id LIMIT 1""").fetchone():
        raise ValueError("unexpected receipts")
    if db.execute("""SELECT 1 FROM lcm_message_rows m WHERE
            (m.source='codex' OR m.session_id GLOB 'codex:*')
            AND NOT EXISTS (SELECT 1 FROM mnemonikon_items i WHERE i.store_id=m.store_id)
            LIMIT 1""").fetchone():
        raise ValueError("reserved source collision")
    db.execute("CREATE TABLE mnemonikon_history(store_id INTEGER PRIMARY KEY)")
    db.execute("""INSERT INTO mnemonikon_history SELECT store_id FROM lcm_message_rows
        WHERE role IN ('user','assistant') AND source IS NOT 'codex'""")
    db.execute("""CREATE TRIGGER mnemonikon_forget AFTER DELETE ON lcm_message_rows BEGIN
        DELETE FROM mnemonikon_history WHERE store_id=old.store_id;
        DELETE FROM mnemonikon_items WHERE store_id=old.store_id;
        END""")
    guard_native(db)
    for target in ("lcm_message_rows", "summary_nodes"):
        db.execute(f"""CREATE TRIGGER mnemonikon_guard_move_{target}
            BEFORE UPDATE OF session_id ON {target} WHEN EXISTS (
                SELECT 1 FROM mnemonikon_retired WHERE source='hermes' AND thread_id=new.session_id)
            BEGIN SELECT RAISE(ABORT,'retired_session'); END""")


def scope(db, *, shared=False, history=False, writer=False):
    """Shadow only this connection's reads. Main FTS triggers and indexing see all rows."""
    if not unified(db):
        return False
    if shared:
        predicate = "EXISTS (SELECT 1 FROM mnemonikon_items i WHERE i.store_id=m.store_id)"
        if history:
            predicate += " OR EXISTS (SELECT 1 FROM mnemonikon_history h WHERE h.store_id=m.store_id)"
    else:
        predicate = "m.source IS NOT 'codex'"
    db.execute(f"CREATE TEMP VIEW messages AS SELECT m.* FROM main.messages m WHERE {predicate}")
    if writer and not shared:
        # Packed writes target the physical table. Guard direct ID mutations too.
        for event, condition in (
            ("DELETE", "old.source='codex'"),
            ("UPDATE", "old.source='codex' OR new.source='codex' OR new.session_id GLOB 'codex:*'"),
            ("INSERT", "new.source='codex' OR new.session_id GLOB 'codex:*'"),
        ):
            db.execute(f"""CREATE TEMP TRIGGER native_{event} BEFORE {event} ON main.lcm_message_rows
                WHEN {condition} BEGIN SELECT RAISE(ABORT,'reserved_source'); END""")
    return True


def scope_reader(db, engine):
    return scope(db, shared=getattr(engine, "_service_search", False),
                 history=getattr(engine._store, "_shared_history", False))
