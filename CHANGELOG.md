# Changelog

Mnemonikon continues Benjamin Wittorf’s Hermes LCM Ledger fork of [Hermes-LCM](https://github.com/stephenschoettler/hermes-lcm) by Stephen Schoettler and contributors. The entries through v1.1.4 cover Ledger. [Original Ledger storage changes in upstream PR #589](https://github.com/stephenschoettler/hermes-lcm/pull/589)

## v2.5.2 - 2026-12-27

- Check unified full-text indexes on a private SQLite snapshot after service startup. Report check status and retry deferred scans.
- Stop background workers on plugin unload and reject abandoned Hermes registrations before starting workers.

## v2.5.1 - 2026-12-24

- Apply a reviewed replay plan with a verified pre-repair backup and transaction checks. Routine updates leave history untouched.
- Identify the three Codex hooks with distinct status messages. Document managed and manual upgrades and when to review hook trust again.
- Support Apple Silicon for the Mac client and local Qwen integration. Run macOS CI on Arm.

## v2.5.0 - 2026-12-24

- Require Hermes Agent 1.1.x for the plugin. Use the bundled context SDK, require a bound primary owner for interactive exchange and remove older compressor compatibility code.
- Resolve stalled Desktop replays when a complete, verified pair is already shared. Provide an offline, copy-only repair for historical compaction replays with reference preservation.
- Apply prompt scope before ranking limits. Add optional Codex compact recall, targeted turn reads and paged recovery for oversized history responses. Existing hook registrations remain valid.

## v2.4.0 - 2026-12-24

- Prevent the original transcript and the retained tail from being archived twice during Hermes compaction. Leave historical records and source references untouched.
- Check the live agent role before shared access and expose observed turn and compaction outcomes in `lcm_status`.
- Use the public Hermes 1.1 context engine contract when available. Keep support for earlier hosts and existing profile permissions.

## v2.3.0 - 2026-12-24

- Support Hermes Agent 1.1.x. The previous manifest blocked loading on Hermes 1.1.0. Earlier supported Hermes versions remain eligible.
- Keep the existing LCM engine, archive format, configuration and Codex integration. No index rebuild is needed.

## v2.2.0 - 2026-12-19

- Show an upward chevron while the Mac status menu is open. AppKit handles menu tracking. Closing the menu restores the current connection icon even if the service changed state in the meantime.

## v2.1.0 - 2026-12-18

- Add opt-in signed release updates for the local service, Codex integration and Mac app. The updater waits for idle time, checks the archive and search, and restores the previous files if activation fails.
- Show version information and a release check in the Mac app settings. [Setup and recovery](docs/mac-updates.md).

## v2.0.0 - 2026-12-18

- Share a local archive between Hermes and Codex. Search and fetch originals via MCP, recall relevant quotes on eligible turns and import selected Codex history.
- Recover missed turns after outages and optionally propagate confirmed deletions. The Mac app groups related results and shows source references and indexing progress.
- Run Qwen3 Embedding locally on Apple silicon. Full-text search remains available without a model.
- **Breaking changes** — the Hermes plugin ID is now `mnemonikon`. Local E5 inference and the `--e5-home` service option have been removed. [Check the archive and migrate the index](docs/ledger-migration.md) before switching a shared installation.

## v1.1.4 - 2026-12-09

- Reuse the local E5 model across consecutive texts during automatic indexing. The worker releases the model between bounded requests and when idle. Existing vectors, archive coverage and progress markers are preserved.

## v1.1.3 - 2026-12-09

- Allow Hermes Agent 1.0.x to load Ledger. Existing installations on Hermes 0.23.4 and later 0.x releases remain supported. Upgrading requires no archive conversion or reindexing.

[Release notes](https://github.com/ben-wf/hermes-lcm-ledger/releases/tag/v1.1.3) · [Changes since 1.1.2](https://github.com/ben-wf/hermes-lcm-ledger/compare/v1.1.2...v1.1.3)

## v1.1.2 - 2026-12-01

- Fix Ledger registration when the Hermes multiplexer selects a profile directory before binding its settings. Ledger uses the selected profile for initialization and preserves an existing matching scope.
- Resolve the Local E5 worker and model paths in the same profile for searches and automatic indexing. The background indexer carries its registration context into its worker thread.

[Release notes](https://github.com/ben-wf/hermes-lcm-ledger/releases/tag/v1.1.2) · [Changes since 1.1.1](https://github.com/ben-wf/hermes-lcm-ledger/compare/v1.1.1...v1.1.2)

## v1.1.1 - 2026-12-01

- Add Local E5 as an optional multilingual semantic search provider. Its CPU worker uses model files on the local machine and exits after each request. For long summaries, recall can return the matching passage and its character offsets.
- Add opt-in background indexing for newly archived message text from every role, including short replies and tool results, and for new leaf summaries. Ledger saves progress per archive and resumes after a restart.
- Automatic indexing starts at the archive position recorded on first activation. Use the backfill commands for older history. Both embeddings and automatic indexing are disabled by default.

[Setup and backfill](docs/embeddings-setup.md#keep-new-archive-text-searchable-automatically) · [Release notes](https://github.com/ben-wf/hermes-lcm-ledger/releases/tag/v1.1.1) · [Changes since 1.1.0](https://github.com/ben-wf/hermes-lcm-ledger/compare/v1.1.0...v1.1.1)

## v1.1.0 - 2026-11-27

- Serialize reconciliation and append when two Hermes instances ingest overlapping history for the same session. This prevents a second writer from appending the same replay again and preserves genuine repeated messages.
- Support optional shared storage for identical tool responses of 256 bytes or more. Conversion preserves message IDs, timestamps, full-text search and citation offsets.
- Add a copy-and-verify conversion tool. Existing archives upgrade in place in their original format until explicitly converted.

[Conversion and rollback](docs/operator-guide.md#compact-a-ledger-archive) · [Release notes](https://github.com/ben-wf/hermes-lcm-ledger/releases/tag/v1.1.0) · [Changes since 1.0.0](https://github.com/ben-wf/hermes-lcm-ledger/compare/v1.0.0...v1.1.0)

## v1.0.0 - 2026-11-27

First stable release of LCM Ledger. It promotes the RC2 runtime and archive
format. Existing Ledger users can upgrade in place with the same `lcm.db`,
profile settings and `lcm` context engine.

- **Hermes integration.** Install and update Ledger through the Hermes plugin manager. Ledger registers public turn hooks and exposes effective profile settings in Desktop, including the source of each value. CI covers macOS and Linux on Python 3.14.
- **Concurrent storage on macOS/APFS.** Agent clones share storage connections while keeping separate session state. Ledger coordinates SQLite access, checkpoints and backup rotation so ingestion and full-text recall can continue during online backups.
- **Recoverable compaction.** Ledger saves each leaf summary and its restart checkpoint together. Context assembly can find higher-level summaries beyond the first 1,000 nodes in long sessions.
- **Verifiable recall.** Full-text retrieval decodes fewer messages and returns source excerpts with character offsets into the archived text.

In a 7.5 GB synthetic archive on Apple Silicon, 489 lookups during online
backups returned all 4,942 expected source excerpts with the default
eight-second recall budget. All six backups passed the restore checks.
[Release notes and benchmark details](https://github.com/ben-wf/hermes-lcm-ledger/releases/tag/v1.0.0) · [Changes from the incorporated upstream commit](https://github.com/ben-wf/hermes-lcm-ledger/compare/707e408695ce4d209e826cb6da5582f0c5db8e02...v1.0.0)

## v0.1.0-rc.2 - 2026-11-27

- Publish a leaf summary and its restart checkpoint together. Context assembly discovers all summary depths in long sessions.
- Serialize rotations and copy a fixed SQLite snapshot while ingestion continues. Preserve pending FTS corruption reports until a completed check.
- Reduce message decoding in full-text searches and preserve raw character offsets for answer-ready citations under concurrent writes.
- Freeze recall guidance on compatible Hermes hosts and show loaded settings for the focused Ledger chat in Desktop.

## v0.1.0-rc.1 - 2026-11-26

First LCM Ledger candidate. Includes PR #589, public turn-hook registration
and synchronized message-store backup and close. Earlier entries below
document the upstream project.

## Upstream history

The following entries come from Hermes-LCM before the Ledger fork. Its release-candidate version numbers belong to that project.

## Unreleased (upstream at the fork point)

### Fixed

- Build the synthetic PEM redaction fixture at runtime so Hermes plugin security scanning no longer reports an embedded private key.
- Declare the three registered hooks in plugin.yaml while retaining the 15 public context-engine tool schemas in the manifest.

## v1.0.0-rc.1 - 2026-09-03

### Highlights

- Harden untrusted prompt, externalized-payload, dependency, and SQLite file
  boundaries while keeping optional assertion, query-view, pre-answer evidence,
  embedding, and adaptive-retrieval paths disabled by default (#557).
- Preserve active-runtime slash-command routing and durable cumulative
  compaction telemetry across session rollover, restart, concurrent updates,
  and response-hook persistence (#526).
- Make concurrent startup safer by serializing deep FTS bootstrap repair and by
  reconciling legitimate transient SQLite rollback-journal disappearance
  without relaxing stable symlink, hardlink, or path-swap rejection (#570,
  `c368323`).

### Changed

- #526 binds slash commands to the active runtime and makes cumulative
  compaction counts durable across restart and session rollover.
- #557 adds exact 900,000-token caps for the three proven bare Codex routes on
  `openai-codex`, publishes the host-owned dependency assurance contract, and
  hardens prompt, payload, storage, backup, and sidecar boundaries.
- #570 serializes constructor-time FTS repair, rechecks the complete FTS state
  after acquiring ownership, and preserves caller-owned transaction behavior.
- `c368323` tolerates only verified transient rollback-journal disappearance or
  unlink windows during SQLite artifact restriction. It also replaces a
  scheduler-sensitive Voyage timing assertion with deterministic bounded-return
  and exactly-once-dispatch synchronization; production provider behavior is
  unchanged.

### Upgrade and rollback notes

- This is a prerelease candidate, not the stable v1.0.0 release. The tag-driven
  workflow marks it as a prerelease and does not make it the latest release.
- Before updating, use `/lcm backup` while Hermes is live, or stop every SQLite
  writer and copy `lcm.db`, `lcm.db-wal`, and `lcm.db-shm` together as one
  quiescent snapshot. Update the plugin, restart Hermes, send one normal
  message, then verify `plugin_version: 1.0.0-rc.1` and the expected database
  path with `lcm_status`.
- The core schema remains version 5. No manual migration or embedding backfill
  is required, and a stock/default-off upgrade creates no optional feature
  tables. Restore the pre-upgrade snapshot before downgrading if an optional
  store was enabled after the update.

## v0.21.0-rc2 - 2026-08-05

### Changed

- #492 corrects the optional `tiktoken` trajectory-state chunking path to
  preserve UTF-8 character boundaries while keeping each decoded chunk within
  its token budget. If the budget cannot contain one complete Unicode
  character, the path fails explicitly instead of emitting replacement
  characters.

## v0.21.0-rc1 - 2026-08-03

### Highlights

- Add the trajectory/experience-memory subsystem and the opt-in assertion,
  evidence, query-view, and adaptive-retrieval surfaces delivered by the
  consolidated wave-1 merge (#436).
- Keep the core SQLite schema at version 5. New feature stores use additive,
  named migrations in the same profile database, while disabled/default-off
  installs do not create optional assertion, query-view, or embedding tables.
- Improve large-store and startup behavior with bounded vector/metadata work,
  lock-contention retry during WAL conversion, and deferred temporal-rollup
  maintenance (#361, #440, #446, #447).

### Changed

- #436 adds the consolidated trajectory/experience-memory, retrieval,
  exact-evidence, citable-delivery, privacy, scale, and release-validation wave.
  Its committed benchmark results are directional evidence for the documented
  harness and corpus, not universal provider or workload guarantees.
- #361 retries WAL conversion when connection setup meets lock contention.
- #440 moves temporal-rollup maintenance off the session-start critical path;
  bounded background work is eventual and `lcm_recent` retains its fallback.
- #446 and #447 batch large fixture setup for embedding/vector metadata release
  coverage without changing runtime behavior.

### Upgrade notes

- Back up `lcm.db`, update the plugin checkout, restart Hermes, send one normal
  message, then verify `plugin_version: 0.21.0-rc1` and the expected database
  path with `lcm_status`. The core schema remains version 5.
- No manual core migration or embedding backfill is required from v0.20.0.
- Query/evidence tool schemas are exposed after upgrade, but assertion
  extraction, assertion storage, query-view storage, pre-answer evidence, and
  adaptive retrieval remain opt-in. Review provider/privacy boundaries before
  enabling model- or embedding-backed paths.

## v0.20.0 - 2026-07-23

Release focus: Lossless-Claw parity plus the merged cross-session recall and temporal retrieval stack.

- Completed the five selected Lossless-Claw parity behaviors: recoverable active-replay stubs for large externalized tool results; token-bounded fresh tails that preserve the newest message and complete tool-call/result groups; dry-run-first historical tool-output backfill with guarded rollback; bounded active-session externalized-payload search with strict ownership and recoverability checks; and bounded atomic threshold full sweeps with one final active-context publication. (#380, #381, #382, #413)
- Shipped the merged #413 recall and temporal surface: `lcm_recall`, `lcm_recent`, and `lcm_load_session`; semantic and hybrid retrieval over summaries and message chunks; temporal rollups with bounded fallback; optional proactive recall; and the corresponding benchmark and reproduction documentation.
- Release boundary: stock installs keep large-output externalization, active-replay stubbing, embeddings, temporal rollups, proactive recall, and threshold full sweeps disabled by default. Payload search requires explicit `content_scope`; historical backfill remains an operator-invoked, dry-run-first command. Committed benchmark results are directional evidence under their documented model and harness, not a universal provider-parity claim. This release does not include the later work tracked in #423, #434, or #436.

## v0.19.0 - 2026-07-07

Release focus: data-safety hardening, operator diagnostics, import tooling, benchmarking, and the WS5 engine decomposition.

- Hardened lossless storage and replay boundaries: GC tombstones preserve surrounding text, ingest failures surface in status/doctor, ignored-message drops are counted, persisted Hermes tool outputs and redacted durable retries replay losslessly, and auxiliary bypass/session fallback edge cases are covered. (#298, #308, #310, #312, #313)
- Strengthened storage and downgrade safety with serialized lifecycle/DAG writes, monotonic frontiers, path-contained externalized payloads, ReDoS-safe redaction, wrapped-base64 handling, a summary spend guard, and a schema-too-new open guard. (#300, #301, #302)
- Added operator and migration surfaces: read-only `lcm_inspect`, JSONL session export import, compression no-op status, compaction telemetry, benchmark-backed preset validation, and steady-state hot-path benchmarks. (#295, #303, #306, #307, #309, #320)
- Added CI-backed ruff linting and release/validation-friendly tooling updates, including follow-up JSONL import hardening and metadata JSON access through `MessageStore`. (#314, #315, #316)
- Began and documented the behaviour-preserving WS5 decomposition of the ~9k-line `engine.py`: stateful method clusters became `*Mixin` classes (`compaction.py`, `reconcile.py`, `aux_session.py`, `placeholder_ledger.py`) mixed back into `LCMEngine`, and pure/helper groups became plain modules (`engine_registry.py`, `codex_routing.py`, `sqlite_util.py`, `runtime_identity.py`, `message_analysis.py`). (#323, #324, #325, #326, #327, #328, #329, #330, #331, #332, #333, #334, #335, #336, #337, #338, #339)

## v0.18.1 - 2026-06-30

Release focus: compaction privacy, clone/hook integrity, doctor signal accuracy, and model-context safety.

- Excluded ignored backlog and stripped injected context before compaction, preventing ignored or synthetic context from entering LCM summaries. (#283, #282)
- Preserved Discord lane metadata, active LCM clone resolution, and context metadata through cloned engines and post hooks. (#292, #293, #289)
- Hardened runtime identity, raw tool call integrity refs, payload integrity checks, and doctor path/lifecycle diagnostics. (#281, #278, #279, #291, #273, #280)
- Updated Codex OAuth effective context window safety defaults. (#274, #276)
- Completed focus-topic demotion behavior and preserved raw session ownership across compression rollover. (#268, #269)
- Refreshed operator docs, community-health files, and release-validation guidance. (#272)

## v0.18.0 - 2026-06-18

Release focus: retrieval depth, durability, status provenance, and long-session correctness.

- Added recursive evidence support for `lcm_expand_query`, improving synthesized answers from expanded LCM context. (#266)
- Hardened externalized payload durability. (#265)
- Avoided duplicate ingest protection work on hot paths. (#262)
- Aggregated DAG status stats for cheaper health surfaces. (#264)
- Preserved source lineage after long sessions. (#263)
- Surfaced LCM config provenance in runtime status. (#261)
- Fixed per-turn ingest for WebUI sessions and batch timestamp deduplication. (#260)

## v0.17.0 - 2026-06-14

Release focus: automatic focus-topic derivation and lifecycle hygiene.

- Added auto-derived focus topics during compression.
- Added empty lifecycle-row garbage collection to prevent unbounded accumulation. (#256)
- Improved runtime context indicators.

## v0.16.x - 2026-06

Release focus: engine isolation, WAL durability, database-path clarity, and startup cost control.

- Isolated LCM engine state per agent. (#247)
- Preferred bound sessions on sibling chains when the host has zero DAG.
- Tuned compaction defaults and clarified context-threshold ownership. (#245)
- Clarified `LCM_DATABASE_PATH` override behavior. (#249)
- Hardened WAL durability and graceful-close checkpoints. (#237)
- Throttled startup FTS integrity checks to reduce launch time. (#236)

## Links

- GitHub Releases: https://github.com/stephenschoettler/hermes-lcm/releases
- Release workflow: [`.github/workflows/release.yml`](.github/workflows/release.yml)
- Validation expectations: [`CONTRIBUTING.md`](CONTRIBUTING.md)
