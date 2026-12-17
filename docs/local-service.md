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

## Local E5

Full-text search works immediately. Without an embedding provider, recall reports the semantic
arms as disabled and may mark the result degraded. Pass `--e5-home PATH` to
`serve` to use an existing local worker at `PATH/tools/lcm-e5/venv/bin/python`
and model at `PATH/cache/lcm-e5/model`. Use a trusted worker directory.
The service expects multilingual-e5-small with 384 dimensions. It does not
download models. It rejects incompatible active profiles.

A service started with E5 loads the offline model once before accepting
requests. Allow time for this startup. Both query and indexing requests
use the same subprocess. It releases the model lock while idle and closes
with the service. Each separately running E5 profile requires memory for
its own model. Interactive embeddings have a one-second budget so a busy
worker can fall back to full text within the prompt hook timeout. Inspect
the hit arms and coverage to distinguish the two paths. The original
Hermes plugin still uses disposable workers when running independently.

On first enrollment the service starts with the existing rows in its own archive.
Automatic E5 indexing skips tool calls, tool results, system roles and known
controller notices. Conversation text and leaf summaries remain eligible.
The archive keeps all existing tool vectors. Native Hermes can still use
them. Future diagnostic details confined to tool results can be found with
literal Hermes full-text searches or through summaries that preserve them.
For example, use native `lcm_grep` with `role="tool"` and
`session_scope="all"` for a known diagnostic code. Native mixed Local E5
recall also prioritizes a literal tool match if otherwise all available
result slots would go to vector-only hits. A paraphrase may miss a detail
present only in unembedded output.
Subsequent runs resume the saved cursor. Ingestion wakes the background indexer.
Status reports pending message rows, distinct messages with active chunks and
the number of chunks. A partial batch can have published chunks ahead of its
cursor. Confirm semantic coverage on the recall response for the query itself.

For a large E5 archive, use a service Python environment with NumPy
available. With NumPy, the service keeps up to 524,288 active 384-dimensional
float32 passage vectors in memory (up to 768 MiB of vector data plus IDs,
temporary buffers and the model). It loads the matrix after indexing catches
up. A matching profile and data version are required for use. Pure appends
extend the matrix. Replacements and deletions invalidate it. Filtered and
explicitly bounded searches retain LCM's ordinary scan path.

With E5 the service budgets 1.1 seconds for hybrid recall, including the query
embedding. During matrix warmup, without NumPy, or above the size limit,
results can have bounded semantic coverage while full text is available.
Use a normal Python invocation without `-S` to make installed NumPy visible.

Service search ranks user and assistant messages. For full text it visits
matching row IDs newest first, filters by role before loading message bodies
and reserves time for semantic search. The resident E5 matrix includes
conversation passages only. Status counts all archived chunks, including
historical tool outputs. A full semantic scan therefore describes the
searchable conversation vectors, not every row in the archive.

## Recover older conversations

This command applies to E5. The Qwen migration already includes older conversations.

A migrated archive can already have an enrollment boundary. Run the
following from the parent of the `mnemonikon` package, using the service
interpreter, the corresponding archive profile and its trusted E5 home.

```sh
python3 -B -m mnemonikon.conversation_index --directory "$HOME/.mnemonikon/profiles/personal" --e5-home "$HOME/.hermes"
```

This writes missing Local E5 conversation chunks up to the original
enrollment boundary. It checks the active profile and stored source text
before publishing each batch. Run the same command after interruption.
The count reports checked messages, including previously completed ones.
It leaves the live cursors, original messages, summaries and existing
tool vectors alone. The interactive service can return bounded vector
coverage while its passage cache is changing.

The optional inventory counts shared nonempty conversation messages by
source. Each message with at least one active E5 chunk counts once toward
coverage. This is separate from the cursor and does not certify every
span of a long message. Counts are by archive row before search deduplication.
Other rows include private, unapproved and empty entries. The external
size counts regular JSON files in the profile's default large-output folder.
