"""Business logic: checking and publishing night-bus timetable batches."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Iterable

from .parsing import ConnectionRow, StopRow, format_time, parse_stop_times
from .provenance import SourceFile, save_source_file

PUBLISH_VERSION_KEY = "publish_version"


class ServiceError(ValueError):
    pass


# ---------------------------------------------------------------------------
# small helpers


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def publish_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (PUBLISH_VERSION_KEY,)).fetchone()
    return int(row["value"]) if row else 0


def _bump_version(conn: sqlite3.Connection) -> int:
    new = publish_version(conn) + 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (PUBLISH_VERSION_KEY, str(new)),
    )
    return new


def audit(conn: sqlite3.Connection, kind: str, detail: str = "") -> None:
    conn.execute("INSERT INTO audit_log(kind, detail) VALUES(?, ?)", (kind, detail))


def list_routes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT r.*, (SELECT COUNT(*) FROM stop_times s WHERE s.route_id=r.id) AS row_count "
        "FROM routes r ORDER BY r.code"
    ).fetchall()


def get_connection(conn: sqlite3.Connection, connection_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone()
    if row is None:
        raise ServiceError(f"约定 #{connection_id} 不存在。")
    return row


def list_connections(conn: sqlite3.Connection, stop: str = "", route: str = "") -> list[sqlite3.Row]:
    sql = "SELECT * FROM connections WHERE 1=1"
    params: list = []
    if stop:
        sql += " AND stop=?"
        params.append(stop)
    if route:
        sql += " AND (arr_route=? OR conn_route=?)"
        params.extend([route, route])
    sql += " ORDER BY stop, arr_route, arr_trip, conn_route"
    return conn.execute(sql, params).fetchall()


def published_options(conn: sqlite3.Connection, connection_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM connection_options WHERE connection_id=? ORDER BY conn_departure, conn_trip",
        (connection_id,),
    ).fetchall()


def agreement_route_codes(conn: sqlite3.Connection, connection_ids: Iterable[int]) -> set[str]:
    ids = list(connection_ids)
    if not ids:
        return set()
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT DISTINCT arr_route AS c FROM connections WHERE id IN ({marks}) "
        f"UNION SELECT DISTINCT conn_route AS c FROM connections WHERE id IN ({marks})",
        ids + ids,
    ).fetchall()
    return {row["c"] for row in rows}


def affected_connection_ids(conn: sqlite3.Connection, route_codes: Iterable[str]) -> list[int]:
    codes = list(dict.fromkeys(route_codes))
    if not codes:
        return []
    marks = ",".join("?" for _ in codes)
    rows = conn.execute(
        f"SELECT id FROM connections WHERE arr_route IN ({marks}) OR conn_route IN ({marks}) "
        "ORDER BY id",
        codes + codes,
    ).fetchall()
    return [row["id"] for row in rows]


def stops_and_routes(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    stops = [r["stop"] for r in conn.execute("SELECT DISTINCT stop FROM connections ORDER BY stop")]
    routes = [r["code"] for r in conn.execute("SELECT code FROM routes ORDER BY code")]
    return stops, routes


# ---------------------------------------------------------------------------
# schedule assembly and evaluation


def _load_published_schedule(
    conn: sqlite3.Connection, overlay: dict[str, list[StopRow]] | None = None
) -> dict[tuple[str, str], list[tuple[str, int, int, str]]]:
    """Return {(route_code, stop): [(trip, arrival, departure, route_code)]}.

    ``overlay`` completely replaces the published rows of the named routes.
    """
    overlay = overlay or {}
    schedule: dict[tuple[str, str], list[tuple[str, int, int, str]]] = {}
    rows = conn.execute(
        "SELECT r.code AS route_code, s.stop, s.trip, s.arrival, s.departure "
        "FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "ORDER BY r.code, s.stop, s.arrival, s.trip"
    ).fetchall()
    for row in rows:
        code = row["route_code"]
        if code in overlay:
            continue
        schedule.setdefault((code, row["stop"]), []).append(
            (row["trip"], row["arrival"], row["departure"], code)
        )
    for code, route_rows in overlay.items():
        for row in route_rows:
            schedule.setdefault((code, row.stop), []).append(
                (row.trip, row.arrival, row.departure, code)
            )
    for entries in schedule.values():
        entries.sort(key=lambda item: (item[1], item[0]))
    return schedule


def _evaluate(
    conn: sqlite3.Connection, connection_ids: Iterable[int], schedule
) -> list[dict]:
    """Evaluate agreements against a schedule.

    Each result carries ``status`` (ok/broken), ``reason`` and ``options``.
    Bounds are inclusive at both ends.
    """
    ids = list(connection_ids)
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    agreements = conn.execute(
        f"SELECT * FROM connections WHERE id IN ({marks}) ORDER BY id", ids
    ).fetchall()
    results: list[dict] = []
    for ag in agreements:
        result = {key: ag[key] for key in ag.keys()}
        result["options"] = []
        arrivals = [
            item
            for item in schedule.get((ag["arr_route"], ag["stop"]), [])
            if item[0] == ag["arr_trip"]
        ]
        if not arrivals:
            result["status"] = "broken"
            result["reason"] = (
                f"到达班次缺失：线路 {ag['arr_route']} 的班次 {ag['arr_trip']} "
                f"在站点 {ag['stop']} 没有到站记录。"
            )
            results.append(result)
            continue
        arrival_minute = arrivals[0][1]
        low = arrival_minute + ag["min_minutes"]
        high = arrival_minute + ag["max_minutes"]
        for trip, arr, dep, _code in schedule.get((ag["conn_route"], ag["stop"]), []):
            if ag["conn_route"] == ag["arr_route"] and trip == ag["arr_trip"]:
                continue  # a bus cannot connect to itself
            if low <= dep <= high:
                result["options"].append(
                    {
                        "conn_trip": trip,
                        "conn_arrival": arr,
                        "conn_departure": dep,
                        "wait_minutes": dep - arrival_minute,
                        "arr_arrival": arrival_minute,
                    }
                )
        result["options"].sort(key=lambda o: (o["conn_departure"], o["conn_trip"]))
        if result["options"]:
            result["status"] = "ok"
            result["reason"] = ""
        else:
            result["status"] = "broken"
            result["reason"] = (
                f"无车可接：到达 {format_time(arrival_minute)} 后，线路 {ag['conn_route']} "
                f"在 {format_time(low)}–{format_time(high)} 区间内没有从 {ag['stop']} 发车的班次。"
            )
        results.append(result)
    return results


# ---------------------------------------------------------------------------
# initial import


def _row_source_index(stop_sources: list[SourceFile]) -> dict[tuple, tuple[SourceFile, int]]:
    """Map every parsed record key to (its SourceFile, 1-based line number)."""
    index: dict[tuple, tuple[SourceFile, int]] = {}
    for source in stop_sources:
        for row in parse_stop_times(source.content, source.filename)[0]:
            index[(row.route_code, row.stop, row.trip)] = (source, row.line_no)
    return index


def _persist_source_files(
    conn: sqlite3.Connection,
    batch_id: int,
    stop_sources: list[SourceFile],
    connection_source: SourceFile | None,
) -> dict[int, int]:
    """Store original bytes; map id(object()) -> persisted source_files.id."""
    file_ids: dict[int, int] = {}
    for ordinal, source in enumerate(stop_sources, start=1):
        file_ids[id(source)] = save_source_file(conn, batch_id, source, ordinal)
    if connection_source is not None:
        save_source_file(conn, batch_id, connection_source, 1)
    return file_ids


def _row_source_file_id(
    row: StopRow,
    source_of_row: dict[tuple, tuple[SourceFile, int]],
    file_ids: dict[int, int],
) -> int | None:
    found = source_of_row.get((row.route_code, row.stop, row.trip))
    if found is None:
        return None
    return file_ids.get(id(found[0]))


def _validate_agreement_routes(conn_codes: set[str], connection_rows: list[ConnectionRow]) -> None:
    """Every route named by an agreement must exist in the timetable."""
    missing: dict[str, list[str]] = {}
    for row in connection_rows:
        for code in (row.arr_route, row.conn_route):
            if code not in conn_codes:
                missing.setdefault(code, []).append(f"{row.stop}/{row.arr_trip}")
    if missing:
        lines = [f"线路 {code}（被约定 {', '.join(refs[:3])} 引用）" for code, refs in missing.items()]
        raise ServiceError(
            "接驳约定引用了时刻表中不存在的线路：" + "；".join(lines) + "。请补全时刻或修正约定。"
        )


def import_initial(
    conn: sqlite3.Connection,
    service_date: str,
    stop_rows: list[StopRow],
    connection_rows: list[ConnectionRow],
    route_names: dict[str, str],
    stop_sources: list[SourceFile] | None = None,
    connection_source: SourceFile | None = None,
) -> int:
    if not stop_rows:
        raise ServiceError("站点时刻表为空，无法导入。")
    if not connection_rows:
        raise ServiceError("接驳约定为空，无法导入。")
    if conn.execute("SELECT 1 FROM service_days LIMIT 1").fetchone():
        raise ServiceError("服务日数据已导入，请使用换表上传。")
    if not service_date:
        raise ServiceError("请填写服务日。")

    codes = {row.route_code for row in stop_rows}
    _validate_agreement_routes(codes, connection_rows)
    source_of_row = _row_source_index(stop_sources or [])
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO service_days(service_date) VALUES(?)", (service_date,))
        route_ids: dict[str, int] = {}
        for code in sorted(codes):
            cur = conn.execute(
                "INSERT INTO routes(code, name) VALUES(?, ?)",
                (code, route_names.get(code, "")),
            )
            route_ids[code] = cur.lastrowid

        # The initial batch is created first so its files can reference it.
        cur = conn.execute(
            "INSERT INTO batches(label, status, kind, selected_routes, coverage_routes, "
            "checked_at, checked_version, note) VALUES(?, 'draft', 'initial', ?, ?, ?, 0, ?)",
            (
                "初始导入 " + service_date,
                ",".join(sorted(codes)),
                ",".join(sorted(codes)),
                _now(),
                "首日全量导入",
            ),
        )
        batch_id = cur.lastrowid
        file_ids = _persist_source_files(conn, batch_id, stop_sources or [], connection_source)

        for row in stop_rows:
            source_file_id = _row_source_file_id(row, source_of_row, file_ids)
            conn.execute(
                "INSERT INTO stop_times(route_id, stop, trip, arrival, departure, "
                "source_file_id, source_line_no) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    route_ids[row.route_code],
                    row.stop,
                    row.trip,
                    row.arrival,
                    row.departure,
                    source_file_id,
                    row.line_no or 0,
                ),
            )
        for row in connection_rows:
            conn.execute(
                "INSERT INTO connections(stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (row.stop, row.arr_route, row.arr_trip, row.conn_route, row.min_minutes, row.max_minutes),
            )

        agreement_ids = [r["id"] for r in conn.execute("SELECT id FROM connections ORDER BY id")]
        results = _evaluate(conn, agreement_ids, _load_published_schedule(conn))
        broken = [r for r in results if r["status"] != "ok"]
        if broken:
            raise ServiceError(
                "初始数据存在断接约定，整批未导入：\n"
                + "\n".join(_describe_broken(r) for r in broken)
            )
        _store_results(conn, batch_id, results)
        version = _bump_version(conn)
        _apply_options(conn, results, batch_id)
        conn.execute(
            "UPDATE batches SET status='published', checked_version=?, publish_version=?, note=?, "
            "coverage_routes=? WHERE id=?",
            (
                version,
                version,
                "首日全量导入，已发布",
                ",".join(_coverage(conn, sorted(codes), agreement_ids)),
                batch_id,
            ),
        )
        audit(conn, "import_initial", f"service_date={service_date} batch={batch_id}")
        conn.execute("COMMIT")
        return batch_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _describe_broken(result: dict) -> str:
    return (
        f"站点 {result['stop']}：{result['arr_route']} {result['arr_trip']} → "
        f"{result['conn_route']}（{result['min_minutes']}–{result['max_minutes']} 分钟）"
        f"：{result['reason']}"
    )


def _options_snapshot(conn: sqlite3.Connection, connection_id: int) -> str:
    rows = conn.execute(
        "SELECT conn_trip, conn_departure, wait_minutes FROM connection_options "
        "WHERE connection_id=? ORDER BY conn_departure, conn_trip",
        (connection_id,),
    ).fetchall()
    return json.dumps(
        [
            {"trip": r["conn_trip"], "departure": r["conn_departure"], "wait": r["wait_minutes"]}
            for r in rows
        ],
        ensure_ascii=False,
    )


def _parse_snapshot(previous: str) -> list[dict]:
    if not previous:
        return []
    try:
        data = json.loads(previous)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _option_diff(previous: str, options: list[dict]) -> tuple[list[dict], list[dict]]:
    before = {item.get("trip"): item for item in _parse_snapshot(previous)}
    after = {
        o["conn_trip"]: {
            "trip": o["conn_trip"],
            "departure": o["conn_departure"],
            "wait": o["wait_minutes"],
        }
        for o in options
    }
    def same(left: dict, right: dict) -> bool:
        return (
            left.get("departure") == right["departure"]
            and left.get("wait") == right["wait"]
        )

    removed = [before[trip] for trip in before if trip not in after]
    added = [after[trip] for trip in after if trip not in before]
    for trip, item in before.items():
        if trip in after and not same(item, after[trip]):
            removed.append(item)
            added.append(after[trip])
    key = lambda item: (item.get("departure", 0), item.get("trip", ""))
    return sorted(removed, key=key), sorted(added, key=key)


def _store_results(
    conn: sqlite3.Connection,
    batch_id: int,
    results: list[dict],
    *,
    preserve_snapshot: bool = False,
) -> None:
    """Persist batch verdicts.

    ``preserve_snapshot`` keeps the option snapshot captured at check time, so a
    published/rejected batch still shows what changed relative to the version it
    was compared against (re-taking it after publish would always show "no diff").
    """
    previous = {}
    if preserve_snapshot:
        previous = {
            row["connection_id"]: row["previous_options"]
            for row in conn.execute(
                "SELECT connection_id, previous_options FROM batch_connections WHERE batch_id=?",
                (batch_id,),
            )
        }
    conn.execute("DELETE FROM batch_connections WHERE batch_id=?", (batch_id,))
    conn.execute("DELETE FROM batch_options WHERE batch_id=?", (batch_id,))
    for res in results:
        conn.execute(
            "INSERT INTO batch_connections(batch_id, connection_id, stop, arr_route, arr_trip, "
            "conn_route, min_minutes, max_minutes, status, reason, previous_options) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                batch_id,
                res["id"],
                res["stop"],
                res["arr_route"],
                res["arr_trip"],
                res["conn_route"],
                res["min_minutes"],
                res["max_minutes"],
                res["status"],
                res["reason"],
                previous.get(res["id"]) or _options_snapshot(conn, res["id"]),
            ),
        )
        for opt in res["options"]:
            conn.execute(
                "INSERT INTO batch_options(batch_id, connection_id, stop, arr_route, arr_trip, "
                "conn_route, conn_trip, arr_arrival, conn_arrival, conn_departure, wait_minutes) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    res["id"],
                    res["stop"],
                    res["arr_route"],
                    res["arr_trip"],
                    res["conn_route"],
                    opt["conn_trip"],
                    opt["arr_arrival"],
                    opt["conn_arrival"],
                    opt["conn_departure"],
                    opt["wait_minutes"],
                ),
            )


# ---------------------------------------------------------------------------
# upload batches


def create_upload_batch(
    conn: sqlite3.Connection,
    label: str,
    selected_codes: list[str],
    stop_rows: list[StopRow],
    route_names: dict[str, str],
    stop_sources: list[SourceFile] | None = None,
) -> int:
    selected_codes = list(dict.fromkeys(code.strip() for code in selected_codes if code.strip()))
    if not selected_codes:
        raise ServiceError("请至少选择一条线路。")
    if not stop_rows:
        raise ServiceError("上传的 CSV 没有数据行。")
    known = {r["code"] for r in conn.execute("SELECT code FROM routes")}
    unknown = [code for code in selected_codes if code not in known]
    if unknown:
        raise ServiceError(f"线路 {', '.join(unknown)} 不在已导入的服务日数据中。")
    file_codes = {row.route_code for row in stop_rows}
    extra = sorted(file_codes - set(selected_codes))
    if extra:
        raise ServiceError(
            f"CSV 含未选中的线路：{', '.join(extra)}。请一并选中这些线路，或从文件中移除它们。"
        )
    missing = sorted(set(selected_codes) - file_codes)
    if missing:
        raise ServiceError(
            f"CSV 缺少所选线路 {', '.join(missing)} 的完整时刻，未创建批次。"
        )

    code_to_id = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM routes")}
    source_of_row = _row_source_index(stop_sources or [])
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO batches(label, status, kind, selected_routes, checked_at, checked_version) "
            "VALUES(?, 'draft', 'upload', ?, NULL, 0)",
            (label or "换表批次", ",".join(selected_codes)),
        )
        batch_id = cur.lastrowid
        file_ids = _persist_source_files(conn, batch_id, stop_sources or [], None)
        for row in stop_rows:
            source_file_id = _row_source_file_id(row, source_of_row, file_ids)
            conn.execute(
                "INSERT INTO batch_rows(batch_id, route_id, stop, trip, arrival, departure, "
                "source_file_id, source_line_no) VALUES(?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    code_to_id[row.route_code],
                    row.stop,
                    row.trip,
                    row.arrival,
                    row.departure,
                    source_file_id,
                    row.line_no or 0,
                ),
            )
        for code, name in route_names.items():
            if name and code in selected_codes:
                conn.execute("UPDATE routes SET name=? WHERE code=?", (name, code))
        _check_batch_locked(conn, batch_id)
        audit(conn, "batch_check", f"batch={batch_id} routes={','.join(selected_codes)}")
        conn.execute("COMMIT")
        return batch_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _batch_rows_by_route(conn: sqlite3.Connection, batch_id: int) -> dict[str, list[StopRow]]:
    rows = conn.execute(
        "SELECT r.code AS route_code, r.name AS route_name, b.stop, b.trip, b.arrival, b.departure "
        "FROM batch_rows b JOIN routes r ON r.id=b.route_id WHERE b.batch_id=? "
        "ORDER BY r.code, b.stop, b.arrival, b.trip",
        (batch_id,),
    ).fetchall()
    grouped: dict[str, list[StopRow]] = {}
    for row in rows:
        grouped.setdefault(row["route_code"], []).append(
            StopRow(
                row["route_code"],
                row["route_name"],
                row["stop"],
                row["trip"],
                row["arrival"],
                row["departure"],
            )
        )
    return grouped


def _coverage(conn: sqlite3.Connection, selected: list[str], affected: list[int]) -> list[str]:
    """Routes a batch's verdicts depend on: the uploaded routes plus every route
    named by the agreements it touches.  Used to tell whether two in-flight
    batches can interfere."""
    return sorted(set(selected) | agreement_route_codes(conn, affected))


def _check_batch_locked(conn: sqlite3.Connection, batch_id: int) -> list[dict]:
    """Evaluate a draft batch against currently published data + its own rows."""
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise ServiceError(f"批次 #{batch_id} 不存在。")
    if batch["status"] == "published":
        raise ServiceError("该批次已生效，不能重新核对或再次发布。")
    selected = [c for c in batch["selected_routes"].split(",") if c]
    overlay = _batch_rows_by_route(conn, batch_id)
    schedule = _load_published_schedule(conn, overlay)
    affected = affected_connection_ids(conn, selected)
    results = _evaluate(conn, affected, schedule)
    _store_results(conn, batch_id, results)
    version = publish_version(conn)
    broken = [r for r in results if r["status"] != "ok"]
    status = "rejected" if broken else "checked"
    conn.execute(
        "UPDATE batches SET status=?, checked_at=?, checked_version=?, publish_version=NULL, "
        "coverage_routes=? WHERE id=?",
        (status, _now(), version, ",".join(_coverage(conn, selected, affected)), batch_id),
    )
    return results


def recheck_batch(conn: sqlite3.Connection, batch_id: int) -> list[dict]:
    if publish_version(conn) == 0:
        raise ServiceError("还没有已生效的服务日数据。")
    conn.execute("BEGIN IMMEDIATE")
    try:
        results = _check_batch_locked(conn, batch_id)
        conn.execute("COMMIT")
        return results
    except Exception:
        conn.execute("ROLLBACK")
        raise


def publish_batch(conn: sqlite3.Connection, batch_id: int) -> tuple[bool, list[dict], str]:
    """Publish a batch, re-evaluating against every already-effective change.

    Returns (published, results, message).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ServiceError(f"批次 #{batch_id} 不存在。")
        if batch["status"] == "published":
            raise ServiceError("该批次已生效，不能再次发布。")
        selected = [c for c in batch["selected_routes"].split(",") if c]
        overlay = _batch_rows_by_route(conn, batch_id)
        if not overlay:
            raise ServiceError("批次没有时刻数据。")
        for code in selected:
            if code not in overlay:
                raise ServiceError(f"批次缺少线路 {code} 的时刻数据，不能发布。")

        # Refuse to silently overwrite a newer upload (higher batch id) of the same route.
        selected_set = set(selected)
        newer = conn.execute(
            "SELECT b.id, b.label, b.selected_routes, b.publish_version FROM batches b "
            "WHERE b.status='published' AND b.id > ? ORDER BY b.id",
            (batch_id,),
        ).fetchall()
        conflicts = []
        for other in newer:
            other_codes = {
                c for c in (other["selected_routes"] or "").split(",") if c
            }
            if other_codes & selected_set:
                conflicts.append(other)
        if conflicts:
            names = "、".join(f"#{b['id']} {b['label']}（v{b['publish_version']}）" for b in conflicts)
            message = (
                f"所选线路已被更新的批次 {names} 替换；本批 CSV 基于旧版时刻，"
                "请基于最新版重新上传后再发布。"
            )
            conn.execute(
                "UPDATE batches SET status='rejected', checked_at=?, checked_version=?, note=? WHERE id=?",
                (_now(), publish_version(conn), message, batch_id),
            )
            audit(conn, "batch_superseded", f"batch={batch_id} by={','.join(str(b['id']) for b in conflicts)}")
            conn.execute("COMMIT")
            return False, [], message

        # Mandatory: fold in every change that became effective since the check.
        schedule = _load_published_schedule(conn, overlay)
        affected = affected_connection_ids(conn, selected)
        results = _evaluate(conn, affected, schedule)
        broken = [r for r in results if r["status"] != "ok"]
        version = publish_version(conn)
        if broken:
            _store_results(conn, batch_id, results, preserve_snapshot=True)
            conn.execute(
                "UPDATE batches SET status='rejected', checked_at=?, checked_version=?, note=? WHERE id=?",
                (
                    _now(),
                    version,
                    "生效前复核失败（已计入此前生效的改动）："
                    + "；".join(_describe_broken(r) for r in broken),
                    batch_id,
                ),
            )
            audit(
                conn,
                "batch_rejected_on_publish",
                f"batch={batch_id} broken={','.join(str(r['id']) for r in broken)}",
            )
            conn.execute("COMMIT")
            return False, results, "生效前复核发现断接，整批退回，未做任何改动。"

        _apply_batch(conn, batch, overlay, results, version + 1)
        conn.execute("COMMIT")
        audit_note = f"batch={batch_id} version={version + 1} routes={','.join(selected)}"
        conn.execute("INSERT INTO audit_log(kind, detail) VALUES('batch_published', ?)", (audit_note,))
        return True, results, "整批已生效：新时刻与各约定的可接驳班次已同步发布。"
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _apply_options(conn: sqlite3.Connection, results: list[dict], batch_id: int) -> None:
    """Replace the published, queryable connecting trips for evaluated agreements."""
    affected = [res["id"] for res in results]
    if affected:
        marks = ",".join("?" for _ in affected)
        conn.execute(f"DELETE FROM connection_options WHERE connection_id IN ({marks})", affected)
    for res in results:
        for opt in res["options"]:
            conn.execute(
                "INSERT INTO connection_options(connection_id, stop, arr_route, arr_trip, conn_route, "
                "conn_trip, arr_arrival, conn_arrival, conn_departure, wait_minutes, updated_batch_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    res["id"],
                    res["stop"],
                    res["arr_route"],
                    res["arr_trip"],
                    res["conn_route"],
                    opt["conn_trip"],
                    opt["arr_arrival"],
                    opt["conn_arrival"],
                    opt["conn_departure"],
                    opt["wait_minutes"],
                    batch_id,
                ),
            )


def _apply_batch(
    conn: sqlite3.Connection,
    batch: sqlite3.Row,
    overlay: dict[str, list[StopRow]],
    results: list[dict],
    new_version: int,
) -> None:
    selected = [c for c in batch["selected_routes"].split(",") if c]
    code_to_id = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM routes")}
    affected = [res["id"] for res in results]

    for code in selected:
        route_id = code_to_id[code]
        conn.execute("DELETE FROM stop_times WHERE route_id=?", (route_id,))
        for row in overlay[code]:
            provenance = conn.execute(
                "SELECT source_file_id, source_line_no FROM batch_rows "
                "WHERE batch_id=? AND route_id=? AND stop=? AND trip=?",
                (batch["id"], route_id, row.stop, row.trip),
            ).fetchone()
            conn.execute(
                "INSERT INTO stop_times(route_id, stop, trip, arrival, departure, "
                "source_file_id, source_line_no) VALUES(?,?,?,?,?,?,?)",
                (
                    route_id,
                    row.stop,
                    row.trip,
                    row.arrival,
                    row.departure,
                    provenance["source_file_id"] if provenance else None,
                    provenance["source_line_no"] if provenance else 0,
                ),
            )

    _apply_options(conn, results, batch["id"])
    _store_results(conn, batch["id"], results, preserve_snapshot=True)
    version = _bump_version(conn)
    assert version == new_version
    conn.execute(
        "UPDATE batches SET status='published', checked_at=?, checked_version=?, publish_version=?, "
        "coverage_routes=?, note=? WHERE id=?",
        (
            _now(),
            new_version,
            new_version,
            ",".join(_coverage(conn, selected, affected)),
            "已生效",
            batch["id"],
        ),
    )


def discard_batch(conn: sqlite3.Connection, batch_id: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ServiceError(f"批次 #{batch_id} 不存在。")
        if batch["status"] == "published":
            raise ServiceError("已发布的批次不能删除（会破坏当前服务日数据）。")
        conn.execute("DELETE FROM batches WHERE id=?", (batch_id,))
        audit(conn, "batch_discarded", f"batch={batch_id}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# UI helpers


def list_batches(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def get_batch(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None:
        raise ServiceError(f"批次 #{batch_id} 不存在。")
    return row


def batch_connection_results(conn: sqlite3.Connection, batch_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM batch_connections WHERE batch_id=? "
        "ORDER BY CASE status WHEN 'broken' THEN 0 ELSE 1 END, stop, arr_route, arr_trip, conn_route",
        (batch_id,),
    ).fetchall()
    options = conn.execute(
        "SELECT * FROM batch_options WHERE batch_id=? ORDER BY connection_id, conn_departure, conn_trip",
        (batch_id,),
    ).fetchall()
    grouped: dict[int, list[sqlite3.Row]] = {}
    for opt in options:
        grouped.setdefault(opt["connection_id"], []).append(opt)
    results = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        options = grouped.get(row["connection_id"], [])
        item["options"] = options
        option_dicts = [
            {
                "conn_trip": o["conn_trip"],
                "conn_departure": o["conn_departure"],
                "wait_minutes": o["wait_minutes"],
            }
            for o in options
        ]
        item["removed"], item["added"] = _option_diff(row["previous_options"] or "", option_dicts)
        if item["status"] == "ok" and options:
            arrival = options[0]["arr_arrival"]
            low = arrival + row["min_minutes"]
            high = arrival + row["max_minutes"]
            item["reason"] = (
                f"到达 {format_time(arrival)}；接驳窗口 {format_time(low)}–{format_time(high)}（含两端），"
                f"共 {len(options)} 班可接。"
            )
        results.append(item)
    return results


def batch_row_summary(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT r.code AS route_code, COUNT(*) AS row_count, COUNT(DISTINCT b.trip) AS trip_count "
        "FROM batch_rows b JOIN routes r ON r.id=b.route_id WHERE b.batch_id=? GROUP BY r.code ORDER BY r.code",
        (batch_id,),
    ).fetchall()


def staleness(conn: sqlite3.Connection, batch: sqlite3.Row) -> dict | None:
    """Describe whether already-effective changes make a check out of date."""
    if batch["status"] != "checked":
        return None
    current = publish_version(conn)
    if batch["checked_version"] >= current:
        return None
    coverage = set(filter(None, (batch["coverage_routes"] or "").split(",")))
    if not coverage:
        return {"level": "info", "message": "核对后有新批次生效，但不涉及本批约定。"}
    later = conn.execute(
        "SELECT id, label, coverage_routes, publish_version FROM batches "
        "WHERE status='published' AND publish_version > ? ORDER BY publish_version",
        (batch["checked_version"],),
    ).fetchall()
    overlapping = []
    for other in later:
        other_codes = set(filter(None, (other["coverage_routes"] or "").split(",")))
        if other_codes & coverage:
            overlapping.append(other)
    if overlapping:
        names = "、".join(f"#{b['id']} {b['label']}" for b in overlapping)
        return {
            "level": "warn",
            "message": f"核对后已有涉及本批约定的批次生效（{names}），发布前将按最新数据重新核对。",
        }
    return {"level": "info", "message": "核对后有其他批次生效，但不涉及本批约定，可继续发布。"}


def verify_published(conn: sqlite3.Connection, route_codes: list[str] | None = None) -> dict:
    """Re-evaluate published agreements against published timetables only.

    This is a self-check of the live data (it does not depend on any batch), so
    it can detect drift such as a manual DB edit or a half-applied batch.
    """
    codes = list(dict.fromkeys(route_codes or []))
    if codes:
        unknown = [c for c in codes if not conn.execute("SELECT 1 FROM routes WHERE code=?", (c,)).fetchone()]
        if unknown:
            raise ServiceError(f"线路 {', '.join(unknown)} 不存在。")
        ids = affected_connection_ids(conn, codes)
    else:
        ids = [r["id"] for r in conn.execute("SELECT id FROM connections ORDER BY id")]
    results = _evaluate(conn, ids, _load_published_schedule(conn))
    broken = [r for r in results if r["status"] != "ok"]
    mismatches: list[str] = []
    for res in results:
        expected = sorted(
            (o["conn_trip"], o["conn_departure"], o["wait_minutes"]) for o in res["options"]
        )
        stored = conn.execute(
            "SELECT conn_trip, conn_departure, wait_minutes FROM connection_options "
            "WHERE connection_id=? ORDER BY conn_departure, conn_trip",
            (res["id"],),
        ).fetchall()
        actual = sorted((r["conn_trip"], r["conn_departure"], r["wait_minutes"]) for r in stored)
        if expected != actual:
            mismatches.append(
                f"约定 #{res['id']}（{res['stop']} {res['arr_route']} {res['arr_trip']} → "
                f"{res['conn_route']}）存储的接驳班次与最新时刻不一致"
            )
    return {
        "checked": len(results),
        "broken": broken,
        "mismatches": mismatches,
        "routes": codes,
        "version": publish_version(conn),
    }
