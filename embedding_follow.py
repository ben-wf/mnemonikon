"""Incrementally embed newly archived text using an explicitly enabled offline worker."""
from __future__ import annotations

from contextlib import closing
from contextvars import copy_context
import fcntl
import logging
from pathlib import Path
import sqlite3
import threading

from .chunking import full_message_chunks
from .embedding_provider import LocalQwenProvider, resolve_provider
from .service_fts import is_notice
from .vector_store import VectorStore

logger = logging.getLogger(__name__)
_INTERVAL = 60
_SOURCE_BATCH = 16
_ENROLLMENT = "lcm_local_embedding_since_"
CURSOR = "lcm_local_embedding_cursor_"


def migrate_frontiers(db):
    """Keep the original source frontiers when upgrading a local index."""
    for old, new in (("lcm_local_e5_since_", _ENROLLMENT), ("lcm_local_e5_cursor_", CURSOR)):
        for key, value in db.execute("SELECT key,value FROM metadata WHERE key GLOB ?", (old+"*",)).fetchall():
            target = new + key[len(old):]
            existing = db.execute("SELECT value FROM metadata WHERE key=?", (target,)).fetchone()
            if existing is None:
                db.execute("INSERT INTO metadata(key,value) VALUES (?,?)", (target, value))
            elif existing[0] != value:
                raise ValueError("Conflicting local indexing positions")
            db.execute("DELETE FROM metadata WHERE key=?", (key,))


def enroll(path, *, include_history=False):
    """Capture both frontiers in one transaction on first activation."""
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        if db.execute("SELECT 1 FROM metadata WHERE key=?", (_ENROLLMENT + "chunk",)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        migrate_frontiers(db)
        for task, query in (
            ("chunk", "SELECT COALESCE(MAX(store_id),0) FROM messages"),
            ("summary", "SELECT COALESCE(MAX(node_id),0) FROM summary_nodes"),
        ):
            if include_history:
                query = "SELECT 0"
            db.execute(f"INSERT OR IGNORE INTO metadata(key,value) VALUES (?,({query}))",
                       (_ENROLLMENT + task,))


def _profile(store, task):
    return store._current_chunk_profile() if task == "chunk" else store._current_profile()


def follow_cursor(db, task, identity_hash):
    """Last processed source row. A new task starts at its enrollment frontier."""
    return int(db.execute(
        "SELECT COALESCE((SELECT value FROM metadata WHERE key=?),"
        "(SELECT value FROM metadata WHERE key=?))",
        (CURSOR + identity_hash, _ENROLLMENT + task),
    ).fetchone()[0])


HAS_CALLS_SQL = "tool_calls IS NOT NULL AND tool_calls NOT IN ('[]','null','')"
CONVERSATION_SQL = f"role IN ('user','assistant') AND NOT ({HAS_CALLS_SQL})"


def conversation_text(text):
    return bool(text and text.strip()) and not is_notice(text)


def _follow_batch(store, provider, task, stop):
    db = store.connection
    profile = _profile(store, task)
    if profile is None or (profile["provider"], profile["model_name"]) != (
        provider.provider_id, provider.model_id
    ):
        raise ValueError(f"Run /lcm embed warmup for the configured {task} profile")
    identity = store._identity_from_profile(profile)
    key = CURSOR + identity.identity_hash
    cursor = follow_cursor(db, task, identity.identity_hash)
    visible = (" AND suppressed_at IS NULL" if task == "summary"
               and "suppressed_at" in store._table_columns("summary_nodes") else "")
    if task == "chunk":
        # Keep the cursor moving over excluded rows without reading pooled tool bodies.
        query = f"""SELECT store_id, CASE WHEN {CONVERSATION_SQL}
                    THEN content END FROM messages WHERE store_id>? ORDER BY store_id LIMIT ?"""
    else:
        query = ("SELECT node_id,summary FROM summary_nodes WHERE depth=0 AND node_id>? "
                 f"{visible} ORDER BY node_id LIMIT ?")
    sources = db.execute(query, (cursor, _SOURCE_BATCH)).fetchall()
    if not sources:
        return False

    if not _publish(store, provider, stop, sources, task, identity, visible):
        return False
    with store._write_transaction():
        db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", (key, str(sources[-1][0])))
    return len(sources) == _SOURCE_BATCH


def _publish(store, provider, stop, sources, task, identity, visible=""):
    db = store.connection
    work = []
    original = {}
    for source_id, text in sources:
        original[source_id] = text
        if task == "summary":
            if not text or not text.strip():
                continue
            if not db.execute("SELECT 1 FROM lcm_embedding_meta WHERE identity_hash=? AND embedded_id=?",
                              (identity.identity_hash, str(source_id))).fetchone():
                work.append((source_id, None, text))
        else:
            if not conversation_text(text):
                continue
            known = {r[0] for r in db.execute(
                "SELECT chunk_index FROM lcm_chunk_meta WHERE store_id=? AND identity_hash=?",
                (source_id, identity.identity_hash))}
            for chunk in full_message_chunks(source_id, text):
                if chunk.chunk_index not in known:
                    work.append((source_id, chunk, chunk.text))

    # The provider streams small batches. Published spans survive interruption;
    # the cursor advances only after every corresponding source is accounted for.
    done = 0
    for batch in provider.embed_follow_batches([item[2] for item in work]):
        if stop.is_set():
            return False
        with store._write_transaction():
            active = _profile(store, task)
            if active is None or active["identity_hash"] != identity.identity_hash:
                raise RuntimeError("Embedding profile changed during automatic indexing")
            for index, vector in zip(batch.indexes, batch.vectors, strict=True):
                if index != done:
                    raise RuntimeError("Unexpected local embedding batch order")
                done += 1
                source_id, chunk, _ = work[index]
                sql = (f"SELECT content FROM messages WHERE store_id=? AND {CONVERSATION_SQL}"
                       if chunk is not None
                       else "SELECT summary FROM summary_nodes WHERE node_id=?" + visible)
                current = db.execute(sql, (source_id,)).fetchone()
                if current is None or current[0] != original[source_id]:
                    # Retry discovery against the live source. Never resurrect a GC'd span.
                    raise RuntimeError("Archive source changed during automatic indexing")
                if chunk is None:
                    store.record_embedding(str(source_id), "summary", provider.model_id, vector, identity=identity)
                else:
                    store.record_chunk_embedding(chunk.chunk_id, provider.model_id, vector,
                        store_id=source_id, chunk_index=chunk.chunk_index, char_start=chunk.char_start,
                        char_end=chunk.char_end, token_estimate=chunk.token_estimate, identity=identity)
    if done != len(work):
        raise RuntimeError("Local embedding worker returned an incomplete batch")
    return True


def follow_once(path, config, stop):
    if not (config.embeddings_enabled and config.embedding_auto_index
            and config.embedding_provider == LocalQwenProvider.provider_id):
        return False
    # Multiple Hermes processes can serve the same archive.
    with Path(str(path) + ".embedding-follow.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        enroll(path)
        provider = resolve_provider(config, for_backfill=True)
        with closing(VectorStore(path, config=config)) as store:
            store.ensure_chunk_schema()
            more = False
            for task in ("summary", "chunk"):
                if stop.is_set():
                    break
                try:
                    more = _follow_batch(store, provider, task, stop) or more
                except Exception:
                    logger.warning("LCM automatic %s indexing deferred; will retry", task, exc_info=True)
            return more


def start_following(path, config):
    """Follow this archive while its registered engine is running."""
    stop = threading.Event()
    # Establish the starting position before Hermes accepts a new turn.
    try:
        enroll(path)
    except sqlite3.Error:
        logger.warning("LCM could not initialize automatic indexing; will retry", exc_info=True)

    def run():
        logger.info("LCM automatic local indexing started for messages and leaf summaries")
        delay = 0
        while not stop.wait(delay):
            try:
                more = follow_once(path, config, stop)
            except Exception:
                logger.warning("LCM automatic indexing deferred; will retry", exc_info=True)
                more = False
            delay = 1 if more else _INTERVAL

    threading.Thread(target=copy_context().run, args=(run,), daemon=True, name="lcm-local-embedding-follow").start()
    return stop
