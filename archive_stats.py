"""Aggregate-only archive inventory. Never load a tool body or return individual rows."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

from .embedding_follow import CONVERSATION_SQL, HAS_CALLS_SQL
from .packed_archive import physical_messages
from .service_fts import is_notice
from .unified import unified


def _external_size(directory, stop):
    total = 0
    if directory.is_symlink():
        return None
    try:
        with os.scandir(directory) as files:
            for entry in files:
                if stop.is_set():
                    raise InterruptedError
                if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    except FileNotFoundError:
        return None if directory.exists() else 0
    except InterruptedError:
        raise
    except OSError:
        return None
    return total


def measure(path, history, stop):
    path = Path(path).absolute()
    stats = dict(measured_at=time.time(), conversations=0, covered=0, conversation_chunks=0,
                 calls=0, outputs=0, notices=0, other=0, technical_chunks=0,
                 sources={name: dict(messages=0, covered=0) for name in ("hermes", "codex")})
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.set_progress_handler(lambda: int(stop.is_set()), 10000)
        db.execute("BEGIN")
        stats["archive_id"] = db.execute(
            "SELECT value FROM metadata WHERE key='mnemonikon_archive_id'").fetchone()[0]
        table = physical_messages(db)
        allowed = "EXISTS(SELECT 1 FROM mnemonikon_items i WHERE i.store_id=m.store_id)"
        if history:
            allowed += (" OR EXISTS(SELECT 1 FROM mnemonikon_history h WHERE h.store_id=m.store_id)"
                        if unified(db) else " OR 1")
        chunks = {}
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='lcm_chunk_meta'").fetchone():
            chunks = dict(db.execute("""SELECT store_id, COUNT(*) FROM lcm_chunk_meta
                WHERE archived=0 AND identity_hash IN (SELECT identity_hash FROM lcm_embedding_profile
                 WHERE task='chunk' AND active=1 AND archived_at IS NULL) GROUP BY store_id"""))
        stats["indexed_chunks"] = sum(chunks.values())
        stats["rows"] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        stats["summaries"] = db.execute("SELECT COUNT(*) FROM summary_nodes").fetchone()[0]
        # Filter before expanding text. In packed archives payload_id is used only for tools.
        for key, source, role, calls, text, visible in db.execute(f"""
            SELECT store_id,source,role,{HAS_CALLS_SQL},
                   CASE WHEN {CONVERSATION_SQL} THEN content END,
                   CASE WHEN {CONVERSATION_SQL} THEN ({allowed}) END
              FROM {table} m"""):
            count = chunks.get(key, 0)
            if role == "tool":
                stats["outputs"] += 1
                stats["technical_chunks"] += count
            elif calls:
                stats["calls"] += 1
                stats["technical_chunks"] += count
            elif text and is_notice(text):
                stats["notices"] += 1
                stats["technical_chunks"] += count
            elif visible and text and text.strip():
                host = "codex" if source == "codex" else "hermes"
                stats["conversations"] += 1
                stats["conversation_chunks"] += count
                stats["covered"] += int(bool(count))
                stats["sources"][host]["messages"] += 1
                stats["sources"][host]["covered"] += int(bool(count))
            else:
                stats["other"] += 1
    stats["external_bytes"] = _external_size(path.parent / "lcm-large-outputs", stop)
    return stats


class Inventory:
    """Coalesce explicit requests and keep the interactive service queue free."""

    def __init__(self, path, history, stop):
        self.args = (path, history, stop)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.pending = None
        self.expires = 0

    def poll(self):
        # Called under the service dispatch lock. A completed scan is always
        # delivered at least once, even when it took longer than the cache TTL.
        if self.pending is not None and self.pending.done():
            try:
                result = self.pending.result()
            except Exception:
                self.pending = None
                raise
            if not self.expires:
                self.expires = time.monotonic() + 30
            if time.monotonic() < self.expires:
                return {"inventory": result}
            self.pending = None
        if self.pending is None:
            self.expires = 0
            self.pending = self.pool.submit(measure, *self.args)
        return {"inventory": None}

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
