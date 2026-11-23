# Changelog

## Unreleased

- Copying no longer puts the text on a command line. `wl-copy` stays alive to
  serve the clipboard selection, so a time-entry description or error detail
  passed as an argument stayed readable in `/proc/<pid>/cmdline` to other local
  accounts. Copy from a text field, the row menu and "Copy details" now goes
  through `components/WlCopy.qml`, which writes the text to `wl-copy`'s stdin
  (capped at 64 KB). A test fails if `wl-copy` appears anywhere else.

- The shell no longer passes CLI arguments on the command line either. Starting,
  adding or editing an entry used to put its description and tag names in the
  `python3 toggl.py …` arguments, readable in `/proc/<pid>/cmdline` while the
  command ran. The shell now runs `toggl.py --argv-stdin` and writes the
  arguments to its stdin as one JSON line (capped at 256 KB); the login token
  follows on the next line as before. Notifications go out as
  `omarchy-notification-send` arguments too, so they now carry only times and
  totals: the idle notice and the totals notice no longer name the entry or
  project (the panel shows them). Tests fail if a spawned command or
  notification references entry text.

- New "First day of week" setting (`weekStart`: `account`, `sunday` or `monday`)
  for the panel's week range, timesheet and week total; the default still
  follows your Toggl profile.

- Everything the shell reads from outside is now capped and time-limited:
  `state.json` / `ui.json` are read with `head -c` under `timeout` (the
  FileView only watches for changes), the CLI caps its result line (12 MB) and
  stderr (64 K characters) and the panel rejects anything larger, and paste
  kills a stuck `wl-paste` after 2 s. The CLI's stdout and stderr also pass
  through `head -c` before the shell buffers them.
- Text fields support undo/redo (Ctrl+Z, Ctrl+Shift+Z / Ctrl+Y); Ctrl+X with no
  selection does nothing; word movement works in Qt's JS engine; the settings
  steppers ignore the mouse wheel so scrolling the page can't change them.
- No Qt text input is used at all. Qt keeps every text field's paste state in
  sync with the system clipboard and reads foreign text with no size or time
  limit. Text entry is now `components/PlainField.qml`, which draws its own text
  and handles keys itself; paste (Ctrl+V / Shift+Insert) runs one bounded
  `wl-paste` (2 s, 4 KB). The settings number inputs are steppers. The panel
  content is also created only while the popup is showing, and the settings
  view, entry editor and picker lists only while shown. Not supported in
  fields: input methods, drag-and-drop, middle-click paste. Reported in
  marketplace review.
- The header's sync button no longer ends up with a tilted outline after syncing:
  only the glyph spins now, not the whole button.
- Entry rows: the Continue/Stop and More buttons (and the checkbox) no longer
  disappear when the pointer is over them.
- The panel no longer logs a warning when there are no dropped offline changes.
- `install-local.sh` no longer uses `rsync --delete`. It installs only into a
  folder it created (tracked by `.omarchy-toggl-install`), refuses any other
  existing folder, and deletes only files it installed earlier. Reported in
  marketplace review.
- The install marker now records a SHA-256 per file. Reinstalling refuses, and
  changes nothing, if a plugin file was edited or added since. Stale files are
  deleted only if unchanged. Symlinks are never written through. The CLI
  wrapper is replaced or removed only if unchanged. Reported in marketplace review.
- The preflight also checks every parent folder. A symlinked folder, or a file
  where a folder should be, aborts the install. Stale files under such paths are
  kept. `uninstall.sh --purge` never deletes inside a symlinked cache or config
  folder. Reported in marketplace review.
- No-follow file handling everywhere (marketplace review):
  - the token, `state.json` and `ui.json` are written via a random
    `O_EXCL|O_NOFOLLOW` 0600 temp file and renamed through an owner-checked
    `O_NOFOLLOW` folder fd, so symlinks and hard links are never written through;
  - folders are `fchmod`ed, never `chmod`ed by path;
  - the lock is taken on the folder itself (no `state.lock`);
  - reads accept only regular files, so a FIFO can't hang them;
  - relative `XDG_*` values are ignored;
  - no `__pycache__` is written into the plugin folder.
- `install-local.sh`:
  - validates the source and the plugin ID before writing, and installs only
    tracked regular files;
  - journals the marker (old and new hashes, by temp + rename) so an interrupted
    run can be re-run;
  - hashes the wrapper only if it's a regular file;
  - treats shell rescan/enable failures as notes.
- `uninstall.sh` removes the plugin first and only then the wrapper, token and
  cache. A declined removal changes nothing.
- Tags are passed as `--tag=<name>`. The wrapper always runs the installed plugin.
- New test suites (`tests/test_installer.py`, `tests/test_safety.py`) run in CI.
- Bounded, untrusted-input handling (marketplace review):
  - network bodies are read in chunks with hard limits (8 MB per response,
    16 KB per error body) and a 30 s per-request deadline;
  - redirects are refused, because urllib would forward the `Authorization`
    header to the redirect target, and the token is only sent to
    `https://api.track.toggl.com`;
  - `Accept-Encoding: identity`;
  - responses must be JSON of the expected shape, and pagination is capped at 50 pages;
  - stdin token input and `secret-tool` output are capped, and a hung helper's
    whole process group is killed on timeout;
  - descriptions (3,000 characters), tags (50 × 128) and the offline queue
    (500 changes) are bounded;
  - the 30 s request deadline is enforced at the blocking system call by a
    real-time interval timer covering connect, TLS, headers, body and error
    body, so a slow-drip server can't keep a `recv` alive past it. Each chunk
    is a single `read1`, and the state-lock wait is bounded (60 s);
  - covered by `tests/test_limits.py`, including real slow-drip servers.
- Plain-text rendering: every QML `Text` uses `Text.PlainText`. Qt's default
  `AutoText` rendered HTML from Toggl data and fetched remote `<img>` URLs.
  Notification text is markup-escaped. Guarded by `tests/test_qml_text.py`.
- A 120 s budget covers all requests in one CLI run (a 429 retry shares its
  request's deadline), at most 50 queued offline changes are replayed per sync,
  and `Backend.qml` has a 180 s watchdog.
- Stored data is bounded:
  - nested API data is validated (non-object items skipped, types checked);
  - strings are truncated (description 3,000, names 256, tags 128 characters);
  - entries are capped;
  - `state.json` is kept under 4 MB by dropping cached ranges, then the oldest
    entries, never the offline queue;
  - an oversized state file is reported and never overwritten, and file reads
    are bounded even if the file grows.
- Out-of-range times (e.g. `+99999999999999h`) are a usage error in both parsers.
- Offline replay that stops early (per-sync cap or a dropped connection)
  rewrites temporary IDs in the leftover queue to the real IDs, so a queued edit
  to an entry created offline is never silently skipped. Reported in marketplace
  review.
- Offline queue integrity (audit):
  - an error mid-replay (quota, rate limit, auth, a bad reply) keeps its progress,
    so already-created entries are never re-sent as duplicates;
  - changes Toggl permanently refuses are dropped and shown in a dismissible
    panel banner instead of blocking the queue or vanishing silently;
  - a create Toggl accepted is never re-sent, even if its reply is unreadable;
  - while changes are still queued, new changes queue behind them (never
    overtaking an older edit), and a sync doesn't overwrite the local view with
    the server's;
  - a timer started offline and stopped before it synced is posted as a finished
    entry, so it can't stop a timer running elsewhere;
  - temporary ids that have been replayed resolve to their real ids, and unknown
    ones are an error instead of a silent "deleted";
  - the idle prompt only acts on the entry it was raised for;
  - `toggle` decides and acts in one transaction, temporary ids are always unique,
    sign-out refuses to throw away queued changes (unless
    `--discard-pending`), and the backend watchdog outlasts the CLI's own limits.
- `uninstall.sh --purge` deletes only the files the plugin creates (no `rm -rf`)
  and no longer passes `--yes`, so Omarchy asks before removing the plugin.
- The cache folder is created 0700 and state files 0600; the token-file folder is 0700.
- CI actions are pinned to commit SHAs; tests no longer use a fixed `/tmp` path.
- Right-click on the pill cycles the timer while tracking:
  `0:30:05` → `0:30` → hidden (new `timerMode` setting; `showSeconds` still honoured).
- The open panel no longer shifts when the pill changes width.
- The "not tracking" reminder is skipped while the session is idle or locked.
- The bar dot no longer pulses.

## 0.2.0

- **Breaking:** the plugin ID is now `io.github.eatemall.toggl`, the namespaced
  format the Omarchy marketplace recommends. The old ID was `omarchy-toggl`.
  - Reinstall with `omarchy plugin add`.
  - Update any keybindings or menu entries that call `omarchy-shell shell toggle omarchy-toggl`.
  - The CLI (`omarchy-toggl`), the IPC target (`omarchy-shell omarchy-toggl …`),
    the stored token and the cache are unchanged.
- Added `scripts/uninstall.sh` and uninstall instructions.
- `install-local.sh` checks its dependencies, never replaces a foreign
  `~/.local/bin/omarchy-toggl`, and accepts `--no-enable`.
- Added CI: Python tests, Model.js tests and a manifest check.
- Round start/stop button: the play triangle is drawn and optically centred.

## 0.1.0

- Initial release.
