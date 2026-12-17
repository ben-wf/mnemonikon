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


def _mlx_predictor(directory):
    """FP16 BERT for the local multilingual-e5-small checkpoint only."""
    import mlx.core as mx
    import numpy as np

    config = json.loads((directory / "config.json").read_text())
    expected = dict(model_type="bert", hidden_size=384, intermediate_size=1536,
                    num_hidden_layers=12, num_attention_heads=12, hidden_act="gelu",
                    max_position_embeddings=512, layer_norm_eps=1e-12)
    if (any(config.get(k) != v for k, v in expected.items())
            or config.get("position_embedding_type", "absolute") != "absolute"
            or config.get("is_decoder") or not mx.metal.is_available()):
        raise RuntimeError("Unsupported MLX configuration")

    mx.set_cache_limit(32 * 1024 * 1024)
    weights = {k: v.astype(mx.float16)
               for k, v in mx.load(str(directory / "model.safetensors")).items()}
    mx.eval(weights)

    def norm(x, key):
        return mx.fast.layer_norm(x, weights[key + ".weight"], weights[key + ".bias"],
                                  config["layer_norm_eps"])

    def linear(x, key):
        return mx.addmm(weights[key + ".bias"], x, weights[key + ".weight"].T)

    def predict(batch):
        ids = mx.array(batch["input_ids"].astype(np.int32))
        mask = mx.array(batch["attention_mask"].astype(np.float32))
        size, length = ids.shape
        # A finite penalty avoids 0 * -inf for unmasked tokens in FP16.
        bias = ((1 - mask[:, None, None, :]) * -10000.).astype(mx.float16)
        # Each passage is a single sequence, so token type is always zero.
        hidden = norm(weights["embeddings.word_embeddings.weight"][ids]
                      + weights["embeddings.token_type_embeddings.weight"][0]
                      + weights["embeddings.position_embeddings.weight"][:length],
                      "embeddings.LayerNorm")
        for i in range(config["num_hidden_layers"]):
            layer = f"encoder.layer.{i}."
            qkv = [linear(hidden, layer + "attention.self." + name)
                   .reshape(size, length, 12, 32).transpose(0, 2, 1, 3)
                   for name in ("query", "key", "value")]
            attention = mx.fast.scaled_dot_product_attention(*qkv, scale=32**-0.5, mask=bias)
            merged = attention.transpose(0, 2, 1, 3).reshape(size, length, 384)
            hidden = norm(hidden + linear(merged, layer + "attention.output.dense"),
                          layer + "attention.output.LayerNorm")
            x = linear(hidden, layer + "intermediate.dense")
            x = .5 * x * (1 + mx.erf(x * (2**-0.5)))
            hidden = norm(hidden + linear(x, layer + "output.dense"), layer + "output.LayerNorm")

        pooled = (hidden.astype(mx.float32) * mask[:, :, None]).sum(1) / mask.sum(1, keepdims=True)
        return np.array(pooled / mx.linalg.norm(pooled, axis=1, keepdims=True))

    return predict


def _cpu_predictor(directory):
    import torch
    from transformers import AutoModel

    torch.set_num_threads(2)
    model = AutoModel.from_pretrained(directory, local_files_only=True, use_safetensors=True).eval()

    def predict(batch):
        with torch.inference_mode():
            hidden = model(**batch).last_hidden_state
            mask = batch["attention_mask"].unsqueeze(-1)
            return torch.nn.functional.normalize((hidden * mask).sum(1) / mask.sum(1)).numpy()

    return predict


def _encoder(directory, *, mlx_dir=None):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
    if mlx_dir:
        # Keep transformers tokenizer-only. CPU failover uses a clean process.
        os.environ["USE_TORCH"] = "0"
        sys.path.append(str(mlx_dir))
    else:
        os.environ["USE_TORCH"] = "1"
    import numpy as np
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(directory, local_files_only=True)
    predict = _mlx_predictor(directory) if mlx_dir else _cpu_predictor(directory)

    def encode(job, requested_at):
        prefix = {"query": "query: ", "document": "passage: "}[job["kind"]]
        results = []
        for text in _texts_for_request(job, requested_at):
            spans = list(passages(text, tokenizer, prefix))
            parts = []
            for i in range(0, len(spans), 4):
                group = spans[i:i + 4]
                batch = tokenizer([s[2] for s in group], padding=True,
                                  return_tensors="np" if mlx_dir else "pt")
                vectors = predict(batch)
                if (vectors.shape != (len(group), 384) or not np.isfinite(vectors).all()
                        or not np.allclose(np.linalg.norm(vectors, axis=1), 1., atol=1e-4)):
                    raise ValueError("Invalid local E5 vectors")
                parts.extend((a, b, v.tolist()) for (a, b, _), v in zip(group, vectors))
            mean = np.mean([p[2] for p in parts], axis=0)
            length = np.linalg.norm(mean)
            if not length:
                raise ValueError("Empty local E5 vector")
            results.append({"mean": (mean / length).tolist(),
                            "spans": parts if job["kind"] == "document" else []})
        return results

    if mlx_dir:
        # Exercise the entire GPU path before acknowledging service readiness.
        encode({"kind": "query", "texts": ["warmup"]}, time.monotonic())
    return encode


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--mlx-dir", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve(strict=True)
    stream = args.stream
    if not stream:
        job = json.load(sys.stdin)
        requested_at = time.monotonic()
    lockdir = Path.home() / ".cache" / "hermes-local-e5"
    lockdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lockdir / "worker.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        encode = _encoder(directory, mlx_dir=args.mlx_dir)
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
