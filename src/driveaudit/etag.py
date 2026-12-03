"""Recompute S3 ETags from local files, to prove a file matches a listed object.

An S3 ETag is the hex MD5 of the object for a single-part upload, and for a multipart upload the
hex MD5 of the concatenated binary part MD5s plus ``-N``. The part size is not recorded, so it is
inferred from the object size and N; the file is read ONCE and every candidate layout is hashed
in that read, together with the file's SHA-256.

Results: ``match``; ``different`` only for a plain 32-hex ETag that does not equal the file's MD5;
``unknown`` for everything else (a multipart mismatch under guessed layouts, no possible layout, an
ETag that is not an MD5 such as SSE-KMS). Nothing here is ever "verified".
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from . import db as DB
from .config import PARTIAL_CHUNK
from .hasher import FileChanged, Root, Stamp, stream_file
from .util import basename_of, db_to_path, display_path
from .volumes import identify

MiB = 1 << 20
MIN_PART = 5 * MiB  # S3: every part but the last is at least this
MAX_PART = 5 * 1024 * MiB
MAX_PARTS = 10_000
# Common tool defaults (aws CLI 8 MiB, others); any power-of-two MiB is added too.
COMMON_PART_MIB = (5, 8, 10, 15, 16, 20, 25, 32, 50, 64, 100, 128, 256, 512, 1024)
SSE_HINT_MIN = 10  # plain-MD5 mismatches (and no plain-MD5 match) before hinting at SSE-KMS/SSE-C

_SINGLE = re.compile(r"^[0-9a-fA-F]{32}$")
_MULTI = re.compile(r"^[0-9a-fA-F]{32}-([0-9]+)$")


def clean_etag(etag: str) -> str:
    return etag.strip().strip('"').lower()


def etag_kind(etag: str) -> tuple[str, int]:
    """('single', 1) for a plain MD5, ('multipart', N), or ('other', 0) (not MD5-shaped)."""
    e = clean_etag(etag)
    if _SINGLE.match(e):
        return "single", 1
    m = _MULTI.match(e)
    if m and int(m.group(1)) >= 1:
        return "multipart", int(m.group(1))
    return "other", 0


def candidate_part_sizes(size: int, parts: int, override: int | None = None) -> list[int]:
    """Part sizes (bytes) that could have produced ``parts`` parts for an object of ``size``."""
    if parts < 1 or parts > MAX_PARTS or size < 1:
        return []
    if override:
        cands = [override]
    else:
        pool = {m * MiB for m in COMMON_PART_MIB}
        if parts > 1:  # the smallest whole-MiB part size that gives N parts
            per = -(-size // parts)  # ceil(size / parts)
            pool.add(-(-per // MiB) * MiB)
        p = MiB
        while p <= MAX_PART:
            pool.add(p)
            p *= 2
        cands = sorted(pool)
    out = []
    for p in cands:
        if p > MAX_PART or -(-size // p) != parts:
            continue
        if parts > 1 and p < MIN_PART:
            continue
        out.append(p)
    if parts == 1:  # every part size >= size gives the same single part: keep one
        out = out[:1]
    return out


class _PartHasher:
    """MD5 of each ``part_size`` slice of a stream, then MD5 of the digests."""

    def __init__(self, part_size: int):
        self.part_size = part_size
        self._cur = hashlib.md5()
        self._have = 0
        self._digests: list[bytes] = []

    def update(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            take = min(len(view), self.part_size - self._have)
            self._cur.update(view[:take])
            self._have += take
            view = view[take:]
            if self._have == self.part_size:
                self._digests.append(self._cur.digest())
                self._cur = hashlib.md5()
                self._have = 0

    def etag(self) -> str:
        digests = list(self._digests)
        if self._have:
            digests.append(self._cur.digest())
        return f"{hashlib.md5(b''.join(digests)).hexdigest()}-{len(digests)}"


@dataclass
class Digests:
    """Everything one read of a file produced."""

    size: int
    sha256: str
    partial: str  # same definition as hasher.partial_hash
    md5: str | None
    multipart: dict[int, str] = field(default_factory=dict)  # part size -> "<hex>-N"


def digest_file(
    path: str,
    stamp: Stamp,
    root: str | Root | None,
    *,
    want_md5: bool,
    part_sizes: Sequence[int],
) -> Digests:
    """One sequential read: SHA-256, partial hash, and (as asked) MD5 and every part layout."""
    sha = hashlib.sha256()
    md5 = hashlib.md5() if want_md5 else None
    parts = {p: _PartHasher(p) for p in part_sizes}
    head = bytearray()
    tail = bytearray()

    def feed(chunk: bytes) -> None:
        sha.update(chunk)
        if md5:
            md5.update(chunk)
        for h in parts.values():
            h.update(chunk)
        if len(head) < PARTIAL_CHUNK:
            head.extend(chunk[: PARTIAL_CHUNK - len(head)])
        tail.extend(chunk)
        if len(tail) > 2 * PARTIAL_CHUNK:
            del tail[: len(tail) - PARTIAL_CHUNK]

    n = stream_file(path, feed, stamp, root)
    ph = hashlib.sha256()
    ph.update(bytes(head))
    if n > PARTIAL_CHUNK:  # tail starts at max(8 KiB, size - 8 KiB), as in hasher.partial_hash
        ph.update(bytes(tail[-min(PARTIAL_CHUNK, n - PARTIAL_CHUNK) :]))
    return Digests(
        size=n,
        sha256=sha.hexdigest(),
        partial=ph.hexdigest(),
        md5=md5.hexdigest() if md5 else None,
        multipart={p: h.etag() for p, h in parts.items()},
    )


@dataclass(frozen=True)
class Target:
    """One listed object a local file is compared with."""

    etag: str | None  # as listed; None for rclone listings
    md5: str | None  # MD5 the listing tool reported (rclone), lowercase hex


@dataclass(frozen=True)
class Outcome:
    result: str  # 'match' | 'unknown' | 'different'
    etag: str  # the value that was compared (for rclone: the reported MD5)
    part_size: int | None = None


def plan_read(
    size: int, targets: Sequence[Target], override: int | None = None, candidates=None
) -> tuple[bool, list[int]]:
    """(need the whole-file MD5, part sizes to hash) so one read can serve all ``targets``.

    ``candidates`` replaces the inferred part sizes (tests; always filtered by nothing)."""
    want_md5 = False
    sizes: set[int] = set()
    for t in targets:
        if t.etag:
            kind, n = etag_kind(t.etag)
            if kind == "single":
                want_md5 = True
            elif kind == "multipart":
                sizes.update(
                    candidates
                    if candidates is not None
                    else candidate_part_sizes(size, n, override)
                )
        elif t.md5:
            want_md5 = True
    return want_md5, sorted(sizes)


def judge(
    size: int,
    t: Target,
    d: Digests | None,
    override: int | None = None,
    candidates=None,
    *,
    same_key: bool = True,
) -> Outcome:
    """Result for one object given what the read produced (``d`` None: nothing was read).

    The returned etag is the listed value exactly as listed; comparison ignores case. A mismatch
    is ``different`` only for the same key; a pairing by name and size alone can only be unknown.
    """
    if not t.etag:
        md5 = t.md5 or ""
        if d is not None and d.md5 and d.md5 == md5.lower():
            return Outcome("match", md5)
        return Outcome("unknown", md5)  # rclone's MD5 is a hint about the object: never 'different'
    raw = t.etag
    e = clean_etag(raw)
    kind, n = etag_kind(e)
    if d is None or kind == "other":
        return Outcome("unknown", raw)
    if kind == "single":
        if d.md5 == e:
            return Outcome("match", raw)
        return Outcome("different" if same_key else "unknown", raw)
    sizes = candidates if candidates is not None else candidate_part_sizes(size, n, override)
    for p in sizes:
        if d.multipart.get(p) == e:
            return Outcome("match", raw, p)
    return Outcome("unknown", raw)


@dataclass
class ProveResult:
    counts: dict[str, int] = field(
        default_factory=lambda: {"match": 0, "unknown": 0, "different": 0}
    )
    cached: int = 0  # pairs already proven 'match' and still valid: not read again
    no_object: int = 0  # local files with no same-size object of the same key or name
    changed: int = 0  # changed since cataloged (or while read): no proof stored
    unreadable: int = 0
    bytes_read: int = 0
    stopped_early: bool = False
    hash_conflicts: int = 0  # fresh SHA-256 differs from the stored full hash (same size and mtime)
    single_matches: int = 0  # plain-MD5 matches (ETag or rclone MD5)
    items: list[tuple[str, str, str, int | None]] = field(default_factory=list)
    # (result, local rel (db form), listing rel, part size)

    @property
    def sse_hint(self) -> bool:
        """Many plain-MD5 mismatches and no plain-MD5 match: the bucket likely uses SSE-KMS/SSE-C."""
        return self.counts["different"] >= SSE_HINT_MIN and self.single_matches == 0


def _pairs(conn: sqlite3.Connection, local: str, listing: str):
    """Yield (local row, [(object row, same key)]) for local files with a same-size, same-key or
    same-name object. Files without one are yielded with an empty list (and never read)."""
    objs: dict[int, list[sqlite3.Row]] = {}
    for o in conn.execute(
        "SELECT * FROM files WHERE drive_name = ? AND (etag IS NOT NULL OR md5 IS NOT NULL)",
        (listing,),
    ):
        objs.setdefault(o["file_size"], []).append(o)
    for f in conn.execute(
        "SELECT * FROM files WHERE drive_name = ? ORDER BY file_size DESC, rel_path", (local,)
    ):
        same = objs.get(f["file_size"], [])
        by_key = [(o, True) for o in same if o["rel_path"] == f["rel_path"]]
        if by_key:
            yield f, by_key
        else:
            name = basename_of(f["rel_path"])
            yield f, [(o, False) for o in same if basename_of(o["rel_path"]) == name]


def prove_drive(
    conn: sqlite3.Connection,
    local: str,
    mount_path: str,
    listing: str,
    *,
    part_size: int | None = None,
    candidates: Sequence[int] | None = None,
    log: Callable[[str], None] = print,
    pairs: Iterable[tuple[sqlite3.Row, list[tuple[sqlite3.Row, bool]]]] | None = None,
) -> ProveResult:
    """Prove files of the mounted drive ``local`` against the objects of ``listing``.

    ``pairs`` replaces the automatic pairing (same size, then same key or name) with explicit
    (local files row, [(listing files row, same key)]) pairs, as ``verify-upload`` does for the
    keys a plan put each file at. Reads each candidate file once. Stores etag_proofs rows and, from the same read, the file's
    full (and missing partial) SHA-256, but only if its size and mtime still match the catalog.
    """
    drive = DB.require_drive(conn, local)
    lst = DB.require_drive(conn, listing)
    if DB.is_listing(drive):
        raise DB.CatalogError(f"'{local}' is a bucket listing; prove a local drive against it")
    if not DB.is_listing(lst):
        raise DB.CatalogError(f"'{listing}' is not an imported bucket listing")
    root = os.path.abspath(mount_path)
    if not os.path.isdir(root):
        raise DB.CatalogError(f"not mounted: {root}")
    if drive["volume_uuid"]:
        now = identify(root).uuid
        if now and now != drive["volume_uuid"]:
            raise DB.CatalogError(
                f"{root} is a different volume than the one cataloged as '{local}'; not reading"
            )
    guard = Root(root, drive["root_ino"], not drive["cross_devices"])
    res = ProveResult()
    consecutive_errors = 0
    for f, objs in list(pairs if pairs is not None else _pairs(conn, local, listing)):
        if not objs:
            res.no_object += 1
            continue
        stamp = Stamp(f["file_size"], f["mtime_ns"])
        todo = []
        for o, same_key in objs:
            ident = o["etag"] or o["md5"]
            cached = conn.execute(
                "SELECT 1 FROM etag_proofs WHERE local_drive = ? AND local_rel = ? "
                "AND listing_drive = ? AND listing_rel = ? AND result = 'match' "
                "AND local_size = ? AND local_mtime_ns = ? AND lower(etag) = lower(?)",
                (
                    local,
                    f["rel_path"],
                    listing,
                    o["rel_path"],
                    f["file_size"],
                    f["mtime_ns"],
                    ident,
                ),
            ).fetchone()
            if cached:
                res.cached += 1
            else:
                todo.append((o, Target(o["etag"], o["md5"]), same_key))
        if not todo:
            continue
        if consecutive_errors >= 5 and not os.path.isdir(root):
            log(f"warning: {root} went away; stopping. Proofs so far are saved.")
            res.stopped_early = True
            break
        want_md5, sizes = plan_read(f["file_size"], [t for _, t, _k in todo], part_size, candidates)
        d = None
        if want_md5 or sizes:
            path = os.path.join(root, db_to_path(f["rel_path"]))
            try:
                d = digest_file(path, stamp, guard, want_md5=want_md5, part_sizes=sizes)
                cur = conn.execute(
                    "UPDATE files SET full_hash = COALESCE(full_hash, ?), "
                    "partial_hash = COALESCE(partial_hash, ?) "
                    "WHERE id = ? AND file_size = ? AND mtime_ns = ?",
                    (d.sha256, d.partial, f["id"], f["file_size"], f["mtime_ns"]),
                )
                if cur.rowcount == 0:
                    raise FileChanged("catalog row changed while reading")
                if f["full_hash"] and f["full_hash"] != d.sha256:
                    res.hash_conflicts += 1
                    log(
                        f"warning: {display_path(f['rel_path'])} has the size and mtime it was "
                        "cataloged with but its SHA-256 differs from the stored full hash; "
                        "the stored hash was kept. Re-catalog this drive."
                    )
                res.bytes_read += d.size
                consecutive_errors = 0
            except FileChanged:
                res.changed += 1
                continue
            except OSError:
                res.unreadable += 1
                consecutive_errors += 1
                continue
        for o, t, same_key in todo:
            out = judge(f["file_size"], t, d, part_size, candidates, same_key=same_key)
            conn.execute(
                "INSERT INTO etag_proofs (local_drive, local_rel, local_size, local_mtime_ns, "
                "listing_drive, listing_rel, etag, result, part_size, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(local_drive, local_rel, listing_drive, listing_rel) DO UPDATE SET "
                "local_size = excluded.local_size, local_mtime_ns = excluded.local_mtime_ns, "
                "etag = excluded.etag, result = excluded.result, part_size = excluded.part_size, "
                "checked_at = excluded.checked_at "
                # A name-only pairing (unknown) never erases a same-key 'different' about the same
                # file version and the same listed ETag: the stronger finding stands.
                "WHERE NOT (etag_proofs.result = 'different' AND excluded.result = 'unknown' "
                "AND etag_proofs.local_size = excluded.local_size "
                "AND etag_proofs.local_mtime_ns = excluded.local_mtime_ns "
                "AND lower(etag_proofs.etag) = lower(excluded.etag))",
                (
                    local,
                    f["rel_path"],
                    f["file_size"],
                    f["mtime_ns"],
                    listing,
                    o["rel_path"],
                    out.etag,
                    out.result,
                    out.part_size,
                    time.time(),
                ),
            )
            res.counts[out.result] += 1
            if out.result == "match" and out.part_size is None:
                res.single_matches += 1
            res.items.append((out.result, f["rel_path"], o["rel_path"], out.part_size))
        conn.commit()  # per file: the write lock is never held across a long read
    return res
