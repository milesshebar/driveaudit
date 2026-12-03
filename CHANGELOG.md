# Changelog

## Unreleased

- `import-listing`: import a bucket listing (`aws s3api list-objects-v2 --output json` or
  `rclone lsjson -R --hash`) as a read-only catalog entry. driveaudit still never contacts a bucket,
  holds no credentials and never writes to a drive or bucket.
- Catalog schema 2 (migrates automatically, in place): drive `kind` (`drive` or `listing`), listing time
  and format, an `is_offsite` flag , per-object `etag`, `storage_class` and `md5`, and an
  `etag_proofs` table (written by `prove`). Existing entries read as plain drives. A catalog written by this version
  is refused by 1.0.0.
- A listing that cannot be trusted to be the whole bucket (unparseable file, leftover pagination token,
  keys outside the location, no objects, or under half the previous import) is stored as incomplete, keeps
  the earlier rows, and is a blocker in `reconcile`; it is never read as an empty bucket.
- Matches against a listing are `name_size` only. Evidence level `etag` (between `probable` and
  `verified`) comes from `prove` only (see below).
- `hash`, `verify`, `watch`, `reconcile --live`, overlap detection, `dedupe`, `plan`, `catalog`, `drives`
  and `mark` understand listings: listings are never hashed, verified or treated as mounted volumes;
  `reconcile --live` reports "needs a newer listing"; listings overlap by bucket and prefix, never by
  disk path; `dedupe` does not ask you to mount or hash a bucket; `plan` refuses a listing as a source
  (a bucket destination gets upload lists; see below).
- Docs: encrypted or opaque backup repositories (restic, Borg, Kopia, Arq, Duplicacy, rclone crypt) read
  as unknown, since driveaudit cannot see inside them.
- Offsite role: `mark NAME --offsite` / `--no-offsite`, `catalog --offsite`, `import-listing --offsite`; `drives` shows the role.
- `offsite`: for every file on the source of truth, proven offsite (`verified` or `etag`, always
  labeled), listed offsite but unproven (`name_size` never counts), or not offsite. Per-target and
  per-storage-class totals; `GLACIER` and `DEEP_ARCHIVE` count as offsite with a restore warning;
  incomplete or untrusted listings are blockers; stale inputs, skipped entries and overlap warn;
  `--list proven|unproven|missing [-0]`, `--format json`. Encrypted or opaque backup repositories
  (restic, Borg, Kopia, Arq, Duplicacy, rclone crypt) read as unknown, and the report says so.
- `reconcile` and `plan` accept `--min-evidence etag`; the default stays `verified`, and etag proofs
  count only at the `etag` or `probable` bar (never at `verified`). `reconcile --format json` gains an
  `etag` key in `counts` (additive; always present).
- `offsite`: a source with no files is a blocker; the archive warning and `archive` totals count proven
  files only, with separate `unproven_*` figures; a source that is also an offsite target gets a hint.
- Fix: opening a 1.0.0 (rollback-journal) catalog from several processes at once could fail with
  "database is locked" while switching it to WAL, because SQLite can refuse that switch without
  waiting out the busy timeout. The switch is now retried for up to the same 60 seconds.

### ETag proofs

- `prove LOCAL --against LISTING`: recompute S3 ETags (single-part MD5, multipart MD5-of-part-MD5s plus
  `-N` with the part size inferred from object size and part count, or `--part-size`) from local files
  and compare them with an imported listing, without downloading anything. One read per file also yields
  its SHA-256, stored as its full hash.
- New evidence level `etag`, between `probable` and `verified`; results are `match`, `unknown` (multipart
  mismatch under guessed layouts, non-MD5 ETags such as SSE-KMS) and `different` (plain MD5 mismatch).
  Never labeled "verified". An rclone listing's reported MD5 is compared the same way (mismatch: unknown).
- `different` needs the same key and size; a name-and-size pairing that mismatches is `unknown`. ETags are
  compared ignoring case and stored as listed. Part sizes also include 10, 20 and 25 MiB and the smallest
  whole-MiB size for N parts. Proofs commit per file; a stored full hash that disagrees with the fresh
  SHA-256 is warned about and kept; ten or more mismatches with no match hint at SSE-KMS/SSE-C.

### Upload lists

- `plan --dest s3://BUCKET[/PREFIX]`: the same selection as a folder plan, written as upload lists for
  another tool (driveaudit still never uploads): per drive a NUL-separated list and an rclone
  `--files-from-raw` list, plus `upload.json` (source path, key, size, mtime, SHA-256). Prints object
  count, bytes and small objects (under 128 KiB), and an `rclone copy --ignore-existing` command
  (`--rclone-remote`, `--storage-class`).
- Names the tools cannot carry (not UTF-8, line breaks, other control characters, keys over 1,024 bytes)
  and conflicts (a key taken by an object of another size in an imported destination listing, or by
  another file of the plan) are left out of the lists and named; same key and size is not uploaded again.
  `--dest-listing` picks the listing; without one, conflicts are reported as unknown. An incomplete
  destination listing is a blocker.
- `verify-upload PLAN --against LISTING`: per planned file `etag`, `size_only`, `missing`,
  `size_mismatch`, `pre_existing` (same size but already there before the plan, or, with an rclone listing and no
  fresh destination listing at plan time, possibly there; and not ETag-proven),
  `etag_different` or `not_uploaded`, plus wrong storage class. Size-only results are
  labeled as such; `--require-etag` fails on them; `--prove` reads the sources and stores ETag proofs for
  exactly the planned keys. A listing older than the plan, or incomplete, is a blocker.
- Bucket plans are plan file version 2 (`dest_kind: "bucket"`); folder plans stay version 1.
  `verify-copy` refuses a bucket plan and `verify-upload` a folder plan.
- `prove`: a name-only pairing (`unknown`) no longer overwrites a stored same-key `different` for the
  same file version and listed ETag.
- Docs: an ETag match proves the transfer, not that the source file was good.

## 1.0.0

First release.

- Package `driveaudit` (src layout, Python 3.11+, no runtime dependencies) and `driveaudit` CLI.
- `catalog`: metadata walk into SQLite; staged SHA-256 hashing (partial where sizes collide, full where
  partial hashes collide); generation-based refresh that drops deleted files only after a complete walk.
- `watch`: poll for newly mounted volumes (macOS `/Volumes`, Linux `/media` `/mnt`), catalog each.
- `dedupe`, `reconcile` (against declared source-of-truth drives, `--live` re-check), `plan` (rsync
  lists, never copies), `verify` (catalog vs disk, `--deep` re-hash), `verify-copy`.
- Config file, environment and flags; nothing machine-specific in the code.
- Test suite on synthetic drives (duplicates, renames, size/mtime collisions, unicode and odd names,
  symlinks, permission errors, unplugged mid-walk, mocked mounts).

### Design decisions

- Coverage requires a **full-hash** match (or `--min-evidence probable`, explicitly); a head+tail match
  alone is never "safe".
- Duplicate groups are keyed on size **and** hash.
- A walk is idempotent and generation-stamped instead of resumable; rows are removed only after a complete
  walk, by the newest walk only.
- Hard links are recorded and not counted as wasted space.
- A drive label shared by two physical drives never merges them; one drive is never cataloged twice.
- Everything that could mislead is counted and shown: skipped folders/files, symlinks, other volumes,
  unreadable entries, incomplete catalogs.
- New output files are created 0600, never written through a symlink at the end of the path or onto a cataloged drive.
- Config is never read from the current directory.
- With `--force`, output is written to a fresh private temporary file and renamed into place, so an
  existing file (a hard link, a world-readable one) is replaced, never truncated or kept; without it the
  file is created directly and must not already exist.
- `verify --deep` says plainly when files had no full-hash baseline (content not verified) and exits 1;
  `hash --baseline` stores full hashes for every file.
- File reads below a cataloged root refuse a symlink at any path component; concurrent catalogs of one
  drive cannot overwrite each other's rows; `reconcile --live` is a blocker if a reference is not mounted.
- Walk bookkeeping (generation bump, completion, totals) is one write transaction conditioned on the walk
  still being the newest; the walker lists directories through descriptors and checks the root's
  device and inode; hashing and verification refuse a changed root inode and a filesystem change;
  `hash --baseline` exits 1 while baselines are missing.
- Registration (name, overlap check, upsert) is one write transaction; the same volume UUID under two paths is an overlap blocker; the schema migration locks before it inspects.
- `verify` checks the recorded root identity before walking (also for empty catalogs); `verify-copy --quick` uses the same descriptor-relative checks as the full mode.
- A walk with unreadable folders removes no rows at all.
