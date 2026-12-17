from contextlib import closing

import pytest

from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.service_vectors import PassageCache
from hermes_lcm.vector_store import EmbeddingIdentity, VectorStore


def test_cache_ranking_replacement_append_and_filtering(tmp_path):
    pytest.importorskip("numpy")
    config = LCMConfig()
    model = "Qwen/Qwen3-Embedding-0.6B"
    identity = EmbeddingIdentity.canonical("local-qwen", model, "", 1024, "float32", "little", "chunk")
    query = [1., 0.] + [0.] * 1022
    other = [0., 1.] + [0.] * 1022
    with MemoryCore(tmp_path) as memory:
        ids = memory.append(source="codex", thread_id="one",
                            messages=[{"role": "user", "content": "test"}] * 3)
        cache = PassageCache(memory.db_path)
        config._service_passages = cache
        with closing(VectorStore(memory.db_path, config=config)) as store:
            store.register_profile(model, "local-qwen", 1024, task="chunk")

            def put(row, vector):
                store.record_chunk_embedding(
                    f"{row}:0", model, vector, store_id=row, chunk_index=0,
                    char_start=0, char_end=4, token_estimate=1, identity=identity,
                )

            put(ids[0], query)
            put(ids[1], query)
            expected = store.knn_chunks(query, full_scan=True)
            cache.refresh()
            profile = store._current_chunk_profile()
            assert cache.search(profile, query, 2) == expected
            assert store.knn_chunks(query, full_scan=True, source="hermes") == []
            put(ids[2], query)
            assert cache.search(store._current_chunk_profile(), query, 3) is None
            cache.refresh()
            assert cache.snapshot.count == 3
            assert store.knn_chunks(query, full_scan=True)[0][0] == f"{ids[2]}:0"
            put(ids[2], other)
            assert cache.search(store._current_chunk_profile(), query, 3) is None
            cache.refresh()
            assert store.knn_chunks(query, full_scan=True)[0][0] == f"{ids[1]}:0"
            assert store.knn_chunks(query, full_scan=True, scan_max_rows=1).coverage == "bounded"
