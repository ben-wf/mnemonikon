"""Mnemonikon's archive and recall API. No agent runtime or active chat required."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .adaptive_retrieval import AdaptiveRetrievalRegistry
from .assertion_store import AssertionStore
from .config import DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS, LCMConfig
from .dag import SummaryDAG
from .db_bootstrap import foreground_integrity_checks
from .lifecycle_state import LifecycleStateStore
from .query_view_store import QueryViewStore
from .rollup_builder import initialize_rollup_invalidation_outbox
from .store import MessageStore

# Simultaneous schema checks against the same SQLite archive can contend on APFS.
_BIND_LOCK = threading.RLock()


class ArchiveStorage:
    """One owner for all durable handles. Agent clones borrow this object."""

    def __init__(
        self, db_path: str | Path, config: LCMConfig, profile_dir: str,
        *, integrity_interval_hours: float | None = None,
    ):
        with _BIND_LOCK:
            deadline = None
            delay = 0.02
            while True:
                try:
                    self._open(db_path, config, profile_dir, integrity_interval_hours)
                    return
                except sqlite3.DatabaseError as exc:
                    now = time.monotonic()
                    if deadline is None:
                        deadline = now + 5.0
                    transient = ("locked", "busy", "disk i/o", "ioerr", "file is not a database")
                    if now >= deadline or not any(k in str(exc).lower() for k in transient):
                        raise
                    time.sleep(delay)
                    delay = min(delay * 2, 0.25)

    def _open(
        self, db_path: str | Path, config: LCMConfig, profile_dir: str,
        integrity_interval_hours: float | None,
    ) -> None:
        # Roll back every successfully opened handle before retrying a partial bind.
        with ExitStack() as pending:
            def own(resource):
                pending.callback(resource.close)
                return resource

            self.messages = own(MessageStore(
                db_path, ingest_protection_config=config, hermes_home=profile_dir,
                integrity_interval_hours=integrity_interval_hours,
            ))
            self.dag = own(SummaryDAG(db_path, integrity_interval_hours=integrity_interval_hours))
            if config.temporal_rollups_enabled:
                # The triggers must be present before the first summary mutation.
                initialize_rollup_invalidation_outbox(self.dag)
            self.lifecycle = own(LifecycleStateStore(db_path))
            self.assertions = own(AssertionStore(db_path)) if config.assertions_enabled else None
            self.query_views = (
                own(QueryViewStore(db_path))
                if config.query_views_enabled or config.adaptive_retrieval_enabled else None
            )
            self.adaptive_retrieval = (
                own(AdaptiveRetrievalRegistry(self.query_views))
                if config.adaptive_retrieval_enabled else None
            )
            self._resources = pending.pop_all()

    def close(self) -> None:
        self._resources.close()


@dataclass
class _RecallContext:
    """Request-local view consumed by LCM's search and reference helpers."""

    _store: MessageStore
    _dag: SummaryDAG
    _config: LCMConfig
    _hermes_home: str
    current_session_id: str
    _service_search: bool = False
    _service_query: str = ""
    # Short-lived standalone profiles must leave no process-global SQLite handles.
    _pool_vector_stores = False


class MemoryCore:
    """Standalone, writable, single-profile archive with explicit configuration.

    The caller owns the profile directory and chooses which sources may share it.
    Session bias affects ranking only. This API is for trusted in-process callers.
    """

    def __init__(self, profile_dir: str | Path, *, config: LCMConfig | None = None,
                 _service_snapshot_checks: bool = False):
        if not str(profile_dir).strip():
            raise ValueError("profile_dir is required")
        self.profile_dir = Path(profile_dir).expanduser().absolute()
        settings = config or LCMConfig()
        path = Path(settings.database_path or "lcm.db").expanduser()
        self.db_path = self.profile_dir / path
        self._config = replace(
            settings, database_path=str(self.db_path),
            local_qwen_home=settings.local_qwen_home or str(self.profile_dir),
        )
        # A shared service checks an isolated snapshot after accepting clients.
        # Other owners still finish due checks before accepting writes.
        with foreground_integrity_checks():
            self._storage = ArchiveStorage(
                self.db_path, self._config, str(self.profile_dir),
                integrity_interval_hours=-1 if _service_snapshot_checks else DEFAULT_INTEGRITY_CHECK_INTERVAL_HOURS,
            )
        self._closed = False

    def __enter__(self) -> MemoryCore:
        self._check_open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True
        self._storage.close()

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Archive is closed")

    def append(
        self, *, source: str, thread_id: str, messages: list[dict[str, Any]],
    ) -> list[int]:
        """Append a batch as given. Replay reconciliation belongs to the adapter."""
        self._check_open()
        source = source.strip()
        thread_id = thread_id.strip()
        if not source or ":" in source or not thread_id:
            raise ValueError("Expected a source without ':' and a non-empty thread_id")
        key = f"{source}:{thread_id}"
        return self._storage.messages.append_batch(
            key, messages, source=source, conversation_id=key,
        )

    def message(self, store_id: int) -> dict[str, Any] | None:
        self._check_open()
        return self._storage.messages.get(store_id)

    def recall(self, query: str, *, limit: int = 6, current_session_id: str = "",
               verbatim_only: bool = False) -> dict[str, Any]:
        """Return the same citation-bearing results as Hermes, across this archive."""
        from .tools import lcm_recall

        self._check_open()
        context = _RecallContext(
            self._storage.messages, self._storage.dag, self._config,
            str(self.profile_dir), current_session_id, _service_search=verbatim_only, _service_query=query,
        )
        return json.loads(lcm_recall(
            {"query": query, "limit": limit, "detail": "answer_ready",
             "include": "verbatim" if verbatim_only else "all"}, engine=context,
        ))
