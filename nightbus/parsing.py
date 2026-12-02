"""CSV parsing and validation for night-bus timetables."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

TIME_RE = re.compile(r"^(\d{1,2}):([0-5]\d)$")
INT_RE = re.compile(r"^\d+$")
MAX_SERVICE_MINUTE = 47 * 60 + 59


class DataError(ValueError):
    """User-correctable input problem."""


@dataclass(frozen=True)
class StopRow:
    route_code: str
    route_name: str
    stop: str
    trip: str
    arrival: int
    departure: int
    # 1-based line number inside the source CSV (header is line 1).
    line_no: int = 0


@dataclass(frozen=True)
class ConnectionRow:
    stop: str
    arr_route: str
    arr_trip: str
    conn_route: str
    min_minutes: int
    max_minutes: int
    line_no: int = 0


STOP_HEADERS: dict[str, tuple[str, ...]] = {
    "route_code": ("route_code", "route", "线路编号", "线路代码", "线路"),
    "route_name": ("route_name", "线路名称"),
    "stop": ("stop", "站点", "站名", "车站"),
    "trip": ("trip", "班次", "车次", "班次号"),
    "arrival": ("arrival", "到达", "到达时刻", "到站时刻", "到站"),
    "departure": ("departure", "出发", "发车", "出发时刻", "发车时刻"),
}

CONNECTION_HEADERS: dict[str, tuple[str, ...]] = {
    "stop": ("stop", "站点", "站名", "车站"),
    "arr_route": ("arr_route", "到达线路"),
    "arr_trip": ("arr_trip", "到达班次", "到达车次"),
    "conn_route": ("conn_route", "接驳线路", "换乘线路"),
    "min_minutes": ("min_minutes", "最小换乘", "换乘下限", "最小换乘分钟"),
    "max_minutes": ("max_minutes", "最大换乘", "换乘上限", "最大换乘分钟"),
}


def parse_time(value: str, *, line: int, source: str) -> int:
    text = (value or "").strip()
    m = TIME_RE.fullmatch(text)
    if not m:
        raise DataError(
            f"{source} 第 {line} 行：时刻 {value!r} 格式无效，应为 HH:MM；"
            "过午夜请继续累加（如 24:55、25:10）。"
        )
    hour, minute = int(m.group(1)), int(m.group(2))
    total = hour * 60 + minute
    if total > MAX_SERVICE_MINUTE:
        raise DataError(f"{source} 第 {line} 行：时刻 {value!r} 超出服务日范围（最大 47:59）。")
    return total


def format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _decode(data: bytes, source: str) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DataError(f"{source} 不是 UTF-8 编码的 CSV 文件。") from exc


def _resolve_headers(fieldnames, spec, source: str, optional: frozenset[str] = frozenset()) -> dict[str, str | None]:
    if not fieldnames:
        raise DataError(f"{source} 缺少表头。")
    lookup: dict[str, str] = {}
    for raw in fieldnames:
        if raw is None:
            continue
        key = raw.strip().lower()
        if key and key not in lookup:
            lookup[key] = raw
    resolved: dict[str, str | None] = {}
    for canonical, aliases in spec.items():
        found: str | None = None
        for alias in aliases:
            if alias.lower() in lookup:
                if found is not None:
                    raise DataError(
                        f"{source} 中列 {found!r} 与 {lookup[alias.lower()]!r} 都映射到同一个字段，请只保留一列。"
                    )
                found = lookup[alias.lower()]
        resolved[canonical] = found
    missing = [
        canonical
        for canonical in spec
        if resolved[canonical] is None and canonical not in optional
    ]
    if missing:
        raise DataError(f"{source} 缺少必需列：{', '.join(missing)}。")
    return resolved


def _read_rows(
    data: bytes, source: str, spec, optional: frozenset[str] = frozenset()
) -> tuple[csv.DictReader, dict[str, str | None]]:
    text = _decode(data, source)
    stream = io.StringIO(text, newline="")
    reader = csv.DictReader(stream)
    headers = _resolve_headers(reader.fieldnames, spec, source, optional)
    return reader, headers


def _cell(row: dict, headers: dict[str, str | None], key: str, *, line: int, source: str, required: bool = True) -> str:
    header = headers.get(key)
    value = (row.get(header) or "").strip() if header else ""
    if required and not value:
        raise DataError(f"{source} 第 {line} 行：{key} 不能为空。")
    return value


def parse_stop_times(data: bytes, source: str = "stop_times.csv") -> tuple[list[StopRow], dict[str, str]]:
    reader, headers = _read_rows(
        data, source, STOP_HEADERS, frozenset({"route_name", "arrival", "departure"})
    )
    if headers["arrival"] is None and headers["departure"] is None:
        raise DataError(f"{source} 缺少时刻列：至少提供 arrival（到达）或 departure（出发）之一。")
    rows: list[StopRow] = []
    names: dict[str, str] = {}
    seen: dict[tuple[str, str, str], int] = {}
    for raw in reader:
        line = reader.line_num
        if all(not (value or "").strip() for value in raw.values() if value is not None):
            continue
        code = _cell(raw, headers, "route_code", line=line, source=source)
        if "," in code:
            raise DataError(f"{source} 第 {line} 行：线路代码不能包含逗号。")
        if len(code) > 32:
            raise DataError(f"{source} 第 {line} 行：线路代码过长。")
        name = _cell(raw, headers, "route_name", line=line, source=source, required=False)
        stop = _cell(raw, headers, "stop", line=line, source=source)
        trip = _cell(raw, headers, "trip", line=line, source=source)
        arr_text = _cell(raw, headers, "arrival", line=line, source=source, required=False)
        dep_text = _cell(raw, headers, "departure", line=line, source=source, required=False)
        if not arr_text and not dep_text:
            raise DataError(f"{source} 第 {line} 行：到达与出发时刻至少填写一个。")
        arrival = parse_time(arr_text, line=line, source=source) if arr_text else None
        departure = parse_time(dep_text, line=line, source=source) if dep_text else None
        if arrival is None:
            arrival = departure
        if departure is None:
            departure = arrival
        assert arrival is not None and departure is not None
        if departure < arrival:
            raise DataError(f"{source} 第 {line} 行：出发时刻早于到达时刻，请检查是否漏写 24 时以上。")
        key = (code, stop, trip)
        if key in seen:
            raise DataError(
                f"{source} 第 {line} 行：线路 {code} 班次 {trip} 在站点 {stop} 重复出现"
                f"（首次见第 {seen[key]} 行）。同一班次在同一站点仅支持一次停靠。"
            )
        seen[key] = line
        rows.append(
            StopRow(code, name, stop, trip, arrival, departure, line_no=line)
        )
        if name and code not in names:
            names[code] = name
    return rows, names


def parse_stop_file(data: bytes, filename: str) -> ParsedStopFile:
    """Parse one uploaded stop-time CSV and keep the rows grouped with its name."""
    rows, names = parse_stop_times(data, filename)
    return ParsedStopFile(filename=filename, rows=tuple(rows), route_names=dict(names))


def parse_connections(data: bytes, source: str = "connections.csv") -> list[ConnectionRow]:
    reader, headers = _read_rows(data, source, CONNECTION_HEADERS)
    rows: list[ConnectionRow] = []
    seen: dict[tuple[str, str, str, str], int] = {}
    for raw in reader:
        line = reader.line_num
        if all(not (value or "").strip() for value in raw.values() if value is not None):
            continue
        stop = _cell(raw, headers, "stop", line=line, source=source)
        arr_route = _cell(raw, headers, "arr_route", line=line, source=source)
        arr_trip = _cell(raw, headers, "arr_trip", line=line, source=source)
        conn_route = _cell(raw, headers, "conn_route", line=line, source=source)
        min_text = _cell(raw, headers, "min_minutes", line=line, source=source)
        max_text = _cell(raw, headers, "max_minutes", line=line, source=source)
        if not INT_RE.fullmatch(min_text) or not INT_RE.fullmatch(max_text):
            raise DataError(f"{source} 第 {line} 行：换乘分钟必须是非负整数。")
        min_minutes, max_minutes = int(min_text), int(max_text)
        if min_minutes > max_minutes:
            raise DataError(f"{source} 第 {line} 行：换乘下限不能大于上限。")
        if max_minutes > MAX_SERVICE_MINUTE:
            raise DataError(f"{source} 第 {line} 行：换乘上限过大。")
        for value, label in ((arr_route, "到达线路"), (conn_route, "接驳线路")):
            if "," in value:
                raise DataError(f"{source} 第 {line} 行：{label}不能包含逗号。")
        key = (stop, arr_route, arr_trip, conn_route)
        if key in seen:
            raise DataError(
                f"{source} 第 {line} 行：同一到达班次到同一接驳线路的约定重复"
                f"（首次见第 {seen[key]} 行）。"
            )
        seen[key] = line
        rows.append(
            ConnectionRow(
                stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes, line_no=line
            )
        )
    return rows


def first_differing_offset(left: bytes, right: bytes) -> int | None:
    """1-based offset of the first differing byte, or None when identical."""
    if left == right:
        return None
    for index, (a, b) in enumerate(zip(left, right), start=1):
        if a != b:
            return index
    return min(len(left), len(right)) + 1


def line_of_offset(data: bytes, offset: int) -> int:
    """1-based line number that a byte offset falls on (newline ends a line)."""
    return data.count(b"\n", 0, max(0, offset - 1)) + 1
