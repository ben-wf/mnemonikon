"""Synthetic archives only."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.core import MemoryCore
from hermes_lcm.config import LCMConfig
from hermes_lcm.dag import SummaryNode
from hermes_lcm.retention import codex_deleted, purge, reconcile
from hermes_lcm.shared_context import recall_context
from hermes_lcm.vector_store import EmbeddingIdentity, VectorStore


def add(items, tid, source="codex", text="Sandbank"):
    return items.ingest(source=source, thread_id=tid, turn_id="turn", item_id="1",
                        role="user", content=text)["ref"]


def test_atomic_deletion_with_vectors_rollover_and_replay(tmp_path):
    with MemoryCore(tmp_path) as memory:
        archive = ArchiveItems(memory, ledger_history=True)
        old = add(archive, "a")
        keep = add(archive, "a", "hermes", "Nachricht")
        key = int(old.split(":")[2])
        graph = memory._storage.dag
        leaf = graph.add_node(SummaryNode(session_id="moved", summary="Sandbank", source_ids=[key]))
        graph.add_node(SummaryNode(session_id="other", summary="Sandbank", source_ids=[leaf], source_type="nodes"))
        graph.add_node(SummaryNode(session_id="other", summary="Nachricht"))
        model = "Qwen/Qwen3-Embedding-0.6B"
        identity = EmbeddingIdentity.canonical("local-qwen", model, "", 1024, "float32", "little", "chunk")
        with closing(VectorStore(memory.db_path, config=LCMConfig())) as store:
            store.register_profile(model, "local-qwen", 1024, task="chunk")
            store.record_chunk_embedding(f"{key}:0", model, [1.] + [0.] * 1023, store_id=key, chunk_index=0,
                                         char_start=0, char_end=8, token_estimate=1, identity=identity)
        with pytest.raises(RuntimeError):
            with archive.store.write_transaction() as db:
                purge(db, "codex", {"a"})
                raise RuntimeError()
        assert archive.fetch(ref=old)["content"] == "Sandbank"
        with archive.store.write_transaction() as db:
            assert purge(db, "codex", {"a"}) == 1
            assert purge(db, "codex", {"a"}) == 0
        for table in ("lcm_chunk_meta", "lcm_chunk_vectors", "lcm_chunk_binary"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        for table in ("messages_fts", "nodes_fts"):
            assert not db.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH 'Sandbank'").fetchall()
        assert db.execute("SELECT count(*) FROM summary_nodes").fetchone()[0] == 1
        with pytest.raises(ItemError, match="stale_reference"):
            archive.fetch(ref=old)
        assert archive.fetch(ref=keep)["content"] == "Nachricht"
    with MemoryCore(tmp_path) as memory:
        with pytest.raises(ItemError, match="thread_deleted"):
            add(ArchiveItems(memory), "a")


def test_hermes_retirement_preserves_archive_and_shared_payload(tmp_path):
    native = tmp_path / "host"
    profile = tmp_path / "profiles" / "example"
    native.mkdir()
    profile.mkdir(parents=True)
    with closing(sqlite3.connect(native / "state.db", isolation_level=None)) as state:
        state.executescript("CREATE TABLE state_meta(key,value); CREATE TABLE sessions(id); INSERT INTO sessions VALUES('active')")
        for key in ("active", "gone", "sweep", "unscoped"):
            marker = {"retired_at": 1}
            if key != "unscoped":
                marker["own"] = True
            if key == "sweep":
                marker["expires"] = True
            state.execute("INSERT INTO state_meta VALUES(?,?)", ("gateway.retired_session.v1." + key, json.dumps(marker)))
    with MemoryCore(native) as n, MemoryCore(profile) as memory:
        archive = ArchiveItems(memory, ledger_history=True)
        for tid in ("active", "archived", "sweep", "gone", "unscoped"):
            add(archive, tid, "hermes")
            archive.store.append(tid, {"role": "user", "content": "test"})
            n._storage.messages.append(tid, {"role": "user", "content": "test"})
        folder = native / "lcm-large-outputs"
        folder.mkdir(exist_ok=True)
        for name in ("shared.json", "owned.json", "other.json"):
            (folder / name).write_text(json.dumps({"session_id": "other" if name == "other.json" else "gone"}))
            body = f"[Externalized tool output: abc; ref={name}]"
            n._storage.messages.append("gone", {"role": "tool", "content": body})
            if name == "shared.json":
                n._storage.messages.append("active", {"role": "tool", "content": body})
        assert reconcile(profile, "hermes", native, history=True) == 2
        assert reconcile(profile, "hermes", native, history=True) == 0
        assert sorted(f.name for f in folder.iterdir()) == ["other.json", "shared.json"]
        for db in (archive.store.connection, n._storage.messages.connection):
            assert db.execute("SELECT COUNT(*) FROM messages WHERE session_id IN ('gone','hermes:gone')").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(DISTINCT session_id) FROM messages WHERE session_id NOT LIKE 'hermes:%'").fetchone()[0] == 4
        with pytest.raises(sqlite3.IntegrityError, match="retired_session"):
            n._storage.messages.append("gone", {"role": "user", "content": "retry"})


def test_codex_two_stores_archive_move_outage_and_delete(tmp_path):
    tid = str(uuid.uuid4())
    for name in ("sessions", "archived_sessions"):
        (tmp_path / name).mkdir()
    path = tmp_path / "sessions" / ("rollout-" + tid + ".jsonl")
    path.touch()
    with (MemoryCore(tmp_path) as memory,
          closing(sqlite3.connect(tmp_path / "state_5.sqlite", isolation_level=None)) as state,
          closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite", isolation_level=None)) as hist):
        archive = ArchiveItems(memory)
        add(archive, tid)
        add(archive, "never-seen")
        db = archive.store.connection
        state.executescript("CREATE TABLE threads(id,rollout_path); INSERT INTO threads VALUES('other','')")
        state.execute("INSERT INTO threads VALUES(?,?)", (tid, str(path)))
        hist.executescript("""CREATE TABLE thread_history_projection_state(thread_id);
            INSERT INTO thread_history_projection_state VALUES('other');
            CREATE TABLE thread_turns(thread_id); CREATE TABLE thread_items(thread_id)""")
        hist.execute("INSERT INTO thread_history_projection_state VALUES(?)", (tid,))
        assert not codex_deleted(db, tmp_path, 0)
        moved = path.rename(tmp_path / "archived_sessions" / (path.name + ".zst"))
        state.execute("DELETE FROM threads WHERE id=?", (tid,))
        assert not codex_deleted(db, tmp_path, 1)
        hist.execute("DELETE FROM thread_history_projection_state WHERE thread_id=?", (tid,))
        assert not codex_deleted(db, tmp_path, 100)
        assert not codex_deleted(db, tmp_path, 200)
        moved.unlink()
        assert not codex_deleted(db, tmp_path, 201)
        assert not codex_deleted(db, tmp_path, 259)
        assert codex_deleted(db, tmp_path, 261) == {tid}
        db.commit()
        assert reconcile(tmp_path, "codex", tmp_path) == 1
        assert reconcile(tmp_path, "codex", tmp_path) == 0


def test_direct_indirect_contradiction_and_duplicate_reply():
    def hit(key, text, role="assistant", source="hermes"):
        return dict(ref=f"mn1:a:{key}:b", origin=dict(thread_id="s", turn_id="t", source=source,
                                                     role=role), offset=0, content=text)
    reply = hit(100003, "Papagei ist grün.")
    question = hit(100002, "Papagei Farbe?", "user")
    question["reply"] = dict(reply, content="Papagei ist")
    original = hit(100001, "Papagei ist blau.", source="codex")
    hits = [hit(100004, "Papagei Referenz 100001"), question, reply, original]
    client = SimpleNamespace(request=lambda *args, **kwargs: {"hits": hits})
    for prompt in ("Papagei", "Was hatten wir für den Papagei vereinbart?"):
        result = recall_context(client, set(), prompt, codex_thread="new")
        assert "blau" in result and result.count("100003") == 1 and "100002" in result
        assert "100004" not in result
    assert not recall_context(client, set(), "Okay, bitte alles umsetzen.", codex_thread="new")
    assert not recall_context(client, set(), "Wettervorhersage", codex_thread="new")


def test_ingest_baseline_and_db_replacement_veto(tmp_path):
    from hermes_lcm.retention import observe_ingest

    tid = str(uuid.uuid4())
    path = tmp_path / "sessions" / (tid + ".jsonl")
    path.parent.mkdir()
    path.touch()
    with (MemoryCore(tmp_path) as memory,
          closing(sqlite3.connect(tmp_path / "state_5.sqlite", isolation_level=None)) as state,
          closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite", isolation_level=None)) as hist):
        archive = ArchiveItems(memory)
        add(archive, tid)
        db = archive.store.connection
        state.executescript("CREATE TABLE threads(id,rollout_path)")
        state.execute("INSERT INTO threads VALUES(?,?)", (tid, str(path)))
        hist.executescript("""CREATE TABLE thread_history_projection_state(thread_id);
            INSERT INTO thread_history_projection_state VALUES('unrelated')""")
        hist.execute("INSERT INTO thread_history_projection_state VALUES(?)", (tid,))
        with archive.store.write_transaction():
            observe_ingest(db, tmp_path, tid)
        assert db.execute("SELECT thread_id FROM mnemonikon_observed").fetchone()[0] == tid
        path.unlink()
        (tmp_path / "state_5.sqlite").rename(tmp_path / "old.sqlite")
        with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as new:
            new.executescript("CREATE TABLE threads(id,rollout_path); INSERT INTO threads VALUES('unrelated','')")
        assert not codex_deleted(db, tmp_path, 0)
        assert not codex_deleted(db, tmp_path, 120)


def test_automatic_quote_tracks_a_late_match_and_restores_exact_offset():
    body = "Vorspann " * 75 + "Flamingo-Kennwort Federweiß" + " Nachsatz" * 50
    hit = dict(content=body, offset=37, ref="mn1:x:987654:y",
               origin=dict(source="codex", thread_id="one", role="assistant"))
    client = SimpleNamespace(request=lambda *args, **kwargs: {"hits": [hit, hit]})
    for prompt in ("Wie lautete das Flamingo-Kennwort?", "Was war unser Testwort für den Flamingo?"):
        result = recall_context(client, set(), prompt, codex_thread="two")
        row, = [json.loads(line) for line in result.splitlines()[2:-1]]
        start = row["offset"] - 37
        assert start > 0 and body[start:start+480] == row["text"]
        assert "Flamingo-Kennwort Federweiß" in row["text"]
        assert not recall_context(client, set(), prompt, codex_thread="one")
