# Installing Mnemonikon

Hermes loads the directory plugin through `plugin.yaml` and
`register(ctx)` in the adjacent `__init__.py`. The metadata-only
`pyproject.toml` lets the Hermes package manager resolve the checkout.
The core archive and full-text search use SQLite. Optional retrieval
dependencies and the supported host range are documented in
[the dependency contract](../dependency-contract.json).

For the published version, [install directly from GitHub](../README.md#install-in-hermes).
Hermes checks out the pinned commit itself. The [service and Codex
adapters](../README.md#get-the-source-files) also work from the extracted
release ZIP.

To install a reviewed local Git commit instead, run this from the checkout
root. The command needs Git history and excludes uncommitted changes.

```bash
hermes plugins install "file://$(pwd -P)" --ref "$(git rev-parse HEAD)" --enable
```

After installation, [select the context engine and verify the profile](../README.md#install-in-hermes).
For development, `./scripts/install.sh` links this checkout and its skill into
the selected profile. Use just one installation method per profile.

When replacing another LCM plugin, stop all writers and take a consistent backup
of the profile database and its external payload directory. Replace
the previous plugin name in `plugins.enabled` with `mnemonikon`. Carry over any
compatible plugin settings and update monitoring that checks the plugin name.
Follow the [Ledger migration guide](ledger-migration.md) before sharing an existing archive.
Keep `context.engine: lcm`, the existing `lcm:` settings, database and payload
paths. Enable only one LCM implementation in a profile. To roll back, stop
writers, restore the previous config and plugin, and restore the backup if the
archive was damaged. Restoring an old snapshot discards later turns.
