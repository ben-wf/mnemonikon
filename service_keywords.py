"""Append a bounded, German keyword fallback within the original search scope."""

from collections import Counter
import json
import math
from pathlib import Path
import re
import subprocess

from .service_fts import is_notice
from .embedding_follow import CONVERSATION_SQL
from .packed_archive import physical_messages

_WORD = re.compile(r"[^\W_]+")
_SKIP = set(
    "wer was wo welch welche wie warum wieso welcher bei welchem welchen woran womit wann "
    "woher wohin auf für an in aus".split()
)
_CLASSES = {"Noun", "PersonalName", "PlaceName", "OrganizationName", "Number"}


def groups(tags):
    result = []
    for word, lemma, tag in tags:
        if tag not in _CLASSES and not (word.isupper() and len(word) > 1):
            continue
        if len(word) <= 1 and not word.isdigit():
            continue
        forms = frozenset(s.casefold() for s in (word, lemma) if _WORD.fullmatch(s))
        if not forms or forms & _SKIP:
            continue
        if not any(forms & other for other in result):
            result.append(forms)
    return result if 2 <= len(result) <= 10 else []


def keywords(query, home):
    if '"' in query or len(query) > 512 or len(_WORD.findall(query)) < 2:
        return []
    helper = Path(home) / "tools/qwen/keyword-tags"
    try:
        proc = subprocess.run(
            [str(helper)],
            input=json.dumps(query).encode(),
            timeout=1,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        return groups(json.loads(proc.stdout))
    except OSError, ValueError, TypeError, subprocess.SubprocessError:
        return []


def prepare_index(db):
    """Cover the admission scan without reading tool payloads or message bodies."""
    table = physical_messages(db)
    db.execute(f"""CREATE INDEX IF NOT EXISTS mmk_conversations
        ON {table}(store_id,role,observed_at) WHERE {CONVERSATION_SQL}""")


def supplements(db, groups, where, args):
    """Require evidence for every term in scope, then score partial matches.

    FTS supplies postings, never tool payloads. BM25 uses the observed term
    frequencies and length distribution in this scoped candidate set.
    Extremely broad requests keep just the ordinary search results.
    """
    if not groups:
        return []
    postings = []
    counts = Counter()
    for forms in groups:
        expr = " OR ".join(f'"{term}"' for term in sorted(forms))
        # Scan the matching FTS postings once. Unary + keeps SQLite from
        # driving the FTS virtual table with one lookup per archive row.
        matches = {
            r[0]
            for r in db.execute(
                f"""
            SELECT f.rowid FROM messages_fts f WHERE messages_fts MATCH ?
            AND +f.rowid IN (
                SELECT m.store_id FROM messages m
                LEFT JOIN mnemonikon_items i ON i.store_id=m.store_id
                WHERE {CONVERSATION_SQL} AND {where}
            ) LIMIT 10001""",
                [expr, *args],
            )
        }
        if not matches or len(matches) > 10000:
            return []
        postings.append(matches)
        counts.update(matches)
    minimum = max(2, math.ceil(len(groups) / 2))
    candidates = [i for i, n in counts.items() if n >= minimum]
    if len(candidates) > 2000:
        return []
    weights = [math.log((len(counts) + 1) / (len(ms) + 0.5)) for ms in postings]
    documents = []
    for offset in range(0, len(candidates), 256):
        block = candidates[offset : offset + 256]
        marks = ",".join("?" for _ in block)
        for key, text in db.execute(
            f"SELECT store_id,content FROM messages WHERE store_id IN ({marks})", block
        ):
            if not text or is_notice(text):
                continue
            words = Counter(_WORD.findall(text.casefold()))
            length = sum(words.values())
            tfs = [sum(words[w] for w in forms) for forms in groups]
            if sum(n > 0 for n in tfs) < minimum:
                continue
            documents.append((key, length, tfs))
    if not documents:
        return []
    mean = sum(n for _, n, _ in documents) / len(documents)
    scored = []
    for key, length, tfs in documents:
        z = 1.2 * (0.25 + 0.75 * length / mean)
        score = sum(w * n * 2.2 / (n + z) for w, n in zip(weights, tfs))
        scored.append((score, key))
    return [i for _, i in sorted(scored, reverse=True)[:20]]
