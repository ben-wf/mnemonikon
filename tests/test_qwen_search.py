"""Model-independent checks for the local Qwen migration and shared ranking."""

from contextlib import closing
import math
import sqlite3

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.embedding_follow import follow_cursor
from hermes_lcm.embedding_provider import LocalQwenProvider as Qwen, resolve_provider
from hermes_lcm.qwen_migration import identity, plan, publish
from hermes_lcm.service import _settings, launch_agent
from hermes_lcm.service_keywords import groups
from hermes_lcm.service_search import DesktopSearch
from hermes_lcm.service_vectors import PassageCache, relevant_passages
from hermes_lcm.vector_store import VectorStore


def add(items, n, text, source="hermes"):
    return items.ingest(
        source=source,
        role="user",
        content=text,
        thread_id=str(n),
        item_id=str(n),
        turn_id=str(n),
    )["ref"]


def config():
    return LCMConfig(
        embeddings_enabled=True,
        embedding_provider="local-qwen",
        embedding_model=Qwen.model_name,
    )


def old_db(memory):
    with closing(VectorStore(memory.db_path)) as store:
        store.ensure_chunk_schema()
        for task in ("summary", "chunk"):
            store.register_profile(
                "intfloat/multilingual-e5-small", "local-e5", 384, task=task
            )


def test_migration_reuses_vectors_without_losing_provenance(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    stage = tmp_path / "test.sqlite"
    with MemoryCore(tmp_path, config=config()) as memory:
        items = ArchiveItems(memory)
        refs = {
            add(items, 0, "Der Zug fährt um neun Uhr."),
            add(items, 1, "Der Zug fährt um neun Uhr.", "codex"),
        }
        old_db(memory)
        with closing(sqlite3.connect(memory.db_path.as_uri(), uri=True)) as db:
            with closing(sqlite3.connect(stage)) as dest:
                assert plan(db, dest) == 1
                assert dest.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 2
                dest.execute(
                    "UPDATE work SET vec=?", (np.eye(1, 1024, dtype="<f4").tobytes(),)
                )
                dest.commit()
            add(items, 2, "Later arrival")
            publish(db, stage)
            assert follow_cursor(db, "chunk", identity("chunk")) == 2
            assert (
                db.execute(
                    "SELECT count(*) FROM lcm_embedding_profile WHERE active=0"
                ).fetchone()[0]
                == 2
            )
        cache = PassageCache(memory.db_path)
        cache.refresh()
        assert cache.snapshot.count == 2
        memory._config._service_passages = cache
        monkeypatch.setattr(
            Qwen, "_request", lambda *a, **k: [{"mean": [1.0] + [0.0] * 1023}]
        )
        search = DesktopSearch(items)
        assert {h["ref"] for h in search.search(query="Abfahrt")["hits"]} == refs
        assert len(search.recall(query="Abfahrt")["hits"]) == 1
        assert len(search.search(query="Abfahrt", source="codex")["hits"]) == 1
        assert not search.search(query='"Abfahrt"')["hits"]
        assert not search.search(query="Abfahrt", mode="text")["hits"]
        with pytest.raises(ItemError):
            search.recall(query="Abfahrt", limit=True)


def test_corrupt_migration_or_changed_source_never_switches_profiles(tmp_path):
    stage = tmp_path / "cache.db"
    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        add(items, 1, "Noch da")
        old_db(memory)
        with closing(sqlite3.connect(memory.db_path.as_uri(), uri=True)) as db:
            with closing(sqlite3.connect(stage)) as dest:
                plan(db, dest)
                dest.execute("UPDATE work SET vec=zeroblob(4096)")
                dest.commit()
            with pytest.raises(ValueError, match="vector"):
                publish(db, stage)
            with closing(sqlite3.connect(stage)) as dest:
                dest.execute("UPDATE chunks SET source=source+1")
                dest.commit()
                with pytest.raises(ValueError, match="mapping"):
                    publish(db, stage)
                plan(db, dest)
            db.execute("DELETE FROM messages WHERE store_id=1")
            db.commit()
            with pytest.raises(ValueError, match="changed"):
                publish(db, stage)
            assert (
                db.execute(
                    "SELECT count(*) FROM lcm_embedding_profile WHERE provider='local-e5' AND active=1"
                ).fetchone()[0]
                == 2
            )


def test_qwen_guard_and_keyword_scope(tmp_path, monkeypatch):
    cfg = config()
    cfg.embeddings_enabled = False
    tags = [["Bilder", "Bild", "Noun"], ["Druck", "Druck", "Noun"]]
    selected = groups(tags)
    assert groups([tags[0], tags[0]]) == []
    monkeypatch.setattr("hermes_lcm.service_keywords.keywords", lambda *_: selected)
    with MemoryCore(tmp_path, config=cfg) as memory:
        items = ArchiveItems(memory)
        first = add(items, 1, "Bild beim Druck")
        second = add(items, 2, "Druck mit Bild", "codex")
        search = DesktopSearch(items)
        query = "Welche Bilder für den Druck?"
        (hit,) = search.search(query=query, source="hermes")["hits"]
        assert hit["match_type"] == "keyword" and hit["ref"] == first
        assert items.fetch(ref=hit["ref"])["content"] == hit["content"]
        assert {r["ref"] for r in search.recall(query=query)["hits"]} == {first, second}
        assert not search.search(query=query, mode="semantic")["hits"]
        assert not search.search(query=query, mode="text")["hits"]
        assert not search.search(query='"Bilder für den Druck"')["hits"]
        selected.append({"kobaltwerk"})
        assert not search.search(query=query)["hits"]
        add(items, 3, "Kobaltwerk", "codex")
        assert not search.search(query=query, source="hermes")["hits"]


def test_model_config_and_launch_agent(tmp_path, monkeypatch):
    import plistlib
    from hermes_lcm import service

    target = tmp_path / "tools/qwen"
    (target / "model").mkdir(parents=True)
    python = target / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    cfg = _settings(qwen_home=tmp_path)
    assert resolve_provider(cfg).dim == 1024
    monkeypatch.setattr(service, "__file__", str(tmp_path / "mnemonikon/service.py"))
    args = plistlib.loads(launch_agent(tmp_path, "test", qwen_home=tmp_path))[
        "ProgramArguments"
    ]
    assert "--qwen-home" in args and "--e5-home" not in args


def test_keyword_index_excludes_tool_calls_from_evidence(tmp_path):
    from hermes_lcm.service_keywords import prepare_index, supplements

    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        add(items, 1, "Bild Druck")
        key = int(add(items, 2, "Druck Kobaltwerk").split(":")[2])
        db = items.store.connection
        from hermes_lcm.packed_archive import physical_messages

        with db:
            prepare_index(db)
            db.execute(f"UPDATE {physical_messages(db)} SET tool_calls='[1]' WHERE store_id=?", (key,))
        terms = [{"bild"}, {"druck"}]
        assert supplements(db, terms, "1", []) == [1]
        assert not supplements(db, terms + [{"kobaltwerk"}], "1", [])


def test_duplicate_text_does_not_set_rank_30_threshold(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    monkeypatch.setattr(
        Qwen, "_request", lambda *a, **k: [{"mean": [1.0] + [0.0] * 1023}]
    )
    with MemoryCore(tmp_path, config=config()) as memory:
        items = ArchiveItems(memory)
        with closing(VectorStore(memory.db_path)) as store:
            store.ensure_chunk_schema()
            store.register_profile(
                Qwen.model_name, Qwen.provider_id, Qwen.dim, task="chunk"
            )
            for n in range(34):
                ref = add(items, n, "Gleicher Wortlaut" if n else "Gesuchte Stelle")
                i = int(ref.split(":")[2])
                v = 0.83 if n else 0.80
                store.record_chunk_embedding(
                    str(i) + ":0",
                    Qwen.model_name,
                    [v, math.sqrt(1 - v * v)] + [0.0] * 1022,
                    store_id=i,
                    chunk_index=0,
                    char_start=0,
                    char_end=15,
                    token_estimate=5,
                    identity=store._identity_from_profile(store._current_chunk_profile()),
                )
        hits = DesktopSearch(items).recall(query="Was bedeutet das?")["hits"]
        assert {h["content"] for h in hits} == {"Gleicher Wortlaut", "Gesuchte Stelle"}


def test_qwen_weak_suggestions_and_local_thresholds():
    def selected(scores, query="Wo ist das?"):
        return [v for _, v in relevant_passages(list(enumerate(scores)), query, "local-qwen")]

    assert selected([0.59, 0.58, 0.57, 0.56]) == [0.59, 0.58, 0.57]
    assert selected([0.80, 0.74, 0.67]) == [0.80, 0.74]
    assert selected([0.80, 0.715] + [0.70] * 28) == [0.80]
    assert selected([0.749], "Gebäck") == []
    assert selected([0.98], "X123") == []
    assert selected([0.98], '"nur wörtlich"') == []


def test_activation_respects_live_service_and_indexer_locks(tmp_path):
    import fcntl
    from hermes_lcm.qwen_migration import offline

    for filename in ("service.lock", "lcm.db.embedding-follow.lock"):
        with (tmp_path / filename).open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with pytest.raises(BlockingIOError), offline(tmp_path):
                pytest.fail("Activation acquired a busy lock")
    with offline(tmp_path):
        pass


def test_windowed_worker_keeps_overlap_and_last_token():
    from types import SimpleNamespace
    from hermes_lcm.local_qwen_worker import windows

    class Tokens:
        def encode(self, text, *, add_special_tokens):
            assert not add_special_tokens
            return SimpleNamespace(
                ids=list(map(ord, text)),
                offsets=[(i, i + 1) for i in range(len(text))],
            )

    text = "Ä🇩🇪?" * 670
    parts = list(windows(Tokens(), text))
    assert len(parts) == 3 and parts[0][0] == 0 and parts[-1][1] == len(text)
    for i, (start, end, tokens) in enumerate(parts):
        if i:
            assert parts[i - 1][1] - start == 24
        assert len(tokens) <= 1024
        assert tokens == list(map(ord, text[start:end])) + [151643]


def test_neutral_cursor_upgrade_does_not_skip_or_reindex(tmp_path):
    from hermes_lcm.embedding_follow import enroll

    p = tmp_path / "cursors.db"
    with closing(sqlite3.connect(p)) as db:
        with db:
            db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO metadata VALUES (?,?)", [
                ("lcm_local_e5_since_summary", "42"),
                ("lcm_local_e5_since_chunk", "124"),
                ("lcm_local_e5_cursor_test", "399"),
                ("unrelated", "stay"),
            ])
        for _ in range(2):
            enroll(p, include_history=True)
            assert follow_cursor(db, "summary", "new") == 42
            assert follow_cursor(db, "chunk", "test") == 399
            assert follow_cursor(db, "chunk", "new") == 124
            assert not db.execute("SELECT key FROM metadata WHERE key GLOB '*e5*'").fetchall()
            assert db.execute("SELECT value FROM metadata WHERE key='unrelated'").fetchone()[0] == "stay"


def test_research_embeddings_do_not_touch_conversation_storage():
    from types import SimpleNamespace
    from hermes_lcm.service import ProfileService, RESEARCH_INSTRUCTION, RESEARCH_MODEL

    calls = []

    def request(job, timeout):
        calls.append(job)
        return [{"mean": [1.0] + [0.0] * 1023} for _ in job["texts"]]

    service = object.__new__(ProfileService)
    service.config = config()
    with pytest.raises(ItemError, match="model_unavailable"):
        service.research_embeddings(kind="query", texts=["Why?"])
    service.config._local_embedding_runtime = SimpleNamespace(request=request)
    result = service.research_embeddings(kind="query", texts=["Why?"])
    assert result["model"] == RESEARCH_MODEL
    assert calls[-1] == {"kind": "document", "pool_only": True, "texts": [RESEARCH_INSTRUCTION + "Why?"]}
    result = service.research_embeddings(kind="passage", texts=["a\x00", "b"])
    assert len(result["vectors"]) == 2 and calls[-1]["texts"] == ["a\x00", "b"]
    for kind, texts in (("x", ["a"]), ("query", ["a", "b"]), ("query", ["z"*1001]), ("query", ["a\x00b"]),
                        ("passage", ["a"]*5), ("passage", ["  "]), ("passage", ["a"*8193])):
        with pytest.raises(ItemError, match="invalid_request"):
            service.research_embeddings(kind=kind, texts=texts)
    service.config.embedding_provider = "local-e5"
    with pytest.raises(ItemError, match="model_unavailable"):
        service.research_embeddings(kind="query", texts=["a"])
    assert len(calls) == 2


def test_conflicting_frontiers_roll_back(tmp_path):
    from hermes_lcm.embedding_follow import enroll

    p = tmp_path / "conflict.db"
    with closing(sqlite3.connect(p)) as db:
        with db:
            db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO metadata VALUES (?,?)", [
                ("lcm_local_e5_since_chunk", "1"),
                ("lcm_local_e5_cursor_test", "100"),
                ("lcm_local_embedding_cursor_test", "101"),
            ])
        with pytest.raises(ValueError, match="Conflicting"):
            enroll(p, include_history=True)
        assert db.execute("SELECT count(*) FROM metadata WHERE key GLOB 'lcm_local_e5_*'").fetchone()[0] == 2


def test_document_pooling_preserves_order_and_long_inputs(monkeypatch):
    from hermes_lcm import local_qwen_worker as worker

    np = pytest.importorskip("numpy")
    calls = []

    def predict(batch):
        calls.append([len(s) for s in batch])
        return np.asarray([[s[0], 1.] for s in batch], dtype=np.float32)

    sequences = {"a": [[1]], "b": [[2]*500], "c": [[3]*1000],
                 "d": [[4]*900, [6]*920], "e": [[7]*10]}
    monkeypatch.setattr(worker, "windows", lambda tok, t: [(0, 0, s) for s in sequences[t]])
    rows = list(worker._pooled_documents(None, predict, list(sequences)))
    assert calls == [[1, 500], [1000], [900], [920], [10]]
    vectors = np.array([row["mean"] for row in rows])
    np.testing.assert_allclose(vectors[:, 0] / vectors[:, 1], [1, 2, 3, 5, 7])
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1)
