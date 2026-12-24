"""Optional exchange of verified foreground user messages with Mnemonikon."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import threading
import time

from .local_client import (
    PROMPT_TIMEOUT_S, TOOL_TIMEOUT_S, LocalClient, ServiceError, pending_db, timeout_seconds,
)
from .shared_context import MARKER, recall_context
from .memory_tools import TOOLS, call_tool

logger = logging.getLogger(__name__)


def _timeout(config, name, default):
    try:
        return timeout_seconds(config.get(name, default))
    except ValueError:
        # A mistyped optional delay must not interrupt verified turn delivery.
        logger.warning("Invalid Mnemonikon %s, using %g seconds", name, default)
        return default


def configured_bridge(ctx, engine):
    settings = getattr(ctx, "get_config", None)
    if not callable(settings):
        return None
    try:
        config = settings("mnemonikon", None)
        if not isinstance(config, dict):
            return None
        cli = config.get("share_cli") is True
        desktop = config.get("share_desktop") is True
        owners = config.get("gateway_owners", {})
        if not cli and not desktop and not owners:
            return None
        if not isinstance(owners, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in owners.items()
        ):
            raise ValueError()
        full = config.get("full_profile") is True
        projects = config.get("projects", [])
        if (not isinstance(projects, list) or bool(projects) == full
                or not all(isinstance(p, str) and Path(p).is_absolute() for p in projects)):
            raise ValueError()
        home, profile = config.get("home", "~/.mnemonikon"), config["profile"]
        # The receipt worker shares the delivery client. Never change its
        # timeout while a prompt or an explicit tool call is in progress.
        client = LocalClient(home, profile, timeout=1.5)
        prompt = _timeout(config, "prompt_timeout_s", PROMPT_TIMEOUT_S)
        tool = _timeout(config, "tool_timeout_s", TOOL_TIMEOUT_S)
        if (getattr(engine._store, "unified", False)
                and engine._store.db_path != client.home / "profiles" / config["profile"] / "lcm.db"):
            raise ValueError("unexpected sharing profile")
        bridge = HermesBridge(client, set(projects), engine._store, cli=cli, desktop=desktop,
                              owners=owners, full=full,
                              prompt_client=LocalClient(home, profile, timeout=prompt),
                              tool_client=LocalClient(home, profile, timeout=tool))
        after = config.get("desktop_sync_after")
        if desktop and full and type(after) is int and 0 <= after < 2**63:
            bridge.desktop_sync_after = after
        return bridge
    except Exception:
        logger.warning("Mnemonikon sharing disabled due to invalid settings")
        return None


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _email_keys():
    """Recheck the active profile without persisting email addresses."""
    from gateway.platforms._shared import decode_json_list_literal, get_scoped_secret

    raw = decode_json_list_literal(get_scoped_secret("EMAIL_ALLOWED_USERS", ""))
    if isinstance(raw, str):
        if raw.lstrip().startswith("["):
            return set()
        raw = raw.split(",")
    if not isinstance(raw, list):
        return set()
    return {_digest(value.strip().lower()) for value in raw
            if isinstance(value, str) and value.isascii() and value.count("@") == 1}


def _listed_email(user):
    return bool(user and user.isascii() and user.count("@") == 1 and _digest(user.lower()) in _email_keys())


def _local_desktop():
    """Require the gateway's task-local native Desktop proof, never a surface label alone."""
    try:
        from hermes_cli.process_identity import serves_local_desktop_now
        from hermes_cli.plugin_session import turn_origin

        if turn_origin():
            return False
        if serves_local_desktop_now():
            return True
        # The async ingress path can lack the outer activity marker. The
        # runner also binds its gateway-owned creation policy to this turn.
        from gateway.session_policy import active_policy

        policy = active_policy()
        return bool(policy and policy.source == "gui" and policy.platform == "desktop"
                    and not policy.safe_mode and not policy.ignore_user_config
                    and any(json.loads(raw).get("desktop_local") is True
                            for raw in (policy.config_json, policy.request_json)))
    except Exception:
        return False


def _gateway_owner(engine, expected):
    # A global environment fallback could identify a different concurrent chat.
    try:
        from gateway.session_context import bound_session_env as bound

        user = bound("HERMES_SESSION_USER_ID")
        dynamic = engine.current_session_platform == "email" and expected == "hermes-allowlist"
        return (bound("HERMES_SESSION_PLATFORM") == engine.current_session_platform
                and bound("HERMES_SESSION_ID") == engine.bound_session_id
                and bound("HERMES_SESSION_CHAT_TYPE") == "dm"
                and not bound("HERMES_CRON_SESSION")
                and (_listed_email(user) if dynamic else user == expected))
    except Exception:
        return False


def _identity(row):
    return _digest(row["session_id"], row["source"], row["role"], row["content"],
                   row["observed_at"], row["ingested_at"])


class HermesBridge:
    """One bridge per plugin registration. Clones must share the original store."""

    def __init__(self, client, projects, store, *, cli=True, desktop=False, owners=None, full=False,
                 prompt_client=None, tool_client=None):
        self.client = client
        self.prompt_client = prompt_client if prompt_client is not None else client
        self.tool_client = tool_client if tool_client is not None else client
        self.projects = projects
        self.store = store
        self.cli = cli
        self.desktop = desktop
        self.desktop_sync_after = None
        self.owners = owners or {}
        self.full = full
        self.adapter = "hermes-" + _digest(str(Path(getattr(store, "queue_path", store.db_path)).absolute()), sorted(projects),
                                           cli, sorted(self.owners.items()), full)[:24]
        # Adding Desktop must not strand another platform's retry queue or
        # let a different platform flush it after consent changes.
        self.desktop_adapter = "desktop-" + self.adapter.removeprefix("hermes-")
        self.started = {}
        self.lock = threading.Lock()

    def _allowed(self, engine):
        primary = getattr(engine, "_host_primary", None)
        if primary is not None and not primary(engine.bound_session_id):
            return False
        if (engine._store is not self.store or not engine.bound_session_id
                or engine.bound_session_id != engine.current_session_id or engine.side_channel_active
                or engine.current_session_ignored or engine.current_session_stateless):
            return False
        platform = engine.current_session_platform
        if platform == "cli":
            return self.cli
        if platform == "desktop":
            return self.desktop and _local_desktop()
        owner = self.owners.get(platform)
        return bool(owner and _gateway_owner(engine, owner))

    def _eligible(self, engine, payload, *, finishing=False):
        session = payload.get("session_id")
        turn = payload.get("turn_id")
        return (isinstance(session, str) and 0 < len(session) <= 512
                and isinstance(turn, str) and 0 < len(turn) <= 512
                and not payload.get("parent_session_id") and (finishing or not payload.get("side_question_token"))
                and payload.get("platform") == engine.current_session_platform
                and session == engine.bound_session_id and self._allowed(engine))

    def tool(self, engine, name, args):
        try:
            with self.lock:
                active = any(session == engine.bound_session_id and info[2] == id(engine)
                             for (session, _), info in self.started.items())
            if self.full and active and self._allowed(engine) and name in TOOLS:
                return json.dumps(call_tool(self.tool_client, name, args), ensure_ascii=False)
        except Exception:
            pass
        return json.dumps({"error": "shared_history_unavailable"})

    def before(self, engine, payload, baseline):
        try:
            if not self._eligible(engine, payload):
                return baseline
            question = payload.get("user_message")
            if not isinstance(question, str) or not question.strip() or MARKER in question:
                return baseline
            key = (payload["session_id"], payload["turn_id"])
            tail = self.store.get_session_tail(key[0], limit=1)
            with self.lock:
                if len(self.started) >= 128:
                    self.started.pop(next(iter(self.started)))
                self.started[key] = (_digest(question), tail[0]["store_id"] if tail else 0, id(engine))
            context = recall_context(self.prompt_client, self.projects, question)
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
            # Hermes can grant a lease for a future side question on the main turn's
            # post hook. Actual side channels are excluded by _allowed and before.
            if not start or start[2] != id(engine) or not self._eligible(engine, payload, finishing=True):
                return
            if engine.current_session_platform == "desktop" and self.desktop_sync_after is not None:
                # The receipt follower owns delivery, including turns missed by the hook.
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
            self.sync(key[1], reversed(current), engine.current_session_platform)
        except Exception:
            logger.warning("Mnemonikon sharing incomplete. Check the service and pending queue")

    def sync(self, turn, rows, platform):
        adapter = self.desktop_adapter if platform == "desktop" else self.adapter
        owner = None
        if platform == "email" and self.owners.get(platform) == "hermes-allowlist":
            from gateway.session_context import bound_session_env
            owner = _digest(bound_session_env("HERMES_SESSION_USER_ID").lower())
            if owner not in _email_keys():
                return
        with pending_db(self.client, adapter) as db:
            _ensure_queue(db)
            db.execute("BEGIN IMMEDIATE")
            for row in rows:
                text = row["content"]
                if (row["source"] == platform and isinstance(text, str) and text.strip()
                        and len(text) <= 200_000 and MARKER not in text):
                    key = (row["store_id"], turn, _identity(row))
                    if (self.full or owner) and platform != "desktop":
                        db.execute("INSERT OR IGNORE INTO approved VALUES(?,?,?,?,?)",
                                   (*key, row["session_id"], owner))
                    db.execute("INSERT OR IGNORE INTO pending(store_id,turn,fingerprint) VALUES (?,?,?)", key)
            db.commit()
            self.drain(db)

    def drain(self, db):
        deadline = time.monotonic() + 1.5
        for sid, turn_id, fingerprint, owner in db.execute("""
            SELECT p.store_id,p.turn,p.fingerprint,a.owner FROM pending p
            LEFT JOIN approved a USING(store_id,turn,fingerprint)
            WHERE p.blocked IS NULL ORDER BY p.store_id LIMIT 16
        """).fetchall():
            if time.monotonic() >= deadline:
                break
            row = self.store.get(sid)
            if not row or _identity(row) != fingerprint:
                logger.warning("Mnemonikon skipped a stale Hermes reference")
                db.execute("DELETE FROM approved WHERE store_id=? AND fingerprint=?", (sid, fingerprint))
            elif (row["source"] == "email" and self.owners.get("email") == "hermes-allowlist"
                  and (not owner or owner not in _email_keys())):
                db.execute("UPDATE pending SET blocked='owner_unverified' WHERE store_id=?", (sid,))
                continue
            else:
                try:
                    self.client.request("ingest", source="hermes", thread_id=row["session_id"],
                                        turn_id=turn_id, item_id=str(sid), role=row["role"],
                                        content=row["content"], timestamp=row["observed_at"])
                except (ServiceError, ValueError) as exc:
                    reason = str(exc) if isinstance(exc, ServiceError) else "invalid_request"
                    if reason == "thread_deleted":
                        db.execute("DELETE FROM approved WHERE store_id=?", (sid,))
                    elif reason in {"item_conflict", "stale_reference", "invalid_request"}:
                        db.execute("UPDATE pending SET blocked=? WHERE store_id=? AND fingerprint=?",
                                   (reason, sid, fingerprint))
                        logger.warning("Mnemonikon delivery requires review (%s)", reason)
                        continue
                    else:
                        raise
            db.execute("DELETE FROM pending WHERE store_id=? AND fingerprint=?", (sid, fingerprint))


def _ensure_queue(db):
    db.execute("""CREATE TABLE IF NOT EXISTS pending (
        store_id INTEGER PRIMARY KEY, turn TEXT, fingerprint TEXT, blocked TEXT)""")
    # Only the foreground hook can create an approval. A platform label alone
    # never authorizes background replay of a CLI, email or gateway message.
    db.execute("""CREATE TABLE IF NOT EXISTS approved (
        store_id INTEGER PRIMARY KEY, turn TEXT, fingerprint TEXT, session TEXT, owner TEXT)""")


def retry_approved(bridge, receipts=None):
    if not bridge.full or not (bridge.cli or bridge.owners):
        return
    with pending_db(bridge.client, bridge.adapter) as db:
        _ensure_queue(db)
        if receipts is not None:
            for sid, turn, fingerprint, session in db.execute(
                    "SELECT store_id,turn,fingerprint,session FROM approved"):
                if session in receipts.retired:
                    db.execute("DELETE FROM pending WHERE store_id=?", (sid,))
                    db.execute("DELETE FROM approved WHERE store_id=?", (sid,))
                elif (turn, str(sid)) not in receipts.threads.get(session, {}):
                    db.execute("INSERT OR IGNORE INTO pending(store_id,turn,fingerprint) VALUES (?,?,?)",
                               (sid, turn, fingerprint))
        bridge.drain(db)
        if receipts is not None:
            from .reconciliation import checkpoint
            checkpoint(db)
