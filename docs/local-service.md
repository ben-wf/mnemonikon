# Local Mnemonikon service

The service runs one writable archive per profile. Its Python client opens
one local Unix socket per request. No server listens on TCP. Hermes still
runs its own plugin, and no Codex hooks are installed.

## Try it in isolation

Run from the parent of the `mnemonikon` checkout with Python 3.14. For a
throwaway profile, use a short path in a private directory. The following
command stays in the foreground until Ctrl-C or SIGTERM.

```sh
python3 -B -m mnemonikon.service serve --home ~/.mnemonikon --profile demo
```

In a second terminal in the same directory, check the service.

```sh
python3 -B -m mnemonikon.service status --home ~/.mnemonikon --profile demo
```

The example below simulates two clients. The source labels are supplied by
the caller. No actual conversation is read.

```python
from mnemonikon.local_client import LocalClient

writer = LocalClient(profile="demo")
reader = LocalClient(profile="demo")
item = dict(source="codex", thread_id="one", turn_id="turn-1", item_id="user-1",
            role="user", content="The project is called Solstice.")
receipt = writer.request("ingest", **item)
assert not writer.request("ingest", **item)["inserted"]
result = reader.request("recall", query="Solstice")
hit = result["hits"][0]
assert receipt["ref"] == hit["ref"]
original = reader.request("fetch", ref=hit["ref"])
assert original["content"] == item["content"]
```

## Operating boundaries

- Defaults are `~/.mnemonikon` and profile `default`. The process creates
  `profiles/<profile>/lcm.db`, `profiles/<profile>/service.lock` and
  `run/<profile>.sock` below the home directory. Private directories must be
  owned by the current user and deny group and other access. A lock file
  remains after shutdown. The kernel releases its lock on process exit.
- Every process running as the same user with socket access can search
  the whole profile. Separate profiles prevent accidental overlap. They do
  not provide isolation against other processes running as that user.
  The source label identifies provenance and grants no permissions.
- Profiles start separately. Only [verified consolidation](mnemonikon.md#consolidating-a-full-private-profile)
  enables native Hermes writes. Never symlink an active SQLite database.
  The service reports `unified: true` for a consolidated profile.
- The service enables LCM's built-in sensitive-pattern redaction on new
  writes. This is best effort. Send only approved text. Retrieved content
  may still be sent to a model by a client.
- For macOS, `python3 -B -m mnemonikon.service launch-agent --profile demo`
  prints a plist for the current Python executable and checkout. It installs
  and starts nothing. Use the same options as for `serve`. Moving the checkout
  or Python executable requires regenerating the plist.

## Request contract

Send one UTF-8 JSON object and a newline per connection. For example,
`{"version":1,"method":"status","params":{}}`. The reply has version 1 and
either `result` or `error`. Frames are limited to 1 MiB including the newline.
The service accepts up to 32 pending clients. It serializes archive requests.
A busy server may close a connection. After a transport error, retry an
ingest with the same identity and payload to resolve an uncertain commit.

| Method | Input and result |
| --- | --- |
| `status` | Archive ID, raw row count, FTS row count and embedding mode. FTS row count alone cannot prove index integrity. |
| `statistics` | No arguments. If `status.supports_statistics` is true, poll until `inventory` is non-null. The first request starts an independent read-only scan. Snapshots have their own timestamp and are reused for 30 seconds. |
| `ingest` | Source, thread, turn and item IDs, user or assistant role, up to 200,000 text characters with an optional project and original timestamp in Unix seconds or ISO 8601 with timezone. Returns a stable reference and an inserted flag. |
| `recall` | Query and optional limit (1–20). Returns ranked excerpts, character offsets, origins, references, search arms and coverage. |
| `fetch` | Reference, optional character offset and limit (1–16,000). Returns the stored text window, total character count and origin. |

Codex ingestion commits the message and receipt together. In unified mode,
Hermes ingestion verifies an existing original and atomically adds its receipt. Replaying a different project, role, timestamp or text under that identity
returns `item_conflict`. Optional [local deletion tracking](local-adapters.md#local-deletion-tracking)
rejects replay with `thread_deleted`. Edits and branch reconciliation
remain adapter work. References identify the archive and
stored row version. Fetch rejects stale or foreign references. Offsets refer
to Unicode characters in stored text after ingest protection.

## Existing archives and startup

The standalone core finishes due FTS integrity checks before accepting
writes. A large archive may take minutes to open. FTS5 needs the SQLite
writer lock for this check. During a handover, stop the old owner and wait
for its background checks and indexer to exit before opening the copy.
LCM's own automatic checks remain independent. Check SQLite, the FTS
index, DAG links, payload references and both vector identities on the copy.
Do not reset existing indexing cursors. A zero pending count covers the
enrolled range and says nothing about text before enrollment.

Service recall asks for original messages and passage vectors only.
Generated summaries cannot displace the underlying quotations. The direct
Python core and Hermes retain the option to search summaries. Empty legacy
source lists yield no evidence. The reader does not invent or rewrite links.

## Local Qwen3 on Apple Silicon

See [installation and migration](local-qwen.md). Use `--qwen-home PATH` with
`serve` or `launch-agent`. Status exposes `embedding_backend`. A resident
matrix holds up to 196,608 float32 vectors of 1,024 dimensions. Above that
limit the shared search scans blocks from SQLite. Both paths require NumPy
in the service environment. The Qwen worker has a separate environment.

With Qwen, desktop automatic search and shared recall both rank full-text
matches, semantic suggestions and additional keyword matches in that order.
The app can expand copies. Shared recall returns one representative per text.
A literal phrase in quotes bypasses both suggestion methods.

## Local Qwen3

Full-text search also works without embeddings. Follow the
[installation and migration guide](local-qwen.md) for semantic search.
Each enabled profile has its own resident MLX worker. Automatic indexing
covers eligible conversation text and leaf summaries. The full-text index
also covers tool output. Check coverage and hit arms to distinguish them.

## Recover older conversations

Qwen migration already includes older conversations. Use this command only to fill pre-enrollment gaps.

A migrated archive can already have an enrollment boundary. Run the
following from the parent of the `mnemonikon` package, using the service
interpreter, the corresponding archive profile and its trusted Qwen home.

```sh
python3 -B -m mnemonikon.conversation_index --directory "$HOME/.mnemonikon/profiles/personal" --qwen-home "$HOME/.mnemonikon"
```

This writes missing local Qwen conversation chunks up to the original
enrollment boundary. It checks the active profile and stored source text
before publishing each batch. Run the same command after interruption.
The count reports checked messages, including previously completed ones.
It leaves the live cursors, original messages, summaries and existing
tool vectors alone. The interactive service can return bounded vector
coverage while its passage cache is changing.

The optional inventory counts shared nonempty conversation messages by
source. Each message with at least one active Qwen chunk counts once toward
coverage. This is separate from the cursor and does not certify every
span of a long message. Counts are by archive row before search deduplication.
Other rows include private, unapproved and empty entries. The external
size counts regular JSON files in the profile's default large-output folder.
