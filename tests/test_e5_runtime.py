"""Resident E5 transport tests and an opt-in offline Apple Silicon check."""

from concurrent.futures import ThreadPoolExecutor
import sys
from types import SimpleNamespace

import pytest

from hermes_lcm.e5_runtime import E5Runtime
from hermes_lcm.embedding_provider import EmbeddingProviderError


@pytest.fixture
def runtime(tmp_path):
    cfg = SimpleNamespace(embedding_model="intfloat/multilingual-e5-small", local_e5_home=tmp_path)
    runtime = E5Runtime(cfg)
    runtime.command = [sys.executable, "-ISB", "-c", """
import json, os, sys, time
print(json.dumps({"ready":True}),flush=True)
for line in sys.stdin:
    value = json.loads(line)["texts"][0]
    if value == "slow":
        time.sleep(3)
    if value == "bad":
        print("not JSON", flush=True)
    else:
        print(json.dumps([{"pid":os.getpid(), "value":value}]),flush=True)
"""]
    try:
        yield runtime
    finally:
        runtime.close()


def test_reuse_serialization_and_shutdown(runtime):
    runtime.request(None, 5)
    proc = runtime.process

    def request(n):
        return runtime.request({"texts": [str(n)]}, 5)[0]

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(request, range(16)))
    assert results == [{"pid": proc.pid, "value": str(n)} for n in range(16)]
    runtime.close()
    assert proc.poll() is not None
    with pytest.raises(EmbeddingProviderError):
        request(20)


@pytest.mark.parametrize("failure", ["bad", "slow"])
def test_failed_response_cannot_cross_requests(runtime, failure):
    runtime.request(None, 5)
    proc = runtime.process
    with pytest.raises(EmbeddingProviderError, match="request failed"):
        runtime.request({"texts": [failure]}, .1)
    assert proc.poll() is not None
    assert runtime.request({"texts": ["fresh"]}, 5)[0]["value"] == "fresh"


def test_partial_handshake_survives_short_request(runtime):
    runtime.command[-1] = runtime.command[-1].replace(
        'print(json.dumps({"ready":True}),flush=True)',
        '''print('{"ready":', end='',flush=True)
time.sleep(.2)
print('true}',flush=True)''',
    )
    with pytest.raises(EmbeddingProviderError):
        runtime.request(None, .1)
    proc = runtime.process
    assert runtime.request({"texts": ["ready"]}, 5)[0]["pid"] == proc.pid


def test_mlx_requires_native_mac_and_local_package_directory(tmp_path, monkeypatch):
    from hermes_lcm import embedding_provider as ep

    def provider():
        return ep.LocalE5Provider("intfloat/multilingual-e5-small", 1, home=tmp_path)

    monkeypatch.setattr(ep.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ep.platform, "machine", lambda: "arm64")
    assert not provider().use_mlx
    directory = tmp_path / "tools/lcm-e5/mlx"
    directory.mkdir(parents=True)
    assert provider().use_mlx
    assert provider().worker_command(stream=True, mlx=True)[-3:] == [
        "--stream", "--mlx-dir", str(directory)]
    monkeypatch.setattr(ep.platform, "machine", lambda: "x86_64")
    assert not provider().use_mlx
    monkeypatch.setattr(ep.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(ep.platform, "system", lambda: "Linux")
    assert not provider().use_mlx


@pytest.mark.parametrize("crash", ["startup", "request", "between"])
def test_failed_mlx_process_retries_on_cpu_and_stays_there(runtime, crash):
    runtime.mlx_command = [sys.executable, "-ISB", "-c", """
import os, sys
if sys.argv[1] == "startup":
    os._exit(1)
print('{"ready":true}', flush=True)
sys.stdin.readline()
os._exit(1)
""", crash]
    assert runtime.backend == "offline"
    runtime.request(None, 5)
    assert runtime.backend == ("cpu" if crash == "startup" else "mlx")
    if crash == "between":
        runtime.process.kill()
        runtime.process.wait(timeout=5)
        assert runtime.backend == "offline"
    first = runtime.request({"texts": ["first"]}, 5)[0]
    assert runtime.backend == "cpu"
    assert first["value"] == "first"
    assert runtime.request({"texts": ["next"]}, 5)[0] == {"value": "next", "pid": first["pid"]}
    assert runtime.mlx_command is None


def test_on_demand_mlx_failure_replays_original_job_once(tmp_path, monkeypatch):
    from hermes_lcm import embedding_provider as ep

    provider = ep.LocalE5Provider("intfloat/multilingual-e5-small", 5, home=tmp_path)
    provider.use_mlx = True
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs["input"], kwargs["timeout"]))
        if "--mlx-dir" in command:
            raise ep.subprocess.CalledProcessError(1, command)
        return SimpleNamespace(stdout='[{"mean":[1]}]')

    monkeypatch.setattr(ep.subprocess, "run", run)
    assert provider.embed_query("first") == provider.embed_query("second") == [1]
    assert len(calls) == 3
    assert calls[0][1] == calls[1][1] != calls[2][1]
    assert 0 < calls[1][2] <= calls[0][2] <= 5
    assert all("--mlx-dir" not in cmd for cmd, _, _ in calls[1:])


def test_mlx_hung_warmup_reserves_time_for_cpu(runtime, monkeypatch):
    runtime.mlx_command = ["fake"]
    deadlines = []

    def exchange(job, deadline):
        deadlines.append(deadline)
        if runtime.mlx_command:
            raise TimeoutError

    monkeypatch.setattr(runtime, "_exchange", exchange)
    runtime.request(None, 60)
    assert deadlines[1] - deadlines[0] == 10
    assert runtime.mlx_command is None


def test_local_mlx_parity_when_configured(tmp_path, monkeypatch):
    """Opt-in, offline hardware check. Only synthetic strings reach the worker."""
    import math
    import os

    home = os.environ.get("MNEMONIKON_TEST_E5_HOME")
    if not home:
        pytest.skip("Set MNEMONIKON_TEST_E5_HOME to a local MLX-enabled E5 profile")
    monkeypatch.setenv("HOME", str(tmp_path))
    config = SimpleNamespace(embedding_model="intfloat/multilingual-e5-small", local_e5_home=home)

    def evaluate(backend):
        worker = E5Runtime(config)
        if backend == "cpu":
            worker.mlx_command = None
        try:
            worker.request(None, 60)
            docs = worker.request({"kind": "document", "texts": [
                "Die Fähre fährt um sieben vom Hafen ab.", "Das Brot backt im Ofen.",
                "Sonne, Wind und Wellen. " * 480 + "🌊",
            ]}, 60)
            query, = worker.request({"kind": "query", "texts": ["When does the ferry leave?"]}, 15)
            assert worker.backend == backend
            assert len(docs) == 3 and len(docs[-1]["spans"]) > 4
            return [query, *docs]
        finally:
            worker.close()

    def compare(x, y):
        assert len(x) == len(y) == 384
        assert math.isclose(math.sumprod(x, y), 1., abs_tol=1e-5)

    for cpu, mlx in zip(evaluate("cpu"), evaluate("mlx"), strict=True):
        compare(cpu["mean"], mlx["mean"])
        for a, b in zip(cpu["spans"], mlx["spans"], strict=True):
            assert a[:2] == b[:2]
            compare(a[2], b[2])


def test_recover_idle_worker_without_sending_new_messages(runtime):
    import asyncio
    from hermes_lcm.service import ProfileService

    async def run():
        service = ProfileService.__new__(ProfileService)
        runtime.mlx_command = runtime.command.copy()
        runtime.request(None, 5)
        first = runtime.process
        stop = asyncio.Event()
        maintenance = asyncio.create_task(service.maintain_e5(runtime, stop, interval=.02))
        try:
            for index in range(2):
                with pytest.raises(EmbeddingProviderError):
                    await asyncio.to_thread(runtime.request, {"texts": ["slow"]}, .05)
                assert first.poll() is not None
                async with asyncio.timeout(5):
                    while runtime.backend == "offline":
                        await asyncio.sleep(.01)
                assert runtime.backend == ("mlx" if index == 0 else "cpu")
                first = runtime.process
                await asyncio.sleep(.05)
                assert runtime.process is first
        finally:
            stop.set()
            await maintenance
        assert runtime.request({"texts": ["fresh"]}, 5)[0]["value"] == "fresh"

    asyncio.run(run())
