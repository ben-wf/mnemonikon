"""Known-answer retrieval cases. No user chats, remote models or network."""
from contextlib import closing
import math

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.embedding_provider import LocalE5Provider
from hermes_lcm.service_search import DesktopSearch
from hermes_lcm.service_vectors import PassageCache
from hermes_lcm.vector_store import EmbeddingIdentity, VectorStore


def add(items, n, content, source="hermes", role="user", project=None, thread="island"):
    return items.ingest(source=source, role=role, content=content, item_id=str(n), thread_id=thread,
                        turn_id=str(n), project=project, timestamp=1_700_000_000 + n)["ref"]


def test_filters_before_cutoff_and_stable_pages(tmp_path):
    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        search = DesktopSearch(items)
        ref = add(items, 0, "Kekse am Leuchtturm")
        for i in range(1, 45):
            add(items, i, f"Kekse am Hafen {i}", "codex", "assistant", "/tmp/Hafen")
        assert search.search(query="Kekse", source="hermes")["hits"][0]["ref"] == ref
        assert search.search(query="Kekse", role="user")["hits"][0]["ref"] == ref
        assert len(search.search(query="Kekse", project="haf", since=1700000003,
                                 until=1700000005)["hits"]) == 2
        assert not search.search(query="Kekse", project="berg")["hits"]
        assert not search.search(query="Unfugschiff0927")["hits"]
        assert not search.search(query='"Leuchtturm am"')["hits"]
        page = search.search(query="Kekse")
        assert len(page["hits"]) == 20
        seen = list(page["hits"])
        add(items, 45, "Kekse neu")
        with pytest.raises(ItemError, match="expired_search"):
            search.search(query="Kekse", cursor=page["cursor"], source="codex")
        while page["cursor"]:
            page = search.search(query="Kekse", cursor=page["cursor"])
            seen.extend(page["hits"])
        assert len(set(h["ref"] for h in seen)) == len(seen) == 45
        assert seen[-1]["ref"] == ref
        for kwargs in (dict(mode="all"), dict(source="other"), dict(role="tool"),
                       dict(since=True), dict(since=10, until=10)):
            with pytest.raises(ItemError):
                search.search(query="Kekse", **kwargs)


def test_same_thread_only_and_groupable_copies(tmp_path):
    with MemoryCore(tmp_path) as memory:
        items = ArchiveItems(memory)
        search = DesktopSearch(items)
        before = add(items, 1, "Ein bestimmtes Segelboot")
        add(items, 2, "Ein anderer Chat", thread="other")
        add(items, 3, "Zweiter Absender", "codex")
        add(items, 4, "Anderes Projekt", project="private")
        add(items, 5, "[IMPORTANT: Background process abc]")
        ref = add(items, 6, "Ein bestimmtes Segelboot")
        after = add(items, 7, "Ziel erreicht", role="assistant")
        neighbors = search.neighbors(ref=ref)
        assert neighbors["previous"]["ref"] == before and neighbors["next"]["ref"] == after
        assert "previous" not in search.neighbors(ref=before)
        assert "next" not in search.neighbors(ref=after)
        with pytest.raises(ItemError, match="stale_reference"):
            search.neighbors(ref=ref[:-1] + "z")
        a, b = search.search(query="Segelboot")["hits"]
        assert a["fingerprint"] == b["fingerprint"] and a["ref"] != b["ref"]


@pytest.mark.parametrize("cached", [False, True])
def test_semantic_scope_before_rank_and_quality(tmp_path, monkeypatch, cached):
    pytest.importorskip("numpy")
    model = "intfloat/multilingual-e5-small"
    config = LCMConfig(embeddings_enabled=True, embedding_provider="local-e5",
                       embedding_model=model, local_e5_home=str(tmp_path / "model-root"))
    identity = EmbeddingIdentity.canonical("local-e5", model, "", 384, "float32", "little", "chunk")
    query = "Wann legt das Schiff ab?"
    monkeypatch.setattr(LocalE5Provider, "_request", lambda *a, **k: [{"mean": [1.] + [0.] * 383}])
    with MemoryCore(tmp_path, config=config) as memory:
        items = ArchiveItems(memory)
        search = DesktopSearch(items)
        with closing(VectorStore(memory.db_path)) as store:
            store.register_profile(model, "local-e5", 384, task="chunk")
            for n in range(36):
                text = "Die Fähre startet um acht." if n == 0 else f"Fremde Passage {n}"
                ref = add(items, n, text, source="hermes" if n < 2 else "codex")
                key = int(ref.split(":")[2])
                if not n:
                    expected = ref
                score = [.90, .60][n] if n < 2 else .98
                store.record_chunk_embedding(
                    f"{key}:0", model, [score, math.sqrt(1-score**2)] + [0.] * 382,
                    store_id=key, chunk_index=0, char_start=0, char_end=len(text),
                    token_estimate=5, identity=identity)
        if cached:
            cache = PassageCache(memory.db_path)
            cache.refresh()
            assert cache.snapshot is not None
            memory._config._service_passages = cache
        page = search.search(query=query, mode="semantic", source="hermes")
        assert not page["degraded"]
        assert [h["ref"] for h in page["hits"]] == [expected]
        assert not search.search(query=query, mode="text")["hits"]
        direct = add(items, 80, query)
        auto = search.search(query=query, source="hermes")["hits"]
        assert auto[0]["ref"] == direct
        assert expected in [h["ref"] for h in auto[:5]]
        assert not search.search(query="Keks012345", source="hermes")["hits"]


def test_local_e5_known_answers(tmp_path, monkeypatch):
    """Optional offline evaluation with real vectors for fixed, fictional questions."""
    import os

    home = os.environ.get("MNEMONIKON_TEST_E5_HOME")
    if not home:
        pytest.skip("set MNEMONIKON_TEST_E5_HOME to a local E5 installation")
    cases = [
        ("Die Fähre nach Föhr startet um acht Uhr.", "Wann fährt das Schiff zur Insel Föhr ab?"),
        ("Im Garten wachsen gelbe Tomaten.", "Welches Gemüse bauen wir hinter dem Haus an?"),
        ("Der Ersatzschlüssel liegt unter der Fußmatte.", "Wo finde ich den zweiten Hausschlüssel?"),
        ("Für den Kuchen brauchen wir drei Eier.", "Wie viele Eier gehören in den Kuchenteig?"),
        ("Die neue Brille kostet 180 Euro.", "Wie teuer war die Sehhilfe?"),
        ("Zum Zahnarzt gehe ich am Dienstag.", "An welchem Wochentag ist meine Zahnkontrolle?"),
        ("Die Fotos vom Urlaub sind auf der externen Festplatte.", "Wo sind meine Reisebilder gespeichert?"),
        ("Morgen spielen wir Schach im Verein.", "Welches Brettspiel ist für morgen geplant?"),
    ]
    model = "intfloat/multilingual-e5-small"
    provider = LocalE5Provider(model, 60, home=home)
    vectors = provider._request([text for text, _ in cases], "document", 60)
    queries = provider._request([q for _, q in cases], "query", 60)
    by_query = {q: v for (_, q), v in zip(cases, queries, strict=True)}
    monkeypatch.setattr(LocalE5Provider, "_request", lambda self, texts, *a, **k: [by_query[texts[0]]])
    config = LCMConfig(embeddings_enabled=True, embedding_provider="local-e5",
                       embedding_model=model, local_e5_home=home)
    identity = EmbeddingIdentity.canonical("local-e5", model, "", 384, "float32", "little", "chunk")
    with MemoryCore(tmp_path, config=config) as memory:
        items = ArchiveItems(memory)
        search = DesktopSearch(items)
        refs = []
        with closing(VectorStore(memory.db_path)) as store:
            store.register_profile(model, "local-e5", 384, task="chunk")
            for n, ((text, _), v) in enumerate(zip(cases, vectors, strict=True)):
                refs.append(add(items, n, text))
                key = int(refs[-1].split(":")[2])
                store.record_chunk_embedding(
                    f"{key}:0", model, v["mean"], store_id=key, chunk_index=0,
                    char_start=0, char_end=len(text), token_estimate=5, identity=identity)
        ranks = []
        for (_, question), ref in zip(cases, refs):
            result = search.search(query=question, mode="semantic")
            assert not result["degraded"]
            found = [h["ref"] for h in result["hits"]]
            ranks.append(found.index(ref)+1 if ref in found else None)
        print("E5 ranks:", ranks)
        assert ranks.count(1) >= 6
        assert sum(rank is not None and rank <= 5 for rank in ranks) >= 7
