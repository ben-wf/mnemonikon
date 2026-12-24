"""Hermes event ordering, replay and admission using fictional rows only."""
from types import SimpleNamespace as Record

import pytest

from hermes_lcm.config import LCMConfig
from hermes_lcm.engine import LCMEngine


@pytest.fixture
def engine(tmp_path):
    instance = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "test.db")),
                            hermes_home=str(tmp_path))
    try:
        instance.on_session_start("one", platform="cli")
        yield instance
    finally:
        instance.shutdown()


def owner(role="primary", sid="one", parent=None):
    return Record(role=role, session_id=sid, parent_session_id=parent)


def test_legacy_replay_preserves_repeated_suffix_and_minted_ids(engine):
    rows = [dict(role="user", content=str(i), message_uid=str(i)) for i in range(8)]
    short = [dict(role="user", content="summary"), rows[-1]]
    engine.ingest(rows)
    engine._compaction_replay = (engine._history_proof(rows), engine._history_proof(short))
    engine._ingest_cursor = len(short)
    engine.on_session_end("one", rows)
    engine.on_session_start("one", boundary_reason="compression", old_session_id="one")
    short[0]["message_uid"] = "minted"
    short.append(dict(rows[-1], message_uid="new"))
    engine.ingest(short)
    engine.ingest(short)
    assert [m["content"] for m in engine._store.get_session_messages("one")] == [
        *map(str, range(8)), "7",
    ]


@pytest.mark.parametrize("change", ["session", "head", "uid", "order", "edit"])
def test_replay_needs_same_session_head_and_ordered_input(engine, change):
    rows = [dict(role="user", content=str(i), message_uid=str(i)) for i in range(3)]
    engine._compaction_replay = (engine._history_proof(rows),)
    if change == "session":
        engine._session_id = "other"
    elif change == "head":
        engine._ingest_head += 1
    elif change == "uid":
        rows[1]["message_uid"] = "another"
    elif change == "order":
        rows.reverse()
    else:
        rows[1]["content"] = "changed"
    engine._match_compaction_history(rows)
    assert engine._compaction_replay is None and engine._ingest_cursor_needs_reconcile


def test_compaction_notifications_are_paired_and_single_use(engine):
    def attempt(key):
        return Record(owner=owner(), attempt_id=key)
    engine.on_compaction_started(attempt("first"))
    engine.on_compaction_started(attempt("second"))
    engine.on_compaction_ended(Record(started=attempt("first"), committed=True, session_id="one"))
    assert engine._host_status()["compaction"] == "pending"
    engine.on_compaction_ended(Record(started=attempt("second"), committed=False, session_id="one"))
    engine.on_compaction_ended(Record(started=attempt("second"), committed=True, session_id="one"))
    assert engine._host_status()["compaction"] == "rolled_back"
    engine.on_session_reset()
    assert not engine._host_status()


@pytest.mark.parametrize("role", ["subagent", "background_review"])
def test_live_owner_is_checked_again_after_binding(engine, role):
    live = owner(parent="branch-parent")
    engine.bind_host(Record(owner=lambda: live))
    assert engine._host_primary("one")
    assert not engine._host_primary("other")
    live.role = role
    assert engine._in_process_parent_session_id({}, "one") == "branch-parent"
    assert not engine._host_primary("one")
    engine.ingest([dict(role="user", content="excluded")])
    assert engine._store.get_session_count("one") == 0
    live.role = "primary"
    assert engine._host_primary("one")
    clone = engine.clone_for_agent()
    try:
        assert clone._host is None
    finally:
        clone.shutdown()


def test_lost_owner_never_grants_shared_access(engine):
    def gone():
        raise ReferenceError
    engine.bind_host(Record(owner=gone))
    assert not engine._host_primary("one")


@pytest.mark.parametrize("outcome", ["failed", "interrupted", "completed"])
def test_snapshot_is_metadata_only(engine, outcome):
    engine.bind_host(Record(owner=owner))
    engine.on_turn_snapshot(Record(messages=({"content": "private"},), failed=outcome == "failed",
                                   interrupted=outcome == "interrupted"))
    assert engine.get_status()["host_context"] == {"turn": outcome, "messages": 1}
    assert engine._store.get_session_count("one") == 0
    engine.on_session_start("other", platform="cli")
    assert not engine._host_status()


def test_bound_compressor_with_matching_policy(engine):
    native = Record(threshold_percent=engine.context_threshold, protect_first_n=engine.protect_first_n,
                    protect_last_n=engine.protect_last_n)
    engine.bind_host(Record(owner=owner, stock_compressor=lambda: native))
    assert engine._get_host_fallback_compressor() is native


@pytest.mark.parametrize("saved", ["invalid", "[0,2,[],\"other\"]", "[0,2,[99],\"other\"]"])
def test_invalid_checkpoint_never_skips_input(engine, saved):
    engine._store.write_metadata_json(["compaction_replay_v1:one"], saved)
    engine.ingest([dict(role="user", content="a"), dict(role="assistant", content="b")])
    assert engine._store.get_session_count("one") == 2
    engine._store.delete_session_messages("one")
    assert engine._store.read_metadata_json("compaction_replay_v1:one") is None
