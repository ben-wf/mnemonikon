"""One resident, offline embedding subprocess per opted-in service profile."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time

from .embedding_provider import EmbeddingProviderError, LocalQwenProvider


class LocalEmbeddingRuntime:
    """Serialize indexing and interactive inference without holding SQLite locks."""

    def __init__(self, config):
        provider = LocalQwenProvider(config.embedding_model, 1, home=config.local_qwen_home)
        self.command = provider.worker_command(stream=True)
        self.lock = threading.Lock()
        self.process = None
        self.ready = False
        self.closed = False

    @property
    def backend(self):
        process = self.process
        if not self.ready or process is None or process.poll() is not None:
            return "offline"
        return "mlx"

    def _stop(self):
        if self.process is not None:
            self.channel.close()
            try:
                self.process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None

    def close(self):
        with self.lock:
            self.closed = True
            self._stop()

    def _start(self):
        if self.closed:
            raise EmbeddingProviderError("Embedding runtime closed")
        if self.process is not None and self.process.poll() is None:
            return
        self._stop()
        channel, worker = socket.socketpair()
        try:
            with worker:
                self.process = subprocess.Popen(
                    self.command, stdin=worker, stdout=worker, stderr=subprocess.DEVNULL,
                    env={k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG") if k in os.environ},
                )
        except BaseException:
            channel.close()
            raise
        self.channel = channel
        self.ready = False
        self.buffer = bytearray()

    def _read(self, deadline):
        data = self.buffer
        while not data.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.channel.settimeout(remaining)
            block = self.channel.recv(65536)
            if not block or len(data) + len(block) > 64 * 1024 * 1024:
                raise OSError("Invalid local embedding response")
            data.extend(block)
        self.buffer = bytearray()
        return json.loads(data)

    def _exchange(self, job, deadline):
        self._start()
        if not self.ready:
            if self._read(deadline) != {"ready": True}:
                raise OSError("Invalid local embedding handshake")
            self.ready = True
        if job is None:
            return
        data = json.dumps(job, ensure_ascii=False).encode() + b"\n"
        self.channel.settimeout(max(0.001, deadline - time.monotonic()))
        self.channel.sendall(data)
        result = self._read(deadline)
        if not isinstance(result, list) or not 0 < len(result) <= len(job["texts"]):
            raise OSError("Invalid local embedding batch")
        return result

    def request(self, job, timeout):
        deadline = time.monotonic() + timeout
        if not self.lock.acquire(timeout=timeout):
            raise EmbeddingProviderError("Local embedding busy")
        try:
            return self._exchange(job, deadline)
        except (OSError, ValueError) as exc:
            # Never let a late response from a previous request answer another
            # query. A cold start can outlast the first query after a crash.
            if self.ready or not isinstance(exc, TimeoutError):
                self._stop()
            raise EmbeddingProviderError("Local embedding request failed") from None
        finally:
            self.lock.release()
