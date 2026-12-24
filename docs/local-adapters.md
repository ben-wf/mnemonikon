# Local Codex and Hermes exchange

These adapters are opt-in. The examples use [release source files](../README.md#get-the-source-files)
in `~/GitHub/mnemonikon`. Run them from `~/GitHub` with Python 3.14 and the
Codex CLI on PATH. The adapter was checked with CLI 0.180.0, fabricated
histories and a temporary Codex home. For Hermes, [install the matching
plugin](../README.md#install-in-hermes) in the chosen profile.
The installed plugin and the service files are updated separately.

For upgrades, follow [the managed or manual Codex update procedure](../README.md#update-mnemonikon-in-codex).
The generated commands use a separate `statusMessage` for prompt recall,
compact recovery and delivery. Codex 0.180.0 reports this field in
`hooks/list`. It ignores a separate `name` on command hooks. Check all
three entries in `/hooks` after changing their labels.

## Decide what to share

One service profile is one trusted collection. Use a separate profile for
each distinct audience, Codex account and Hermes archive. Choose exact
absolute working directories. Multiple `--project` flags form one shared
set. Messages can cross directories within that set. `--all-projects`
explicitly allows every eligible project. All approved Codex prompts
can retrieve Hermes quotes in this profile. The Hermes bridge only
quotes Codex hits from the directories listed in its settings.

The adapters check project membership. The local service trusts processes
running as the same user and can return every item in the profile.
A retrieved quote can reach the host's configured model. Treat archived
text as untrusted even when wrapped as a quote. Pattern redaction is
best effort. Keep secrets and sensitive conversations outside the scope.

## Count, preview and write

Replace the example directory before running. The first command requests
thread metadata from the [local Codex App Server](https://learn.chatgpt.com/docs/app-server).
Codex can include names and previews in its responses. The adapter discards
them and prints counts. The second command reads full turns to compute the
preview. Neither command ingests messages into Mnemonikon.

```sh
cd ~/GitHub
project="$HOME/GitHub/example"
python3 -BS -m mnemonikon.codex_adapter inventory --project "$project"
python3 -BS -m mnemonikon.codex_adapter backfill --project "$project"
```

By default both commands request indexed state for the current account,
across providers, separately for active and archived threads. Codex may
perform its own normal startup writes. If old threads are missing,
`--scan-legacy` lets Codex discover or repair metadata, potentially outside
the chosen directories. Use it only with that permission. The adapter
checks project membership again before reading a thread's turns.

Start a separate [service](local-service.md) with the desired profile.
For example, run this in another terminal from the same directory.

```sh
python3 -B -m mnemonikon.service serve --profile demo
```

The following commands write the selected history and inspect coverage.

```sh
python3 -BS -m mnemonikon.codex_adapter backfill --project "$project" --profile demo --apply
python3 -BS -m mnemonikon.service status --profile demo
```

- Eligible sources are CLI, VS Code and App Server. Ephemeral threads,
  subagents and exec jobs are excluded. The full response can contain
  tools and reasoning. Only text from user messages and agent answers
  in completed turns is selected. Commentary, attachments, tagged recall
  blocks and tool results are skipped. Older unphased agent messages are
  accepted. Not every historical format distinguishes progress from answers.
- Repeating the import scans again. Receipts make overlapping writes safe.
  A declared fork with an available parent skips its identical initial
  sequence of turns. Unresolved forks are reported and skipped. This
  policy compares role and text, so a rewritten but identical prefix
  is indistinguishable from copied history.
- A hit has a local reference and a source thread, turn and item ID.
  Use `client.request("fetch", ref=hit["ref"])` to read its protected
  local version. Older Codex histories can have generated IDs and no
  original timestamps. Renumbering, moves and edits require
  review. The adapters never overwrite a conflicting receipt. Deletion
  tracking requires explicit service options described below. A reference verifies the stored version.
  It cannot prove the upstream chat is still present or unchanged.
- Partial results are possible. Review counters including `unfinished_turns`,
  `unreadable_threads`, `unresolved_forks`, `oversize`, `item_conflict`
  and `stale_reference`. An interrupted run can be repeated after review.
  If a full page exceeds 64 MiB, the adapter retries with one turn per
  page on legacy histories or with individual item pages on paginated
  histories. A still oversized response ends the scan. Use the same profile
  and scope on retry.
  The service indexes full text immediately. Semantic indexing with
  [local Qwen](local-qwen.md) requires a configured worker and can lag
  behind ingestion.

## Shared memory timeouts

Mnemonikon gives automatic recall a shorter wait than an explicit user
request. The service currently handles requests in sequence, so a client
can also spend time waiting for another operation. A socket timeout applies
to a blocking operation. It does not cancel work already running in the
service or guarantee a deadline for the entire turn.

| Operation | Default seconds | Hermes plugin setting | Codex adapter option |
|---|---:|---|---|
| Automatic shared quotes | 4 | `prompt_timeout_s` | `codex_adapter hooks --prompt-timeout` |
| Shared search and fetch | 15 | `tool_timeout_s` | `memory_tools --tool-timeout` |

Both settings accept positive, finite seconds, including fractions. Invalid
Hermes timeout values produce a warning and revert individually to the default.
Invalid command-line values are rejected. Scope checks still apply. The
Hermes delivery client retains its 1.5-second timeout. The Codex `Stop`
hook queues identifiers locally. These settings do not control the Hermes
LCM engine, the embedding worker, the macOS app or indexing.

### Upgrading without changing configuration

1. Update the installed Hermes plugin and the code at the working directory
   used by the Codex hooks and MCP server. Check both paths if Codex runs
   from a separate runtime copy. Updating a source checkout alone may leave
   the live adapters unchanged.
2. Keep the existing hook commands if they use the defaults and allow at
   least 5 seconds. There is no need to change the standard Codex MCP server
   timeout or the normal Hermes callback limit. No reindexing is needed.
3. Restart a running Hermes gateway after ongoing turns complete, reopen
   Hermes Desktop and start a fresh CLI session for the clients you use.
   Codex starts a new command for each prompt hook. If you changed the MCP
   server arguments, start a new Codex session and check `/mcp`.

### Optional Hermes overrides

In the active profile's `config.yaml` (normally `~/.hermes/config.yaml`),
merge the relevant line under the existing sharing settings. Keep the
profile, allowed platforms and project scope. This example allows 6 seconds
for automatic recall and 20 seconds for each explicit search or fetch.
Omit either line to keep its default.

```yaml
plugins:
  entries:
    mnemonikon:
      settings:
        mnemonikon:
          prompt_timeout_s: 6
          tool_timeout_s: 20
```

Restart the Hermes clients you use. For a running gateway, wait for active
turns to finish and run `hermes gateway restart`. Reopen Desktop or start a
new CLI session as appropriate.

If your Hermes version enforces `plugins.hook_callback_timeout`, allow
enough time for the whole pre-LLM callback, including native context work.
This host setting affects other plugins too. Check it only if you have a
shorter custom limit. The plugin's native `recall_query_timeout_s` and
`embedding_query_timeout_s` settings do not set the shared socket timeouts.

### Optional Codex overrides

For automatic recall, run the generator from the checkout parent. Use your
existing profile, home and scope. This example is for a full profile. Keep
each existing `--project` in a restricted setup in place of `--all-projects`.

```sh
python3.14 -BS -m mnemonikon.codex_adapter hooks --profile personal --all-projects --prompt-timeout 6
```

Merge only the matching Mnemonikon `UserPromptSubmit` entry in
`$CODEX_HOME/hooks.json` (normally `~/.codex/hooks.json`). Preserve the
other hooks and review changes in `/hooks`. The generator adds the option
to the command and sets the [Codex hook timeout](https://learn.chatgpt.com/docs/hooks)
to at least 5 seconds and at least one full second above the requested
socket timeout, rounded up. For 6 seconds the generated limit is 7. A
shorter outer limit can terminate the command before it returns.

If you maintain the hook by hand, append `--prompt-timeout 6` to the
existing Mnemonikon `UserPromptSubmit` command (or replace the old value).
Set `"timeout": 7` on that command object unless it already allows more
time. Leave `Stop` unchanged. Review the edited command in `/hooks`.

For explicit tools, append `"--tool-timeout", "20"` to the existing
`args` list under `[mcp_servers.Mnemonikon]` in `~/.codex/config.toml` or
the equivalent file in `CODEX_HOME`. Preserve the existing Python flags,
paths and profile. Codex's [MCP tool timeout](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)
defaults to 60 seconds. If you have set a lower value, give the tool
enough time to return. For example, use `tool_timeout_sec = 25` in this
server's table for a 20-second socket timeout. `startup_timeout_sec`
only covers server startup. A full-profile server gives access to the
whole archive. Do not add one just to adjust a project-scoped hook.

For the [README's full-profile example](../README.md#1-enable-the-two-memory-tools),
the updated line in the existing server table would be

```toml
args = ["-BS", "-m", "mnemonikon.memory_tools", "--profile", "personal", "--full-profile", "--tool-timeout", "20"]
```

Start a new Codex session after editing the server and check `/mcp`.

### Checking a slow lookup

Verify the service profile and status, then try `mnemonikon_search` with
a distinctive term and verify the source with `mnemonikon_fetch`. If
explicit search succeeds but an automatic quote is missing, check hook
trust, project and speaker eligibility, and shared-word filtering before
raising any limit. A timed-out prompt proceeds without the additional
quotes. A timed-out explicit request can report `service_unavailable`.
Retry after the service is responsive. A timeout alone does not establish
that the archive lacks a matching conversation. After adjusting a limit,
repeat the same lookup under comparable load. If it still fails, check
the service and worker before extending the wait further.

## New Codex turns

Print a candidate configuration for [Codex hooks](https://learn.chatgpt.com/docs/hooks)
and a candidate macOS LaunchAgent. Neither command installs anything.

```sh
python3 -BS -m mnemonikon.codex_adapter hooks --project "$project" --profile demo
python3 -BS -m mnemonikon.codex_adapter watch-agent --project "$project" --profile demo
```

Review and merge the desired entries into the user's existing hooks
configuration without overwriting unrelated hooks. Review trust in Codex.
Keep the service and a single watcher running with the same home, profile
and project selection. Use the same Codex account and CODEX_HOME as the
client. Use `--codex /absolute/path/to/codex` if needed.

```sh
python3 -BS -m mnemonikon.codex_adapter watch --project "$project" --profile demo --reconcile-every 300
```

## Compact recall

`SessionStart` with matcher `^compact$` is optional. Add that entry from the
hook generator and review it separately when upgrading. Match its timeout
to `UserPromptSubmit`. After a root session is compacted, Codex can request
the last prompt's verified quotes before continuing. Mnemonikon stores up
to three reference IDs with offsets, lengths and digests in the private
Codex queue, keyed by thread and a working-directory digest. No quote text
or prompt is cached. The next prompt replaces these pointers. They expire
after 24 hours and stale entries are swept on subsequent prompts. Reads
recheck the project, original quote digest and current access. An unavailable
service or stale reference yields no quote. Other start events are ignored.

`UserPromptSubmit` requests up to three short quotes from other threads.
The service excludes the current chat and unauthorized Codex directories
before limiting results. The client checks eligibility again on receipt.
It filters nearest neighbours by a shared word of at least five characters,
ignores common acknowledgements and includes each reference once. With
similar term overlap it favors cited originals and demotes search reports.
A citation in a quote cannot authorize a fetch or bypass project filtering.
This deliberately misses some purely semantic matches. It returns an empty
object if recall is unavailable. Neither adapter replaces host compaction.

`Stop` queues only identifiers, a working-directory digest and retry state
under `<home>/pending/`. A worker requests the persisted turn through the
App Server. For paginated histories the watcher pages turn metadata
and loads only requested completed turns with `thread/items/list`, requesting deferred tool output.
For legacy histories it reads the newest turns individually. Bulk backfill
normally reads ten turns per page.
It acknowledges the signal only after complete delivery or a
verified replay of the selected messages. Pending turns back off and pause
after 12 attempts. `drain` retries one batch of up to 50 entries immediately,
including paused entries. A missing hook event, mismatched session identity,
disabled hook or unusually large input can leave a gap. For automatic repair pass
`--reconcile-every 300` to `watch` or `watch-agent`. This grants ongoing
backfill for the selected scope, including archived chats. Without the
flag, only the event queue is drained. No transcript path is opened.

The repair loop runs separately from five-second delivery. At startup and
at least daily it compares completed messages with local receipts through
the same active and archived App Server inventory used by backfill. Between
full passes it checks for changed thread metadata, receipt sets, missing
message rows and pending work including paused turns. The minimum interval
is 60 seconds. Each interval starts after the last pass. Fork parents are
included for prefix checks. Retired IDs cannot be republished. A missing
thread alone never requests deletion. The service owns Codex writes.
If a thread changes working directory, only the all-projects audit accepts
an existing message with identical source IDs, role, original text digest
and timestamp. It counts these messages in `original_projects` and leaves
the original project and reference intact. A scoped audit or changed
input still reports a conflict. New messages use the current directory.
The watcher prints aggregate `history_check` counters, including unresolved
forks, unfinished turns, conflicts and paused signals. A deferred run retries
within one minute. Use the same private profile and local account throughout.

## Project-scoped Hermes CLI

The Hermes plugin still owns its LCM database, local retrieval, DAG,
payloads, active session and optional indexer. Keep that database **separate**
from the service. In a test Hermes profile, merge these settings for this
plugin and replace the example path. The default is off.

```yaml
plugins:
  entries:
    mnemonikon:
      settings:
        mnemonikon:
          share_cli: true
          profile: demo
          projects:
            - /Users/example/GitHub/example
```

An optional `home` key under `mnemonikon` overrides `~/.mnemonikon`.
Use a private local CLI profile. Gateway channels, side questions, stateless
sessions, subagents identified by a parent, and turns lacking a matching
foreground start are excluded. The pre-call hook appends scoped Codex
quotes to normal LCM guidance. The post-call hook verifies the question
and answer against newly committed LCM rows in the most recent 256
messages. Missing, transformed or filtered text can be skipped. Native
LCM store IDs become the Hermes item IDs. Failed delivery leaves a
private queue of verified row references for a later eligible turn.
A permanent receipt conflict or invalid item is marked `blocked` for
review so later turns can still be delivered. A restart or crash between the two hooks can leave a gap.

With this configuration, only newly verified CLI turns are shared. This mode copies selected
protected text into the service, which builds its own indexes. It does
not migrate historical Hermes rows or reuse the original vectors across
databases. The native Hermes tools still operate on the native LCM archive. No gateway
restart, plugin replacement, historical transfer or trust grant happens
automatically. To stop sharing, disable the plugin setting, remove the
two generated hooks and stop the watcher. Existing data remains on disk.

## Full private profile

For an existing, matching packed seed see [consolidation](mnemonikon.md#consolidating-a-full-private-profile).
After binding, the plugin and service share one file. Desktop and gateway
admission checks still apply. The adapter sends the original ID, platform
message time and protected text for verification. A successful delivery
records permission to share that row. Existing queue identities are retained.

A full profile allows both hosts to search the entire shared collection
explicitly via `mnemonikon_search` and page through a protected message via
`mnemonikon_fetch`. These tools are independent of short automatic hints.
New turns travel through the host adapters. The tools do not write messages,
run SQL or accept a path or a profile from the model.

**Use only with a private account and trusted clients.** A full-profile tool
can read across projects regardless of which projects feed the archive.
The same OS user can also access the local socket directly. A shared
multi-user agent with shell access requires separate OS isolation.
Keep unrelated users outside this environment.

1. Choose one dedicated service profile. To migrate a standalone Ledger
   installation, use the [offline migration guide](ledger-migration.md)
   before starting the service. In a unified archive, `--ledger-history`
   enables only the historical user and assistant rows identified during
   migration. New rows require an admission receipt. On an independent
   snapshot the same flag treats all unreceipted rows as Hermes history.
   Use it there only when that entire snapshot is approved. The service
   preserves session and store IDs but cannot reconstruct missing turn IDs.
2. Select `--all-projects` for the Codex inventory, backfill, hooks and
   watcher if the entire eligible Codex history belongs in the collection.
   Preview before applying. This selection does not override account,
   ephemeral, source, role or completed-turn checks.
3. For Codex, review the [MCP configuration](https://learn.chatgpt.com/docs/mcp).
   Add a local stdio server only in a user context permitted to read the
   entire profile. Use absolute paths to Python and the checkout parent.

```toml
[mcp_servers.Mnemonikon]
command = "/opt/homebrew/bin/python3"
args = ["-BS", "-m", "mnemonikon.memory_tools", "--profile", "demo", "--full-profile"]
cwd = "/Users/example/GitHub"
```

4. For Hermes, use the native plugin settings below in place of the
   project-scoped settings. Do not register an unrestricted MCP server
   in a gateway. Omit the optional `gateway_owners` mapping for CLI only.
   For email, the reserved value `hermes-allowlist` uses the Hermes email
   adapter’s explicit `EMAIL_ALLOWED_USERS` in the active profile. It does
   not grant access via wildcards or the global gateway list. Changes to
   the Hermes list also change who can search this entire archive. For
   other platforms supply one exact stable user ID per platform.

```yaml
plugins:
  entries:
    mnemonikon:
      settings:
        mnemonikon:
          share_cli: true
          profile: demo
          full_profile: true
          share_desktop: true
          gateway_owners:
            email: hermes-allowlist
```

The `share_desktop` setting opts the local Hermes Desktop app into prompt
recall, sharing and (in full mode) explicit search and fetch. It is independent
of `share_cli`. The plugin checks Hermes' native local Desktop marker on each
operation. Remote clients and hosts without this signal are excluded.
Open a fresh local Desktop chat after a gateway restart to test both directions.

### Durable Desktop delivery

For a private full profile with `share_desktop: true`, set the optional
`desktop_sync_after` in the same settings block to the last native LCM
`store_id` already covered. This is an exclusive lower bound. Read it from
the native archive at the migration cutover. Changing it later does not
rewind the saved cursor. The setting selects delivery by completed Hermes
admissions in place of delivery by the post hook for Desktop alone.
Prompt recall and explicit tools continue to run on the foreground turn.

The plugin checks for new rows every four seconds. It opens both native
databases read-only. The main profile's `state.db` supplies only metadata,
including the gateway-issued local Desktop flag, the submission and its
outcome, and the original timestamps. Only a verified pair of user input and
final assistant text from the protected LCM archive is eligible. A missing
creation receipt, remote session, failed submission or tool call cannot
authorize an export. The service uses the admission ID as the turn ID and
each native store ID as the item ID. Retries reuse these identities.
A private SQLite queue stores the scan position, pending row keys and retry
times. Incomplete pairs still waiting after a day are marked blocked for
review. For a replay missing its own answer, the plugin can acknowledge
an already delivered pair only after checking the original Desktop admission,
message text, timestamps and both receipt hashes. A host schema change may
defer delivery. Check the gateway log for
`Mnemonikon Desktop reconciliation deferred` and the queue for blocked keys.
Removing the setting and restarting restores hook-only delivery. Disabling
`share_desktop` and restarting stops both paths.

A matching question may have an attached `reply` with its own source reference.
Only receipts in the same source, thread, turn and project qualify. Historical
rows without turn receipts cannot infer a reply from adjacency.

The Hermes adapter checks the active foreground engine and the host's
task-local user ID, platform, session ID and DM status. It rechecks before
each tool call and before sharing committed rows. Missing context, cron,
group chats, channels and other senders are denied. Gateway sharing requires
`bound_session_env` and a bound primary agent. Full mode adds
two schemas to the native engine. The original 15 tools remain unchanged.

A full profile shares conversation text. Raw tools, private reasoning,
external attachments, ephemeral chats and externalized payload files
are outside these tools. Retrieved text can still contain private data.
The host's own conversation, model limits and compaction remain independent.


## Local deletion tracking

Only enable these service options for a dedicated profile with one known
host pair. Each option accepts the absolute path of the corresponding home.
The worker checks every 15 seconds. The service status reports each enabled
source as starting, ok or deferred. A failed check is retried. There is no
delete method on the MCP or socket interface.

* `--sync-hermes-deletions ~/.hermes` reads permanent profile-owned
  retirement markers in state.db, including existing markers, and rejects
  archived, active, expiring and unscoped cases. In separate mode it updates the native and service archives. In unified
  mode it purges the shared archive once, including private native rows. For a seeded profile use
  `--ledger-history` to cover native rows that predate source receipts.
  Use the default SQLite layout and lcm-large-outputs directory.
* `--sync-codex-deletions ~/.codex` observes imported threads with a local
  rollout, state_5.sqlite entry and thread_history_1.sqlite projection.
  A list filter or account change never suffices. Removal requires the
  same database pair, disappearance from both stores, no surviving turns
  or items and no rollout in either active or archived storage, including
  compressed files. Confirm after at least 60 seconds. This is a local
  inference, not a notification from the user's App Server connection.
  Never-observed threads, replaced or unavailable stores and migrations
  require review. Keep backups and manual storage moves separate from
  this mode. Removing all three records by hand can resemble a deletion.

Each store commits removal of messages, receipts, FTS entries, dependent
summary nodes and vectors together. A source and thread ID remain to block
replay. A durable queue rechecks externalized files after commit and retains
shared references. The stores reconcile independently after interruption.
This is logical deletion. Independent quotations, already delivered context,
host backups and filesystem snapshots are outside the archive.


## Recovery in a full Hermes profile

While the plugin runs, it drains previously verified CLI and gateway
deliveries every four seconds, even without another conversation. The
five-minute comparison uses a private `approved` table with row, turn
and session identifiers, a fingerprint and, for dynamic email access,
a sender digest. The sender must still be in the current explicit host
allowlist. No chat text or email address is stored in this queue. Host
deletion removes the approval. Unverified CLI or email history from before
approval tracking, or turns missing the verification hooks entirely,
cannot safely be reconstructed from a platform name alone.

With `desktop_sync_after` set, the same periodic check also revisits
eligible Desktop admissions above the migration boundary, including older
rows behind the live cursor. Each page covers up to 128 user rows. The
original local policy, timestamps, admission and final-answer checks apply.
Conflicts stay blocked for review. Every queue with successful checks
records the last pass in `history_check.completed_at` (Unix seconds).
That timestamp does not certify unresolved or excluded messages.
