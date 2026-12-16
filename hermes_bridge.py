"""Optional exchange of verified, local foreground CLI messages with Mnemonikon."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import threading
import time

from .local_client import LocalClient, ServiceError, pending_db
from .shared_context import MARKER, recall_context

logger = logging.getLogger(__name__)


def configured_bridge(ctx, engine):
    settings = getattr(ctx, "get_config", None)
    if not callable(settings):
        return None
    try:
        config = settings("mnemonikon", None)
        if not isinstance(config, dict) or config.get("share_cli") is not True:
            return None
        projects = config["projects"]
        if not isinstance(projects, list) or not projects or not all(
            isinstance(path, str) and Path(path).is_absolute() for path in projects
        ):
            raise ValueError()
        client = LocalClient(config.get("home", "~/.mnemonikon"), config["profile"], timeout=1.5)
        return HermesBridge(client, set(projects), engine._store)
    except Exception:
        logger.warning("Mnemonikon sharing disabled due to invalid settings")
        return None


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _eligible(engine, payload):
    session = payload.get("session_id")
    turn = payload.get("turn_id")
    return (isinstance(session, str) and 0 < len(session) <= 512
            and isinstance(turn, str) and 0 < len(turn) <= 512
            and not payload.get("parent_session_id") and not payload.get("side_question_token")
            and payload.get("platform") == engine.current_session_platform == "cli"
            and session == engine.bound_session_id == engine.current_session_id
            and not engine.side_channel_active and not engine.current_session_ignored
            and not engine.current_session_stateless)


def _identity(row):
    return _digest(row["session_id"], row["source"], row["role"], row["content"],
                   row["observed_at"], row["ingested_at"])


class HermesBridge:
    """One bridge per plugin registration. Clones must share the original store."""

    def __init__(self, client, projects, store):
        self.client = client
        self.projects = projects
        self.store = store
        self.adapter = "hermes-" + _digest(str(Path(store.db_path).absolute()), sorted(projects))[:24]
        self.started = {}
        self.lock = threading.Lock()

    def before(self, engine, payload, baseline):
        try:
            if engine._store is not self.store or not _eligible(engine, payload):
                return baseline
            question = payload.get("user_message")
            if not isinstance(question, str) or not question.strip() or MARKER in question:
                return baseline
            key = (payload["session_id"], payload["turn_id"])
            tail = self.store.get_session_tail(key[0], limit=1)
            with self.lock:
                if len(self.started) >= 128:
                    self.started.pop(next(iter(self.started)))
                self.started[key] = (_digest(question), tail[0]["store_id"] if tail else 0)
            context = recall_context(self.client, self.projects, question)
            if context:
                return dict(baseline, context="\n\n".join(filter(None, (baseline.get("context"), context))))
        except Exception:
            logger.warning("Mnemonikon shared recall unavailable")
        return baseline

    def after(self, engine, payload):
        try:
            key = (payload.get("session_id"), payload.get("turn_id"))
            with self.lock:
                start = self.started.pop(key, None)
            if not start or engine._store is not self.store or not _eligible(engine, payload):
                return
            question, answer = payload.get("user_message"), payload.get("assistant_response")
            if start[0] != _digest(question):
                return
            # Match the most recent committed user and final answer, never an old
            # identical exchange, injected context, tool call or unprotected input.
            rows = self.store.get_session_tail(key[0], limit=256)
            current = []
            found_answer = False
            for row in reversed(rows):
                if row["store_id"] <= start[1]:
                    break
                if row["role"] == "user":
                    if row["content"] == question:
                        current.append(row)
                    break
                if row["role"] == "assistant" and not row["tool_calls"] and not found_answer:
                    found_answer = True
                    if row["content"] == answer:
                        current.append(row)
            if not current or current[-1]["role"] != "user":
                logger.warning("Mnemonikon skipped a turn without a verified user row")
                return
            self.sync(key[1], reversed(current))
        except Exception:
            logger.warning("Mnemonikon sharing incomplete. Check the service and pending queue")

    def sync(self, turn, rows):
        with pending_db(self.client, self.adapter) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS pending (
                    store_id INTEGER PRIMARY KEY, turn TEXT, fingerprint TEXT, blocked TEXT
                )
            """)
            for row in rows:
                text = row["content"]
                if (row["source"] == "cli" and isinstance(text, str) and text.strip()
                        and len(text) <= 200_000 and MARKER not in text):
                    db.execute("INSERT OR IGNORE INTO pending(store_id,turn,fingerprint) VALUES (?,?,?)",
                               (row["store_id"], turn, _identity(row)))
            deadline = time.monotonic() + 1.5
            for sid, turn_id, fingerprint in db.execute(
                "SELECT store_id,turn,fingerprint FROM pending WHERE blocked IS NULL ORDER BY store_id LIMIT 16"
            ).fetchall():
                if time.monotonic() >= deadline:
                    break
                row = self.store.get(sid)
                if not row or _identity(row) != fingerprint:
                    logger.warning("Mnemonikon skipped a stale Ledger reference")
                else:
                    try:
                        self.client.request("ingest", source="hermes", thread_id=row["session_id"],
                                            turn_id=turn_id, item_id=str(sid), role=row["role"],
                                            content=row["content"], timestamp=row["observed_at"])
                    except (ServiceError, ValueError) as exc:
                        reason = str(exc) if isinstance(exc, ServiceError) else "invalid_request"
                        if reason not in {"item_conflict", "stale_reference", "invalid_request"}:
                            raise
                        db.execute("UPDATE pending SET blocked=? WHERE store_id=? AND fingerprint=?",
                                   (reason, sid, fingerprint))
                        logger.warning("Mnemonikon delivery requires review (%s)", reason)
                        continue
                db.execute("DELETE FROM pending WHERE store_id=? AND fingerprint=?", (sid, fingerprint))
