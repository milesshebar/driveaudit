"""Import a bucket listing the user produced as a read-only catalog entry.

driveaudit never talks to a bucket and holds no credentials. It reads one file that the user
made with ``aws s3api list-objects-v2 --output json`` or ``rclone lsjson -R --hash``, parses the
whole file with ``json`` (object keys may contain line breaks, so never line by line), and stores
the objects as ``files`` rows of a ``drives`` row with ``kind = 'listing'``. The listing file is
opened read-only and nothing is ever written next to it.

A listing that cannot be trusted to be the whole bucket (unparseable, a leftover pagination
token, a collapse against the previous import, no objects at all) is stored as incomplete, which
``reconcile`` and ``plan`` treat as a blocker. It is never read as an empty bucket.
"""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import db as DB
from .catalog import SHRINK_FLOOR, SHRINK_MIN_ROWS, CatalogResult
from .config import BATCH_SIZE
from .util import fmt_bytes, path_to_db
from .volumes import safe_name

Log = Callable[[str], None]

FORMATS = ("s3api", "rclone")


@dataclass
class Obj:
    rel: str  # key relative to the listing's prefix
    size: int
    mtime_ns: int
    etag: str | None = None  # S3 ETag as listed, quotes stripped (s3api only)
    storage_class: str | None = None
    md5: str | None = None  # MD5 the tool reported as a hash (rclone only), lowercase hex


@dataclass
class Parsed:
    format: str | None = None
    objects: list[Obj] = field(default_factory=list)
    dir_markers: int = 0
    bad_entries: int = 0
    duplicates: int = 0
    problems: list[str] = field(default_factory=list)  # each one makes the listing incomplete


def normalize_location(location: str) -> str:
    """``s3://bucket[/prefix]`` without a trailing slash; anything else is refused."""
    loc = location.strip()
    if not loc.startswith("s3://"):
        raise DB.CatalogError(
            f"--location must look like s3://bucket or s3://bucket/prefix (got {location!r})"
        )
    bucket, prefix = DB.split_location(loc)
    if not bucket or any(c.isspace() for c in bucket):
        raise DB.CatalogError(f"--location has no usable bucket name: {location!r}")
    return f"s3://{bucket}/{prefix}" if prefix else f"s3://{bucket}"


_TIME = re.compile(
    r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:[.,](\d+))?\s*(Z|[+-]\d\d(?::?\d\d)?)?$"
)


def parse_time(text: str) -> int | None:
    """ISO 8601 / RFC 3339 timestamp to integer nanoseconds since the epoch (UTC if no zone)."""
    m = _TIME.match(text.strip())
    if not m:
        return None
    day, clock, frac, zone = m.groups()
    try:
        t = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    secs = calendar.timegm(t.timetuple())
    if zone and zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        secs -= sign * (int(digits[:2]) * 3600 + int(digits[2:4] or 0) * 60)
    return secs * 1_000_000_000 + int((frac or "0").ljust(9, "0")[:9])


def _rel_key(key: str, prefix: str) -> str | None:
    """Key relative to the listing prefix, or None if it lies outside the prefix."""
    if not prefix:
        return key
    head = prefix + "/"
    return key[len(head) :] if key.startswith(head) else None


def _detect(data: object) -> str | None:
    if isinstance(data, list):
        return "rclone"
    if isinstance(data, dict):
        return "s3api"
    return None


def parse_listing(path: str | Path, location: str, fmt: str = "auto") -> Parsed:
    """Read and parse one listing file. Never raises for a bad file: the reason is returned in
    ``problems`` so the caller can store an incomplete, untrusted listing."""
    out = Parsed()
    try:
        with open(path, "rb") as f:  # read-only; nothing is ever written next to it
            raw = f.read()
    except OSError as e:
        raise DB.CatalogError(f"cannot read listing file {path}: {e.strerror or e}") from e
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as e:
        out.problems.append(f"the listing file is not valid JSON ({e}); nothing was imported")
        return out
    detected = _detect(data)
    if fmt not in ("auto", *FORMATS):
        raise DB.CatalogError(f"unknown listing format {fmt!r} (use s3api, rclone or auto)")
    if detected is None:
        out.problems.append(
            "the listing file is JSON but neither an s3api object nor an rclone list"
        )
        return out
    if fmt != "auto" and fmt != detected:
        out.problems.append(
            f"the file looks like {detected} output but --format {fmt} was given; "
            "nothing was imported"
        )
        return out
    out.format = detected
    prefix = DB.split_location(location)[1]
    if detected == "s3api":
        _parse_s3api(data, prefix, out)
    else:
        _parse_rclone(data, out)
    return out


def _add(out: Parsed, obj: Obj, seen: dict[str, int]) -> None:
    rel = path_to_db(obj.rel)
    obj.rel = rel
    if rel in seen:
        out.duplicates += 1
        out.objects[seen[rel]] = obj  # last one wins
        return
    seen[rel] = len(out.objects)
    out.objects.append(obj)


def _parse_s3api(data: dict, prefix: str, out: Parsed) -> None:
    for token in ("NextToken", "NextContinuationToken"):
        if data.get(token):
            out.problems.append(
                f"the listing has a leftover {token}: it is one page of a longer listing, "
                "not the whole bucket"
            )
    if data.get("IsTruncated") is True:
        out.problems.append("the listing says IsTruncated: true: it is not the whole bucket")
    if data.get("CommonPrefixes"):
        out.problems.append(
            "the listing has CommonPrefixes: it was made with a delimiter (not recursive), so "
            "objects below those prefixes are missing. List without --delimiter"
        )
    contents = data.get("Contents") or []
    if not isinstance(contents, list):
        out.problems.append("Contents is not a list")
        return
    seen: dict[str, int] = {}
    outside = 0
    for e in contents:
        try:
            key, size = e["Key"], e["Size"]
            if not isinstance(key, str) or isinstance(size, bool) or not isinstance(size, int):
                raise TypeError
            if size < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            out.bad_entries += 1
            continue
        rel = _rel_key(key, prefix)
        if rel is None:
            outside += 1
            continue
        if key.endswith("/"):
            # a "folder" placeholder, not a file; a nonzero size cannot be a placeholder
            if size == 0:
                out.dir_markers += 1
            else:
                out.bad_entries += 1
            continue
        if not rel:
            out.bad_entries += 1
            continue
        lm = e.get("LastModified")
        mtime = parse_time(lm) if isinstance(lm, str) else None
        etag = e.get("ETag")
        etag = etag.strip().strip('"') if isinstance(etag, str) and etag.strip() else None
        sc = e.get("StorageClass")
        _add(
            out,
            Obj(
                rel,
                size,
                mtime if mtime is not None else 0,
                etag,
                sc if isinstance(sc, str) else None,
            ),
            seen,
        )
    if outside:
        out.problems.append(
            f"{outside:,} keys are outside the location prefix (or equal to it); the --location "
            "does not match this listing. A prefix without a trailing slash also matches "
            "sibling names (photos-old/...): list with --prefix photos/ or import with "
            "--location s3://bucket"
        )
    if out.bad_entries:
        out.problems.append(f"{out.bad_entries:,} entries could not be read (missing Key or Size)")


def _parse_rclone(data: list, out: Parsed) -> None:
    seen: dict[str, int] = {}
    dirs: list[str] = []
    nested = False  # any entry deeper than the top level proves the listing is recursive
    for e in data:
        try:
            if not isinstance(e, dict):
                raise TypeError
            if e.get("IsDir") or e.get("IsBucket"):
                out.dir_markers += 1
                d = e.get("Path")
                if isinstance(d, str) and d.strip("/"):
                    dirs.append(d.strip("/"))
                    nested = nested or "/" in d.strip("/")
                continue
            rel, size = e["Path"], e["Size"]
            if not isinstance(rel, str) or isinstance(size, bool) or not isinstance(size, int):
                raise TypeError
            if size < 0 or not rel:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            out.bad_entries += 1
            continue
        if rel.endswith("/"):
            if size == 0:
                out.dir_markers += 1
            else:
                out.bad_entries += 1
            continue
        nested = nested or "/" in rel.rstrip("/")
        mt = e.get("ModTime")
        mtime = parse_time(mt) if isinstance(mt, str) else None
        hashes = e.get("Hashes")
        md5 = hashes.get("MD5") if isinstance(hashes, dict) else None
        md5 = md5.strip().lower() if isinstance(md5, str) and md5.strip() else None
        tier = e.get("Tier")
        tier = tier if isinstance(tier, str) and tier else None
        _add(out, Obj(rel, size, mtime if mtime is not None else 0, None, tier, md5), seen)
    if dirs and not nested:
        # a non-recursive listing shows folders and nothing below them; a recursive one shows
        # entries below the top level (its empty folders are genuine empty-folder markers)
        out.problems.append(
            "the listing has folder entries and nothing below them: it looks non-recursive; "
            "use `rclone lsjson -R`"
        )
    if out.bad_entries:
        out.problems.append(f"{out.bad_entries:,} entries could not be read (missing Path or Size)")


def refuse_overlap(conn: sqlite3.Connection, name: str, location: str, allow: bool) -> None:
    """Two listings of the same bucket and nested prefixes list the same objects twice."""
    if allow:
        return
    for d in DB.get_drives(conn):
        if d["drive_name"] == name or not DB.is_listing(d):
            continue
        if DB.locations_overlap(location, d["mount_path"]):
            raise DB.CatalogError(
                f"{location} overlaps the already-imported listing '{d['drive_name']}' "
                f"({d['mount_path']}): the same objects would be counted twice and appear to "
                "back each other up. Use that name, or pass --allow-overlap if you are sure"
            )


def _check_name(conn: sqlite3.Connection, name: str, location: str) -> None:
    row = DB.get_drive(conn, name)
    if row is None:
        return
    if not DB.is_listing(row):
        raise DB.CatalogError(
            f"the name '{name}' is already used by a mounted drive ({row['mount_path']}); "
            "pick another --name"
        )
    if row["mount_path"] != location:
        raise DB.CatalogError(
            f"the name '{name}' is already used by the listing of {row['mount_path']}, not "
            f"{location}; pick another --name, or `driveaudit forget {name}` first"
        )


def import_listing(
    conn: sqlite3.Connection,
    path: str | Path,
    *,
    name: str,
    location: str,
    fmt: str = "auto",
    listing_time: float | None = None,
    allow_shrink: bool = False,
    allow_overlap: bool = False,
    reference: bool | None = None,
    log: Log = print,
) -> CatalogResult:
    """Import one listing file in a single transaction. Returns a ``CatalogResult``."""
    location = normalize_location(location)
    name = safe_name(name)
    listed = listing_time if listing_time is not None else Path(path).stat().st_mtime
    parsed = parse_listing(path, location, fmt)
    res = CatalogResult(name)
    problems = list(parsed.problems)
    if parsed.format and not parsed.objects and not problems:
        problems.append(
            "the listing has no objects; an empty listing is never read as an empty bucket "
            "(if the bucket really is empty, forget this entry instead)"
        )
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _check_name(conn, name, location)
        refuse_overlap(conn, name, location, allow_overlap)
        prev = DB.get_drive(conn, name)
        prev_rows = (
            conn.execute("SELECT COUNT(*) FROM files WHERE drive_name = ?", (name,)).fetchone()[0]
            if prev
            else 0
        )
        n = len(parsed.objects)
        collapsed = prev_rows >= SHRINK_MIN_ROWS and n < prev_rows * SHRINK_FLOOR
        if collapsed and n and not allow_shrink:
            problems.append(
                f"the listing has only {n:,} objects but {prev_rows:,} were imported before; "
                "looks like a truncated listing. Nothing was removed; re-run with "
                "--allow-shrink if the bucket really shrank"
            )
        complete = not problems
        # rows are replaced only by a complete listing; an incomplete one is kept only when
        # there is nothing earlier to lose, so the user can still see what it did list
        write_rows = complete or (prev_rows == 0 and n > 0)
        conn.execute(
            """
            INSERT INTO drives (drive_name, mount_path, kind, is_reference, walk_gen,
                                walk_complete, catalog_start, catalog_end, listing_time,
                                listing_format, notes, skipped_dirs, error_count)
            VALUES (?, ?, 'listing', COALESCE(?, 0), 1, 0, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(drive_name) DO UPDATE SET
                walk_gen = drives.walk_gen + 1,
                walk_complete = 0,
                is_reference = COALESCE(?, drives.is_reference),
                catalog_start = excluded.catalog_start,
                catalog_end = excluded.catalog_end
            """,
            (
                name,
                location,
                None if reference is None else int(reference),
                now,
                now,
                listed,
                parsed.format,
                None,
                parsed.dir_markers,
                parsed.bad_entries,
                None if reference is None else int(reference),
            ),
        )
        if write_rows:
            gen = conn.execute(
                "SELECT walk_gen FROM drives WHERE drive_name = ?", (name,)
            ).fetchone()[0]
            conn.execute("DELETE FROM files WHERE drive_name = ?", (name,))
            for i in range(0, n, BATCH_SIZE):
                conn.executemany(
                    "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, seen_gen, "
                    "etag, storage_class, md5) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (name, o.rel, o.size, o.mtime_ns, gen, o.etag, o.storage_class, o.md5)
                        for o in parsed.objects[i : i + BATCH_SIZE]
                    ],
                )
        if complete:
            conn.execute(
                "UPDATE drives SET walk_complete = 1, listing_time = ?, listing_format = ?, "
                "notes = NULL, skipped_dirs = ?, error_count = 0 WHERE drive_name = ?",
                (listed, parsed.format, parsed.dir_markers, name),
            )
        else:
            conn.execute(
                "UPDATE drives SET notes = ?, listing_format = COALESCE(listing_format, ?) "
                "WHERE drive_name = ?",
                ("; ".join(problems), parsed.format, name),
            )
        DB.refresh_totals(conn, name, commit=False)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    row = DB.require_drive(conn, name)
    res.files, res.bytes, res.complete = row["total_files"], row["total_bytes"], complete
    res.skipped_dirs = parsed.dir_markers
    res.errors = parsed.bad_entries
    res.warnings = problems
    if parsed.duplicates:
        res.warnings.append(
            f"{parsed.duplicates:,} keys were listed more than once; the last one was kept"
        )
    for w in res.warnings:
        log(f"warning: {w}")
    if parsed.dir_markers:
        log(f"note: {parsed.dir_markers:,} folder entries/placeholders skipped (not files)")
    log(
        f"{name}: {res.files:,} objects, {fmt_bytes(res.bytes)} "
        f"({'complete' if complete else 'INCOMPLETE and untrusted'}; listing of {location})"
    )
    return res
