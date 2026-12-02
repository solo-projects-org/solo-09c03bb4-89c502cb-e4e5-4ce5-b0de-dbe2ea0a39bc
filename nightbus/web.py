"""Flask routes for the night-bus connection checker."""

from __future__ import annotations

import os
import secrets
import sqlite3
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)

from . import provenance, service
from .db import connect
from .parsing import (
    MAX_SERVICE_MINUTE,
    DataError,
    format_time,
    parse_connections,
    parse_stop_times,
)
from .provenance import SourceFile

bp = Blueprint("main", __name__)

SAMPLE_FILES = ("stop_times.csv", "connections.csv", "stop_times_v2_a.csv", "stop_times_v2_b.csv")


# ---------------------------------------------------------------------------
# database lifecycle


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


@bp.teardown_app_request
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@bp.before_request
def csrf_protect():
    if request.method != "POST" or not current_app.config.get("CSRF_ENABLED", True):
        return None
    token = session.get("csrf_token")
    supplied = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token, supplied):
        abort(400, description="表单已过期，请刷新页面后重试。")
    return None


@bp.app_context_processor
def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return {"csrf_token": token}


@bp.app_template_filter("clock")
def clock(minutes: int) -> str:
    return format_time(int(minutes))


@bp.app_errorhandler(413)
def too_large(_err):
    flash("上传文件过大（上限 16 MB），请拆分后再试。", "error")
    return redirect(url_for("main.upload"))


@bp.app_errorhandler(400)
def bad_request(err):
    message = getattr(err, "description", "请求无效。")
    return render_template("error.html", code=400, message=message), 400


@bp.app_errorhandler(404)
def not_found(err):
    message = getattr(err, "description", "页面或对象不存在。")
    return render_template("error.html", code=404, message=message), 404


@bp.app_context_processor
def inject_constants():
    return {"MAX_SERVICE_MINUTE": MAX_SERVICE_MINUTE}


@bp.get("/healthz")
def healthz():
    conn = get_db()
    conn.execute("SELECT 1").fetchone()
    return {"ok": True, "version": service.publish_version(conn)}


# ---------------------------------------------------------------------------
# dashboard


@bp.get("/")
def index():
    conn = get_db()
    service_day = conn.execute("SELECT * FROM service_days LIMIT 1").fetchone()
    routes = service.list_routes(conn)
    connections = conn.execute("SELECT COUNT(*) AS n FROM connections").fetchone()["n"]
    options = conn.execute("SELECT COUNT(*) AS n FROM connection_options").fetchone()["n"]
    stop_times = conn.execute("SELECT COUNT(*) AS n FROM stop_times").fetchone()["n"]
    batches = service.list_batches(conn, limit=8)
    published = conn.execute(
        "SELECT COUNT(*) AS n FROM batches WHERE status='published'"
    ).fetchone()["n"]
    version = service.publish_version(conn)
    stalls, routes_for_filter = service.stops_and_routes(conn)
    return render_template(
        "index.html",
        service_day=service_day,
        routes=routes,
        connection_count=connections,
        option_count=options,
        stop_time_count=stop_times,
        batches=batches,
        published_count=published,
        version=version,
        stops=stalls,
        all_routes=routes_for_filter,
    )


# ---------------------------------------------------------------------------
# initial import


@bp.route("/import", methods=["GET", "POST"])
def initial_import():
    conn = get_db()
    if conn.execute("SELECT 1 FROM service_days LIMIT 1").fetchone():
        flash("服务日数据已导入；后续换表请走“换表上传”。", "warn")
        return redirect(url_for("main.index"))

    if request.method == "POST":
        service_date = (request.form.get("service_date") or "").strip()
        stop_file = request.files.get("stop_times")
        conn_file = request.files.get("connections")
        try:
            if not service_date:
                raise DataError("请填写服务日。")
            if not stop_file or not stop_file.filename:
                raise DataError("请上传站点到发时刻 CSV。")
            if not conn_file or not conn_file.filename:
                raise DataError("请上传接驳约定 CSV。")
            stop_bytes = stop_file.read()
            conn_bytes = conn_file.read()
            stop_rows, names = parse_stop_times(stop_bytes, stop_file.filename)
            agreements = parse_connections(conn_bytes, conn_file.filename)
            batch_id = service.import_initial(
                conn,
                service_date,
                stop_rows,
                agreements,
                names,
                stop_sources=[SourceFile(stop_file.filename, stop_bytes)],
                connection_source=SourceFile(conn_file.filename, conn_bytes, role="connections"),
            )
        except (DataError, service.ServiceError) as exc:
            flash(str(exc), "error")
            return render_template("import.html", form=request.form, max_minute=MAX_SERVICE_MINUTE), 400
        flash(f"服务日 {service_date} 导入并发布成功（批次 #{batch_id}）。", "ok")
        return redirect(url_for("main.batch_detail", batch_id=batch_id))

    return render_template("import.html", form={}, max_minute=MAX_SERVICE_MINUTE)


@bp.post("/import/sample")
def import_sample():
    conn = get_db()
    if conn.execute("SELECT 1 FROM service_days LIMIT 1").fetchone():
        flash("服务日数据已导入，不能重复执行首次导入。", "warn")
        return redirect(url_for("main.index"))
    path = Path(current_app.config["SAMPLES_DIR"])
    try:
        stop_bytes = (path / "stop_times.csv").read_bytes()
        conn_bytes = (path / "connections.csv").read_bytes()
        stop_rows, names = parse_stop_times(stop_bytes, "stop_times.csv")
        agreements = parse_connections(conn_bytes, "connections.csv")
        batch_id = service.import_initial(
            conn,
            "2026-12-05",
            stop_rows,
            agreements,
            names,
            stop_sources=[SourceFile("stop_times.csv", stop_bytes)],
            connection_source=SourceFile("connections.csv", conn_bytes, role="connections"),
        )
    except (OSError, DataError, service.ServiceError) as exc:
        flash(f"载入样例失败：{exc}", "error")
        return redirect(url_for("main.initial_import"))
    flash(f"内置样例已导入并发布（批次 #{batch_id}）。", "ok")
    return redirect(url_for("main.batch_detail", batch_id=batch_id))


@bp.get("/samples/<name>")
def download_sample(name: str):
    if name not in SAMPLE_FILES:
        abort(404)
    directory = Path(current_app.config["SAMPLES_DIR"]).resolve()
    if not (directory / name).is_file():
        abort(404)
    return send_from_directory(directory, name, as_attachment=True)


# ---------------------------------------------------------------------------
# uploads and batches


@bp.route("/upload", methods=["GET", "POST"])
def upload():
    conn = get_db()
    routes = service.list_routes(conn)
    if not routes:
        flash("请先完成首次导入，再上传换表。", "warn")
        return redirect(url_for("main.initial_import"))

    selected: list[str] = []
    label = ""
    if request.method == "POST":
        selected = request.form.getlist("routes")
        label = (request.form.get("label") or "").strip()
        upload_files = [f for f in request.files.getlist("file") if f and f.filename]
        try:
            if not selected:
                raise DataError("请至少选择一条换表线路。")
            if not upload_files:
                raise DataError("请上传所选线路的完整新版 CSV。")
            rows = []
            names: dict[str, str] = {}
            sources: list[SourceFile] = []
            seen: dict[tuple[str, str, str], str] = {}
            for upload_file in upload_files:
                filename = upload_file.filename or "CSV"
                raw = upload_file.read()
                sources.append(SourceFile(filename, raw))
                parsed, file_names = parse_stop_times(raw, filename)
                for row in parsed:
                    key = (row.route_code, row.stop, row.trip)
                    if key in seen:
                        raise DataError(
                            f"线路 {row.route_code} 班次 {row.trip} 在站点 {row.stop} 重复出现"
                            f"（{seen[key]} 与 {filename}）。请只保留一份完整时刻。"
                        )
                    seen[key] = filename
                rows.extend(parsed)
                names.update(file_names)
            batch_id = service.create_upload_batch(conn, label, selected, rows, names, sources)
        except (DataError, service.ServiceError) as exc:
            flash(str(exc), "error")
            return (
                render_template(
                    "upload.html",
                    routes=routes,
                    selected=selected,
                    label=label,
                    max_minute=MAX_SERVICE_MINUTE,
                ),
                400,
            )
        batch = service.get_batch(conn, batch_id)
        results = service.batch_connection_results(conn, batch_id)
        broken = [r for r in results if r["status"] != "ok"]
        if broken:
            flash(
                f"批次 #{batch_id} 已核对：{len(broken)} 条断接约定，整批退回，未改动已生效数据。",
                "error",
            )
        else:
            flash(
                f"批次 #{batch_id} 已核对：{len(results)} 条相关约定全部可接，可发布。",
                "ok",
            )
        return redirect(url_for("main.batch_detail", batch_id=batch_id))

    return render_template(
        "upload.html", routes=routes, selected=selected, label=label, max_minute=MAX_SERVICE_MINUTE
    )


@bp.get("/batches")
def batches():
    conn = get_db()
    rows = service.list_batches(conn, limit=100)
    return render_template("batches.html", batches=rows)


@bp.get("/batches/<int:batch_id>")
def batch_detail(batch_id: int):
    conn = get_db()
    try:
        batch = service.get_batch(conn, batch_id)
    except service.ServiceError as exc:
        abort(404, description=str(exc))
    results = service.batch_connection_results(conn, batch_id)
    summary = service.batch_row_summary(conn, batch_id)
    source_files = provenance.batch_source_files(conn, batch_id)
    broken = [r for r in results if r["status"] != "ok"]
    stale = service.staleness(conn, batch)
    current_version = service.publish_version(conn)
    affected_ids = service.affected_connection_ids(
        conn, [c for c in batch["selected_routes"].split(",") if c]
    )
    return render_template(
        "batch_detail.html",
        batch=batch,
        results=results,
        broken=broken,
        summary=summary,
        source_files=source_files,
        stale=stale,
        current_version=current_version,
        affected_ids=affected_ids,
    )


@bp.post("/batches/<int:batch_id>/recheck")
def batch_recheck(batch_id: int):
    conn = get_db()
    try:
        results = service.recheck_batch(conn, batch_id)
    except service.ServiceError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.batch_detail", batch_id=batch_id))
    broken = [r for r in results if r["status"] != "ok"]
    if broken:
        flash(f"重新核对：仍有 {len(broken)} 条断接，整批保持退回。", "error")
    else:
        flash(f"重新核对通过：{len(results)} 条相关约定均可接。", "ok")
    return redirect(url_for("main.batch_detail", batch_id=batch_id))


@bp.post("/batches/<int:batch_id>/publish")
def batch_publish(batch_id: int):
    conn = get_db()
    try:
        ok, results, message = service.publish_batch(conn, batch_id)
    except service.ServiceError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.batch_detail", batch_id=batch_id))
    except sqlite3.OperationalError as exc:
        flash(f"数据库正忙，请稍后重试：{exc}", "error")
        return redirect(url_for("main.batch_detail", batch_id=batch_id))
    if ok:
        flash(message, "ok")
    elif not results:
        flash(message, "error")
    else:
        broken = [r for r in results if r["status"] != "ok"]
        detail = "\n".join(
            f"站点 {r['stop']}：{r['arr_route']} {r['arr_trip']} → {r['conn_route']}"
            for r in broken
        )
        flash(message + "\n" + detail, "error")
    return redirect(url_for("main.batch_detail", batch_id=batch_id))


@bp.post("/batches/<int:batch_id>/discard")
def batch_discard(batch_id: int):
    conn = get_db()
    try:
        service.discard_batch(conn, batch_id)
    except service.ServiceError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.batch_detail", batch_id=batch_id))
    flash(f"批次 #{batch_id} 已删除。", "ok")
    return redirect(url_for("main.batches"))


# ---------------------------------------------------------------------------
# agreement queries


@bp.get("/connections")
def connections():
    conn = get_db()
    stops, routes = service.stops_and_routes(conn)
    stop = (request.args.get("stop") or "").strip()
    route = (request.args.get("route") or "").strip()
    rows = service.list_connections(conn, stop, route)
    counts = {
        row["connection_id"]: row["n"]
        for row in conn.execute(
            "SELECT connection_id, COUNT(*) AS n FROM connection_options GROUP BY connection_id"
        )
    }
    return render_template(
        "connections.html",
        connections=rows,
        stops=stops,
        routes=routes,
        selected_stop=stop,
        selected_route=route,
        option_counts=counts,
    )


@bp.get("/connections/<int:connection_id>")
def connection_detail(connection_id: int):
    conn = get_db()
    try:
        agreement = service.get_connection(conn, connection_id)
    except service.ServiceError as exc:
        abort(404, description=str(exc))
    options = service.published_options(conn, connection_id)
    arrival = provenance.arrival_provenance(conn, agreement)
    option_sources = [provenance.option_provenance(conn, opt) for opt in options]
    return render_template(
        "connection_detail.html",
        agreement=agreement,
        options=options,
        arrival=arrival,
        option_sources=option_sources,
    )


@bp.route("/connections/<int:connection_id>/verify-source", methods=["POST"])
def verify_source(connection_id: int):
    conn = get_db()
    side = (request.form.get("side") or "").strip()
    option_id_raw = (request.form.get("option_id") or "").strip()
    file_id_raw = (request.form.get("source_file_id") or "").strip()
    upload = request.files.get("csv")
    try:
        if side not in ("arrival", "departure"):
            raise DataError("核验侧别无效。")
        if not file_id_raw.isdigit():
            raise DataError("缺少原件凭证标识，请从约定详情页重新进入。")
        option_id = int(option_id_raw) if option_id_raw else None
        if side == "departure" and not option_id:
            raise DataError("缺少要核验的接驳班次，请从约定详情页重新进入。")
        if not upload or not upload.filename:
            raise DataError("请选择供应商补发的 CSV 文件。")
        report = provenance.verify_upload(
            conn,
            connection_id,
            side,
            option_id,
            int(file_id_raw),
            upload.read(),
            upload.filename,
        )
    except (DataError, service.ServiceError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.connection_detail", connection_id=connection_id))
    return render_template(
        "source_verify.html",
        report=report,
        connection_id=connection_id,
    )


@bp.route("/verify", methods=["GET", "POST"])
def verify():
    conn = get_db()
    _, routes = service.stops_and_routes(conn)
    selected: list[str] = []
    report = None
    if request.method == "POST":
        selected = request.form.getlist("routes")
        try:
            report = service.verify_published(conn, selected)
        except service.ServiceError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.verify"))
        if report["broken"] or report["mismatches"]:
            flash("自检未通过：发现断接或接驳班次不一致。", "error")
        else:
            flash(
                f"自检通过：{report['checked']} 条约定在当前已生效数据（v{report['version']}）下均可接，"
                f"且存储的接驳班次与时刻一致。",
                "ok",
            )
    return render_template("verify.html", routes=routes, selected=selected, report=report)


@bp.get("/audit")
def audit_log():
    conn = get_db()
    rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_template("audit.html", entries=rows)
