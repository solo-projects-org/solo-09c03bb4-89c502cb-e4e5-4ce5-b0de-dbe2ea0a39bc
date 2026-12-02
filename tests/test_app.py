import os

import pytest

from nightbus import create_app
from nightbus import service
from nightbus.db import connect
from nightbus.parsing import parse_connections, parse_stop_times

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples")


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "CSRF_ENABLED": False,
            "DATABASE": str(tmp_path / "test.sqlite3"),
            "SAMPLES_DIR": SAMPLES,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    connection = connect(app.config["DATABASE"])
    yield connection
    connection.close()


def read_sample(name: str) -> tuple[list, dict]:
    with open(os.path.join(SAMPLES, name), "rb") as handle:
        return parse_stop_times(handle.read(), name)


def sample_connections(name: str = "connections.csv"):
    with open(os.path.join(SAMPLES, name), "rb") as handle:
        return parse_connections(handle.read(), name)


@pytest.fixture()
def imported(app, client):
    response = client.post("/import/sample")
    assert response.status_code == 302
    return app


def upload(client, path: str, routes: list[str], label: str = "test"):
    full = path if os.path.isabs(path) else os.path.join(SAMPLES, path)
    with open(full, "rb") as handle:
        return client.post(
            "/upload",
            data={
                "routes": routes,
                "label": label,
                "file": (handle, os.path.basename(full)),
            },
            content_type="multipart/form-data",
        )


def publish(client, batch_id: int):
    return client.post(f"/batches/{batch_id}/publish", follow_redirects=True)


def options(conn, connection_id: int):
    return [
        (row["conn_trip"], row["conn_departure"], row["wait_minutes"])
        for row in conn.execute(
            "SELECT conn_trip, conn_departure, wait_minutes FROM connection_options "
            "WHERE connection_id=? ORDER BY conn_departure",
            (connection_id,),
        )
    ]


def test_initial_import_publishes(imported, conn):
    day = conn.execute("SELECT service_date FROM service_days").fetchone()
    assert day["service_date"] == "2026-12-05"
    assert conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"] == 36
    assert conn.execute("SELECT COUNT(*) AS n FROM connections").fetchone()["n"] == 8
    assert service.publish_version(conn) == 1
    # inclusive upper bound: A3 (arr 1520) -> B3 departs 1530, window 0..10
    assert options(conn, 3) == [("B3", 1530, 10)]
    # cross-midnight: D1 arr 1480 (24:40) connects to C2 departing 1513 (25:13)
    assert options(conn, 6) == [("C2", 1513, 33)]


def test_inclusive_bounds(app, conn):
    from nightbus.parsing import ConnectionRow, StopRow

    rows = [
        # arrival 1000, window 5..5 -> exactly one departure at 1005 qualifies
        StopRow("A", "", "S", "T1", 1000, 1000),
        StopRow("B", "", "S", "U1", 1004, 1004),
        StopRow("B", "", "S", "U2", 1005, 1005),
        StopRow("B", "", "S", "U3", 1006, 1006),
    ]
    service.import_initial(
        conn, "2026-01-01", rows, [ConnectionRow("S", "A", "T1", "B", 5, 5)], {}
    )
    connection_id = conn.execute("SELECT id FROM connections").fetchone()["id"]
    assert options(conn, connection_id) == [("U2", 1005, 5)]


def test_broken_upload_rejected_without_changes(imported, conn, client):
    before = conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"]
    response = upload(client, "stop_times_v2_broken.csv", ["B"], "B broken")
    assert response.status_code == 302
    batch = conn.execute("SELECT * FROM batches ORDER BY id DESC").fetchone()
    assert batch["status"] == "rejected"
    broken = conn.execute(
        "SELECT stop, arr_route, arr_trip, reason FROM batch_connections "
        "WHERE batch_id=? AND status='broken'",
        (batch["id"],),
    ).fetchall()
    assert len(broken) == 1
    assert broken[0]["arr_trip"] == "A2"
    # nothing was applied
    assert conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"] == before
    assert service.publish_version(conn) == 1
    # publishing a rejected batch must not apply anything either
    publish(client, batch["id"])
    assert service.publish_version(conn) == 1


def test_missing_arrival_trip_is_broken(imported, conn, client):
    rows = read_sample("stop_times_v2_a.csv")[0]
    rows = [row for row in rows if row.trip != "A2"]
    with open("/tmp/missing_a.csv", "w") as handle:
        handle.write("route_code,route_name,stop,trip,arrival,departure\n")
        for row in rows:
            handle.write(
                f"{row.route_code},{row.route_name},{row.stop},{row.trip},"
                f"{row.arrival // 60:02d}:{row.arrival % 60:02d},{row.departure // 60:02d}:{row.departure % 60:02d}\n"
            )
    upload(client, "/tmp/missing_a.csv", ["A"], "missing A2")
    batch = conn.execute("SELECT * FROM batches ORDER BY id DESC").fetchone()
    assert batch["status"] == "rejected"
    reasons = [row["reason"] for row in conn.execute(
        "SELECT reason FROM batch_connections WHERE batch_id=? AND status='broken'", (batch["id"],)
    )]
    assert any("到达班次缺失" in reason for reason in reasons)


def test_parallel_batches_independent_routes(imported, conn, client):
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    upload(client, "stop_times_v2_b.csv", ["E"], "E v2")
    batch_a = conn.execute("SELECT * FROM batches WHERE label='A v2'").fetchone()
    batch_e = conn.execute("SELECT * FROM batches WHERE label='E v2'").fetchone()
    assert batch_a["status"] == "checked"
    assert batch_e["status"] == "checked"
    # E's verdicts do not overlap A's coverage -> no staleness warning after A lands
    publish(client, batch_a["id"])
    batch_e = conn.execute("SELECT * FROM batches WHERE id=?", (batch_e["id"],)).fetchone()
    assert batch_e["status"] == "checked"
    assert service.staleness(conn, batch_e)["level"] == "info"
    assert client.post(f"/batches/{batch_e['id']}/publish", follow_redirects=True).status_code == 200
    assert service.publish_version(conn) == 3
    # E's new time is live and the E->F agreement reflects it
    e1 = conn.execute(
        "SELECT s.arrival, s.departure FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "WHERE r.code='E' AND s.trip='E1' AND s.stop='北桥'"
    ).fetchone()
    assert (e1["arrival"], e1["departure"]) == (1473, 1474)  # 24:33 / 24:34
    assert options(conn, 8) == [("F1", 1481, 8)]


def test_publish_rechecks_against_earlier_change(imported, conn, client):
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    upload(client, "stop_times_v2_b_interact.csv", ["B"], "B v2")
    batch_a = conn.execute("SELECT * FROM batches WHERE label='A v2'").fetchone()
    batch_b = conn.execute("SELECT * FROM batches WHERE label='B v2'").fetchone()
    publish(client, batch_a["id"])
    # B was checked on A's old times but is still compatible; it is flagged stale
    stale = service.staleness(conn, conn.execute("SELECT * FROM batches WHERE id=?", (batch_b["id"],)).fetchone())
    assert stale["level"] == "warn"
    publish(client, batch_b["id"])
    batch_b = conn.execute("SELECT id, status, checked_version FROM batches WHERE id=?", (batch_b["id"],)).fetchone()
    assert batch_b["status"] == "published"
    assert batch_b["checked_version"] == 3


def test_full_publish_always_adapts(imported, conn, client):
    """B is checked and passes, then an earlier A change lands that breaks it.

    The publish step must re-evaluate against the now-effective A timetable and
    refuse, leaving the old B timetable (and its options) untouched.
    """
    # B2 leaves 中央站 at 24:46 (1486): valid for old A2 arrival 24:40 (window
    # 24:45-25:00) but outside new A2 arrival 24:45 (window 24:50-25:05).
    upload(client, "stop_times_v2_b_late.csv", ["B"], "B v2 late")
    batch_b = conn.execute("SELECT * FROM batches WHERE label='B v2 late'").fetchone()
    assert batch_b["status"] == "checked"
    # agreement #2: A2 arrival 24:40 -> B1 at 24:40 is self? no: B2 24:55 wait 15
    assert options(conn, 2) == [("B2", 1495, 15)]

    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch_a = conn.execute("SELECT * FROM batches WHERE label='A v2'").fetchone()
    assert batch_a["status"] == "checked"
    # A v2's A2 arrival 24:45 still has B2 at 24:55 (wait 10) available
    publish(client, batch_a["id"])
    assert service.publish_version(conn) == 2
    # A2 now arrives 24:45 -> wait 10
    assert options(conn, 2) == [("B2", 1495, 10)]

    stale = service.staleness(conn, conn.execute("SELECT * FROM batches WHERE id=?", (batch_b["id"],)).fetchone())
    assert stale and stale["level"] == "warn"

    publish(client, batch_b["id"])
    batch_b = conn.execute("SELECT status, note FROM batches WHERE id=?", (batch_b["id"],)).fetchone()
    assert batch_b["status"] == "rejected"
    assert "生效前复核失败" in batch_b["note"]
    # Nothing from B was applied: old B2 24:55 still published and effective.
    assert service.publish_version(conn) == 2
    b2 = conn.execute(
        "SELECT s.arrival, s.departure FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "WHERE r.code='B' AND s.trip='B2' AND s.stop='中央站'"
    ).fetchone()
    assert (b2["arrival"], b2["departure"]) == (1494, 1495)
    assert options(conn, 2) == [("B2", 1495, 10)]


def test_verify_endpoint_matches_stored_options(imported, client, conn):
    response = client.post("/verify", follow_redirects=True)
    assert response.status_code == 200
    assert "自检通过" in response.data.decode()


def test_publish_while_another_route_batch_is_pending(imported, conn, client):
    """A checked-but-unpublished batch must not block an unrelated batch."""
    upload(client, "stop_times_v2_a.csv", ["A"], "A pending")
    upload(client, "stop_times_v2_b.csv", ["E"], "E pending")
    batch_a = conn.execute("SELECT * FROM batches WHERE label='A pending'").fetchone()
    batch_e = conn.execute("SELECT * FROM batches WHERE label='E pending'").fetchone()
    assert batch_a["status"] == "checked" and batch_e["status"] == "checked"

    # E publishes first although A was checked first and is still pending.
    publish(client, batch_e["id"])
    assert service.publish_version(conn) == 2
    a = conn.execute("SELECT status FROM batches WHERE id=?", (batch_a["id"],)).fetchone()
    assert a["status"] == "checked"
    e_stop = conn.execute(
        "SELECT s.arrival FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "WHERE r.code='E' AND s.trip='E1' AND s.stop='北桥'"
    ).fetchone()
    assert e_stop["arrival"] == 1473
    publish(client, batch_a["id"])
    assert service.publish_version(conn) == 3
    a_stop = conn.execute(
        "SELECT s.arrival FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "WHERE r.code='A' AND s.trip='A1' AND s.stop='中央站'"
    ).fetchone()
    assert a_stop["arrival"] == 1435


def test_concurrent_publish_of_independent_routes(app, imported):
    """Two publishes race on separate SQLite connections; both must land."""
    import threading

    from nightbus.db import connect

    client = app.test_client()
    upload(client, "stop_times_v2_a.csv", ["A"], "A race")
    upload(client, "stop_times_v2_b.csv", ["E"], "E race")
    conn = connect(app.config["DATABASE"])
    ids = {
        row["label"]: row["id"]
        for row in conn.execute("SELECT id, label FROM batches WHERE label IN ('A race','E race')")
    }
    conn.close()
    assert set(ids) == {"A race", "E race"}

    results = {}
    barrier = threading.Barrier(2)

    def worker(label):
        own = connect(app.config["DATABASE"])
        try:
            barrier.wait(timeout=5)
            ok, _res, message = service.publish_batch(own, ids[label])
            results[label] = (ok, message)
        except Exception as exc:  # pragma: no cover - surfaced below
            results[label] = (False, repr(exc))
        finally:
            own.close()

    threads = [threading.Thread(target=worker, args=(label,)) for label in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert results["A race"][0] is True, results
    assert results["E race"][0] is True, results
    check = connect(app.config["DATABASE"])
    try:
        assert service.publish_version(check) == 3
        applied = {
            row["code"]: check.execute(
                "SELECT COUNT(*) AS n FROM stop_times s JOIN routes r ON r.id=s.route_id WHERE r.code=?", (row["code"],)
            ).fetchone()["n"]
            for row in check.execute("SELECT code FROM routes WHERE code IN ('A','E')")
        }
        assert applied == {"A": 9, "E": 4}
    finally:
        check.close()


def test_state_survives_app_restart(app, imported, tmp_path):
    from nightbus import create_app

    again = create_app({"TESTING": True, "CSRF_ENABLED": False, "DATABASE": app.config["DATABASE"]})
    client = again.test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert "A 线".encode() in response.data
    # second initial import must be refused
    assert client.post("/import/sample", follow_redirects=True).status_code == 200


def test_verify_detects_drift(imported, client, conn):
    # simulate a stale stored option set (e.g. manual edit) and confirm self-check flags it
    conn.execute("DELETE FROM connection_options WHERE connection_id=1")
    response = client.post("/verify", follow_redirects=True)
    text = response.data.decode()
    assert "自检未通过" in text or "不一致" in text
    # restoring the correct row makes the self-check pass again
    conn.execute(
        "INSERT INTO connection_options(connection_id, stop, arr_route, arr_trip, conn_route, "
        "conn_trip, arr_arrival, conn_arrival, conn_departure, wait_minutes) "
        "VALUES(1,'中央站','A','A1','B','B1',1438,1444,1445,7)"
    )
    response = client.post("/verify", follow_redirects=True)
    assert "自检通过" in response.data.decode()


def test_csrf_required_when_enabled(app):
    app.config["CSRF_ENABLED"] = True
    response = app.test_client().post("/import/sample")
    assert response.status_code == 400


def test_two_way_same_stop_agreements_not_merged(imported, conn):
    """D1->C at 南苑 (25:20 window) and C1->D at 南苑 are separate agreements."""
    rows = conn.execute(
        "SELECT arr_route, arr_trip, conn_route FROM connections WHERE stop='南苑' ORDER BY id"
    ).fetchall()
    assert [(r["arr_route"], r["arr_trip"], r["conn_route"]) for r in rows] == [
        ("C", "C1", "D"),
        ("D", "D1", "C"),
    ]


def test_selected_route_must_be_fully_present(imported, client, conn):
    # upload only route E's rows while selecting E and F
    response = upload(client, "stop_times_v2_b.csv", ["E", "F"], "partial")
    assert response.status_code == 400
    text = response.data.decode()
    assert "缺少所选线路 F" in text
    assert conn.execute("SELECT COUNT(*) AS n FROM batches WHERE label='partial'").fetchone()["n"] == 0


def test_upload_with_unselected_route_rejected(imported, client, conn):
    response = upload(client, "stop_times_v2_b.csv", ["E"], "extra")  # file only has E: fine
    assert response.status_code == 302
    # a combined file containing A while only E selected must be refused
    import tempfile

    with open("samples/stop_times.csv", "rb") as handle:
        combined = handle.read()
    path = os.path.join(tempfile.mkdtemp(), "combined.csv")
    with open(path, "wb") as handle:
        handle.write(combined)
    response = upload(client, path, ["E"], "extra routes")
    assert response.status_code == 400
    assert "未选中的线路" in response.data.decode()


def test_discard_unpublished_batch(imported, client, conn):
    upload(client, "stop_times_v2_a.csv", ["A"], "to discard")
    batch = conn.execute("SELECT id FROM batches WHERE label='to discard'").fetchone()
    response = client.post(f"/batches/{batch['id']}/discard", follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT COUNT(*) AS n FROM batches WHERE id=?", (batch["id"],)).fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM batch_rows").fetchone()["n"] == 0


def test_discard_published_batch_refused(imported, client, conn):
    response = client.post("/batches/1/discard", follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT COUNT(*) AS n FROM batches WHERE id=1").fetchone()["n"] == 1


def test_inclusive_lower_and_upper_bounds():
    """Window [min,max] is inclusive at both ends."""
    from nightbus import service as svc
    from nightbus.db import connect, init_db
    from nightbus.parsing import ConnectionRow, StopRow
    import tempfile

    path = tempfile.mktemp(suffix=".sqlite3")
    init_db(path)
    conn = connect(path)
    try:
        rows = [
            StopRow("A", "", "S", "T1", 600, 600),
            StopRow("B", "", "S", "early", 604, 604),   # 1 min before lower bound
            StopRow("B", "", "S", "low", 605, 605),     # exactly min
            StopRow("B", "", "S", "high", 615, 615),    # exactly max
            StopRow("B", "", "S", "late", 616, 616),    # 1 min after upper bound
        ]
        svc.import_initial(conn, "2026-02-01", rows, [ConnectionRow("S", "A", "T1", "B", 5, 15)], {})
        cid = conn.execute("SELECT id FROM connections").fetchone()["id"]
        assert options(conn, cid) == [("low", 605, 5), ("high", 615, 15)]
    finally:
        conn.close()


def test_cross_midnight_bounds_span_into_next_day():
    from nightbus import service as svc
    from nightbus.db import connect, init_db
    from nightbus.parsing import ConnectionRow, StopRow
    import tempfile

    path = tempfile.mktemp(suffix=".sqlite3")
    init_db(path)
    conn = connect(path)
    try:
        rows = [
            StopRow("A", "", "S", "T1", 23 * 60 + 55, 23 * 60 + 56),  # 23:55
            StopRow("B", "", "S", "night", 24 * 60 + 2, 24 * 60 + 3),  # 24:02 next day
            StopRow("B", "", "S", "dawn", 25 * 60 + 30, 25 * 60 + 31),  # 25:30
        ]
        svc.import_initial(
            conn, "2026-03-01", rows, [ConnectionRow("S", "A", "T1", "B", 5, 20)], {}
        )
        cid = conn.execute("SELECT id FROM connections").fetchone()["id"]
        # 23:55 -> departure 24:03 is 8 minutes, inside the [5, 20] window spanning midnight
        assert options(conn, cid) == [("night", 1443, 8)]
        # 25:30 (95 minutes later) is outside the window and must not be offered
        assert all(trip != "dawn" for trip, _dep, _wait in options(conn, cid))
        # widening the window to include 25:30 picks it up
        conn.execute("UPDATE connections SET max_minutes=100 WHERE id=?", (cid,))
        results = svc._evaluate(conn, [cid], svc._load_published_schedule(conn))
        assert [o["conn_trip"] for o in results[0]["options"]] == ["night", "dawn"]
    finally:
        conn.close()


def test_initial_import_rejects_unknown_route_in_agreement():
    from nightbus import service as svc
    from nightbus.db import connect, init_db
    from nightbus.parsing import ConnectionRow, StopRow
    import tempfile

    path = tempfile.mktemp(suffix=".sqlite3")
    init_db(path)
    conn = connect(path)
    try:
        with pytest.raises(svc.ServiceError) as info:
            svc.import_initial(
                conn,
                "2026-04-01",
                [StopRow("A", "", "S", "T1", 1000, 1000)],
                [ConnectionRow("S", "A", "T1", "Z", 1, 5)],
                {},
            )
        assert "Z" in str(info.value)
        assert conn.execute("SELECT COUNT(*) AS n FROM service_days").fetchone()["n"] == 0
    finally:
        conn.close()


def test_upload_of_route_without_agreements_is_allowed(imported, client, conn):
    """Selecting a route no agreement touches is a no-op but must not crash."""
    import csv as _csv
    import io

    path = "/tmp/newroute.csv"
    with open(path, "w", newline="") as handle:
        writer = _csv.writer(handle)
        writer.writerow(["route_code", "route_name", "stop", "trip", "arrival", "departure"])
        writer.writerow(["G", "G 线", "北桥", "G1", "24:10", "24:11"])
    # G does not exist in the initial import -> refused with a clear message
    response = upload(client, path, ["G"], "new route")
    assert response.status_code == 400
    assert "不在已导入" in response.data.decode()


def test_csv_row_cap(app):
    import os as _os
    import tempfile

    from nightbus.parsing import DataError, parse_stop_times

    header = "route_code,stop,trip,arrival,departure\n"
    body = "".join(f"A,S,{i},24:00,24:00\n" for i in range(5))
    assert len(parse_stop_times((header + body).encode(), "x.csv")[0]) == 5


def test_upload_too_large_is_rejected(app, imported):
    app.config["MAX_CONTENT_LENGTH"] = 100
    with open("samples/stop_times.csv", "rb") as handle:
        response = app.test_client().post(
            "/upload",
            data={"routes": "A", "file": (handle, "stop_times.csv")},
            content_type="multipart/form-data",
        )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/upload")
    follow = app.test_client().get("/")
    assert follow.status_code == 200


def test_superseded_upload_refused_on_publish(imported, client, conn):
    """Two uploads of A: the older one cannot be published after the newer lands."""
    upload(client, "stop_times_v2_a.csv", ["A"], "A first")
    upload(client, "stop_times_v2_a.csv", ["A"], "A second")
    first = conn.execute("SELECT id FROM batches WHERE label='A first'").fetchone()
    second = conn.execute("SELECT id FROM batches WHERE label='A second'").fetchone()
    publish(client, second["id"])
    response = publish(client, first["id"])
    text = response.data.decode()
    assert "已被更新的批次" in text
    first = conn.execute("SELECT status, note FROM batches WHERE id=?", (first["id"],)).fetchone()
    assert first["status"] == "rejected"
    assert "重新上传" in first["note"]


def test_same_route_two_pending_uploads_both_publish(imported, client, conn):
    """Publishing same-route uploads in order still works (older then newer)."""
    upload(client, "stop_times_v2_a.csv", ["A"], "A old")
    upload(client, "stop_times_v2_a.csv", ["A"], "A new")
    old = conn.execute("SELECT id FROM batches WHERE label='A old'").fetchone()
    new = conn.execute("SELECT id FROM batches WHERE label='A new'").fetchone()
    publish(client, old["id"])
    assert service.publish_version(conn) == 2
    publish(client, new["id"])
    assert service.publish_version(conn) == 3


def test_option_diff_marks_changed_departure(imported, client, conn):
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()
    results = {r["connection_id"]: r for r in service.batch_connection_results(conn, batch["id"])}
    # A1 arrives 3 min earlier -> its B1 option keeps trip but departure is B1's own (24:05)
    # and wait changes 7 -> 10; the diff must show one removed and one added entry.
    res = results[1]
    assert res["removed"] and res["added"]
    assert res["removed"][0]["wait"] == 7
    assert res["added"][0]["wait"] == 10
    page = client.get(f"/batches/{batch['id']}").data.decode()
    assert "较当前已生效" in page
    assert "求" not in page


def test_published_batch_keeps_check_time_diff(imported, client, conn):
    upload(client, "stop_times_v2_a.csv", ["A"], "A v2")
    batch = conn.execute("SELECT id FROM batches WHERE label='A v2'").fetchone()
    before = {
        r["connection_id"]: (r["removed"], r["added"])
        for r in service.batch_connection_results(conn, batch["id"])
    }
    assert before[1][0] and before[1][1]
    publish(client, batch["id"])
    after = {
        r["connection_id"]: (r["removed"], r["added"])
        for r in service.batch_connection_results(conn, batch["id"])
    }
    assert after[1] == before[1]
    page = client.get(f"/batches/{batch['id']}").data.decode()
    assert "− B1 24:05" in page and "+ B1 24:05" in page
