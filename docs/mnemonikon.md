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
Relative database paths resolve under the supplied directory. For local E5,
`local_e5_home` points to the root containing `tools/lcm-e5/venv` and
`cache/lcm-e5/model`. It defaults to the supplied profile. Recall can reuse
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
owns archive writes, optional local indexing and recall for its profile.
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
local E5 inference still allow a host to send retrieved excerpts to its
configured model. Scope retrieval to the profiles and projects the user
has chosen to share, including when resolving a reference.

## Existing Hermes installations

Preserve the plugin identity, `lcm` engine name, configuration, commands,
tools and archive format. Keep the configured database and external payload
directory together at their existing paths. Reuse compatible E5 profiles,
passage vectors and chunk vectors. A new home must never silently create an
empty replacement archive for an existing profile.

Keep standalone Hermes operation available. The optional Hermes adapter
currently copies selected turns into a separate
service profile. For a future single-archive migration, route writes
through the service and prevent a second indexer from starting. A service
outage must be visible. Avoid silently switching to a competing writer.
Test ownership transfer and rollback in an isolated profile before migration.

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
