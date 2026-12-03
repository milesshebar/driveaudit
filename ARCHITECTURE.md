# Architecture

A small, dependency-free pipeline over one SQLite file.

```
 mounted drive ──► walker ──► catalog (SQLite) ──► matching ──► dedupe / reconcile / plan / upload
        │                         ▲                                      │
        └──► hasher ──────────────┘                                      ▼
                                                           verify (catalog vs disk), verify-copy
 volumes ──► watch (poll + identify + catalog)
 listing file (aws / rclone JSON) ──► listing (parse, guards, one transaction) ──► catalog (kind='listing')
```

## Modules (`src/driveaudit/`)

| module | job |
|---|---|
| `walker.py` | Read-only depth-first walk. No symlink following, no crossing volumes, error list, `DriveGone` when the root disappears or changes device. |
| `hasher.py` | Partial (head+tail 8 KiB) and full SHA-256 via `pread` on an `O_NOFOLLOW` fd; refuses a file whose size/mtime differ from what was cataloged (`FileChanged`). |
| `etag.py` | `prove`: recompute S3 ETags (single-part MD5, multipart MD5-of-MD5s plus `-N`) and decide match / unknown / different. One sequential read per file feeds the whole-file MD5, every candidate part layout and SHA-256 together. Writes `etag_proofs`. |
| `db.py` | Schema (`drives`, `files`, `walk_errors`), `user_version` check, small shared queries. |
| `catalog.py` | Orchestrates a walk into the DB (generation sweep, truncation guard, name resolution) and the staged hashing. |
| `listing.py` | Imports a user-made bucket listing: whole-file `json` parse of `aws s3api` and `rclone lsjson` output, completeness guards, one write transaction, bucket-and-prefix identity. Reads the file, never touches a bucket. |
| `volumes.py` | Find mount points under roots; best-effort volume UUID via `diskutil`/`findmnt` (argument lists, timeouts, no shell). |
| `watch.py` | Polling loop; baseline/settle/replug logic. All system access is injected, so tests need no mounts. |
| `matching.py` | The one definition of "same file": `Evidence` levels, `compare()`, and `ReferenceIndex` (an O(1) lookup that is tested to agree with `compare()` exhaustively). |
| `offsite.py` | The "what still needs offsite" report: source files vs the targets carrying the offsite role (drives and bucket listings), three answers, storage-class and blocker/warning handling. Reuses `ReferenceIndex` and `reconcile`'s warning helpers. |
| `upload.py` | Bucket destinations: `build_bucket_plan` (the plan selection plus object keys, names the tools cannot carry, conflicts with an imported destination listing), NUL / rclone / JSON upload lists, and `verify_upload` against a fresh listing (with `--prove`, through `etag.prove_drive` on explicit pairs). Never uploads. |
| `dedupe.py` / `reconcile.py` / `plan.py` / `verify.py` | The reports. They only read the catalog (and, for `--live`, `verify`, `verify-copy`, stat/read the drives). |
| `cli.py` | argparse front end, output-path guards, exit codes. |
| `config.py` / `util.py` | Settings resolution; path codec, NFC names, safe-path helpers. |

## Data model (schema version 2)

`drives(drive_name PK, mount_path, volume_uuid, is_reference, walk_gen, walk_complete, totals, skipped_* , error_count, kind, listing_time, listing_format, is_offsite)`
`files(drive_name, rel_path UNIQUE, file_size, mtime_ns, link_key, partial_hash, full_hash, seen_gen, etag, storage_class, md5)`
`etag_proofs(local_drive, local_rel, local_size, local_mtime_ns, listing_drive, listing_rel, etag, result, part_size, checked_at)`

- **Schema v2** is the v1 tables plus columns added by `ALTER` (every v1 row reads as `kind = 'drive'`) and
  the `etag_proofs` table, applied in `db.connect` under the same `BEGIN IMMEDIATE` as the v1 column
  migration. A catalog with a newer `user_version` is refused.
- **A listing is a `drives` row with `kind = 'listing'`.** `mount_path` is the normalized location
  `s3://bucket[/prefix]`; `volume_uuid` and `root_ino` stay NULL; `walk_complete` means the completeness
  guards passed; `listing_time` is when the listing was taken; `listing_format` is `s3api` or `rclone`. Its
  objects are `files` rows: `rel_path` is the key relative to the prefix, `mtime_ns` the last-modified time,
  hashes NULL. `etag` is the S3 ETag as listed (quotes stripped, `aws` only); `md5` is the MD5 a tool
  reported as a hash (`rclone lsjson --hash` `Hashes.MD5`, lowercase hex). `rclone lsjson` has no ETag field
  (its item fields are `Path`, `Name`, `Size`, `ModTime`, `IsDir`, `IsBucket`, `Hashes`, `Tier`, `MimeType`,
  `ID` and others, per `rclone lsjson --help`), so for rclone imports `etag` is NULL and `md5` is set only
  when rclone could get one. `storage_class` is `StorageClass` (`aws`) or `Tier` (`rclone`).
- `etag_proofs` and `is_offsite` are created here and written or read by later steps; `db.etag_proofs()`
  returns the still-valid `match` proofs (the local size/mtime and the listing object's size and
  ETag-or-MD5 must be unchanged).

- **Generations.** Each walk bumps `walk_gen`; every file seen is upserted with `seen_gen = gen`. Only after
  a *complete* walk are rows with an older `seen_gen` deleted, except under folders the walk could not read.
  Interrupt it, unplug it, or get a truncated listing and nothing is deleted.
- **Hash validity.** The upsert keeps `partial_hash`/`full_hash` only when size and mtime are unchanged;
  hashing stores a hash only when the file still matches its catalog row. A hash therefore always describes
  the bytes that had the recorded size and mtime.
- **Paths** are stored relative to the mount, `/`-separated. Names that are not valid UTF-8 are stored as
  base64 behind a `\x01b64:` marker so SQLite can hold them and they round-trip.

## Listing import

`import-listing` parses the whole file with `json` (keys may contain line breaks). `aws s3api
list-objects-v2` output is an object with `Contents[]` (`Key`, `Size`, `LastModified`, `ETag`,
`StorageClass`); `rclone lsjson -R --hash` output is a list (`IsDir` entries are skipped). Placeholder keys
ending in `/` with size 0 are skipped and counted as folders; a `/` key with a size cannot be a placeholder
and makes the listing incomplete. Keys must lie under the `--location` prefix and are stored relative to it.

Completeness: the listing is *incomplete and untrusted* (`walk_complete = 0`, reason in `notes`) when the
file does not parse or does not match `--format`, a `NextToken` / `NextContinuationToken` or
`IsTruncated: true` is left over, entries cannot be read, keys lie outside the location, there are no
objects at all (always incomplete, even on a first import; `forget` is the way out for a bucket that really is empty), `CommonPrefixes` (an `aws` listing made with a delimiter), rclone folder entries with nothing below the top level (not `-R`), or the object count is under `SHRINK_FLOOR` of the previous import (when that had at least
`SHRINK_MIN_ROWS`; `--allow-shrink` overrides only this last rule). Rows are replaced only by a complete
listing; an incomplete one keeps the earlier rows (and stores its own only when there were none). The whole
import is one `BEGIN IMMEDIATE` transaction. An incomplete listing is a `BLOCKER` in `reconcile`.

Identity: a listing's location is compared as bucket plus prefix nesting (`db.locations_overlap`), never
through `realpath`, and never against a local drive.

### How each command treats the kind

| command | drive | listing |
|---|---|---|
| `catalog` / `watch` | walks and names the volume | a listing is never a volume: its name is not reused (`catalog --name X` refuses, `watch` picks another name) |
| `import-listing` | refuses a name used by a drive | imports; same name again only for the same location |
| `hash`, `hash_with_references` | hashes | skipped; `hash LISTING` refuses; listing objects do not make local files hash candidates |
| `verify` | re-walks | refuses ("re-import a newer listing instead") |
| `reconcile` | as before | usable as subject or reference (`name_size` only); incomplete is a blocker; `--live` reports "needs a newer listing" with its age instead of stat'ing |
| overlap checks | mount path via `realpath` / volume UUID | bucket and prefix nesting, listings only against listings |
| `dedupe` | hashed groups | never in hashed groups; name+size hints marked; no "mount and hash" advice for them |
| `plan` | source | refused as a source; as `--dest-listing`, the keys already in a bucket destination |
| `verify-upload` | refused | the fresh listing the upload is checked against (must postdate the plan) |
| `drives` / `status` | as before | kind, location, listing age, format, completeness |
| `mark`, `forget` | work | work (`forget` touches the catalog only) |

## Staged hashing

1. Walk (no content reads).
2. *Partial* stage: files whose size equals another file's (any drive) get a head+tail hash. Files ≤ 16 KiB
   are read whole, so their partial hash is also their full hash.
3. *Full* stage: files whose partial hash equals another file's get a whole-file hash.

Across several drives the partial stage must finish on every drive before any full stage (`cmd_hash`,
`hash_with_references`), because a full-hash candidate is defined by another drive's partial hash.

## Evidence and coverage

`matching.Evidence` is `NONE < NAME_SIZE < PROBABLE < ETAG < VERIFIED`. `ETAG` is produced only by `prove`
(stored in `etag_proofs`, read through `db.etag_proofs`); `compare()` and `ReferenceIndex` never produce it,
so a listing match is `NAME_SIZE` at most. Nothing persists the numeric values; output uses the label. `reconcile` takes the best evidence of any
reference file for each file on the drive and compares it with `--min-evidence` (default `verified`).
`ETAG` is never produced by `ReferenceIndex`: it enters only from `db.etag_proofs` (valid `match` rows
against a listing, still tied to the local file's size/mtime and the listed ETag), and only where a
report opts in: always in `offsite`, and in `reconcile`/`plan` only at `--min-evidence etag`.

`offsite` data flow: sources (reference drives or `--source`) and targets (`drives.is_offsite = 1`) are
loaded; for each source a `ReferenceIndex` over every target except the source itself (a drive never
covers itself) gives the best hash or name+size evidence; a second index without `GLACIER`/`DEEP_ARCHIVE`
objects prefers a readable copy at the same level; etag proofs lift anything below `etag`. Then
`answer = proven (>= bar) | unproven (> none) | missing`. Listing rows carry no hashes, so a listing
yields `name_size` at best until an etag proof exists. Incomplete listings and catalogs are blockers.

`plan` copies everything below that bar, once per distinct (size, full hash) within a plan.

## Upload plans

`plan --dest s3://...` goes to `upload.build_bucket_plan`, which shares `plan.select_ops` (the selection)
and `plan.finish` (blocker header) with the folder plan and adds, per op, `key`
(`PREFIX/<safe drive name>/<rel>`), `upload` (`upload`, `present`, `conflict`, `unsupported`) and `note`.
Only `upload` ops reach the lists. Keys already in the bucket come from an imported listing whose location
contains the destination (`db.location_contains`, string compare); a key is looked up as the listing's
`rel_path` after removing the listing's prefix. Plan files: version 1 is the unchanged folder plan; a
bucket plan is version 2 with `dest_kind: "bucket"` and the extra op fields, so 1.0.0 refuses it and
`verify-copy` refuses it by kind.

`verify_upload` looks every planned key up in the fresh listing and classifies it (missing, size mismatch,
then etag / etag_different / size_only from `db.valid_etag_proofs`, which returns every still-valid proof
row whatever its result; `db.etag_proofs` is its `match` subset). A proof counts only for that file at
that key and only if its local size and mtime equal the planned ones. A same-size object that is not
proven is `pre_existing` (failing) instead of `size_only` when the plan marked it `present`, or when the
listing is `s3api` (whose `LastModified` is the upload time) and it was modified before the plan's
creation second; rclone listings report file mtimes, so they only get a warning. `prove_drive`'s upsert
keeps a stored `different` when a later name-only pairing of the same file version and ETag says
`unknown`. `--prove` builds explicit
(local row, [(object row, same key)]) pairs for present, same-size objects and hands them to
`etag.prove_drive(pairs=...)`, so the read, the guards and the stored proofs are exactly `prove`'s.

## ETag proofs

`etag.py` reads a local file once, through `hasher.stream_file` (O_NOFOLLOW, root/inode checks,
`FileChanged` if size or mtime move). Each chunk feeds the SHA-256, the partial hash, the whole-file MD5
(if a single-part ETag is among the targets) and one `_PartHasher` per candidate part size; candidates
come from `candidate_part_sizes(size, N)`, so adding a layout costs MD5 time, not another read. Files
with no same-size, same-key-or-name object, and objects whose ETag is not MD5-shaped, are not read.
A proof row stores the local size and mtime; `db.etag_proofs` ignores it once either side moved. SHA-256
and partial hash are stored on the `files` row only if size and mtime still match.
`rclone lsjson` has no ETag: its `Hashes.MD5` (kept in `files.md5`, `etag` NULL) is compared as a
whole-file MD5; a match is an `etag` proof, a mismatch `unknown`.

## Design choices worth knowing

- **Why no delete, ever:** the cost of a false "safe" is data loss; the cost of a missing command is typing
  `rm`. The tool's job ends at a trustworthy list and a verified copy.
- **Why polling in `watch`:** one code path for macOS and Linux, trivially testable, and a 5-second latency
  is irrelevant for plugging in a drive.
- **Why SQLite and no dependencies:** the catalog is the product; it can be queried with any SQLite tool,
  and an install is `pip install .`.
- **Why not hard-link/dedupe in place:** out of scope; that is a write path.

## Testing

`tests/` builds synthetic drives from temp dirs; `conftest.py` has the helpers. Mounts, volume UUIDs and the
clock are injected or monkeypatched, so no test touches a real volume. `make check` = ruff + pytest.
