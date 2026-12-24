"""Reconcile local Desktop turns from protected LCM rows and Hermes delivery metadata."""

from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import threading
import time

from .local_client import pending_db, ServiceError
from .packed_archive import physical_messages
from .reconciliation import Receipts, checkpoint
from .shared_context import MARKER

logger = logging.getLogger(__name__)


def _reader(path):
    return sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=.5)


def _admission(state, session, stamp):
    # The gateway writes the native ticket marker into the creation policy.
    # A client label by itself gives no access. Never select host chat bodies.
    candidates = state.execute("""
        SELECT m.id, a.admission_id, a.status, a.outcome
        FROM messages m JOIN sessions s ON s.id=m.session_id
        JOIN session_admissions a ON a.target_session_id=m.session_id
          AND a.admission_id=m.platform_message_id
        JOIN state_meta p ON p.key='gateway.local_policy.v1:' || m.session_id
        WHERE m.session_id=? AND m.role='user' AND m.timestamp=? AND m.active=1
          AND m.display_kind IS NULL AND s.parent_session_id IS NULL
          AND s.created_source IN ('gui','desktop')
          AND json_extract(p.value,'$.policy.source')='gui'
          AND json_extract(p.value,'$.policy.platform')='desktop'
          AND json_extract(p.value,'$.policy.safe_mode') IS 0
          AND json_extract(p.value,'$.policy.ignore_user_config') IS 0
          AND (json_type(json_extract(p.value,'$.policy.config_json'),'$.desktop_local')='true'
            OR json_type(json_extract(p.value,'$.policy.request_json'),'$.desktop_local')='true')
          AND json_extract(a.payload_json,'$.surface_v1.client.kind')='desktop'
        LIMIT 2
    """, (session, stamp)).fetchall()
    if len(candidates) != 1:
        return None
    start, turn, status, outcome = candidates[0]
    if status != "terminal":
        return ()
    if outcome != "completed" or not turn:
        return None
    # Require a final assistant reply before the next user message, not an
    # intermediate tool request. Its exact host timestamp must survive in LCM.
    answer = state.execute("""
        SELECT timestamp, finish_reason, display_kind, tool_calls IS NULL
        FROM messages WHERE session_id=? AND id>? AND active=1 AND role='assistant'
        AND id<COALESCE((SELECT MIN(id) FROM messages WHERE session_id=?
                         AND id>? AND role='user'), 9223372036854775807)
        ORDER BY id DESC LIMIT 1
    """, (session, start, session, start)).fetchone()
    if not answer or answer[1] not in ("stop", "end_turn") or answer[2] is not None or not answer[3]:
        return None
    return turn, answer[0]


def _already_delivered(db, key, turn, end):
    """A replay may lack a following reply. Require both original protected receipts."""
    from .archive_items import ArchiveItems

    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='mnemonikon_items'").fetchone():
        return False
    rows = db.execute("""SELECT b.session_id,b.source,b.role,b.observed_at,b.ingested_at,b.content,i.row_hash,
            c.session_id,c.source,c.role,c.observed_at,c.ingested_at,c.content,j.row_hash
        FROM lcm_message_rows a
        JOIN mnemonikon_items i ON i.source='hermes' AND i.thread_id=a.session_id AND i.turn_id=?
        JOIN lcm_message_rows b ON b.store_id=i.store_id AND b.session_id=a.session_id
        JOIN mnemonikon_items j ON j.source=i.source AND j.thread_id=i.thread_id AND j.turn_id=i.turn_id
        JOIN lcm_message_rows c ON c.store_id=j.store_id AND c.session_id=a.session_id
        WHERE a.store_id=? AND b.store_id<>a.store_id AND b.role='user' AND b.source='desktop'
          AND b.observed_at=a.observed_at AND b.content=a.content AND b.tool_calls IS NULL
          AND c.role='assistant' AND c.source='desktop' AND c.observed_at=? AND c.tool_calls IS NULL
          AND i.item_id=CAST(b.store_id AS TEXT) AND j.item_id=CAST(c.store_id AS TEXT)
          AND c.store_id>b.store_id AND NOT EXISTS (SELECT 1 FROM lcm_message_rows z
              WHERE z.session_id=a.session_id AND z.role='user' AND z.store_id>b.store_id AND z.store_id<c.store_id)
        LIMIT 1""", (turn, key, end)).fetchone()
    fields = ("session_id", "source", "role", "observed_at", "ingested_at", "content")
    return bool(rows and all(ArchiveItems._row_hash(dict(zip(fields, rows[i:i+6]))) == rows[i+6]
                             for i in (0, 7)))


def _deliver(db, table, state, client, key):
    user = db.execute(f"""SELECT session_id, observed_at FROM {table}
        WHERE store_id=? AND source='desktop' AND role='user'
          AND observed_at_source='host_message_timestamp'""", (key,)).fetchone()
    if not user:
        return "excluded"
    session, stamp = user
    pair = _admission(state, session, stamp)
    if pair is None:
        return "excluded"
    if not pair:
        return "waiting"
    turn, end = pair
    ids = db.execute(f"""SELECT store_id FROM {table}
        WHERE session_id=? AND source='desktop' AND store_id>? AND role='assistant'
          AND observed_at=? AND observed_at_source='host_message_timestamp'
          AND tool_calls IS NULL
          AND store_id<COALESCE((SELECT MIN(store_id) FROM {table}
              WHERE session_id=? AND store_id>? AND role='user'),9223372036854775807)
        LIMIT 2""", (session, key, end, session, key)).fetchall()
    if not ids:
        if table == "lcm_message_rows" and _already_delivered(db, key, turn, end):
            return "delivered"
        return "waiting"
    if len(ids) != 1:
        return "excluded"
    rows = db.execute(f"""SELECT store_id,role,content,observed_at FROM {table}
        WHERE session_id=? AND store_id IN (?,?) AND source='desktop'
          AND tool_calls IS NULL ORDER BY store_id""", (session, key, ids[0][0])).fetchall()
    if ([(r[1], r[3]) for r in rows] != [("user", stamp), ("assistant", end)]
            or any(not isinstance(r[2], str) or not r[2].strip() or MARKER in r[2]
                   or len(r[2]) > 200_000 for r in rows)):
        return "excluded"
    for item, role, content, timestamp in rows:
        client.request("ingest", source="hermes", thread_id=session, turn_id=turn,
                       item_id=str(item), role=role, timestamp=timestamp, content=content)
    return "delivered"


def reconcile(bridge, home, after):
    """Keep only archive keys and retry times off the two read-only sources."""
    with (pending_db(bridge.client, bridge.desktop_adapter) as q,
          closing(_reader(bridge.store.db_path)) as db,
          closing(_reader(Path(home) / "state.db")) as state):
        q.execute("CREATE TABLE IF NOT EXISTS desktop_cursor (slot INTEGER PRIMARY KEY, last_id INTEGER)")
        q.execute("""CREATE TABLE IF NOT EXISTS desktop_work (
            key INTEGER PRIMARY KEY, since INTEGER, due INTEGER, blocked INTEGER DEFAULT 0)""")
        table = physical_messages(db)
        q.execute("BEGIN IMMEDIATE")
        row = q.execute("SELECT last_id FROM desktop_cursor WHERE slot=1").fetchone()
        cursor = max(after, row[0] if row else after)
        batch = db.execute(f"""SELECT store_id,source,role FROM {table}
            WHERE store_id>? ORDER BY store_id LIMIT 512""", (cursor,)).fetchall()
        now = int(time.time())
        if batch:
            q.executemany("INSERT OR IGNORE INTO desktop_work(key,since,due) VALUES(?,?,0)",
                          [(i, now) for i, source, role in batch if source == "desktop" and role == "user"])
            q.execute("INSERT OR REPLACE INTO desktop_cursor VALUES(1,?)", (batch[-1][0],))
        q.commit()
        tasks = q.execute("""SELECT key,since FROM desktop_work
            WHERE key>? AND blocked=0 AND due<=? ORDER BY due,key LIMIT 16""", (after, now)).fetchall()
        for key, since in tasks:
            # No transaction across the socket. Service receipts deduplicate
            # concurrent Hermes processes and retry after either message.
            try:
                status = _deliver(db, table, state, bridge.client, key)
            except ServiceError as exc:
                if str(exc) not in {"item_conflict", "stale_reference", "invalid_request", "thread_deleted"}:
                    raise
                status = "blocked"
            if status == "blocked" or (status == "waiting" and now - since > 86400):
                # A very late admission can recover on the next audit. Identity
                # conflicts stay blocked until an operator reviews them.
                q.execute("UPDATE desktop_work SET blocked=? WHERE key=?", (2 if status == "waiting" else 1, key))
                logger.warning("Mnemonikon Desktop delivery requires review")
            elif status == "waiting":
                q.execute("UPDATE desktop_work SET due=? WHERE key=?", (now+4, key))
            else:
                q.execute("DELETE FROM desktop_work WHERE key=?", (key,))
        return len(batch) == 512 or len(tasks) == 16


def audit_desktop(bridge, home, after, receipts, cursor):
    """Bound each page, revisiting late admissions and holes behind the live cursor."""
    with (closing(_reader(bridge.store.db_path)) as db,
          closing(_reader(Path(home) / "state.db")) as state,
          pending_db(bridge.client, bridge.desktop_adapter) as q):
        table = physical_messages(db)
        batch = db.execute(f"""SELECT store_id FROM {table}
            WHERE store_id>? AND source='desktop' AND role='user'
            ORDER BY store_id LIMIT 128""", (max(after, cursor),)).fetchall()
        for (key,) in batch:
            waiting = q.execute("SELECT blocked FROM desktop_work WHERE key=?", (key,)).fetchone()
            if waiting and waiting[0] != 2:
                continue
            try:
                status = _deliver(db, table, state, receipts, key)
                if waiting and status == "delivered":
                    q.execute("DELETE FROM desktop_work WHERE key=? AND blocked=2", (key,))
            except ServiceError as exc:
                if str(exc) == "thread_deleted":
                    continue
                if str(exc) not in {"item_conflict", "stale_reference", "invalid_request"}:
                    raise
                q.execute("INSERT OR REPLACE INTO desktop_work VALUES(?,?,0,1)", (key, int(time.time())))
                logger.warning("Mnemonikon Desktop history requires review")
        if len(batch) == 128:
            return batch[-1][0]
        checkpoint(q)
        return 0


def start(bridge, home, after):
    from .hermes_bridge import retry_approved

    stop = threading.Event()

    def run():
        failed = set()
        check_at = cursor = 0
        while not stop.is_set():
            more = False
            if after is not None:
                try:
                    more = reconcile(bridge, home, after)
                    failed.discard("desktop")
                except Exception:
                    if "desktop" not in failed:
                        logger.warning("Mnemonikon Desktop reconciliation deferred")
                    failed.add("desktop")
            try:
                retry_approved(bridge)
                failed.discard("queue")
            except Exception:
                if "queue" not in failed:
                    logger.warning("Mnemonikon pending delivery deferred")
                failed.add("queue")
            if time.monotonic() >= check_at and "desktop" not in failed:
                try:
                    receipts = Receipts(bridge.client, "hermes")
                    if not cursor:
                        retry_approved(bridge, receipts)
                    if after is not None:
                        cursor = audit_desktop(bridge, home, after, receipts, cursor)
                    if not cursor:
                        check_at = time.monotonic() + 300
                        logger.info("Mnemonikon Hermes history check completed")
                    failed.discard("audit")
                except Exception:
                    check_at = time.monotonic() + 60
                    if "audit" not in failed:
                        logger.warning("Mnemonikon Hermes history check deferred")
                    failed.add("audit")
            stop.wait(.1 if more else 4)

    threading.Thread(target=run, daemon=True, name="mnemonikon-hermes").start()
    return stop
