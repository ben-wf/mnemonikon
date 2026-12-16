"""Bound the service's lexical arm before opening potentially large message bodies."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import time

from .packed_archive import physical_messages
from .search_query import build_snippet, extract_search_terms, sanitize_fts5_query


def conversation_matches(engine, query, limit, deadline):
    safe = sanitize_fts5_query(query)
    if not safe:
        return {"results": []}
    terms = extract_search_terms(safe)
    rows = []
    # Leave room for passage inference, hydration and verification.
    until = min(deadline, time.monotonic() + .42)
    uri = Path(engine._store.db_path).absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= until), 2000)
            from .unified import scope_reader
            table = "messages" if scope_reader(db, engine) else physical_messages(db)
            # FTS5 can traverse the matching rowids backwards without a global
            # sort. Filter on visible rows before expanding packed payloads.
            cursor = db.execute(f"""
                SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?
                  AND EXISTS (SELECT 1 FROM {table} AS m
                              WHERE m.store_id=messages_fts.rowid
                                AND m.role IN ('user','assistant'))
                ORDER BY rowid DESC LIMIT ?
            """, (safe, limit))
            for (key,) in cursor:
                if time.monotonic() >= until:
                    break
                record = db.execute("""SELECT session_id,source,role,timestamp,content
                                       FROM messages WHERE store_id=?""", (key,)).fetchone()
                if not record or not record[4] or record[2] not in ("user", "assistant"):
                    continue
                session, source, role, timestamp, text = record
                snippet = build_snippet(text, terms, width=260, mark_omissions=False)[:300]
                rows.append(dict(store_id=key, session_id=session, source=source, role=role,
                                 timestamp=timestamp, snippet=snippet, content_offset=text.find(snippet),
                                 from_current_session=session == engine.current_session_id))
    except sqlite3.Error:
        if not rows:
            return {"error": "full-text arm unavailable"}
    return {"results": rows}
