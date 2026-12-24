"""Stable source identities and replay handling for one Mnemonikon profile."""

from __future__ import annotations

import hashlib
import json
import re
import uuid

from .core import MemoryCore
from .ingest_protection import protect_message_for_ingest
from .retention import schema as retirement_schema
from .service_fts import is_notice
from .store import _normalize_observed_at
from .tokens import _fallback_token_estimate


class ItemError(ValueError):
    """Public errors contain a fixed code only."""


def _digest(*values) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise ItemError("invalid_request")
    return value


def _identity(value):
    value = _text(value, 512)
    if value != value.strip() or not value.isprintable():
        raise ItemError("invalid_request")
    return value


class ArchiveItems:
    """Service receipts for imported messages and approved native originals."""

    def __init__(self, core: MemoryCore, *, ledger_history=False):
        self.ledger_history = ledger_history
        self.core = core
        self.store = core._storage.messages
        from .unified import unified
        self.unified = unified(self.store.connection)
        self.store._shared_history = ledger_history
        with self.store.write_transaction() as db:
            retirement_schema(db)
            db.execute("""
                CREATE TABLE IF NOT EXISTS mnemonikon_items (
                    source TEXT NOT NULL, thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    store_id INTEGER NOT NULL UNIQUE,
                    input_hash TEXT NOT NULL, row_hash TEXT NOT NULL,
                    PRIMARY KEY (source, thread_id, turn_id, item_id)
                ) WITHOUT ROWID
            """)
            columns = {r[1] for r in db.execute("PRAGMA table_info(mnemonikon_items)")}
            if "project" not in columns:
                db.execute("ALTER TABLE mnemonikon_items ADD COLUMN project TEXT")
            db.execute(
                "INSERT OR IGNORE INTO metadata(key,value) VALUES ('mnemonikon_archive_id',?)",
                (uuid.uuid4().hex,),
            )
            self.archive_id = db.execute(
                "SELECT value FROM metadata WHERE key='mnemonikon_archive_id'"
            ).fetchone()[0]

    @staticmethod
    def _row_hash(row):
        return _digest(row["session_id"], row["source"], row["role"], row["observed_at"],
                       row["ingested_at"], row["content"])

    def _reference(self, row):
        return f"mn1:{self.archive_id}:{row['store_id']}:{self._row_hash(row)}"

    def _approve(self, db, thread, item, role, content, observed, project):
        if project is not None or not re.fullmatch(r"[1-9][0-9]{0,18}", item) or int(item) >= 2**63:
            raise ItemError("invalid_request")
        row = self.store.get(int(item))
        if (not row or "replay_target" in row or row["session_id"] != thread or row["source"] not in ("desktop", "cli", "email")
                or row["role"] != role or row["tool_calls"] or row["content"] != content
                or row["observed_at"] != observed):
            raise ItemError("stale_reference")
        if db.execute("SELECT 1 FROM mnemonikon_items WHERE store_id=?", (int(item),)).fetchone():
            raise ItemError("item_conflict")
        return row

    def ingest(self, *, source, thread_id, turn_id, item_id, role, content, timestamp=None, project=None):
        key = tuple(map(_identity, (source, thread_id, turn_id, item_id)))
        if project is not None:
            _text(project, 4096)
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", source) or role not in ("user", "assistant"):
            raise ItemError("invalid_request")
        _text(content, 200_000)
        observed = _normalize_observed_at(timestamp)
        if timestamp is not None and observed is None:
            raise ItemError("invalid_request")
        if self.unified and source not in ("codex", "hermes"):
            raise ItemError("invalid_request")
        fingerprint = _digest(role, content, observed)
        session = f"{source}:{thread_id}"
        # The receipt and the protected message must commit together, even
        # when the sender disconnects after the insert and retries on restart.
        with self.store.write_transaction() as db:
            if db.execute("SELECT 1 FROM mnemonikon_retired WHERE source=? AND thread_id=?",
                          (source, thread_id)).fetchone():
                raise ItemError("thread_deleted")
            known = db.execute("""
                SELECT store_id, input_hash, row_hash, project FROM mnemonikon_items
                WHERE source=? AND thread_id=? AND turn_id=? AND item_id=?
            """, key).fetchone()
            if known:
                if known[1] != fingerprint or known[3] != project:
                    raise ItemError("item_conflict")
                row = self.store.get(known[0])
                if not row or self._row_hash(row) != known[2]:
                    raise ItemError("stale_reference")
            else:
                if self.unified and source == "hermes":
                    row = self._approve(db, thread_id, item_id, role, content, observed, project)
                    store_id = row["store_id"]
                    # Offline indexing can precede admission. Invalidate the filtered
                    # cache even if no new vectors will be generated for this row.
                    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='lcm_chunk_meta'").fetchone():
                        db.execute("""UPDATE lcm_embedding_profile SET data_version=data_version+1
                            WHERE task='chunk' AND identity_hash IN (
                                SELECT identity_hash FROM lcm_chunk_meta WHERE store_id=?)""", (store_id,))
                else:
                    message = protect_message_for_ingest(
                        {"role": role, "content": content, "timestamp": observed},
                        config=self.core._config, hermes_home=str(self.core.profile_dir), session_id=session,
                    )
                    store_id = self.store._insert_message(
                        session, message, _fallback_token_estimate(message["content"]), source, session,
                    )
                    row = self.store.get(store_id)
                db.execute("""
                    INSERT INTO mnemonikon_items
                    (source,thread_id,turn_id,item_id,store_id,input_hash,row_hash,project)
                    VALUES (?,?,?,?,?,?,?,?)
                """, (*key, store_id, fingerprint, self._row_hash(row), project))
            return {"ref": self._reference(row), "inserted": known is None}

    def _origin(self, row):
        record = self.store.connection.execute("""
            SELECT thread_id,turn_id,item_id,row_hash,project,source FROM mnemonikon_items WHERE store_id=?
        """, (row["store_id"],)).fetchone()
        origin = {"source": row["source"], "session_id": row["session_id"],
                  "observed_at": row["observed_at"], "role": row["role"]}
        if record:
            if record[3] != self._row_hash(row):
                raise ItemError("stale_reference")
            if self.unified and record[5] == "hermes":
                if record[0] != row["session_id"] or record[2] != str(row["store_id"]):
                    raise ItemError("stale_reference")
                origin.update(source="hermes", platform=row["source"])
            origin.update(thread_id=record[0], turn_id=record[1], item_id=record[2])
            if record[4] is not None:
                origin["project"] = record[4]
        elif self.ledger_history and row.get("replay_shared", True) and (
            not self.unified or self.store.connection.execute(
                "SELECT 1 FROM mnemonikon_history WHERE store_id=?",
                (row.get("replay_target", row["store_id"]),)).fetchone()
        ):
            # Native Ledger rows predate receipts and carry a platform in
            # source. Never manufacture a turn ID from a timestamp or position.
            origin.update(source="hermes", platform=row["source"],
                          thread_id=row["session_id"], item_id=str(row["store_id"]))
        else:
            return None
        return origin

    def fetch(self, *, ref, offset=0, limit=4000):
        match = re.fullmatch(r"mn1:([a-f0-9]{32}):([1-9][0-9]{0,18}):[a-f0-9]{64}", _text(ref, 128))
        if not match or match[1] != self.archive_id or int(match[2]) > 2**63 - 1:
            raise ItemError("stale_reference")
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 16000:
            raise ItemError("invalid_request")
        row = self.core.message(int(match[2]))
        if not row or row["role"] not in ("user", "assistant") or self._reference(row) != ref:
            raise ItemError("stale_reference")
        text = row["content"] or ""
        if offset > len(text):
            raise ItemError("invalid_request")
        origin = self._origin(row)
        if origin is None:
            raise ItemError("stale_reference")
        return {"ref": ref, "origin": origin, "offset": offset,
                "content": text[offset:offset + limit], "total_chars": len(text)}

    def _reply(self, origin):
        """A search term can occur only in the question. Attach a separately
        verifiable answer from the same recorded turn, never a nearby row."""
        if (origin["role"] != "user" or not origin.get("turn_id")
                or origin["source"] not in ("codex", "hermes")):
            return None
        keys = (origin["source"], origin["thread_id"], origin["turn_id"], origin.get("project"))
        match = self.store.connection.execute("""
            SELECT i.store_id FROM mnemonikon_items AS i
            JOIN messages AS m ON m.store_id=i.store_id
            WHERE i.source=? AND i.thread_id=? AND i.turn_id=? AND i.project IS ?
              AND m.role='assistant'
            ORDER BY i.store_id DESC LIMIT 1
        """, keys).fetchone()
        if not match:
            return None
        row = self.core.message(match[0])
        if not row or row["role"] != "assistant" or not row["content"] or is_notice(row["content"]):
            return None
        try:
            answer = self._origin(row)
        except ItemError:
            return None
        if not answer or tuple(answer.get(k) for k in ("source", "thread_id", "turn_id", "project")) != keys:
            return None
        return {"ref": self._reference(row), "origin": answer, "offset": 0,
                "content": row["content"][:300]}

    def recall(self, *, query, limit=6):
        _text(query, 4096)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ItemError("invalid_request")
        result = self.core.recall(query, limit=limit, verbatim_only=True)
        if "error" in result:
            raise ItemError("recall_failed")
        hits = []
        for hit in result["hits"]:
            row = self.core.message(hit["store_id"])
            start = hit["content_offset"]
            end = start + hit["content_returned_chars"]
            excerpt = hit.get("content", hit.get("snippet"))
            if (not row or row["role"] not in ("user", "assistant") or not excerpt
                    or (row["content"] or "")[start:end] != excerpt):
                continue
            origin = self._origin(row)
            if origin is None:
                continue
            hits.append({"ref": self._reference(row), "origin": origin,
                         "offset": start, "content": excerpt, "arms": hit["arms"],
                         "match_type": "text" if "fts" in hit["arms"] else "semantic"})
            reply = self._reply(origin)
            if reply:
                hits[-1]["reply"] = reply
        return {"hits": hits, "coverage": result["provenance"]["coverage"],
                "degraded": result.get("degraded", False)}
