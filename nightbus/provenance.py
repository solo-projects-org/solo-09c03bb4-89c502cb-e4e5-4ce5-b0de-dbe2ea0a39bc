"""Original-document provenance and byte-level CSV verification.

Every stop-time record (published rows and draft batch rows) remembers the
exact uploaded file (``source_files`` row) and the 1-based line number it was
parsed from.  Verification compares a supplier re-sent CSV byte-for-byte with
the single effective source file of the chosen agreement side.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

from .parsing import (
    DataError,
    first_differing_offset,
    format_time,
    line_of_offset,
    parse_stop_times,
)


@dataclass(frozen=True)
class SourceFile:
    """Raw bytes plus the bookkeeping needed to store one uploaded CSV."""

    filename: str
    content: bytes
    role: str = "stop_times"

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @property
    def byte_size(self) -> int:
        return len(self.content)


def save_source_file(
    conn: sqlite3.Connection,
    batch_id: int | None,
    source: SourceFile,
    ordinal: int = 1,
) -> int:
    cur = conn.execute(
        "INSERT INTO source_files(batch_id, role, filename, file_ordinal, byte_size, sha256, content) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            batch_id,
            source.role,
            source.filename,
            ordinal,
            source.byte_size,
            source.sha256,
            sqlite3.Binary(source.content),
        ),
    )
    return cur.lastrowid


def get_source_file(conn: sqlite3.Connection, source_file_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM source_files WHERE id=?", (source_file_id,)
    ).fetchone()


def batch_source_files(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, role, filename, file_ordinal, byte_size, sha256, created_at "
        "FROM source_files WHERE batch_id=? ORDER BY role, file_ordinal, id",
        (batch_id,),
    ).fetchall()


def latest_published_batch_for_route(conn: sqlite3.Connection, route_code: str) -> sqlite3.Row | None:
    """The newest published batch that replaced the route's timetable.

    Used as the confirmable-but-unverifiable hint for rows without file
    evidence (volumes predating provenance tracking).  Matches whole codes only
    (the comma-joined list must not confuse route A with AB).
    """
    needle = "%," + route_code.replace(",", "") + ",%"
    return conn.execute(
        "SELECT b.* FROM batches b "
        "WHERE b.status='published' AND (',' || b.selected_routes || ',') LIKE ? "
        "ORDER BY b.publish_version DESC, b.id DESC LIMIT 1",
        (needle,),
    ).fetchone()


def _source_summary(conn: sqlite3.Connection, source_file_id, line_no: int) -> dict | None:
    if not source_file_id:
        return None
    row = get_source_file(conn, source_file_id)
    if row is None:
        return None
    batch = None
    if row["batch_id"] is not None:
        batch = conn.execute(
            "SELECT id, label, status, publish_version FROM batches WHERE id=?",
            (row["batch_id"],),
        ).fetchone()
    return {
        "source_file_id": row["id"],
        "filename": row["filename"],
        "file_ordinal": row["file_ordinal"],
        "line_no": line_no,
        "byte_size": row["byte_size"],
        "sha256": row["sha256"],
        "batch": batch,
    }


def arrival_provenance(conn: sqlite3.Connection, agreement: sqlite3.Row) -> dict:
    """Effective arrival-side source of an agreement's arrival trip."""
    row = conn.execute(
        "SELECT s.trip, s.arrival, s.departure, s.source_file_id, s.source_line_no "
        "FROM stop_times s JOIN routes r ON r.id=s.route_id "
        "WHERE r.code=? AND s.stop=? AND s.trip=? LIMIT 1",
        (agreement["arr_route"], agreement["stop"], agreement["arr_trip"]),
    ).fetchone()
    result: dict = {
        "exists": row is not None,
        "route": agreement["arr_route"],
        "trip": agreement["arr_trip"],
        "stop": agreement["stop"],
        "source": None,
        "fallback_batch": None,
    }
    if row is None:
        return result
    result["arrival"] = row["arrival"]
    result["departure"] = row["departure"]
    result["source"] = _source_summary(conn, row["source_file_id"], row["source_line_no"])
    if result["source"] is None:
        result["fallback_batch"] = latest_published_batch_for_route(
            conn, agreement["arr_route"]
        )
    return result


def option_provenance(conn: sqlite3.Connection, option: sqlite3.Row) -> dict:
    """Effective departure-side source of one connectable trip."""
    row = conn.execute(
        "SELECT s.source_file_id, s.source_line_no FROM stop_times s "
        "JOIN routes r ON r.id=s.route_id "
        "WHERE r.code=? AND s.stop=? AND s.trip=? LIMIT 1",
        (option["conn_route"], option["stop"], option["conn_trip"]),
    ).fetchone()
    source = None
    fallback_batch = None
    if row is not None:
        source = _source_summary(conn, row["source_file_id"], row["source_line_no"])
        if source is None:
            fallback_batch = latest_published_batch_for_route(conn, option["conn_route"])
    return {
        "source": source,
        "fallback_batch": fallback_batch,
        "source_file_id": row["source_file_id"] if row is not None else None,
        "source_line_no": row["source_line_no"] if row is not None else 0,
    }


# ---------------------------------------------------------------------------
# byte verification
#


def _stale_reason(
    conn: sqlite3.Connection,
    agreement: sqlite3.Row,
    side: str,
    expected_file_id: int | None,
    expected_option_id: int | None,
) -> str | None:
    """Re-confirm at submit time that the page's evidence is still effective."""
    if side == "arrival":
        row = conn.execute(
            "SELECT s.source_file_id FROM stop_times s JOIN routes r ON r.id=s.route_id "
            "WHERE r.code=? AND s.stop=? AND s.trip=? LIMIT 1",
            (agreement["arr_route"], agreement["stop"], agreement["arr_trip"]),
        ).fetchone()
        if row is None:
            return (
                f"该到达班次 {agreement['arr_route']} {agreement['arr_trip']} 已不在当前生效时刻中"
                "（班次取消或换表），请刷新页面后再核验。"
            )
        if row["source_file_id"] != expected_file_id:
            return "所选到达侧的来源文件在打开页面后已被换表更新，请刷新页面后再核验。"
        return None

    # departure side: the concrete connectable trip must still be connectable
    option = conn.execute(
        "SELECT o.id, s.source_file_id AS effective_file_id "
        "FROM connection_options o "
        "JOIN routes r ON r.code=o.conn_route "
        "JOIN stop_times s ON s.route_id=r.id AND s.stop=o.stop AND s.trip=o.conn_trip "
        "WHERE o.id=?",
        (expected_option_id,),
    ).fetchone()
    if option is None:
        return "该接驳班次已不可接（换表后可接班次发生变化），请刷新页面后再核验。"
    if option["effective_file_id"] != expected_file_id:
        return "所选接驳侧的来源文件在打开页面后已被换表更新，请刷新页面后再核验。"
    return None


def verify_upload(
    conn: sqlite3.Connection,
    connection_id: int,
    side: str,
    option_id: int | None,
    expected_file_id: int | None,
    data: bytes,
    upload_name: str,
) -> dict:
    """Compare an uploaded CSV with the effective original file of one side."""
    agreement = conn.execute(
        "SELECT * FROM connections WHERE id=?", (connection_id,)
    ).fetchone()
    if agreement is None:
        raise DataError(f"约定 #{connection_id} 不存在。")
    if side not in ("arrival", "departure"):
        raise DataError("核验侧别无效。")
    if not data:
        raise DataError("上传的 CSV 为空。")

    if side == "departure":
        if not option_id:
            raise DataError("缺少要核验的接驳班次。")
        option = conn.execute(
            "SELECT * FROM connection_options WHERE id=? AND connection_id=?",
            (option_id, connection_id),
        ).fetchone()
        if option is None:
            return {
                "status": "stale",
                "side": side,
                "agreement": agreement,
                "reason": "该接驳班次已不可接（换表后可接班次发生变化），请刷新页面后再核验。",
                "target": get_source_file(conn, expected_file_id),
            }
    else:
        option = None

    target = get_source_file(conn, expected_file_id) if expected_file_id else None
    if target is None:
        # No byte evidence: show what is still confirmable and explain why.
        result = {
            "status": "no_evidence",
            "side": side,
            "agreement": agreement,
            "upload_name": upload_name,
            "upload_size": len(data),
            "upload_sha256": hashlib.sha256(data).hexdigest(),
            "fallback_batch": None,
            "route": agreement["arr_route"] if side == "arrival" else (option["conn_route"] if option else ""),
        }
        result["fallback_batch"] = latest_published_batch_for_route(conn, result["route"])
        return result

    stale = _stale_reason(conn, agreement, side, expected_file_id, option_id)
    if stale is not None:
        return {
            "status": "stale",
            "side": side,
            "agreement": agreement,
            "reason": stale,
            "target": target,
        }

    original = bytes(target["content"])
    matched = data == original
    result: dict = {
        "status": "matched" if matched else "mismatch",
        "side": side,
        "agreement": agreement,
        "target": target,
        "upload_name": upload_name,
        "upload_size": len(data),
        "upload_sha256": hashlib.sha256(data).hexdigest(),
        "matched": matched,
        "line_no": None,
        "reasons": [],
        "record_diffs": [],
    }

    if matched:
        result["line_no"] = _matched_line_no(conn, agreement, side, option, target["id"])
        conn.execute(
            "INSERT INTO audit_log(kind, detail) VALUES(?, ?)",
            (
                "source_verify_ok",
                f"connection={connection_id} side={side} file={target['id']} name={target['filename']}",
            ),
        )
        return result

    reasons: list[str] = []
    if len(data) != len(original):
        reasons.append(
            f"字节数不同：上传 {len(data)} 字节，原件 {len(original)} 字节。"
        )
    offset = first_differing_offset(data, original)
    if offset is not None and len(data) == len(original):
        reasons.append(
            f"内容在第 {line_of_offset(original, offset)} 行（第 {offset} 个字节）首次不同，"
            "可能只是空格、换行或编码差异，仍不满足完整字节一致。"
        )
    elif offset is not None:
        reasons.append(
            f"内容在第 {line_of_offset(original, offset)} 行（第 {offset} 个字节）首次不同。"
        )

    # Even when bytes differ, explain whether the parsed records themselves line up.
    try:
        uploaded_rows, _ = parse_stop_times(data, upload_name)
    except DataError as exc:
        uploaded_rows = []
        reasons.append(f"上传文件无法按时刻 CSV 解析：{exc}")
    if uploaded_rows:
        original_rows, _ = parse_stop_times(original, target["filename"])
        result["record_diffs"] = _record_differences(original_rows, uploaded_rows)
        if not result["record_diffs"]:
            reasons.append("逐行解析出的时刻记录一致，但原始字节不同（文件名/换行/编码/空白等差异）。")
        else:
            reasons.append(f"解析出的记录存在 {len(result['record_diffs'])} 处差异。")
    result["reasons"] = reasons
    conn.execute(
        "INSERT INTO audit_log(kind, detail) VALUES(?, ?)",
        (
            "source_verify_mismatch",
            f"connection={connection_id} side={side} file={target['id']} "
            f"upload={upload_name} size={len(data)}/{len(original)}",
        ),
    )
    return result


def _matched_line_no(
    conn: sqlite3.Connection,
    agreement: sqlite3.Row,
    side: str,
    option: sqlite3.Row | None,
    source_file_id: int,
) -> int:
    if side == "arrival":
        row = conn.execute(
            "SELECT s.source_line_no FROM stop_times s JOIN routes r ON r.id=s.route_id "
            "WHERE r.code=? AND s.stop=? AND s.trip=? LIMIT 1",
            (agreement["arr_route"], agreement["stop"], agreement["arr_trip"]),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT s.source_line_no FROM stop_times s JOIN routes r ON r.id=s.route_id "
            "WHERE r.code=? AND s.stop=? AND s.trip=? LIMIT 1",
            (option["conn_route"], option["stop"], option["conn_trip"]),
        ).fetchone()
    return row["source_line_no"] if row is not None else 0


def _record_differences(original_rows, uploaded_rows) -> list[str]:
    def key(row):
        return (row.route_code, row.stop, row.trip)

    before = {key(r): r for r in original_rows}
    after = {key(r): r for r in uploaded_rows}
    diffs: list[str] = []
    for k in sorted(set(before) | set(after)):
        old = before.get(k)
        new = after.get(k)
        if old is None:
            diffs.append(f"多出记录：{k[0]} {k[2]} @ {k[1]}（原件没有此行）。")
        elif new is None:
            diffs.append(f"缺少记录：{k[0]} {k[2]} @ {k[1]}（原件第 {old.line_no} 行）。")
        elif (old.arrival, old.departure) != (new.arrival, new.departure):
            diffs.append(
                f"时刻不同：{k[0]} {k[2]} @ {k[1]} 原件 "
                f"{format_time(old.arrival)}/{format_time(old.departure)}，"
                f"上传 {format_time(new.arrival)}/{format_time(new.departure)}。"
            )
    return diffs
