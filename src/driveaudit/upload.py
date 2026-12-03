"""Bucket destinations: upload lists for another tool, and checking the upload afterward.

driveaudit never uploads. ``build_bucket_plan`` makes the same selection as a folder plan (every
file the references do not cover) and gives each file an object key. Files whose names the upload
tools cannot carry, and files whose key is already taken by an object of another size, are left
out of the lists and named. ``write_upload_lists`` writes NUL, rclone and JSON lists for someone
else's tool to upload. ``verify_upload`` then checks a fresh listing of the bucket against the
plan: missing, size mismatch, ETag proven or size only, and storage class.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import db as DB
from .etag import prove_drive
from .listing import normalize_location
from .matching import Evidence
from .plan import Plan, check_sources, finish, list_dir, safe_dir_name, select_ops, write_new
from .util import display_path, fmt_bytes, path_to_db, printable

UPLOAD, PRESENT, CONFLICT, UNSUPPORTED = "upload", "present", "conflict", "unsupported"
SMALL_OBJECT = 128 * 1024  # under this, some storage classes bill a minimum size per object
MAX_KEY_BYTES = 1024  # S3's limit on a key, in UTF-8 bytes
_STORAGE_CLASS = re.compile(r"^[A-Z][A-Z0-9_]*$")

ETAG_NOTE = (
    "An ETag match proves the transfer: the object holds the bytes the source file had when it was "
    "read. It does not prove the source file was good to begin with."
)


def object_key(prefix: str, drive: str, rel: str) -> str:
    """Bucket-relative key of a planned file: ``<prefix>/<drive name>/<relative path>``."""
    return "/".join(p for p in (prefix, safe_dir_name(drive), rel) if p)


def unsupported_reason(key: str) -> str | None:
    """Why an upload tool or S3 cannot carry this key, or None if it can."""
    try:
        size = len(key.encode("utf-8"))
    except UnicodeEncodeError:
        return "name is not valid UTF-8 (an S3 key must be)"
    if "\n" in key or "\r" in key:
        return "line break in the name (the rclone list holds one name per line)"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
        return "control character in the name (S3 lists these as needing special handling)"
    if size > MAX_KEY_BYTES:
        return f"key is {size:,} bytes; S3 allows {MAX_KEY_BYTES:,}"
    return None


def listing_rel(listing_location: str, key: str) -> str | None:
    """``key`` relative to a listing's prefix, as its files rows store it (None if outside)."""
    prefix = DB.split_location(listing_location)[1]
    if not prefix:
        return key
    return key[len(prefix) + 1 :] if key.startswith(prefix + "/") else None


def _dest_listing(conn: sqlite3.Connection, dest: str, name: str | None) -> sqlite3.Row | None:
    if name:
        row = DB.require_drive(conn, name)
        if not DB.is_listing(row):
            raise DB.CatalogError(f"'{name}' is not an imported bucket listing")
        if not DB.location_contains(row["mount_path"], dest):
            raise DB.CatalogError(
                f"listing '{name}' covers {row['mount_path']}, not the destination {dest}"
            )
        return row
    rows = [
        r
        for r in DB.get_drives(conn)
        if DB.is_listing(r) and DB.location_contains(r["mount_path"], dest)
    ]
    if len(rows) > 1:
        names = ", ".join(r["drive_name"] for r in rows)
        raise DB.CatalogError(
            f"several imported listings cover {dest} ({names}): name one with --dest-listing"
        )
    return rows[0] if rows else None


def build_bucket_plan(
    conn: sqlite3.Connection,
    drives: list[str],
    references: list[str],
    dest: str,
    *,
    min_evidence: Evidence = Evidence.VERIFIED,
    dest_listing: str | None = None,
    storage_class: str | None = None,
) -> Plan:
    """Upload plan for ``drives`` to ``dest`` (``s3://bucket[/prefix]``). Nothing is uploaded.

    Each op gets ``key`` and ``upload``: ``upload`` (in the lists), ``present`` (an object with
    that key and size is already in the destination listing: not uploaded again, still checked
    by ``verify_upload``), ``conflict`` (key taken by an object of another size, or by another
    file of this plan: never overwritten, left out) or ``unsupported`` (a name the tools or S3
    cannot carry, left out). Without a listing of the destination, conflicts are unknown.
    """
    location = normalize_location(dest)
    if storage_class is not None:
        storage_class = storage_class.strip().upper()
        if not _STORAGE_CLASS.match(storage_class):
            raise DB.CatalogError(f"not a storage class name: {storage_class!r}")
    check_sources(conn, drives)
    plan = Plan(
        dest=location,
        created=time.time(),
        sources={},
        ops=[],
        dest_kind="bucket",
        storage_class=storage_class,
    )
    select_ops(conn, plan, drives, references, min_evidence)
    lst = _dest_listing(conn, location, dest_listing)
    existing: dict[str, int] = {}
    if lst is None:
        plan.warnings.append(
            f"no imported listing covers {location}, so objects already there were not checked "
            "and conflicts (same key, different size) are unknown. The rclone command never "
            "overwrites (--ignore-existing); verify-upload fails an object that was already "
            "there unless its ETag is proven"
        )
    else:
        plan.dest_listing = lst["drive_name"]
        plan.dest_listing_time = lst["listing_time"]
        age_days = (time.time() - (lst["listing_time"] or 0)) / 86400
        if age_days > 1:
            plan.warnings.append(
                f"the destination listing '{lst['drive_name']}' is {age_days:,.0f} days old: "
                "objects added since are not known. Re-import a fresh listing before uploading"
            )
        if not lst["walk_complete"]:
            plan.warnings.append(
                f"BLOCKER: the destination listing '{lst['drive_name']}' is incomplete or "
                f"untrusted ({lst['notes'] or 'see drives'}); objects already there cannot be "
                "ruled out"
            )
        existing = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT rel_path, file_size FROM files WHERE drive_name = ?", (lst["drive_name"],)
            )
        }
    prefix = DB.split_location(location)[1]
    used: set[str] = set()
    for op in plan.ops:
        op.key = object_key(prefix, op.drive, op.rel)
        reason = unsupported_reason(op.key)
        if reason:
            op.upload, op.note = UNSUPPORTED, reason
            continue
        if op.key in used:
            op.upload = CONFLICT
            op.note = "another file in this plan has the same key (drive names map to one folder)"
            continue
        used.add(op.key)
        rel = listing_rel(lst["mount_path"], op.key) if lst is not None else None
        size = existing.get(path_to_db(rel)) if rel is not None else None
        if size is None:
            op.upload = UPLOAD
        elif size == op.size:
            op.upload = PRESENT
            op.note = (
                "an object with this key and size is already there: not uploaded again "
                "(verify-upload passes it only with an ETag proof)"
            )
        else:
            op.upload = CONFLICT
            op.note = f"an object of {size:,} bytes already has this key: never overwritten"
    left_out = sum(1 for o in plan.ops if o.upload in (CONFLICT, UNSUPPORTED))
    if left_out:
        plan.warnings.append(
            f"{left_out:,} files are left out of the upload lists (conflicts or names the tools "
            "cannot carry); they are listed below and verify-upload reports them"
        )
    return finish(plan)


def uploads(plan: Plan, drive: str | None = None) -> list:
    return [o for o in plan.ops if o.upload == UPLOAD and (drive is None or o.drive == drive)]


def summary(plan: Plan) -> dict[str, int]:
    up = uploads(plan)
    small = [o for o in up if o.size < SMALL_OBJECT]
    return {
        "objects": len(up),
        "bytes": sum(o.size for o in up),
        "small_objects": len(small),
        "small_bytes": sum(o.size for o in small),
        "present": sum(1 for o in plan.ops if o.upload == PRESENT),
        "conflicts": sum(1 for o in plan.ops if o.upload == CONFLICT),
        "unsupported": sum(1 for o in plan.ops if o.upload == UNSUPPORTED),
    }


@dataclass
class UploadLists:
    files0: dict[str, Path] = field(default_factory=dict)  # drive -> NUL list
    rclone: dict[str, Path] = field(default_factory=dict)  # drive -> rclone --files-from-raw
    json: Path | None = None


def write_upload_lists(plan: Plan, out_dir: str | Path) -> UploadLists:
    """Per source drive a NUL-separated list and an rclone ``--files-from-raw`` list (paths
    relative to the drive), and one ``upload.json`` with source path, key and size of every
    object. Only ops marked ``upload``; never overwrites an existing file."""
    out = list_dir(out_dir)
    made = UploadLists()
    objects = []
    for drive in plan.sources:
        ops = uploads(plan, drive)
        if not ops:
            continue
        stem = safe_dir_name(drive)
        made.files0[drive] = write_new(
            out / f"{stem}.files0", b"".join(o.rel.encode("utf-8") + b"\0" for o in ops)
        )
        made.rclone[drive] = write_new(
            out / f"{stem}.rclone-files", b"".join(o.rel.encode("utf-8") + b"\n" for o in ops)
        )
        root = os.path.abspath(plan.sources[drive])
        objects += [
            {
                "drive": drive,
                "source": os.path.join(root, o.rel),
                "path": o.rel,
                "key": o.key,
                "size": o.size,
                "mtime_ns": o.mtime_ns,
                "sha256": o.full_hash,
            }
            for o in ops
        ]
    if objects:
        bucket = DB.split_location(plan.dest)[0]
        doc = {
            "version": 1,
            "bucket": bucket,
            "dest": plan.dest,
            "storage_class": plan.storage_class,
            "objects": objects,
        }
        made.json = write_new(out / "upload.json", (json.dumps(doc, indent=2) + "\n").encode())
    return made


def rclone_command(plan: Plan, drive: str, list_path: str | Path, remote: str = "REMOTE") -> str:
    """``rclone copy`` of one drive's list. --ignore-existing: an existing key is never replaced."""
    src = os.path.abspath(plan.sources[drive]).rstrip("/") + "/"
    bucket, prefix = DB.split_location(plan.dest)
    dst = f"{remote}:" + "/".join(p for p in (bucket, prefix, safe_dir_name(drive)) if p)
    parts = ["rclone", "copy", f"--files-from-raw={os.path.abspath(list_path)}"]
    parts.append("--ignore-existing")
    if plan.storage_class:
        parts.append(f"--s3-storage-class={plan.storage_class}")
    parts += ["--", src, dst]
    return " ".join(shlex.quote(p) for p in parts)


def render_plan_text(plan: Plan, lists: UploadLists | None = None, remote: str = "REMOTE") -> str:
    s = summary(plan)
    out: list[str] = []
    w = out.append
    w("UPLOAD PLAN (nothing has been uploaded)")
    w("=" * 70)
    w(f"destination:   {printable(plan.dest)}/<drive name>/...")
    w(
        "storage class: "
        + (plan.storage_class or "not set (the bucket's default; verify-upload will not check it)")
    )
    w(f"to upload:     {s['objects']:,} objects, {fmt_bytes(s['bytes'])}")
    w(
        f"small objects: {s['small_objects']:,} under {SMALL_OBJECT // 1024} KiB "
        f"({fmt_bytes(s['small_bytes'])}); some storage classes bill a minimum size or add "
        "overhead per object"
    )
    if plan.dest_listing:
        w(f"already there (same key and size, not uploaded again): {s['present']:,}")
    w(f"conflicts (key taken by another size; never overwritten, left out): {s['conflicts']:,}")
    w(f"names the tools cannot carry (left out): {s['unsupported']:,}")
    w(f"already on reference: {plan.covered_by_reference:,} files (skipped)")
    if plan.covered_by_plan:
        w(f"identical to a file already in this plan: {plan.covered_by_plan:,} files (skipped)")
    if plan.dest_listing:
        taken = ""
        if plan.dest_listing_time:
            taken = time.strftime(
                " (taken %Y-%m-%d %H:%M UTC)", time.gmtime(plan.dest_listing_time)
            )
        w(f"existing objects checked against listing '{printable(plan.dest_listing)}'{taken}")
    for warn in plan.warnings:
        w(f"! {printable(warn)}")
    for drive in plan.sources:
        ops = uploads(plan, drive)
        if not ops:
            w(f"\n{drive}: nothing to upload")
            continue
        w(f"\n{drive}: {len(ops):,} objects, {fmt_bytes(sum(o.size for o in ops))}")
        for o in ops[:5]:
            w(f"    {display_path(o.rel)}")
        if len(ops) > 5:
            w(f"    ... and {len(ops) - 5:,} more")
        if lists and drive in lists.rclone:
            w("  upload with rclone (dry run first: add --dry-run):")
            w("    " + rclone_command(plan, drive, lists.rclone[drive], remote))
            w(f"  NUL-separated list: {lists.files0[drive]}")
    if lists and lists.json:
        w(f"\nJSON list of every object (source path, key, size): {lists.json}")
    if lists and lists.rclone and remote == "REMOTE":
        w("Replace REMOTE with the name of your rclone remote (or pass --rclone-remote).")
    left = [o for o in plan.ops if o.upload in (CONFLICT, UNSUPPORTED)]
    if left:
        w("\nLeft out of the lists:")
        for o in left[:20]:
            w(f"  {o.upload}: {o.drive}:{display_path(o.rel)} ({printable(o.note or '')})")
        if len(left) > 20:
            w(f"  ... and {len(left) - 20:,} more (see the plan JSON)")
    w("")
    w(
        "After uploading: list the bucket again, `driveaudit import-listing` it, then "
        "`driveaudit verify-upload PLAN.json --against NAME [--prove]`."
    )
    return "\n".join(out)


# --- verifying the upload -------------------------------------------------------------------

RESULTS = (
    "etag",  # present, same size, a valid ETag proof for this file and this key
    "size_only",  # present, same size, nothing confirms the content
    "missing",
    "size_mismatch",
    "pre_existing",  # same size, but the object was there before the plan, and nothing proven
    "etag_different",  # plain-MD5 ETag at this key differs from the file's MD5
    "not_uploaded",  # left out of the lists by the plan (conflict, unsupported name)
)
FAILING = ("missing", "size_mismatch", "pre_existing", "etag_different", "not_uploaded")


@dataclass
class UploadItem:
    drive: str
    path: str  # real relative path on the source drive
    key: str
    result: str
    storage_class: str | None = None  # as listed, when the object is there
    wrong_class: bool = False
    note: str | None = None


@dataclass
class UploadVerification:
    dest: str
    listing: str
    listing_time: float | None
    expected_class: str | None
    items: list[UploadItem] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    class_unlisted: int = 0
    bytes_read: int = 0

    def count(self, result: str) -> int:
        return sum(1 for i in self.items if i.result == result)

    @property
    def wrong_class(self) -> int:
        return sum(1 for i in self.items if i.wrong_class)

    def passed(self, *, require_etag: bool = False) -> bool:
        if self.blockers or self.wrong_class or any(self.count(r) for r in FAILING):
            return False
        return not (require_etag and self.count("size_only"))


def _prove(
    conn: sqlite3.Connection,
    plan: Plan,
    listing: str,
    location: str,
    objects: dict[str, sqlite3.Row],
    res: UploadVerification,
    mounts: dict[str, str],
    part_size: int | None,
    log: Callable[[str], None],
) -> None:
    """Recompute ETags of planned files whose object is present with the right size, against
    exactly the key the plan gave them, and store the proofs (etag.prove_drive)."""
    for drive in plan.sources:
        pairs = []
        for op in plan.ops:
            if op.drive != drive or op.upload not in (UPLOAD, PRESENT) or not op.key:
                continue
            rel = listing_rel(location, op.key)
            obj = objects.get(path_to_db(rel)) if rel is not None else None
            if obj is None or obj["file_size"] != op.size:
                continue
            local = conn.execute(
                "SELECT * FROM files WHERE drive_name = ? AND rel_path = ?",
                (drive, path_to_db(op.rel)),
            ).fetchone()
            if local is None or local["file_size"] != op.size or local["mtime_ns"] != op.mtime_ns:
                continue  # the catalog no longer describes the planned file: nothing to prove
            pairs.append((local, [(obj, True)]))
        if not pairs:
            continue
        mount = mounts.get(drive) or plan.sources[drive]
        try:
            pr = prove_drive(conn, drive, mount, listing, part_size=part_size, log=log, pairs=pairs)
        except DB.CatalogError as e:
            res.warnings.append(f"{drive}: not proven ({e}); its files stay size only")
            continue
        res.bytes_read += pr.bytes_read
        if pr.changed or pr.unreadable:
            res.warnings.append(
                f"{drive}: {pr.changed:,} files changed since cataloged and {pr.unreadable:,} "
                "unreadable; those stay size only"
            )


def verify_upload(
    conn: sqlite3.Connection,
    plan: Plan,
    listing: str,
    *,
    prove: bool = False,
    mounts: dict[str, str] | None = None,
    storage_class: str | None = None,
    part_size: int | None = None,
    log: Callable[[str], None] = print,
) -> UploadVerification:
    """Check an imported listing taken after the upload against a bucket plan.

    Per planned file: ``missing``, ``size_mismatch``, ``etag`` (a valid proof that this file's
    recomputed ETag equals the object's at its planned key), ``etag_different`` or ``size_only``;
    left-out files are ``not_uploaded``. The storage class is checked when one is expected.
    With ``prove`` the source files are read (once each) to make the proofs.
    """
    if plan.dest_kind != "bucket":
        raise DB.CatalogError(
            "this plan's destination is a folder: check the copy with `verify-copy`"
        )
    row = DB.require_drive(conn, listing)
    if not DB.is_listing(row):
        raise DB.CatalogError(f"'{listing}' is not an imported bucket listing")
    location = row["mount_path"]
    if not DB.location_contains(location, plan.dest):
        raise DB.CatalogError(
            f"listing '{listing}' covers {location}, not the plan's destination {plan.dest}"
        )
    expected = (storage_class or plan.storage_class or "").strip().upper() or None
    res = UploadVerification(plan.dest, listing, row["listing_time"], expected)
    if plan.blockers:
        res.blockers.append("the plan carried blockers; do not retire anything on it")
    if not row["walk_complete"]:
        res.blockers.append(
            f"listing '{listing}' is incomplete or untrusted ({row['notes'] or 'see drives'}); "
            "a missing object may only be missing from the listing"
        )
    if row["listing_time"] is None or row["listing_time"] < plan.created:
        res.blockers.append(
            f"listing '{listing}' was taken before the plan was made, so it cannot show the "
            "upload: list the bucket again after uploading and import that listing"
        )
    objects = {
        r["rel_path"]: r
        for r in conn.execute("SELECT * FROM files WHERE drive_name = ?", (listing,))
    }
    # aws s3api lists the upload time; rclone lists the file's modification time instead
    upload_times = row["listing_format"] == "s3api"
    plan_second_ns = int(plan.created) * 1_000_000_000
    # Without upload times, a size match says the key was empty before only when the plan
    # itself saw the destination, in a listing at most a day older than the plan.
    absent_at_plan = (
        plan.dest_listing is not None
        and plan.dest_listing_time is not None
        and plan.created - plan.dest_listing_time <= 86400
    )
    if prove:
        _prove(conn, plan, listing, location, objects, res, mounts or {}, part_size, log)
    proofs = {
        (r["local_drive"], r["local_rel"], r["listing_rel"]): r
        for r in DB.valid_etag_proofs(conn, [listing])
    }
    for op in plan.ops:
        item = UploadItem(op.drive, op.rel, op.key or "", "missing")
        res.items.append(item)
        if op.upload in (CONFLICT, UNSUPPORTED):
            item.result, item.note = "not_uploaded", f"{op.upload}: {op.note}"
            continue
        rel = listing_rel(location, item.key)
        obj = objects.get(path_to_db(rel)) if rel is not None else None
        if obj is None:
            continue
        item.storage_class = obj["storage_class"]
        if obj["file_size"] != op.size:
            item.result = "size_mismatch"
            item.note = f"listed {obj['file_size']:,} bytes, planned {op.size:,}"
        else:
            proof = proofs.get((op.drive, path_to_db(op.rel), obj["rel_path"]))
            if proof is not None and (
                proof["local_size"] != op.size
                or (op.mtime_ns is not None and proof["local_mtime_ns"] != op.mtime_ns)
            ):
                proof = None  # a proof of a different version of the source file
            if proof is not None and proof["result"] == "match":
                item.result = "etag"
                if not obj["etag"]:
                    item.note = "MD5 reported by rclone (an rclone listing carries no S3 ETag)"
            elif proof is not None and proof["result"] == "different":
                item.result = "etag_different"
            else:
                item.result = "size_only"
                if proof is not None:
                    item.note = "ETag could not be decided (part layout or a non-MD5 ETag)"
                before = None
                if op.upload == PRESENT:
                    before = "it was already there when the plan was made"
                elif upload_times and obj["mtime_ns"] < plan_second_ns:
                    before = "its last-modified time is before the plan was made"
                elif not upload_times and not absent_at_plan:
                    before = (
                        "an rclone listing has no upload times and the plan had no fresh "
                        "destination listing, so it may have been there before the plan"
                    )
                if before:
                    item.result = "pre_existing"
                    item.note = (
                        f"{before}, so this upload may not have written it; only an ETag proof "
                        "(--prove) shows it holds this file"
                    )
        if expected:
            if item.storage_class is None:
                res.class_unlisted += 1
            elif item.storage_class.upper() != expected:
                item.wrong_class = True
    if not upload_times and res.count("size_only"):
        res.warnings.append(
            "an rclone listing shows file modification times, not upload times: size-only "
            "objects pass only because the plan's destination listing did not show their keys; "
            "an object put there after that listing cannot be told apart from an upload. Prove "
            "them (--prove) or check with an aws s3api listing"
        )
    if res.class_unlisted:
        res.warnings.append(
            f"{res.class_unlisted:,} objects have no storage class in the listing; "
            f"their class ({expected}) was not checked"
        )
    return res


_LABELS = {
    "etag": ("ETAG PROVEN", "ETag recomputed from the source file equals the listed one"),
    "size_only": ("SIZE ONLY", "present with the planned size; nothing confirms the content"),
    "missing": ("MISSING", "no object at the planned key"),
    "size_mismatch": ("SIZE MISMATCH", "an object is there with another size"),
    "pre_existing": (
        "PRE-EXISTING",
        "same size, but the object predates the plan (or may) and its content is not proven",
    ),
    "etag_different": (
        "ETAG DIFFERENT",
        "plain-MD5 ETag differs from the file's MD5 (bad upload, or SSE-KMS/SSE-C)",
    ),
    "not_uploaded": ("NOT UPLOADED", "left out of the lists by the plan (conflict or name)"),
}


def render_verify_text(res: UploadVerification, *, require_etag: bool = False) -> str:
    out: list[str] = []
    w = out.append
    age = ""
    if res.listing_time:
        age = ", taken " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(res.listing_time))
    w(f"VERIFY-UPLOAD  {printable(res.dest)}  against listing '{printable(res.listing)}'{age}")
    w("=" * 70)
    w(f"planned files: {len(res.items):,}")
    for r in RESULTS:
        label, meaning = _LABELS[r]
        w(f"  {label:<16} {res.count(r):>8,}   {meaning}")
    if res.expected_class:
        w(
            f"  {'WRONG CLASS':<16} {res.wrong_class:>8,}   storage class is not {res.expected_class}"
        )
    else:
        w("  storage class not checked (the plan sets none; --storage-class to check one)")
    for b in res.blockers:
        w(f"! BLOCKER: {printable(b)}")
    for warn in res.warnings:
        w(f"! {printable(warn)}")
    if res.bytes_read:
        w(
            f"read {fmt_bytes(res.bytes_read)} of source files to recompute ETags; nothing downloaded"
        )
    problems = [i for i in res.items if i.result in FAILING or i.wrong_class]
    for i in problems[:25]:
        what = i.result if i.result in FAILING else f"storage class {i.storage_class}"
        note = f" ({printable(i.note)})" if i.note else ""
        w(f"  {what}: {i.drive}:{display_path(i.path)} -> {display_path(i.key)}{note}")
    if len(problems) > 25:
        w(f"  ... and {len(problems) - 25:,} more (--format json lists them all)")
    w(ETAG_NOTE)
    size_only = res.count("size_only")
    if not res.passed(require_etag=require_etag):
        w("RESULT: FAIL - the upload is not complete or not confirmed; do not retire anything.")
    elif size_only:
        w(
            f"RESULT: PASS (size only for {size_only:,} files) - every planned file is there with "
            "the right size, but only ETag-proven files have their content confirmed. Run with "
            "--prove (reads the source files) to prove the rest."
        )
    else:
        w("RESULT: PASS - every planned file is there and its ETag is proven.")
    return "\n".join(out)


def render_verify_json(res: UploadVerification, *, require_etag: bool = False) -> str:
    data = {
        "dest": res.dest,
        "listing": res.listing,
        "listing_time": res.listing_time,
        "expected_storage_class": res.expected_class,
        "passed": res.passed(require_etag=require_etag),
        "counts": {r: res.count(r) for r in RESULTS} | {"wrong_storage_class": res.wrong_class},
        "storage_class_unlisted": res.class_unlisted,
        "bytes_read": res.bytes_read,
        "blockers": res.blockers,
        "warnings": res.warnings,
        "note": ETAG_NOTE,
        "files": [
            {
                "drive": i.drive,
                "path": display_path(path_to_db(i.path)),
                "key": display_path(path_to_db(i.key)),
                "result": i.result,
                "storage_class": i.storage_class,
                "wrong_storage_class": i.wrong_class,
                "note": i.note,
            }
            for i in res.items
        ],
    }
    return json.dumps(data, indent=2)
