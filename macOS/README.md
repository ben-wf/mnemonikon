# Mnemonikon for macOS

This German-language SwiftUI app connects to a [running local Mnemonikon service](../README.md#start-the-local-service). It has a main window and an optional menu bar item. It can search the shared profile, fetch protected original messages and display the service and index status. Installing or quitting the app leaves the background service and host integrations unchanged.

## Build and open

Use an Apple Silicon Mac with one of the [three supported macOS releases](../README.md#macos-support)
and Xcode or Command Line Tools with Swift 6. The deployment target in
[build.sh](build.sh) and the minimum in [Info.plist](Info.plist) describe
which systems can launch the binary. The support window can be narrower.

Update and restart the local profile service from the same revision before using the app. Older services lack the desktop search endpoints. Run from the repository root.

```sh
macOS/build.sh
open macOS/build/Mnemonikon.app
```

The build produces a locally signed app. We test and support Apple Silicon only. To keep it, drag it to Applications in your home folder. Quit an older copy before replacing it. This build has no Developer ID signature, notarization or login item.

For [automatic updates](../README.md#automatic-updates-on-macos), enable the
local updater with `--app`. It builds the app from a verified release tag
using Swift 6. Open **Einstellungen → Aktualisierungen** to see versions and
check for releases. Reopen a running app to load the installed version.

## Using the app

- Click the menu bar icon to open the status menu. An upward chevron replaces the icon while the menu is open. Click again or press Escape to close it. The icon then shows the latest connection state, including any change that happened while the menu was open.

- Open **Einstellungen** with **⌘,** or from the app menu or menu bar item. Choose **Dock und Menüleiste** (default), **Nur Dock** or **Nur Menüleiste**. At least one entry point stays available.
- The app discovers profiles in `~/.mnemonikon`. Select **Profil** in **Einstellungen** to change the archive for this app. An explicit selection and the visibility mode persist locally. Changing profiles clears the search and results. An offline selection stays selected. A Hermes-only database without the shared service has no socket to connect to.
- Press **⌘F**, enter a question or keywords and press Return. The field and source selector stay at the top. While you edit, the list, highlights and original still refer to the last submitted search.
- Choose **Alle**, **Hermes** or **Codex**. **Filter** restricts the search by speaker, part of the project path and inclusive local calendar dates. Messages without the corresponding metadata cannot match a project or date restriction. Changing the filters reruns the submitted search. The service applies them before ranking and paging.
- **Automatisch** lists full-text matches first (newer archive entries first), then related passages by relevance. [Local Qwen](../docs/local-qwen.md) can add German keyword results in a separate section. Double quotes around a phrase restrict automatic search to full text. **Worttreffer** uses full text alone. **Semantisch** ranks passages by vector similarity. For a single word, weaker matches also need the word in the same passage. Strong matches can use different wording. The interface flags unavailable semantic search. Each group can be empty.
- **Weitere Treffer laden** adds up to 20 messages at a time. Counts include loaded copies. Expand a group to inspect the individual references. Identical originals share a group. Short complete texts may also group when one quotes the other or their wording is very similar. The earliest dated copy appears first within each group. This is a navigation aid, not proof of authorship.
- Use Down from the field to enter the results, Up and Down to move, Return to focus the original and Escape to return. **Zurück** and **Weiter** step through admitted messages in the same source, conversation and project, including messages outside the search filters. **Zum Treffer** returns to the selected hit. **Antwort** requires a separate same-turn reference.
- Long messages open at the hit position. Section arrows page through the text. **Fundstelle** returns to the hit position. The link button copies the Mnemonikon reference. Copying an original preserves the text.
- **Archivstatus** reports the provider, pending messages, vector counts and the last deletion sync result for each source. Database size counts the main file and its write-ahead log, excluding separate payloads. Press **⌘R** to refresh. The window and menu use one inventory snapshot. The menu shows missing conversation vectors separately from the queue for new archive rows. Click the menu bar icon again to close its menu. It groups raw rows by type and shows how many shared conversation messages have at least one active conversation vector, by source. An empty queue alone does not establish historical coverage. The storage breakdown adds the profile’s default external JSON files. The app checks for socket replacement periodically and normally requests fresh counters every five minutes.
- **⇧⌘K** clears search text and results. Closing the main window clears the search and leaves the app running. **⌘Q** quits the app.

## Privacy and technical limits

Requests go only to the selected, owner-private Unix socket. The client verifies peer ownership, bounds frames to 1 MiB and uses a 15-second deadline. It calls `status`, `statistics`, `browse`, `neighbors` and `fetch`. It reads file metadata for the database size and never opens SQLite. It has no search history, analytics, network service or model of its own. Copied messages and references go to the macOS clipboard. Anyone with access to the unlocked account can use its connected profiles. Filters do not confer access rights. For pagination the service holds up to four rankings of at most 100,000 message IDs and offsets in memory. Cursors expire after 15 minutes of inactivity or a restart. Repeat the search to refresh the ranking. The Hermes and Codex recall API is independent of these pages.

Delete a conversation in its source app. The local service follows confirmed deletions only when [configured for that source](../docs/local-adapters.md#local-deletion-tracking). A result already on screen can remain visible until the view is cleared or refreshed. Copies in backups and separately quoted text are independent.

## Test

```sh
macOS/test.sh
```

Set `PYTHON` to an absolute Python 3.14 interpreter path if needed. The test starts an isolated service in a temporary directory, ingests 29 fictional messages and checks real Swift requests, Unicode offsets, grouping, filters, pagination, neighboring messages, reply references, stale references, editing and replacing searches with and without results, cancellation, profile isolation, persisted settings, visibility constraints and socket permissions. No model or user archive is required.


The backend regression suite includes fixed synthetic search cases in [test_desktop_search.py](../tests/test_desktop_search.py). Set `MNEMONIKON_TEST_QWEN_HOME` to an existing local Qwen installation root to include eight paraphrased questions scored against fictional originals. The test creates a temporary archive and reports both raw and visible ranks for each question and checks three unrelated queries with pytest's `-s` option.
