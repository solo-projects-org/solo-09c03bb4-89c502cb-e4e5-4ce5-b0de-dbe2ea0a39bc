"""Tests for original-document provenance and byte-level CSV verification."""

import io
import os

import pytest

from nightbus import provenance, service
from nightbus.db import connect, init_db
from nightbus.parsing import parse_stop_times
from nightbus.provenance import SourceFile, verify_upload

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples")


def sample_bytes(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as handle:
        return handle.read()


def upload(client, path: str, routes, label: str):
    full = path if os.path.isabs(path) else os.path.join(SAMPLES, path)
    with open(full, "rb") as handle:
        return client.post(
            "/upload",
            data={"routes": routes, "label": label, "file": (handle, os.path.basename(full))},
            content_type="multipart/form-data",
        )


def publish(client, batch_id):
    return client.post(f"/batches/{batch_id}/publish", follow_redirects=True)


# ---------------------------------------------------------------------------
# evidence capture
#


def test_initial_import_stores_file_evidence_and_line_numbers(imported, conn):
    files = conn.execute("SELECT role, filename, byte_size FROM source_files ORDER BY id").fetchall()
    assert [(r["role"], r["filename"]) for r in files] == [
        ("stop_times", "stop_times.csv"),
        ("connections", "connections.csv"),
    ]
    row = conn.execute(
        "SELECT s.source_line_no, sf.filename FROM stop_times s "
        "JOIN routes r ON r.id=s.route_id JOIN source_files sf ON sf.id=s.source_file_id "
        "WHERE r.code='A' AND s.stop='中央站' AND s.trip='A1'"
    ).fetchone()
    # header is line 1, first data row is line 2
    assert row["source_line_no"] == 2 and row["filename"] == "stop_times.csv"


def test_each_published_row_carries_provenance(imported, conn):
    total = conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"]
    evidenced = conn.execute(
        "SELECT COUNT(*) AS n FROM stop_times WHERE source_file_id IS NOT NULL AND source_line_no > 0"
    ).fetchone()["n"]
    assert evidenced == total


def test_same_named_files_in_one_batch_distinguished(imported, conn):
    a = sample_bytes("stop_times_v2_a.csv")
    e = sample_bytes("stop_times_v2_b.csv")
    rows_a, names_a = parse_stop_times(a, "timetable.csv")
    rows_e, names_e = parse_stop_times(e, "timetable.csv")
    batch_id = service.create_upload_batch(
        conn,
        "same names",
        ["A", "E"],
        list(rows_a) + list(rows_e),
        {**names_a, **names_e},
        stop_sources=[SourceFile("timetable.csv", a), SourceFile("timetable.csv", e)],
    )
    files = conn.execute(
        "SELECT id, file_ordinal, sha256 FROM source_files WHERE batch_id=? ORDER BY file_ordinal",
        (batch_id,),
    ).fetchall()
    assert len(files) == 2
    assert [r["file_ordinal"] for r in files] == [1, 2]
    assert files[0]["sha256"] != files[1]["sha256"]
    # each row points at the file it actually came from
    e_row = conn.execute(
        "SELECT br.source_file_id FROM batch_rows br JOIN routes r ON r.id=br.route_id "
        "WHERE br.batch_id=? AND r.code='E' LIMIT 1",
        (batch_id,),
    ).fetchone()
    a_row = conn.execute(
        "SELECT br.source_file_id FROM batch_rows br JOIN routes r ON r.id=br.route_id "
        "WHERE br.batch_id=? AND r.code='A' LIMIT 1",
        (batch_id,),
    ).fetchone()
    assert e_row["source_file_id"] == files[1]["id"]
    assert a_row["source_file_id"] == files[0]["id"]


# ---------------------------------------------------------------------------
# two sides, different batches; untouched routes keep their source
#


def test_two_sides_point_at_different_batches_after_swaps(imported, conn, client):
    # agreement 1: A1 (arrival) -> B (departure)
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch_a = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()["id"]
    publish(client, batch_a)
    upload(client, "stop_times_v2_b_interact.csv", ["B"], "B v2")
    batch_b = conn.execute("SELECT id FROM batches WHERE label='B v2'").fetchone()["id"]
    publish(client, batch_b)

    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    arrival = provenance.arrival_provenance(conn, agreement)
    assert arrival["source"]["batch"]["id"] == batch_a
    assert arrival["source"]["filename"] == "stop_times_v2_a.csv"

    option = conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=1 ORDER BY conn_departure LIMIT 1"
    ).fetchone()
    dep = provenance.option_provenance(conn, option)
    assert dep["source"]["batch"]["id"] == batch_b
    assert dep["source"]["filename"] == "stop_times_v2_b_interact.csv"


def test_untouched_route_keeps_original_batch(imported, conn, client):
    # agreement 5 is C1 -> D at 南苑; swapping A must not move C's source
    before = provenance.arrival_provenance(
        conn, conn.execute("SELECT * FROM connections WHERE id=5").fetchone()
    )
    assert before["source"]["batch"]["id"] == 1
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch_a = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()["id"]
    publish(client, batch_a)
    after = provenance.arrival_provenance(
        conn, conn.execute("SELECT * FROM connections WHERE id=5").fetchone()
    )
    assert after["source"]["batch"]["id"] == 1
    assert after["source"]["source_file_id"] == before["source"]["source_file_id"]


# ---------------------------------------------------------------------------
# byte verification
#


def test_verify_arrival_side_exact_bytes(imported, conn):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    report = verify_upload(
        conn, 1, "arrival", None, src["source_file_id"],
        sample_bytes("stop_times.csv"), "stop_times.csv",
    )
    assert report["status"] == "matched"
    assert report["line_no"] == 2  # A1 at 中央站 is the first data row
    assert report["target"]["filename"] == "stop_times.csv"


def test_verify_departure_side_exact_bytes(imported, conn):
    option = conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=1 ORDER BY id LIMIT 1"
    ).fetchone()
    src = provenance.option_provenance(conn, option)["source"]
    report = verify_upload(
        conn, 1, "departure", option["id"], src["source_file_id"],
        sample_bytes("stop_times.csv"), "stop_times.csv",
    )
    assert report["status"] == "matched"
    assert report["line_no"] == src["line_no"]


def test_verify_modified_bytes_mismatch_with_reasons(imported, conn):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    tampered = sample_bytes("stop_times.csv").replace(b"23:58", b"23:59", 1)
    report = verify_upload(
        conn, 1, "arrival", None, src["source_file_id"], tampered, "stop_times.csv"
    )
    assert report["status"] == "mismatch"
    assert report["reasons"]
    assert report["record_diffs"] and "时刻不同" in report["record_diffs"][0]


def test_verify_whitespace_only_change_is_still_mismatch(imported, conn):
    # Same parsed records, different raw bytes (CRLF vs LF) must not pass.
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    original = sample_bytes("stop_times.csv")
    crlf = original.replace(b"\n", b"\r\n")
    report = verify_upload(
        conn, 1, "arrival", None, src["source_file_id"], crlf, "stop_times.csv"
    )
    assert report["status"] == "mismatch"
    assert any("字节" in r or "字节数" in r or "不同" in r for r in report["reasons"])
    assert report["record_diffs"] == []  # records parse identically


def test_verify_size_mismatch_reason(imported, conn):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    report = verify_upload(
        conn, 1, "arrival", None, src["source_file_id"],
        sample_bytes("stop_times.csv") + b"\n", "stop_times.csv",
    )
    assert report["status"] == "mismatch"
    assert any("字节数不同" in r for r in report["reasons"])


# ---------------------------------------------------------------------------
# staleness: only the affected side requires a refresh
#


def test_swap_of_selected_side_requires_refresh(imported, conn, client):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    old_file = provenance.arrival_provenance(conn, agreement)["source"]["source_file_id"]
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch_a = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()["id"]
    publish(client, batch_a)
    report = verify_upload(
        conn, 1, "arrival", None, old_file,
        sample_bytes("stop_times.csv"), "stop_times.csv",
    )
    assert report["status"] == "stale"
    assert "刷新" in report["reason"]


def test_unrelated_swap_does_not_require_refresh(imported, conn, client):
    # agreement 8 is E1 -> F; an A-only swap touches neither side.
    agreement = conn.execute("SELECT * FROM connections WHERE id=8").fetchone()
    arr_file = provenance.arrival_provenance(conn, agreement)["source"]["source_file_id"]
    option = conn.execute("SELECT * FROM connection_options WHERE connection_id=8").fetchone()
    dep_file = provenance.option_provenance(conn, option)["source"]["source_file_id"]

    upload(client, "stop_times_v2_a.csv", ["A"], "A unrelated")
    batch_a = conn.execute("SELECT id FROM batches WHERE label='A unrelated'").fetchone()["id"]
    publish(client, batch_a)

    original = sample_bytes("stop_times.csv")
    arr_report = verify_upload(conn, 8, "arrival", None, arr_file, original, "stop_times.csv")
    dep_report = verify_upload(conn, 8, "departure", option["id"], dep_file, original, "stop_times.csv")
    assert arr_report["status"] == "matched"
    assert dep_report["status"] == "matched"


def test_departure_option_that_disappears_requires_refresh(imported, conn, client):
    option = conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=1 ORDER BY id LIMIT 1"
    ).fetchone()
    src = provenance.option_provenance(conn, option)["source"]
    # publishing an A swap rewrites the option rows, so the old option id is gone
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch_a = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()["id"]
    publish(client, batch_a)
    report = verify_upload(
        conn, 1, "departure", option["id"], src["source_file_id"],
        sample_bytes("stop_times.csv"), "stop_times.csv",
    )
    assert report["status"] == "stale"
    assert "不可接" in report["reason"]


def test_departure_source_swapped_while_option_remains_requires_refresh(imported, conn, client):
    # The B1 option stays connectable after B's own swap, but its source file changes.
    old_option = conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=1 ORDER BY id LIMIT 1"
    ).fetchone()
    old_src = provenance.option_provenance(conn, old_option)["source"]
    upload(client, "stop_times_v2_b_interact.csv", ["B"], "B v2")
    batch_b = conn.execute("SELECT id FROM batches WHERE label='B v2'").fetchone()["id"]
    publish(client, batch_b)
    # a B1 option still exists for agreement 1 ...
    new_option = conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=1 AND conn_trip=? ORDER BY id LIMIT 1",
        (old_option["conn_trip"],),
    ).fetchone()
    assert new_option is not None
    new_src = provenance.option_provenance(conn, new_option)["source"]
    assert new_src["source_file_id"] != old_src["source_file_id"]
    # ... but submitting the page's old (file, option) pair must ask for a refresh
    report = verify_upload(
        conn, 1, "departure", old_option["id"], old_src["source_file_id"],
        sample_bytes("stop_times.csv"), "stop_times.csv",
    )
    assert report["status"] == "stale"
    assert "刷新" in report["reason"]


# ---------------------------------------------------------------------------
# web flow and legacy volumes
#


def test_verify_source_route_match_and_mismatch(imported, client, conn):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    data = {"side": "arrival", "source_file_id": str(src["source_file_id"]),
            "csv": (io.BytesIO(sample_bytes("stop_times.csv")), "stop_times.csv")}
    page = client.post(
        "/connections/1/verify-source", data=data, content_type="multipart/form-data"
    ).data.decode()
    assert "字节完全一致" in page
    assert "第 2 行" in page

    data["csv"] = (io.BytesIO(sample_bytes("stop_times.csv").replace(b"23:58", b"23:59", 1)), "stop_times.csv")
    page = client.post(
        "/connections/1/verify-source", data=data, content_type="multipart/form-data"
    ).data.decode()
    assert "文件不符" in page


def test_connection_detail_lists_both_side_sources(imported, client):
    page = client.get("/connections/1").data.decode()
    assert "到站侧" in page and "接驳发车侧可接班次" in page
    assert "stop_times.csv" in page and "第 2 行" in page
    assert "核验到站侧原件" in page


def test_batch_detail_lists_source_files(imported, client):
    page = client.get("/batches/1").data.decode()
    assert "原件凭证" in page and "stop_times.csv" in page and "connections.csv" in page


def test_legacy_volume_without_evidence_shows_fallback(tmp_path):
    # hand-craft a minimal previous-release database (no source_files, no cols)
    import sqlite3

    db_path = tmp_path / "legacy.sqlite3"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE service_days(id INTEGER PRIMARY KEY AUTOINCREMENT, service_date TEXT UNIQUE, created_at TEXT);
        CREATE TABLE routes(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE, name TEXT DEFAULT '');
        CREATE TABLE stop_times(id INTEGER PRIMARY KEY AUTOINCREMENT, route_id INTEGER, stop TEXT, trip TEXT, arrival INTEGER, departure INTEGER, UNIQUE(route_id, stop, trip));
        CREATE TABLE connections(id INTEGER PRIMARY KEY AUTOINCREMENT, stop TEXT, arr_route TEXT, arr_trip TEXT, conn_route TEXT, min_minutes INTEGER, max_minutes INTEGER, UNIQUE(stop, arr_route, arr_trip, conn_route));
        CREATE TABLE connection_options(id INTEGER PRIMARY KEY AUTOINCREMENT, connection_id INTEGER, stop TEXT, arr_route TEXT, arr_trip TEXT, conn_route TEXT, conn_trip TEXT, arr_arrival INTEGER, conn_arrival INTEGER, conn_departure INTEGER, wait_minutes INTEGER, updated_batch_id INTEGER, UNIQUE(connection_id, conn_trip));
        CREATE TABLE batches(id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, created_at TEXT, checked_at TEXT, status TEXT DEFAULT 'draft', kind TEXT DEFAULT 'upload', selected_routes TEXT DEFAULT '', coverage_routes TEXT DEFAULT '', checked_version INTEGER DEFAULT 0, publish_version INTEGER, note TEXT DEFAULT '');
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE batch_rows(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, route_id INTEGER, stop TEXT, trip TEXT, arrival INTEGER, departure INTEGER, UNIQUE(batch_id, route_id, stop, trip));
        CREATE TABLE batch_connections(id INTEGER PRIMARY KEY, batch_id INTEGER, connection_id INTEGER, stop TEXT, arr_route TEXT, arr_trip TEXT, conn_route TEXT, min_minutes INTEGER, max_minutes INTEGER, status TEXT DEFAULT 'ok', reason TEXT DEFAULT '', previous_options TEXT DEFAULT '');
        CREATE TABLE batch_options(id INTEGER PRIMARY KEY, batch_id INTEGER, connection_id INTEGER, stop TEXT, arr_route TEXT, arr_trip TEXT, conn_route TEXT, conn_trip TEXT, arr_arrival INTEGER, conn_arrival INTEGER, conn_departure INTEGER, wait_minutes INTEGER);
        CREATE TABLE audit_log(id INTEGER PRIMARY KEY, created_at TEXT, kind TEXT, detail TEXT DEFAULT '');
        INSERT INTO service_days(service_date) VALUES('2026-12-05');
        INSERT INTO routes(code, name) VALUES('A','A 线'),('B','B 线');
        INSERT INTO batches(id, label, status, kind, selected_routes, publish_version)
            VALUES(1, '初始导入 2026-12-05', 'published', 'initial', 'A,B', 1);
        INSERT INTO stop_times(route_id, stop, trip, arrival, departure) VALUES(1,'中央站','A1',1438,1440),(2,'中央站','B1',1444,1445);
        INSERT INTO connections(stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes) VALUES('中央站','A','A1','B',3,15);
        INSERT INTO connection_options(connection_id, stop, arr_route, arr_trip, conn_route, conn_trip, arr_arrival, conn_arrival, conn_departure, wait_minutes, updated_batch_id)
            VALUES(1,'中央站','A','A1','B','B1',1438,1444,1445,7,1);
        INSERT INTO meta(key,value) VALUES('publish_version','1');
        """
    )
    raw.commit()
    raw.close()

    init_db(str(db_path))  # migration must not destroy data
    conn = connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"] == 2
        agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
        arrival = provenance.arrival_provenance(conn, agreement)
        assert arrival["source"] is None
        assert arrival["fallback_batch"]["id"] == 1
        report = verify_upload(conn, 1, "arrival", None, None, b"x,y\n", "x.csv")
        assert report["status"] == "no_evidence"
        assert report["fallback_batch"]["id"] == 1
    finally:
        conn.close()


def test_route_code_matching_is_not_substring(imported, conn):
    # Route A must not be matched by a hypothetical code "AB"; whole codes only.
    batch = provenance.latest_published_batch_for_route(conn, "A")
    assert batch is not None and batch["id"] == 1
    assert provenance.latest_published_batch_for_route(conn, "AB") is None
    # the initial batch selected every route as a comma-joined list
    assert provenance.latest_published_batch_for_route(conn, "E")["id"] == 1


def test_audit_log_records_verification_outcomes(imported, conn):
    agreement = conn.execute("SELECT * FROM connections WHERE id=1").fetchone()
    src = provenance.arrival_provenance(conn, agreement)["source"]
    verify_upload(conn, 1, "arrival", None, src["source_file_id"],
                  sample_bytes("stop_times.csv"), "stop_times.csv")
    verify_upload(conn, 1, "arrival", None, src["source_file_id"],
                  b"route_code,stop\n", "bad.csv")
    kinds = {r["kind"] for r in conn.execute("SELECT DISTINCT kind FROM audit_log")}
    assert "source_verify_ok" in kinds and "source_verify_mismatch" in kinds
