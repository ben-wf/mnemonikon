from contextlib import closing
import sqlite3
import threading


from hermes_lcm import embedding_follow as follow
from hermes_lcm.config import LCMConfig
from hermes_lcm.dag import SummaryDAG, SummaryNode
from hermes_lcm.embedding_provider import EmbeddedDocumentBatch, PassageVector
from hermes_lcm.store import MessageStore
from hermes_lcm.vector_store import VectorStore


def test_new_text_is_resumable_and_local(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    config = LCMConfig(embeddings_enabled=True, embedding_auto_index=True,
                       embedding_provider="local-e5", embedding_model="intfloat/multilingual-e5-small")
    stop = threading.Event()
    calls = []

    class Provider:
        provider_id = "local-e5"
        model_id = config.embedding_model

        def embed_follow_batches(self, texts):
            for i, text in enumerate(texts):
                if text == "interrupt here" and calls.count(text) == 0:
                    calls.append(text)
                    raise RuntimeError("interrupt")
                calls.append(text)
                v = PassageVector([1, 0], [(0, len(text), [1, 0])])
                yield EmbeddedDocumentBatch((i,), (v,))

    monkeypatch.setattr(follow, "resolve_provider", lambda *a, **k: Provider())
    with closing(MessageStore(path)) as messages, closing(SummaryDAG(path)) as dag:
        with closing(VectorStore(path)) as vectors:
            for task in ("summary", "chunk"):
                vectors.register_profile(config.embedding_model, "local-e5", 2, task=task)
        messages.append("old", {"role": "user", "content": "historical"})
        dag.add_node(SummaryNode(session_id="old", summary="old summary"))
        follow.enroll(path)
        for role, content in [("user", "yes"), ("assistant", "ok"), ("tool", "tool output"),
                              ("assistant", "interrupt here"), ("user", "[ASYNC DELEGATION COMPLETE]"),
                              ("system", "session instruction"), ("assistant", "")]:
            messages.append("new", dict(role=role, content=content))
        dag.add_node(SummaryNode(session_id="new", summary="new summary"))
        follow.follow_once(path, config, stop)
        follow.enroll(path)
        follow.follow_once(path, config, stop)
        assert calls == ["new summary", "yes", "ok", "interrupt here", "interrupt here"]
        follow.follow_once(path, config, stop)
        assert len(calls) == 5
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT COUNT(*) FROM lcm_chunk_meta").fetchone()[0] == 3
            assert db.execute("SELECT COUNT(*) FROM lcm_e5_passages").fetchone()[0] == 1
        config.embedding_provider = "voyage"
        messages.append("new", {"role": "user", "content": "local only"})
        follow.follow_once(path, config, stop)
        assert len(calls) == 5


def test_local_follow_reuses_load_and_resumes_partial_responses(monkeypatch):
    from hermes_lcm.embedding_provider import LocalE5Provider

    p = LocalE5Provider("intfloat/multilingual-e5-small", 120)
    requests = []

    def request(texts, kind, timeout, *, slice_seconds):
        requests.append(list(texts))
        assert kind == "document" and slice_seconds == 3 and timeout == 120
        # Simulate the worker yielding early to other callers.
        return [{"mean": [1], "spans": [(0, len(t), [1])]} for t in texts[:3]]

    monkeypatch.setattr(p, "_request", request)
    texts = list(map(str, range(20))) + ["L" * 32769, "last"]
    batches = list(p.embed_follow_batches(texts))
    assert len(requests[0]) == 16
    assert [i for b in batches for i in b.indexes] == list(range(len(texts)))
    assert [v.spans[0][1] for b in batches for v in b.vectors] == list(map(len, texts))
    assert requests[-2:] == [[texts[-2]], ["last"]]
    assert list(p.embed_follow_batches([])) == []


def test_local_follow_rejects_invalid_worker_progress(monkeypatch):
    import pytest
    from hermes_lcm.embedding_provider import LocalE5Provider, EmbeddingProviderError

    p = LocalE5Provider("intfloat/multilingual-e5-small", 120)
    for response in [[], [{}, {}], None]:
        monkeypatch.setattr(p, "_request", lambda *a, **k: response)
        with pytest.raises(EmbeddingProviderError):
            list(p.embed_follow_batches(["one"]))


def test_worker_yields_between_texts_and_always_completes_first(monkeypatch):
    from hermes_lcm import local_e5_worker as worker

    clock = [4.]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    job = dict(texts=["a", "b", "c"], slice_seconds=3., soft_timeout=90.)
    stream = worker._texts_for_request(job, requested_at=0.)
    assert next(stream) == "a"
    clock[0] += 2
    assert next(stream) == "b"
    clock[0] += 2
    assert list(stream) == []
    clock[0] = 100
    assert list(worker._texts_for_request(job, 0.)) == ["a"]
    assert list(worker._texts_for_request({"texts": job["texts"]}, 0.)) == job["texts"]


def test_recover_preserves_cursor_and_excludes_tool_data(tmp_path):
    from hermes_lcm.conversation_index import recover
    import pytest

    path = tmp_path / "archive.db"
    calls = []

    class Provider:
        provider_id = "local-e5"
        model_id = "intfloat/multilingual-e5-small"

        def embed_follow_batches(self, texts):
            for i, text in enumerate(texts):
                calls.append(text)
                yield EmbeddedDocumentBatch((i,), (PassageVector([1, 0], [(0, len(text), [1, 0])]),))

    stop = threading.Event()
    with closing(MessageStore(path)) as messages, closing(SummaryDAG(path)), closing(VectorStore(path)) as store:
        store.register_profile(Provider.model_id, "local-e5", 2, task="chunk")
        for role, content in [("tool", "result"), ("assistant", "a call"), ("user", "question"),
                              ("user", "[IMPORTANT: Background process 1 completed]"),
                              ("system", "session"), ("assistant", "answer")]:
            msg = dict(role=role, content=content)
            if content == "a call":
                msg["tool_calls"] = [{"id": "test"}]
            messages.append("old", msg)
        follow.enroll(path)
        messages.append("live", dict(role="user", content="new"))
        profile = store._current_chunk_profile()
        def get_cursor():
            return follow.follow_cursor(store.connection, "chunk", profile["identity_hash"])
        prior = get_cursor()
        run = recover(store, Provider(), stop, batch_size=1)
        assert next(run) == 1
        stop.set()
        assert list(run) == []
        stop.clear()
        assert list(recover(store, Provider(), stop)) == [2]
        assert list(recover(store, Provider(), stop)) == [2]
        assert calls == ["question", "answer"]
        assert get_cursor() == prior
        follow._follow_batch(store, Provider(), "chunk", stop)
        assert calls[-1] == "new"
        item = messages.append("live", dict(role="user", content="remove"))
        store.connection.execute("DELETE FROM messages WHERE store_id=?", (item,))
        with pytest.raises(RuntimeError, match="source changed"):
            follow._publish(store, Provider(), stop, [(item, "remove")], "chunk",
                            store._identity_from_profile(profile))
        assert not store.connection.execute(
            "SELECT 1 FROM lcm_chunk_meta WHERE store_id=?", (item,)).fetchone()


def test_local_e5_preserves_literal_tool_evidence_against_double_votes(tmp_path, monkeypatch):
    from hermes_lcm.core import MemoryCore
    from hermes_lcm.embedding_provider import LocalE5Provider

    model = "intfloat/multilingual-e5-small"
    config = LCMConfig(embeddings_enabled=True, embedding_provider="local-e5",
                       embedding_model=model, local_e5_home=str(tmp_path / "model"))
    monkeypatch.setattr(LocalE5Provider, "_request", lambda *a, **kw: [{"mean": [1, 0]}])
    with MemoryCore(tmp_path, config=config) as core, closing(VectorStore(core.db_path)) as store:
        store.ensure_chunk_schema()
        for task in ("summary", "chunk"):
            store.register_profile(model, "local-e5", 2, task=task)
        tool, = core.append(source="hermes", thread_id="one",
                            messages=[dict(role="tool", content="ENOSPC: no space left")])
        other, = core.append(source="hermes", thread_id="two",
                             messages=[dict(role="user", content="another task")])
        node = core._storage.dag.add_node(SummaryNode(
            session_id="hermes:two", summary="another task", source_type="messages", source_ids=[other]))
        store.record_embedding(str(node), "summary", model, PassageVector([1, 0], [(0, 12, [1, 0])]),
                               identity=store._identity_from_profile(store._current_profile()))
        store.record_chunk_embedding(f"{other}:0", model, [1, 0], store_id=other,
                                     chunk_index=0, char_start=0, char_end=12, token_estimate=3,
                                     identity=store._identity_from_profile(store._current_chunk_profile()))
        hit, = core.recall("ENOSPC", limit=1)["hits"]
        assert hit["store_id"] == tool and hit["arms"] == ["fts"]
