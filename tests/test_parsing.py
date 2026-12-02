import os
import subprocess
import sys
import tempfile
import textwrap

import pytest

from nightbus import service
from nightbus.db import connect
from nightbus.parsing import DataError, parse_connections, parse_stop_times

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples")


def test_parse_time_rolls_past_midnight():
    rows, _ = parse_stop_times(
        b"route_code,stop,trip,arrival,departure\nA,S,T,24:55,25:10\n", "x.csv"
    )
    assert (rows[0].arrival, rows[0].departure) == (1495, 1510)


@pytest.mark.parametrize("value", ["25:60", "abc", "7:5", "48:00", "-1:00"])
def test_parse_time_rejects_bad_values(value):
    with pytest.raises(DataError):
        parse_stop_times(
            f"route_code,stop,trip,arrival,departure\nA,S,T,{value},{value}\n".encode(), "x.csv"
        )


def test_departure_before_arrival_rejected():
    with pytest.raises(DataError):
        parse_stop_times(b"route_code,stop,trip,arrival,departure\nA,S,T,24:30,24:10\n", "x.csv")


def test_duplicate_stop_rows_rejected():
    data = (
        b"route_code,stop,trip,arrival,departure\n"
        b"A,S,T,24:00,24:01\nA,S,T,24:02,24:03\n"
    )
    with pytest.raises(DataError):
        parse_stop_times(data, "x.csv")


def test_missing_required_column():
    with pytest.raises(DataError):
        parse_stop_times(b"route_code,stop,arrival\nA,S,24:00\n", "x.csv")


def test_connection_bounds_must_be_ordered():
    data = "stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes\nS,A,A1,B,10,5\n".encode()
    with pytest.raises(DataError):
        parse_connections(data, "x.csv")


def test_connection_bounds_negative():
    data = "stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes\nS,A,A1,B,-1,5\n".encode()
    with pytest.raises(DataError):
        parse_connections(data, "x.csv")


def test_chinese_headers_accepted():
    data = (
        "线路,站点,班次,到达时刻,发车时刻\n甲,总站,1,23:50,23:52\n".encode()
    )
    rows, names = parse_stop_times(data, "x.csv")
    assert rows[0].route_code == "甲" and rows[0].departure == 1432


def test_dry_run_runner_in_subprocess(tmp_path):
    """The CLI checker runs standalone, reads a published DB and never writes it."""
    from nightbus import create_app

    db = tmp_path / "dry.sqlite3"
    app = create_app(
        {
            "TESTING": True,
            "CSRF_ENABLED": False,
            "DATABASE": str(db),
            "SAMPLES_DIR": SAMPLES,
        }
    )
    assert app.test_client().post("/import/sample").status_code == 302
    before = db.read_bytes()
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "check_dry_run.py")
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            script,
            "--db",
            str(db),
            "--routes",
            "B",
            os.path.join(SAMPLES, "stop_times_v2_broken.csv"),
        ],
        capture_output=True,
        text=True,
        cwd=os.path.dirname(script),
    )
    assert proc.returncode == 1, proc.stderr
    assert "A2" in proc.stdout
    assert "无车可接" in proc.stdout
    assert db.read_bytes() == before


def test_arrival_only_or_departure_only_columns():
    rows, _ = parse_stop_times(
        "route_code,stop,trip,departure\nA,S,T,25:10\n".encode(), "x.csv"
    )
    assert rows[0].arrival == rows[0].departure == 1510
    rows, _ = parse_stop_times(
        "route_code,stop,trip,arrival\nA,S,T,24:00\n".encode(), "x.csv"
    )
    assert rows[0].arrival == rows[0].departure == 1440


def test_no_time_column_rejected():
    with pytest.raises(DataError):
        parse_stop_times(b"route_code,stop,trip\nA,S,T\n", "x.csv")


def test_bom_and_crlf_handled():
    data = (
        "﻿route_code,stop,trip,arrival,departure\r\nA,S,T,24:00,24:01\r\n".encode("utf-8")
    )
    rows, _ = parse_stop_times(data, "x.csv")
    assert rows[0].route_code == "A" and rows[0].arrival == 1440
