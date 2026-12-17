"""Bound the service's lexical arm before opening potentially large message bodies."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import hashlib
import re
import sqlite3
import time
import unicodedata

from .packed_archive import physical_messages
from .search_query import extract_search_terms, sanitize_fts5_query


# Hermes records some controller events with a user role. Match only known
# envelopes at the start, not a quotation inside a normal conversation.
_NOTICE = re.compile(
    r"^\s*\[(?:IMPORTANT:\s+(?:Background process\s+|\d+\s+background process(?:es)?\s+"
    r"(?:completed|results arrived))|ASYNC DELEGATION (?:BATCH COMPLETE|TASK FAILED|COMPLETE)\b"
    r"|System: (?:Your previous response was truncated|The previous response was cut off|"
    r"Your previous tool call)|Your active task list was preserved across context compression\])",
    re.IGNORECASE,
)


def is_notice(text):
    return bool(_NOTICE.match(text))


def fingerprint(text):
    # Compare complete protected messages, never just their matching excerpts.
    return hashlib.sha256(text.strip().encode("utf-8")).digest()


def _anchor(text, terms):
    for term in terms:
        match = re.search(r"(?<![^\W_])" + re.escape(term) + r"(?![^\W_])", text, re.IGNORECASE)
        if match:
            return match.start()
    # unicode61 also matches combining marks and unaccented spellings.
    def fold(token):
        return "".join(c for c in unicodedata.normalize("NFD", token.casefold())
                       if not unicodedata.combining(c))

    wanted = {fold(token) for term in terms for token in re.findall(r"[^\W_]+", term)}
    for match in re.finditer(r"(?:[^\W_]|[\u0300-\u036f])+", text):
        if fold(match[0]) in wanted:
            return match.start()
    return 0


def conversation_matches(engine, query, limit, deadline):
    safe = sanitize_fts5_query(query)
    if not safe:
        return {"results": []}
    terms = extract_search_terms(safe)
    rows = []
    seen = set()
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
            """, (safe, limit * 4))
            for (key,) in cursor:
                if time.monotonic() >= until:
                    break
                record = db.execute("""SELECT session_id,source,role,timestamp,content
                                       FROM messages WHERE store_id=?""", (key,)).fetchone()
                if not record or not record[4] or record[2] not in ("user", "assistant"):
                    continue
                session, source, role, timestamp, text = record
                if is_notice(text):
                    continue
                key_hash = fingerprint(text)
                if key_hash in seen:
                    continue
                seen.add(key_hash)
                anchor = _anchor(text, terms)
                start = max(0, anchor - 70)
                snippet = text[start:start + 300]
                rows.append(dict(store_id=key, session_id=session, source=source, role=role,
                                 timestamp=timestamp, snippet=snippet, content_offset=start, word_start=anchor,
                                 from_current_session=session == engine.current_session_id))
                if len(rows) >= limit:
                    break
    except sqlite3.Error:
        if not rows:
            return {"error": "full-text arm unavailable"}
    return {"results": rows}
