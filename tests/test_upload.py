"""Bucket destinations: upload lists from `plan --dest s3://`, and `verify-upload` afterward.

Synthetic drives (temp folders) and synthetic listing rows only; nothing touches a bucket.
"""

import hashlib
import json
import os
import time

import pytest

from driveaudit import db as DB
from driveaudit.cli import main
from driveaudit.plan import PLAN_VERSION, build_plan, plan_from_json, plan_to_json, verify_copy
from driveaudit.upload import (
    CONFLICT,
    PRESENT,
    UNSUPPORTED,
    UPLOAD,
    build_bucket_plan,
    object_key,
    rclone_command,
    render_plan_text,
    render_verify_json,
    render_verify_text,
    summary,
    unsupported_reason,
    verify_upload,
    write_upload_lists,
)

from .conftest import blob, make_tree

DEST = "s3://example-bucket/rescued"


def add_listing(
    conn, name, location, objects, *, complete=True, taken=None, uploaded=None, fmt="s3api"
):
    """objects: key relative to ``location`` -> (size, storage_class, etag). Objects are last
    modified at ``uploaded`` (default: when the listing was taken, after the plan). For
    ``fmt="rclone"`` the third value is the MD5 rclone reported and there is no ETag."""
    t = time.time() + 60 if taken is None else taken
    mtime_ns = int((t if uploaded is None else uploaded) * 1e9)
    conn.execute(
        "INSERT INTO drives (drive_name, mount_path, kind, listing_time, listing_format,"
        " walk_complete, catalog_end, notes) VALUES (?, ?, 'listing', ?, ?, ?, ?, ?)",
        (name, location, t, fmt, int(complete), t, None if complete else "leftover NextToken"),
    )
    for key, (size, sc, etag) in objects.items():
        etag, md5_ = (None, etag) if fmt == "rclone" else (etag, None)
        conn.execute(
            "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag, md5,"
            " storage_class) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, key, size, mtime_ns, etag, md5_, sc),
        )
    DB.refresh_totals(conn, name, commit=False)
    conn.commit()


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


@pytest.fixture
def usb(tmp_path, conn, cat):
    """usb holds a (on the nas too), b and c (only here), and small.txt (a small object)."""
    make_tree(tmp_path / "nas", {"a.mov": blob("a")})
    make_tree(
        tmp_path / "usb",
        {
            "a.mov": blob("a"),
            "dir/b.mov": blob("b", 200_000),
            "c.mov": blob("c", 150_000),
            "small.txt": "tiny",
        },
    )
    cat(tmp_path / "nas", "nas", reference=True)
    cat(tmp_path / "usb", "usb")
    cat.hash_all()
    return tmp_path / "usb"


def ops_by_rel(plan):
    return {o.rel: o for o in plan.ops}


def test_bucket_plan_keys_and_summary_without_a_destination_listing(conn, usb):
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST + "/")
    assert plan.dest == DEST and plan.dest_kind == "bucket"
    ops = ops_by_rel(plan)
    assert set(ops) == {"dir/b.mov", "c.mov", "small.txt"}  # a.mov is covered on the reference
    assert ops["dir/b.mov"].key == "rescued/usb/dir/b.mov"
    assert all(o.upload == UPLOAD for o in plan.ops)
    s = summary(plan)
    assert s["objects"] == 3 and s["bytes"] == 200_000 + 150_000 + 4
    assert s["small_objects"] == 1 and s["small_bytes"] == 4
    assert any("no imported listing covers" in w for w in plan.warnings)
    assert not plan.blockers
    text = render_plan_text(plan)
    assert "nothing has been uploaded" in text and "3 objects" in text
    assert "small objects: 1 under 128 KiB" in text


def test_conflicts_are_left_out_and_same_size_objects_are_not_uploaded_again(conn, usb):
    add_listing(
        conn,
        "dest",
        "s3://example-bucket",
        {
            "rescued/usb/c.mov": (150_000, "STANDARD", "x"),  # same key, same size
            "rescued/usb/dir/b.mov": (123, "STANDARD", "y"),  # same key, other size
            "elsewhere/small.txt": (4, "STANDARD", "z"),  # other key: irrelevant
        },
    )
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    ops = ops_by_rel(plan)
    assert plan.dest_listing == "dest"
    assert ops["c.mov"].upload == PRESENT
    assert ops["dir/b.mov"].upload == CONFLICT and "123 bytes" in ops["dir/b.mov"].note
    assert ops["small.txt"].upload == UPLOAD
    assert summary(plan)["objects"] == 1
    assert any("left out of the upload lists" in w for w in plan.warnings)
    text = render_plan_text(plan)
    assert "conflict: usb:dir/b.mov" in text


def test_incomplete_destination_listing_is_a_blocker(conn, usb):
    add_listing(conn, "dest", "s3://example-bucket/rescued", {}, complete=False)
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    assert plan.blockers and "incomplete" in plan.blockers[0] + plan.blockers[-1]


def test_destination_listing_must_cover_the_destination(conn, usb):
    add_listing(conn, "other", "s3://example-bucket/photos", {"x": (1, "STANDARD", "e")})
    add_listing(conn, "a", "s3://example-bucket", {"x": (1, "STANDARD", "e")})
    add_listing(conn, "b", "s3://example-bucket/rescued", {"x": (1, "STANDARD", "e")})
    with pytest.raises(DB.CatalogError, match="not the destination"):
        build_bucket_plan(conn, ["usb"], ["nas"], DEST, dest_listing="other")
    with pytest.raises(DB.CatalogError, match="several imported listings"):
        build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    assert build_bucket_plan(conn, ["usb"], ["nas"], DEST, dest_listing="b").dest_listing == "b"
    with pytest.raises(DB.CatalogError, match="not an imported bucket listing"):
        build_bucket_plan(conn, ["usb"], ["nas"], DEST, dest_listing="nas")


def test_unsupported_names():
    assert unsupported_reason("rescued/usb/ok name ü.mov") is None
    assert "UTF-8" in unsupported_reason("rescued/usb/" + os.fsdecode(b"bad\xff.mov"))
    assert "line break" in unsupported_reason("rescued/usb/two\nlines.mov")
    assert "control character" in unsupported_reason("rescued/usb/bell\x07.mov")
    assert "1,024" in unsupported_reason("k/" + "x" * 1023)
    assert unsupported_reason("k/" + "x" * 1022) is None
    assert object_key("", "my/drive", "a/b") == "my_drive/a/b"


def test_names_the_tools_cannot_carry_are_separated_out(tmp_path, conn, cat):
    make_tree(tmp_path / "d", {"line\nbreak.txt": "one", "fine.txt": "two"})
    make_tree(tmp_path / "ref", {"other.txt": "unrelated"})
    cat(tmp_path / "d", "d")
    cat(tmp_path / "ref", "ref", reference=True)
    long_dest = "s3://example-bucket/" + "p" * 1020
    plan = build_bucket_plan(conn, ["d"], ["ref"], DEST)
    ops = ops_by_rel(plan)
    assert ops["line\nbreak.txt"].upload == UNSUPPORTED
    assert ops["fine.txt"].upload == UPLOAD
    lists = write_upload_lists(plan, tmp_path / "lists")
    assert lists.rclone["d"].read_bytes() == b"fine.txt\n"
    assert lists.files0["d"].read_bytes() == b"fine.txt\0"
    assert [o["path"] for o in json.loads(lists.json.read_text())["objects"]] == ["fine.txt"]
    plan = build_bucket_plan(conn, ["d"], ["ref"], long_dest)
    assert all(o.upload == UNSUPPORTED for o in plan.ops)
    assert "S3 allows 1,024" in ops_by_rel(plan)["fine.txt"].note


def test_upload_lists_and_rclone_command(tmp_path, conn, usb):
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST, storage_class="deep_archive")
    assert plan.storage_class == "DEEP_ARCHIVE"
    lists = write_upload_lists(plan, tmp_path / "lists")
    assert sorted(lists.files0["usb"].read_bytes().split(b"\0")[:-1]) == [
        b"c.mov",
        b"dir/b.mov",
        b"small.txt",
    ]
    assert (
        lists.rclone["usb"].read_text().splitlines()
        == lists.files0["usb"].read_text().split("\0")[:-1]
    )
    doc = json.loads(lists.json.read_text())
    assert doc["dest"] == DEST and doc["storage_class"] == "DEEP_ARCHIVE"
    obj = {o["path"]: o for o in doc["objects"]}["dir/b.mov"]
    assert obj["key"] == "rescued/usb/dir/b.mov" and obj["size"] == 200_000
    assert obj["source"] == str(usb / "dir" / "b.mov") and len(obj["sha256"] or "") in (0, 64)
    assert oct(lists.json.stat().st_mode & 0o777) == "0o600"
    cmd = rclone_command(plan, "usb", lists.rclone["usb"], "myremote")
    assert cmd.startswith("rclone copy --files-from-raw=")
    assert "--ignore-existing" in cmd and "--s3-storage-class=DEEP_ARCHIVE" in cmd
    assert cmd.endswith(f"-- {usb}/ myremote:example-bucket/rescued/usb")
    with pytest.raises(FileExistsError):  # never overwrites an earlier list
        write_upload_lists(plan, tmp_path / "lists")
    with pytest.raises(DB.CatalogError, match="storage class"):
        build_bucket_plan(conn, ["usb"], ["nas"], DEST, storage_class="no; rm")


def test_bucket_plan_json_round_trip_and_folder_plans_unchanged(tmp_path, conn, usb):
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST, storage_class="GLACIER")
    data = json.loads(plan_to_json(plan))
    assert data["version"] == 2 and data["dest_kind"] == "bucket"
    back = plan_from_json(plan_to_json(plan))
    assert back.dest_kind == "bucket" and back.storage_class == "GLACIER"
    assert [(o.key, o.upload) for o in back.ops] == [(o.key, o.upload) for o in plan.ops]
    with pytest.raises(DB.CatalogError, match="verify-upload"):
        verify_copy(back)
    data["dest_kind"] = "dir"
    with pytest.raises(DB.CatalogError, match="not a valid"):
        plan_from_json(json.dumps(data))
    folder = build_plan(conn, ["usb"], ["nas"], str(tmp_path / "out"))
    fdata = json.loads(plan_to_json(folder))
    assert fdata["version"] == PLAN_VERSION == 1 and "dest_kind" not in fdata
    assert "key" not in fdata["ops"][0]
    assert plan_from_json(plan_to_json(folder)).dest_kind == "dir"


@pytest.fixture
def uploaded(conn, usb):
    """A plan made before the upload, and a fresh listing of the bucket taken after it."""
    plan = plan_from_json(plan_to_json(build_bucket_plan(conn, ["usb"], ["nas"], DEST)))
    plan.storage_class = "STANDARD"
    return plan


def test_verify_upload_reports_every_outcome(conn, usb, uploaded):
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000))),
            "rescued/usb/c.mov": (149_999, "STANDARD", "e"),  # truncated upload
            # small.txt is missing
        },
    )
    res = verify_upload(conn, uploaded, "fresh")
    by = {i.path: i for i in res.items}
    assert by["dir/b.mov"].result == "size_only"
    assert by["c.mov"].result == "size_mismatch" and "149,999" in by["c.mov"].note
    assert by["small.txt"].result == "missing"
    assert not res.passed() and not res.blockers
    text = render_verify_text(res)
    assert "RESULT: FAIL" in text and "missing: usb:small.txt -> rescued/usb/small.txt" in text
    assert "does not prove the source file was good" in text
    data = json.loads(render_verify_json(res))
    assert data["counts"]["missing"] == 1 and data["counts"]["size_only"] == 1
    assert data["passed"] is False


def test_size_only_passes_but_says_so_and_require_etag_fails(conn, usb, uploaded):
    add_listing(
        conn,
        "fresh",
        DEST,  # a listing of exactly the destination prefix
        {
            "usb/dir/b.mov": (200_000, "STANDARD", "a" * 32),
            "usb/c.mov": (150_000, "STANDARD", "b" * 32),
            "usb/small.txt": (4, "STANDARD", "c" * 32),
        },
    )
    res = verify_upload(conn, uploaded, "fresh")
    assert res.count("size_only") == 3 and res.passed()
    assert not res.passed(require_etag=True)
    text = render_verify_text(res)
    assert "PASS (size only for 3 files)" in text and "--prove" in text
    assert "FAIL" in render_verify_text(res, require_etag=True)


def test_wrong_storage_class_fails_and_unlisted_class_is_warned(conn, usb, uploaded):
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", "e"),
            "rescued/usb/c.mov": (150_000, "GLACIER", "e"),
            "rescued/usb/small.txt": (4, None, "e"),
        },
    )
    res = verify_upload(conn, uploaded, "fresh")
    assert res.wrong_class == 1 and res.class_unlisted == 1 and not res.passed()
    assert "storage class GLACIER: usb:c.mov" in render_verify_text(res)
    res = verify_upload(conn, uploaded, "fresh", storage_class="glacier")
    assert res.wrong_class == 1  # now dir/b.mov is the odd one out
    uploaded.storage_class = None
    res = verify_upload(conn, uploaded, "fresh")
    assert res.wrong_class == 0 and "not checked" in render_verify_text(res)


def test_listing_taken_before_the_plan_or_incomplete_is_a_blocker(conn, usb, uploaded):
    objs = {"rescued/usb/c.mov": (150_000, "STANDARD", "e")}
    add_listing(conn, "old", "s3://example-bucket", objs, taken=uploaded.created - 10)
    res = verify_upload(conn, uploaded, "old")
    assert any("before the plan was made" in b for b in res.blockers) and not res.passed()
    DB.forget_drive(conn, "old")
    add_listing(conn, "partial", "s3://example-bucket", objs, complete=False)
    res = verify_upload(conn, uploaded, "partial")
    assert any("incomplete" in b for b in res.blockers)


def test_verify_upload_refuses_wrong_inputs(tmp_path, conn, usb, uploaded):
    add_listing(conn, "photos", "s3://example-bucket/photos", {"x": (1, "STANDARD", "e")})
    with pytest.raises(DB.CatalogError, match="not the plan's destination"):
        verify_upload(conn, uploaded, "photos")
    with pytest.raises(DB.CatalogError, match="not an imported bucket listing"):
        verify_upload(conn, uploaded, "usb")
    folder = build_plan(conn, ["usb"], ["nas"], str(tmp_path / "out"))
    with pytest.raises(DB.CatalogError, match="verify-copy"):
        verify_upload(conn, folder, "photos")


def test_left_out_files_never_pass(conn, usb):
    add_listing(conn, "dest", "s3://example-bucket", {"rescued/usb/c.mov": (7, "STANDARD", "e")})
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/c.mov": (7, "STANDARD", "e"),
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", "e"),
            "rescued/usb/small.txt": (4, "STANDARD", "e"),
        },
    )
    res = verify_upload(conn, plan, "fresh")
    item = {i.path: i for i in res.items}["c.mov"]
    assert item.result == "not_uploaded" and item.note.startswith("conflict")
    assert not res.passed()


def test_prove_reads_sources_and_proves_the_planned_keys(conn, usb, uploaded):
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000))),
            "rescued/usb/c.mov": (150_000, "STANDARD", md5(b"something else")),
            "rescued/usb/small.txt": (4, "STANDARD", "0123abcd" * 4 + "-2"),
        },
    )
    res = verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    by = {i.path: i for i in res.items}
    assert by["dir/b.mov"].result == "etag"
    assert by["c.mov"].result == "etag_different"
    assert by["small.txt"].result == "size_only" and "could not be decided" in by["small.txt"].note
    assert res.bytes_read == 200_000 + 150_000  # small.txt has no part layout to try
    assert not res.passed()
    # the proofs are stored: a later run without --prove still sees them
    again = verify_upload(conn, uploaded, "fresh")
    assert {i.path: i.result for i in again.items} == {i.path: i.result for i in res.items}


def test_a_proof_of_another_version_of_the_file_does_not_count(conn, usb, uploaded, cat):
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {"rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000)))},
    )
    verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    p = usb / "dir" / "b.mov"
    os.utime(p, ns=(p.stat().st_mtime_ns + 10**9,) * 2)  # same bytes, new mtime
    cat(usb, "usb")
    res = verify_upload(conn, uploaded, "fresh")
    assert {i.path: i for i in res.items}["dir/b.mov"].result == "size_only"


def test_prove_with_unmounted_source_warns_and_stays_size_only(conn, usb, uploaded):
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {"rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000)))},
    )
    res = verify_upload(
        conn, uploaded, "fresh", prove=True, mounts={"usb": "/nonexistent"}, log=lambda *_: None
    )
    assert {i.path: i for i in res.items}["dir/b.mov"].result == "size_only"
    assert any("not proven" in w for w in res.warnings)


def test_an_object_older_than_the_plan_fails_unless_its_etag_is_proven(conn, usb, uploaded):
    # no destination listing at plan time; old objects of the same size already sat at the keys,
    # so rclone --ignore-existing skipped them: a size match proves nothing here
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000))),
            "rescued/usb/c.mov": (150_000, "STANDARD", "0123abcd" * 4 + "-3"),
            "rescued/usb/small.txt": (4, "STANDARD", md5(b"tiny")),
        },
        uploaded=uploaded.created - 3600,
    )
    res = verify_upload(conn, uploaded, "fresh")
    assert {i.result for i in res.items} == {"pre_existing"} and not res.passed()
    assert "only an ETag proof" in render_verify_text(res)
    res = verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    by = {i.path: i.result for i in res.items}
    assert by == {"dir/b.mov": "etag", "small.txt": "etag", "c.mov": "pre_existing"}
    assert not res.passed()


def test_present_at_plan_time_needs_an_etag_proof(conn, usb):
    add_listing(
        conn, "dest", "s3://example-bucket", {"rescued/usb/c.mov": (150_000, "STANDARD", "e")}
    )
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    assert ops_by_rel(plan)["c.mov"].upload == PRESENT
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/c.mov": (150_000, "STANDARD", md5(blob("c", 150_000))),
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", "x" * 32),
            "rescued/usb/small.txt": (4, "STANDARD", "y" * 32),
        },
    )
    by = {i.path: i.result for i in verify_upload(conn, plan, "fresh").items}
    assert by["c.mov"] == "pre_existing" and by["small.txt"] == "size_only"
    res = verify_upload(conn, plan, "fresh", prove=True, log=lambda *_: None)
    assert {i.path: i for i in res.items}["c.mov"].result == "etag"


def test_a_later_name_only_prove_never_erases_a_different(conn, usb, uploaded):
    from driveaudit.etag import prove_drive

    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000))),
            "rescued/usb/c.mov": (150_000, "STANDARD", md5(b"something else")),
            "rescued/usb/small.txt": (4, "STANDARD", md5(b"tiny")),
        },
    )
    res = verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    assert {i.path: i for i in res.items}["c.mov"].result == "etag_different"
    pr = prove_drive(conn, "usb", str(usb), "fresh", log=lambda *_: None)  # pairs by name only
    assert pr.counts["unknown"] == 1
    again = verify_upload(conn, uploaded, "fresh")
    assert {i.path: i for i in again.items}["c.mov"].result == "etag_different"
    assert not again.passed()


def test_rclone_listing_md5_match_is_labeled_and_size_only_is_warned(conn, usb):
    # the plan saw the destination (empty at these keys) in a fresh listing
    add_listing(conn, "before", "s3://example-bucket", {}, taken=time.time() - 60)
    uploaded = build_bucket_plan(conn, ["usb"], ["nas"], DEST, dest_listing="before")
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", md5(blob("b", 200_000))),
            "rescued/usb/c.mov": (150_000, "STANDARD", ""),
            "rescued/usb/small.txt": (4, "STANDARD", ""),
        },
        uploaded=uploaded.created - 3600,  # rclone lists file mtimes: never read as upload times
        fmt="rclone",
    )
    res = verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    by = {i.path: i for i in res.items}
    assert by["dir/b.mov"].result == "etag" and "MD5 reported by rclone" in by["dir/b.mov"].note
    assert by["c.mov"].result == "size_only"
    assert any("rclone listing shows file modification times" in w for w in res.warnings)


def test_old_destination_listing_is_warned(conn, usb):
    add_listing(
        conn,
        "dest",
        "s3://example-bucket",
        {"x": (1, "STANDARD", "e")},
        taken=time.time() - 10 * 86400,
    )
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST)
    assert any("10 days old" in w for w in plan.warnings)
    assert "(taken 20" in render_plan_text(plan)


def run(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    out = capsys.readouterr()
    return e.value.code, out.out, out.err


def write_s3(path, location_prefix, objects, when="2030-01-01T00:00:00Z"):
    data = {
        "Contents": [
            {
                "Key": f"{location_prefix}{k}",
                "Size": size,
                "LastModified": when,
                "ETag": f'"{etag}"',
                "StorageClass": "STANDARD",
            }
            for k, (size, etag) in objects.items()
        ]
    }
    path.write_text(json.dumps(data))
    return path


def test_cli_plan_to_bucket_then_verify_upload(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    make_tree(tmp_path / "usb", {"a.mov": blob("a"), "b.txt": "bee"})
    make_tree(tmp_path / "nas", {"other.txt": "unrelated"})
    assert run(capsys, "catalog", str(tmp_path / "nas"), "--name", "nas", "--reference")[0] == 0
    assert run(capsys, "catalog", str(tmp_path / "usb"), "--name", "usb")[0] == 0
    code, out, err = run(
        capsys,
        "plan",
        "usb",
        "--dest",
        DEST,
        "--storage-class",
        "STANDARD",
        "--export-lists",
        str(tmp_path / "lists"),
        "--rclone-remote",
        "myremote",
        "--output",
        str(tmp_path / "plan.json"),
    )
    assert code == 0, err
    assert "UPLOAD PLAN" in out and "myremote:example-bucket/rescued/usb" in out
    assert (tmp_path / "lists" / "usb.rclone-files").exists()
    assert json.loads((tmp_path / "plan.json").read_text())["dest_kind"] == "bucket"

    listing = write_s3(
        tmp_path / "fresh.json",
        "rescued/usb/",
        {"a.mov": (40_000, md5(blob("a"))), "b.txt": (3, md5(b"bee"))},
    )
    loc = "s3://example-bucket/rescued"
    assert run(capsys, "import-listing", str(listing), "--name", "fresh", "--location", loc)[0] == 0
    code, out, _ = run(capsys, "verify-upload", str(tmp_path / "plan.json"), "--against", "fresh")
    assert code == 0 and "PASS (size only for 2 files)" in out
    code, out, _ = run(
        capsys,
        "verify-upload",
        str(tmp_path / "plan.json"),
        "--against",
        "fresh",
        "--require-etag",
    )
    assert code == 1
    code, out, _ = run(
        capsys,
        "verify-upload",
        str(tmp_path / "plan.json"),
        "--against",
        "fresh",
        "--prove",
        "--require-etag",
        "--format",
        "json",
    )
    data = json.loads(out)
    assert code == 0 and data["counts"]["etag"] == 2 and data["passed"] is True
    code, _, err = run(capsys, "verify-copy", str(tmp_path / "plan.json"))
    assert code == 2 and "verify-upload" in err


def test_cli_bucket_only_flags_need_a_bucket(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    make_tree(tmp_path / "usb", {"a.mov": blob("a")})
    run(capsys, "catalog", str(tmp_path / "usb"), "--name", "usb")
    make_tree(tmp_path / "nas", {"other.txt": "unrelated"})
    run(capsys, "catalog", str(tmp_path / "nas"), "--name", "nas", "--reference")
    code, _, err = run(
        capsys, "plan", "usb", "--dest", str(tmp_path / "o"), "--storage-class", "GLACIER"
    )
    assert code == 2 and "only to a bucket destination" in err
    code, _, err = run(
        capsys,
        "plan",
        "usb",
        "--dest",
        DEST,
        "--export-lists",
        str(tmp_path / "usb" / "lists"),
    )
    assert code == 2 and "inside a cataloged drive" in err
    assert not (tmp_path / "usb" / "lists").exists()


def test_rclone_size_match_without_a_fresh_plan_listing_fails(conn, usb, uploaded):
    # no destination listing at plan time: an old same-size object at the key, skipped by
    # rclone --ignore-existing, looks exactly like an upload in an rclone listing
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {
            "rescued/usb/dir/b.mov": (200_000, "STANDARD", ""),
            "rescued/usb/c.mov": (150_000, "STANDARD", ""),
            "rescued/usb/small.txt": (4, "STANDARD", md5(b"tiny")),
        },
        fmt="rclone",
    )
    res = verify_upload(conn, uploaded, "fresh")
    assert {i.result for i in res.items} == {"pre_existing"} and not res.passed()
    assert "may have been there before the plan" in render_verify_text(res)
    res = verify_upload(conn, uploaded, "fresh", prove=True, log=lambda *_: None)
    assert {i.path: i.result for i in res.items}["small.txt"] == "etag"


def test_rclone_size_match_with_a_stale_plan_listing_fails(conn, usb):
    add_listing(conn, "before", "s3://example-bucket", {}, taken=time.time() - 3 * 86400)
    plan = build_bucket_plan(conn, ["usb"], ["nas"], DEST, dest_listing="before")
    add_listing(
        conn,
        "fresh",
        "s3://example-bucket",
        {"rescued/usb/c.mov": (150_000, "STANDARD", "")},
        fmt="rclone",
    )
    by = {i.path: i.result for i in verify_upload(conn, plan, "fresh").items}
    assert by["c.mov"] == "pre_existing"
