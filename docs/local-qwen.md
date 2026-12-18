# Local Qwen3 search on Apple Silicon

The shared service runs Qwen3 Embedding 0.6B in a separate MLX process.
It keeps one warm worker per profile. Hermes and Codex can use the same
profile via the local socket. Full-text search remains independent of the
model. No chat text or vectors are sent to a model server.

## Install the worker

Run these commands from the Mnemonikon checkout on an Apple Silicon Mac
with Xcode Command Line Tools, Python 3.13 for the worker and Python 3.14
with NumPy for the service. Start with an unused worker directory. Only
this installation step downloads packages and the [pinned model](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/tree/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3).

```bash
(
  set -eu
  umask 077
  base="$HOME/.mnemonikon/tools/qwen"
  test ! -e "$base"
  mkdir -p "$base/model"
  python3.13 -m venv "$base/venv"
  "$base/venv/bin/python" -m pip install --no-deps mlx==0.32.5 mlx-metal==0.32.5 tokenizers==0.22.2 numpy==2.5.3
  rev=97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3
  for file in config.json tokenizer.json model.safetensors; do
    curl -fLSs --retry 3 "https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/resolve/$rev/$file" -o "$base/model/$file"
  done
  swiftc -O macOS/KeywordTags.swift -o "$base/keyword-tags"
  echo '{"kind":"query","texts":["test"]}' | "$base/venv/bin/python" -IB local_qwen_worker.py "$base/model" >/dev/null
)
```

The worker checks the tokenizer and weights against embedded SHA-256
digests and validates the architecture before inference. It loads no remote
Python code. The optional helper uses Apple's Natural Language framework
to extract German nouns, names, numbers and their base forms. It accepts a
single query on stdin. The search skips this extra step if the helper is
missing, fails or exceeds its time budget.

## New profile

Follow the [service setup](../README.md#start-the-local-service) and add
`--qwen-home "$HOME/.mnemonikon"` to the service and its LaunchAgent.
Choose just one embedding option. For a shared profile retain the existing
history admission and deletion sync settings. A new profile starts indexing
automatically. An existing E5 profile requires the migration below.

## Migrate a service-managed E5 profile

1. Back up the entire profile, including external payloads. Use an offline
   copy or SQLite's backup API with a consistent payload copy. Rehearse on
   a separate copy. Allow space for the backup, migration cache, larger
   final index and SQLite transaction files. Each 1,024-dimensional float32
   vector occupies 4 KiB before database overhead. E5 vectors remain stored.
2. Run the following from the parent directory of the updated `mnemonikon`
   package with the service interpreter. Choose the correct profile. Use
   a private local work directory outside any repository, cloud sync or
   shared backup. It contains sensitive text and vectors. The first pass
   can take hours. The E5 service may stay online during preparation.

```bash
profile="$HOME/.mnemonikon/profiles/personal"
work="$HOME/.mnemonikon/qwen-migration-personal"
python3.14 -B -m mnemonikon.qwen_migration prepare --directory "$profile" --work "$work"
```

3. Stop the profile's watcher, service and other archive writers. Repeat
   `prepare` with the same arguments. It reuses vectors by text digest,
   removes retired sources from the plan and adds new messages. Then run

```bash
python3.14 -B -m mnemonikon.qwen_migration activate --directory "$profile" --work "$work"
```

   Activation requires both E5 identities. It takes the service and indexing
   locks, verifies the archive, mappings and vectors, and publishes both
   identities and cursors in one SQLite transaction. If a source changed,
   repeat preparation before activation. A failed transaction leaves E5
   active. Rows beyond the prepared frontier are picked up by the follower.
   Do not restore an outdated copy over new conversations or deletions.
4. Update the installed runtime, Hermes plugin and macOS app together.
   Replace the service's `--e5-home PATH` with `--qwen-home "$HOME/.mnemonikon"`.
   Keep the same profile, history and retention options. For Hermes native
   retrieval, set these sibling fields under `plugins.entries.mnemonikon.settings`
   in the active Hermes configuration.

```yaml
embeddings_enabled: true
embedding_auto_index: true
embedding_provider: local-qwen
embedding_model: Qwen/Qwen3-Embedding-0.6B
```

5. Restart the service, watcher and Hermes clients. Verify `local-qwen` and
   `embedding_backend` set to `mlx` in service status. Check coverage by source,
   a new message in each direction and the reference returned by a search.
   Remove the private migration directory and any temporary rehearsal copies
   after verification. They do not follow later deletions.

## What changes in search

The local socket method `research_embeddings` lets a document index reuse the
resident Qwen worker. A request takes `kind` and `texts`. Use `query` for one
question of up to 1,000 characters, or `passage` for up to four texts totalling
8,192 characters. The result contains `model` and normalized `vectors` in
input order. The model identifier includes the revision and the document
retrieval instruction version. Reject mismatches before scoring. The method
never records text or vectors in conversation history. The caller owns source
permissions, passage storage, provenance and deletion. It is local to the
private service socket and is not exposed as an MCP tool.

### Conversation search

Conversation passages and unsuppressed leaf summaries get separate active
identities. Long inputs use overlapping token windows and a normalized mean.
Tool calls, tool results and known process notices are omitted from automatic
conversation embedding. The migration keeps originals and their references.

Shared automatic search lists full-text results first. Qwen uses its own
minimum cosine scores. It counts distinct complete message texts within
the selected scope to estimate a local cutoff before grouping copies.
In automatic search the minimum cosine is 0.75 for one word and 0.55 for longer queries.
Passages must be within 0.12 of the best match. With 30 distinct texts,
the cutoff also uses the score at rank 30 plus 0.02, capped at 0.94.
If the best match scores below 0.60, at most three distinct semantic
suggestions survive. These are model-specific heuristics, not probabilities.
The app retains individual references. Shared recall returns one example
per identical message. German keyword suggestions follow the semantic
results. Every extracted concept must occur somewhere inside the filter,
and a candidate must match at least two concepts and at least half the groups.
A BM25 score orders those candidates. Quoted phrases stay literal. This
guard applies to keyword suggestions only. A high semantic score can still
be wrong, so verify important claims against the returned original.

The Mac app's explicit **Semantisch** mode treats a single word of at least
two letters as a topic. It ranks by vector similarity and keeps the local
cutoff above. A score of 0.40 to below 0.65 also requires the whole word
in the scored passage, ignoring case. At most three distinct messages in
this range are shown, with all matching references. Starting at 0.65,
related passages can qualify without the word. Very short passages (under
four words) and out-of-band message wrappers still need 0.75 without a
word match. No full-text results are appended. Multi-word queries and
shared recall retain their existing thresholds.
