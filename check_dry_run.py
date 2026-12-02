#!/usr/bin/env python3
"""Dry-run a timetable swap against the currently published data.

Reads the SQLite database (never writes it), evaluates only the agreements that
depend on the selected routes, and prints the resulting connection options plus
any broken agreements.  The web app performs exactly the same evaluation; this
script exists for scripted/parallel checks.

Usage:
    python check_dry_run.py --db data/nightbus.sqlite3 --routes A [--routes E] file.csv ...
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nightbus.db import connect
from nightbus.parsing import DataError, format_time, parse_stop_times
from nightbus import service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="夜班公交换表试算（只读）")
    parser.add_argument("files", nargs="+", help="所选线路的完整新版 CSV")
    parser.add_argument("--routes", action="append", default=[], help="换表线路，可重复")
    parser.add_argument(
        "--db",
        default=os.environ.get("NIGHTBUS_DB", "data/nightbus.sqlite3"),
        help="SQLite 数据库路径",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 2

    rows = []
    names: dict[str, str] = {}
    for path in args.files:
        try:
            parsed, file_names = parse_stop_times(Path(path).read_bytes(), path)
        except DataError as exc:
            print(f"CSV 错误：{exc}", file=sys.stderr)
            return 2
        rows.extend(parsed)
        names.update(file_names)

    routes = args.routes or sorted({row.route_code for row in rows})
    conn = connect(str(db_path))
    try:
        conn.execute("PRAGMA query_only=ON")
        known = {r["code"] for r in conn.execute("SELECT code FROM routes")}
        unknown = [code for code in routes if code not in known]
        if unknown:
            print(f"线路不存在：{', '.join(unknown)}", file=sys.stderr)
            return 2
        file_codes = {row.route_code for row in rows}
        outside = sorted(file_codes - set(routes))
        if outside:
            print(f"CSV 含未选线路：{', '.join(outside)}", file=sys.stderr)
            return 2
        missing = sorted(set(routes) - file_codes)
        if missing:
            print(f"CSV 缺少所选线路：{', '.join(missing)}", file=sys.stderr)
            return 2

        overlay: dict[str, list] = {}
        for row in rows:
            overlay.setdefault(row.route_code, []).append(row)
        schedule = service._load_published_schedule(conn, overlay)
        affected = service.affected_connection_ids(conn, routes)
        results = service._evaluate(conn, affected, schedule)
        version = service.publish_version(conn)
    finally:
        conn.close()

    broken = [r for r in results if r["status"] != "ok"]
    if args.json:
        import json

        print(
            json.dumps(
                {
                    "version": version,
                    "routes": routes,
                    "checked": len(results),
                    "broken": [
                        {
                            "id": r["id"],
                            "stop": r["stop"],
                            "arr_route": r["arr_route"],
                            "arr_trip": r["arr_trip"],
                            "conn_route": r["conn_route"],
                            "reason": r["reason"],
                        }
                        for r in broken
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"基线版本 v{version}；线路 {', '.join(routes)}；相关约定 {len(results)} 条")
        for res in results:
            head = (
                f"  {'✗' if res['status'] != 'ok' else '✓'} {res['stop']} "
                f"{res['arr_route']} {res['arr_trip']} → {res['conn_route']} "
                f"[{res['min_minutes']}–{res['max_minutes']} 分]"
            )
            if res["status"] != "ok":
                print(head)
                print(f"      {res['reason']}")
            else:
                opts = "，".join(
                    f"{o['conn_trip']} {format_time(o['conn_departure'])} (+{o['wait_minutes']}m)"
                    for o in res["options"]
                )
                print(f"{head} 可接：{opts}")
        print("结论：" + ("存在断接，整批应退回。" if broken else "全部可接，可提交发布。"))
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
