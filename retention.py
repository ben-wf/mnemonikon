"""Local archiving is reversible. Only confirmed host deletions retire a thread."""

from contextlib import closing
import json
import os
import re
from pathlib import Path
import sqlite3
import time

from .externalize import extract_externalized_refs
from .ingest_protection import extract_ingest_externalized_refs
from .packed_archive import physical_messages
from .vector_store import VectorStore


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mnemonikon_observed (
        thread_id TEXT PRIMARY KEY, generation TEXT, path TEXT, missing REAL) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS mnemonikon_retired (
        source TEXT, thread_id TEXT, PRIMARY KEY(source,thread_id)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS mnemonikon_files (
        name TEXT PRIMARY KEY, owner TEXT NOT NULL) WITHOUT ROWID""")


def _refs(text):
    return set(extract_externalized_refs(text)) | set(extract_ingest_externalized_refs(text))


def guard_native(db):
    """Prevent delayed writes, including from processes that survived deletion."""
    for target in (physical_messages(db), "summary_nodes"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS mnemonikon_guard_{target}
            BEFORE INSERT ON {target} WHEN EXISTS (SELECT 1 FROM mnemonikon_retired
            WHERE source='hermes' AND thread_id=new.session_id)
            BEGIN SELECT RAISE(ABORT,'retired_session'); END""")


def purge(db, source, ids, *, native=False, history=False):
    """Caller owns BEGIN IMMEDIATE. Use receipts, never a prefix match on a session."""
    if not ids or source not in ("codex", "hermes") or (native and source != "hermes"):
        raise ValueError("invalid scope")
    schema(db)
    table = physical_messages(db)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in ("retire_messages", "retire_nodes"):
        db.execute(f"CREATE TEMP TABLE IF NOT EXISTS {name}(id INTEGER PRIMARY KEY)")
        db.execute(f"DELETE FROM {name}")
    db.execute("CREATE TEMP TABLE IF NOT EXISTS retire_sessions(id TEXT PRIMARY KEY)")
    db.execute("DELETE FROM retire_sessions")
    for tid in ids:
        if not tid or tid != tid.strip() or not tid.isprintable():
            raise ValueError("invalid thread")
        db.execute("INSERT OR IGNORE INTO mnemonikon_retired VALUES(?,?)", (source, tid))
        if not native:
            db.execute("""INSERT OR IGNORE INTO retire_messages SELECT store_id
                FROM mnemonikon_items WHERE source=? AND thread_id=?""", (source, tid))
        if source == "hermes" and (native or history):
            db.execute("INSERT OR IGNORE INTO retire_sessions VALUES(?)", (tid,))
            exclude = "" if native else "AND store_id NOT IN (SELECT store_id FROM mnemonikon_items)"
            db.execute(f"""INSERT OR IGNORE INTO retire_messages SELECT store_id FROM {table}
                WHERE session_id=? {exclude}""", (tid,))
    if native:
        guard_native(db)
    messages = "SELECT id FROM retire_messages"
    nodes = "SELECT id FROM retire_nodes"
    sessions = "SELECT id FROM retire_sessions"
    for sid, body, calls in db.execute(f"""SELECT session_id,content,tool_calls
            FROM messages WHERE store_id IN ({messages})"""):
        for ref in _refs(body) | _refs(calls):
            if "\x00" not in ref and len(ref.encode()) <= 255 and Path(ref).name == ref and ref.endswith(".json") and "\\" not in ref:
                db.execute("INSERT OR IGNORE INTO mnemonikon_files VALUES(?,?)", (ref, sid))
    db.execute(f"""INSERT OR IGNORE INTO retire_nodes SELECT node_id FROM summary_nodes
                   WHERE session_id IN ({sessions})""")
    if "lcm_leaf_publications" in tables:
        db.execute(f"""INSERT OR IGNORE INTO retire_nodes SELECT node_id FROM lcm_leaf_publications
                       WHERE source_session_id IN ({sessions})""")
    # Include derived ancestors, even after a session rollover. Never walk
    # downwards into sibling leaves belonging to a surviving conversation.
    if db.execute("SELECT 1 FROM retire_messages UNION ALL SELECT 1 FROM retire_nodes LIMIT 1").fetchone():
        for kind, scope in (("messages", messages), ("nodes", nodes)):
            while True:
                changed = db.execute(f"""INSERT OR IGNORE INTO retire_nodes
                    SELECT n.node_id FROM summary_nodes n JOIN json_each(NULLIF(n.source_ids,'')) j
                    WHERE n.source_type=? AND j.value IN ({scope})""", (kind,)).rowcount
                if not changed or kind == "messages":
                    break
    if "lcm_chunk_meta" in tables:
        for target in ("lcm_chunk_vectors", "lcm_chunk_binary"):
            if target in tables:
                db.execute(f"""DELETE FROM {target} WHERE (chunk_id,identity_hash) IN
                    (SELECT chunk_id,identity_hash FROM lcm_chunk_meta WHERE store_id IN ({messages}))""")
        if db.execute(f"DELETE FROM lcm_chunk_meta WHERE store_id IN ({messages})").rowcount:
            db.execute("UPDATE lcm_embedding_profile SET data_version=data_version+1 WHERE task='chunk'")
    cursor = db.execute(nodes)
    while batch := cursor.fetchmany(256):
        VectorStore.purge_embedding_batch_on_connection(db, [r[0] for r in batch])
    if "metadata" in tables:
        db.execute(f"""DELETE FROM metadata WHERE key IN (
            SELECT 'compaction_replay_v1:' || id FROM retire_sessions
            UNION SELECT 'compaction_replay_v1:' || session_id FROM summary_nodes
            WHERE node_id IN ({nodes}))""")
    db.execute(f"DELETE FROM summary_nodes WHERE node_id IN ({nodes})")
    if "lcm_lifecycle_state" in tables:
        for col in ("current", "last_finalized"):
            db.execute(f"""UPDATE lcm_lifecycle_state SET {col}_session_id='', {col}_frontier_store_id=0
                           WHERE {col}_session_id IN ({sessions})""")
    if not native:
        db.execute(f"DELETE FROM mnemonikon_items WHERE store_id IN ({messages})")
    # Existing FTS, leaf publication and packed-body triggers own their rows.
    return db.execute(f"DELETE FROM {table} WHERE store_id IN ({messages})").rowcount


def sweep_files(db, home):
    """Retry after crashes. Never unlink a surviving reference or trust chat paths."""
    pending = dict(db.execute("SELECT name,owner FROM mnemonikon_files"))
    if not pending:
        return
    folder = home / "lcm-large-outputs"
    if folder.is_symlink():
        raise ValueError("invalid directory")
    shared = set()
    for body, calls in db.execute("""SELECT content,tool_calls FROM messages
            WHERE instr(content,'ref=') OR instr(tool_calls,'ref=')"""):
        shared.update(pending.keys() & (_refs(body) | _refs(calls)))
    for name, owner in pending.items():
        path = folder / name
        if name not in shared and path.name == name and not path.is_symlink():
            try:
                payload = json.loads(path.read_bytes())
                if isinstance(payload, dict) and payload.get("session_id") == owner:
                    path.unlink()
            except FileNotFoundError:
                pass
        db.execute("DELETE FROM mnemonikon_files WHERE name=?", (name,))


def _connect(path, mode="ro"):
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=3, isolation_level=None)


def hermes_deleted(home):
    prefix = "gateway.retired_session.v1."
    with closing(_connect(home / "state.db")) as state:
        return {key[len(prefix):] for key, in state.execute("""
            SELECT key FROM state_meta WHERE key GLOB ? AND json_type(value,'$.own')='true'
            AND json_type(value,'$.retired_at') IN ('real','integer')
            AND json_type(value,'$.expires') IS NULL AND json_extract(value,'$.retired_at')>0
            AND NOT EXISTS (SELECT 1 FROM sessions WHERE id=substr(key,?))""",
            (prefix + "*", len(prefix)+1))}


def _identity(paths):
    return json.dumps([(p.stat().st_dev, p.stat().st_ino) for p in paths])


def _stores(home):
    paths = (home / "state_5.sqlite", home / "thread_history_1.sqlite")
    generation = _identity(paths)
    if set(home.glob("state_*.sqlite")) != {paths[0]} or set(home.glob("thread_history_*.sqlite")) != {paths[1]}:
        raise ValueError("unknown Codex schema")
    return paths, generation


def _rollout(home, tid, path):
    path = Path(path)
    if path.suffix == ".jsonl" and not path.is_file():
        path = Path(str(path) + ".zst")
    if (re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", tid)
            and ".." not in path.parts
            and any(path.is_relative_to(home / d) for d in ("sessions", "archived_sessions"))
            and path.name.removesuffix(".zst").endswith(tid + ".jsonl") and path.is_file()):
        return str(path)


def observe_ingest(db, home, tid):
    """Capture short-lived chats between polls. Failure must not break ingestion."""
    schema(db)
    if db.execute("SELECT 1 FROM mnemonikon_observed WHERE thread_id=?", (tid,)).fetchone():
        return
    paths, generation = _stores(home)
    with closing(_connect(paths[0])) as state, closing(_connect(paths[1])) as history:
        row = state.execute("SELECT rollout_path FROM threads WHERE id=?", (tid,)).fetchone()
        if row and (path := _rollout(home, tid, row[0])) and history.execute(
                "SELECT 1 FROM thread_history_projection_state WHERE thread_id=?", (tid,)).fetchone():
            db.execute("INSERT OR IGNORE INTO mnemonikon_observed VALUES(?,?,?,NULL)", (tid, generation, path))


def codex_deleted(db, home, now):
    """Observe a transition in both unfiltered local stores, never thread/list."""
    schema(db)
    paths, generation = _stores(home)
    with closing(_connect(paths[0])) as state, closing(_connect(paths[1])) as history:
        present = dict(state.execute("SELECT id,rollout_path FROM threads"))
        projected = {r[0] for r in history.execute("SELECT thread_id FROM thread_history_projection_state")}
        tracked = {r[0] for r in db.execute("SELECT DISTINCT thread_id FROM mnemonikon_items WHERE source='codex'")}
        seen = {t: (p, since) for t, p, since in db.execute(
            "SELECT thread_id,path,missing FROM mnemonikon_observed WHERE generation=?", (generation,))}
        if not (present.keys() & projected) or generation != _identity(paths):
            return set()
        missing = set()
        for tid in tracked:
            if tid in present:
                path = _rollout(home, tid, present[tid])
                if path and tid in projected and seen.get(tid) != (path, None):
                    db.execute("INSERT OR REPLACE INTO mnemonikon_observed VALUES(?,?,?,NULL)",
                               (tid, generation, path))
                elif tid in seen and seen[tid][1] is not None:
                    db.execute("UPDATE mnemonikon_observed SET missing=NULL WHERE thread_id=?", (tid,))
            elif tid in seen:
                path, since = seen[tid]
                if (tid in projected or history.execute("SELECT 1 FROM thread_turns WHERE thread_id=? LIMIT 1",
                                                      (tid,)).fetchone() or Path(path).exists()):
                    db.execute("UPDATE mnemonikon_observed SET missing=NULL WHERE thread_id=?", (tid,))
                else:
                    missing.add(tid)
        if not missing:
            return set()
        # A moved rollout (including archive/unarchive) vetoes removal.
        for directory in ("sessions", "archived_sessions"):
            for _, _, files in os.walk(home / directory, onerror=_fail):
                for name in files:
                    stem = name.removesuffix(".zst")
                    if stem.endswith(".jsonl") and stem[-42:-6] in missing:
                        tid = stem[-42:-6]
                        missing.remove(tid)
                        db.execute("UPDATE mnemonikon_observed SET missing=NULL WHERE thread_id=?", (tid,))
        confirmed = set()
        for tid in missing:
            since = seen[tid][1]
            if since is None or now < since:
                db.execute("UPDATE mnemonikon_observed SET missing=? WHERE thread_id=?", (now, tid))
            elif now - since >= 60:
                confirmed.add(tid)
        # No partial inventory, swapped DB pair or surviving item may authorise deletion.
        if generation != _identity(paths):
            return set()
        return {tid for tid in confirmed
                if not state.execute("SELECT 1 FROM threads WHERE id=?", (tid,)).fetchone()
                and not history.execute("SELECT 1 FROM thread_items WHERE thread_id=? LIMIT 1", (tid,)).fetchone()}


def _fail(error):
    raise error


def _queues(profile_dir, source, ids, native_rows=()):
    folder = profile_dir.parent.parent / "pending"
    profile = profile_dir.name
    if source == "codex":
        path = folder / (profile + ".codex.sqlite")
        if path.is_file():
            with closing(_connect(path, "rw")) as queue:
                queue.executemany("DELETE FROM pending WHERE thread=?", [(tid,) for tid in ids])
                if queue.execute("SELECT 1 FROM sqlite_schema WHERE name='recall_refs'").fetchone():
                    queue.executemany("DELETE FROM recall_refs WHERE thread=?", [(tid,) for tid in ids])
    elif native_rows:
        for path in folder.glob(profile + ".*.sqlite"):
            if not path.name.startswith((profile + ".desktop-", profile + ".hermes-")):
                continue
            with closing(_connect(path, "rw")) as queue:
                tables = {r[0] for r in queue.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "pending" in tables:
                    queue.executemany("DELETE FROM pending WHERE store_id=?", native_rows)
                if "approved" in tables:
                    queue.executemany("DELETE FROM approved WHERE store_id=?", native_rows)
                if "desktop_work" in tables:
                    queue.executemany("DELETE FROM desktop_work WHERE key=?", native_rows)


def _apply(db, source, ids, *, native=False, history=False):
    if not ids:
        return 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        count = purge(db, source, ids, native=native, history=history)
        if source == "codex":
            db.executemany("DELETE FROM mnemonikon_observed WHERE thread_id=?", [(tid,) for tid in ids])
    return count


def reconcile(profile_dir, source, home, *, history=False):
    """Retry each store independently. Host session and history DBs are read-only."""
    with closing(_connect(profile_dir / "lcm.db", "rw")) as db:
        schema(db)
        if source == "codex":
            ids = codex_deleted(db, home, time.time())
            _queues(profile_dir, source, ids)
            count = _apply(db, source, ids)
        elif source == "hermes":
            retired = hermes_deleted(home)
            known = {r[0] for r in db.execute(
                "SELECT thread_id FROM mnemonikon_retired WHERE source='hermes'")}
            from .unified import unified
            if unified(db):
                ids = retired - known
                if ids:
                    keys = [(r[0],) for tid in ids for r in db.execute(
                        "SELECT store_id FROM messages WHERE session_id=?", (tid,))]
                    _queues(profile_dir, source, ids, keys)
                count = _apply(db, source, ids, history=True)
                sweep_files(db, profile_dir)
                return count
            count = _apply(db, source, retired - known, history=history)
            with closing(_connect(home / "lcm.db", "rw")) as local:
                schema(local)
                ids = retired - {r[0] for r in local.execute(
                    "SELECT thread_id FROM mnemonikon_retired WHERE source='hermes'")}
                if ids:
                    keys = [(r[0],) for tid in ids for r in local.execute(
                        "SELECT store_id FROM messages WHERE session_id=?", (tid,))]
                    _queues(profile_dir, source, ids, keys)
                    _apply(local, source, ids, native=True)
                sweep_files(local, home)
        else:
            raise ValueError("unknown source")
        sweep_files(db, profile_dir)
        return count
