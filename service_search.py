"""Paged desktop search over admitted originals. No durable query history."""

from __future__ import annotations

from contextlib import closing, contextmanager
import math
import re
import secrets
import sqlite3
import time

from .archive_items import ItemError, _digest, _text
from .search_query import extract_search_terms, sanitize_fts5_query
from .service_fts import _anchor, fingerprint, is_notice
from .service_vectors import passage_cutoff, reference_gap, relevant_passages, score_floor
from .unified import scope

# Bound the memory used by a search even on unusually large profiles.
MAX_ROWS = 100_000


# The app's explicit one-word search is exploratory. The automatic and
# shared recall paths retain the conservative single-word score floor.
_TOPIC_MIN = 0.40
_TOPIC_UNASSISTED = 0.65
_TOPIC_ENVELOPES = (
    "[context compaction — reference only]",
    "[system note: the previous turn was interrupted",
)


def _topic_offset(pattern, text, start, end, score):
    """Use only the scored span for corroboration and preview placement."""
    # Give the trailing boundary check one character beyond the span.
    match = pattern.search(text, start, end + 1)
    if match and match.end() <= end:
        return max(start, match.start() - 120)
    if score < _TOPIC_UNASSISTED:
        return None
    if score < 0.75:
        # Short acknowledgements and routing wrappers can look surprisingly
        # similar to isolated nouns. Keep the original guard for these.
        if (text.lstrip().startswith("[OUT-OF-BAND USER MESSAGE")
                or len(text[start:end].split(None, 3)) < 4):
            return None
    return start


def _topic_hits(scoped, distinct, spans, fingerprints):
    """Apply the local contrast cutoff before limiting weaker suggestions."""
    minimum = passage_cutoff(distinct, _TOPIC_MIN)
    weak = set()
    for key, score, _ in scoped:
        if score < minimum:
            break
        row, start = spans[key]
        if score < _TOPIC_UNASSISTED:
            mark = fingerprints[row]
            if mark not in weak and len(weak) >= 3:
                continue
            weak.add(mark)
        yield row, start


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

    def _vectors(self, db, query, where, args, *, explicit=False):
        from .embedding_provider import resolve_provider
        from .tools import _lcm_grep_embed_query
        from .vector_store import _load_numpy

        config = self.items.core._config
        provider = config.embedding_provider
        floor = score_floor(query, provider)
        if floor is None:
            return [], False
        if not config.embeddings_enabled or provider != "local-qwen":
            return [], True
        topic = None
        if explicit and re.fullmatch(r"[^\W\d_]{2,}", query):
            topic = re.compile(r"(?<![^\W_])" + re.escape(query) + r"(?![^\W_])", re.IGNORECASE)
            floor = _TOPIC_MIN
        profile = db.execute("""SELECT * FROM lcm_embedding_profile
            WHERE task='chunk' AND active=1 AND archived_at IS NULL
            ORDER BY registered_at DESC,identity_hash DESC LIMIT 1""").fetchone()
        if not profile or (profile["provider"], profile["model_name"], profile["dtype"],
                           profile["byteorder"]) != (provider, config.embedding_model, "float32", "little"):
            return [], True
        vector = _lcm_grep_embed_query(resolve_provider(config), query, remaining_s=3)
        if len(vector) != profile["dim"] or not all(map(math.isfinite, vector)):
            return [], True
        # Request every score, without a global top-k. Resolve only chunks
        # that could contribute a hit or affect the scoped rank-30 threshold.
        identity = profile["identity_hash"]
        cache = getattr(config, "_service_passages", None)
        minimum = floor - reference_gap(provider)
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
        distinct = []
        fingerprints = {}
        seen = set()
        spans = {}
        batch_size = 48 if topic else 256
        for pos in range(0, len(ranked), batch_size):
            batch = [hit for hit in ranked[pos:pos+batch_size] if hit[1] >= minimum]
            if not batch:
                break
            placeholders = ",".join("?" for _ in batch)
            ends = {}
            for key, row, start, end in db.execute(f"""
                SELECT c.chunk_id,c.store_id,c.char_start,c.char_end FROM lcm_chunk_meta c
                JOIN messages m ON m.store_id=c.store_id
                LEFT JOIN mnemonikon_items i ON i.store_id=m.store_id
                WHERE c.chunk_id IN ({placeholders}) AND c.identity_hash=?
                  AND c.archived=0 AND {where}""", [*(hit[0] for hit in batch), identity, *args]):
                spans[key] = (row, start)
                ends[key] = end
            texts = {}
            for hit in batch:
                if hit[0] not in spans:
                    continue
                key, score, _ = hit
                row, start = spans[key]
                if row not in fingerprints or (topic and row not in texts):
                    text = db.execute("SELECT content FROM messages WHERE store_id=?", (row,)).fetchone()[0]
                    if topic and text and text.lstrip()[:80].lower().startswith(_TOPIC_ENVELOPES):
                        text = None
                    fingerprints[row] = fingerprint(text) if text and not is_notice(text) else None
                    if topic:
                        texts[row] = text
                mark = fingerprints[row]
                if not mark:
                    continue
                if mark not in seen:
                    seen.add(mark)
                    distinct.append(hit)
                # Every admitted passage participates in the reference rank.
                # A weak vector also needs support in this exact chunk, never
                # in another part of the message or a different conversation.
                if topic:
                    offset = _topic_offset(topic, texts[row], start, ends[key], score)
                    if offset is None:
                        continue
                    spans[key] = (row, offset)
                scoped.append(hit)
            if len(distinct) >= 30:
                minimum = passage_cutoff(distinct, floor, provider)
        if topic:
            return list(_topic_hits(scoped, distinct, spans, fingerprints)), False
        # Count identical messages once for the cutoff but keep every source reference.
        accepted = relevant_passages(distinct, query, provider)
        allowed = {fingerprints[spans[key][0]] for key, *_ in accepted}
        return [spans[key] for key, *_ in scoped
                if fingerprints[spans[key][0]] in allowed], False

    def _rank(self, query, mode, source, role, project, since, until, *, prompt_scope=None):
        if mode not in ("auto", "text", "semantic"):
            raise ItemError("invalid_request")
        where, args = self._scope(source, role, project, since, until)
        if prompt_scope is not None:
            if not isinstance(prompt_scope, dict) or set(prompt_scope) != {"thread", "projects"}:
                raise ItemError("invalid_request")
            thread, projects = prompt_scope["thread"], prompt_scope["projects"]
            if not isinstance(projects, list) or len(projects) > 512:
                raise ItemError("invalid_request")
            if thread is None:
                where += " AND i.source='codex'"
            else:
                where += " AND (i.source IS NOT 'codex' OR i.thread_id<>?)"
                args.append(_text(thread, 512))
            if projects:
                placeholders = ",".join("?" for _ in projects)
                where += f" AND (i.source IS NOT 'codex' OR i.project IN ({placeholders}))"
                args.extend(_text(p, 4096) for p in projects)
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
                    spans, degraded = self._vectors(
                        db, query.strip('"') if mode == "semantic" else query,
                        where, args, explicit=mode == "semantic")
                    for key, start in spans:
                        ranked.setdefault(key, start)
                except Exception:
                    # An unavailable model must never cause semantic-only search
                    # to silently switch to lexical results.
                    degraded = True
        config = self.items.core._config
        if mode == "auto" and config.embedding_provider == "local-qwen" and safe and '"' not in query:
            from .service_keywords import keywords, supplements
            forms = keywords(query, config.local_qwen_home)
            if forms:
                try:
                    with self._reader() as db:
                        ids = supplements(db, forms, where, args)
                    terms = tuple(word for group in forms for word in sorted(group))
                    for key in ids:
                        ranked.setdefault(key, terms)
                except sqlite3.OperationalError:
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
        kind = "text" if start is None else "semantic"
        if isinstance(start, tuple):
            terms, start, kind = start, None, "keyword"
        offset = max(0, _anchor(text, terms) - 120) if start is None else start
        if len(text) <= 400 and start is None:
            offset = 0
        if not 0 <= offset < len(text):
            return
        hit = dict(ref=self.items._reference(row), origin=origin, offset=offset,
                   content=text[offset:offset+400], match_type=kind,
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

    def recall(self, *, query, limit=6, prompt_scope=None):
        """Keep MCP and prompt adapters on the same scoped ranking as the app."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ItemError("invalid_request")
        query = _text(query, 4096).strip()
        filters = (query, "auto", "", "", "", None, None)
        options = {"prompt_scope": prompt_scope} if prompt_scope is not None else {}
        rows, degraded, truncated = self._rank(*filters, **options)
        terms = extract_search_terms(sanitize_fts5_query(query))
        hits = []
        seen = set()
        for key, start in rows[:500]:
            hit = self._hit(key, start, terms, filters)
            if not hit or hit["fingerprint"] in seen:
                continue
            seen.add(hit["fingerprint"])
            arm = {"text": "fts", "semantic": "chunk", "keyword": "keyword"}[hit["match_type"]]
            hit["arms"] = [arm]
            hits.append(hit)
            if len(hits) >= limit:
                break
        coverage = "none" if degraded else "full"
        if truncated or (len(rows)>500 and len(hits)<limit):
            coverage = "bounded"
        return dict(hits=hits, degraded=degraded, coverage={"fts":"ok", "chunk":coverage})

    def neighbors(self, *, ref):
        """One verified neighbor per direction. Never leave the original thread."""
        current = self.items.fetch(ref=ref, limit=1)
        origin = current["origin"]
        key = int(ref.split(":")[2])
        row = self.items.core.message(key)
        if not row or self.items._reference(row) != ref:
            raise ItemError("stale_reference")
        key = row.get("replay_target", key)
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
