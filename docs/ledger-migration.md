# From Hermes LCM Ledger to one Mnemonikon archive

This procedure builds a **new** private service profile called `personal` from
one Hermes archive. It also works for an empty Hermes installation. You can
[replace just the plugin](../README.md#migrate-from-hermes-lcm-ledger) and stop
there if you want to keep Hermes independent.

Use this route only if it is appropriate to share **all historical user and
assistant rows** with every client of this profile. That includes older gateway
sessions. A historical archive lacks the admission records needed to reconstruct
today's sharing policy. Tool output and summaries remain available to native LCM.

Once the shared profile has passed the migration checks, [preview historical
duplicates](../README.md#check-for-historical-duplicates) before discarding
the migration backup. The migration itself retains the original rows.

## 1. Check the starting point

- Use Python 3.14 and the [release source files](../README.md#get-the-source-files)
  matching the installed Hermes plugin. The examples use macOS, the default
  Hermes home and the standard database and payload paths. Resolve any custom
  paths, profile selection, externalization settings and environment overrides
  first. Preserve the old index until the migration is verified.
- **Already using Mnemonikon with Codex?** Stop here if the target has ever
  accepted messages. A fresh archive ID would invalidate existing references.
  If the service already reports `"unified": true`, it is already bound.
  For an existing packed seed plus Codex receipts, see
  [the two-archive procedure](mnemonikon.md#consolidating-a-full-private-profile).
  Divergent native histories or copied Hermes receipts need a separate review.
- Finish active work, close Hermes CLI and Desktop, stop the gateway with
  `hermes gateway stop` if running, and stop any other writers or indexers.
  Keep them stopped through the switch. Record a known `store_id`, a summary
  and an externalized reference for later testing if available.
- Back up the active configuration, plugin revision, SQLite archive and
  matching `lcm-large-outputs/` together. Use SQLite's backup API for the
  database. Retain the old plugin and model files until verification. Check
  free space for the backup, staging copy, destination and conversion work.
  Keep these private and outside the checkout.
- Install Mnemonikon in Hermes, with Ledger disabled, following the
  [plugin instructions](../README.md#install-in-hermes). Keep the gateway
  and chat clients stopped.
  For a rehearsal, use an isolated OS account or a temporary `HOME`
  containing a copy under `$HOME/.hermes`. Setting just `HERMES_HOME` does
  not redirect the Python examples. Never run the rehearsal on the live database.

## 2. Prepare and verify a new profile

Run this from `~/GitHub`. It writes the new profile and an **inactive**
binding under its own private home. The original database is opened
read-only. Use the default profile under the current OS user's home.
A missing database aborts by default. Change `empty = False` to `True` only for
a genuinely new installation without an archive. If installing the plugin
already created an empty database, leave the default unchanged. An existing empty
directory at the destination also stops the procedure.

```bash
cd "$HOME/GitHub"
umask 077
python3.14 -B - <<'PY'
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import shutil
import sqlite3

from mnemonikon.archive_items import ArchiveItems
from mnemonikon.consolidation import consolidate
from mnemonikon.core import MemoryCore
from mnemonikon.db_bootstrap import ensure_chunk_tables, ensure_embedding_tables
from mnemonikon.packed_archive import is_packed
from mnemonikon.scripts.pack_archive import convert
from mnemonikon.unified import check_profile

empty = False
host = Path.home() / ".hermes"
root = Path.home() / ".mnemonikon"
target = root / "profiles" / "personal"
source = host / "lcm.db"
payloads = host / "lcm-large-outputs"
binding = host / "mnemonikon-archive.json"
if binding.exists() or binding.is_symlink() or source.is_symlink() or payloads.is_symlink():
    raise SystemExit("Check the existing binding and storage paths first")
if empty:
    if source.exists() or payloads.exists():
        raise SystemExit("Existing Hermes data found")
elif not source.is_file():
    raise SystemExit("Missing Hermes archive")
for folder in (root, target.parent):
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise SystemExit("Use private profile directories")
target.mkdir(mode=0o700)

def snapshot(src, dst):
    with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as reader, \
         closing(sqlite3.connect(dst)) as writer:
        reader.backup(writer, pages=4096)

with TemporaryDirectory(dir=root) as work:
    stage = Path(work)
    db = stage / "lcm.db"
    if not empty:
        snapshot(source, db)
    copies = stage / "lcm-large-outputs"
    if payloads.exists():
        if any(f.is_symlink() or not f.is_file() for f in payloads.iterdir()):
            raise SystemExit("Inspect unexpected payload entries")
        shutil.copytree(payloads, copies)
    else:
        copies.mkdir()
    with MemoryCore(stage) as core:
        with core._storage.messages.write_transaction() as conn:
            if conn.execute("SELECT 1 FROM metadata WHERE key='mnemonikon_archive_id'").fetchone():
                raise SystemExit("Existing Mnemonikon profile, preserve its identity")
            ensure_embedding_tables(conn)
            ensure_chunk_tables(conn)
            packed = is_packed(conn)
    if not packed:
        converted = stage / "packed.db"
        convert(db, converted)
        stage = stage / "packed"
        stage.mkdir()
        db = stage / "lcm.db"
        converted.rename(db)
        copies = copies.rename(stage / "lcm-large-outputs")
    with MemoryCore(stage) as core:
        identity = ArchiveItems(core).archive_id
        conn = core._storage.messages.connection
        boundary = conn.execute("SELECT coalesce(max(store_id),0) FROM messages").fetchone()[0]
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("SQLite check failed")
    snapshot(db, target / "lcm.db")
    shutil.copytree(copies, target / "lcm-large-outputs")
    count = consolidate(stage, target, identity)
    (target / "archive-id").write_text(identity + "\n")
    check_profile(target, identity)
    with (target / "binding.json").open("x") as out:
        json.dump({"directory": str(target), "archive_id": identity}, out)
    print("Historical user and assistant rows", count)
    print("desktop_sync_after", boundary)
    print("Archive ID", identity)
PY
```

If a check fails, keep the old profile active. Quarantine the incomplete
destination before retrying. Do not remove the identity checks or reuse a
partially written destination. If the original database references missing
payloads, a copy cannot restore them. Verify known external references against
your backup.

## 3. Check the index before switching Hermes

The copy preserves the Ledger embedding profiles. Packing the database
does not convert vectors. Keep the **original** Hermes archive in place,
all writers stopped and the binding inactive during this step.

- **Full text only** — leave `embeddings_enabled` and `embedding_auto_index`
  off in Hermes, remove any E5 overrides and omit `--qwen-home`. Continue
  with step 4. You can migrate the shared index later.
- **Local semantic search** — [install the Qwen worker](local-qwen.md#install-the-worker)
  or verify an existing installation. [Inspect the copied profiles](local-qwen.md#check-a-shared-index)
  in `~/.mnemonikon/profiles/personal`. With two active E5 profiles, run
  [prepare and activate](local-qwen.md#migrate-a-service-managed-e5-profile)
  on this copy before starting the service. With no existing index, skip
  both commands. Stop for incomplete or mixed profiles. Do not run
  `/lcm embed warmup` on the shared copy.

For Qwen, test the target from the checkout parent in a dedicated terminal.
Use the same profile and Python interpreter as the migration. Keep Codex
and Hermes clients disconnected and deletion tracking off.

```bash
cd "$HOME/GitHub"
python3.14 -B -m mnemonikon.service serve --profile personal --ledger-history --qwen-home "$HOME/.mnemonikon"
```

In another terminal [check status](../README.md#check-the-service).
Verify the printed archive ID, `"unified": true`, `"embeddings": "local-qwen"`
and `"embedding_backend": "mlx"`. A new index fills in the background.
Check a known eligible historical message with semantic search and fetch
its original if available. Stop this test service with Ctrl-C before
continuing. If a check fails, leave the original archive and binding alone.
For native Hermes semantic retrieval, apply the [Qwen settings](local-qwen.md#hermes-settings)
before restarting Hermes.

## 4. Activate the binding

Keep the printed boundary. Enter it as the integer `desktop_sync_after` in
the [Hermes settings](../README.md#connect-hermes-to-the-service). This is
the last ID already covered by the migration. Keep `profile: personal` and
leave explicit database and external payload path overrides unset.

While writers are stopped, move the old `lcm.db`, its `-wal` and `-shm`
companions if present, and `lcm-large-outputs/` together to a private rollback
directory outside the active profile. Keep `state.db` in place.
Install the binding only after checking the printed results. The exclusive
create below refuses to overwrite an existing binding.

```bash
cd "$HOME/GitHub"
python3.14 -B - <<'PY'
from pathlib import Path
import json
import os
from mnemonikon.unified import binding, check_profile

os.umask(0o077)
host = Path.home() / ".hermes"
target = Path.home() / ".mnemonikon/profiles/personal"
data = json.loads((target / "binding.json").read_text())
if data["directory"] != str(target) or any((host / name).exists() for name in
        ("lcm.db", "lcm.db-wal", "lcm.db-shm", "lcm-large-outputs")):
    raise SystemExit("Check target and set aside the old archive first")
check_profile(target, data["archive_id"])
with (host / "mnemonikon-archive.json").open("x") as out:
    json.dump(data, out)
print(binding(host))
PY
```

Update monitors and backups to use the directory in this binding. Keep
the profile's `archive-id`, Hermes binding, database, external files and
private pending queues together in your recovery plan. Do not symlink the
database. SQLite needs one canonical path for its WAL and locks.

## 5. Verify before accepting new work

1. For Qwen, restart the service with the command from step 3. For full
   text alone, use the [shared archive command](../README.md#one-shared-archive).
   Keep `--ledger-history` and the selected model options in the LaunchAgent.
   Leave automatic deletion off during rehearsal.
2. Check that `status` returns the printed archive ID, `"unified": true` and
   matching `messages` and `fts_rows`. With Qwen, check the backend again
   and monitor `pending_messages`. Zero means the message cursor has caught
   up. Tool output and other excluded rows need no conversation vector.
3. If you have not configured the Codex tools yet, follow
   [the MCP step](../README.md#1-enable-the-two-memory-tools) for the read
   test. Fetch a known historical message if available. Keep automatic
   delivery disabled until activation is verified.
4. Start the gateway with `hermes gateway start` if it was previously running.
   In a fresh local session check `lcm_status`, `lcm_doctor` and `lcm_expand`
   on the recorded examples. Check that no new `~/.hermes/lcm.db` appears.
5. [Connect Codex](../README.md#install-in-codex) and run the two-way test
   before importing older chats. After acceptance, remove the disabled
   Ledger plugin, obsolete monitors and redundant working copies, including
   the private Qwen migration cache. It does not track later deletions. Keep a
   tested backup according to your retention policy.

**Rollback before new writes.** Stop all writers. Set the binding aside,
restore the old archive and payloads at their original paths, restore the
previous plugin and configuration, and restart the original clients.
Keep the new profile isolated. **After new writes**, first preserve both
states and reconcile new turns and deletions. Restoring an older snapshot
alone can discard messages or bring back deleted material.
