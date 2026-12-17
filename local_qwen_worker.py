"""Offline Qwen3 Embedding 0.6B inference. No dynamic model code or network."""

from pathlib import Path
import json
import sys

INSTRUCTION = (
    "Instruct: Given a question about a past conversation, retrieve the "
    "original chat message that answers it.\nQuery:"
)
DIM = 1024


def model_fn(directory):
    import mlx.core as mx
    import numpy as np

    cfg = json.loads((directory / "config.json").read_text())
    for k, v in dict(
        model_type="qwen3",
        hidden_size=DIM,
        head_dim=128,
        num_attention_heads=16,
        num_key_value_heads=8,
        num_hidden_layers=28,
        intermediate_size=3072,
        rope_theta=1000000,
        rms_norm_eps=1e-6,
    ).items():
        if cfg.get(k) != v:
            raise ValueError("Unexpected Qwen checkpoint")
    mx.set_cache_limit(64 * 1024 * 1024)
    w = {
        k: v.astype(mx.float16)
        for k, v in mx.load(str(directory / "model.safetensors")).items()
    }
    mx.eval(w)
    blocks = []
    for i in range(28):

        def weight(key):
            return w.pop(f"layers.{i}.{key}.weight")

        qkv = mx.concatenate([weight("self_attn." + x + "_proj") for x in "qkv"])
        gup = mx.concatenate([weight("mlp." + x + "_proj") for x in ("gate", "up")])
        mx.eval(qkv, gup)
        blocks.append(
            (
                weight("input_layernorm"),
                qkv,
                weight("self_attn.q_norm"),
                weight("self_attn.k_norm"),
                weight("self_attn.o_proj"),
                weight("post_attention_layernorm"),
                gup,
                weight("mlp.down_proj"),
            )
        )

    def norm(x, scale):
        return mx.fast.rms_norm(x, scale, 1e-6)

    def predict(sequences):
        # Causal attention cannot see right padding. Pool the last real token.
        batch = len(sequences)
        lengths = [len(seq) for seq in sequences]
        n = max(lengths)
        ids = mx.array([seq + [151643] * (n - len(seq)) for seq in sequences])
        h = w["embed_tokens.weight"][ids]

        def rope(x, scale):
            x = norm(x.reshape(batch, n, -1, 128), scale).transpose(0, 2, 1, 3)
            return mx.fast.rope(
                x, 128, traditional=False, base=1e6, scale=1.0, offset=0
            )

        for ln, qkv, qn, kn, o, post, gup, down in blocks:
            a = norm(h, ln) @ qkv.T
            q, k, v = mx.split(a, [2048, 3072], axis=-1)
            y = mx.fast.scaled_dot_product_attention(
                rope(q, qn),
                rope(k, kn),
                v.reshape(batch, n, 8, 128).transpose(0, 2, 1, 3),
                scale=128**-0.5,
                mask="causal",
            )
            h = h + y.transpose(0, 2, 1, 3).reshape(batch, n, 2048) @ o.T
            gate, up = mx.split(norm(h, post) @ gup.T, 2, axis=-1)
            h = h + ((gate * mx.sigmoid(gate)) * up) @ down.T
        v = norm(h[mx.arange(batch), mx.array(lengths) - 1], w["norm.weight"]).astype(
            mx.float32
        )
        out = np.asarray(v / mx.linalg.norm(v, axis=-1, keepdims=True))
        if not np.isfinite(out).all():
            raise ValueError("Non-finite Qwen vector")
        return out

    return predict


def tokenizer(directory):
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tok.no_padding()
    tok.no_truncation()
    return tok


def windows(tok, text):
    # Split on token boundaries with the same overlap as the archive trial.
    encoded = tok.encode(text, add_special_tokens=False)
    if not encoded.ids:
        raise ValueError("Empty input")
    if len(encoded.ids) < 1024:
        yield 0, len(text), encoded.ids + [151643]
        return
    offsets = encoded.offsets
    i = start = 0
    while i < len(offsets):
        stop = min(i + 1016, len(offsets))
        while True:
            end = len(text) if stop == len(offsets) else offsets[stop][0]
            seq = tok.encode(text[start:end], add_special_tokens=False).ids
            if seq and len(seq) < 1024:
                break
            stop -= 1
            if stop <= i:
                raise ValueError("Cannot split input")
        yield start, end, seq + [151643]
        if stop == len(offsets):
            break
        i = max(i + 1, stop - 24)
        start = offsets[i][0]


def _pooled_documents(tok, predict, texts):
    """Bound right padding. Keep window pooling identical to chat documents."""
    import numpy as np

    batch = []
    width = 0

    def flush():
        if batch:
            for vec in predict(batch):
                yield {"mean": (vec / np.linalg.norm(vec)).tolist()}
            batch.clear()

    for text in texts:
        sequences = [seq for _, _, seq in windows(tok, text)]
        if len(sequences) > 1:
            yield from flush()
            width = 0
            mean = np.mean([predict([seq])[0] for seq in sequences], axis=0)
            yield {"mean": (mean / np.linalg.norm(mean)).tolist()}
            continue
        seq = sequences[0]
        if (len(batch) + 1) * max(width, len(seq)) > 1450:
            yield from flush()
            width = 0
        batch.append(seq)
        width = max(width, len(seq))
    yield from flush()


def encoder(directory):
    import hashlib
    import numpy as np

    # Keep model and tokenizer pinned together. Changing either requires a
    # different embedding identity, not just an index refresh.
    for name, digest in {
        "model.safetensors": "0437e45c94563b09e13cb7a64478fc406947a93cb34a7e05870fc8dcd48e23fd",
        "tokenizer.json": "def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a",
    }.items():
        with (directory / name).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                raise ValueError("Wrong Qwen embedding checkpoint")
    tok = tokenizer(directory)
    predict = model_fn(directory)

    def encode(job):
        from time import monotonic

        if job.get("pool_only") and job["kind"] == "document":
            return list(_pooled_documents(tok, predict, job["texts"]))
        begin = monotonic()
        result = []
        for text in job["texts"]:
            if (
                result
                and job.get("slice_seconds")
                and monotonic() - begin >= job["slice_seconds"]
            ):
                break
            if job["kind"] == "query":
                text = INSTRUCTION + text
            parts = [(a, b, predict([seq])[0]) for a, b, seq in windows(tok, text)]
            mean = np.mean([v for _, _, v in parts], axis=0)
            mean = mean / np.linalg.norm(mean)
            result.append(
                dict(
                    mean=mean.tolist(),
                    spans=[]
                    if job["kind"] == "query"
                    else [(a, b, x.tolist()) for a, b, x in parts],
                )
            )
        return result

    encode({"kind": "query", "texts": ["warmup"]})
    return encode


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--stream", action="store_true")
    args = parser.parse_args()
    encode = encoder(args.directory)
    if args.stream:
        print('{"ready":true}', flush=True)
        for line in sys.stdin:
            print(json.dumps(encode(json.loads(line)), allow_nan=False), flush=True)
    else:
        json.dump(encode(json.load(sys.stdin)), sys.stdout, allow_nan=False)
