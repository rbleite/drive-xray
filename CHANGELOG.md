# Changelog

All notable changes to drive-xray are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **`find` said "no drives to search" with the drive right there.** The app
  lists the indexes in the db folder; `find`, `compose`, `cross-dedupe`,
  `single-copy` and the app's own search tab used the drive registry alone,
  and a drive indexed from the app is never registered. On a new machine
  every search found nothing. They now all use `known_drives()`: the db
  folder's indexes plus the registered ones, each once.

## [1.6.5] — 2026-12-08

### Fixed
- **`>5 MB E *.txt` searched for something else.** A unit typed one space
  away from its number (`>5 MB`) became a size of 5 *bytes* plus a name
  search for "mb", and the `E` / `AND` that the help text talked about became
  a name too — so the search returned small files with "mb" and "e" in their
  names. Both spellings now mean what they say, the help shows `*.txt >5MB`,
  and every search shows a line saying how it was understood.
- A test wrote two fake drives ("a", "b") into the real registry on every run.

### Added
- **OR in search:** `FTM OU 15 OU 38` (or `OR`, or `FTM|15|38`) matches any of
  the names, and still combines with AND with the rest:
  `kind:tabelas FTM 15 OU 38`.
- `find_in_excel.py`: searches *inside* the Excel files of an indexed drive
  (the index only knows names and paths). Read-only, standard library only;
  the drive has to be mounted.

## [1.6.4] — 2026-11-08

### Fixed
- **"Ignore system folders" also hid the mail in backups.** It added
  `AppData` (and the other Windows system names) to every index, matched by
  name anywhere -- so the `AppData` inside a backup of an old Windows laptop,
  where Outlook, Thunderbird and Windows Mail kept their mail, was skipped.
  The Windows names now apply only to the disk Windows is running from;
  elsewhere only `node_modules` is skipped. Indexing now also ends with a
  note naming the folders the drive's exclusion list skipped, and says so
  plainly when one of them is an `AppData`.

### Added
- **Mailboxes without an extension count as email:** Thunderbird's (and
  Postbox's, SeaMonkey's) `Inbox`, `Sent` …, Eudora for Mac's `In`, `Out` …,
  and the `mbox` inside an Apple Mail export, recognised by the folders they
  live in. `kind:email` finds them and `dx compose` counts them.
- **`.hxd`** (the Windows 10/11 Mail app's `HxStore.hxd`) in the email
  category. Eudora for Windows (`.mbx`) was already in it and is now tested;
  its `.toc` index is left out on purpose, because LaTeX writes `.toc` files
  too.

## [1.6.3] — 2026-11-08

### Fixed
- **Folders the indexer could not open vanished without a word.** On macOS,
  `~/Library/Mail` needs Full Disk Access, so a Mac's own mailbox was missing
  from its index and `kind:email` found nothing there. Both engines now end
  the run with a warning naming those folders and, on macOS, how to grant
  Full Disk Access. (Their contents are still not indexed -- the system will
  not let any program read them -- but now you are told.)
- **The `email` category missed several Mac mail files:** Outlook for Mac's
  `.olk14MsgSource`/`.olk15MsgSource` (the full message) and
  `.olk14MsgAttach`/`.olk15MsgAttach` (attachments), Apple Mail's `.emlxpart`,
  Thunderbird's `.msf` index, plus `.nst` (Outlook) and `.nsf` (Lotus Notes).
  Thunderbird's mailboxes themselves have no extension and can only be found
  by path.
- **`kind: email` (with a space) failed** with `unknown kind ''`: the space
  split the field from its value. `kind: email`, `kind :email` and
  `kind : email` now mean `kind:email`, for every search field.
- **An old `~/.config/drive-xray/auto_tags.yaml` froze the categories.** The
  file replaced the built-in rules entirely, and `dx auto-tags --init` writes
  a full copy of them, so anyone who had created it never got `jogos` or
  `email`, and `kind:email` reported an unknown kind. The file now overrides
  only the categories it names; built-in ones it does not mention still apply
  (minus extensions the file gives to another category), and a category
  listed with `[]` is turned off.
- **The app used an old `dx` when a newer one was installed.** It took the
  first working `dx` in a fixed order -- builds in the checkout, a copy next
  to `app.py`, then Homebrew -- so a forgotten local copy (1.6.0, 1.6.1)
  shadowed a `brew upgrade` to 1.6.2. It now probes them all and uses the
  newest; `$DRIVE_XRAY_DX` still overrides.

## [1.6.2] — 2026-11-08

### Added
- **An `email` category** for saved mail: Outlook (`.pst`, `.ost`, `.olm`,
  `.msg`, `.olk14Message`/`.olk15Message`), Apple Mail (`.emlx`, `.mbox`) and
  generic `.eml`/`.mbx`/`.dbx`. `dx find "kind:email"` finds them all in one
  search (an Apple Mail `.mbox` folder included, by its name), and `dx
  compose` gives email its own line. If you keep your own
  `~/.config/drive-xray/auto_tags.yaml`, it replaces the built-in rules, so
  add `email` there yourself.

### Fixed
- **Releases would not have built.** The release workflow ran on GitHub's
  `macos-14` image, retired on 2026-11-02; a job on a retired image is
  cancelled at once, so the next tag would have published no binary. It now
  builds on `macos-15` with `MACOSX_DEPLOYMENT_TARGET=11.0` pinned, so the
  binary still runs on macOS 11 (Big Sur) as the Homebrew formula promises.
- **Homebrew instructions:** Homebrew 6 refuses formulas from a tap you have
  not trusted, so installing now needs `brew trust rbleite/tap` once after
  `brew tap rbleite/tap`. The install docs say so.

## [1.6.1] — 2026-10-10

### Fixed
- **The Windows one-liner in the README never worked.** `install.ps1` began
  with a UTF-8 BOM, which `irm | iex` hands to the parser as a character, so
  the installer failed on its first line. Windows PowerShell 5.1 also turned
  git's and pip's progress output into fatal errors, and the desktop shortcuts
  were created by running a `.ps1` from disk, which the default execution
  policy blocks. All three are fixed, and a new workflow runs the README
  command, unchanged, on windows-latest under PowerShell 5.1 with the
  Restricted policy: first install, then a re-run that has to update.
- **Windows: the Rust engine stored drive roots as `\\?\E:\`** instead of
  `E:\`. `canonicalize` returns Windows paths in that "verbatim" form and it
  went straight into `drive.root_path`, so the app showed the prefix, the
  Python engine (which stores `E:\`) disagreed about the same drive, and the
  backslash-to-slash migration did not recognise these as Windows roots. The
  prefix is now dropped when indexing, and indexes that already carry it are
  repaired the next time either engine opens them. A `cargo test` on
  windows-latest now checks what is stored.

## [1.6.0] — 2026-10-09

### Added
- **`dx compose` — what each drive is actually made of**, by content category.
  The report you need before reorganising drives by content: how many GB of
  photos, video, games, genomics you hold, where they are now, and how much
  they would occupy if each thing existed in exactly one place.

  Two totals, and the difference between them is the point. `stored` is what
  you hold today; `one copy` counts a file present on several drives once.
  The gap is either waste to reclaim *or* redundancy you would be giving up —
  a decision, not a measurement, and the output says so rather than calling it
  "wasted". Getting that backwards is how someone tidies away their only
  backup.

  Categories come from the auto-tag rules, so one added to `auto_tags.yaml`
  appears with no code change. Anything no rule matches goes to `outros`
  rather than being dropped: a report that silently omits what it cannot
  classify understates the drive and gives the reader no way to notice.

  Runs entirely off the indexes — nothing needs to be plugged in, which is the
  whole point when the disks are in a drawer and you are planning.

### Fixed
- **Publishing a staged database replaced the file, and writes went nowhere.**
  `finalize_staged` used `shutil.move`, which gives the destination a new
  inode, leaving any connection another process held on the old, unlinked
  file. In media-catalog that raised `attempt to write a readonly database`;
  here it was quieter and worse — the write *succeeded*, against a file
  nothing could ever read again. Verified before fixing: a table created
  through such a connection committed cleanly and was absent from disk.

  Publishing now goes through `Connection.backup()`, which copies into the
  existing file so it keeps its identity and SQLite's own locking decides when
  it is safe. A move is still used where there is no destination to preserve,
  or where the destination is not a readable database.

  A follow-up, caught by Windows CI: the staged copy was being unlinked and
  moved while sqlite3 still had it open. POSIX allows that; Windows refuses
  with `WinError 32`, so the copy was left behind and the corrupt-destination
  path silently did nothing. All filesystem work now happens after the handles
  are closed.

- **Every write now goes to a local copy first, and reads stopped writing.**
  Staging existed, but only around the four subprocesses the app spawns. The
  entire CLI, `prune`, and duplicate confirmation on *both* engines wrote
  straight into the synced folder. Staging moved inside the writer functions
  themselves, so a writer cannot be forgotten.

  Reads were writes too: `open_db()` runs every migration and then
  `executescript(SCHEMA)`, so peeking at a drive's label to build a picker
  opened the file for writing. `dx import-folder` did it to every database in
  a folder at once, and opening the cross-dedupe panel did it to every
  registered drive, every time. Added `open_db_readonly()` for those peeks.

- **`*.mkv > 1GB` silently searched for a file named `>`.** The term splitter
  cuts on whitespace, so the operator and its value fell through to the name
  filter and the search reported zero results on a drive full of large files.
  Only one of four reasonable spellings worked, and `modified >= 2024` was
  worse than wrong — it applied 2024 as a *size*. Spacing is now repaired, and
  an operator with nothing after it is an error rather than a name.

- **The cleanup plan promised space that deleting could not free, on any APFS
  volume.** `cp -c`, Finder's Duplicate and several backup tools create clones:
  a second file with its own inode and its own path, sharing the original's
  data blocks. Nothing in `stat()` distinguishes one from a real copy —
  measured on a live volume, a 10 MB original, its clone and a genuine copy all
  report `size=10485760 blocks=20480`, and `du` says `10M` to all three.
  Deleting the clone moved `df`'s available column by exactly zero bytes.

  The plan counted a clone as a full duplicate, so the figure on the button
  was 2× the truth on a cloned pair — and in the dangerous direction, since
  that number is the one a user acts on before running a script against their
  own files.

  Clones are now detected by asking where the bytes physically live:
  `fcntl(F_LOG2PHYS_EXT)` maps a file's byte 0 to a device offset, and copies
  landing on the same offset share their extents. Only the groups the hash has
  already confirmed identical are probed, with the drive mounted — a handful of
  syscalls at plan time, no schema change and no cost during indexing.

  Reported three ways, because a total nobody can break down is not
  actionable: `total_freeable` is now what deleting actually returns,
  `total_logical` keeps the old arithmetic for comparison, and each action
  carries `frees_bytes` and `clone_of` naming the file it shares blocks with.
  The generated script says it inline, next to the `rm`.

  Where the probe cannot answer — not macOS, drive unmounted, no read
  permission — the group is counted at the logical upper bound and labelled as
  such. Reporting zero there would be a fabrication in the other direction.

  Note for anyone porting this: `struct log2phys` is **packed, 20 bytes**, not
  the 24 that natural alignment gives. Getting it wrong does not raise — it
  returns fields read from the wrong offsets, which look like plausible large
  numbers.

  Cross-drive figures are unaffected: clones cannot span filesystems.

## [1.5.1] — 2026-08-22

Released because v1.5.0 shipped with a version banner that misreported the
schema, and a released binary that lies about the schema is the exact failure
this release series exists to prevent. Moving the v1.5.0 tag was the other
option and was rejected: a version label has to identify one build.

### Fixed
- **The Rust `dx --version` banner said `schema: v6`** for a month after
  schema v7 shipped. The number is a constant that no migration touches, so it
  drifted silently — the same shape of bug as the compatibility guard below,
  and now pinned by a test that reads every mention of it in `cli.rs`, not
  just the first. The short and long forms of the banner had gone out of sync
  with each other for exactly that reason.
- **A stale `dx` found and skipped was reported as a fall back to Python.**
  The probe walks half a dozen locations; an old binary left in an early one
  is refused and a good one found further down, which is the healthy outcome.
  The sidebar keyed its warning off "did we refuse anything at all", so it
  announced a Python fallback directly beneath a caption saying the Rust
  engine was in use. The decision moved into `engine_status()`, which warns
  only when the refusal actually cost the fast engine and otherwise names the
  stale copy — with its path — so it can be deleted.

### Added
- **The cleanup script is now generated in the dialect of the machine it will
  run on**: PowerShell (`.ps1`) on Windows, bash (`.sh`) elsewhere. A plan's
  paths are resolved for the current machine, so the `.sh` the app used to
  hand a Windows user — `#!/usr/bin/env bash`, `rm`, `mv`, against `E:\...`
  paths — could not be run there at all.

  Both dialects are emitted from a single walk over the plan, so they cannot
  come to cover different actions.

  Three Windows-specific traps, each with a test:
  - **`-LiteralPath`, never `-Path`.** `Remove-Item`/`Move-Item` treat `[ ]`
    in `-Path` as a wildcard character class, so `Remove-Item 'IMG[1].jpg'`
    matches nothing — and, verified against PowerShell 7.4, *raises no error
    while doing it*. `$ErrorActionPreference = 'Stop'` cannot catch what never
    fails. A script of those would report success and leave every duplicate on
    disk. Names of that shape are common in photo collections.
  - **Quoting.** PowerShell expands nothing inside `'...'` and its only escape
    is a doubled quote, so backslash-escaping (correct for bash) would end the
    string early and change which file a line acts on. Round-tripped in tests
    against a name carrying `[ ]`, an apostrophe, `$`, a backtick and an accent.
  - **UTF-8 BOM.** Windows PowerShell 5.1 is still the default shell and
    decodes a BOM-less file as the ANSI code page, mangling accented file
    names. The `.ps1` decoration is kept ASCII for the same reason; only file
    names carry non-ASCII.

  Verified end-to-end by running generated scripts under a real PowerShell:
  both actions exit clean, act on exactly the planned files, and leave the
  keepers untouched.

- **Cleanup v2 — run the plan from inside the app.** The assisted cleanup used
  to only generate a `.sh` you had to review and run by hand; it can now be
  executed directly, which is the step that actually reclaims the space.
  Gated deliberately: a confirmation dialog restates the counts, spells out
  the quarantine destination, and requires typing a confirmation word before
  anything happens, with a progress bar during the run and a summary after it.

  Safety, all covered by tests: the drive must be mounted (otherwise the run
  aborts before touching a file); for quarantine the destination folder is
  created up-front, so a full or unwritable disk fails before any move; every
  file is re-checked against the index immediately before its action, so
  anything changed or removed since indexing is skipped rather than acted on;
  actions are confined to the drive root; and every outcome is appended to the
  audit log. Groups whose copies are all hardlinks to one another are skipped
  (deleting them frees nothing) and hardlink siblings of a kept copy are never
  touched.

  The script and the in-app run are now rendered and executed from the *same*
  plan object (`build_cleanup_plan`), so what you preview cannot drift from
  what runs. The default action is now "quarantine" rather than permanent
  deletion.

### Fixed
- An empty cleanup plan no longer reads as "nothing to clean". The Duplicates
  tab groups by `(size, partial_hash)` and shows unconfirmed matches, while
  cleanup deliberately requires a stored `full_hash` before it will act on
  anything — two files sharing a size and their first/last 64 KiB are only
  *probably* identical, which is no basis for deleting. On an index made
  without `--full` those two facts combined into a green "plan generated: 0
  actions" on a drive showing tens of gigabytes of duplicates. The plan now
  reports how many candidate groups (and how many bytes) were held back, and
  the UI explains the gap and points at the confirm-with-full-hash step
  instead of claiming success.
- The CLI crashed on a non-UTF-8 console (i.e. any default Windows console,
  which uses cp1252): the box-drawing and arrow characters it prints — `↳`,
  `→`, `−`, `─`, `⚠` — raised `UnicodeEncodeError` and killed the command.
  `dedupe` died on its first hardlink note, `diff` and `doctor` on their
  summary rules. stdout/stderr are now switched to UTF-8, falling back to
  replacing anything still unencodable so output can never be what fails a
  run.
- The duplicates list was never refreshed after files were deleted or
  quarantined: the invalidation popped a `dupes_ready` key that does not
  exist, while the cache is keyed per drive. The list kept offering files that
  were already gone. This affected the existing "delete selected" flow too.
- The UI's drive-to-drive comparison counted every file once per snapshot: it
  read `entries` without a `snapshot_id` filter, so matches inflated by
  (snapshots in A × snapshots in B) and "only in A" by the number of
  snapshots in A. Two drives with three snapshots each reported 27 matches
  and 3 only-in-A where the truth was 3 and 1; on the default retention
  (~22 snapshots) the figures were off by orders of magnitude, and the UI
  disagreed with the `dx compare` CLI — which had the filter all along — on
  the same pair of drives. Both queries now compare the latest snapshot of
  each drive, matching the CLI.

### Added
- **Schema v7 — de-duplicated paths** (Snapshots V2, phase 1). Until now the
  full path text was stored on every `entries` row, i.e. once per snapshot
  per file, even though the v5 `paths` table already held exactly one row per
  distinct path. With weekly snapshots and the default retention that was the
  single largest source of waste in a `.db` — measured at 36% of the whole
  entries footprint on realistic 80-character paths. v7 stores the text once,
  in `paths.full_path`, and the physical row store (`entries_core`) drops
  `rel_path`. A VIEW named `entries` re-exposes the original 14 columns in
  the original order, so every read query is unchanged; only the write paths
  target `entries_core`. **Measured 30% smaller** on a 10 000-file / 5-snapshot
  index with 80-char paths (17% with short paths), and the saving grows with
  the number of snapshots retained. Existing `.db` files migrate
  automatically on first open by either engine — run `dx compact` afterwards
  to reclaim the freed pages. No re-index needed.

  Note: as with every schema bump, update `dx` on **all** machines that share
  these `.db` files — an older binary cannot read a v7 index.

### Fixed
- Cross-OS Unicode normalization (macOS NFD ↔ Windows/Linux NFC). The same
  file has different rel_path bytes depending on the OS that indexed it,
  which silently broke every rel_path-keyed comparison across a Mac↔Windows
  sync: `refresh` re-hashed every accented file (reuse-cache miss),
  `diff` reported phantom delete+add pairs for unchanged files, and
  `resolve_root` could fail to recognize a volume with accented top-level
  names ("not mounted"). All three now fold rel_path through NFC for
  comparison in both engines. Stored rel_path bytes are deliberately left
  untouched, so a path reconstructed for I/O still opens on
  normalization-sensitive filesystems (exFAT/FAT). No re-index needed.
- Busy-drive detection matched a bare `index`/`refresh`/… substring in any
  process's command line, so an unrelated process (an editor on a file
  named `index.md`, another tool) could be mistaken for a running indexer
  and silently disable a drive's snapshot/refresh/delete buttons. It now
  requires a genuine `dx`/`drive_xray.py` invocation with the subcommand as
  an exact token and a `.db` argument.
- Concurrent-writer guard is now applied uniformly: snapshot, compact and
  index re-check the OS immediately before spawning (previously only
  refresh did), closing the window where a double-click or a second browser
  tab could launch two writers on the same `.db`. A refused start now
  surfaces a toast instead of doing nothing visible.
- Rust engine parity: a fresh Rust-created `.db` now creates the
  `folder_meta` table (tags/notes) that the Python UI assumes; and the
  entry insert uses `INSERT OR REPLACE` like Python, so a duplicate
  `(snapshot_id, path_id)` overwrites instead of aborting the whole index.

### Changed
- The Doctor panel and a few remaining inline strings are now localized
  (PT/EN) instead of hardcoded Portuguese.
- Extracted the ~650-line translation dictionary from `app.py` into
  `i18n.py` (pure data), shrinking `app.py` by ~20%.
- Documentation: the Rust `.db` is described as *logically equivalent* to
  the Python engine's (same rows, same hashes) rather than byte-identical —
  row insertion order can differ between the two.

### Performance
- The Map tab rebuilt the treemap rows on every rerun and opened a fresh
  SQLite connection per treemap cell (and per tagged-folder row) to fetch
  its note — hundreds of connect/query/close per rerun on a large drive,
  repeated every second during an index. Folder notes are now fetched once
  per rerun in a single query, and the treemap rows are memoized until the
  size/include-files inputs change.

## [1.4.1] — 2026-07-18

### Fixed
- The per-operation log (`<db>.log`) of a cloud-synced drive now lives in
  the local staging dir instead of next to the `.db` — it is flushed
  line-by-line for the whole operation and kept the sync client
  permanently re-uploading it.
- Cross-OS refresh of exFAT drives re-hashed every file: exFAT stores
  local time, so the same untouched file can appear shifted by whole
  hours between macOS and Windows (timezone/DST interpretation), which
  silently disabled all hash reuse. The reuse compare in both engines
  now also accepts mtime differences that are whole-hour multiples
  (±2s) within ±26h — the same trade-off as rsync's `--modify-window`
  on FAT drives. The base tolerance widens from 1s to 2s (FAT/exFAT
  timestamp granularity). Size must still match exactly.

### Added
- Local staging for cloud-synced `.db` files: when the index folder lives
  in OneDrive/Google Drive/Dropbox (the recommended multi-machine setup),
  the sync client used to re-upload the ever-changing `.db`/`-wal`
  continuously WHILE an index/refresh wrote it, stealing disk and network
  bandwidth from the operation. The app now copies the db to a local
  staging dir (`~/.drive-xray-staging`), lets the indexer write there, and
  moves the finished file back — one single upload at the end. A staged
  copy left by an interrupted run is reused (checkpoint resume). Disable
  with `DRIVE_XRAY_NO_STAGING=1`.
- One-click "ignore system folders" exclusion set (`Windows`,
  `Program Files`, `Program Files (x86)`, `ProgramData`, `AppData`,
  `node_modules`, `PerfLogs`, `Recovery`, `$WinREAgent`): a default-on
  checkbox when indexing a new drive (seeded into the .db before the
  indexer starts, honoured by both engines) and a button in the
  Exclusions panel for existing drives.

## [1.4.0] — 2026-07-15

### Fixed
- Drives indexed on one OS are now recognized when mounted on another
  (e.g. indexed on macOS at `/Volumes/MyDisk`, plugged into Windows as
  `E:\` or into Linux as `/media/<user>/MyDisk`). Both engines resolve
  the stored `root_path` to the volume's current mount point by matching
  the snapshot's content against mounted volumes (content fingerprint —
  no reliance on volume labels). A match requires a majority of the
  snapshot's top-level names (min 2 when there are 2+) AND at least one
  of the largest indexed files present at its exact rel_path + byte
  size, so generic folder names can't cause a false positive. The
  stored path itself is validated the same way when it still exists —
  a different disk that took over `E:\` or `/Volumes/Name` is detected
  and the real volume is found elsewhere. With no confident match the
  drive is treated as not mounted, exactly as before. Applies to
  refresh, snapshot, dedupe, export, cleanup/backup scripts,
  verify-integrity and the UI's mounted-drive checks (`resolve_root` in
  `drive_xray.py`, `db::resolve_root` in Rust).
- Python indexing on Windows stored `rel_path` with `\` while the Rust
  engine always used `/`, making those `.db` files non-portable (and
  invisible to the new mount resolution). The Python indexer now always
  stores `/`, and both engines normalize old Windows-rooted `.db` files
  on open (POSIX-rooted dbs are untouched — `\` is a legal filename
  character there).
- The Rust engine detection in the UI now validates candidates with
  `dx --version`, also looks in `/opt/homebrew/bin`, `/usr/local/bin`
  and next to `app.py` (Finder/Dock launches often lack Homebrew in
  PATH, which made the engine flip between runs), and surfaces the
  fallback reason in the sidebar.
- The concurrent index/refresh guard now works on Windows (it shelled
  out to `ps`, which doesn't exist there; uses CIM via PowerShell).
- UI defaults that assumed macOS (`/Volumes/`) are now platform-aware
  (index path suggestion and backup target).

### Added
- Persistent operation log + live status: index/refresh/snapshot output is
  tee'd to `<drive>.db.log`, so closing the browser tab no longer loses the
  log. The app shows the last progress line next to the ⏳ badge in the
  sidebar and a reviewable "📜 Log da operação" panel on the drive page
  (also while the drive is busy/locked). The `.log` sidecar is removed
  together with the drive's `.db`.
- Stale-engine warning: the sidebar now warns when the `dx` binary version
  differs from the app version (an old `dx.exe` silently misses features
  like exclusions, checkpointing and cross-OS mount resolution).
- `setup_shortcuts.ps1` (Windows): creates Desktop + Start Menu launch
  shortcuts for drive-xray, optional launch-at-login (`-Startup`), and
  `-Remove` to undo. Auto-detects a sibling
  [media-catalog](https://github.com/rbleite/media-catalog) checkout and
  creates its shortcuts too (its `run.bat` uses port 8503, so both apps
  can run simultaneously).
- CI: `pytest` job on ubuntu-latest and windows-latest running the
  Python test suite (previously only `cargo test` + parity ran in CI).

### Added
- GitHub Actions: `tests` workflow runs `cargo test` on macos-15-intel
  (Intel; replaces the retired macos-13 image), macos-14 (Apple Silicon)
  and windows-latest on every push and PR, plus a separate
  `parity` job that sets up a Python venv to run the cross-implementation
  parity tests.
- GitHub Actions: `release` workflow auto-builds the universal binary
  (`lipo` of arm64 + x86_64), tarballs it, computes SHA-256, and
  publishes a GitHub Release on any `v*.*.*` tag push.
- `CONTRIBUTING.md` with bug-report template and dev setup instructions.

## [1.0.0] — 2026-06-05

First public release. The full feature set is documented in
[README.md](README.md); this section lists what landed in v1.0 organized
by category.

### Added — core engine
- Python implementation (`drive_xray.py`) with full CLI surface.
- Optional Rust implementation (`rust/`) as a drop-in CLI replacement,
  ~10× faster on `index` and ~6× faster on `dedupe`. `.db` files are
  byte-for-byte identical between engines (verified by parity tests).
- BLAKE2b hashing with two-stage strategy: partial hash (head + middle +
  tail × 64 KB, 16 bytes) for fast collision filtering, full hash
  (32 bytes) computed only on size+partial matches.
- Folder Merkle hash for detecting identical directory subtrees.
- Schema v5 with **path interning** (a.k.a. Tier 3): every directory
  name lives once in a `paths` table, referenced by `entries.path_id`.
  Cuts ~20–25% off `.db` size on large drives.
- Idempotent migrations from v1/v2/v3/v4 schemas; old `.db` files open
  transparently and migrate forward on first read.

### Added — features
- Snapshots: `dx snapshot take`, `list`, `prune`, `diff`. Default
  retention: keep last 10 + 12 monthly.
- `dx refresh` (overwrites latest snapshot in place) and `dx compact`
  (`VACUUM` + `wal_checkpoint`).
- Cross-drive comparison: `dx compare a.db b.db` works offline (neither
  drive needs to be mounted).
- Export: CSV via stdlib `csv`, XLSX via `openpyxl` (Python) /
  `rust_xlsxwriter` (Rust).
- Assisted cleanup: `dx cleanup` generates a shell script you review
  before running. Four keep-strategies (shortest, oldest, newest,
  alphabetical) and two actions (quarantine to
  `~/.drive-xray-quarantine/`, or `rm`). Never deletes on its own.
- Hardlink awareness everywhere: hardlinks count as one physical file
  for "wasted space" math, and dedupe output tags them explicitly.

### Added — UI
- Streamlit UI (`app.py`) with PT/EN bilingual surface and tabs for
  Summary, Duplicates, TreeMap (Plotly), History (snapshot diff), and
  Compare across drives.
- Auto-detects the Rust binary when present; sidebar shows
  `engine: 🦀 Rust` or `engine: 🐍 Python`.
- macOS `.app` launcher via `build_app.sh`. Multi-resolution `.icns`
  built from `assets/icon.png` via `iconutil`.

### Added — macOS niceties
- `--one-filesystem` / `-x` doesn't traverse APFS firmlinks, preventing
  double-counting between `/` and `/System/Volumes/Data`.
- `--skip-cloud` skips iCloud Drive, OneDrive (including
  `OneDrive - <tenant>`), Google Drive, Dropbox, Box, MEGA, Tresorit,
  pCloud, Proton Drive, and the whole `~/Library/CloudStorage/` hub.
- u64 → i64 wrap for inodes/device IDs (exFAT, NTFS, and some APFS
  volumes report values >2⁶³−1 that would otherwise overflow
  SQLite INTEGER).

### Added — quality
- 32 tests green across four buckets:
  - 17 lib unit tests (hash, walker, util, snapshot prune)
  - 6 db_parity tests (schema migrations, mtime IEEE 754, idempotence)
  - 3 parity tests (Python ↔ Rust byte-exact)
  - 5 snapshot_flow tests (take, list, prune, diff)
  - 1 full_cycle test (every CLI subcommand in user order)
- `PRAGMA busy_timeout=5000` on every connection to avoid spurious
  `database is locked` errors when the UI and a CLI subprocess race.
- `mimalloc` as the global allocator in the Rust binary.

### Added — distribution
- Universal Mach-O binary (arm64 + x86_64) at 3.9 MB.
- Homebrew tap at https://github.com/rbleite/homebrew-tap
  (`brew tap rbleite/tap && brew install drive-xray`).
- Apache-2.0 license + `NOTICE` file listing every third-party
  dependency, ensuring the attribution chain stays intact in any
  derivative work.

### Engine performance benchmark
On Apple Silicon (M2 Pro), Apple SSD:

| Workload | Python | Rust + mimalloc | Speedup |
|---|---:|---:|---:|
| 5,284 files / 750 MB | 1.45 s | 0.13 s | **11.5×** |
| 2,000 files / 10 MB (50 dup groups) | 180 ms | 30 ms | **6×** |
| 1.4 M files / 5.2 TB external (real) | ~hours | ~14 min | — |

[Unreleased]: https://github.com/rbleite/drive-xray/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/rbleite/drive-xray/releases/tag/v1.0.0
