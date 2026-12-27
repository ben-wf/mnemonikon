from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.engine import LCMEngine
from hermes_lcm.externalize import get_large_output_storage_dir
from hermes_lcm.packed_archive import pack_messages
from hermes_lcm.reconciliation import Receipts
from hermes_lcm.retention import reconcile
from hermes_lcm.service_search import DesktopSearch
from hermes_lcm.tools import _retrieval_reader
from hermes_lcm.unified import binding, check_profile, enable


@pytest.fixture
def profile(tmp_path):
    directory = tmp_path / "profiles" / "test"
    directory.mkdir(parents=True)
    with MemoryCore(directory) as core:
        items = ArchiveItems(core, ledger_history=True)
        old = items.store.append("old", {"role": "user", "content": "Dampfschiff"}, source="cli")
        ref = items._reference(items.store.get(old))
        codex = items.ingest(source="codex", thread_id="one", turn_id="first",
                             item_id="hello", role="user", content="Sonnenwind")["ref"]
    with closing(sqlite3.connect(directory / "lcm.db")) as db, db:
        pack_messages(db)
        db.execute("BEGIN IMMEDIATE")
        enable(db)
    (directory / "archive-id").write_text(items.archive_id)
    (tmp_path / "mnemonikon-archive.json").write_text(json.dumps(
        {"directory": str(directory), "archive_id": items.archive_id}))
    return directory, ref, codex


def test_shared_service_checks_snapshot_while_hermes_opens_and_writes(tmp_path, profile, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from hermes_lcm import db_bootstrap as fts
    from hermes_lcm.service_integrity import check_snapshot

    directory, _, _ = profile
    path = directory / "lcm.db"
    archive_id = (directory / "archive-id").read_text()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity_checked_at:%'")
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    original = fts.check_external_content_fts_integrity
    calls = []

    def held(snapshot, spec):
        assert snapshot.execute("PRAGMA database_list").fetchone()[2] == ""
        calls.append(spec.table_name)
        entered.set()
        assert release.wait(10)
        return original(snapshot, spec)

    monkeypatch.setattr(fts, "check_external_content_fts_integrity", held)
    monkeypatch.setattr(fts, "_dispatch_background_integrity_scan", lambda *a, **k: pytest.fail("live scan"))
    monkeypatch.setenv("LCM_FTS_INTEGRITY_CHECK_INTERVAL_HOURS", "0")
    with MemoryCore(directory, _service_snapshot_checks=True) as core, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(check_snapshot, path, archive_id, stop)
        try:
            assert entered.wait(5)
            engine = LCMEngine(config=LCMConfig(), hermes_home=str(tmp_path))
            try:
                key = engine._store.append("test", {"role": "user", "content": "Gletscher"}, source="cli")
                assert core.message(key)["content"] == "Gletscher"
            finally:
                engine.shutdown()
        finally:
            release.set()
        assert pending.result() == "current"
        assert check_snapshot(path, archive_id, stop) == "current"
        assert calls == ["messages_fts", "nodes_fts"]


def test_shared_snapshot_refuses_wrong_binding_low_space_stop_and_failed_check(profile, monkeypatch):
    import threading
    from hermes_lcm import db_bootstrap as fts
    from hermes_lcm import service_integrity as checks

    directory, _, _ = profile
    path, stop = directory / "lcm.db", threading.Event()
    identity = (directory / "archive-id").read_text()
    with closing(sqlite3.connect(path)) as db:
        db.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity_checked_at:%'")
        db.commit()
        assert checks.check_snapshot(path, "wrong", stop) == "deferred"
        with monkeypatch.context() as m:
            m.setattr(checks.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
            assert checks.check_snapshot(path, identity, stop) == "deferred"
        with monkeypatch.context() as m:
            def cancel(*args):
                stop.set()
                return {"status": "pass"}
            m.setattr(fts, "check_external_content_fts_integrity", cancel)
            assert checks.check_snapshot(path, identity, stop) == "deferred"
        stop.clear()
        monkeypatch.setattr(fts, "check_external_content_fts_integrity", lambda *a: {"status": "fail"})
        assert checks.check_snapshot(path, identity, stop) == "failed"
        assert not db.execute("SELECT 1 FROM metadata WHERE key LIKE 'fts_integrity_checked_at:%'").fetchone()
        assert db.execute("SELECT COUNT(*) FROM metadata WHERE key LIKE 'fts_integrity_failed:%'").fetchone()[0] == 2


def test_bound_readers_and_retirement(tmp_path, profile):
    directory, ref, codex = profile
    check_profile(directory)
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(tmp_path))
    try:
        assert get_large_output_storage_dir(engine._config, str(tmp_path), create=True) == directory / "lcm-large-outputs"
        assert not (tmp_path / "lcm.db").exists()
        store = engine._store
        foreign = int(codex.split(":")[2])
        assert store.get(foreign) is None
        with _retrieval_reader(engine, time.monotonic() + 5) as reader:
            assert reader._store.get(foreign) is None
        with pytest.raises(sqlite3.IntegrityError, match="reserved_source"):
            with store.write_transaction() as db:
                db.execute("DELETE FROM lcm_message_rows WHERE store_id=?", (foreign,))
        msg = dict(role="user", content="Kieselstein", timestamp=1700000000)
        sid = store.append("one", msg, source="desktop")
        store.append("one", dict(msg, content="Geheimprobe"), source="desktop")
        delivery = dict(source="hermes", thread_id="one", turn_id="admission", item_id=str(sid), **msg)
        with MemoryCore(directory) as core:
            items = ArchiveItems(core, ledger_history=True)
            assert items.fetch(ref=ref)["content"] == "Dampfschiff"
            assert items.fetch(ref=codex)["content"] == "Sonnenwind"
            with pytest.raises(ItemError, match="stale_reference"):
                items.fetch(ref=items._reference(store.get(sid)))
            assert not items.recall(query="Kieselstein")["hits"]
            for change in (dict(content="wrong"), dict(timestamp=None), dict(thread_id="another")):
                with pytest.raises(ItemError, match="stale_reference"):
                    items.ingest(**dict(delivery, **change))
            receipt = items.ingest(**delivery)
            assert receipt["inserted"] and int(receipt["ref"].split(":")[2]) == sid
            assert not items.ingest(**delivery)["inserted"]
            assert items.fetch(ref=receipt["ref"])["origin"]["platform"] == "desktop"
            assert [r["ref"] for r in items.recall(query="Kieselstein")["hits"]] == [receipt["ref"]]
            assert not items.recall(query="Geheimprobe")["hits"]
            search = DesktopSearch(items)
            assert not search.search(query="Geheimprobe")["hits"]
            assert search.search(query="Kieselstein", source="hermes")["hits"][0]["ref"] == receipt["ref"]
            assert not search.search(query="Kieselstein", source="codex")["hits"]
            assert search.search(query="Dampfschiff", source="hermes")["hits"][0]["ref"] == ref
            assert search.search(query="Sonnenwind", source="codex")["hits"][0]["ref"] == codex
            assert search.neighbors(ref=receipt["ref"]) == {"ref": receipt["ref"]}
            client = SimpleNamespace(home=tmp_path, path=directory / "test.sock")
            assert Receipts(client, "hermes").request("ingest", **delivery) == {"inserted": False}
            with closing(sqlite3.connect(tmp_path / "state.db")) as state, state:
                state.executescript("CREATE TABLE state_meta(key,value); CREATE TABLE sessions(id);")
                state.execute("INSERT INTO state_meta VALUES(?,?)", ("gateway.retired_session.v1.one",
                              json.dumps({"own": True, "retired_at": 1})))
            store.write_metadata_json(["compaction_replay_v1:one"], "[0,3,[],\"test\"]")
            assert reconcile(directory, "hermes", tmp_path) == 2
            assert store.read_metadata_json("compaction_replay_v1:one") is None
            assert reconcile(directory, "hermes", tmp_path) == 0
            assert items.fetch(ref=codex)["content"] == "Sonnenwind"
            with pytest.raises(ItemError, match="thread_deleted"):
                items.ingest(**delivery)
            with pytest.raises(sqlite3.IntegrityError, match="retired_session"):
                store.append("one", msg)
            with pytest.raises(ItemError, match="stale_reference"):
                items.fetch(ref=receipt["ref"])
    finally:
        engine._close_storage()


def test_refuse_replacement(tmp_path, profile):
    directory, _, _ = profile
    assert binding(tmp_path) == directory
    (directory / "archive-id").write_text("wrong")
    with pytest.raises(ValueError):
        binding(tmp_path)
    (directory / "lcm.db").unlink()
    with pytest.raises(sqlite3.Error):
        check_profile(directory)
    assert not (directory / "lcm.db").exists()


def test_consolidation_checks_native_data_before_binding(tmp_path):
    from hermes_lcm.consolidation import consolidate
    from hermes_lcm.db_bootstrap import ensure_chunk_tables, ensure_embedding_tables

    native = tmp_path / "hermes"
    profile = tmp_path / "profile"
    for folder in (native, profile):
        (folder / "lcm-large-outputs").mkdir(parents=True)
    with MemoryCore(native) as core:
        items = ArchiveItems(core)
        items.store.append("one", {"role": "user", "content": "Saatgut"}, source="cli")
    with closing(sqlite3.connect(native / "lcm.db")) as db, closing(sqlite3.connect(profile / "lcm.db")) as copy:
        pack_messages(db)
        ensure_embedding_tables(db)
        ensure_chunk_tables(db)
        db.commit()
        db.backup(copy)
    with MemoryCore(profile) as core:
        items = ArchiveItems(core)
        codex = items.ingest(source="codex", thread_id="one", turn_id="first",
                             item_id="hello", role="user", content="Windrad")["ref"]
    extra = native / "lcm-large-outputs" / "sample"
    extra.write_bytes(b"synthetic")
    with pytest.raises(ValueError, match="payload"):
        consolidate(native, profile, items.archive_id)
    extra.unlink()
    with pytest.raises(ValueError, match="identity"):
        consolidate(native, profile, "other")
    assert consolidate(native, profile, items.archive_id) == 1
    with MemoryCore(profile) as core:
        items = ArchiveItems(core)
        assert not items.recall(query="Saatgut")["hits"]
        assert items.fetch(ref=codex)["content"] == "Windrad"


def test_inventory_counts_shared_messages_and_retains_historical_tool_vectors(profile):
    import threading
    from hermes_lcm.archive_stats import measure
    from hermes_lcm.embedding_follow import _follow_batch, enroll
    from hermes_lcm.embedding_provider import EmbeddedDocumentBatch
    from hermes_lcm.vector_store import VectorStore

    directory, _, _ = profile
    stop = threading.Event()
    calls = []

    class Provider:
        provider_id = "local-qwen"
        model_id = "Qwen/Qwen3-Embedding-0.6B"

        def embed_follow_batches(self, texts):
            for i, text in enumerate(texts):
                calls.append(text)
                yield EmbeddedDocumentBatch((i,), ([1, 0],))

    with MemoryCore(directory) as core, closing(VectorStore(core.db_path)) as store:
        items = ArchiveItems(core, ledger_history=True)
        for msg in (dict(role="assistant", content="invoke", tool_calls=[{"id": "test"}]),
                    dict(role="user", content="[IMPORTANT: Background process 1 completed]"),
                    dict(role="user", content="internal message")):
            items.store.append("one", msg, source="cli")
        tool = items.store.append("one", dict(role="tool", content="diagnostic " * 100), source="cli")
        store.ensure_chunk_schema()
        store.register_profile(Provider.model_id, "local-qwen", 2, task="chunk")
        identity = store._identity_from_profile(store._current_chunk_profile())
        store.record_chunk_embedding(f"{tool}:0", Provider.model_id, [1, 0], store_id=tool,
                                     chunk_index=0, char_start=0, char_end=10, token_estimate=5,
                                     identity=identity)
        enroll(core.db_path, include_history=True)
        _follow_batch(store, Provider(), "chunk", stop)
        assert calls == ["Dampfschiff", "Sonnenwind", "internal message"]
        files = directory / "lcm-large-outputs"
        files.mkdir(exist_ok=True)
        (files / "example.json").write_bytes(b"{}")
        (files / "link.json").symlink_to(files / "example.json")
        stats = measure(core.db_path, True, stop)
        assert stats["rows"] == 6 and stats["external_bytes"] == 2
        assert stats["calls"] == stats["outputs"] == stats["notices"] == stats["other"] == 1
        assert stats["covered"] == stats["conversations"] == stats["conversation_chunks"] == 2
        assert stats["indexed_chunks"] == 4 and stats["technical_chunks"] == 1
        assert stats["sources"]["hermes"] == stats["sources"]["codex"] == {"messages": 1, "covered": 1}
        assert measure(core.db_path, False, stop)["conversations"] == 1


def test_replay_repair_keeps_original_references_and_retirement(profile):
    from hermes_lcm.replay_cleanup import _repair_copy, _run

    directory, _, codex = profile
    with closing(sqlite3.connect(directory / "lcm.db")) as db, db:
        for i in range(8):
            key = db.execute("""INSERT INTO lcm_message_rows(session_id,source,role,content,
                    timestamp,ingested_at,tool_call_id) VALUES('sample','cli',?,?,?,?,?)""",
                ("user" if i % 4 == 0 else "tool", f"Butterblume {i % 4}", i,
                 10 if i < 4 else 20, None if i % 4 == 0 else str(i % 4))).lastrowid
            if i % 4 == 0:
                db.execute("INSERT INTO mnemonikon_history VALUES(?)", (key,))
        db.execute("""INSERT INTO summary_nodes(session_id,summary,created_at)
                      VALUES('sample','summary',18)""")
    with MemoryCore(directory) as core:
        items = ArchiveItems(core, ledger_history=True)
        old = items._reference(core.message(key - 3))
        original = items.fetch(ref=old)
    path = directory / "lcm.db"
    work = directory / "private"
    work.mkdir(mode=0o700)
    trial = _run(path, work / "trial.db")
    assert trial["rows"] == 4 and not trial["applied"]
    with pytest.raises(FileExistsError):
        _run(path, work / "trial.db", trial["plan"])
    with pytest.raises(ValueError, match="plan changed"):
        _run(path, work / "rejected.db", "0" * 64)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='mnemonikon_replays'").fetchone()
        with pytest.raises(ValueError, match="changed during backup"):
            _repair_copy(db, expected=trial["plan"], backup_version=(-1,))
    done = _run(path, work / "backup.db", trial["plan"])
    assert done == dict(trial, applied=True)
    with closing(sqlite3.connect(work / "backup.db")) as backup:
        assert backup.execute("SELECT count(*) FROM messages WHERE session_id='sample'").fetchone()[0] == 8
    with pytest.raises(ValueError, match="already repaired"):
        _run(path, work / "second.db", trial["plan"])
    assert not (work / "second.db").exists()
    with MemoryCore(directory) as core:
        items = ArchiveItems(core, ledger_history=True)
        assert items.fetch(ref=old) == original
        assert items.fetch(ref=codex)["content"] == "Sonnenwind"
        assert items.store.get_batch([key])[key]["replay_target"] == key - 4
        assert items.store.get_session_count("sample") == 4
        assert len(DesktopSearch(items).search(query="Butterblume")["hits"]) == 1
        items.ledger_history = False
        with pytest.raises(ItemError):
            items.fetch(ref=old)
        items.ledger_history = True
        with items.store.write_transaction() as db:
            db.execute("DELETE FROM lcm_message_rows WHERE session_id='sample'")
            assert not db.execute("SELECT 1 FROM mnemonikon_replays").fetchall()
        with pytest.raises(ItemError):
            items.fetch(ref=old)


def test_replay_proof_rejects_boundaries_and_partial_matches():
    from collections import Counter
    from hermes_lcm.replay_cleanup import _pairs

    rows = [(i, i % 4, 10 if i < 4 else 20, None, False, False, False, True) for i in range(8)]
    assert len(list(_pairs(rows, [19], set(), Counter()))) == 4
    assert not list(_pairs(rows, [14], set(), Counter()))
    assert not list(_pairs(rows, [19], {7}, Counter()))
    for index, value in [(1, 42), (3, 10), (4, True), (5, True), (6, True)]:
        changed = [list(r) for r in rows]
        changed[6][index] = value
        assert not list(_pairs(changed, [19], set(), Counter()))


def test_replayed_desktop_job_needs_both_verified_receipts(profile):
    from hermes_lcm.desktop_follow import _already_delivered

    directory, _, _ = profile
    with MemoryCore(directory) as core:
        items = ArchiveItems(core, ledger_history=True)
        db = items.store.connection
        for role, stamp in (("user", 10), ("assistant", 11), ("user", 10)):
            data = dict(role=role, timestamp=stamp, content="Probe")
            key = items.store.append("sample", data, source="desktop")
            with items.store.write_transaction() as writer:
                writer.execute("UPDATE lcm_message_rows SET observed_at=? WHERE store_id=?", (stamp, key))
            if role == "user" and db.execute("SELECT count(*) FROM mnemonikon_items WHERE source='hermes'").fetchone()[0]:
                break
            items.ingest(source="hermes", thread_id="sample", turn_id="turn", item_id=str(key), **data)
        assert _already_delivered(db, key, "turn", 11)
        assert not _already_delivered(db, key, "turn", 12)
        with items.store.write_transaction() as writer:
            writer.execute("UPDATE mnemonikon_items SET row_hash='bad' WHERE source='hermes'")
        assert not _already_delivered(db, key, "turn", 11)
