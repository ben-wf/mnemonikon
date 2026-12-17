"""Resumable offline migration of shared conversation passages and leaf summaries."""

from __future__ import annotations

import argparse
import array
from contextlib import closing, contextmanager
import fcntl
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import sys

from .chunking import full_message_chunks
from .embedding_follow import CONVERSATION_SQL, CURSOR, conversation_text, migrate_frontiers
from .embedding_provider import LocalQwenProvider as Qwen
from .packed_archive import physical_messages
from .vector_store import EmbeddingIdentity, VectorStore


def identity(task):
    return EmbeddingIdentity.canonical(
        Qwen.provider_id, Qwen.model_name, "", Qwen.dim, "float32", "little", task
    ).identity_hash


def _digest(text):
    return hashlib.sha256(text.encode()).digest()


def _archive(db):
    row = db.execute(
        "SELECT value FROM metadata WHERE key='mnemonikon_archive_id'"
    ).fetchone()
    if not row or not row[0]:
        raise ValueError("A service-managed archive is required")
    return row[0]


def _bounds(db):
    return (
        db.execute(
            f"SELECT coalesce(max(store_id),0) FROM {physical_messages(db)}"
        ).fetchone()[0],
        db.execute("SELECT coalesce(max(node_id),0) FROM summary_nodes").fetchone()[0],
    )


def _sources(db, limits):
    rows = db.execute(
        f"""SELECT store_id, content FROM {physical_messages(db)}
        WHERE {CONVERSATION_SQL} AND store_id<=? AND length(content)>0 ORDER BY store_id""",
        (limits[0],),
    )
    for key, text in rows:
        if conversation_text(text):
            yield "chunk", key, text, 0
    visible = (
        "AND suppressed_at IS NULL"
        if any(
            r[1] == "suppressed_at"
            for r in db.execute("PRAGMA table_info(summary_nodes)")
        )
        else ""
    )
    for key, text, tokens in db.execute(
        f"""SELECT node_id,summary,source_token_count FROM summary_nodes
            WHERE depth=0 AND node_id<=? {visible} ORDER BY node_id""",
        (limits[1],),
    ):
        if text and text.strip():
            yield "summary", key, text, tokens or 0


def _manifest(db, limits, stage=None):
    """Fingerprint every eligible source, including IDs, span inputs and summary lengths."""
    state = hashlib.sha256()

    def remember(text):
        h = _digest(text)
        stage.execute("INSERT OR IGNORE INTO work(hash,text) VALUES(?,?)", (h, text))
        return h

    for task, key, text, tokens in _sources(db, limits):
        state.update(f"{task}:{key}:{tokens}:".encode())
        state.update(_digest(text))
        if stage is None:
            continue
        if task == "summary":
            stage.execute(
                "INSERT INTO leaves VALUES (?,?,?)", (str(key), tokens, remember(text))
            )
        else:
            for c in full_message_chunks(key, text):
                stage.execute(
                    "INSERT INTO chunks VALUES(?,?,?,?,?,?,?)",
                    (
                        c.chunk_id,
                        key,
                        c.chunk_index,
                        c.char_start,
                        c.char_end,
                        c.token_estimate,
                        remember(c.text),
                    ),
                )
    return state.digest()


def _seal(stamp, db, schema="main"):
    """Include the exact source-to-vector mapping, independently of inference."""
    digest = hashlib.sha256(stamp)
    for table in ("chunks", "leaves"):
        digest.update(table.encode())
        for row in db.execute(f"SELECT * FROM {schema}.{table} ORDER BY id"):
            digest.update(repr(tuple(row[:-1])).encode())
            digest.update(row[-1])
    return digest.digest()


def plan(db, stage):
    """Snapshot the mappings. Keep only cached vectors still needed after deletions."""
    stage.executescript("""
    CREATE TABLE IF NOT EXISTS work(hash BLOB PRIMARY KEY,text TEXT,vec BLOB) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS plan(archive,model,hi,leaf_hi,stamp);
    CREATE TABLE IF NOT EXISTS chunks(id TEXT PRIMARY KEY,source INTEGER,idx INTEGER,
        start INTEGER,end INTEGER,tokens INTEGER,hash BLOB) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS leaves(id TEXT PRIMARY KEY,tokens INTEGER,hash BLOB) WITHOUT ROWID;
    """)
    previous = stage.execute("SELECT archive,model FROM plan").fetchone()
    archive = _archive(db)
    if previous and tuple(previous) != (archive, identity("chunk")):
        raise ValueError("Wrong migration cache")
    with stage:
        for table in ("chunks", "leaves", "plan"):
            stage.execute(f"DELETE FROM {table}")
        limits = _bounds(db)
        stamp = _manifest(db, limits, stage)
        stage.execute(
            "INSERT INTO plan VALUES(?,?,?,?,?)",
            (archive, identity("chunk"), *limits, _seal(stamp, stage)),
        )
        stage.execute(
            "DELETE FROM work WHERE hash NOT IN (SELECT hash FROM chunks UNION SELECT hash FROM leaves)"
        )
    return stage.execute("SELECT COUNT(*) FROM work WHERE vec IS NULL").fetchone()[0]


def _validate(blob):
    if not isinstance(blob, bytes) or len(blob) != Qwen.dim * 4:
        raise ValueError("Missing or incomplete Qwen vector")
    values = array.array("f", blob)
    if sys.byteorder != "little":
        values.byteswap()
    if not math.isclose(sum(v * v for v in values), 1.0, abs_tol=0.001):
        raise ValueError("Invalid Qwen vector")


def compute(stage, provider):
    stage.execute(
        "CREATE INDEX IF NOT EXISTS pending_qwen ON work(hash) WHERE vec IS NULL"
    )
    while rows := stage.execute(
        "SELECT hash,text FROM work WHERE vec IS NULL LIMIT 16"
    ).fetchall():
        for batch in provider.embed_follow_batches([r[1] for r in rows]):
            with stage:
                for i, vector in zip(batch.indexes, batch.vectors, strict=True):
                    values = array.array("f", vector)
                    if sys.byteorder != "little":
                        values.byteswap()
                    blob = values.tobytes()
                    _validate(blob)
                    stage.execute(
                        "UPDATE work SET vec=?,text=NULL WHERE hash=?",
                        (blob, rows[i][0]),
                    )


def publish(db, stage):
    """Attach the verified plan read-only and change both active identities atomically."""
    db.execute(
        "ATTACH DATABASE ? AS prepared", (stage.absolute().as_uri() + "?mode=ro",)
    )
    try:
        db.execute("BEGIN IMMEDIATE")
        archive, model, hi, leaf_hi, stamp = db.execute(
            "SELECT * FROM prepared.plan"
        ).fetchone()
        if archive != _archive(db) or model != identity("chunk"):
            raise ValueError("Migration cache does not match the archive")
        if _seal(_manifest(db, (hi, leaf_hi)), db, "prepared") != stamp:
            raise ValueError(
                "Archive changed or migration mapping damaged. Refresh the plan first."
            )
        for (vec,) in db.execute("SELECT vec FROM prepared.work"):
            _validate(vec)
        now = VectorStore._now()
        migrate_frontiers(db)
        for task, cursor in (("chunk", hi), ("summary", leaf_hi)):
            active = db.execute(
                "SELECT provider FROM lcm_embedding_profile WHERE task=? AND active=1",
                (task,),
            ).fetchall()
            if len(active) != 1 or active[0][0] != "local-e5":
                raise ValueError("Expected an active E5 archive")
            key = identity(task)
            db.execute(
                "UPDATE lcm_embedding_profile SET active=0 WHERE task=?", (task,)
            )
            db.execute(
                """INSERT INTO lcm_embedding_profile(identity_hash,provider,model_name,
                dim,task,registered_at,active,data_version) VALUES(?,?,?,?,?,?,1,1)""",
                (key, Qwen.provider_id, Qwen.model_name, Qwen.dim, task, now),
            )
            db.execute(
                "INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                (CURSOR + key, str(cursor)),
            )
        key = identity("chunk")
        db.execute(
            """INSERT INTO lcm_chunk_meta(chunk_id,identity_hash,store_id,chunk_index,
                    char_start,char_end,token_estimate,embedded_at,archived)
                    SELECT id,?,source,idx,start,end,tokens,?,0 FROM prepared.chunks""",
            (key, now),
        )
        db.execute(
            """INSERT INTO lcm_chunk_vectors(chunk_id,identity_hash,vec)
                    SELECT id,?,vec FROM prepared.chunks JOIN prepared.work USING(hash)""",
            (key,),
        )
        key = identity("summary")
        db.execute(
            """INSERT INTO lcm_embedding_meta(embedded_id,embedded_kind,identity_hash,
                    embedded_at,source_token_count,archived)
                    SELECT id,'summary',?,?,tokens,0 FROM prepared.leaves""",
            (key, now),
        )
        db.execute(
            """INSERT INTO lcm_embedding_vectors(embedded_id,identity_hash,vec)
                    SELECT id,?,vec FROM prepared.leaves JOIN prepared.work USING(hash)""",
            (key,),
        )
        for table, target, task in (
            ("leaves", "embedding", "summary"),
            ("chunks", "chunk", "chunk"),
        ):
            count = db.execute(f"SELECT count(*) FROM prepared.{table}").fetchone()[0]
            for suffix in ("vectors", "meta"):
                actual = db.execute(
                    f"SELECT count(*) FROM lcm_{target}_{suffix} WHERE identity_hash=?",
                    (identity(task),),
                ).fetchone()[0]
                if count != actual:
                    raise ValueError("Incomplete migration")
        db.commit()
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("DETACH DATABASE prepared")


@contextmanager
def offline(directory):
    with (directory / "service.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (directory / "lcm.db.embedding-follow.lock").open("a+b") as follow:
            fcntl.flock(follow, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


def main():
    from .local_embedding_runtime import LocalEmbeddingRuntime
    from .service import _settings
    from .local_client import private_directory
    from .unified import check_profile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "activate"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--qwen-home", type=Path, default=Path.home() / ".mnemonikon")
    args = parser.parse_args()
    os.umask(0o077)
    private_directory(args.directory)
    private_directory(args.work, create=True)
    check_profile(args.directory)
    path = args.directory.absolute() / "lcm.db"
    stage = args.work / "migration.sqlite"
    if stage.is_symlink() or (stage.exists() and stage.stat().st_mode & 0o077):
        raise ValueError("Unsafe migration cache")
    config = _settings(qwen_home=args.qwen_home)
    if args.command == "prepare":
        with closing(sqlite3.connect(stage)) as dest:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                pending = plan(db, dest)
            print(f"{pending} distinct texts pending", flush=True)
            if pending:
                with closing(LocalEmbeddingRuntime(config)) as runtime:
                    provider = Qwen(
                        config.embedding_model, 120, home=config.local_qwen_home
                    )
                    provider.runtime = runtime
                    runtime.request(None, 60)
                    compute(dest, provider)
    else:
        with (
            offline(args.directory),
            closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db,
        ):
            publish(db, stage)
    print("Done", flush=True)


if __name__ == "__main__":
    main()
