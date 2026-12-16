"""Offline E5 inference. The service can opt into a persistent JSON stream."""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path


def passages(text, tokenizer, prefix):
    """Split at tokenizer offsets and verify each standalone prefixed input."""
    offsets = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True,
                        verbose=False)["offset_mapping"]
    first = start = 0
    while first < len(offsets):
        stop = min(first + 504, len(offsets))
        while True:
            end = len(text) if stop == len(offsets) else offsets[stop][0]
            piece = text[start:end]
            if end > start and len(tokenizer.encode(prefix + piece, verbose=False)) <= 512:
                break
            stop -= 1
            if stop <= first:
                raise ValueError("No valid E5 passage")
        yield start, end, prefix + piece
        if stop == len(offsets):
            return
        first = max(first + 1, stop - 24)
        start = offsets[first][0]
    if not offsets:
        yield 0, len(text), prefix


def _texts_for_request(job, requested_at):
    """Stop between complete texts so an indexing pass yields the model lock."""
    deadline = None
    if "slice_seconds" in job:
        deadline = min(time.monotonic() + job["slice_seconds"],
                       requested_at + job["soft_timeout"])
    for index, text in enumerate(job["texts"]):
        if index and deadline is not None and time.monotonic() >= deadline:
            return
        yield text


def _encoder(directory):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
    import numpy as np
    import torch
    from transformers import AutoModel, AutoTokenizer
    torch.set_num_threads(2)
    tokenizer = AutoTokenizer.from_pretrained(directory, local_files_only=True)
    model = AutoModel.from_pretrained(directory, local_files_only=True, use_safetensors=True).eval()

    def encode(job, requested_at):
        prefix = {"query": "query: ", "document": "passage: "}[job["kind"]]
        results = []
        with torch.inference_mode():
            for text in _texts_for_request(job, requested_at):
                spans = list(passages(text, tokenizer, prefix))
                parts = []
                for i in range(0, len(spans), 4):
                    group = spans[i:i + 4]
                    batch = tokenizer([s[2] for s in group], padding=True, return_tensors="pt")
                    hidden = model(**batch).last_hidden_state
                    mask = batch["attention_mask"].unsqueeze(-1)
                    vectors = torch.nn.functional.normalize((hidden * mask).sum(1) / mask.sum(1))
                    parts.extend((a, b, v.tolist()) for (a, b, _), v in zip(group, vectors))
                mean = np.mean([p[2] for p in parts], axis=0)
                results.append({"mean": (mean / np.linalg.norm(mean)).tolist(),
                                "spans": parts if job["kind"] == "document" else []})
        return results

    return encode


def main():
    directory = Path(sys.argv[1]).resolve(strict=True)
    stream = sys.argv[2:] == ["--stream"]
    if not stream:
        job = json.load(sys.stdin)
        requested_at = time.monotonic()
    lockdir = Path.home() / ".cache" / "hermes-local-e5"
    lockdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lockdir / "worker.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        encode = _encoder(directory)
        if not stream:
            json.dump(encode(job, requested_at), sys.stdout, allow_nan=False)
            return
        fcntl.flock(lock, fcntl.LOCK_UN)
        print('{"ready":true}', flush=True)
        for line in sys.stdin:
            job = json.loads(line)
            requested_at = time.monotonic()
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                result = encode(job, requested_at)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            print(json.dumps(result, allow_nan=False), flush=True)
            del job, result, line


if __name__ == "__main__":
    main()
