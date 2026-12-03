"""Bucket listings as read-only catalog entries, and every command that learned the kind.

All listings here are synthetic files written into temp directories; nothing touches a network.
"""

from __future__ import annotations

import json
import os

import pytest

from driveaudit import db as DB
from driveaudit.catalog import catalog_drive, hash_drive, hash_with_references
from driveaudit.cli import main
from driveaudit.listing import import_listing, normalize_location, parse_time
from driveaudit.matching import Evidence
from driveaudit.plan import build_plan
from driveaudit.reconcile import reconcile, render_text
from driveaudit.verify import verify_drive
from driveaudit.volumes import Volume
from driveaudit.watch import Watcher

from .conftest import blob, make_tree

LOC = "s3://example-bucket/photos"
QUIET = {"log": lambda *_: None}


def s3obj(key, size, etag="d41d8cd98f00b204e9800998ecf8427e", sc="STANDARD", lm=None):
    return {
        "Key": key,
        "Size": size,
        "ETag": f'"{etag}"',
        "StorageClass": sc,
        "LastModified": lm or "2019-03-04T12:00:00.000Z",
    }


def write_s3(path, objs, **extra):
    path.write_text(json.dumps({"Contents": objs, **extra}))
    return path


def write_rclone(path, items):
    path.write_text(json.dumps(items))
    return path


def many(n, prefix="photos/2019/"):
    return [s3obj(f"{prefix}IMG_{i:04d}.jpg", 1000 + i) for i in range(n)]


def imp(conn, path, name="bkt", loc=LOC, **kw):
    kw.setdefault("log", lambda *_: None)
    return import_listing(conn, path, name=name, location=loc, **kw)


def count(conn, name="bkt"):
    return conn.execute("SELECT COUNT(*) FROM files WHERE drive_name = ?", (name,)).fetchone()[0]


# --- parsing and storage ----------------------------------------------------------------------


def test_s3api_import_stores_objects_relative_to_prefix(conn, tmp_path):
    f = write_s3(
        tmp_path / "l.json",
        [
            s3obj("photos/2019/IMG_0001.jpg", 10, "abc123", "GLACIER"),
            s3obj("photos/", 0),  # folder placeholder
            s3obj("photos/2019/", 0),
            s3obj("photos/odd\nname.jpg", 5),  # a key with a line break survives
        ],
    )
    res = imp(conn, f, listing_time=1_700_000_000)
    assert res.complete and res.files == 2 and res.skipped_dirs == 2
    d = DB.get_drive(conn, "bkt")
    assert DB.is_listing(d) and d["kind"] == "listing" and d["mount_path"] == LOC
    assert d["listing_format"] == "s3api" and d["listing_time"] == 1_700_000_000
    assert d["volume_uuid"] is None and d["root_ino"] is None and d["walk_complete"] == 1
    rows = {r["rel_path"]: r for r in conn.execute("SELECT * FROM files")}
    assert set(rows) == {"2019/IMG_0001.jpg", "odd\nname.jpg"}
    r = rows["2019/IMG_0001.jpg"]
    assert (r["etag"], r["storage_class"], r["file_size"]) == ("abc123", "GLACIER", 10)
    assert r["mtime_ns"] == parse_time("2019-03-04T12:00:00Z") == 1_551_700_800 * 10**9
    assert r["partial_hash"] is None and r["full_hash"] is None and r["md5"] is None


def test_rclone_import_skips_directories_and_keeps_md5_not_etag(conn, tmp_path):
    f = write_rclone(
        tmp_path / "r.json",
        [
            {"Path": "2019", "Name": "2019", "Size": -1, "IsDir": True, "ModTime": "x"},
            {
                "Path": "2019/IMG_0001.jpg",
                "Name": "IMG_0001.jpg",
                "Size": 10,
                "IsDir": False,
                "ModTime": "2019-03-04T13:00:00.123456789+01:00",
                "Hashes": {"MD5": "ABCDEF0123456789ABCDEF0123456789"},
                "Tier": "STANDARD",
            },
            {
                "Path": "2019/no_hash.jpg",
                "Size": 3,
                "IsDir": False,
                "ModTime": "2019-03-04T12:00:00Z",
            },
        ],
    )
    res = imp(conn, f)
    assert res.complete and res.files == 2
    d = DB.get_drive(conn, "bkt")
    assert d["listing_format"] == "rclone"
    r = conn.execute("SELECT * FROM files WHERE rel_path = '2019/IMG_0001.jpg'").fetchone()
    assert r["etag"] is None and r["md5"] == "abcdef0123456789abcdef0123456789"
    assert r["storage_class"] == "STANDARD"
    assert r["mtime_ns"] == 1_551_700_800 * 10**9 + 123_456_789
    other = conn.execute("SELECT * FROM files WHERE rel_path = '2019/no_hash.jpg'").fetchone()
    assert other["md5"] is None and other["storage_class"] is None


def test_listing_file_is_only_read(conn, tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    f = write_s3(d / "l.json", many(3))
    before = (os.listdir(d), f.stat().st_mtime_ns, f.read_bytes())
    imp(conn, f)
    assert (os.listdir(d), f.stat().st_mtime_ns, f.read_bytes()) == before


def test_default_listing_time_is_the_file_mtime(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", many(2))
    os.utime(f, (1_600_000_000, 1_600_000_000))
    imp(conn, f)
    assert DB.get_drive(conn, "bkt")["listing_time"] == 1_600_000_000


@pytest.mark.parametrize("bad", ["{not json", "", '{"Contents": [', "42", '"just a string"'])
def test_unparseable_file_is_incomplete_and_untrusted(conn, tmp_path, bad):
    f = tmp_path / "bad.json"
    f.write_text(bad)
    res = imp(conn, f)
    assert not res.complete
    d = DB.get_drive(conn, "bkt")
    assert d["walk_complete"] == 0 and d["total_files"] == 0 and d["notes"]


@pytest.mark.parametrize(
    "extra", [{"NextToken": "abc"}, {"NextContinuationToken": "x"}, {"IsTruncated": True}]
)
def test_leftover_pagination_marks_listing_incomplete(conn, tmp_path, extra):
    f = write_s3(tmp_path / "l.json", many(5), **extra)
    res = imp(conn, f)
    assert not res.complete and DB.get_drive(conn, "bkt")["walk_complete"] == 0


def test_format_mismatch_and_foreign_prefix_are_refused_as_incomplete(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", many(3))
    assert not imp(conn, f, fmt="rclone").complete
    g = write_s3(tmp_path / "g.json", [s3obj("other/IMG.jpg", 5)])
    res = imp(conn, g)
    assert not res.complete and any("outside the location prefix" in w for w in res.warnings)


def test_s3api_delimiter_listing_is_incomplete(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", many(3), CommonPrefixes=[{"Prefix": "photos/2020/"}])
    res = imp(conn, f)
    assert not res.complete and any("not recursive" in w for w in res.warnings)
    assert imp(conn, write_s3(tmp_path / "ok.json", many(3), CommonPrefixes=[])).complete


def _dir(path):
    return {"Path": path, "Name": path.rsplit("/", 1)[-1], "Size": -1, "IsDir": True}


def _file(path, size=5):
    return {"Path": path, "Size": size, "IsDir": False, "ModTime": "2019-03-04T12:00:00Z"}


def test_rclone_non_recursive_listing_is_incomplete(conn, tmp_path):
    f = write_rclone(tmp_path / "r.json", [_dir("2019"), _dir("2020"), _file("top.jpg")])
    res = imp(conn, f)
    assert not res.complete and any("non-recursive" in w for w in res.warnings)


def test_rclone_recursive_listing_with_dirs_and_empty_folders_is_complete(conn, tmp_path):
    items = [
        _dir("2019"),
        _dir("2019/raw"),
        _dir("empty"),  # a genuine empty folder marker in a recursive listing
        _file("2019/a.jpg"),
        _file("2019/raw/b.cr2"),
        _file("top.jpg"),
    ]
    res = imp(conn, write_rclone(tmp_path / "r.json", items))
    assert res.complete and res.files == 3
    # only folders, but nested ones: still recursive
    assert (
        imp(
            conn,
            write_rclone(tmp_path / "r2.json", [_dir("a"), _dir("a/b")]),
            name="x",
            loc="s3://other",
        ).complete
        is False
    )  # no objects
    # no folders at all is fine
    assert imp(
        conn, write_rclone(tmp_path / "r3.json", [_file("a.jpg")]), name="y", loc="s3://y"
    ).complete


def test_prefix_without_slash_message_has_the_hint(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", [*many(2), s3obj("photos-old/x.jpg", 5), s3obj("photos", 3)])
    res = imp(conn, f)
    assert not res.complete
    msg = " ".join(res.warnings)
    assert "--prefix photos/" in msg and "--location s3://bucket" in msg
    assert "or equal to it" in msg


def test_empty_listing_is_never_an_empty_bucket(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", [])
    assert not imp(conn, f).complete
    assert DB.get_drive(conn, "bkt")["walk_complete"] == 0


def test_missing_size_makes_listing_incomplete(conn, tmp_path):
    f = write_s3(tmp_path / "l.json", [*many(3), {"Key": "photos/x.jpg"}])
    assert not imp(conn, f).complete


def test_location_must_be_s3_and_is_normalized():
    assert normalize_location("s3://example-bucket/photos/") == LOC
    assert normalize_location("s3://example-bucket/") == "s3://example-bucket"
    for bad in ("/local/path", "gs://b/x", "s3://", "photos"):
        with pytest.raises(DB.CatalogError):
            normalize_location(bad)


# --- re-import and the guards -----------------------------------------------------------------


def test_complete_reimport_replaces_rows(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "a.json", many(5)))
    res = imp(conn, write_s3(tmp_path / "b.json", many(3, "photos/2020/")))
    assert res.complete and count(conn) == 3
    assert all(r[0].startswith("2020/") for r in conn.execute("SELECT rel_path FROM files"))


def test_incomplete_reimport_keeps_old_rows_and_blocks(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "a.json", many(5)))
    res = imp(conn, write_s3(tmp_path / "b.json", many(2, "photos/new/"), NextToken="t"))
    assert not res.complete and count(conn) == 5
    assert DB.get_drive(conn, "bkt")["walk_complete"] == 0
    assert imp(conn, write_s3(tmp_path / "c.json", many(4))).complete  # a good one recovers
    assert DB.get_drive(conn, "bkt")["walk_complete"] == 1 and count(conn) == 4


def test_shrink_below_half_is_held_back_unless_allowed(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "a.json", many(120)))
    small = write_s3(tmp_path / "b.json", many(10))
    res = imp(conn, small)
    assert not res.complete and count(conn) == 120
    assert any("truncated" in w for w in res.warnings)
    assert imp(conn, small, allow_shrink=True).complete and count(conn) == 10


def test_empty_after_nonempty_is_held_back_even_with_allow_shrink(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "a.json", many(5)))
    res = imp(conn, write_s3(tmp_path / "b.json", []), allow_shrink=True)
    assert not res.complete and count(conn) == 5


def test_import_is_one_transaction(conn, tmp_path, monkeypatch):
    imp(conn, write_s3(tmp_path / "a.json", many(5)))

    def boom(*a, **k):
        raise RuntimeError("disk")

    monkeypatch.setattr(DB, "refresh_totals", boom)
    with pytest.raises(RuntimeError):
        imp(conn, write_s3(tmp_path / "b.json", many(3, "photos/2020/")))
    assert count(conn) == 5
    assert DB.get_drive(conn, "bkt")["walk_complete"] == 1


# --- identity and overlap ---------------------------------------------------------------------


def test_listings_overlap_by_bucket_and_prefix_nesting(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "a.json", many(2)))
    inner = write_s3(tmp_path / "i.json", many(2, "photos/2019/"))
    with pytest.raises(DB.CatalogError, match="overlaps"):
        imp(conn, inner, name="inner", loc=f"{LOC}/2019")
    with pytest.raises(DB.CatalogError, match="overlaps"):
        imp(conn, inner, name="whole", loc="s3://example-bucket")
    assert imp(conn, inner, name="inner", loc=f"{LOC}/2019", allow_overlap=True).complete
    assert DB.overlapping_drives(conn) == [("bkt", "inner")]
    sib = write_s3(tmp_path / "s.json", many(2, "photos2/"))  # sibling prefix, not nested
    assert imp(conn, sib, name="sib", loc="s3://example-bucket/photos2").complete
    other = write_s3(tmp_path / "o.json", many(2, ""))
    assert imp(conn, other, name="other", loc="s3://example-bucket-2").complete
    assert ("bkt", "sib") not in DB.overlapping_drives(conn)
    assert not DB.locations_overlap("s3://a", "s3://ab")


def test_listing_never_overlaps_a_local_drive(conn, tmp_path, cat):
    # a local folder literally shaped like the bucket location must not collide with it
    tree = make_tree(tmp_path / "s3:" / "example-bucket" / "photos", {"a.jpg": "x"})
    imp(conn, write_s3(tmp_path / "l.json", many(2)))
    res = cat(tree, "usb")
    assert res.complete and DB.overlapping_drives(conn) == []


def test_names_are_not_shared_between_drives_and_listings(conn, tmp_path, cat):
    imp(conn, write_s3(tmp_path / "l.json", many(2)), name="shared")
    tree = make_tree(tmp_path / "d", {"a": "1"})
    with pytest.raises(DB.CatalogError, match="bucket listing"):
        catalog_drive(conn, str(tree), name="shared", volume=Volume(str(tree), "d", "U1"), **QUIET)
    cat(tree, "mounted")
    with pytest.raises(DB.CatalogError, match="mounted drive"):
        imp(conn, write_s3(tmp_path / "m.json", many(2)), name="mounted")
    with pytest.raises(DB.CatalogError, match="not "):
        imp(conn, write_s3(tmp_path / "n.json", many(2)), name="shared", loc="s3://other-bucket")
    # no name given: the drive is stored under an alternative name, the listing is untouched
    tree2 = make_tree(tmp_path / "d2", {"a": "1"})
    res = catalog_drive(conn, str(tree2), volume=Volume(str(tree2), "shared", "U2"), **QUIET)
    assert res.drive_name != "shared" and DB.is_listing(DB.get_drive(conn, "shared"))


# --- commands that learned the kind -----------------------------------------------------------


def test_hash_skips_listings_and_refuses_them(conn, tmp_path, cat):
    imp(conn, write_s3(tmp_path / "l.json", [s3obj("photos/a.jpg", 40_000)]))
    d = make_tree(tmp_path / "d", {"a.jpg": blob("a"), "b.jpg": blob("a")})
    cat(d, "d")
    with pytest.raises(DB.CatalogError, match="bucket listing"):
        hash_drive(conn, "bkt", LOC, **QUIET)
    r = hash_with_references(conn, "d", str(d), **QUIET)
    assert r.partial_hashed == 2
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM files WHERE drive_name='bkt' AND partial_hash IS NOT NULL"
        ).fetchone()[0]
        == 0
    )


def test_hash_with_listing_reference_does_not_try_to_hash_it(conn, tmp_path, cat):
    imp(conn, write_s3(tmp_path / "l.json", [s3obj("photos/a.jpg", 40_000)]), reference=True)
    d = make_tree(tmp_path / "d", {"a.jpg": blob("a")})
    cat(d, "d")
    logs = []
    hash_with_references(conn, "d", str(d), log=logs.append)
    assert not any("bkt" in line for line in logs)


def test_hash_cli_refuses_listing_and_all_skips_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    f = write_s3(tmp_path / "l.json", many(3))
    assert run(capsys, "import-listing", str(f), "--name", "bkt", "--location", LOC)[0] == 0
    code, _, err = run(capsys, "hash", "bkt")
    assert code == 2 and "bucket listing" in err
    code, out, _ = run(capsys, "hash")
    assert code == 0 and "no cataloged drive is currently mounted" in out


def test_verify_refuses_a_listing(conn, tmp_path):
    imp(conn, write_s3(tmp_path / "l.json", many(3)))
    with pytest.raises(DB.CatalogError, match="re-import a newer listing"):
        verify_drive(conn, "bkt", str(tmp_path))


def test_watch_does_not_treat_a_listing_as_a_volume(tmp_path):
    state = tmp_path / "state"
    with DB.connect(state / "catalog.db") as c:
        imp(c, write_s3(tmp_path / "l.json", many(3)), name="Cards", reference=True)
        before = [tuple(r) for r in c.execute("SELECT * FROM files ORDER BY id")]
    vol = make_tree(tmp_path / "vols" / "Cards", {"photos/IMG_0000.jpg": "x" * 1000})
    logs: list[str] = []
    w = Watcher(
        db_path=state / "catalog.db",
        roots=("/Volumes",),
        mounts_fn=lambda r: [str(vol)],
        identify_fn=lambda m: Volume(m, "Cards", "UUID-1"),
        sleep_fn=lambda s: None,
        log=logs.append,
        settle=0,
        include_existing=True,
        reconcile_after=True,  # summarizes against the listing reference
    )
    events = w.scan_once()
    assert [e.kind for e in events] == ["cataloged"]
    assert events[0].result.drive_name != "Cards"
    assert any("vs reference Cards" in line for line in logs)
    with DB.connect(state / "catalog.db") as c:
        assert DB.is_listing(DB.get_drive(c, "Cards"))
        after = [tuple(r) for r in c.execute("SELECT * FROM files WHERE drive_name='Cards'")]
        assert after == before


def _local_and_listing(conn, tmp_path, cat, *, listing_extra=None):
    tree = make_tree(
        tmp_path / "usb", {"2019/IMG_0001.jpg": b"a" * 1001, "2019/only.jpg": b"b" * 777}
    )
    cat(tree, "usb")
    objs = [s3obj("photos/2019/IMG_0001.jpg", 1001)] + (listing_extra or [])
    imp(conn, write_s3(tmp_path / "l.json", objs), reference=True)


def test_reconcile_against_listing_is_name_size_only(conn, tmp_path, cat):
    _local_and_listing(conn, tmp_path, cat)
    res = reconcile(conn, "usb", ["bkt"])
    ev = {i.rec.rel: i.evidence for i in res.items}
    assert ev == {"2019/IMG_0001.jpg": Evidence.NAME_SIZE, "2019/only.jpg": Evidence.NONE}
    assert not res.fully_covered
    assert not res.blockers
    assert "bucket listing" in render_text(res)


def test_failed_listing_is_a_blocker_not_an_empty_bucket(conn, tmp_path, cat):
    _local_and_listing(conn, tmp_path, cat)
    imp(conn, write_s3(tmp_path / "bad.json", many(2), NextToken="t"))
    res = reconcile(conn, "usb", ["bkt"])
    assert any("BLOCKER" in b and "bkt" in b for b in res.blockers)
    # and as the subject
    res2 = reconcile(conn, "bkt", ["usb"])
    assert res2.blockers


def test_reconcile_live_does_not_fail_on_a_listing_and_asks_for_a_newer_one(conn, tmp_path, cat):
    _local_and_listing(conn, tmp_path, cat)
    res = reconcile(conn, "usb", ["bkt"], live=True)
    assert res.live_checked and res.live_unchecked == 0 and not res.blockers
    assert any("needs a newer listing" in w and "ago" in w for w in res.warnings)
    # the match is not demoted just because a bucket cannot be stat'ed
    assert {i.rec.rel: i.evidence for i in res.items}["2019/IMG_0001.jpg"] == Evidence.NAME_SIZE


def test_dedupe_does_not_tell_the_user_to_mount_and_hash_a_bucket(conn, tmp_path, cat):
    from driveaudit.dedupe import find_duplicates
    from driveaudit.dedupe import render_text as dedupe_text

    _local_and_listing(conn, tmp_path, cat)
    rep = find_duplicates(conn, weak=True)
    assert rep.unhashed_candidates == 0  # nothing to hash: the only collision is with a bucket
    text = dedupe_text(rep)
    assert "run `driveaudit hash`" not in text
    assert "carry no content hashes" in text and "involves a bucket listing" in text


def test_hash_candidates_ignore_collisions_with_listing_objects(conn, tmp_path, cat):
    from driveaudit.catalog import pending_counts

    _local_and_listing(conn, tmp_path, cat)
    assert pending_counts(conn, "usb") == (0, 0)


def test_folder_plan_rejects_url_destination_and_listing_source(conn, tmp_path, cat):
    _local_and_listing(conn, tmp_path, cat)
    for dest in ("s3://example-bucket/backup", "S3://example-bucket", "gs://x/y"):
        with pytest.raises(DB.CatalogError, match="is a URL"):
            build_plan(conn, ["usb"], ["bkt"], dest)
    assert not (tmp_path / "s3:").exists()
    with pytest.raises(DB.CatalogError, match="bucket listing"):
        build_plan(conn, ["bkt"], ["usb"], str(tmp_path / "dest"))


def run(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    out = capsys.readouterr()
    return e.value.code, out.out, out.err


def test_cli_import_status_mark_plan_and_forget(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    monkeypatch.chdir(tmp_path)
    f = write_s3(tmp_path / "l.json", many(3))
    ts = "2020-01-02T03:04:05Z"
    code, out, _ = run(
        capsys, "import-listing", str(f), "--name", "bkt", "--location", LOC, "--listing-time", ts
    )
    assert code == 0 and "complete" in out
    code, out, _ = run(capsys, "drives")
    assert "listing" in out and LOC in out and "days ago" in out and "s3api" in out
    assert "INCOMPLETE" not in out
    assert run(capsys, "mark", "bkt")[0] == 0
    assert "reference" in run(capsys, "status")[1]
    code, _, err = run(capsys, "plan", "bkt", "--dest", str(tmp_path / "d"), "--against", "bkt")
    assert code == 2 and "bucket listing" in err
    code, _, err = run(capsys, "plan", "bkt", "--dest", "s3://example-bucket/x")
    assert code == 2 and "bucket listing" in err  # a listing is never a source, to a bucket either
    bad = tmp_path / "bad.json"
    bad.write_text("{oops")
    code, out, err = run(capsys, "import-listing", str(bad), "--name", "bkt", "--location", LOC)
    assert code == 1 and "INCOMPLETE" in err + out
    assert "INCOMPLETE" in run(capsys, "drives")[1]
    code, _, err = run(capsys, "import-listing", str(f), "--name", "x", "--location", "nope")
    assert code == 2 and "s3://" in err
    code, _, err = run(
        capsys, "import-listing", str(f), "--name", "x", "--location", LOC, "--listing-time", "soon"
    )
    assert code == 2
    assert run(capsys, "forget", "bkt", "--yes")[0] == 0
    assert "no drives" in run(capsys, "drives")[1]
