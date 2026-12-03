<p align="center"><img src="docs/driveaudit.png" alt="driveaudit: Catalog & Verify" width="712"></p>

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

# driveaudit

You have a shelf of old drives and a NAS, and you want to know which of those drives you can actually retire. Disk catalogers tell you what is on a drive, and duplicate finders tell you what is repeated; driveaudit answers the question in between: **which files exist only on this drive, compared with a source of truth you declare, and how strongly is each match proven?** It never changes a drive.

## What it does

- **Catalogs** each drive into one SQLite file (a metadata walk; by default SHA-256 hashing only for files that could be duplicates), and can `watch` for drives as you plug them in.
- **Reconciles** any drive against a source of truth such as your NAS, with evidence tiers: `verified` (full SHA-256), `probable` (first + last 8 KiB only) or `name_size` (a hint). Only `verified` counts as covered unless you say otherwise.
- **Answers "what still needs offsite?"** Give a drive or an imported bucket listing the offsite role, and `offsite` tells you, for every file on the source of truth, whether it is proven offsite, only listed offsite, or not offsite at all.
- **Finds duplicates** across all cataloged drives.
- **Plans copies** for what exists only on the old drive (writes rsync lists; you run the copy), then **verifies** the finished copy, and re-checks a drive against its catalog entry before you trust it. For a bucket it writes upload lists for rclone or your own tool and checks the upload against a fresh listing afterward; it never uploads anything itself.
- **Imports bucket listings** (a file you made with `aws s3api` or `rclone`) so a bucket can sit in the catalog beside your drives as a read-only entry. It never contacts a bucket.
- **Never deletes.** It never deletes, moves, renames or writes to a drive, and has no delete command. Python 3.11+ standard library only; macOS and Linux (not tested on Windows).

## Quick start

```sh
uv tool install git+https://github.com/milesshebar/driveaudit     # or: pipx install git+https://github.com/milesshebar/driveaudit
driveaudit catalog /Volumes/NAS --name nas --reference --hash      # the source of truth
driveaudit catalog "/Volumes/Old Drive" --name old --hash          # the drive you want to retire
driveaudit dedupe                                                  # what do I have twice?
driveaudit reconcile old                                           # what exists ONLY on the old drive? (exit 1 if anything)
driveaudit reconcile old --list only-here                          # the paths
```

With two tiny invented drives (`nas` and `old`, two files in common) that looks like this:

```text
$ driveaudit catalog /mnt/nas --name nas --reference --hash
cataloging nas (/mnt/nas)
partial-hashing 0 size-collision files on nas
full-hashing 0 partial-collision files on nas
nas: 2 files, 22.0 B (complete; 0 unreadable, 0 symlinks skipped)

$ driveaudit catalog /mnt/old --name old --hash
cataloging old (/mnt/old)
partial-hashing 2 size-collision files on old
partial-hashing 2 size-collision files on nas
full-hashing 0 partial-collision files on old
full-hashing 0 partial-collision files on nas
old: 4 files, 65.0 B (complete; 0 unreadable, 0 symlinks skipped)

$ driveaudit dedupe
DUPLICATES
======================================================================
! catalog may be out of date: run `driveaudit verify` on a drive before acting on this list
verified (full SHA-256 match): 2 groups, 22.0 B reclaimable
probable (head+tail hash only): 0 groups, 0.0 B (NOT proven identical)

VERIFIED - top 2 by reclaimable space
----------------------------------------------------------------------
12.0 B x 2 = 12.0 B reclaimable on nas, old
    nas: docs/report.txt
    old: misc/report-old.txt
10.0 B x 2 = 10.0 B reclaimable on nas, old
    nas: photos/IMG_001.jpg
    old: photos/IMG_001_copy.jpg

$ driveaudit reconcile old
RECONCILE old  against  nas
======================================================================
files: 4  (65.0 B)   required evidence: verified

  verified           2 files     22.0 B   copy on reference, full SHA-256 identical
  probable           0 files      0.0 B   copy on reference, head+tail hash identical (middle unchecked)
  name_size          0 files      0.0 B   same name and size on reference, no hash to confirm
  none               2 files     43.0 B   ONLY HERE - no match on any reference

  ! 'old' was last cataloged 0.0 hours ago; run `driveaudit verify`
  ! reference 'nas' was last cataloged 0.0 hours ago

RESULT: NOT fully covered - 2 files (43.0 B) need attention. Do not retire this drive.

Where they are (top-level folders, largest first):
      22.0 B         1 files  misc
      21.0 B         1 files  photos

List them: driveaudit reconcile old --list only-here|unconfirmed

$ driveaudit reconcile old --list only-here
misc/notes.txt
photos/IMG_002.jpg
```

To work on it: `git clone https://github.com/milesshebar/driveaudit.git && cd driveaudit && uv sync && make check` (ruff + pytest).

## Walkthrough: a NAS and one old drive

```sh
# 1. Catalog the source of truth and an old drive. --hash also hashes files that could be
#    duplicates (same size as another file); it reads those files, so the drives must be mounted.
driveaudit catalog /Volumes/NAS --name nas --reference --hash
driveaudit catalog "/Volumes/Old Drive" --name old --hash

# 2. What do I have twice?
driveaudit dedupe

# 3. What exists ONLY on the old drive?
driveaudit reconcile old                       # summary; exit code 1 if anything is not covered
driveaudit reconcile old --list only-here      # the actual paths (control characters shown escaped)
driveaudit reconcile old --list only-here -0   # raw NUL-separated paths, for xargs -0

# 4. Plan the copy for the stragglers (nothing is copied), run it yourself, then check it.
driveaudit plan old --dest /Volumes/NAS/rescued --output plan.json --export-lists lists/
#    ...run the rsync command it prints (add -n first for a dry run)...
driveaudit verify-copy plan.json               # re-reads source and copy, compares SHA-256

# 5. Before you retire anything: is the catalog still true?
driveaudit hash old --baseline                 # once: full-hash every file, so --deep can check all content
driveaudit verify old --deep                   # re-walk and re-hash the drive against the catalog
driveaudit reconcile old --live                # re-stat the reference copies it relied on
```

Deleting is up to you. driveaudit has no delete command by design.

### Bucket listings

A listing is a catalog entry for a bucket, built from a file you produce yourself. driveaudit never
contacts a bucket, holds no credentials and never uploads, deletes or writes to one; it reads the file
and nothing else (the file is opened read-only and nothing is written next to it).

```sh
aws s3api list-objects-v2 --bucket example-bucket --prefix photos/ --output json > listing.json
driveaudit import-listing listing.json --name example-archive --location s3://example-bucket/photos
driveaudit reconcile usb --against example-archive      # matches are name_size, never verified

rclone lsjson -R --hash remote:example-bucket/photos > listing.json     # also supported
driveaudit import-listing listing.json --name example-archive --location s3://example-bucket/photos
```

- Both formats are parsed as one JSON document (object keys may contain line breaks). `--format auto`
  (the default) tells them apart; `--listing-time` records when the listing was taken (default: the file's
  modified time). `--location` is what was listed; keys are stored relative to its prefix.
- Stored per object: key, size, last-modified time and, when listed, the ETag and storage class (`aws`) or
  the MD5 hash and tier (`rclone`; rclone reports no ETag). Folder placeholders (keys ending in `/`, size 0)
  and rclone directory entries are skipped, not counted as files.
- **Matches against a listing are `name_size` only**: a listing has no content hashes, so it can hint that
  a file is in the bucket but cannot make it `verified`. `hash` and `verify` do not work on
  listings and a listing cannot be a `plan` source (there is nothing to mount, read or copy); `reconcile --live` cannot stat a bucket, so for a
  listing it says "needs a newer listing" and shows the listing's age. To refresh one, make a new listing
  and import it again under the same name.
- **A listing that may not be the whole bucket is untrusted.** A file that does not parse, a leftover
  `NextToken` / `NextContinuationToken` / `IsTruncated: true`, keys outside `--location` (use `--prefix photos/` with a trailing slash, or `--location s3://bucket`), a listing made with a delimiter (`CommonPrefixes`) or without `rclone lsjson -R`, a listing with no
  objects, or one with under half the objects of the previous import (like `catalog`, overridden with
  `--allow-shrink`; a listing with no objects is always incomplete, even the first one, and the way out for a bucket that really is empty is `forget`) is imported as **incomplete**
  and the previous rows are kept. Incomplete is a blocker in `reconcile` and shown as INCOMPLETE in `status`. A failed listing is
  never read as an empty bucket.
- **Encrypted or opaque backup repositories read as unknown.** driveaudit cannot see inside restic, Borg,
  Kopia, Arq, Duplicacy, rclone crypt or similar repositories: a listing of one shows only their
  opaque chunks. "No match" there means *unknown*, not "not backed up".
- Listings are identified by bucket and prefix, never by a path on disk: two listings of the same bucket
  with equal or nested prefixes overlap (refused unless `--allow-overlap`), and a listing never overlaps a
  local drive. Use `drives` to see each entry's kind, location, listing age and completeness.

### Cataloging drives as you plug them in

```sh
driveaudit watch --hash --ignore "Macintosh HD"
```

Polls `/Volumes` (macOS) every few seconds. Volumes already mounted when it starts are ignored
(`--include-existing` changes that); each newly mounted one is cataloged, hashed (with `--hash`) and
summarized against your reference drives. Unplug and re-plug a drive and it is re-cataloged,
incrementally. On Linux, point it at the right place: `--root /media --root /mnt` (it looks one level
down, and two for `/media/<user>/<label>`). `--once` scans once and exits. macOS may ask permission
for the terminal to read removable volumes the first time.

## Commands

| command | what it does |
|---|---|
| `catalog PATH [--name N] [--reference] [--offsite] [--hash]` | walk a mounted drive (or any folder) into the catalog |
| `import-listing FILE --name N --location s3://BUCKET[/PREFIX] [--format s3api\|rclone\|auto] [--listing-time ISO8601] [--allow-shrink]` | import a bucket listing file as a read-only catalog entry (never contacts the bucket) |
| `hash [DRIVE]` | hash duplicate candidates on mounted drives (partial pass on all, then full) |
| `watch` | catalog volumes as they appear |
| `drives` / `status` | list cataloged drives and listings: kind, role, age (listing age for listings), location, incomplete/unreadable, hashing pending |
| `mark NAME [--reference\|--no-reference] [--offsite\|--no-offsite]` | set or clear a drive's roles: source of truth, offsite (bare `mark NAME` means `--reference`) |
| `offsite [--source N...] [--min-evidence etag] [--list KIND [-0]] [--format json]` | what on the source of truth is proven offsite, only listed, or missing |
| `dedupe [--weak] [--format json]` | duplicate groups across and within drives, by evidence level |
| `reconcile DRIVE [--against N] [--min-evidence etag\|probable] [--live] [--list KIND [-0]]` | what exists only on this drive |
| `plan DRIVE... --dest DIR [--min-evidence etag\|probable] [--output plan.json] [--export-lists DIR]` | copy plan + rsync lists (never copies) |
| `plan DRIVE... --dest s3://BUCKET[/PREFIX] [--dest-listing L] [--storage-class C] [--rclone-remote R] [--output plan.json] [--export-lists DIR]` | upload plan + NUL, rclone and JSON lists (never uploads; see "Uploading to a bucket") |
| `prove DRIVE --against LISTING [--part-size N] [--list unknown\|different\|match] [--format json]` | prove local files against the S3 ETags of an imported listing (see "ETag proof") |
| `verify DRIVE [--deep]` | re-check a mounted drive against its catalog entry |
| `verify-copy plan.json [--quick]` | check a finished copy against its plan |
| `verify-upload plan.json --against LISTING [--prove] [--require-etag] [--storage-class C] [--format json]` | check an upload against its plan, using a listing imported after the upload |
| `forget NAME` | drop a drive from the **catalog** (never touches the drive) |
| `config` | show effective settings |

Exit codes: `0` ok · `1` the check found something (`reconcile` not fully covered, `offsite` anything not
proven offsite, `verify` / `verify-copy` / `verify-upload` differences, incomplete `catalog`, `prove` found a `different`
file) · `2` error · `130` interrupted.

## Offsite: what still needs offsite?

`mark NAME --offsite` (or `--offsite` on `catalog` or `import-listing`) gives a cataloged drive or an imported bucket listing the **offsite role**. Roles are independent flags: a drive can be a source of truth (`--reference`), offsite, both, or neither (`drives` shows `reference+offsite`). `mark NAME` with no flag still means `--reference`; `--no-offsite` clears the role. `offsite` then reports on the files of the source drives (reference drives, or `--source NAME`, repeatable) against every offsite target:

- **proven offsite**: the best evidence on an offsite target is `verified` (a full SHA-256 match against an offsite drive) or `etag` (a valid etag proof against a listing: the local file's recomputed S3 ETag equals the listed one; recorded by the etag step and read only while the local file and the listed object are unchanged). The label is always shown; `etag` is never called `verified`. `--min-evidence verified` counts only `verified` as proven (etag then reads as unproven); `--min-evidence probable` also accepts a head+tail match.
- **listed offsite but unproven**: only `name_size` (or `probable` or `etag` below the bar). `name_size` never counts as covered: a listing has no hash, so a same-name, same-size object is a hint, not a copy.
- **not offsite**: no match on any offsite target.

A drive that is both source and offsite does not cover itself: for its own files it is never a target, though it can be a target for another source. The report says so in a warning (use `mark NAME --no-reference` if the drive is only a backup). Each file is attributed to the target holding its best match, so the per-target numbers add up to the files matched, not to what a target holds in all.

```text
$ driveaudit offsite
OFFSITE  nas  against  cold, example-bucket
======================================================================
files: 5  (14.6 KB)   required evidence for proven: etag

  PROVEN OFFSITE            3 files     7.8 KB
      verified              1 files   1000.0 B   full SHA-256 identical on an offsite drive
      etag                  2 files     6.8 KB   S3 ETag recomputed from the local file equals the listed ETag (not SHA-256)
  LISTED, UNPROVEN          1 files     2.0 KB   listed on an offsite target, not proven
      name_size             1 files     2.0 KB   same name and size only; nothing confirms the content
  NOT OFFSITE               1 files     4.9 KB   no match on any offsite drive or listing

Offsite targets (source files whose best match is there):
  cold (drive): 1 files 1000.0 B  [proven 1, unproven 0]
  example-bucket (listing): 3 files 8.8 KB  [proven 2, unproven 1]

Storage classes of matched objects:
  DEEP_ARCHIVE               1 files     3.9 KB  (needs restore)
  STANDARD                   2 files     4.9 KB

  ! source 'nas' was cataloged 0.0 hours ago
  ! offsite drive 'cold' was cataloged 0.0 hours ago
  ! listing 'example-bucket' was taken 2.0 days ago
  ! 1 files (3.9 KB) are offsite only in an archive storage class (DEEP_ARCHIVE, GLACIER): they count as offsite but need a restore before anyone can read them
  ! note: encrypted or opaque backup repositories (restic, Borg, Kopia, Arq, Duplicacy, rclone crypt) read as unknown: driveaudit cannot see inside them, so files kept only there show as not offsite or unproven

RESULT: NOT all proven offsite - 2 files (6.8 KB) still need attention.

List them: driveaudit offsite --list proven|unproven|missing  [-0]
```

`--list proven|unproven|missing` prints paths (control characters shown escaped; `-0` prints raw NUL-separated paths for `xargs -0`); with more than one source each line is `NAME:path`. Exit code `1` when any file is not proven offsite or there is a blocker.

**Storage classes.** Each matched object's storage class is shown. `GLACIER` and `DEEP_ARCHIVE` objects count as offsite, when the file is proven, but carry a warning with counts and bytes: nobody can read them until they are restored. A file whose only listed copy is in an archive class and is not proven (a `name_size` match) does not count; it gets its own warning line and the JSON `archive.unproven_*` fields. `GLACIER_IR` (instant retrieval) and the other classes are readable and get no warning. A file that also has a readable copy at the same evidence level is not flagged. Intelligent-Tiering archive tiers do not show in a listing's storage class, so they are not detected.

**Blockers and warnings.** An incomplete or untrusted listing is a blocker (a failed listing is never an empty bucket), as is a source with no files (wrong mount or empty catalog: nothing is not "all proven"), as are an incomplete source or offsite drive catalog and a source and an offsite drive that overlap. Warnings (not blockers): catalogs and listings older than 30 days are marked `STALE`, entries skipped on a source (symlinks, skip rules) are outside the report, and the age of every input is printed.

**Encrypted or opaque backup repositories read as unknown.** restic, Borg, Kopia, Arq, Duplicacy, rclone crypt and the like store files in a form driveaudit cannot see inside, so a file backed up only there shows up here as "not offsite" or "unproven". "No match" in that case means unknown, not "not offsite"; the report prints a note to that effect whenever it reports files that are not proven.

`--format json` prints, with the top-level keys `sources`, `targets` (per target: `kind`, `holds`, `proven`, `unproven`, each `{files, bytes}`), `required_evidence`, `all_proven`, `answers` (`proven`, `unproven`, `missing`, each `{files, bytes, by_evidence: {verified|etag|probable|name_size: {files, bytes}}}`), `storage_classes`, `archive` (`classes`; `files`, `bytes` for proven files needing a restore; `unproven_files`, `unproven_bytes`), `warnings`, `blockers` and `notes`; `--include-files` adds `files`, one row per source file with `answer`, `evidence`, `match` (target, path, storage class) and `archive`.

`reconcile` and `plan` still pool every reference and still require `verified` to retire a drive. `--min-evidence etag` (and `probable`, which is weaker) lets a valid etag proof against a reference listing lift a file to `etag`; at the default `verified` bar etag proofs never count. Without it etag proofs never count as covered (`reconcile` says how many it ignored).

## Configuration

Flags beat `$DRIVEAUDIT_DB` / `$DRIVEAUDIT_CONFIG` beat the config file beat defaults. The config file
is `--config`, else `$DRIVEAUDIT_CONFIG`, else `~/.config/driveaudit/config.toml`. A
`driveaudit.toml` in the current directory is deliberately **not** picked up (it could be sitting on the
drive you are cataloging and silently exclude its files). The config in use is printed on stderr. See
[`examples/driveaudit.toml`](examples/driveaudit.toml). The catalog defaults to
`~/.local/share/driveaudit/catalog.db`. No paths are baked in.

## Safety model

1. **Drives and buckets are only read.** driveaudit never uploads to, deletes from or writes to a bucket and
   holds no credentials; a bucket enters the catalog only as a listing file you made. **Drives are only read.** Files are opened read-only. The only things driveaudit writes are its own
   SQLite catalog and files you ask for with `--output` / `--export-lists`. It refuses to write those onto
   a cataloged drive or over an existing file (without `--force`), never through a symlink at the end of
   the path. A new output file is created directly with mode 0600; with `--force` a fresh 0600 file is
   written next to it and renamed over it, so an existing inode (a hard link, a world-readable file) is
   replaced, never reused. It refuses to keep its catalog inside a tree it is cataloging, and refuses a
   plan destination inside a source drive.
2. **Nothing deletes.** There is no delete, move or "clean up" code path anywhere. `forget` edits the
   catalog only.
3. **Symlinks below the root are not followed, and filesystem boundaries are checked** (see "Isolation and
   its limits" below for exactly what is and is not guaranteed). Other volumes mounted inside a tree are not
   crossed (`--cross-devices` to opt in). Skipped counts are stored and shown. Sockets, devices and the
   like are skipped. Hard links are listed once per path but not counted as wasted space.
4. **A half-seen drive is not trusted.** If a drive is unplugged mid-walk, or any folder is unreadable, no
   rows are removed anywhere (not just under the unreadable folder), the drive is marked INCOMPLETE and
   `reconcile` will not call it covered. A walk that finds nothing in a catalog that had files is always held
   back, and so is one that finds under half of the previously cataloged files (`--allow-shrink` to
   accept); that half-size rule applies only once the catalog already had at least 100 files, so a
   smaller catalog that shrinks (but not to empty) is accepted as a normal complete walk. The rows and sizes the
   walk did reach before stopping are still updated, so the catalog is not byte-for-byte what it was.
5. **Hashes are tied to the file they describe, by size and mtime.** A hash is stored only if the file
   still has the size and mtime it was cataloged with (and the catalog row still does), and is discarded
   when a re-walk sees either change. Pointing `hash` at the wrong volume is caught when the OS reports a
   volume UUID that differs, and by the recorded root inode and the size and mtime check; where no UUID is
   available a different volume holding files with identical size and mtime would be hashed. The limit: an
   edit that keeps both size and mtime (`cp -p`, `touch -r`, FAT's 2-second mtimes) is invisible to
   metadata. Only `verify --deep` re-reads content, and only for files that have a stored hash: it
   reports files with no full hash as content-unverified (exit 1), and files with only a head+tail hash
   as partially checked. `driveaudit hash DRIVE --baseline` full-hashes every file that has no full hash
   (this reads those files, including ones that are unique by size); it exits 1 if any remain missing.
6. **Two drives with one label are not merged, and one drive is not counted twice.** Where the OS gives
   a volume UUID, a second physical drive called "Backup" gets its own entry; if the UUID is unavailable
   on either side and the mount point differs, it also gets its own entry. A path that overlaps (same,
   nested, or same UUID as) an already-cataloged drive is refused unless `--allow-overlap`, because the
   same files would otherwise look like their own backup.
7. **Concurrent catalogs of one drive do not overwrite each other.** Each walk gets a generation number
   inside a write transaction; row batches, the sweep that removes vanished files and the final
   completion record are each written only while the walk is still the newest one, under the same
   write lock as the check. An older walk finishing late writes nothing more and is reported
   incomplete. This covers walks of the same catalog file; it says nothing about two different
   catalog files.

### Isolation and its limits

- Walking, hashing, `verify --deep`, `reconcile --live` and `verify-copy` open every directory below the
  root relative to its parent's file descriptor with `O_NOFOLLOW`, so a symlink below the root is refused
  rather than followed. Which filesystem policy each uses differs: a walk (`catalog`, and the walk inside
  ordinary `verify`) uses the options given on the current command line and config; hashing, `verify
  --deep` hashing and `reconcile --live` use the policy stored when the drive was cataloged (stay on the
  root's filesystem unless it was cataloged with `--cross-devices`); `verify-copy` always stays on one
  filesystem per folder and ignores that setting.
- The root path itself may be a symlink when you give it (that is your choice). The walker remembers the
  root's device and inode and stops with "different volume or directory" if the path stops leading to
  it. Hashing, `reconcile --live` and every `verify` (metadata, deep, and for an empty catalog too)
  compare the root's inode with the one recorded at catalog time before reading anything; a mismatch is
  an error. Catalogs made before the inode was recorded cannot be compared, so `verify` refuses a root
  that is a symlink for them and hashing skips the comparison.
- Not guaranteed: the walker lists a directory and then stats its entries, so a file replaced between
  those steps is recorded as it was at stat time. `verify-copy` (quick and full) reads source and copy
  without following a symlink below their folders and always stays on one filesystem per folder; plan
  files do not record `--cross-devices`, so a plan whose source needed it cannot be verified, and
  `verify-copy` has no recorded root inode to compare (it uses the plan's paths as given). Someone who
  can write to a drive while you catalog it can make the catalog wrong (it is a snapshot), but cannot, by
  swapping directories for symlinks, make driveaudit read files outside the root. Root inode comparison
  is weak for a volume root (volume roots commonly share one inode number); it is meant to catch a
  replaced folder or a symlink, not to prove which volume is mounted.

## How matching works, and where it stops

| level | meaning | counts as "covered"? |
|---|---|---|
| `verified` | same size **and** same full SHA-256 | yes (default) |
| `etag` | a local file's recomputed S3 ETag equals the ETag of a listed object, written by `prove` (see "ETag proof"; not a SHA-256 match, never called `verified`) | in `offsite`; in `reconcile`/`plan` only with `--min-evidence etag` |
| `probable` | same size and same partial hash: SHA-256 of the first 8 KiB + last 8 KiB (whole file if ≤ 16 KiB) | only with `--min-evidence probable` |
| `name_size` | same size and same Unicode-normalized file name, no hashes | never |
| none | everything else; a size match alone is never a match | never |

If both files have a full hash and they differ, they are different, whatever else agrees.

**Hashing is staged to stay cheap.** Walking reads no file contents. `hash` partial-hashes only files that
share a size with another file, then full-hashes only files whose partial hash collides with another
file's. Unique-size files are not read unless you ask with `hash --baseline`, which is why the default is
fast on big drives, and why a drive you have not hashed shows `name_size` at best.

**Limits you should know about**

- *Partial hashes are not proof.* Two same-size files that differ only in the middle (a re-render, an
  edited container) share a partial hash. That is why `probable` is not enough by default and why the full
  stage exists. Run `hash` until `drives` shows nothing pending.
- *Verification needs the files readable.* A full hash needs the drive mounted. Matches against a drive
  that is not mounted rest on hashes from when it last was.
- *The catalog is a snapshot.* `reconcile` reports what the catalog believes. Drives change. Before
  retiring anything, run `verify` (and `--deep` if it matters) on the drive, and `reconcile --live` for
  the reference copies (live is a metadata check only: it re-stats each matched reference file for size and
  modification time, and fails if a reference is not mounted; it does not re-read content). For example, a drive cataloged months earlier read as
  almost entirely redundant, and was mostly unique once it was re-walked.
- *Skipped is not covered.* Folders and files matched by the skip rules (`.Trashes`, `@Recycle`, Time
  Machine trees, `.DS_Store`, `*.tmp`, anything you add in `[scan]`), symlinks, special files, other
  volumes and unreadable entries are outside the catalog. Each is counted, stored and shown as a
  warning by `reconcile`. Look at that line before trusting a "covered" result; the skip rules match
  folder names at any depth.
- *Content, not metadata.* Matching ignores mtime and permissions; macOS extended attributes, resource
  forks and sidecar metadata are not compared.
- *Scale.* Reconcile and dedupe hold the relevant file records in memory (fine for a few million files).
- *A truncated listing can still slip through.* A walk that finds less than half of what was cataloged
  is held back, but only for catalogs of at least 100 files (a walk that finds nothing in a non-empty
  catalog is always held back), and an unmounted share that lists 60% of its files looks like a
  shrunken drive. `verify` and `--live` exist for exactly this.
- *Plans are checked, not trusted.* `plan` exits 1 if its inputs had blockers (incomplete drive, overlap)
  and `verify-copy` then cannot pass; it also checks the source's modification times and volume UUID
  against the plan, and that every copy is a regular file really under the destination folder.

## ETag proof: local files against a bucket listing

`driveaudit prove LOCAL --against LISTING` shows, without downloading anything, that local files match
objects in an imported bucket listing. It recomputes each file's S3 ETag with `hashlib` and compares it
with the listed one: the hex MD5 for a single-part object, or for a multipart object the MD5 of the
concatenated part MD5s plus `-N`. A multipart ETag does not record the part size, so the candidates are
inferred from the object size and `N` (common tool defaults such as 8, 10, 16, 20, 25 and 64 MiB, any
power-of-two MiB and the smallest whole-MiB size that gives N parts, within S3's limits: parts of at least 5 MiB, at most 10,000); `--part-size BYTES` tries
one more. Only files whose size equals a listed object's size and whose key or name matches are read, once each: every
candidate layout and the file's SHA-256 are computed in that one read, and the SHA-256 is stored on the
catalog row (only if size and mtime still match), so the file also gains a full hash. If the row already holds a different full hash for the same size and mtime, `prove` warns, keeps the stored one and counts it in the summary. Each file's proofs are committed as soon as it is read. ETag values are stored as listed and compared ignoring case. Proofs are stored
and survive until the local file or the listed object changes.

| result | meaning |
|---|---|
| `match` | the recomputed ETag equals the listed one: evidence level `etag` |
| `unknown` | could not be decided: a multipart ETag that matches no guessed layout, no possible layout, or an ETag that is not an MD5 |
| `different` | a plain 32-hex ETag that is not the file's MD5, on an object with the same key and size. A file paired only by name and size is never `different`: its mismatch is `unknown` |

What `etag` evidence means, and does not:

- It sits between `probable` and `verified` and is never called "verified": it covers every byte, but
  it is MD5-based, and it describes the object **as of the listing**; the bucket may have changed since.
  An archived object (Glacier, Deep Archive) cannot be re-read to check.
- ETags of SSE-KMS and SSE-C objects are not MD5s of the content and will never match. A listing does
  not say how an object was encrypted, so such an object can show up as `different` (single part) or
  `unknown` (multipart). Treat `different` as "look at this one", not as proof the object is damaged. When a run has ten or more `different` results and no plain-MD5 match, `prove` prints a stderr hint that the bucket probably uses SSE-KMS or SSE-C.
- A multipart mismatch under guessed layouts is `unknown`, never `different`: the upload may have used
  a part size that is not a candidate.
- Encrypted or opaque backup repositories (restic, Borg, Kopia, Arq, Duplicacy, rclone crypt and the
  like) read as `unknown`: driveaudit cannot see inside them, so "no match" means unknown, not
  "not offsite".
- `rclone lsjson` reports no ETag. With `--hash` it reports an MD5 that S3 provides only for
  single-part objects (or when rclone stored its own checksum at upload); otherwise it is empty. An
  imported rclone listing therefore has an MD5 and no ETag. A file whose MD5 equals that value counts
  as an `etag` match, labeled "MD5 reported by rclone" (stored in the ETag column); a mismatch is
  `unknown`, never `different`.

`prove` prints counts of match, unknown, different and skipped (no same-size object, changed since
cataloged, unreadable), plus the bytes read. Exit `1` if any file is `different` (also printed on
stderr), `0` otherwise: `unknown` is a normal outcome. The local drive must be mounted; the same
root and volume checks as `hash` apply. `--list RESULT` prints the local path and object key of one
group. `offsite` counts `etag` evidence as proven (labeled `etag`); `reconcile` and `plan` count it only
with `--min-evidence etag`.

## Uploading to a bucket

driveaudit still never uploads. `plan --dest s3://BUCKET[/PREFIX]` writes down what should go to the
bucket, you (or rclone, or your own script) upload it, and `verify-upload` checks a fresh listing of the
bucket against the plan afterward.

```sh
aws s3api list-objects-v2 --bucket example-bucket --output json > before.json   # optional, see conflicts
driveaudit import-listing before.json --name example-bucket --location s3://example-bucket
driveaudit plan old --dest s3://example-bucket/rescued --storage-class DEEP_ARCHIVE \
    --export-lists lists/ --output plan.json
#    ...run the rclone command it prints (add --dry-run first), or upload from lists/upload.json...
aws s3api list-objects-v2 --bucket example-bucket --output json > after.json
driveaudit import-listing after.json --name example-bucket --location s3://example-bucket   # refresh it
driveaudit verify-upload plan.json --against example-bucket --prove
```

**The plan.** The selection is the same as a folder plan's: every file the references do not cover at
`--min-evidence`, once per distinct content. Each file gets the key `PREFIX/<drive name>/<relative path>`.
`--export-lists DIR` writes, for every source drive, `<drive>.files0` (NUL-separated paths, for `xargs -0`)
and `<drive>.rclone-files` (one path per line, for `rclone copy --files-from-raw`), plus one `upload.json`
with the source path, key, size, mtime and SHA-256 (when known) of every object. Lists are new 0600 files and
are never overwritten. The printed `rclone copy` command uses `--ignore-existing`, so it never replaces an
object that is already there; `--rclone-remote NAME` puts your remote's name in it (default `REMOTE`), and
`--storage-class` adds `--s3-storage-class`. The plan prints the object count, the bytes and the number of
small objects (under 128 KiB): some storage classes bill a minimum size or add overhead per object, so many
small objects can cost more than their bytes suggest.

**Left out of the lists, and named.** A file is left out, with the reason, when:

- its name cannot be carried: not valid UTF-8 (an S3 key must be), a line break (the rclone list holds one
  name per line), another control character (S3 lists these as needing special handling), or a key longer
  than 1,024 bytes;
- its key is taken: the destination listing has an object at that key with a **different size** (a
  conflict: never overwritten), or another file in the plan maps to the same key.

An object at the key with the **same size** is not uploaded again, and `verify-upload` passes it only with
an ETag proof. Keys already in the bucket are known only from an imported listing that covers the
destination (`--dest-listing NAME`, or the one listing that covers it); the plan prints when that listing
was taken and warns when it is more than a day old. Without one the plan says that conflicts are unknown;
`--ignore-existing` still keeps rclone from overwriting, so an object that was already at a key is skipped,
and `verify-upload` fails it (see `pre_existing`) unless its ETag is proven. An incomplete destination
listing is a blocker.

**`verify-upload`** needs a listing taken after the plan was made (an older one, or an incomplete one, is a
blocker) whose location covers the destination. For each planned file it reports one of:

| result | meaning |
|---|---|
| `etag` | the object is at its planned key with the planned size, and a valid etag proof says the source file's recomputed S3 ETag equals the listed one (for an rclone listing: the MD5 rclone reported, labeled as such) |
| `size_only` | the object is there with the planned size; nothing confirms the content (labeled "size only" in the result) |
| `pre_existing` | the object has the planned size but was, or may have been, there before the plan (the plan found it; its last-modified time in an `aws s3api` listing is earlier than the plan; or, with an rclone listing, the plan had no destination listing at most a day old to show the key was empty), and no ETag proof shows it is this file: this upload may not have written it |
| `missing` | no object at the planned key |
| `size_mismatch` | an object of another size is at the key |
| `etag_different` | a plain-MD5 ETag at the key differs from the source file's MD5 (a bad upload, a changed source, or SSE-KMS/SSE-C) |
| `not_uploaded` | the plan left it out of the lists (a conflict or a name the tools cannot carry) |

and, when a storage class is expected (the plan's `--storage-class`, or `verify-upload --storage-class`),
counts every object listed with another class as a wrong storage class. Objects whose listing has no
storage class are counted and not checked.

`--prove` reads the source files (they must be mounted; `--source DRIVE=PATH` if they moved) and
recomputes their ETags against exactly the planned keys, using the same code and rules as `prove`, and
stores the proofs, so a later run without `--prove` still sees them. A proof counts only while the source
file has the size and mtime it was planned with and the listed object is unchanged. Without `--prove`,
proofs already made with `prove` against this listing count.

An rclone listing shows each file's modification time, not its upload time, so with one a size match counts
as `size_only` only when the plan had a destination listing at most a day old that did not show the key;
otherwise it is `pre_existing` and fails. Even then, an object put at the key after that listing cannot be
told apart from an upload, so `verify-upload` warns; `--prove` or an `aws s3api` listing settles it. The
check that a listing was taken after the plan uses the listing file's modification time when the listing
carries no time of its own: import the file the listing command wrote, not a copy. A later `prove` run that pairs the same file and object by name only never
replaces a same-key `different` with `unknown`.

Exit code `0` when every planned file is there with the right size and class and nothing is missing,
mismatched, pre-existing, different or left out; the result then says `PASS (size only for N files)` when some are not
ETag-proven. `--require-etag` makes size-only files fail too. Otherwise `1`.

**What an ETag match proves.** It proves the transfer: the object holds the bytes the source file had when
it was read. It does not prove the source file was good to begin with (a file that was already damaged
uploads, and proves, just as well), and like every listing it describes the bucket as of the listing.

## Privacy

The catalog, plan files and rsync and upload lists contain **every file path on your drives**. They are created
new files created readable by you only (0600). A catalog folder that driveaudit has to create is 0700. Folders
that already exist (a catalog folder you made, a `--export-lists` folder, a plan's parent) keep whatever
permissions they have, and so does an existing catalog file, so check them. Do not post or share them. `forget` removes a drive from
the catalog and vacuums the file; the SQLite `-wal`/`-shm` files next to it are temporary.

The CLI is the whole interface; `--format json` is there for anything you want to build on top.

## More

[ARCHITECTURE.md](ARCHITECTURE.md) · [CHANGELOG.md](CHANGELOG.md)

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Miles Shebar.
