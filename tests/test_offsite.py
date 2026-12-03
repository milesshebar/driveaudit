"""The offsite role and the "what still needs offsite" report (synthetic drives and listings)."""

import json
import time

import pytest

from driveaudit import db as DB
from driveaudit.cli import main
from driveaudit.matching import Evidence
from driveaudit.offsite import ENCRYPTED_NOTE, offsite_report, render_json, render_text
from driveaudit.plan import build_plan
from driveaudit.reconcile import reconcile
from driveaudit.reconcile import render_json as reconcile_json

from .conftest import blob, make_tree


def add_listing(conn, name, objects, *, complete=True, offsite=True, reference=False, age_days=0):
    """objects: key -> (size, storage_class, etag). Rows exactly as an importer would write them."""
    t = time.time() - age_days * 86400
    conn.execute(
        "INSERT INTO drives (drive_name, mount_path, kind, listing_time, listing_format,"
        " is_offsite, is_reference, walk_complete, catalog_end)"
        " VALUES (?, ?, 'listing', ?, 's3api', ?, ?, ?, ?)",
        (name, f"s3://{name}", t, int(offsite), int(reference), int(complete), t),
    )
    for key, (size, sc, etag) in objects.items():
        conn.execute(
            "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag, storage_class)"
            " VALUES (?, ?, ?, 1, ?, ?)",
            (name, key, size, etag, sc),
        )
    DB.refresh_totals(conn, name, commit=False)
    conn.commit()


def prove(conn, local_drive, rel, listing, key, *, result="match"):
    size, mtime = conn.execute(
        "SELECT file_size, mtime_ns FROM files WHERE drive_name = ? AND rel_path = ?",
        (local_drive, rel),
    ).fetchone()
    etag = conn.execute(
        "SELECT etag FROM files WHERE drive_name = ? AND rel_path = ?", (listing, key)
    ).fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO etag_proofs VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
        (local_drive, rel, size, mtime, listing, key, etag, result, time.time()),
    )
    conn.commit()


def by_rel(res):
    return {i.rec.rel: i for i in res.items}


@pytest.fixture
def world(tmp_path, conn, cat):
    """nas (reference): a (also on cold, hashed), b (name+size in bucket only), c (nowhere),
    d (etag-proven in bucket), e (only in an archive class)."""
    make_tree(
        tmp_path / "nas",
        {
            "a.mov": blob("a"),
            "b.mov": blob("b"),
            "c.mov": blob("c"),
            "d.mov": blob("d"),
            "e.mov": blob("e"),
        },
    )
    make_tree(tmp_path / "cold", {"copy/a.mov": blob("a")})
    cat(tmp_path / "nas", "nas", reference=True)
    cat(tmp_path / "cold", "cold")
    cat.hash_all()
    DB.set_offsite(conn, "cold", True)
    add_listing(
        conn,
        "example-bucket",
        {
            "photos/b.mov": (40_000, "STANDARD", "e1"),
            "photos/d-renamed.bin": (40_000, "STANDARD", "e2"),
            "photos/e.mov": (40_000, "DEEP_ARCHIVE", "e3"),
        },
    )
    return tmp_path


def test_three_answers(world, conn):
    prove(conn, "nas", "d.mov", "example-bucket", "photos/d-renamed.bin")
    res = offsite_report(conn)
    it = by_rel(res)
    assert it["a.mov"].evidence == Evidence.VERIFIED and res.answer(it["a.mov"]) == "proven"
    assert it["d.mov"].evidence == Evidence.ETAG and res.answer(it["d.mov"]) == "proven"
    assert it["b.mov"].evidence == Evidence.NAME_SIZE and res.answer(it["b.mov"]) == "unproven"
    assert it["c.mov"].evidence == Evidence.NONE and res.answer(it["c.mov"]) == "missing"
    assert not res.all_proven
    text = render_text(res)
    assert "etag" in text and ENCRYPTED_NOTE in text
    assert "verified" in text.split("PROVEN OFFSITE")[1]


def test_name_size_never_covers(world, conn):
    res = offsite_report(conn, min_evidence=Evidence.PROBABLE)
    assert res.answer(by_rel(res)["b.mov"]) == "unproven"


def test_etag_is_not_verified_and_bar_verified_demotes_it(world, conn):
    prove(conn, "nas", "d.mov", "example-bucket", "photos/d-renamed.bin")
    res = offsite_report(conn, min_evidence=Evidence.VERIFIED)
    d = by_rel(res)["d.mov"]
    assert d.evidence == Evidence.ETAG and res.answer(d) == "unproven"
    data = json.loads(render_json(res))
    assert data["answers"]["unproven"]["by_evidence"]["etag"]["files"] == 1
    assert "verified" in data["answers"]["proven"]["by_evidence"]  # a.mov, a real verified


def test_stale_etag_proof_stops_counting(world, conn, tmp_path):
    prove(conn, "nas", "d.mov", "example-bucket", "photos/d-renamed.bin")
    assert by_rel(offsite_report(conn))["d.mov"].evidence == Evidence.ETAG
    conn.execute("UPDATE files SET mtime_ns = mtime_ns + 1 WHERE rel_path = 'd.mov'")
    conn.commit()
    assert by_rel(offsite_report(conn))["d.mov"].evidence == Evidence.NONE


def test_non_match_proofs_do_not_count(world, conn):
    prove(conn, "nas", "d.mov", "example-bucket", "photos/d-renamed.bin", result="unknown")
    assert by_rel(offsite_report(conn))["d.mov"].evidence == Evidence.NONE


def test_archive_class_counts_with_warning(world, conn):
    prove(conn, "nas", "e.mov", "example-bucket", "photos/e.mov")
    res = offsite_report(conn)
    e = by_rel(res)["e.mov"]
    assert res.answer(e) == "proven" and e.archive and e.storage_class == "DEEP_ARCHIVE"
    assert any("restore" in w and "DEEP_ARCHIVE" in w for w in res.warnings)
    data = json.loads(render_json(res))
    assert data["archive"]["files"] == 1 and data["archive"]["bytes"] == 40_000
    assert data["storage_classes"]["DEEP_ARCHIVE"]["files"] == 1
    assert "needs restore" in render_text(res)


def test_glacier_ir_is_readable_and_a_readable_copy_is_preferred(world, conn):
    add_listing(
        conn,
        "second-bucket",
        {"x/e.mov": (40_000, "GLACIER_IR", "z1"), "y/b.mov": (40_000, "GLACIER", "z2")},
    )
    res = offsite_report(conn)
    e = by_rel(res)["e.mov"]  # DEEP_ARCHIVE in one listing, GLACIER_IR in the other
    assert not e.archive and e.storage_class == "GLACIER_IR"
    b = by_rel(res)["b.mov"]  # STANDARD copy beats the GLACIER one
    assert not b.archive and b.storage_class == "STANDARD"


def test_incomplete_listing_is_a_blocker(world, conn):
    conn.execute("UPDATE drives SET walk_complete = 0 WHERE drive_name = 'example-bucket'")
    conn.commit()
    res = offsite_report(conn)
    assert res.blockers and "not an empty bucket" in res.blockers[0]
    assert not res.all_proven


def test_all_proven_and_stale_age_warning(tmp_path, conn, cat):
    make_tree(tmp_path / "nas", {"a.mov": blob("a")})
    cat(tmp_path / "nas", "nas", reference=True)
    add_listing(conn, "example-bucket", {"a.mov": (40_000, "STANDARD", "q")}, age_days=90)
    prove(conn, "nas", "a.mov", "example-bucket", "a.mov")
    res = offsite_report(conn)
    assert res.all_proven
    assert any("STALE" in w and "example-bucket" in w for w in res.warnings)
    assert ENCRYPTED_NOTE not in render_text(res)  # the note appears only with unproven files


def test_source_that_is_also_offsite_does_not_cover_itself(tmp_path, conn, cat):
    make_tree(tmp_path / "nas", {"a.mov": blob("a")})
    cat(tmp_path / "nas", "nas", reference=True)
    cat.hash_all()
    DB.set_offsite(conn, "nas", True)
    add_listing(conn, "example-bucket", {"z.bin": (5, "STANDARD", "q")})
    res = offsite_report(conn)
    assert by_rel(res)["a.mov"].evidence == Evidence.NONE
    # with only itself as target there is nothing to match against, and it says so
    conn.execute("UPDATE drives SET is_offsite = 0 WHERE drive_name = 'example-bucket'")
    conn.commit()
    assert any("no other offsite" in w for w in offsite_report(conn).warnings)


def test_two_reference_drives_that_are_both_offsite_cover_each_other(tmp_path, conn, cat):
    make_tree(tmp_path / "n1", {"a.mov": blob("a")})
    make_tree(tmp_path / "n2", {"a2.mov": blob("a"), "own.mov": blob("own")})
    cat(tmp_path / "n1", "n1", reference=True)
    cat(tmp_path / "n2", "n2", reference=True)
    cat.hash_all()
    DB.set_offsite(conn, "n1", True)
    DB.set_offsite(conn, "n2", True)
    res = offsite_report(conn)
    ev = {(i.rec.drive, i.rec.rel): i.evidence for i in res.items}
    assert ev[("n1", "a.mov")] == Evidence.VERIFIED and ev[("n2", "own.mov")] == Evidence.NONE


def test_errors_without_roles(tmp_path, conn, cat):
    make_tree(tmp_path / "nas", {"a": "x"})
    cat(tmp_path / "nas", "nas", reference=True)
    with pytest.raises(DB.CatalogError, match="no offsite"):
        offsite_report(conn)
    DB.set_offsite(conn, "nas", True)
    DB.set_reference(conn, "nas", False)
    with pytest.raises(DB.CatalogError, match="no source"):
        offsite_report(conn)


def test_json_shape(world, conn):
    data = json.loads(render_json(offsite_report(conn), include_files=True))
    assert sorted(data) == [
        "all_proven",
        "answers",
        "archive",
        "blockers",
        "files",
        "notes",
        "required_evidence",
        "sources",
        "storage_classes",
        "targets",
        "warnings",
    ]
    assert sorted(data["answers"]) == ["missing", "proven", "unproven"]
    assert data["sources"] == ["nas"] and sorted(data["targets"]) == ["cold", "example-bucket"]
    assert data["targets"]["example-bucket"]["kind"] == "listing"
    row = next(f for f in data["files"] if f["path"] == "b.mov")
    assert row["answer"] == "unproven" and row["evidence"] == "name_size"
    assert row["match"] == {
        "target": "example-bucket",
        "path": "photos/b.mov",
        "storage_class": "STANDARD",
    }
    total = sum(data["answers"][k]["files"] for k in data["answers"])
    assert total == 5


def run(argv, dbpath, capsys, monkeypatch=None):
    with pytest.raises(SystemExit) as e:
        main(["--db", str(dbpath), *argv])
    out = capsys.readouterr()
    return e.value.code, out.out


def test_cli_report_list_and_exit_codes(world, conn, dbpath, capsys):
    prove(conn, "nas", "d.mov", "example-bucket", "photos/d-renamed.bin")
    code, out = run(["offsite", "--list", "missing"], dbpath, capsys)
    assert code == 1 and out.splitlines() == ["c.mov"]
    _code, out = run(["offsite", "--list", "proven"], dbpath, capsys)
    assert out.splitlines() == ["a.mov", "d.mov"]
    _code, out = run(["offsite", "--list", "unproven", "-0"], dbpath, capsys)
    assert out.split("\0")[:-1] == ["b.mov", "e.mov"]
    code, out = run(["offsite", "--format", "json"], dbpath, capsys)
    assert code == 1 and json.loads(out)["all_proven"] is False
    _code, out = run(["offsite"], dbpath, capsys)
    assert "NOT all proven offsite" in out


def test_cli_list_escapes_control_characters(tmp_path, conn, dbpath, cat, capsys):
    make_tree(tmp_path / "nas", {"bad\x1b[31mname.mov": blob("a")})
    cat(tmp_path / "nas", "nas", reference=True)
    add_listing(conn, "example-bucket", {})
    _code, out = run(["offsite", "--list", "missing"], dbpath, capsys)
    assert "\x1b" not in out and "\\x1b" in out


def test_mark_offsite_and_drives_role(world, conn, dbpath, capsys):
    run(["mark", "nas", "--offsite"], dbpath, capsys)
    row = DB.get_drive(conn, "nas")
    assert row["is_offsite"] == 1 and row["is_reference"] == 1  # reference untouched
    _code, out = run(["drives"], dbpath, capsys)
    assert "reference+offsite" in out
    run(["mark", "nas", "--no-offsite"], dbpath, capsys)
    assert DB.get_drive(conn, "nas")["is_offsite"] == 0
    run(["mark", "cold"], dbpath, capsys)  # plain mark still means reference
    assert DB.get_drive(conn, "cold")["is_reference"] == 1
    run(["mark", "cold", "--no-reference"], dbpath, capsys)
    assert DB.get_drive(conn, "cold")["is_reference"] == 0
    assert DB.get_drive(conn, "cold")["is_offsite"] == 1


def test_catalog_offsite_flag(tmp_path, conn, dbpath, capsys):
    make_tree(tmp_path / "vault", {"a": "x"})
    run(["catalog", str(tmp_path / "vault"), "--name", "vault", "--offsite"], dbpath, capsys)
    assert DB.get_drive(conn, "vault")["is_offsite"] == 1


# --- reconcile and plan: etag only at its own bar --------------------------------------------


@pytest.fixture
def etag_world(tmp_path, conn, cat):
    make_tree(tmp_path / "usb", {"x.mov": blob("x"), "y.mov": blob("y")})
    cat(tmp_path / "usb", "usb")
    cat.hash_all()
    add_listing(
        conn,
        "example-bucket",
        {"k/x-renamed.bin": (40_000, "STANDARD", "e1")},
        offsite=False,
        reference=True,
    )
    prove(conn, "usb", "x.mov", "example-bucket", "k/x-renamed.bin")
    return tmp_path


def test_reconcile_default_ignores_etag_proofs(etag_world, conn):
    res = reconcile(conn, "usb", ["example-bucket"])
    ev = {i.rec.rel: i.evidence for i in res.items}
    assert ev["x.mov"] == Evidence.NONE and not res.fully_covered
    assert any("--min-evidence etag" in w for w in res.warnings)
    assert res.etag_unused == 1


def test_reconcile_min_evidence_etag_counts_proofs(etag_world, conn):
    res = reconcile(conn, "usb", ["example-bucket"], min_evidence=Evidence.ETAG)
    ev = {i.rec.rel: i.evidence for i in res.items}
    assert ev["x.mov"] == Evidence.ETAG and ev["y.mov"] == Evidence.NONE
    assert [i.rec.rel for i in res.bucket("not-covered")] == ["y.mov"]
    assert json.loads(reconcile_json(res))["counts"]["etag"]["files"] == 1


def test_reconcile_etag_proof_stale_after_local_change(etag_world, conn):
    conn.execute("UPDATE files SET mtime_ns = mtime_ns + 5 WHERE rel_path = 'x.mov'")
    conn.commit()
    res = reconcile(conn, "usb", ["example-bucket"], min_evidence=Evidence.ETAG)
    assert all(i.evidence == Evidence.NONE for i in res.items)


def test_plan_with_etag_bar_plans_only_the_rest(etag_world, conn, tmp_path):
    dest = str(tmp_path / "dest")
    plan = build_plan(conn, ["usb"], ["example-bucket"], dest)
    assert sorted(o.rel for o in plan.ops) == ["x.mov", "y.mov"]
    plan = build_plan(conn, ["usb"], ["example-bucket"], dest, min_evidence=Evidence.ETAG)
    assert [o.rel for o in plan.ops] == ["y.mov"]


def test_cli_reconcile_and_plan_accept_etag(etag_world, conn, dbpath, capsys, tmp_path):
    code, out = run(
        ["reconcile", "usb", "--against", "example-bucket", "--min-evidence", "etag"],
        dbpath,
        capsys,
    )
    assert code == 1 and "etag" in out
    code, out = run(
        [
            "plan",
            "usb",
            "--against",
            "example-bucket",
            "--dest",
            str(tmp_path / "d"),
            "--min-evidence",
            "etag",
        ],
        dbpath,
        capsys,
    )
    assert "y.mov" in out and "x.mov" not in out.replace("x-renamed", "")


def test_end_to_end_with_imported_listing(tmp_path, monkeypatch, capsys):
    """catalog --reference, import-listing --offsite (the real importer), then the report."""
    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    monkeypatch.chdir(tmp_path)
    make_tree(tmp_path / "nas", {"photos/a.jpg": blob("a", 1000), "photos/b.jpg": blob("b", 2000)})
    listing = tmp_path / "l.json"
    listing.write_text(
        json.dumps(
            {
                "Contents": [
                    {
                        "Key": "2019/a.jpg",
                        "Size": 1000,
                        "ETag": '"abc"',
                        "StorageClass": "GLACIER",
                        "LastModified": "2019-03-04T12:00:00.000Z",
                    }
                ]
            }
        )
    )

    def cli(*argv):
        with pytest.raises(SystemExit) as e:
            main(list(argv))
        return e.value.code, capsys.readouterr().out

    assert cli("catalog", str(tmp_path / "nas"), "--name", "nas", "--reference")[0] == 0
    code, _ = cli(
        "import-listing", str(listing), "--name", "bkt", "--location", "s3://example-bucket",
        "--offsite",
    )  # fmt: skip
    assert code == 0
    code, out = cli("offsite", "--format", "json")
    data = json.loads(out)
    assert code == 1 and data["answers"]["unproven"]["files"] == 1  # a.jpg: name+size only
    assert data["answers"]["missing"]["files"] == 1  # b.jpg
    assert data["archive"]["files"] == 0  # unproven, so not counted as offsite
    assert data["archive"]["unproven_files"] == 1  # but its only listed copy is in GLACIER
    assert data["targets"]["bkt"]["kind"] == "listing"


def test_end_to_end_catalog_import_prove_offsite(tmp_path, monkeypatch, capsys):
    """The real CLI path: catalog, import-listing --offsite, prove (writes the proofs), offsite."""
    import hashlib

    monkeypatch.setenv("DRIVEAUDIT_DB", str(tmp_path / "state" / "catalog.db"))
    monkeypatch.chdir(tmp_path)
    mib = 1024 * 1024
    single = blob("single", 30_000)
    glacier = blob("glacier", 31_000)
    multi = blob("multi", 11 * mib)
    part = 5 * mib
    multi_etag = (
        hashlib.md5(
            b"".join(hashlib.md5(multi[i : i + part]).digest() for i in range(0, len(multi), part))
        ).hexdigest()
        + "-3"
    )
    make_tree(
        tmp_path / "nas",
        {
            "docs/single.bin": single,
            "video/multi.bin": multi,
            "docs/glacier.bin": glacier,
            "docs/namesize.bin": blob("namesize", 32_000),
            "docs/missing.bin": blob("missing", 33_000),
            "docs/onverified.bin": blob("onverified", 34_000),
        },
    )
    make_tree(tmp_path / "cold", {"copy/onverified.bin": blob("onverified", 34_000)})

    def obj(key, size, etag, sc="STANDARD"):
        return {
            "Key": "backup/" + key,
            "Size": size,
            "ETag": f'"{etag}"',
            "StorageClass": sc,
            "LastModified": "2024-03-04T12:00:00.000Z",
        }

    listing = tmp_path / "l.json"
    listing.write_text(
        json.dumps(
            {
                "Contents": [
                    obj("docs/single.bin", len(single), hashlib.md5(single).hexdigest()),
                    obj("video/multi.bin", len(multi), multi_etag),
                    obj(
                        "docs/glacier.bin",
                        len(glacier),
                        hashlib.md5(glacier).hexdigest(),
                        "GLACIER",
                    ),
                    obj("elsewhere/namesize.bin", 32_000, "not-an-md5-etag"),
                ]
            }
        )
    )

    def cli(*argv):
        with pytest.raises(SystemExit) as e:
            main(list(argv))
        return e.value.code, capsys.readouterr().out

    assert cli("catalog", str(tmp_path / "nas"), "--name", "nas", "--reference")[0] == 0
    assert cli("catalog", str(tmp_path / "cold"), "--name", "cold", "--offsite")[0] == 0
    assert cli("hash")[0] == 0  # full hashes on both, so the cold copy is a verified match
    code, _ = cli(
        "import-listing", str(listing), "--name", "bkt", "--location",
        "s3://example-bucket/backup", "--offsite",
    )  # fmt: skip
    assert code == 0
    code, out = cli("prove", "nas", "--against", "bkt", "--part-size", str(part))
    assert code == 0 and "match" in out

    code, text = cli("offsite")
    assert code == 1
    assert "PROVEN OFFSITE            4 files" in text and "etag " in text and "verified " in text
    assert "(needs restore)" in text and "NOT all proven offsite" in text

    code, out = cli("offsite", "--format", "json", "--include-files")
    data = json.loads(out)
    rows = {f["path"]: f for f in data["files"]}
    assert {p: r["answer"] for p, r in rows.items()} == {
        "docs/single.bin": "proven",
        "video/multi.bin": "proven",
        "docs/glacier.bin": "proven",
        "docs/onverified.bin": "proven",
        "docs/namesize.bin": "unproven",
        "docs/missing.bin": "missing",
    }
    assert rows["docs/single.bin"]["evidence"] == rows["video/multi.bin"]["evidence"] == "etag"
    assert rows["docs/glacier.bin"]["evidence"] == "etag" and rows["docs/glacier.bin"]["archive"]
    assert rows["docs/onverified.bin"]["evidence"] == "verified"
    assert rows["docs/namesize.bin"]["evidence"] == "name_size"
    assert data["answers"]["proven"]["by_evidence"]["etag"]["files"] == 3
    assert data["archive"]["files"] == 1
    _code, out = cli("offsite", "--list", "unproven")
    assert out.splitlines() == ["docs/namesize.bin"]


def test_source_with_no_files_is_a_blocker_not_a_success(tmp_path, conn, cat):
    (tmp_path / "nas").mkdir()
    cat(tmp_path / "nas", "nas", reference=True)
    add_listing(conn, "example-bucket", {"a.bin": (5, "STANDARD", "q")})
    res = offsite_report(conn)
    assert not res.items and not res.all_proven
    assert any("source 'nas' has no files" in b for b in res.blockers)
    assert json.loads(render_json(res))["all_proven"] is False


def test_archive_warning_counts_only_proven_and_unproven_is_separate(world, conn):
    # e.mov: name_size match in DEEP_ARCHIVE (unproven); d.mov: etag-proven in GLACIER
    conn.execute(
        "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag, storage_class)"
        " VALUES ('example-bucket', 'cold/d.mov', 40000, 1, 'g1', 'GLACIER')"
    )
    conn.commit()
    prove(conn, "nas", "d.mov", "example-bucket", "cold/d.mov")
    res = offsite_report(conn)
    it = by_rel(res)
    assert res.answer(it["e.mov"]) == "unproven" and it["e.mov"].archive
    assert res.answer(it["d.mov"]) == "proven" and it["d.mov"].archive
    counted = [w for w in res.warnings if "they count as offsite" in w]
    assert len(counted) == 1 and counted[0].startswith("1 files")
    assert any("not proven" in w and "do not count" in w for w in res.warnings)
    a = json.loads(render_json(res))["archive"]
    assert (a["files"], a["unproven_files"]) == (1, 1)


def test_source_that_is_also_a_target_gets_a_hint(world, conn):
    DB.set_offsite(conn, "nas", True)
    w = [x for x in offsite_report(conn).warnings if "both a source and an offsite target" in x]
    assert w and "mark nas --no-reference" in w[0]


def test_list_wins_over_format_json_like_reconcile(world, conn, dbpath, capsys):
    code, out = run(["offsite", "--list", "missing", "--format", "json"], dbpath, capsys)
    assert out.splitlines() == ["c.mov", "d.mov"] and code == 1
    conn.execute("UPDATE drives SET is_offsite = 1 WHERE drive_name = 'cold'")
    # reconcile has the same rule for the same combination
    code, out = run(
        ["reconcile", "cold", "--against", "nas", "--list", "only-here", "--format", "json"],
        dbpath,
        capsys,
    )
    assert not out.lstrip().startswith("{")


def test_reconcile_probable_bar_counts_etag_proofs_verified_ignores(etag_world, conn):
    res = reconcile(conn, "usb", ["example-bucket"], min_evidence=Evidence.PROBABLE)
    ev = {i.rec.rel: i.evidence for i in res.items}
    assert ev["x.mov"] == Evidence.ETAG and ev["y.mov"] == Evidence.NONE
    assert [i.rec.rel for i in res.bucket("not-covered")] == ["y.mov"]
    default = reconcile(conn, "usb", ["example-bucket"])
    assert all(i.evidence == Evidence.NONE for i in default.items)
    assert any("(or probable)" in w for w in default.warnings)
