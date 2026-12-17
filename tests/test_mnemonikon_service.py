"""Integration tests use a fresh service process, private profiles and invented text."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import plistlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.core import MemoryCore
from hermes_lcm.embedding_provider import LocalQwenProvider
from hermes_lcm.local_client import LocalClient, ServiceError
from hermes_lcm.service import ProfileService, _settings

ROOT = Path(__file__).resolve().parents[1]
ITEM = dict(source="codex", thread_id="one", turn_id="turn-1", item_id="user-1",
            role="user", content="Der Morgenstern ist blau.", timestamp="2025-01-02T03:04:05Z")

# CI can check out into an arbitrary directory. Load the real package without
# site packages, PYTHONPATH, host modules or the pytest process's plugin stub.
BOOT = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('mnemonikon', Path.cwd() / '__init__.py')
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from mnemonikon.service import main
main()
"""


@pytest.fixture
def home():
    # Keep sockaddr_un within the macOS length even under a long pytest root.
    with tempfile.TemporaryDirectory(prefix="mn-", dir="/tmp") as directory:
        yield Path(directory)


def command(home, profile="default", action="serve"):
    return [sys.executable, "-ISB", "-c", BOOT, action, "--home", str(home), "--profile", profile]


@contextmanager
def running(home, profile="default"):
    process = subprocess.Popen(command(home, profile), cwd=ROOT, env={"HOME": str(home)},
                               stderr=subprocess.PIPE, text=True)
    client = LocalClient(home, profile)
    try:
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if process.poll() is not None:
                pytest.fail(process.stderr.read())
            try:
                client.request("status")
                break
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(.025)
        else:
            pytest.fail("No response from service")
        yield process, client
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                assert process.wait(15) == 0, process.stderr.read()
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            assert not client.path.exists()
        process.stderr.close()


def test_concurrent_retries_and_restart(home):
    with running(home) as (_, client):
        assert client.path.stat().st_mode & 0o777 == 0o600
        assert client.path.parent.stat().st_mode & 0o777 == 0o700
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda _: client.request("ingest", **ITEM), range(16)))
        assert sum(r["inserted"] for r in receipts) == 1
        ref, = {r["ref"] for r in receipts}
        assert client.request("status")["messages"] == 1
        with pytest.raises(ServiceError, match="item_conflict"):
            client.request("ingest", **dict(ITEM, content="Ein anderer Text"))
        second = client.request("ingest", **dict(ITEM, source="hermes", content="Abendstern"))
        assert second["ref"] != ref
        assert client.request("recall", query="Abendstern")["hits"][0]["origin"]["source"] == "hermes"
    with running(home) as (_, client):
        assert client.request("ingest", **ITEM) == {"ref": ref, "inserted": False}
        hit, = client.request("recall", query="Morgenstern")["hits"]
        assert hit["ref"] == ref and hit["content"] == ITEM["content"]
        assert hit["origin"]["item_id"] == ITEM["item_id"]
        assert hit["origin"]["observed_at"] == 1735787045
        assert client.request("fetch", ref=ref, offset=4, limit=11)["content"] == "Morgenstern"
        assert client.request("status")["messages"] == 2


def test_profile_isolation_lock_and_unclean_restart(home):
    with running(home) as (process, client), running(home, "other") as (_, other):
        ref = client.request("ingest", **ITEM)["ref"]
        other.request("ingest", **dict(ITEM, content="Getrennt"))
        assert other.request("recall", query="Morgenstern")["hits"] == []
        with pytest.raises(ServiceError, match="stale_reference"):
            other.request("fetch", ref=ref)
        result = subprocess.run(command(home), cwd=ROOT, env={"HOME": str(home)},
                                capture_output=True, timeout=10)
        assert result.returncode and b"profile_in_use" in result.stderr
        assert client.request("status")["messages"] == 1
        process.kill()
        process.wait(10)
    with running(home) as (_, client):
        assert client.request("fetch", ref=ref)["content"] == ITEM["content"]
        assert not client.request("ingest", **ITEM)["inserted"]


def test_unsafe_paths_refused(home):
    with pytest.raises(ValueError):
        LocalClient(home, "../outside")
    run = home / "run"
    run.mkdir(mode=0o700)
    path = run / "default.sock"
    path.write_text("untouched")
    result = subprocess.run(command(home), cwd=ROOT, env={"HOME": str(home)}, capture_output=True, timeout=10)
    assert result.returncode and b"unexpected_socket_path" in result.stderr
    assert path.read_text() == "untouched"
    run.chmod(0o755)
    with pytest.raises(PermissionError):
        LocalClient(home).request("status")


def test_rejects_bad_frames_and_unsupported_content(home):
    with running(home) as (_, client):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(4)
            sock.connect(str(client.path))
            sock.sendall(b"bad invalid input\n")
            response = sock.recv(256)
            assert b"invalid_request" in response and b"bad invalid input" not in response
        for changes in ({"role": "tool"}, {"source": "a:b"}, {"item_id": ""},
                        {"timestamp": "invalid"}, {"content": " "}, {"profile": "other"}):
            with pytest.raises(ServiceError, match="invalid_request"):
                client.request("ingest", **dict(ITEM, **changes))
        assert client.request("status")["messages"] == 0


def test_atomic_receipt_rollback_and_stale_reference(tmp_path):
    with MemoryCore(tmp_path) as core:
        items = ArchiveItems(core)
        with items.store.write_transaction() as db:
            db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON mnemonikon_items
                          BEGIN SELECT RAISE(ABORT, 'rejected'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            items.ingest(**ITEM)
        assert not core.recall("Morgenstern")["hits"]
        with items.store.write_transaction() as db:
            db.execute("DROP TRIGGER reject_receipt")
        ref = items.ingest(**ITEM)["ref"]
        with items.store.write_transaction() as db:
            db.execute("UPDATE messages SET content='Rewritten'")
        with pytest.raises(ItemError, match="stale_reference"):
            items.fetch(ref=ref)
        with pytest.raises(ItemError, match="stale_reference"):
            items.ingest(**ITEM)


def test_opt_in_qwen_includes_earlier_service_messages(tmp_path, monkeypatch):
    with MemoryCore(tmp_path) as archive:
        ArchiveItems(archive).ingest(**ITEM)
    worker = tmp_path / "tools/qwen/venv/bin/python"
    worker.parent.mkdir(parents=True)
    worker.symlink_to(sys.executable)
    (tmp_path / "tools/qwen/model").mkdir(parents=True)
    config = _settings(tmp_path)
    calls = []

    def synthetic(self, texts, kind, timeout, **kwargs):
        calls.append(kind)
        vector = [1.] + [0.] * 1023
        return [{"mean": vector, "spans": [(0, len(text), vector)]} for text in texts]

    monkeypatch.setattr(LocalQwenProvider, "_request", synthetic)
    with MemoryCore(tmp_path, config=config) as archive:
        service = ProfileService(archive, "default", config)
        assert service.status()["pending_messages"] == 1
        async def run_indexer():
            worker_task = asyncio.create_task(service.index())
            try:
                while service.status()["pending_messages"]:
                    await asyncio.sleep(.01)
            finally:
                service.stop.set()
                service.wake.set()
                await worker_task

        asyncio.run(asyncio.wait_for(run_indexer(), timeout=10))
        status = service.status()
        assert status["pending_messages"] == 0
        assert status["indexed_chunks"] == status["messages_with_chunks"] == status["fts_rows"] == 1
        hit, = service.items.recall(query="Venus")["hits"]
        assert "chunk" in hit["arms"] and hit["content"] == ITEM["content"]
        assert calls == ["document", "query"]


def test_launch_agent_only_renders(home):
    # Use a package directory with the final checkout name, also on CI.
    if ROOT.name != "mnemonikon":
        pytest.skip("LaunchAgent requires the installed package name")
    result = subprocess.run(command(home, action="launch-agent"), cwd=ROOT, env={"HOME": str(home)},
                            capture_output=True, check=True, timeout=10)
    entry = plistlib.loads(result.stdout)
    assert entry["Label"] == "local.mnemonikon.default"
    assert entry["ProgramArguments"][-5:] == ["serve", "--home", str(home), "--profile", "default"]
    assert not list(home.iterdir())


def test_two_sources_concurrently_ingest_and_fetch_verified_results(home):
    with running(home) as (_, client):
        def publish(index):
            params = dict(ITEM, source=("codex", "hermes")[index % 2],
                          thread_id=f"thread-{index}", content=f"Farbprobe Nummer {index}")
            return client.request("ingest", **params)["ref"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            refs = set(pool.map(publish, range(12)))
        assert len(refs) == 12
        hits = client.request("recall", query="Farbprobe", limit=12)["hits"]
        assert {hit["ref"] for hit in hits} == refs
        for hit in hits:
            original = client.request("fetch", ref=hit["ref"], offset=hit["offset"],
                                      limit=len(hit["content"]))
            assert original["content"] == hit["content"]
            assert original["origin"] == hit["origin"]
        assert client.request("status")["fts_rows"] == 12


def test_protected_text_is_used_for_receipts_and_retrieval(home):
    with running(home) as (_, client):
        text = "Musterwert api_key=syntheticexample12345"
        receipt = client.request("ingest", **dict(ITEM, content=text))
        assert not client.request("ingest", **dict(ITEM, content=text))["inserted"]
        content = client.request("fetch", ref=receipt["ref"])["content"]
        assert "syntheticexample12345" not in content
        assert "LCM sensitive redaction" in content
        assert not client.request("recall", query="syntheticexample12345")["hits"]


def test_existing_profile_before_project_tracking(home):
    with running(home) as (_, client):
        ref = client.request("ingest", **ITEM)["ref"]
    # Reconstruct the original receipts schema without requiring SQLite DROP COLUMN.
    with sqlite3.connect(home / "profiles" / "default" / "lcm.db") as db:
        db.execute("ALTER TABLE mnemonikon_items RENAME TO new_items")
        db.execute("""
            CREATE TABLE mnemonikon_items (
                source TEXT NOT NULL, thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                item_id TEXT NOT NULL, store_id INTEGER NOT NULL UNIQUE,
                input_hash TEXT NOT NULL, row_hash TEXT NOT NULL,
                PRIMARY KEY (source,thread_id,turn_id,item_id)
            ) WITHOUT ROWID
        """)
        db.execute("""
            INSERT INTO mnemonikon_items SELECT source,thread_id,turn_id,item_id,
                store_id,input_hash,row_hash FROM new_items
        """)
        db.execute("DROP TABLE new_items")
    db.close()
    with running(home) as (_, client):
        assert client.request("ingest", **ITEM) == {"ref": ref, "inserted": False}
        assert "project" not in client.request("fetch", ref=ref)["origin"]
        with pytest.raises(ServiceError, match="item_conflict"):
            client.request("ingest", **ITEM, project="/tmp/other")
        new = client.request("ingest", **dict(ITEM, item_id="new"), project="/tmp/demo")
        assert client.request("fetch", ref=new["ref"])["origin"]["project"] == "/tmp/demo"


def test_full_hermes_queue_recovers_after_service_start_without_new_prompt(home, tmp_path):
    from hermes_lcm.desktop_follow import start
    from hermes_lcm.hermes_bridge import HermesBridge
    from hermes_lcm.local_client import pending_db

    with MemoryCore(tmp_path) as memory:
        store = memory._storage.messages
        client = LocalClient(home)
        bridge = HermesBridge(client, set(), store, cli=True, full=True)
        ids = store.append_batch("session", [
            {"role": "user", "content": "Wolkenbruch"},
            {"role": "assistant", "content": "Fiktiver Test"}], source="cli")
        with pytest.raises(OSError):
            bridge.sync("first", [store.get(i) for i in ids], "cli")
        stop = start(bridge, tmp_path, None)
        try:
            with running(home) as (_, live):
                end = time.monotonic() + 12
                while time.monotonic() < end and live.request("status")["messages"] < 2:
                    time.sleep(.1)
                assert live.request("status")["messages"] == 2
                with pending_db(client, bridge.adapter) as q:
                    assert not q.execute("SELECT 1 FROM pending").fetchone()
                assert live.request("recall", query="Wolkenbruch")["hits"][0]["origin"]["turn_id"] == "first"
        finally:
            stop.set()


def test_explicit_statistics_no_content_and_no_index(home):
    with running(home) as (_, client):
        client.request("ingest", **ITEM)
        assert client.request("status")["supports_statistics"]
        assert client.request("statistics") == {"inventory": None}
        until = time.monotonic() + 5
        while time.monotonic() < until:
            stats = client.request("statistics")["inventory"]
            if stats is not None:
                break
            time.sleep(.02)
        assert stats["rows"] == stats["conversations"] == 1
        assert stats["covered"] == stats["indexed_chunks"] == 0
        assert ITEM["content"] not in str(stats)
        assert stats == client.request("statistics")["inventory"]
