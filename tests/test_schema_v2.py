"""Schema v2: listing kind columns, the v1 -> v2 migration, and the etag_proofs read helper."""

from __future__ import annotations

import sqlite3
import time

import pytest

from driveaudit import db as DB
from driveaudit.matching import Evidence


def _make_v1_catalog(path):
    """A catalog exactly as 1.0.0 wrote it: v1 tables only, user_version 1, some rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    c.executescript(DB.SCHEMA)
    c.execute("PRAGMA user_version = 1")
    c.execute("INSERT INTO drives (drive_name, mount_path, is_reference) VALUES ('a', '/x/a', 1)")
    c.execute(
        "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns) VALUES ('a', 'f.txt', 5, 7)"
    )
    c.commit()
    c.close()


def test_v1_catalog_migrates_and_rows_read_as_drives(dbpath):
    _make_v1_catalog(dbpath)
    with DB.connect(dbpath) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == DB.SCHEMA_VERSION == 2
        d = DB.get_drive(c, "a")
        assert d["kind"] == "drive" and not DB.is_listing(d)
        assert d["is_reference"] == 1 and d["is_offsite"] == 0
        assert d["listing_time"] is None and d["listing_format"] is None
        f = c.execute("SELECT * FROM files").fetchone()
        assert (f["rel_path"], f["file_size"], f["mtime_ns"]) == ("f.txt", 5, 7)
        assert f["etag"] is None and f["storage_class"] is None and f["md5"] is None
        c.execute("SELECT 1 FROM etag_proofs").fetchall()
    with DB.connect(dbpath) as c:  # a second open is a no-op
        assert DB.get_drive(c, "a")["kind"] == "drive"


def test_fresh_catalog_is_v2(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert DB.is_listing(None) is False


def test_newer_schema_is_still_refused(dbpath):
    with DB.connect(dbpath):
        pass
    c = sqlite3.connect(str(dbpath))
    c.execute(f"PRAGMA user_version = {DB.SCHEMA_VERSION + 1}")
    c.commit()
    c.close()
    with pytest.raises(DB.CatalogError, match="newer driveaudit"), DB.connect(dbpath):
        pass


def test_etag_evidence_ranks_between_probable_and_verified():
    assert Evidence.PROBABLE < Evidence.ETAG < Evidence.VERIFIED
    assert Evidence.ETAG.label == "etag"


def _seed(conn):
    conn.execute("INSERT INTO drives (drive_name, mount_path) VALUES ('loc', '/x/loc')")
    conn.execute(
        "INSERT INTO drives (drive_name, mount_path, kind) VALUES ('bkt', 's3://example-bucket', 'listing')"
    )
    conn.execute(
        "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns) VALUES ('loc', 'a.jpg', 10, 99)"
    )
    conn.execute(
        "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag)"
        " VALUES ('bkt', 'photos/a.jpg', 10, 1, 'abc')"
    )
    conn.commit()


def _proof(conn, *, result="match", size=10, mtime=99, etag="abc", lrel="photos/a.jpg"):
    conn.execute("DELETE FROM etag_proofs")
    conn.execute(
        "INSERT INTO etag_proofs VALUES ('loc', 'a.jpg', ?, ?, 'bkt', ?, ?, ?, NULL, ?)",
        (size, mtime, lrel, etag, result, time.time()),
    )
    conn.commit()


def test_etag_proofs_returns_valid_match(conn):
    _seed(conn)
    _proof(conn)
    assert DB.etag_proofs(conn, ["bkt"]) == {("loc", "a.jpg"): ("bkt", "photos/a.jpg")}
    assert DB.etag_proofs(conn, []) == {}
    assert DB.etag_proofs(conn, ["other"]) == {}


@pytest.mark.parametrize(
    "kw",
    [
        {"size": 11},  # local size changed since the proof
        {"mtime": 100},  # local mtime changed
        {"etag": "zzz"},  # listing ETag changed
        {"lrel": "photos/gone.jpg"},  # listing row missing
        {"result": "unknown"},
        {"result": "different"},
    ],
)
def test_etag_proofs_ignores_stale_and_non_match(conn, kw):
    _seed(conn)
    _proof(conn, **kw)
    assert DB.etag_proofs(conn, ["bkt"]) == {}


def test_etag_proofs_ignores_when_local_size_changed_in_catalog(conn):
    _seed(conn)
    _proof(conn)
    conn.execute("UPDATE files SET file_size = 12 WHERE drive_name = 'loc'")
    conn.commit()
    assert DB.etag_proofs(conn, ["bkt"]) == {}


def test_forget_drive_cleans_proofs_for_either_side(conn):
    _seed(conn)
    _proof(conn)
    DB.forget_drive(conn, "bkt")
    assert conn.execute("SELECT COUNT(*) FROM etag_proofs").fetchone()[0] == 0
    conn.execute(
        "INSERT INTO drives (drive_name, mount_path, kind) VALUES ('bkt', 's3://example-bucket', 'listing')"
    )
    conn.execute(
        "INSERT INTO files (drive_name, rel_path, file_size, mtime_ns, etag)"
        " VALUES ('bkt', 'photos/a.jpg', 10, 1, 'abc')"
    )
    _proof(conn)
    DB.forget_drive(conn, "loc")
    assert conn.execute("SELECT COUNT(*) FROM etag_proofs").fetchone()[0] == 0


def test_etag_proofs_accepts_listing_md5_when_listing_has_no_etag(conn):
    _seed(conn)
    conn.execute("UPDATE files SET etag = NULL, md5 = 'abc' WHERE drive_name = 'bkt'")
    _proof(conn)
    assert DB.etag_proofs(conn, ["bkt"]) == {("loc", "a.jpg"): ("bkt", "photos/a.jpg")}
    conn.execute("UPDATE files SET md5 = 'changed' WHERE drive_name = 'bkt'")
    conn.commit()
    assert DB.etag_proofs(conn, ["bkt"]) == {}
    # an etag, when listed, wins over md5
    conn.execute("UPDATE files SET etag = 'abc', md5 = 'other' WHERE drive_name = 'bkt'")
    conn.commit()
    assert DB.etag_proofs(conn, ["bkt"]) == {("loc", "a.jpg"): ("bkt", "photos/a.jpg")}
