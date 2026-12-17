# Mnemonikon on one Mac

## Available now

`MemoryCore` opens a writable archive in an explicit profile directory. It
uses the same SQLite stores and retrieval code as the Hermes plugin. It needs
no Hermes installation, session, environment file or background service.
From the parent of a checkout named `mnemonikon`, try a temporary profile.

```python
from tempfile import TemporaryDirectory
from mnemonikon.core import MemoryCore

with TemporaryDirectory() as profile, MemoryCore(profile) as memory:
    ids = memory.append(
        source="example",
        thread_id="one",
        messages=[{"role": "user", "content": "The project is called Solstice."}],
    )
    hit = memory.recall("Solstice")["hits"][0]
    assert hit["store_id"] == ids[0]
    assert memory.message(ids[0])["content"] == hit["content"]
```

By default the archive is `<profile>/lcm.db` and recall uses full-text search.
An explicit `LCMConfig` can select an existing database and embedding profile.
Relative database paths resolve under the supplied directory. For local Qwen,
`local_qwen_home` points to the root containing `tools/qwen/venv` and
`tools/qwen/model`. It defaults to the supplied profile. Recall can reuse
existing vectors. The standalone API does not start an indexer.

Only trusted callers should use this API. Every append stores a new batch.
The adapter must reconcile replayed messages. A source and thread ID form
the session key. Recall searches the entire profile and the optional current
session only affects ranking. The caller must finish all operations before
closing the archive. Keep independent access domains in separate profiles.

Hermes still owns the active session, agent clones, model calls, compaction
and hook registration. The [local service](local-service.md) now supports
separate clients. The [local adapters](local-adapters.md) support scoped
Codex backfill and exchange with the Hermes CLI and owner DMs. Migration
remains separate.

## Where the engine runs

Run one per-user service per profile independently of Hermes and Codex.
On macOS a user LaunchAgent can manage its lifetime. Clients connect
through a Unix domain socket restricted to the current user. The service
owns Codex writes, admission receipts, optional local indexing and shared recall.
Hermes retains its context engine and Codex retains its own compaction.

| Location | Proposed use |
| --- | --- |
| Source checkout | Versioned code, tests and documentation |
| `~/.mnemonikon/` | Private home, configurable for isolated tests |
| `~/.mnemonikon/runtime/` | Installed engine and Python environment |
| `~/.mnemonikon/run/` | One Unix socket per profile |
| `~/.mnemonikon/profiles/<profile>/` | Private archive, source identities and process lock |
| `~/.mnemonikon/cache/` | Rebuildable data, including models for fresh installations |

Use owner-only permissions. Keep chat content out of logs. Local storage and
local Qwen inference still allow a host to send retrieved excerpts to its
configured model. Scope retrieval to the profiles and projects the user
has chosen to share, including when resolving a reference.

## Existing Hermes installations

Hermes can run alone, exchange selected turns with a separate service
profile, or bind to one consolidated private archive. The last option
requires a verified, packed Hermes seed. Never point two independently
initialized profiles at one file.

### Consolidating a full private profile

1. Rehearse on private SQLite online backups with matching copies of
   `lcm-large-outputs`. Verify the intended service archive ID and confirm
   that every historical user and assistant row in the seed may be shared.
   The migration accepts an identical native seed plus Codex receipts.
   Divergent native rows, separate Hermes receipts or mismatched payloads
   require a separate migration.
2. With the gateway, CLI, watcher and service stopped, retain recoverable
   copies. Run `consolidation.consolidate(native_home, profile_dir, archive_id)`
   using absolute Path objects. It compares messages, payloads, summaries,
   links, vectors, receipts and retirements. The service keeps its reference
   namespace and Qwen cursors. Hermes supplies current lifecycle state. A
   transaction records explicit historical membership and retirement guards.
3. Put the verified ID in `profile_dir/archive-id`. Set
   `HERMES_HOME/mnemonikon-archive.json` to a JSON object with `directory`
   (absolute service profile directory) and `archive_id`. Keep both files
   private. Use the same profile for the full Hermes bridge. Leave database
   and payload overrides unset. Update external monitors to read the binding.
   Move the previous native archive and payload directory aside with the
   writers stopped. Use a single canonical SQLite path for WAL and locks.
4. Restart the service with the existing Qwen and deletion settings, then
   the watcher and Hermes. Verify the archive ID, unified status, both
   deletion workers, FTS counts, indexing backlog, original references
   and active database handles before retiring the old copies. Roll back
   before accepting new writes or reconcile those writes first.

Hermes writes native rows and DAG nodes directly even during a service
outage. Its standard LCM readers exclude Codex. The authorized shared tools
use the service. Only the service follows the Qwen cursor. A verified Hermes
delivery attaches a receipt to the original row. An indexed row can be
admitted later. With `--ledger-history`, the shared reader also sees the
explicit historical membership recorded at migration. New rows without
receipts stay private. These are application controls within one OS
account. A process with direct filesystem access can read the entire archive.

## Codex history and new turns

See the [local adapter guide](local-adapters.md) for the opt-in commands,
project boundaries, identity rules and retry behavior. Automatic handling
of upstream edits and removals remains open. A scoped replay currently
flags conflicting identities and preserves the original archived content.

## First acceptance test

Use temporary profiles, fabricated conversations and fixed vectors only.

1. Archive a decision in Hermes and retrieve the original passage in Codex.
2. Record a correction in Codex while Hermes is offline. Restart Hermes and
   retrieve both passages with their correct dates and origins.
3. Replay an overlapping history page twice, including an archived thread.
   Verify stable counts and references after a service restart.
4. Attempt to fetch a restricted passage by ID and a stale passage by span.
   Neither may return text.
5. Verify the standalone Hermes plugin still works with the service disabled.
