"""Resident offline embedding transport tests."""

from concurrent.futures import ThreadPoolExecutor
import sys
from types import SimpleNamespace

import pytest

from hermes_lcm.local_embedding_runtime import LocalEmbeddingRuntime
from hermes_lcm.embedding_provider import EmbeddingProviderError


@pytest.fixture
def runtime(tmp_path):
    cfg = SimpleNamespace(embedding_model="Qwen/Qwen3-Embedding-0.6B", local_qwen_home=tmp_path)
    runtime = LocalEmbeddingRuntime(cfg)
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


def test_recover_idle_worker_without_sending_new_messages(runtime):
    import asyncio
    from hermes_lcm.service import ProfileService

    async def run():
        service = ProfileService.__new__(ProfileService)
        runtime.request(None, 5)
        first = runtime.process
        stop = asyncio.Event()
        maintenance = asyncio.create_task(service.maintain_worker(runtime, stop, interval=.02))
        try:
            for index in range(2):
                with pytest.raises(EmbeddingProviderError):
                    await asyncio.to_thread(runtime.request, {"texts": ["slow"]}, .05)
                assert first.poll() is not None
                async with asyncio.timeout(5):
                    while runtime.backend == "offline":
                        await asyncio.sleep(.01)
                assert runtime.backend == "mlx"
                first = runtime.process
                await asyncio.sleep(.05)
                assert runtime.process is first
        finally:
            stop.set()
            await maintenance
        assert runtime.request({"texts": ["fresh"]}, 5)[0]["value"] == "fresh"

    asyncio.run(run())
