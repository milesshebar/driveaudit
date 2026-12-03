"""ETag proofs: recompute S3 ETags from local files. Synthetic files and listings, no network."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from driveaudit import cli, hasher
from driveaudit import db as DB
from driveaudit import etag as E
from driveaudit.hasher import Stamp

from .conftest import blob, make_tree

MiB = 1 << 20
LISTING = "bkt"


def md5_hex(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def multipart_etag(data: bytes, part: int) -> str:
    digests = [hashlib.md5(data[i : i + part]).digest() for i in range(0, len(data), part)]
    return f"{md5_hex(b''.join(digests))}-{len(digests)}"


def add_listing(conn, objects, name=LISTING):
    """objects: key -> (size, etag|None, md5|None)."""
    conn.execute(
        "INSERT INTO drives (drive_name, mount_path, kind, listing_format, walk_complete) "
        "VALUES (?, 's3://example-bucket/prefix', 'listing', 's3api', 1)",
        (name,),
    )
    for key, (size, etag, md5) in objects.items():
        conn.execute(
            "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag, md5) "
            "VALUES (?, ?, ?, 1, ?, ?)",
            (name, key, size, etag, md5),
        )
    conn.commit()


@pytest.fixture
def local(tmp_path, cat):
    def _make(spec):
        root = make_tree(tmp_path / "disk", spec)
        cat(root, "disk")
        return root

    return _make


def run(conn, root, **kw):
    return E.prove_drive(conn, "disk", str(root), LISTING, log=lambda *_: None, **kw)


def proofs(conn):
    return {
        (r["local_rel"], r["listing_rel"]): (r["result"], r["part_size"], r["etag"])
        for r in conn.execute("SELECT * FROM etag_proofs")
    }


def test_single_part_match_stores_sha256_and_proof(conn, local):
    data = blob("a", 40_000)
    root = local({"photos/a.jpg": data})
    add_listing(conn, {"photos/a.jpg": (len(data), md5_hex(data), None)})
    res = run(conn, root)
    assert res.counts == {"match": 1, "unknown": 0, "different": 0}
    assert proofs(conn)[("photos/a.jpg", "photos/a.jpg")] == ("match", None, md5_hex(data))
    row = conn.execute("SELECT * FROM files WHERE drive_name = 'disk'").fetchone()
    assert row["full_hash"] == hashlib.sha256(data).hexdigest()
    ph = hashlib.sha256(data[:8192] + data[-8192:]).hexdigest()
    assert row["partial_hash"] == ph


def test_partial_hash_matches_hasher_definition(tmp_path):
    for n in (1, 8192, 8193, 12_000, 16_384, 16_385, 50_000):
        p = tmp_path / f"f{n}"
        p.write_bytes(blob(str(n), n))
        st = p.stat()
        d = E.digest_file(
            str(p), Stamp(st.st_size, st.st_mtime_ns), None, want_md5=False, part_sizes=[]
        )
        assert d.partial == hasher.partial_hash(str(p)), n
        assert d.sha256 == hasher.full_hash(str(p)), n


def test_single_part_different_is_loud(conn, local, capsys):
    data = blob("a", 40_000)
    root = local({"a.bin": data})
    add_listing(conn, {"a.bin": (len(data), md5_hex(b"other"), None)})
    res = run(conn, root)
    assert res.counts["different"] == 1
    assert proofs(conn)[("a.bin", "a.bin")][0] == "different"
    assert DB.etag_proofs(conn, [LISTING]) == {}


@pytest.mark.parametrize("part_mib", [5, 8, 16])
def test_multipart_infers_part_size(conn, local, part_mib):
    data = blob("m", 17 * MiB + 123)
    root = local({"big.bin": data})
    add_listing(conn, {"big.bin": (len(data), multipart_etag(data, part_mib * MiB), None)})
    res = run(conn, root)
    assert res.counts["match"] == 1
    assert proofs(conn)[("big.bin", "big.bin")][1] == part_mib * MiB
    assert DB.etag_proofs(conn, [LISTING]) == {("disk", "big.bin"): (LISTING, "big.bin")}


def test_multipart_wrong_guess_stays_unknown(conn, local):
    data = blob("m", 17 * MiB)
    root = local({"big.bin": data})
    # uploaded with a 6 MiB part size: 3 parts, but 6 MiB is not a candidate
    add_listing(conn, {"big.bin": (len(data), multipart_etag(data, 6 * MiB), None)})
    res = run(conn, root)
    assert res.counts == {"match": 0, "unknown": 1, "different": 0}
    assert proofs(conn)[("big.bin", "big.bin")][0] == "unknown"


def test_part_size_override_finds_unusual_layout(conn, local):
    data = blob("m", 17 * MiB)
    root = local({"big.bin": data})
    add_listing(conn, {"big.bin": (len(data), multipart_etag(data, 6 * MiB), None)})
    res = run(conn, root, part_size=6 * MiB)
    assert res.counts["match"] == 1
    assert proofs(conn)[("big.bin", "big.bin")][1] == 6 * MiB


def test_multipart_content_mismatch_is_unknown_never_different(conn, local):
    data = blob("m", 17 * MiB)
    root = local({"big.bin": data})
    other = blob("n", 17 * MiB)
    add_listing(conn, {"big.bin": (len(data), multipart_etag(other, 8 * MiB), None)})
    assert run(conn, root).counts == {"match": 0, "unknown": 1, "different": 0}


def test_injected_small_part_sizes(conn, local):
    data = blob("s", 5000)
    root = local({"s.bin": data})
    add_listing(conn, {"s.bin": (5000, multipart_etag(data, 1500), None)})
    assert run(conn, root, candidates=[1000, 1500]).counts["match"] == 1


def test_candidate_part_sizes_inference():
    assert E.candidate_part_sizes(17 * MiB, 3) == [8 * MiB]
    assert E.candidate_part_sizes(17 * MiB, 4) == [5 * MiB]
    assert E.candidate_part_sizes(17 * MiB, 2) == [15 * MiB, 16 * MiB]
    assert E.candidate_part_sizes(17 * MiB, 20_000) == []
    assert E.candidate_part_sizes(17 * MiB, 3, override=6 * MiB) == [6 * MiB]
    assert E.candidate_part_sizes(17 * MiB, 3, override=4 * MiB) == []
    assert len(E.candidate_part_sizes(3 * MiB, 1)) == 1


def test_non_md5_etag_is_unknown_and_file_not_read(conn, local, monkeypatch):
    data = blob("k", 30_000)
    root = local({"k.bin": data})
    add_listing(conn, {"k.bin": (len(data), "not-an-md5-looking-etag", None)})
    monkeypatch.setattr(E, "stream_file", lambda *a, **k: pytest.fail("file was read"))
    res = run(conn, root)
    assert res.counts["unknown"] == 1 and res.bytes_read == 0
    assert conn.execute("SELECT full_hash FROM files WHERE drive_name='disk'").fetchone()[0] is None


def test_file_without_same_size_object_is_never_read(conn, local, monkeypatch):
    root = local({"a.bin": blob("a", 30_000), "b.bin": blob("b", 31_000)})
    add_listing(conn, {"a.bin": (30_000, md5_hex(blob("a", 30_000)), None)})
    reads = []
    real = E.stream_file
    monkeypatch.setattr(E, "stream_file", lambda p, *a, **k: (reads.append(p), real(p, *a, **k))[1])
    res = run(conn, root)
    assert res.no_object == 1 and len(reads) == 1 and reads[0].endswith("a.bin")


def test_pairs_by_name_and_size_when_key_differs(conn, local):
    data = blob("a", 40_000)
    root = local({"old/dir/a.jpg": data})
    add_listing(conn, {"2019/a.jpg": (len(data), md5_hex(data), None)})
    assert run(conn, root).counts["match"] == 1
    assert ("old/dir/a.jpg", "2019/a.jpg") in proofs(conn)


def test_changed_file_stores_no_proof_and_no_hash(conn, local):
    data = blob("a", 40_000)
    root = local({"a.bin": data})
    add_listing(conn, {"a.bin": (len(data), md5_hex(data), None)})
    os.utime(root / "a.bin", (1_700_000_500, 1_700_000_500))
    res = run(conn, root)
    assert res.changed == 1 and sum(res.counts.values()) == 0
    assert proofs(conn) == {}
    assert conn.execute("SELECT full_hash FROM files WHERE drive_name='disk'").fetchone()[0] is None


def test_single_read_feeds_every_candidate_and_sha256(conn, local, monkeypatch):
    data = blob("m", 17 * MiB)
    root = local({"big.bin": data})
    add_listing(conn, {"big.bin": (len(data), multipart_etag(data, 8 * MiB), None)})
    opens = []
    real = os.pread
    monkeypatch.setattr(os, "pread", lambda fd, n, off: (opens.append(off), real(fd, n, off))[1])
    res = run(conn, root)
    assert res.counts["match"] == 1
    assert opens == sorted(set(opens))  # one forward pass, no re-reads
    assert res.bytes_read == len(data)
    sha = conn.execute("SELECT full_hash FROM files WHERE drive_name='disk'").fetchone()[0]
    assert sha == hashlib.sha256(data).hexdigest()


def test_db_helper_drops_proof_after_local_mtime_changes(conn, local):
    data = blob("a", 40_000)
    root = local({"a.bin": data})
    add_listing(conn, {"a.bin": (len(data), md5_hex(data), None)})
    run(conn, root)
    assert DB.etag_proofs(conn, [LISTING]) == {("disk", "a.bin"): (LISTING, "a.bin")}
    conn.execute("UPDATE files SET mtime_ns = mtime_ns + 1 WHERE drive_name = 'disk'")
    conn.commit()
    assert DB.etag_proofs(conn, [LISTING]) == {}


def test_proofs_upsert_and_valid_match_not_reread(conn, local, monkeypatch):
    data = blob("a", 40_000)
    root = local({"a.bin": data})
    add_listing(conn, {"a.bin": (len(data), md5_hex(data), None)})
    run(conn, root)
    monkeypatch.setattr(E, "stream_file", lambda *a, **k: pytest.fail("re-read"))
    res = run(conn, root)
    assert res.cached == 1 and res.bytes_read == 0
    assert conn.execute("SELECT COUNT(*) FROM etag_proofs").fetchone()[0] == 1


def test_rclone_md5_match_is_an_etag_proof(conn, local):
    data = blob("r", 40_000)
    root = local({"r.bin": data})
    add_listing(conn, {"r.bin": (len(data), None, md5_hex(data))})
    assert run(conn, root).counts["match"] == 1
    assert proofs(conn)[("r.bin", "r.bin")] == ("match", None, md5_hex(data))
    assert DB.etag_proofs(conn, [LISTING]) == {("disk", "r.bin"): (LISTING, "r.bin")}


def test_rclone_md5_mismatch_is_unknown(conn, local):
    data = blob("r", 40_000)
    root = local({"r.bin": data})
    add_listing(conn, {"r.bin": (len(data), None, md5_hex(b"zzz"))})
    assert run(conn, root).counts == {"match": 0, "unknown": 1, "different": 0}


def test_rejects_wrong_kinds(conn, local):
    root = local({"a.bin": blob("a", 20_000)})
    add_listing(conn, {})
    with pytest.raises(DB.CatalogError, match="not an imported"):
        E.prove_drive(conn, "disk", str(root), "disk", log=lambda *_: None)
    with pytest.raises(DB.CatalogError, match="bucket listing"):
        E.prove_drive(conn, LISTING, str(root), LISTING, log=lambda *_: None)


def test_cli_exit_codes_and_json(conn, local, dbpath, capsys):
    data = blob("a", 40_000)
    root = local({"a.bin": data, "b.bin": blob("b", 41_000)})
    add_listing(
        conn,
        {"a.bin": (len(data), md5_hex(data), None), "b.bin": (41_000, md5_hex(b"x"), None)},
    )
    conn.commit()
    args = ["--db", str(dbpath), "prove", "disk", "--against", LISTING, "--mount", str(root)]
    with pytest.raises(SystemExit) as ex:
        cli.main([*args, "--format", "json"])
    assert ex.value.code == 1
    out = capsys.readouterr()
    j = json.loads(out.out)
    assert (j["match"], j["different"], j["unknown"]) == (1, 1, 0)
    assert "DIFFERENT" in out.err
    with pytest.raises(SystemExit):
        cli.main([*args, "--list", "different"])
    assert capsys.readouterr().out.strip() == "b.bin\tb.bin"
