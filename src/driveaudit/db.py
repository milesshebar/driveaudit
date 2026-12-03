"""SQLite catalog: schema, connection, and the few queries everything else shares."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS drives (
    drive_name        TEXT PRIMARY KEY,
    mount_path        TEXT NOT NULL,
    volume_uuid       TEXT,
    is_reference      INTEGER NOT NULL DEFAULT 0,
    walk_gen          INTEGER NOT NULL DEFAULT 0,
    walk_complete     INTEGER NOT NULL DEFAULT 0,
    catalog_start     REAL,
    catalog_end       REAL,
    total_files       INTEGER NOT NULL DEFAULT 0,
    total_bytes       INTEGER NOT NULL DEFAULT 0,
    skipped_symlinks  INTEGER NOT NULL DEFAULT 0,
    skipped_special   INTEGER NOT NULL DEFAULT 0,
    skipped_mounts    INTEGER NOT NULL DEFAULT 0,
    skipped_dirs      INTEGER NOT NULL DEFAULT 0,
    skipped_files     INTEGER NOT NULL DEFAULT 0,
    error_count       INTEGER NOT NULL DEFAULT 0,
    notes             TEXT,
    root_ino          INTEGER,        -- inode of the cataloged root; hashing/verify must find the same one
    cross_devices     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    drive_name    TEXT    NOT NULL REFERENCES drives(drive_name),
    rel_path      TEXT    NOT NULL,
    file_size     INTEGER NOT NULL,
    mtime_ns      INTEGER NOT NULL,
    link_key      TEXT,            -- "dev:ino" when st_nlink > 1 (hard links), else NULL
    partial_hash  TEXT,            -- SHA-256 of first 8 KiB + last 8 KiB; NULL = not computed
    full_hash     TEXT,            -- SHA-256 of the whole file; NULL = not computed
    seen_gen      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (drive_name, rel_path)
);

CREATE TABLE IF NOT EXISTS walk_errors (
    drive_name TEXT NOT NULL,
    path       TEXT NOT NULL,
    error      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_size    ON files(file_size);
CREATE INDEX IF NOT EXISTS idx_files_partial ON files(file_size, partial_hash) WHERE partial_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_files_full    ON files(file_size, full_hash)    WHERE full_hash    IS NOT NULL;
"""

# Schema v2 additions, applied by ALTER so a v1 catalog and a fresh one take the same path.
# Every v1 row reads as a plain drive (kind 'drive'); the listing columns are NULL for drives.
_V2_DRIVE_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'drive'"),  # 'drive' | 'listing'
    ("listing_time", "REAL"),  # when the listing was taken; listings only
    ("listing_format", "TEXT"),  # 's3api' | 'rclone'; listings only
    ("is_offsite", "INTEGER NOT NULL DEFAULT 0"),
)
_V2_FILE_COLUMNS = (
    ("etag", "TEXT"),  # listing objects only, without surrounding quotes, as listed
    ("storage_class", "TEXT"),  # listing objects only; NULL if not listed
    ("md5", "TEXT"),  # listing objects only: MD5 the listing tool reported (lowercase hex)
)
_ETAG_PROOFS = """
CREATE TABLE IF NOT EXISTS etag_proofs (
    local_drive     TEXT    NOT NULL,
    local_rel       TEXT    NOT NULL,
    local_size      INTEGER NOT NULL,
    local_mtime_ns  INTEGER NOT NULL,
    listing_drive   TEXT    NOT NULL,
    listing_rel     TEXT    NOT NULL,
    etag            TEXT    NOT NULL,
    result          TEXT    NOT NULL CHECK (result IN ('match', 'unknown', 'different')),
    part_size       INTEGER,
    checked_at      REAL    NOT NULL,
    PRIMARY KEY (local_drive, local_rel, listing_drive, listing_rel)
);
"""


class CatalogError(Exception):
    """A problem the user should read about, not a traceback."""


_BUSY_TIMEOUT = 60.0  # seconds a connection waits for another one's lock


def _enable_wal(conn: sqlite3.Connection, timeout: float = _BUSY_TIMEOUT) -> None:
    """Switch the catalog to WAL, retrying while other connections hold it.

    Converting a rollback-journal catalog (any v1 file) to WAL needs an exclusive lock, and
    when several connections open it at once SQLite can report "database is locked" for that
    switch without waiting out the busy timeout. Retry for as long as the timeout would have
    waited; any other error, or still locked after that, is raised.
    """
    deadline = time.monotonic() + timeout
    delay = 0.005
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL").fetchone()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() >= deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.1)


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    p = Path(db_path)
    if not p.parent.exists():
        p.parent.mkdir(parents=True, mode=0o700)  # the catalog lists every path on every drive
    old_umask = os.umask(0o077)  # new DB / WAL / SHM files are created owner-only
    try:
        conn = sqlite3.connect(str(p), timeout=_BUSY_TIMEOUT)
        conn.execute("PRAGMA schema_version").fetchone()  # force the file into existence
    finally:
        os.umask(old_umask)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise CatalogError(
                f"{p} was written by a newer driveaudit (schema {version} > {SCHEMA_VERSION})"
            )
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")  # lock first, inspect under the lock, migrate in it
        have = {r[1] for r in conn.execute("PRAGMA table_info(drives)")}
        if "root_ino" not in have:  # catalogs made before these columns existed
            conn.execute("ALTER TABLE drives ADD COLUMN root_ino INTEGER")
        if "cross_devices" not in have:
            conn.execute("ALTER TABLE drives ADD COLUMN cross_devices INTEGER NOT NULL DEFAULT 0")
        for table, cols in (("drives", _V2_DRIVE_COLUMNS), ("files", _V2_FILE_COLUMNS)):
            have_cols = {
                r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
            }
            for col, decl in cols:
                if col not in have_cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        conn.execute(_ETAG_PROOFS)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
        yield conn
    except sqlite3.DatabaseError as e:
        raise CatalogError(f"catalog database problem ({p}): {e}") from e
    finally:
        conn.close()


# --- drives ---------------------------------------------------------------------------------


def get_drive(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM drives WHERE drive_name = ?", (name,)).fetchone()


def get_drives(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM drives ORDER BY is_reference DESC, drive_name").fetchall()


def require_drive(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    row = get_drive(conn, name)
    if row is None:
        known = ", ".join(r["drive_name"] for r in get_drives(conn)) or "none"
        raise CatalogError(f"drive '{name}' is not in the catalog (known: {known})")
    return row


def upsert_drive(
    conn: sqlite3.Connection,
    name: str,
    mount_path: str,
    *,
    volume_uuid: str | None = None,
    is_reference: bool | None = None,
    commit: bool = True,
) -> None:
    conn.execute(
        """
        INSERT INTO drives (drive_name, mount_path, volume_uuid, is_reference, catalog_start)
        VALUES (?, ?, ?, COALESCE(?, 0), ?)
        ON CONFLICT(drive_name) DO UPDATE SET
            mount_path   = excluded.mount_path,
            volume_uuid  = COALESCE(excluded.volume_uuid, drives.volume_uuid),
            is_reference = COALESCE(?, drives.is_reference),
            catalog_start = excluded.catalog_start
        """,
        (
            name,
            mount_path,
            volume_uuid,
            None if is_reference is None else int(is_reference),
            time.time(),
            None if is_reference is None else int(is_reference),
        ),
    )
    if commit:
        conn.commit()


def set_reference(conn: sqlite3.Connection, name: str, value: bool) -> None:
    require_drive(conn, name)
    conn.execute("UPDATE drives SET is_reference = ? WHERE drive_name = ?", (int(value), name))
    conn.commit()


def set_offsite(conn: sqlite3.Connection, name: str, value: bool) -> None:
    require_drive(conn, name)
    conn.execute("UPDATE drives SET is_offsite = ? WHERE drive_name = ?", (int(value), name))
    conn.commit()


def offsite_names(conn: sqlite3.Connection) -> list[str]:
    return [
        r["drive_name"]
        for r in conn.execute("SELECT drive_name FROM drives WHERE is_offsite = 1 ORDER BY 1")
    ]


def reference_names(conn: sqlite3.Connection, extra: Iterable[str] = ()) -> list[str]:
    names = [
        r["drive_name"]
        for r in conn.execute("SELECT drive_name FROM drives WHERE is_reference = 1")
    ]
    for n in extra:
        if n not in names:
            names.append(n)
    return sorted(names)


def forget_drive(conn: sqlite3.Connection, name: str) -> None:
    """Remove a drive from the catalog (the catalog only; the drive itself is never touched)."""
    conn.execute("DELETE FROM files WHERE drive_name = ?", (name,))
    conn.execute("DELETE FROM walk_errors WHERE drive_name = ?", (name,))
    conn.execute("DELETE FROM etag_proofs WHERE local_drive = ? OR listing_drive = ?", (name, name))
    conn.execute("DELETE FROM drives WHERE drive_name = ?", (name,))
    conn.commit()
    conn.execute("VACUUM")  # actually drop the forgotten paths from the file


def is_listing(row: sqlite3.Row | None) -> bool:
    """True for a bucket listing (read-only snapshot of a bucket), False for a mounted drive."""
    return row is not None and row["kind"] == "listing"


def valid_etag_proofs(conn: sqlite3.Connection, listing_names: Iterable[str]) -> list[sqlite3.Row]:
    """Every etag_proofs row against ``listing_names`` that is still valid, whatever its result:
    the local files row still has local_size/local_mtime_ns, and the listing files row still
    exists with the same etag (or, when it has no etag, the same md5, as rclone reports) and size.
    Columns: local_drive, local_rel, local_size, local_mtime_ns, listing_drive, listing_rel, result.
    """
    names = list(listing_names)
    if not names:
        return []
    marks = ",".join("?" * len(names))
    return conn.execute(
        f"""SELECT p.local_drive, p.local_rel, p.local_size, p.local_mtime_ns,
                   p.listing_drive, p.listing_rel, p.result
            FROM etag_proofs p
            JOIN files l ON l.drive_name = p.local_drive AND l.rel_path = p.local_rel
                        AND l.file_size = p.local_size AND l.mtime_ns = p.local_mtime_ns
            JOIN files o ON o.drive_name = p.listing_drive AND o.rel_path = p.listing_rel
                        AND COALESCE(o.etag, o.md5) = p.etag AND o.file_size = p.local_size
            WHERE p.listing_drive IN ({marks})
            ORDER BY p.listing_drive, p.listing_rel""",
        names,
    ).fetchall()


def etag_proofs(
    conn: sqlite3.Connection, listing_names: Iterable[str]
) -> dict[tuple[str, str], tuple[str, str]]:
    """(local_drive, local_rel) -> (listing_drive, listing_rel) for still-valid proofs with result
    'match' (see ``valid_etag_proofs``). Stale or non-match rows are ignored."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for r in valid_etag_proofs(conn, listing_names):
        if r["result"] == "match":
            out.setdefault(
                (r["local_drive"], r["local_rel"]), (r["listing_drive"], r["listing_rel"])
            )
    return out


def location_contains(outer: str, inner: str) -> bool:
    """Does listing location ``outer`` cover every key under ``inner`` (same bucket, and
    ``outer``'s prefix equal to or a parent of ``inner``'s)? Compared as strings."""
    (bo, po), (bi, pi) = split_location(outer), split_location(inner)
    return bo == bi and (not po or pi == po or pi.startswith(po + "/"))


def refresh_totals(conn: sqlite3.Connection, name: str, *, commit: bool = True) -> None:
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(file_size), 0) AS s FROM files WHERE drive_name = ?",
        (name,),
    ).fetchone()
    conn.execute(
        "UPDATE drives SET total_files = ?, total_bytes = ? WHERE drive_name = ?",
        (row["n"], row["s"], name),
    )
    if commit:
        conn.commit()


def split_location(location: str) -> tuple[str, str]:
    """('bucket', 'prefix') of a listing location ``s3://bucket[/prefix]`` (prefix without
    surrounding slashes, '' for the whole bucket)."""
    rest = location.removeprefix("s3://")
    bucket, _, prefix = rest.partition("/")
    return bucket, prefix.strip("/")


def locations_overlap(a: str, b: str) -> bool:
    """Do two listing locations cover the same objects: same bucket and equal or nested prefixes?
    Compared as strings, never as filesystem paths."""
    (ba, pa), (bb, pb) = split_location(a), split_location(b)
    if ba != bb:
        return False
    return not pa or not pb or pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


def overlapping_drives(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Pairs of cataloged drives whose mount points are the same place or nested in one another,
    or that carry the same volume UUID. Listings are compared with each other by bucket and
    prefix, and never with a local drive.

    Such pairs describe the same physical files twice, so one would falsely "cover" the other.
    """
    rows = [
        (
            r["drive_name"],
            r["mount_path"] if is_listing(r) else os.path.realpath(r["mount_path"]),
            r["volume_uuid"],
            is_listing(r),
        )
        for r in get_drives(conn)
    ]
    out = []
    for i, (a, pa, ua, la) in enumerate(rows):
        for b, pb, ub, lb in rows[i + 1 :]:
            if la != lb:
                continue
            if la:
                nested = locations_overlap(pa, pb)
            else:
                nested = (
                    (ua and ua == ub)  # one physical volume registered twice under different paths
                    or pa == pb
                    or pa.startswith(pb.rstrip("/") + "/")
                    or pb.startswith(pa.rstrip("/") + "/")
                )
            if nested:
                out.append((a, b))
    return out
