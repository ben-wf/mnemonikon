"""Public search behaviour, without a model download or access to a user profile."""

from contextlib import closing
import math

from hermes_lcm.archive_items import ArchiveItems
from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.embedding_provider import LocalQwenProvider
from hermes_lcm.service_vectors import relevant_passages
from hermes_lcm.vector_store import EmbeddingIdentity, VectorStore


def add(items, n, text, thread="one"):
    return items.ingest(source="hermes", thread_id=thread, turn_id=str(n), item_id=str(n),
                        role="user", content=text)["ref"]


def test_search_refills_after_notices_and_duplicates(tmp_path):
    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        prefix = "Schokokekse " + "🍪 " * 2000 + "KÉKSE " + "hier " * 600
        refs = {add(items, n, prefix + str(n)) for n in range(6)}
        quoted = add(items, 6, "Zitat [IMPORTANT: Background process Kekse]")
        duplicate = "Kekse am Sonntag"
        copies = {add(items, n, duplicate, thread=str(n)) for n in range(7, 17)}
        for n in range(17, 47):
            add(items, n, f"[IMPORTANT: Background process {n} completed] Kekse")
        add(items, 48, "[ASYNC DELEGATION BATCH COMPLETE — Kekse]")
        hits = items.recall(query="Kekse", limit=20)["hits"]
        assert len(hits) == 8
        assert {h["ref"] for h in hits} - copies == refs | {quoted}
        for hit in hits:
            assert hit["match_type"] == "text"
            if hit["ref"] in refs:
                assert hit["offset"] > 0 and "KÉKSE" in hit["content"]
            page = items.fetch(ref=hit["ref"], offset=hit["offset"])
            assert page["content"].startswith(hit["content"])
        assert items.recall(query="Nichtvorhanden")["hits"] == []


def test_search_scores_before_fusion_and_prefers_words(tmp_path, monkeypatch):
    model = "Qwen/Qwen3-Embedding-0.6B"
    config = LCMConfig(embeddings_enabled=True, embedding_provider="local-qwen",
                       embedding_model=model, local_qwen_home=str(tmp_path / "model-root"))
    passages = [("Morgenstern", .94), ("Morgenstern", .95), ("Fremdes Thema", .78),
                ("[IMPORTANT: Background process foo completed]", .99)]
    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        direct = add(items, 0, "Die Venus am Abend.")
        with closing(VectorStore(memory.db_path)) as store:
            store.register_profile(model, "local-qwen", 2, task="chunk")
            identity = EmbeddingIdentity.canonical("local-qwen", model, "", 2, "float32", "little", "chunk")
            for n, (text, score) in enumerate(passages, 1):
                key = int(add(items, n, text).split(":")[2])
                store.record_chunk_embedding(
                    f"{key}:0", model, [score, math.sqrt(1 - score**2)], store_id=key, chunk_index=0,
                    char_start=0, char_end=len(text), token_estimate=5, identity=identity,
                )
    monkeypatch.setattr(LocalQwenProvider, "_request", lambda *a, **kw: [{"mean": [1, 0]}])
    with MemoryCore(tmp_path, config=config) as memory:
        items = ArchiveItems(memory)
        first, second = items.recall(query="Venus")["hits"]
        assert first["ref"] == direct and first["match_type"] == "text"
        assert second["content"] == "Morgenstern" and second["match_type"] == "semantic"
        assert items.recall(query="Venus", limit=1)["hits"] == [first]
        assert items.recall(query='"Venus"')["hits"] == [first]
        assert items.recall(query="Xyz0987")["hits"] == []


def test_no_automatic_filling_from_nearest_neighbours():
    close = [("near", .91)]
    tail = [("weak", .82)] * 30
    perfect = [("same", 1.0)] * 30
    assert relevant_passages(perfect, "Venus") == perfect
    assert relevant_passages(close + tail, "die Fahrt mit dem Zug") == close
    assert relevant_passages(tail, "die Fahrt mit dem Zug") == []
    assert relevant_passages([("weak", .749)], "Kekse") == []
    assert relevant_passages([("near", .75)], "Kekse") == [("near", .75)]
    assert relevant_passages([("invalid", math.nan)], "Kekse") == []
