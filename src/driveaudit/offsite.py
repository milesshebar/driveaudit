"""What on the source of truth is not yet offsite?

Sources are the drives that hold the files you cannot lose (reference drives by default).
Targets are the drives and bucket listings carrying the offsite role. Every source file gets
one of three answers:

    proven      best evidence on a target is ``verified`` (full SHA-256 against an offsite
                drive) or ``etag`` (a valid etag proof against a listing), at or above the bar
    unproven    something is listed on a target (``name_size``, ``probable``, or a stronger
                level that is below the bar) but nothing proves the content
    missing     no match on any target

A source never covers itself: a drive that is both a source and offsite is not a target for
its own files. ``name_size`` never counts as proven. Matching is ``matching.ReferenceIndex``;
etag evidence is read only through ``db.etag_proofs``. Nothing is changed anywhere.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field

from . import db as DB
from .matching import Evidence, FileRec, ReferenceIndex, load_files
from .reconcile import age, skipped_warning
from .util import display_path, fmt_bytes, printable

# S3 storage classes whose objects cannot be read until they are restored. GLACIER_IR (instant
# retrieval) is readable at once and is not in this set. Intelligent-Tiering archive tiers are
# not visible in a listing's storage class, so they are not detected.
ARCHIVE_CLASSES = frozenset({"GLACIER", "DEEP_ARCHIVE"})

STALE_DAYS = 30.0
PROVEN, UNPROVEN, MISSING = "proven", "unproven", "missing"
ENCRYPTED_NOTE = (
    "encrypted or opaque backup repositories (restic, Borg, Kopia, Arq, Duplicacy, rclone crypt) "
    "read as unknown: driveaudit cannot see inside them, so files kept only there show as "
    "not offsite or unproven"
)


@dataclass
class Item:
    rec: FileRec
    evidence: Evidence
    match: FileRec | None
    storage_class: str | None = None
    archive: bool = False  # the only proving/listed copies are in an archive class


@dataclass
class OffsiteResult:
    sources: list[str]
    targets: list[str]
    target_kinds: dict[str, str]
    min_evidence: Evidence
    items: list[Item]
    warnings: list[str] = field(default_factory=list)

    def answer(self, item: Item) -> str:
        if item.evidence >= self.min_evidence:
            return PROVEN
        return UNPROVEN if item.evidence > Evidence.NONE else MISSING

    def bucket(self, kind: str) -> list[Item]:
        if kind not in (PROVEN, UNPROVEN, MISSING):
            raise ValueError(f"unknown list kind: {kind}")
        return [i for i in self.items if self.answer(i) == kind]

    @property
    def blockers(self) -> list[str]:
        return [w for w in self.warnings if w.startswith("BLOCKER")]

    @property
    def all_proven(self) -> bool:
        return all(self.answer(i) == PROVEN for i in self.items) and not self.blockers

    @property
    def archived(self) -> list[Item]:
        """Proven items whose only copies are in an archive class (they need a restore)."""
        return [i for i in self.items if i.archive and self.answer(i) == PROVEN]

    @property
    def archived_unproven(self) -> list[Item]:
        """Unproven items whose only listed copy is in an archive class."""
        return [i for i in self.items if i.archive and self.answer(i) == UNPROVEN]


def is_archive(storage_class: str | None) -> bool:
    return bool(storage_class) and storage_class.upper() in ARCHIVE_CLASSES  # type: ignore[union-attr]


def offsite_report(
    conn: sqlite3.Connection,
    sources: list[str] | None = None,
    *,
    min_evidence: Evidence = Evidence.ETAG,
) -> OffsiteResult:
    if min_evidence not in (Evidence.ETAG, Evidence.VERIFIED, Evidence.PROBABLE):
        raise DB.CatalogError("min evidence must be 'etag', 'verified' or 'probable'")
    if sources:
        src_rows = [DB.require_drive(conn, n) for n in sorted(set(sources))]
    else:
        src_rows = [r for r in DB.get_drives(conn) if r["is_reference"] and not DB.is_listing(r)]
    if not src_rows:
        raise DB.CatalogError(
            "no source drives: mark the source of truth with `driveaudit mark NAME --reference` "
            "or pass --source NAME"
        )
    for r in src_rows:
        if DB.is_listing(r):
            raise DB.CatalogError(f"'{r['drive_name']}' is a bucket listing, not a source drive")
    src_names = [r["drive_name"] for r in src_rows]
    tgt_rows = [DB.require_drive(conn, n) for n in DB.offsite_names(conn)]
    if not tgt_rows:
        raise DB.CatalogError(
            "no offsite drives or listings: mark one with `driveaudit mark NAME --offsite` "
            "(or `catalog --offsite`)"
        )
    kinds = {r["drive_name"]: "listing" if DB.is_listing(r) else "drive" for r in tgt_rows}

    warnings: list[str] = []
    for r in src_rows:
        n = r["drive_name"]
        if not r["walk_complete"]:
            warnings.append(
                f"BLOCKER: the catalog of source '{n}' is incomplete (interrupted, unreadable "
                "folders or a truncated listing); files not in the catalog are not accounted for"
            )
        sk = skipped_warning(r)
        if sk:
            warnings.append(sk)
        warnings.append(_age_line(f"source '{n}'", "cataloged", r["catalog_end"]))
    for r in tgt_rows:
        n = r["drive_name"]
        if DB.is_listing(r):
            if not r["walk_complete"]:
                warnings.append(
                    f"BLOCKER: listing '{n}' is incomplete or untrusted; a failed listing is "
                    "not an empty bucket, and it may be missing objects that exist. "
                    "Re-import it"
                )
            warnings.append(
                _age_line(f"listing '{n}'", "taken", r["listing_time"] or r["catalog_end"])
            )
        else:
            if not r["walk_complete"]:
                warnings.append(
                    f"BLOCKER: offsite drive '{n}' catalog is incomplete; it may still list "
                    "files that are gone, so its copies cannot be relied on. Re-catalog it"
                )
            warnings.append(_age_line(f"offsite drive '{n}'", "cataloged", r["catalog_end"]))
        if not r["total_files"] and r["walk_complete"]:
            warnings.append(f"offsite '{n}' holds no files in the catalog")
    for a, b in DB.overlapping_drives(conn):
        if (a in src_names and b in kinds) or (b in src_names and a in kinds):
            warnings.append(
                f"BLOCKER: source and offsite drives '{a}' and '{b}' are the same or nested "
                "mount points; the same files would be counted as their own backup"
            )

    classes: dict[tuple[str, str], str | None] = {}
    for n, kind in kinds.items():
        if kind == "listing":
            for rel, sc in conn.execute(
                "SELECT rel_path, storage_class FROM files WHERE drive_name = ?", (n,)
            ):
                classes[(n, rel)] = sc
    listing_names = [n for n, k in kinds.items() if k == "listing"]
    proofs = DB.etag_proofs(conn, listing_names) if listing_names else {}

    target_files = {n: load_files(conn, n) for n in kinds}
    by_key = {(f.drive, f.rel): f for fs in target_files.values() for f in fs}
    cache: dict[str | None, tuple[ReferenceIndex, ReferenceIndex]] = {}

    def indexes(exclude: str) -> tuple[ReferenceIndex, ReferenceIndex]:
        key = exclude if exclude in kinds else None
        if key not in cache:
            recs = [f for n, fs in target_files.items() if n != exclude for f in fs]
            ok = [f for f in recs if not is_archive(classes.get((f.drive, f.rel)))]
            cache[key] = (ReferenceIndex(recs), ReferenceIndex(ok))
        return cache[key]

    items: list[Item] = []
    for s in src_names:
        if all(n == s for n in kinds):
            warnings.append(
                f"'{s}' is offsite and has no other offsite drive to be matched against"
            )
        if s in kinds:
            warnings.append(
                f"'{s}' is both a source and an offsite target: it is treated as a source and "
                f"does not cover itself (use `driveaudit mark {s} --no-reference` if it is only "
                "a backup)"
            )
        idx_all, idx_ok = indexes(s)
        n_before = len(items)
        for f in load_files(conn, s):
            ev, m = idx_all.best(f)
            archive = False
            if m is not None and is_archive(classes.get((m.drive, m.rel))):
                ev2, m2 = idx_ok.best(f)  # prefer a readable copy at the same level
                if m2 is not None and ev2 == ev:
                    m = m2
                else:
                    archive = True
            proof = proofs.get((f.drive, f.rel))
            if proof and ev < Evidence.ETAG and proof[0] in kinds and proof[0] != s:
                lrec = by_key.get(proof)
                if lrec is not None:
                    ev, m = Evidence.ETAG, lrec
                    archive = is_archive(classes.get(proof))
            sc = classes.get((m.drive, m.rel)) if m is not None else None
            items.append(Item(f, ev, m, sc, archive))
        if len(items) == n_before:
            warnings.append(
                f"BLOCKER: source '{s}' has no files: wrong mount or empty catalog? "
                "Nothing can be proven offsite for a source that lists nothing"
            )
    res = OffsiteResult(src_names, sorted(kinds), kinds, min_evidence, items, warnings)
    classes_txt = ", ".join(sorted(ARCHIVE_CLASSES))
    if res.archived_unproven:
        u = res.archived_unproven
        warnings.append(
            f"{len(u):,} files ({fmt_bytes(sum(i.rec.size for i in u))}) are listed only in an "
            f"archive storage class ({classes_txt}) and are not proven: they do not count as "
            "offsite"
        )
    if res.archived:
        a = res.archived
        warnings.append(
            f"{len(a):,} files ({fmt_bytes(sum(i.rec.size for i in a))}) are offsite only in an "
            f"archive storage class ({classes_txt}): they count as offsite "
            "but need a restore before anyone can read them"
        )
    return res


def _age_line(what: str, verb: str, ts: float | None) -> str:
    stale = ts and (time.time() - ts) / 86400 > STALE_DAYS
    return f"{what} was {verb} {age(ts)}" + (" (STALE)" if stale or not ts else "")


# --- output ---------------------------------------------------------------------------------


def _sum(items: list[Item]) -> dict[str, int]:
    return {"files": len(items), "bytes": sum(i.rec.size for i in items)}


def _by_label(items: list[Item]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for ev in (Evidence.VERIFIED, Evidence.ETAG, Evidence.PROBABLE, Evidence.NAME_SIZE):
        sel = [i for i in items if i.evidence == ev]
        if sel:
            out[ev.label] = _sum(sel)
    return out


def _holdings(res: OffsiteResult) -> dict[str, dict]:
    out = {}
    for t in res.targets:
        mine = [i for i in res.items if i.match is not None and i.match.drive == t]
        proven = [i for i in mine if res.answer(i) == PROVEN]
        out[t] = {
            "kind": res.target_kinds[t],
            "holds": _sum(mine),
            "proven": _sum(proven),
            "unproven": _sum([i for i in mine if res.answer(i) == UNPROVEN]),
        }
    return out


def _classes(res: OffsiteResult) -> dict[str, dict[str, int]]:
    by: dict[str, list[Item]] = defaultdict(list)
    for i in res.items:
        if i.match is not None and res.target_kinds.get(i.match.drive) == "listing":
            by[i.storage_class or "(not listed)"].append(i)
    return {k: _sum(v) for k, v in sorted(by.items())}


def render_text(res: OffsiteResult) -> str:
    out: list[str] = []
    w = out.append
    total = sum(i.rec.size for i in res.items)
    w(f"OFFSITE  {', '.join(res.sources)}  against  " + ", ".join(res.targets))
    w("=" * 70)
    w(
        f"files: {len(res.items):,}  ({fmt_bytes(total)})   "
        f"required evidence for proven: {res.min_evidence.label}"
    )
    w("")
    descs = {
        "verified": "full SHA-256 identical on an offsite drive",
        "etag": "S3 ETag recomputed from the local file equals the listed ETag (not SHA-256)",
        "probable": "head+tail hash identical (middle unchecked)",
        "name_size": "same name and size only; nothing confirms the content",
    }
    for kind, title, desc in (
        (PROVEN, "PROVEN OFFSITE", ""),
        (UNPROVEN, "LISTED, UNPROVEN", "listed on an offsite target, not proven"),
        (MISSING, "NOT OFFSITE", "no match on any offsite drive or listing"),
    ):
        lst = res.bucket(kind)
        s = _sum(lst)
        w(f"  {title:<17} {s['files']:>9,} files {fmt_bytes(s['bytes']):>10}   {desc}".rstrip())
        for label, v in _by_label(lst).items():
            w(
                f"      {label:<13} {v['files']:>9,} files {fmt_bytes(v['bytes']):>10}   {descs[label]}"
            )
    w("")
    w("Offsite targets (source files whose best match is there):")
    for t, h in _holdings(res).items():
        w(
            f"  {t} ({h['kind']}): {h['holds']['files']:,} files {fmt_bytes(h['holds']['bytes'])}"
            f"  [proven {h['proven']['files']:,}, unproven {h['unproven']['files']:,}]"
        )
    classes = _classes(res)
    if classes:
        w("")
        w("Storage classes of matched objects:")
        for k, v in classes.items():
            tag = "  (needs restore)" if is_archive(k) else ""
            w(f"  {k:<18} {v['files']:>9,} files {fmt_bytes(v['bytes']):>10}{tag}")
    w("")
    for warn in res.warnings:
        w(f"  ! {printable(warn)}")
    unproven = res.bucket(UNPROVEN)
    missing = res.bucket(MISSING)
    if unproven or missing:
        w(f"  ! note: {ENCRYPTED_NOTE}")
    w("")
    if res.all_proven:
        w("RESULT: every file on the source is proven offsite at the required evidence.")
        w("This is a statement about the catalog and the listings, which are snapshots.")
    else:
        n = len(unproven) + len(missing)
        b = sum(i.rec.size for i in unproven + missing)
        w(f"RESULT: NOT all proven offsite - {n:,} files ({fmt_bytes(b)}) still need attention.")
        w("")
        w("List them: driveaudit offsite --list proven|unproven|missing  [-0]")
    return "\n".join(out)


def _row(res: OffsiteResult, i: Item) -> dict:
    return {
        "source": i.rec.drive,
        "path": display_path(i.rec.rel),
        "size": i.rec.size,
        "answer": res.answer(i),
        "evidence": i.evidence.label,
        "match": None
        if i.match is None
        else {
            "target": i.match.drive,
            "path": display_path(i.match.rel),
            "storage_class": i.storage_class,
        },
        "archive": i.archive,
    }


def render_json(res: OffsiteResult, *, include_files: bool = False) -> str:
    arch = res.archived
    data = {
        "sources": res.sources,
        "targets": _holdings(res),
        "required_evidence": res.min_evidence.label,
        "all_proven": res.all_proven,
        "answers": {
            kind: {**_sum(res.bucket(kind)), "by_evidence": _by_label(res.bucket(kind))}
            for kind in (PROVEN, UNPROVEN, MISSING)
        },
        "storage_classes": _classes(res),
        "archive": {
            "classes": sorted(ARCHIVE_CLASSES),
            **_sum(arch),  # proven items that need a restore
            "unproven_files": len(res.archived_unproven),
            "unproven_bytes": sum(i.rec.size for i in res.archived_unproven),
        },
        "warnings": res.warnings,
        "blockers": res.blockers,
        "notes": [ENCRYPTED_NOTE],
    }
    if include_files:
        data["files"] = [_row(res, i) for i in res.items]
    return json.dumps(data, indent=2, ensure_ascii=False)


def list_paths(res: OffsiteResult, kind: str) -> list[tuple[str, str]]:
    """(source drive, stored path) for each file in one answer group."""
    return [(i.rec.drive, i.rec.rel) for i in res.bucket(kind)]
