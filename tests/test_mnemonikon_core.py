"""Contract tests for the standalone API and the Hermes adapter."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_lcm import core
from hermes_lcm.config import LCMConfig
from hermes_lcm.core import MemoryCore
from hermes_lcm.dag import SummaryNode
from hermes_lcm.embedding_provider import LocalQwenProvider, PassageVector
from hermes_lcm.vector_store import EmbeddingIdentity, VectorStore


def test_standalone_without_site_packages_host_or_ambient_profile(tmp_path):
    # The normal pytest process already has a Hermes ABC (or the CI stub).
    # Run an isolated interpreter to detect even optional host lookups.
    script = """
import importlib.util
from pathlib import Path
import sys

class ForbidHost:
    def find_spec(self, name, *args):
        if name.split(".")[0] in {"agent", "hermes_cli", "hermes_constants", "tools"}:
            raise SystemExit("Unexpected host import: " + name)

sys.meta_path.insert(0, ForbidHost())
root, profile = map(Path, sys.argv[1:])
spec = importlib.util.spec_from_file_location("mnemonikon", root / "__init__.py")
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from mnemonikon.core import MemoryCore
from mnemonikon.config import LCMConfig
from mnemonikon.embedding_provider import resolve_provider

settings = LCMConfig(embedding_provider="local-qwen", embedding_model="Qwen/Qwen3-Embedding-0.6B")
with MemoryCore(profile, config=settings) as archive:
    assert archive.db_path == profile / "lcm.db"
    provider = resolve_provider(archive._config)
    assert provider.model_dir == profile / "tools/qwen/model"
    ids = archive.append(source="codex", thread_id="one",
                         messages=[{"role":"user","content":"Aufbruch am Morgenstern"}])
with MemoryCore(profile) as archive:
    hit, = archive.recall("Morgenstern")["hits"]
    assert hit["store_id"] == ids[0] and hit["session_id"] == "codex:one"
    assert archive.message(ids[0])["content"] == hit["content"]
assert "mnemonikon.engine" not in sys.modules
"""
    other = tmp_path / "forbidden"
    subprocess.run(
        [sys.executable, "-ISB", "-c", script, str(Path(__file__).resolve().parents[1]),
         str(tmp_path / "standalone")],
        env={"HOME": str(tmp_path), "HERMES_HOME": str(other),
             "LCM_DATABASE_PATH": str(other / "production.db")},
        check=True, timeout=30,
    )
    assert not other.exists()


def test_hermes_and_standalone_round_trip_with_restarts(tmp_path):
    from hermes_lcm.engine import LCMEngine

    def engine():
        return LCMEngine(config=LCMConfig(), hermes_home=str(tmp_path))

    first = engine()
    child = first.clone_for_agent()
    try:
        assert child._storage is first._storage
        child.on_session_start("same", platform="cli", context_length=200_000)
        child.ingest([{"role": "user", "content": "Erste Wahl war Wolkenanker."}])
        child.shutdown()
        assert first._store.get_session_count("same") == 1
    finally:
        first.shutdown()

    with MemoryCore(tmp_path) as archive:
        original, = archive.recall("Wolkenanker")["hits"]
        assert original["session_id"] == "same"
        ids = archive.append(source="codex", thread_id="same", messages=[
            {"role": "assistant", "content": "Neue Wahl ist Birkenzweig."},
        ])
        assert ids != [original["store_id"]]

    second = engine()
    try:
        second.on_session_start("another", platform="cli", context_length=200_000)
        result = json.loads(second.handle_tool_call(
            "lcm_recall", {"query": "Birkenzweig", "detail": "answer_ready"},
        ))
        hit, = result["hits"]
        assert hit["session_id"] == "codex:same" and hit["store_id"] == ids[0]
        expanded = json.loads(second.handle_tool_call("lcm_expand", {"store_id": ids[0]}))
        assert expanded["content"] == hit["content"]
        assert expanded["source"] == "codex"
    finally:
        second.shutdown()


def test_standalone_recalls_existing_qwen_chunks_and_summary_sources(tmp_path, monkeypatch):
    # Stored vectors are synthetic. Only the query should need embedding on reopen.
    model = "Qwen/Qwen3-Embedding-0.6B"
    config = LCMConfig(embeddings_enabled=True, embedding_provider="local-qwen",
                       embedding_model=model, local_qwen_home=str(tmp_path / "model-root"))
    content = "Zugfahrt am Dienstag"
    with MemoryCore(tmp_path) as archive:
        row, = archive.append(source="codex", thread_id="t", messages=[
            {"role": "user", "content": content},
        ])
        node = archive._storage.dag.add_node(SummaryNode(
            session_id="codex:t", summary="Unterwegs", source_type="messages", source_ids=[row],
        ))
        with closing(VectorStore(archive.db_path)) as vectors:
            for task in ("summary", "chunk"):
                vectors.register_profile(model, "local-qwen", 2, task=task)
            vectors.record_embedding(
                str(node), "summary", model, PassageVector([0, 1], [(0, 9, [1, 0])]),
                identity=vectors.capture_identity(model, provider="local-qwen"),
            )
            vectors.record_chunk_embedding(
                f"{row}:0", model, [1, 0], store_id=row, chunk_index=0,
                char_start=0, char_end=len(content), token_estimate=5,
                identity=EmbeddingIdentity.canonical("local-qwen", model, "", 2, "float32", "little", "chunk"),
            )

    calls = []

    def request(provider, texts, kind, timeout):
        assert provider.model_dir == tmp_path / "model-root/tools/qwen/model"
        calls.append((kind, texts))
        return [{"mean": [1, 0]}]

    monkeypatch.setattr(LocalQwenProvider, "_request", request)
    with MemoryCore(tmp_path, config=config) as archive:
        result = archive.recall("Bahnreise")
        assert calls == [("query", ["Bahnreise"])]
        hit, = result["hits"]
        assert set(hit["arms"]) == {"summary", "chunk"}
        assert hit["store_id"] == row and hit["content"] == content
        assert hit["content_offset"] == 0 and hit["content_returned_chars"] == len(content)


def test_archive_releases_partial_bind_and_handles_close(tmp_path, monkeypatch):
    opened = []

    def fail(*args, **kwargs):
        raise RuntimeError("injected DAG startup failure")

    def capture(*args, **kwargs):
        opened.append(original(*args, **kwargs))
        return opened[-1]

    original = core.MessageStore
    with monkeypatch.context() as patch:
        patch.setattr(core, "MessageStore", capture)
        patch.setattr(core, "SummaryDAG", fail)
        with pytest.raises(RuntimeError, match="startup failure"):
            MemoryCore(tmp_path)
    assert opened[0].connection is None
    with MemoryCore(tmp_path) as archive:
        assert archive.message(1) is None
    archive.close()
    with pytest.raises(RuntimeError, match="closed"):
        archive.recall("query")


def test_concurrent_requests_have_independent_session_bias(tmp_path):
    with MemoryCore(tmp_path) as archive, MemoryCore(tmp_path / "other") as other:
        for thread in ("first", "second"):
            archive.append(source="codex", thread_id=thread, messages=[
                {"role": "user", "content": "Farbprobe"},
            ])

        def search(session):
            hits = archive.recall("Farbprobe", current_session_id=session)["hits"]
            return [h["session_id"] for h in hits if h["from_current_session"]]

        sessions = ["codex:first", "codex:second"] * 4
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(search, sessions)) == [[s] for s in sessions]
        assert other.recall("Farbprobe")["hits"] == []


def test_invalid_source_cannot_alias_another_thread(tmp_path):
    with MemoryCore(tmp_path) as archive:
        for source, thread in [("codex:fork", "123"), (" ", "123"), ("codex", " ")]:
            with pytest.raises(ValueError):
                archive.append(source=source, thread_id=thread, messages=[
                    {"role": "user", "content": "not stored"},
                ])
        assert archive.message(1) is None


def test_standalone_due_fts_checks_finish_before_next_writer(tmp_path, monkeypatch):
    from hermes_lcm import db_bootstrap as bootstrap

    with MemoryCore(tmp_path) as memory:
        store = memory._storage.messages
        with store.write_transaction() as db:
            db.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity_checked_at:%'")
    checked = []
    original = bootstrap.check_external_content_fts_integrity

    def check(conn, spec):
        checked.append(spec.table_name)
        return original(conn, spec)

    monkeypatch.setenv(bootstrap.BACKGROUND_INTEGRITY_ENV, "true")
    monkeypatch.setattr(bootstrap, "check_external_content_fts_integrity", check)
    monkeypatch.setattr(bootstrap, "_dispatch_background_integrity_scan",
                        lambda *a, **k: pytest.fail("unexpected competing writer"))
    with MemoryCore(tmp_path) as memory:
        assert set(checked) == {"messages_fts", "nodes_fts"}
        assert bootstrap._background_integrity_enabled()
        memory.append(source="codex", thread_id="one", messages=[{"role": "user", "content": "ready"}])
    with MemoryCore(tmp_path):
        assert len(checked) == 2


def test_standalone_does_not_rebuild_on_failed_deep_check(tmp_path, monkeypatch):
    import sqlite3
    from hermes_lcm import db_bootstrap as bootstrap

    with MemoryCore(tmp_path) as memory:
        with memory._storage.messages.write_transaction() as db:
            db.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity_checked_at:%'")
    monkeypatch.setenv(bootstrap.BACKGROUND_INTEGRITY_ENV, "true")
    monkeypatch.setattr(bootstrap, "check_external_content_fts_integrity", lambda *a: {"status": "fail"})
    with pytest.raises(sqlite3.DatabaseError, match="integrity check did not pass"):
        MemoryCore(tmp_path)
    assert bootstrap._background_integrity_enabled()
