"""Read-only delivery checks. Only the service issues sharing receipts."""

from collections import defaultdict
from contextlib import closing
import hashlib
import json
import sqlite3
import time

from .local_client import ServiceError
from .packed_archive import physical_messages


class Receipts:
    """Short-lived metadata snapshot. Never hold an archive lock across IPC."""

    def __init__(self, client, source, *, all_projects=False):
        self.all_projects = all_projects
        self.original_projects = 0
        self.client = client
        self.source = source
        self.threads = defaultdict(dict)
        path = client.home / "profiles" / client.path.stem / "lcm.db"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            table = physical_messages(db)
            self.retired = {r[0] for r in db.execute(
                "SELECT thread_id FROM mnemonikon_retired WHERE source=?", (source,))}
            for tid, turn, item, project, fingerprint in db.execute(f"""
                SELECT i.thread_id,i.turn_id,i.item_id,i.project,i.input_hash
                FROM mnemonikon_items i JOIN {table} m ON m.store_id=i.store_id
                WHERE i.source=? AND (
                    (m.source=i.source AND m.session_id=i.source||':'||i.thread_id)
                    OR (i.source='hermes' AND m.session_id=i.thread_id
                        AND i.item_id=CAST(m.store_id AS TEXT) AND m.source IN ('cli','desktop','email')))
                ORDER BY i.thread_id,i.turn_id,i.item_id""", (source,)):
                self.threads[tid][turn, item] = project, fingerprint

    def request(self, method, **message):
        if method != "ingest" or message["source"] != self.source:
            raise ValueError("unexpected delivery")
        tid = message["thread_id"]
        if tid in self.retired:
            raise ServiceError("thread_deleted")
        known = self.threads.get(tid, {}).get((message["turn_id"], message["item_id"]))
        if known:
            # Mirror ArchiveItems' normalized input fingerprint, never the redacted text.
            timestamp = message.get("timestamp")
            values = [message["role"], message["content"], float(timestamp) if timestamp else None]
            digest = hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
            project = message.get("project")
            if known == (project, digest):
                return {"inserted": False}
            # A thread can move. Only the unrestricted audit may acknowledge
            # identical historical input without rebinding its original project.
            if (self.source == "codex" and self.all_projects and known[1] == digest
                    and known[0] and project and known[0].startswith("/") and project.startswith("/")):
                self.original_projects += 1
                return {"inserted": False}
        # Concurrent delivery and retirement are resolved atomically in ArchiveItems.
        return self.client.request(method, **message)


def checkpoint(queue):
    """Expose the last successful comparison without chat metadata."""
    queue.execute("""CREATE TABLE IF NOT EXISTS history_check (
        slot INTEGER PRIMARY KEY, completed_at INTEGER NOT NULL)""")
    queue.execute("INSERT OR REPLACE INTO history_check VALUES(1,?)", (int(time.time()),))
