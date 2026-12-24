"""Rehearse a packed Hermes replay repair or apply the exact reviewed plan."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import sqlite3

from .packed_archive import is_packed
from .unified import unified


def _digest(*values):
    h = hashlib.sha256()
    for value in values:
        if value is None:
            h.update(b"N")
        else:
            data = str(value).encode()
            h.update(b"S" + len(data).to_bytes(8, "big") + data)
    return h.digest()


def _pairs(rows, times, protected, counts):
    """Match adjacent blocks once. Never drop a representative or part of a block."""
    keys = [row[1] for row in rows]
    positions = defaultdict(list)
    removed = set()
    stop = 0
    for j, key in enumerate(keys):
        candidates = positions[key]
        candidates.append(j)
        if j < max(4, stop) or j + 4 > len(rows):
            continue
        stamp = rows[j][2]
        if stamp is None or rows[j-1][2] is None or stamp <= rows[j-1][2]:
            continue
        index = bisect_right(times, stamp)
        if not index or times[index-1] < max(stamp - 5, rows[j-1][2]):
            continue
        for i in reversed(candidates):
            size = j - i
            if size < 4:
                continue
            if j + size > len(rows):
                break
            if (keys[j-1] != keys[j+size-1] or keys[i:j] != keys[j:j+size]
                    or len(set(keys[i:j])) < 4):
                continue
            stop = j + size
            counts["candidates"] += size
            original, replay = rows[i:j], rows[j:stop]
            # Columns: id, hash, ingestion, observed, history, receipt, pin, call ID.
            if (not any(r[7] for r in original)
                    or any(r[5] or r[6] for r in rows[i:stop])
                    or any(a[0] in removed or b[0] in protected or a[4] != b[4]
                           or (b[3] is not None and b[3] != a[3])
                           for a, b in zip(original, replay))):
                break
            counts["blocks"] += 1
            for a, b in zip(original, replay):
                removed.add(b[0])
                yield b[0], a[0]
            break


def _plan(db, counts):
    times = defaultdict(list)
    protected = set()
    for sid, stamp, kind, ids in db.execute(
            "SELECT session_id,created_at,source_type,source_ids FROM summary_nodes ORDER BY created_at"):
        times[sid].append(stamp)
        if kind == "messages":
            protected.update(map(int, json.loads(ids)))
    for table, fields in (
        ("lcm_leaf_publications", "consumed_through"),
        ("lcm_lifecycle_state", "current_frontier_store_id,last_finalized_frontier_store_id"),
    ):
        for row in db.execute(f"SELECT {fields} FROM {table}"):
            protected.update(row)
    db.create_function("replay_hash", 8, _digest)
    rows = db.execute("""SELECT store_id,
        replay_hash(role,content,tool_call_id,tool_calls,tool_name,payload_id,source,conversation_id),
        ingested_at,observed_at,
        EXISTS(SELECT 1 FROM mnemonikon_history h WHERE h.store_id=m.store_id),
        EXISTS(SELECT 1 FROM mnemonikon_items i WHERE i.store_id=m.store_id),
        pinned,length(tool_call_id)>0,session_id
        FROM lcm_message_rows m WHERE source IS NOT 'codex' ORDER BY session_id,store_id""")
    for session, group in groupby(rows, key=lambda row: row[-1]):
        if session and times.get(session) and not db.execute(
                "SELECT 1 FROM metadata WHERE key=?", ("compaction_replay_v1:" + session,)).fetchone():
            yield from _pairs(list(group), times[session], protected, counts)


def _check(db, sql):
    if db.execute(sql).fetchone():
        raise ValueError("archive invariant failed")


def _plan_digest(db):
    # Bind approval to the archive and both full versions of every message.
    identity = db.execute("SELECT value FROM metadata WHERE key='mnemonikon_archive_id'").fetchone()
    if not identity or not identity[0]:
        raise ValueError("missing archive identity")
    h = hashlib.sha256(_digest("replay-v1", identity[0]))
    for row in db.execute("""SELECT a.*, b.*, EXISTS(
            SELECT 1 FROM mnemonikon_history WHERE store_id=d.old_id)
            FROM copies d JOIN lcm_message_rows a ON a.store_id=d.old_id
            JOIN lcm_message_rows b ON b.store_id=d.target ORDER BY d.old_id"""):
        h.update(_digest(*row))
    return h.hexdigest()


def _repair_copy(db, *, expected=None, backup_version=None):
    """Repair a private copy by default. In-place mode verifies the preview inside the write lock."""
    if not is_packed(db) or not unified(db):
        raise ValueError("requires a packed unified archive")
    counts = Counter()
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if expected is not None and db.execute("PRAGMA data_version").fetchone() != backup_version:
            raise ValueError("archive changed during backup, retry with writers paused")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "lcm_embedding_backfill_inflight" in tables:
            _check(db, "SELECT 1 FROM lcm_embedding_backfill_inflight LIMIT 1")
        _check(db, "SELECT 1 FROM sqlite_schema WHERE name='mnemonikon_replays'")
        db.execute("CREATE TEMP TABLE copies(old_id INTEGER PRIMARY KEY, target INTEGER NOT NULL)")
        db.executemany("INSERT INTO copies VALUES (?,?)", _plan(db, counts))
        counts["rows"] = db.execute("SELECT count(*) FROM copies").fetchone()[0]
        if not counts["rows"]:
            if expected is not None:
                raise ValueError("no matching replay plan")
            return dict(counts)
        digest = _plan_digest(db)
        if expected is not None and digest != expected:
            raise ValueError("replay plan changed, repeat the rehearsal")
        _check(db, """SELECT 1 FROM copies a JOIN copies b ON a.target=b.old_id""")
        _check(db, """SELECT 1 FROM copies d JOIN lcm_message_rows a ON a.store_id=d.old_id
            JOIN lcm_message_rows b ON b.store_id=d.target WHERE
            a.session_id IS NOT b.session_id OR a.source IS NOT b.source OR a.source='codex'
            OR a.conversation_id IS NOT b.conversation_id OR a.role IS NOT b.role
            OR a.content IS NOT b.content OR a.tool_calls IS NOT b.tool_calls
            OR a.tool_name IS NOT b.tool_name OR a.tool_call_id IS NOT b.tool_call_id
            OR a.payload_id IS NOT b.payload_id OR a.store_id<=b.store_id""")
        db.execute("""CREATE TABLE mnemonikon_replays(
            old_id INTEGER PRIMARY KEY, target INTEGER NOT NULL, stamp REAL, tokens INTEGER,
            ingested REAL, observed REAL, origin TEXT, shared INTEGER NOT NULL)""")
        db.execute("""INSERT INTO mnemonikon_replays
            SELECT old_id,target,timestamp,token_estimate,ingested_at,observed_at,observed_at_source,
            EXISTS(SELECT 1 FROM mnemonikon_history WHERE store_id=old_id)
            FROM copies JOIN lcm_message_rows ON store_id=old_id""")
        db.execute("CREATE INDEX mnemonikon_target ON mnemonikon_replays(target)")
        db.execute("""CREATE TRIGGER mnemonikon_forget_replays AFTER DELETE ON lcm_message_rows
            BEGIN DELETE FROM mnemonikon_replays WHERE target=old.store_id; END""")
        if "lcm_chunk_meta" in tables:
            # A retained row must have coverage for every active embedding profile it replaces.
            _check(db, """SELECT 1 FROM lcm_chunk_meta x JOIN copies d ON d.old_id=x.store_id
                WHERE x.archived=0 AND NOT EXISTS (SELECT 1 FROM lcm_chunk_meta y
                WHERE y.store_id=d.target AND y.identity_hash=x.identity_hash AND y.archived=0
                AND y.char_start=x.char_start AND y.char_end=x.char_end) LIMIT 1""")
            for table in ("lcm_chunk_vectors", "lcm_chunk_binary"):
                db.execute(f"""DELETE FROM {table} WHERE (chunk_id,identity_hash) IN
                    (SELECT chunk_id,identity_hash FROM lcm_chunk_meta WHERE store_id IN
                    (SELECT old_id FROM copies))""")
            counts["chunks"] = db.execute("""DELETE FROM lcm_chunk_meta WHERE store_id IN
                (SELECT old_id FROM copies)""").rowcount
            if counts["chunks"]:
                db.execute("UPDATE lcm_embedding_profile SET data_version=data_version+1 WHERE task='chunk'")
        removed = db.execute("DELETE FROM lcm_message_rows WHERE store_id IN (SELECT old_id FROM copies)").rowcount
        if removed != counts["rows"]:
            raise ValueError("incomplete repair")
        _check(db, """SELECT 1 FROM mnemonikon_replays r LEFT JOIN lcm_message_rows m ON m.store_id=r.target
            WHERE m.store_id IS NULL OR r.shared != EXISTS(
                SELECT 1 FROM mnemonikon_history WHERE store_id=r.target) LIMIT 1""")
        _check(db, "PRAGMA foreign_key_check")
        db.execute("INSERT INTO messages_fts(messages_fts,rank) VALUES('integrity-check',1)")
    return dict(counts, plan=digest)


def _run(source, output, apply=None):
    if output.parent.stat().st_mode & 0o077 or output.parent.stat().st_uid != os.getuid():
        raise ValueError("output directory must be private")
    mode = "rw" if apply is not None else "ro"
    if apply is not None:
        if len(apply) != 64 or any(c not in "0123456789abcdef" for c in apply):
            raise ValueError("expected the plan digest from a successful rehearsal")
        if source.is_symlink() or source.name != "lcm.db":
            raise ValueError("expected the profile lcm.db")
        from .unified import check_profile
        check_profile(source.absolute().parent, (source.parent / "archive-id").read_text().strip())
    with closing(sqlite3.connect(source.absolute().as_uri() + "?mode=" + mode, uri=True)) as src:
        if not is_packed(src) or not unified(src):
            raise ValueError("requires a packed unified archive")
        if src.execute("SELECT 1 FROM sqlite_schema WHERE name='mnemonikon_replays'").fetchone():
            raise ValueError("archive already repaired")
        version = src.execute("PRAGMA data_version").fetchone()
        os.close(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(output)) as dest:
            src.backup(dest, pages=2048)
            if apply is None:
                result = _repair_copy(dest)
            if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("invalid output")
        if apply is not None:
            src.execute("PRAGMA synchronous=FULL")
            result = _repair_copy(src, expected=apply, backup_version=version)
        return dict(result, applied=apply is not None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path, help="new file inside a private directory")
    parser.add_argument("--apply", metavar="PLAN",
                        help="modify the source only for this rehearsed plan. Output becomes the pre-repair backup")
    args = parser.parse_args()
    try:
        result = _run(args.source, args.output, args.apply)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
