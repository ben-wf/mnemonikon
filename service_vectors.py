"""A profile-local, versioned cache for local passage searches."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import math
import re
import sqlite3

from .packed_archive import physical_messages
from .vector_store import KNNResult, _load_numpy


def score_floor(query, provider="local-e5"):
    """Minimum cosine for a meaningful semantic search, independent of rank."""
    query = query.strip()
    words = re.findall(r"[^\W_]+", query)
    if not words or (query.startswith('"') and query.endswith('"')):
        return None
    # Short probes and opaque identifiers often resemble unrelated passages.
    # Require stronger evidence and a gap above the local nearest-neighbour
    # tail. A fixed reference rank keeps the cutoff independent of UI limit.
    if len(words) == 1 and any(c.isdigit() for c in words[0]):
        return None
    if provider == "local-qwen":
        return 0.75 if len(words) == 1 else 0.55
    return 0.88 if len(words) == 1 else 0.81


REFERENCE_GAP = 0.012


def reference_gap(provider):
    return 0.02 if provider == "local-qwen" else REFERENCE_GAP


def passage_cutoff(ranked_rows, floor, provider="local-e5"):
    if provider == "local-qwen" and ranked_rows:
        # A strong leading passage should not bring a long unrelated tail.
        floor = max(floor, ranked_rows[0][1] - 0.12)
    if len(ranked_rows) >= 30:
        # Repeated near-identical passages can occupy the entire shortlist.
        # Do not let those raise the threshold above even a perfect match.
        return max(floor, min(0.94, ranked_rows[29][1] + reference_gap(provider)))
    return floor


def relevant_passages(ranked_rows, query, provider="local-e5"):
    """Filter raw cosines before rank fusion loses their magnitude."""
    floor = score_floor(query, provider)
    if floor is None:
        return []
    floor = passage_cutoff(ranked_rows, floor, provider)
    if provider == "local-qwen" and ranked_rows and ranked_rows[0][1] < 0.60:
        ranked_rows = ranked_rows[:3]
    return [row for row in ranked_rows if math.isfinite(row[1]) and row[1] >= floor]


@dataclass(frozen=True)
class _Snapshot:
    identity: str
    version: int
    count: int
    high: int
    blocks: tuple


class PassageCache:
    """One refreshing indexer, immutable blocks for concurrent readers."""

    def __init__(self, path, *, history=False):
        self.history = history
        self.path = path
        self.snapshot = None

    def refresh(self):
        try:
            np = _load_numpy()
        except ImportError:
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            row = db.execute("""
                SELECT identity_hash,data_version,dim FROM lcm_embedding_profile
                 WHERE task='chunk' AND active=1 AND archived_at IS NULL
                   AND ((provider='local-e5' AND dim=384) OR (provider='local-qwen' AND dim=1024))
                   AND dtype='float32' AND byteorder='little'
                 ORDER BY registered_at DESC,identity_hash DESC LIMIT 1
            """).fetchone()
            if not row:
                self.snapshot = None
                return
            identity, version, dim = row
            old = self.snapshot
            if old and (identity, version) == (old.identity, old.version):
                return
            from .unified import scope
            if scope(db, shared=True, history=self.history):
                table = "messages"
            else:
                table = physical_messages(db)
            count = db.execute(f"""
                SELECT count(*) FROM lcm_chunk_meta c JOIN {table} m ON m.store_id=c.store_id
                WHERE c.identity_hash=? AND c.archived=0 AND m.role IN ('user','assistant')
            """, (identity,)).fetchone()[0]
            # Limit resident float data to 768 MiB. Keep LCM's bounded-memory
            # path for larger profiles and cases without NumPy.
            if not 0 < count * dim * 4 <= 768 * 1024**2:
                self.snapshot = None
                return
            # Every publication advances data_version. An insert also grows
            # the active count by one. Replacements and deletions force reload.
            append = (old and identity == old.identity and
                      version - old.version == count - old.count > 0)
            blocks = list(old.blocks) if append else []
            loaded = old.count if append else 0
            high = old.high if append else 0
            if not append:
                self.snapshot = old = None
            rows = db.execute(f"""
                SELECT v.rowid,v.chunk_id,v.vec FROM lcm_chunk_vectors v
                 WHERE v.rowid>? AND v.identity_hash=? AND EXISTS (
                    SELECT 1 FROM lcm_chunk_meta m JOIN {table} r ON r.store_id=m.store_id
                    WHERE r.role IN ('user','assistant') AND m.identity_hash=v.identity_hash
                      AND m.chunk_id=v.chunk_id AND m.archived=0)
                 ORDER BY v.rowid
            """, (high, identity))
            while batch := rows.fetchmany(8192):
                if any(len(r[2]) != dim * 4 for r in batch) or loaded + len(batch) > count:
                    self.snapshot = None
                    return
                ids = tuple(r[1] for r in batch)
                matrix = np.frombuffer(b"".join(r[2] for r in batch), dtype="<f4").reshape(-1, dim)
                if not np.isfinite(matrix).all():
                    self.snapshot = None
                    return
                if blocks and len(blocks[-1][0]) + len(ids) <= 8192:
                    prior_ids, prior = blocks.pop()
                    ids = prior_ids + ids
                    matrix = np.concatenate((prior, matrix))
                blocks.append((ids, matrix))
                loaded += len(batch)
                high = batch[-1][0]
            self.snapshot = _Snapshot(identity, version, count, high, tuple(blocks)) if loaded == count else None

    def search(self, profile, query, k, *, minimum=None):
        snapshot = self.snapshot
        if not snapshot or (profile["identity_hash"], profile["data_version"]) != (
            snapshot.identity, snapshot.version
        ):
            return None
        np = _load_numpy()
        q = np.asarray(query, dtype=np.float32)
        # Blocks are in ascending rowid order. Stable ties prefer newer rows.
        candidates = []
        for ids, matrix in reversed(snapshot.blocks):
            scores = matrix @ q
            if minimum is not None:
                # Desktop scope is resolved after scoring. Keep all possible
                # matches, even if a different source fills the global top k.
                for i in np.flatnonzero(scores >= minimum)[::-1]:
                    candidates.append((ids[i], float(scores[i]), "chunk"))
                continue
            for i in np.argsort(-scores[::-1], kind="stable")[:k]:
                candidates.append((ids[-1-i], float(scores[-1-i]), "chunk"))
        candidates.sort(key=lambda hit: -hit[1])
        return KNNResult(candidates[:k], coverage="full")
