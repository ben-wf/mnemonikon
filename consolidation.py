"""One-time transition for a verified packed Hermes seed plus Codex receipts."""

from contextlib import closing
import hashlib
import sqlite3

from .archive_items import ArchiveItems
from .unified import enable


def _files(directory):
    for path in sorted((directory / 'lcm-large-outputs').iterdir()):
        if path.is_symlink() or not path.is_file():
            raise ValueError("unexpected payload entry")
        with path.open('rb') as stream:
            yield path.name, hashlib.file_digest(stream, "sha256").digest()


def _verify(db):
    # Compare complete rows including packed payload IDs, DAG links and vector bytes.
    for table, keys in (
        ("lcm_message_rows", "store_id"), ("lcm_tool_payloads", "id"),
        ("summary_nodes", "node_id"), ("lcm_leaf_publications", "node_id"),
        ("lcm_chunk_meta", "chunk_id,identity_hash"), ("lcm_embedding_meta", "embedded_id,embedded_kind,identity_hash"),
        ("lcm_chunk_vectors", "chunk_id,identity_hash"), ("lcm_embedding_vectors", "embedded_id,identity_hash"),
    ):
        columns = [r[1] for r in db.execute(f"PRAGMA main.table_info({table})")]
        if not columns or not all(c.isidentifier() for c in columns):
            raise ValueError("unexpected schema")
        match = " AND ".join(f'n.{c} IS m.{c}' for c in columns)
        if db.execute(f"""SELECT 1 FROM native.{table} n LEFT JOIN main.{table} m USING({keys})
                           WHERE NOT ({match}) LIMIT 1""").fetchone():
            raise ValueError("divergent " + table)
        if table in ("summary_nodes", "lcm_leaf_publications", "lcm_tool_payloads"):
            if db.execute(f"SELECT count(*) FROM native.{table}").fetchone() != db.execute(
                    f"SELECT count(*) FROM main.{table}").fetchone():
                raise ValueError("extra " + table)
    for table in ("lcm_e5_passages", "lcm_chunk_binary", "lcm_embedding_binary",
                  "lcm_embedding_backfill_inflight", "lost_and_found", "lost_and_found_0"):
        if db.execute("SELECT 1 FROM native.sqlite_schema WHERE name=?", (table,)).fetchone():
            if db.execute(f"SELECT * FROM native.{table} EXCEPT SELECT * FROM main.{table} LIMIT 1").fetchone():
                raise ValueError("unmatched " + table)
    if db.execute("""SELECT 1 FROM main.lcm_message_rows m
            LEFT JOIN native.lcm_message_rows n USING(store_id)
            WHERE (n.store_id IS NULL) != (m.source IS 'codex') LIMIT 1""").fetchone():
        raise ValueError("unknown historical messages")
    if db.execute("""SELECT 1 FROM mnemonikon_retired r JOIN native.lcm_message_rows n
            ON r.thread_id=n.session_id WHERE r.source='hermes' LIMIT 1""").fetchone():
        raise ValueError("retired messages remain")
    if db.execute("SELECT * FROM native.mnemonikon_retired EXCEPT SELECT * FROM main.mnemonikon_retired").fetchone():
        raise ValueError("retirement mismatch")
    if db.execute("SELECT 1 FROM native.mnemonikon_files UNION ALL SELECT 1 FROM main.mnemonikon_files").fetchone():
        raise ValueError("pending payload cleanup")
    db.row_factory = sqlite3.Row
    try:
        for row in db.execute("""SELECT i.row_hash,m.* FROM main.mnemonikon_items i
                JOIN main.messages m USING(store_id)"""):
            if row["row_hash"] != ArchiveItems._row_hash(row):
                raise ValueError("stale receipt")
    finally:
        db.row_factory = None


def consolidate(native, directory, expected_id):
    """Run offline on private copies. Preserve the service identity and numeric IDs.

    Returns the number of historical user/assistant rows eligible with --ledger-history.
    Binding files, service restarts and removal of the old archive are separate operations.
    """
    if not expected_id or (native / "lcm.db").samefile(directory / "lcm.db"):
        raise ValueError("expected two distinct archives")
    if dict(_files(native)) != dict(_files(directory)):
        raise ValueError("different external payloads")
    with closing(sqlite3.connect((directory / "lcm.db").as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("ATTACH ? AS native", ((native / "lcm.db").as_uri() + "?mode=ro",))
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM main.metadata WHERE key='mnemonikon_archive_id' AND value=?",
                          (expected_id,)).fetchone():
            raise ValueError("archive identity mismatch")
        _verify(db)
        # Native session frontiers and per-conversation state are authoritative.
        # Keep the service's FTS checks, embedding cursors and archive identity.
        db.execute("DELETE FROM main.lcm_lifecycle_state")
        db.execute("INSERT INTO main.lcm_lifecycle_state SELECT * FROM native.lcm_lifecycle_state")
        db.execute("""INSERT OR REPLACE INTO main.metadata SELECT * FROM native.metadata
            WHERE key GLOB 'compaction_telemetry*' OR key GLOB 'ignored_active_*'""")
        db.execute("""UPDATE main.sqlite_sequence SET seq=max(seq,
            (SELECT seq FROM native.sqlite_sequence WHERE name='lcm_message_rows'))
            WHERE name='lcm_message_rows'""")
        enable(db)
        return db.execute("SELECT count(*) FROM mnemonikon_history").fetchone()[0]
