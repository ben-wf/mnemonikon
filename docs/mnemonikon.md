# Mnemonikon on one Mac

This is the proposed design for the first milestone. Checking out the source
does not install a service, create a runtime directory or connect to a chat.

## Where the engine runs

Run one per-user service independently of the Hermes and Codex sessions.
On macOS a user LaunchAgent can manage its lifetime. Both adapters connect
through a Unix domain socket restricted to the current user. The service
owns archive writes, indexing and recall for the profiles it manages.
Hermes retains its context engine and Codex retains its own compaction.

| Location | Proposed use |
| --- | --- |
| Source checkout | Versioned code, tests and documentation |
| `~/.mnemonikon/` | Private home, configurable for isolated tests |
| `~/.mnemonikon/runtime/` | Installed engine and Python environment |
| `~/.mnemonikon/run/` | Local socket and process lock |
| `~/.mnemonikon/profiles/<profile>/` | Profile settings, sync progress and default archive for new profiles |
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

Keep standalone Hermes operation available. In shared mode, route writes
through the service and prevent a second indexer from starting. A service
outage must be visible. Avoid silently switching to a competing writer.
Test ownership transfer and rollback in an isolated profile before migration.

## Codex history and new turns

Use the [Codex App Server](https://learn.chatgpt.com/docs/app-server) to
enumerate active and archived threads separately. Explicitly select thread
sources and providers. Page through full turns and use item pagination where
supported. Report missing history and unsupported stores. Start with user and
assistant messages. Exclude injected context, private reasoning and raw tool
output from the initial Codex ingestion policy.

Use [local hooks](https://learn.chatgpt.com/docs/hooks) for prompt-time
recall and to signal that a turn needs reconciliation. Read persisted turns
through the same ingestion path used for historical indexing. A hook payload
alone may omit items or arrive more than once.

Map the source profile, thread, turn and item identifiers to a local message
ID. Preserve original timestamps and verify text spans against the source
before quoting. Commit the mapping and message atomically. Resume interrupted
scans without duplicating live turns. Reconcile edits, forks and removals
before serving stale evidence. Give live turns priority over historical work.
Report archive, full-text and semantic coverage separately.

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
