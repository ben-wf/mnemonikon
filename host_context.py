"""Per-agent Hermes observations and verified session checkpoints for replay."""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING, NamedTuple

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from hermes_sdk.context import CompactionEnded, CompactionStarted, ContextOwner, EngineHost, TurnSnapshot


class HistoryProof(NamedTuple):
    session_id: str
    head: int
    size: int
    uid_positions: frozenset[int]
    digest: bytes


class HostContextMixin:
    _host = None
    _host_attempt = None
    _host_turn = None
    _host_commit = None

    def bind_host(self, host: EngineHost) -> None:
        # A clone gets its own host. The owner can change during its lifetime.
        self._host = host

    def _owner(self) -> ContextOwner | None:
        if self._host is not None:
            try:
                return self._host.owner()
            except Exception:
                # The agent is weakly held and may have gone away during teardown.
                return None
        return None

    def _host_primary(self, session_id: str) -> bool:
        if self._host is None:
            return True  # Older hosts still go through all existing admission checks.
        owner = self._owner()
        return bool(owner and owner.session_id == session_id and owner.role == "primary")

    def _host_auxiliary(self, session_id: str) -> ContextOwner | None:
        owner = self._owner()
        if (owner and session_id and owner.session_id == session_id
                and owner.role in ("subagent", "background_review")):
            return owner
        return None

    def on_turn_snapshot(self, turn: TurnSnapshot) -> None:
        # Snapshots can include failed, interrupted and detached work. They are
        # diagnostic signals, never permission to archive or forward a reply.
        if (not self._session_id or self._host is None or not self._host_primary(self._session_id)
                or self._bypasses_lcm_context_management()):
            return
        outcome = "failed" if turn.failed else "interrupted" if turn.interrupted else "completed"
        self._host_turn = (self._session_id, outcome, len(turn.messages))

    def on_compaction_started(self, event: CompactionStarted) -> None:
        if (not self._session_id or event.owner.session_id != self._session_id
                or event.owner.role != "primary" or self._bypasses_lcm_context_management()):
            return
        # Hermes has already made immutable message views. Do not retain a
        # second transcript or assume these rows have been written to LCM.
        self._host_attempt = (event.attempt_id, self._session_id)
        self._host_commit = None

    def on_compaction_ended(self, event: CompactionEnded) -> None:
        start = event.started
        if self._host_attempt != (start.attempt_id, start.owner.session_id):
            return
        self._host_attempt = None
        if self._session_id not in (start.owner.session_id, event.session_id):
            return
        self._host_commit = (self._session_id, "committed" if event.committed else "rolled_back")
        # Hermes may reject a usable summary after compress() returns. Leave
        # immutable archive rows intact. Require proof of the next prefix.
        if not event.committed:
            self._schedule_ingest_cursor_reconciliation()
        elif self._compaction_replay and event.session_id == self._session_id:
            self._save_replacement(self._compaction_replay[-1])

    def _save_replacement(self, proof: HistoryProof) -> None:
        """One confirmed replacement per session, without message text or IDs."""
        if proof.session_id != self._session_id or self._bypasses_lcm_context_management():
            return
        value = json.dumps([proof.head, proof.size, sorted(proof.uid_positions), proof.digest.hex()])
        try:
            with self._store.write_transaction() as db:
                # Do not recreate a marker after retirement or a competing write.
                if (self._store.session_head(proof.session_id) == proof.head
                        and db.execute("SELECT 1 FROM summary_nodes WHERE session_id=? LIMIT 1",
                                       (proof.session_id,)).fetchone()):
                    db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                               ("compaction_replay_v1:" + proof.session_id, value))
        except sqlite3.Error:
            logger.warning("Could not save compaction replay checkpoint", exc_info=True)

    def _resume_replacement(self, messages) -> None:
        """Validate a saved prefix once on rebind, including any later durable suffix."""
        try:
            saved = self._store.read_metadata_json("compaction_replay_v1:" + self._session_id)
            if not saved:
                return
            head, size, positions, digest = saved
            if not (type(head) is int and 0 <= head <= self._ingest_head
                    and type(size) is int and 0 < size <= len(messages)
                    and isinstance(positions, list)
                    and all(type(i) is int and 0 <= i < size for i in positions)):
                return
            proof = self._history_proof(messages[:size], frozenset(positions))
            if proof.digest.hex() != digest:
                return
            if head != self._ingest_head:
                suffix = self._store.get_session_messages_after(
                    self._session_id, head, limit=len(messages) - size + 1,
                )
                if (not suffix or suffix[-1]["store_id"] != self._ingest_head
                        or len(suffix) > len(messages) - size):
                    return
                for stored, incoming in zip(suffix, messages[size:]):
                    if self._message_replay_identity(stored, stored_row=True) != self._message_replay_identity(incoming):
                        return
                size += len(suffix)
            self._ingest_cursor = size
            self._ingest_cursor_needs_reconcile = False
        except (sqlite3.Error, TypeError, ValueError):
            logger.debug("Ignoring unusable compaction replay checkpoint", exc_info=True)

    def _host_status(self):
        state = {}
        if self._host_turn and self._host_turn[0] == self._session_id:
            state.update(turn=self._host_turn[1], messages=self._host_turn[2])
        if self._host_commit and self._host_commit[0] == self._session_id:
            state["compaction"] = self._host_commit[1]
        elif self._host_attempt and self._host_attempt[1] == self._session_id:
            state["compaction"] = "pending"
        return state
