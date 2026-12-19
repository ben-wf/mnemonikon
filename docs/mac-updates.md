# Signed updates on macOS

[Set up the updater](../README.md#automatic-updates-on-macos) once per Mac
user. It supports a single managed runtime with one profile, a service
and a Codex watcher. A separate LaunchAgent checks for releases even
when the Mac app is closed. No GitHub token is required.

## Prepare a managed copy

Use a private `~/.mnemonikon` directory (mode 700). Keep only replaceable
release files in `~/.mnemonikon/runtime/mnemonikon`. Store environments and
model assets outside that package. Store no personal files there. If
including the app, put a locally built copy in `~/Applications/Mnemonikon.app`
and keep its contents unchanged. A build in the checkout is only for testing.
Do not enroll a working tree or an app managed by another installer.

For a new install with the ZIP in Downloads and an unused destination,
review the source first and run the following in a fresh shell.

```bash
umask 077
mkdir -p "$HOME/.mnemonikon/runtime"
cd "$HOME/.mnemonikon/runtime"
test ! -e mnemonikon && test ! -e mnemonikon-2.2.0 &&
  /usr/bin/ditto -x -k "$HOME/Downloads/mnemonikon-2.2.0.zip" . &&
  mv mnemonikon-2.2.0 mnemonikon
```

For an existing checkout, keep it intact. Prepare a clean release copy
as above. Note the profile, interpreter and existing flags, including
Qwen, deletion sync, project limits and reconciliation. Back up the
configuration and the [archive and payloads](operator-guide.md#update).
After active work finishes, unload the old watcher, then the service.
Generate the replacement plists from the runtime directory with the
same flags and interpreter, and compare them before replacing the old
plists. Start the service first. Update the Codex MCP working directory,
regenerate the [hooks](../README.md#3-enable-automatic-recall-and-delivery)
and review changed hooks in Codex. Replace the old definitions to avoid
double delivery. Verify both directions before enabling updates.

Build the initial app in a **separate copy** of the same release. The
updater builds subsequent versions in temporary storage. If you already
use the managed paths, preserve the current files and use the reviewed
release's `mac_update.py enable` command with the existing interpreter.
Enrollment records hashes of the existing code and app. The first automatic
upgrade requires a compatible signed release.

## Trust and scheduling

The initial installer is a trust decision. Inspect its source. For a Git
checkout you can verify the release before running it. Obtain the public
key fingerprint independently from the maintainer. The expected release
key fingerprint is `SHA256:WPRsStXULNtuMcxuwU5dIR5ZeV8rPNPZfrWzdCrsY8Y`.

```bash
signers=$(mktemp)
printf '%s\n' 'mnemonikon ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEdavwq1bqB8bOPGNzPw9hKF6lTiiVtpjRitaZQu7KBf' > "$signers"
git -c gpg.ssh.allowedSignersFile="$signers" verify-tag v2.2.0
git rev-parse HEAD 'v2.2.0^{commit}'
git status --short
```

Check the fingerprint, matching commit IDs and a clean checkout. The
updater fetches the [latest published stable release](https://docs.github.com/en/rest/releases/releases#get-the-latest-release)
from GitHub over HTTPS. It accepts a numeric vX.Y.Z tag with a matching
internal tag name and an SSH signature by the embedded Ed25519 key. A
signed release authorizes local execution of its Python and build scripts
as your user. The app uses a local ad hoc signature. Apple notarization
is a separate distribution method.

The agent wakes at login and every 15 minutes. It checks GitHub once
per day and retries pending updates after five minutes without keyboard
or pointer activity, once both services run and queues are clear. A
manual check can also request current release information. The API
request sends no archive data. The local status file includes versions,
a Unix timestamp and an update state.

The updater checks the signed compatibility declaration and installed
file hashes. It compiles Python, checks the service and adapter entry
points and, with `--app`, builds and verifies the app and runs its tests
against a temporary synthetic archive before stopping anything. It
unloads the watcher, then the service, and swaps the files on the same
volume. It starts the service and checks the archive identity, full-text
counts, embedding configuration and a search before restarting the watcher.
Running apps and MCP processes pick up changes when next launched.
The updater leaves Hermes, hook definitions, profile configuration, Python
packages, model files and archive paths alone.

## Check, pause and recover

Use the same Python executable that runs the service. Check the last result
or request a fresh check without installing immediately.

```bash
cat "$HOME/.mnemonikon/updates/status.json"
python3.14 -ISB "$HOME/.mnemonikon/updates/runner.py" check
```

Once work has finished, `install-now` in place of `check` skips the Mac
inactivity timer. The queue, compatibility and signature checks still apply.
To pause after a completed check or install, unload the updater.

```bash
launchctl bootout "gui/$(id -u)/local.mnemonikon.updater"
```

Resume with the updater `launchctl bootstrap` command in the README.
A paused agent cannot service the app's check button.

- **waiting** means a release is available. Leave the Mac idle or check
  service and queue status.
- **signature**, **modified** or **incompatible** require manual review.
  Preserve local work. Check the release notes, signer, files and runtime
  versions. Never substitute an unsigned tag.
- **error** or **health** can mean a network outage, failed build or
  unhealthy service. Check GitHub access, Python 3.14, Swift 6, disk space
  and both LaunchAgents before retrying.
- **rollback** means the previous files were restored and services
  rechecked. **recovery** means that process is incomplete. Keep the
  transaction file and stage directory. The next run retries recovery
  before checking releases. An interrupted update can also be recovered
  by running `runner.py run` with the original interpreter.

Rollback covers the code, app and release metadata. Maintain separate
backups of conversations and payloads. This updater never restores an old
database over new conversations.

## Release maintainers

Review the [macOS support window](../README.md#macos-support) at each
stable macOS major release. The v2.2.0 updater checks the installed
Mnemonikon version, but does not check the Mac's OS version against the
new app's deployment target. Before raising the target, ensure older
updaters can safely decline the release. Otherwise mark the transition
for manual review. Keep the Swift target and `LSMinimumSystemVersion`
in sync.

Review `update-contract.json` for every release. Set the applicable flag
to true for archive migrations, dependency changes or configuration
changes. Raise the minimum version for incompatible upgrades. Previous
versions of the updater will leave such transitions for manual review.
Only mark an upgrade automatic when the previous code can safely resume
on the same archive. Check the Mac build and rollback tests before tagging.

After CI passes on the exact commit, sign using the designated private
key kept outside the repository. Verify the signature as above before
pushing the tag. A published release with an unsigned or unknown tag
will be refused by installed updaters.

```bash
git -c gpg.format=ssh -c user.signingkey="$SIGNING_KEY" tag -s -m "Mnemonikon $TAG" "$TAG" "$TESTED_COMMIT"
```
