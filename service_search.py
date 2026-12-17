"""Paged desktop search over admitted originals. No durable query history."""

from __future__ import annotations

from contextlib import closing, contextmanager
import math
import secrets
import sqlite3
import time

from .archive_items import ItemError, _digest, _text
from .search_query import extract_search_terms, sanitize_fts5_query
from .service_fts import _anchor, fingerprint, is_notice
from .service_vectors import REFERENCE_GAP, relevant_passages, score_floor
from .unified import scope

# Bound the memory used by a search even on unusually large profiles.
MAX_ROWS = 100_000


class DesktopSearch:
    def __init__(self, items):
        self.items = items
        self.pages = {}

    @contextmanager
    def _reader(self):
        with closing(sqlite3.connect(self.items.core.db_path.as_uri() + "?mode=ro", uri=True,
                                     timeout=.5)) as db:
            db.row_factory = sqlite3.Row
            db.create_function("fold", 1, lambda s: s.casefold() if s else "", deterministic=True)
            db.execute("BEGIN")
            scope(db, shared=True, history=self.items.ledger_history)
            db.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 8
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 2000)
            yield db

    def _scope(self, source, role, project, since, until):
        if source not in ("", "hermes", "codex") or role not in ("", "user", "assistant"):
            raise ItemError("invalid_request")
        if project != "":
            _text(project, 4096)
        for t in (since, until):
            if t is not None and (type(t) not in (int, float) or not math.isfinite(t)):
                raise ItemError("invalid_request")
        if since is not None and until is not None and since >= until:
            raise ItemError("invalid_request")
        clauses = ["m.role IN ('user','assistant')"]
        if not self.items.ledger_history:
            clauses.append("i.store_id IS NOT NULL")
        args = []
        for value, clause in (
            (source or None, "coalesce(i.source,'hermes')=?"),
            (role or None, "m.role=?"),
            (project or None, "instr(fold(i.project), fold(?))>0"),
            (since, "m.observed_at>=?"), (until, "m.observed_at<?"),
        ):
            if value is not None:
                clauses.append(clause)
                args.append(value)
        return " AND ".join(clauses), args

    def _vectors(self, db, query, where, args):
        from .embedding_provider import resolve_provider
        from .tools import _lcm_grep_embed_query
        from .vector_store import _load_numpy

        floor = score_floor(query)
        if floor is None:
            return [], False
        config = self.items.core._config
        if not config.embeddings_enabled or config.embedding_provider != "local-e5":
            return [], True
        profile = db.execute("""SELECT * FROM lcm_embedding_profile
            WHERE task='chunk' AND active=1 AND archived_at IS NULL
            ORDER BY registered_at DESC,identity_hash DESC LIMIT 1""").fetchone()
        if not profile or (profile["provider"], profile["model_name"], profile["dtype"],
                           profile["byteorder"]) != ("local-e5", config.embedding_model, "float32", "little"):
            return [], True
        vector = _lcm_grep_embed_query(resolve_provider(config), query, remaining_s=3)
        if len(vector) != profile["dim"] or not all(map(math.isfinite, vector)):
            return [], True
        # Request every score, without a global top-k. Resolve only chunks
        # that could contribute a hit or affect the scoped rank-30 threshold.
        identity = profile["identity_hash"]
        cache = getattr(config, "_service_passages", None)
        minimum = floor - REFERENCE_GAP
        ranked = cache.search(profile, vector, None, minimum=minimum) if cache else None
        if ranked is None:
            # Cache warming, or a profile too large for the resident matrix.
            np = _load_numpy()
            ranked = []
            cursor = db.execute("""SELECT chunk_id,vec FROM lcm_chunk_vectors
                WHERE identity_hash=? ORDER BY rowid DESC""", (identity,))
            q = np.asarray(vector, dtype=np.float32)
            while batch := cursor.fetchmany(2048):
                matrix = np.frombuffer(b"".join(blob for _, blob in batch), dtype="<f4")
                scores = matrix.reshape(len(batch), len(q)) @ q
                ranked.extend((key, float(score), "chunk")
                              for (key, _), score in zip(batch, scores) if score >= minimum)
            ranked.sort(key=lambda hit: -hit[1])

        scoped = []
        spans = {}
        for pos in range(0, len(ranked), 256):
            batch = [hit for hit in ranked[pos:pos+256] if hit[1] >= minimum]
            if not batch:
                break
            placeholders = ",".join("?" for _ in batch)
            spans.update((key, (row, start)) for key, row, start in db.execute(f"""
                SELECT c.chunk_id,c.store_id,c.char_start FROM lcm_chunk_meta c
                JOIN messages m ON m.store_id=c.store_id
                LEFT JOIN mnemonikon_items i ON i.store_id=m.store_id
                WHERE c.chunk_id IN ({placeholders}) AND c.identity_hash=?
                  AND c.archived=0 AND {where}""", [*(hit[0] for hit in batch), identity, *args]))
            scoped.extend(hit for hit in batch if hit[0] in spans)
            if len(scoped) >= 30:
                minimum = max(floor, min(.94, scoped[29][1] + REFERENCE_GAP))
        return [spans[key] for key, *_ in relevant_passages(scoped, query)], False

    def _rank(self, query, mode, source, role, project, since, until):
        if mode not in ("auto", "text", "semantic"):
            raise ItemError("invalid_request")
        where, args = self._scope(source, role, project, since, until)
        safe = sanitize_fts5_query(query)
        ranked = {}
        degraded = False
        with self._reader() as db:
            if mode != "semantic" and safe:
                rows = db.execute(f"""SELECT f.rowid FROM messages_fts f
                    JOIN messages m ON m.store_id=f.rowid
                    LEFT JOIN mnemonikon_items i ON i.store_id=m.store_id
                    WHERE messages_fts MATCH ? AND {where}
                    ORDER BY f.rowid DESC LIMIT ?""", [safe, *args, MAX_ROWS + 1])
                ranked = dict.fromkeys(row[0] for row in rows)
            if mode == "semantic" or (mode == "auto" and safe and not (
                    query.startswith('"') and query.endswith('"'))):
                try:
                    spans, degraded = self._vectors(db, query.strip('"') if mode == "semantic" else query, where, args)
                    for key, start in spans:
                        ranked.setdefault(key, start)
                except Exception:
                    # An unavailable model must never cause semantic-only search
                    # to silently switch to lexical results.
                    degraded = True
        return list(ranked.items())[:MAX_ROWS], degraded, len(ranked) > MAX_ROWS

    def _hit(self, key, start, terms, filters):
        row = self.items.core.message(key)
        if not row or row["role"] not in ("user", "assistant"):
            return
        text = row["content"]
        if not text or is_notice(text):
            return
        origin = self.items._origin(row)
        if origin is None:
            return
        # Revalidate on page delivery, even if a receipt was replaced since ranking.
        _, _, source, role, project, since, until = filters
        observed = origin.get("observed_at")
        if ((source and origin["source"] != source) or (role and origin["role"] != role)
                or (project and project.casefold() not in origin.get("project", "").casefold())
                or (since is not None and (observed is None or observed < since))
                or (until is not None and (observed is None or observed >= until))):
            return
        offset = max(0, _anchor(text, terms) - 120) if start is None else start
        if len(text) <= 400 and start is None:
            offset = 0
        if not 0 <= offset < len(text):
            return
        hit = dict(ref=self.items._reference(row), origin=origin, offset=offset,
                   content=text[offset:offset+400], match_type="text" if start is None else "semantic",
                   fingerprint=fingerprint(text).hex(), total_chars=len(text))
        reply = self.items._reply(origin)
        if reply:
            hit["reply"] = reply
        return hit

    def search(self, *, query, mode="auto", source="", role="", project="", since=None,
               until=None, cursor=None):
        query = _text(query, 4096).strip()
        filters = (query, mode, source, role, project, since, until)
        signature = _digest(*filters)
        now = time.monotonic()
        self.pages = {k: v for k, v in self.pages.items() if v[0] > now}
        if cursor is None:
            rows, degraded, truncated = self._rank(*filters)
            index = 0
            token = secrets.token_hex(16)
        else:
            token, _, position = _text(cursor, 64).partition(":")
            entry = self.pages.get(token)
            if not entry or entry[1] != signature or not position.isdecimal():
                raise ItemError("expired_search")
            _, _, rows, degraded, truncated = entry
            index = int(position)
            if index >= len(rows):
                raise ItemError("expired_search")
        hits = []
        terms = extract_search_terms(sanitize_fts5_query(query))
        while index < len(rows) and len(hits) < 20:
            hit = self._hit(*rows[index], terms, filters)
            index += 1
            if hit:
                hits.append(hit)
        more = None
        if index < len(rows):
            if token not in self.pages and len(self.pages) >= 4:
                self.pages.pop(next(iter(self.pages)))
            self.pages[token] = (now + 900, signature, rows, degraded, truncated)
            more = f"{token}:{index}"
        return dict(hits=hits, degraded=degraded, truncated=truncated, cursor=more)

    def neighbors(self, *, ref):
        """One verified neighbor per direction. Never leave the original thread."""
        current = self.items.fetch(ref=ref, limit=1)
        origin = current["origin"]
        key = int(ref.split(":")[2])
        row = self.items.core.message(key)
        if not row or self.items._reference(row) != ref:
            raise ItemError("stale_reference")
        result = {"ref": ref}
        with self._reader() as db:
            rows = db.execute("""SELECT store_id FROM messages
                WHERE session_id=? AND role IN ('user','assistant')
                ORDER BY coalesce(observed_at,timestamp), store_id""", (row["session_id"],))
            keys = [r[0] for r in rows]
        if key not in keys:
            raise ItemError("stale_reference")
        at = keys.index(key)
        for direction, order in (("previous", reversed(keys[:at])), ("next", keys[at+1:])):
            for other in order:
                message = self.items.core.message(other)
                if not message or not message["content"] or is_notice(message["content"]):
                    continue
                candidate = self.items._origin(message)
                if not candidate or any(candidate.get(k) != origin.get(k)
                                        for k in ("source", "thread_id", "project")):
                    continue
                result[direction] = dict(ref=self.items._reference(message), origin=candidate,
                                         content=message["content"][:300], offset=0)
                break
        return result
