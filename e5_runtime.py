"""One resident, offline embedding subprocess per opted-in service profile."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time

from .embedding_provider import EmbeddingProviderError, LocalE5Provider, LocalQwenProvider


class E5Runtime:
    """Serialize indexing and interactive inference without holding SQLite locks."""

    def __init__(self, config):
        self.mlx_only = getattr(config, "embedding_provider", None) == "local-qwen"
        provider = (LocalQwenProvider(config.embedding_model, 1, home=config.local_qwen_home)
                    if self.mlx_only else LocalE5Provider(config.embedding_model, 1, home=config.local_e5_home))
        self.command = provider.worker_command(stream=True)
        self.mlx_command = provider.worker_command(stream=True, mlx=True) if provider.use_mlx else None
        self.lock = threading.Lock()
        self.process = None
        self.ready = False
        self.closed = False
        self.last_mlx_timeout = None

    @property
    def backend(self):
        process = self.process
        if not self.ready or process is None or process.poll() is not None:
            return "offline"
        return "mlx" if self.mlx_command else "cpu"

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
            raise EmbeddingProviderError("E5 runtime closed")
        if self.process is not None and self.process.poll() is None:
            return
        self._stop()
        channel, worker = socket.socketpair()
        try:
            with worker:
                self.process = subprocess.Popen(
                    self.mlx_command or self.command, stdin=worker, stdout=worker, stderr=subprocess.DEVNULL,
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
                raise OSError("Invalid E5 response")
            data.extend(block)
        self.buffer = bytearray()
        return json.loads(data)

    def _exchange(self, job, deadline):
        self._start()
        if not self.ready:
            if self._read(deadline) != {"ready": True}:
                raise OSError("Invalid E5 handshake")
            self.ready = True
        if job is None:
            return
        data = json.dumps(job, ensure_ascii=False).encode() + b"\n"
        self.channel.settimeout(max(0.001, deadline - time.monotonic()))
        self.channel.sendall(data)
        result = self._read(deadline)
        if not isinstance(result, list) or not 0 < len(result) <= len(job["texts"]):
            raise OSError("Invalid E5 batch")
        return result

    def request(self, job, timeout):
        deadline = time.monotonic() + timeout
        if not self.lock.acquire(timeout=timeout):
            raise EmbeddingProviderError("Local embedding busy")
        try:
            # A native Metal fault can terminate Python. Retry in a fresh
            # CPU interpreter within the original deadline, once per service.
            if self.mlx_only:
                return self._exchange(job, deadline)
            if self.process is not None and self.process.poll() is not None:
                self.mlx_command = None
            if self.mlx_command:
                try:
                    # Reserve CPU startup time during the service warmup only.
                    gpu_deadline = deadline - min(10, timeout / 2) if job is None else deadline
                    return self._exchange(job, gpu_deadline)
                except (OSError, ValueError) as exc:
                    if isinstance(exc, TimeoutError) and job is not None:
                        if not self.ready:
                            raise
                        # A single short query deadline is not evidence that
                        # Metal is broken. Discard its stream and allow one
                        # clean MLX start. Repeated timeouts switch to CPU.
                        now = time.monotonic()
                        previous = self.last_mlx_timeout
                        self.last_mlx_timeout = now
                        if previous is None or now - previous >= 300:
                            raise
                    self._stop()
                    self.mlx_command = None
                    if time.monotonic() >= deadline:
                        raise
            return self._exchange(job, deadline)
        except (OSError, ValueError) as exc:
            # Never let a late response from a previous request answer another
            # query. A cold start can outlast the first query after a crash.
            if self.ready or not isinstance(exc, TimeoutError):
                self._stop()
            raise EmbeddingProviderError("Local embedding request failed") from None
        finally:
            self.lock.release()
