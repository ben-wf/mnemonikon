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
            client = SimpleNamespace(home=tmp_path, path=directory / "test.sock")
            assert Receipts(client, "hermes").request("ingest", **delivery) == {"inserted": False}
            with closing(sqlite3.connect(tmp_path / "state.db")) as state, state:
                state.executescript("CREATE TABLE state_meta(key,value); CREATE TABLE sessions(id);")
                state.execute("INSERT INTO state_meta VALUES(?,?)", ("gateway.retired_session.v1.one",
                              json.dumps({"own": True, "retired_at": 1})))
            assert reconcile(directory, "hermes", tmp_path) == 2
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
