"""Per-user Mnemonikon service. Run with python -m mnemonikon.service serve."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, closing, contextmanager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import plistlib
import signal
import socket
import stat
import sys
import threading

from .archive_items import ArchiveItems, ItemError
from .archive_stats import Inventory
from .service_search import DesktopSearch
from .config import LCMConfig
from .core import MemoryCore
from .local_client import (
    MAX_BYTES, VERSION, LocalClient, ServiceError, encode, private_directory, socket_path,
)


RESEARCH_MODEL = "Qwen/Qwen3-Embedding-0.6B@97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3:research-v1"
RESEARCH_INSTRUCTION = (
    "Instruct: Given a research question, retrieve relevant passages from the "
    "source documents that answer it.\nQuery:"
)


@contextmanager
def _listener(home, profile):
    path = socket_path(home, profile)
    directory = home / "profiles" / profile
    for folder in (home, path.parent, directory.parent, directory):
        private_directory(folder, create=True)
    # Keep the lock inode across restarts. A second process must never unlink
    # a running server's socket, even during startup or shutdown.
    fd = os.open(directory / "service.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServiceError("profile_in_use") from None
        if os.path.lexists(path):
            previous = path.lstat()
            if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.getuid():
                raise ServiceError("unexpected_socket_path")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                    raise ServiceError("socket_in_use")
            path.unlink()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
            original = path.lstat()
            try:
                path.chmod(0o600)
                yield directory, sock
            finally:
                try:
                    if os.path.samestat(original, path.lstat()):
                        path.unlink()
                except FileNotFoundError:
                    pass
    finally:
        os.close(fd)


def _settings(qwen_home=None):
    config = LCMConfig(sensitive_patterns_enabled=True)
    if qwen_home:
        from .embedding_provider import LocalQwenProvider

        config.local_qwen_home = str(Path(qwen_home).expanduser().absolute())
        config.embeddings_enabled = config.embedding_auto_index = True
        config.embedding_provider = LocalQwenProvider.provider_id
        config.embedding_model = LocalQwenProvider.model_name
        provider = LocalQwenProvider(config.embedding_model, 1, home=config.local_qwen_home)
        if not os.access(provider.python, os.X_OK) or not provider.model_dir.is_dir():
            raise ServiceError("missing_local_qwen")
    return config


def _prepare_index(core, config):
    from .embedding_follow import enroll
    from .embedding_provider import resolve_provider
    from .vector_store import VectorStore

    dim = resolve_provider(config).dim

    with closing(VectorStore(core.db_path, config=config)) as store:
        store.ensure_chunk_schema()
        profiles = {"summary": store._current_profile(), "chunk": store._current_chunk_profile()}
        for active in profiles.values():
            if active and (active["provider"], active["model_name"], active["dim"]) != (
                config.embedding_provider, config.embedding_model, dim,
            ):
                raise ServiceError("incompatible_embedding_profile")
        if config.embedding_provider == "local-qwen":
            from .service_keywords import prepare_index

            with store.connection:
                prepare_index(store.connection)
        for task, active in profiles.items():
            if active is None:
                store.register_profile(config.embedding_model, config.embedding_provider,
                                       dim, task=task)
    # Opting in on a service profile should include its earlier full-text records.
    enroll(core.db_path, include_history=True)


class ProfileService:
    def __init__(self, core: MemoryCore, profile: str, config: LCMConfig, *, ledger_history=False):
        self.items = ArchiveItems(core, ledger_history=ledger_history)
        self.desktop = DesktopSearch(self.items)
        self.profile = profile
        self.config = config
        self.retention = {}
        self.sync_status = {}
        self.serial = asyncio.Lock()
        self.pending = set()
        self.wake = asyncio.Event()
        self.stop = threading.Event()
        self.fts_check = "pending"
        self.inventory = Inventory(core.db_path, ledger_history, self.stop)
        if config.embedding_auto_index:
            from .service_vectors import PassageCache

            _prepare_index(core, config)
            self.passages = PassageCache(core.db_path, history=ledger_history)
            core._config._service_passages = self.passages
            core._config.recall_query_timeout_s = 1.1
            self.wake.set()

    def status(self):
        db = self.items.store.connection
        messages, indexed = db.execute("""
            SELECT (SELECT COUNT(*) FROM messages), (SELECT COUNT(*) FROM messages_fts_docsize)
        """).fetchone()
        result = {"profile": self.profile, "archive_id": self.items.archive_id,
                  "messages": messages, "fts_rows": indexed, "supports_statistics": True,
                  "embeddings": self.config.embedding_provider or "disabled"}
        runtime = getattr(self.config, "_local_embedding_runtime", None)
        if runtime is not None:
            result["embedding_backend"] = runtime.backend
        if self.items.unified:
            result["unified"] = True
            result["fts_check"] = self.fts_check
        if self.retention:
            result["deletion_sync"] = {name: self.sync_status.get(name, "starting") for name in self.retention}
        if self.config.embedding_auto_index:
            from .embedding_follow import follow_cursor

            identity = db.execute("""
                SELECT identity_hash FROM lcm_embedding_profile
                WHERE task='chunk' AND active=1 AND archived_at IS NULL
                ORDER BY registered_at DESC, identity_hash DESC LIMIT 1
            """).fetchone()[0]
            cursor = follow_cursor(db, "chunk", identity)
            pending, chunks, covered = db.execute("""
                SELECT (SELECT COUNT(*) FROM messages WHERE store_id > ?),
                       COUNT(*), COUNT(DISTINCT store_id) FROM lcm_chunk_meta
                WHERE identity_hash=? AND archived=0
            """, (cursor, identity)).fetchone()
            result.update(pending_messages=pending, indexed_chunks=chunks,
                          messages_with_chunks=covered)
        return result

    async def sync_deletions(self):
        from .retention import reconcile

        while not self.stop.is_set():
            for source, home in self.retention.items():
                try:
                    removed = await asyncio.to_thread(
                        reconcile, self.items.core.profile_dir, source, home,
                        history=self.items.ledger_history,
                    )
                    self.sync_status[source] = "ok"
                    if removed:
                        print(f"{source}: retired {removed} archived rows", flush=True)
                        self.wake.set()
                except Exception as exc:
                    self.sync_status[source] = "deferred"
                    print(f"{source}: deletion sync deferred ({type(exc).__name__})", file=sys.stderr)
            for _ in range(15):
                if self.stop.is_set():
                    return
                await asyncio.sleep(1)

    async def index(self):
        from .embedding_follow import follow_once

        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            if self.stop.is_set():
                break
            try:
                more = await asyncio.to_thread(
                    follow_once, self.items.core.db_path, self.config, self.stop,
                )
            except Exception:
                print("Index update deferred", file=sys.stderr)
                continue
            if more:
                self.wake.set()
            else:
                try:
                    await asyncio.to_thread(self.passages.refresh)
                except Exception:
                    print("Passage cache update deferred", file=sys.stderr)

    def research_embeddings(self, *, kind, texts):
        """One bounded batch on the resident worker. No archive reads or writes."""
        runtime = getattr(self.config, "_local_embedding_runtime", None)
        if self.config.embedding_provider != "local-qwen" or runtime is None:
            raise ItemError("model_unavailable")
        if (kind not in ("query", "passage") or not isinstance(texts, list)
                or not 1 <= len(texts) <= (1 if kind == "query" else 4)
                or any(not isinstance(t, str) or not t.strip() or (kind == "query" and "\x00" in t) for t in texts)
                or sum(map(len, texts)) > (1000 if kind == "query" else 8192)):
            raise ItemError("invalid_request")
        # Use the document path for both roles to avoid the chat query prefix.
        if kind == "query":
            texts = [RESEARCH_INSTRUCTION + texts[0]]
        result = runtime.request({"kind": "document", "texts": texts, "pool_only": True}, 30)
        vectors = [row["mean"] for row in result]
        if (len(vectors) != len(texts) or any(
                len(v) != 1024 or not math.isclose(sum(x*x for x in v), 1.0, abs_tol=.001)
                for v in vectors)):
            raise ItemError("invalid_embedding")
        return {"model": RESEARCH_MODEL, "vectors": vectors}

    def dispatch(self, data):
        request = json.loads(data.decode("utf-8"))
        if not isinstance(request, dict) or set(request) != {"version", "method", "params"}:
            raise ItemError("invalid_request")
        if type(request["version"]) is not int or request["version"] != VERSION:
            raise ItemError("version_mismatch")
        scoped = isinstance(request["params"], dict) and "prompt_scope" in request["params"]
        recall = (self.desktop.recall if scoped or self.config.embedding_provider == "local-qwen"
                  else self.items.recall)
        handler = {"status": self.status, "ingest": self.items.ingest, "statistics": self.inventory.poll,
                   "research_embeddings": self.research_embeddings,
                   "browse": self.desktop.search, "neighbors": self.desktop.neighbors,
                   "recall": recall, "fetch": self.items.fetch}.get(request["method"])
        if handler is None or not isinstance(request["params"], dict):
            raise ItemError("invalid_request")
        result = handler(**request["params"])
        if (request["method"] == "ingest" and request["params"]["source"] == "codex"
                and "codex" in self.retention and result["inserted"]):
            from .retention import observe_ingest
            try:
                with self.items.store.write_transaction() as db:
                    observe_ingest(db, self.retention["codex"], request["params"]["thread_id"])
            except Exception:
                self.sync_status["codex"] = "deferred"
        return result

    async def handle(self, reader, writer):
        try:
            data = await asyncio.wait_for(reader.readline(), timeout=5)
            if not data.endswith(b"\n") or len(data) > MAX_BYTES:
                raise ItemError("invalid_request")
            async with self.serial:
                result = await asyncio.to_thread(self.dispatch, data)
            if self.config.embedding_auto_index and result.get("inserted"):
                self.wake.set()
            response = encode({"version": VERSION, "result": result})
        except ItemError as exc:
            response = encode({"version": VERSION, "error": str(exc)})
        except (ValueError, TypeError, RecursionError, OverflowError, asyncio.TimeoutError):
            response = encode({"version": VERSION, "error": "invalid_request"})
        except Exception:
            # Neither errors nor logs should repeat user text or local file paths.
            response = encode({"version": VERSION, "error": "archive_error"})
        try:
            writer.write(response)
            await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    def accept(self, reader, writer):
        if self.stop.is_set() or len(self.pending) >= 32:
            writer.close()
            return
        task = asyncio.create_task(self.handle(reader, writer))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def maintain_worker(self, runtime, shutdown, *, interval=10):
        """Recover even with an empty indexing queue and no incoming queries."""
        from .embedding_provider import EmbeddingProviderError

        delay = interval
        while not shutdown.is_set():
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass
            if runtime.backend != "offline":
                delay = interval
                continue
            try:
                # The worker lock serializes this with real requests. None
                # only completes startup, never sends text or moves a cursor.
                await asyncio.to_thread(runtime.request, None, 30)
            except EmbeddingProviderError:
                delay = min(delay * 2, 300)
            else:
                delay = interval

    async def check_shared_index(self, shutdown):
        from .service_integrity import check_snapshot

        while not shutdown.is_set():
            result = await asyncio.to_thread(check_snapshot, self.items.core.db_path,
                                             self.items.archive_id, self.stop)
            if result != self.fts_check and result in ("failed", "deferred"):
                print(f"Shared FTS integrity check: {result}", file=sys.stderr, flush=True)
            self.fts_check = result
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=900 if result == "deferred" else 3600)
            except asyncio.TimeoutError:
                pass

    async def run(self, sock, shutdown):
        server = await asyncio.start_unix_server(self.accept, sock=sock, limit=MAX_BYTES)
        sync = asyncio.create_task(self.sync_deletions()) if self.retention else None
        worker = asyncio.create_task(self.index()) if self.config.embedding_auto_index else None
        runtime = getattr(self.config, "_local_embedding_runtime", None)
        recovery = asyncio.create_task(self.maintain_worker(runtime, shutdown)) if runtime else None
        check = asyncio.create_task(self.check_shared_index(shutdown)) if self.items.unified else None
        try:
            await shutdown.wait()
        finally:
            self.stop.set()
            self.wake.set()
            server.close()
            if self.pending:
                await asyncio.gather(*self.pending)
            await server.wait_closed()
            await asyncio.to_thread(self.inventory.close)
            if sync:
                await sync
            if worker:
                await worker
            if recovery:
                await recovery
            if check:
                await check


async def serve(home, profile, *, qwen_home=None, ledger_history=False, retention=None):
    loop = asyncio.get_running_loop()
    shutdown = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)
    try:
        config = _settings(qwen_home)
        with _listener(home, profile) as (directory, sock):
            from .unified import check_profile
            check_profile(directory)
            shared = (directory / "archive-id").exists()
            with MemoryCore(directory, config=config, _service_snapshot_checks=shared) as core, ExitStack() as cleanup:
                if qwen_home:
                    from .local_embedding_runtime import LocalEmbeddingRuntime
                    from .embedding_provider import EmbeddingProviderError

                    runtime = cleanup.enter_context(closing(LocalEmbeddingRuntime(config)))
                    try:
                        await asyncio.to_thread(runtime.request, None, 60)
                    except EmbeddingProviderError:
                        raise ServiceError("local_qwen_start_failed") from None
                    # MemoryCore owns a profile-specific copy of the settings.
                    core._config._local_embedding_runtime = config._local_embedding_runtime = runtime
                    # The larger MLX worker can page back in after a cache refresh.
                    core._config.embedding_query_timeout_s = 3.0
                service = ProfileService(core, profile, config, ledger_history=ledger_history)
                service.retention = retention or {}
                await service.run(sock, shutdown)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def launch_agent(home, profile, *, qwen_home=None, ledger_history=False, retention=None):
    """Render a user LaunchAgent for this checkout, without installing it."""
    package = Path(__file__).resolve().parent
    if package.name != "mnemonikon":
        raise ServiceError("checkout_must_be_named_mnemonikon")
    args = [sys.executable, "-B", "-m", "mnemonikon.service", "serve",
            "--home", str(home), "--profile", profile]
    for source, path in (retention or {}).items():
        args += [f"--sync-{source}-deletions", str(path)]
    if ledger_history:
        args.append("--ledger-history")
    if qwen_home:
        args += ["--qwen-home", str(Path(qwen_home).expanduser().absolute())]
    return plistlib.dumps({
        "Label": f"local.mnemonikon.{profile}", "ProgramArguments": args,
        "WorkingDirectory": str(package.parent), "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 15,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "status", "launch-agent"])
    parser.add_argument("--home", default="~/.mnemonikon")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--ledger-history", action="store_true",
                        help="identify native rows in a migrated Ledger archive as Hermes history")
    models = parser.add_mutually_exclusive_group()
    models.add_argument("--qwen-home", help="use an existing local Qwen3 embedding installation")
    for source in ("hermes", "codex"):
        parser.add_argument(f"--sync-{source}-deletions", type=Path, metavar="HOST_HOME")
    args = parser.parse_args()
    retention = {source: path.expanduser().absolute() for source in ("hermes", "codex")
                 if (path := getattr(args, f"sync_{source}_deletions"))}
    home = Path(args.home).expanduser().absolute()
    try:
        socket_path(home, args.profile)
        if args.command == "status":
            print(json.dumps(LocalClient(home, args.profile).request("status")))
        elif args.command == "launch-agent":
            sys.stdout.buffer.write(launch_agent(home, args.profile, qwen_home=args.qwen_home, ledger_history=args.ledger_history, retention=retention))
        else:
            os.umask(0o077)
            asyncio.run(serve(home, args.profile, qwen_home=args.qwen_home, ledger_history=args.ledger_history, retention=retention))
    except ServiceError as exc:
        parser.exit(1, f"Mnemonikon: {exc}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Mnemonikon: {type(exc).__name__} ({exc})\n")


if __name__ == "__main__":
    main()
