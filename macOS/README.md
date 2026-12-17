# Mnemonikon for macOS

This German-language SwiftUI app connects to a [running local Mnemonikon service](../README.md#start-the-local-service). It has a main window and an optional menu bar item. It can search the shared profile, fetch protected original messages and display the service and index status. Installing or quitting the app leaves the background service and host integrations unchanged.

## Build and open

Use macOS 14 or newer and Xcode or Command Line Tools with Swift 6. Run from the repository root.

```sh
macOS/build.sh
open macOS/build/Mnemonikon.app
```

The build produces a locally signed app for the Mac's architecture. To keep it, drag it to Applications in your home folder. Quit an older copy before replacing it. This build has no Developer ID signature, notarization, automatic updates or login item.

## Using the app

- Open **Einstellungen** with **⌘,** or from the sidebar or menu bar item. Choose **Dock und Menüleiste** (default), **Nur Dock** or **Nur Menüleiste**. At least one entry point stays available.
- The app discovers profiles in `~/.mnemonikon`. Select **Profil** in **Einstellungen** to change the archive for this app. An explicit selection and the visibility mode persist locally. Changing profiles clears the search and results. An offline selection stays selected. A Hermes-only database without the shared service has no socket to connect to.
- Press **⌘F** in the app, type a question or keywords and press Return. The field stays at the top. While you edit, the list, highlights and original still refer to the search named beside the filters. Return submits the new search and keeps the selected source. The two source filters narrow the current set of up to 20 results. They do not issue a separate source-specific search.
- **Worttreffer** lists full-text matches first. **Semantische Vorschläge** lists related passages that can use different words. Either group can be empty. Enclose a phrase in double quotes for full-text search alone. The app highlights query words in previews and originals. Copying an original preserves the text.
- Select a result to fetch its protected original. Long messages open at the hit position. Use the arrows to read other sections and **Fundstelle** to return. **Antwort** is available only if the service supplies a separate same-turn reference. The link button copies the Mnemonikon reference.
- **Archivstatus** reports the provider, pending messages, vector counts and the last deletion sync result for each source. Database size counts the main file and its write-ahead log, excluding separate payloads. Press **⌘R** to refresh. The window and menu use one inventory snapshot. The menu shows missing conversation vectors separately from the queue for new archive rows. Click the menu bar icon again to close its menu. It groups raw rows by type and shows how many shared conversation messages have at least one E5 vector, by source. An empty queue alone does not establish historical coverage. The storage breakdown adds the profile’s default external JSON files. The app checks for socket replacement periodically and normally requests fresh counters every five minutes.
- **⇧⌘K** clears search text and results. Closing the main window clears the search and leaves the app running. **⌘Q** quits the app.

## Privacy and technical limits

Requests go only to the selected, owner-private Unix socket. The client verifies peer ownership, bounds frames to 1 MiB and uses a 15-second deadline. It only calls `status`, `statistics`, `recall` and `fetch`. It reads file metadata for the database size and never opens SQLite. It has no search history, analytics, network service or model of its own. Copied messages and references go to the macOS clipboard. Anyone with access to the unlocked account can use its connected profiles. The result filters are presentation controls, not access control.

Delete a conversation in its source app. The local service follows confirmed deletions only when [configured for that source](../docs/local-adapters.md#local-deletion-tracking). A result already on screen can remain visible until the view is cleared or refreshed. Copies in backups and separately quoted text are independent.

## Test

```sh
macOS/test.sh
```

Set `PYTHON` to an absolute Python 3.14 interpreter path if needed. The test starts an isolated service in a temporary directory, ingests four fictional messages and checks real Swift requests, Unicode offsets, reply references, stale references, editing and replacing searches with and without results, cancellation, profile isolation, persisted settings, visibility constraints and socket permissions. No model or user archive is required.
