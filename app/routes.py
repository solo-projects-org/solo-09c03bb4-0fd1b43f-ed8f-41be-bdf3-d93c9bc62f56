"""Flask 路由：任务列表、校对页、建任务、换表、裁决、金标下载。

事务划分：
- 写操作（建任务/换表/裁决）由 models 层在 BEGIN IMMEDIATE 事务内原子提交，
  路由不再手动 commit/rollback；上传文件的解析在事务外完成，缩短持锁时间。
- 读页面/导金标包在 models.read_tx 只读快照里，避免并发换表造成视图撕裂。
"""
from __future__ import annotations

import sqlite3

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import models
from .db import get_db

bp = Blueprint("main", __name__)


def _int_arg(name: str) -> int:
    raw = request.form.get(name, "").strip()
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise models.ValidationError(f"{name} 必须是整数毫秒") from exc


@bp.route("/")
def index():
    conn = get_db()
    with models.read_tx(conn):
        jobs = conn.execute(
            "SELECT j.*,"
            " (SELECT COUNT(*) FROM adjudication a WHERE a.job_id = j.id AND a.active = 1) AS active_adj,"
            " (SELECT COUNT(*) FROM adjudication a WHERE a.job_id = j.id AND a.active = 0) AS void_adj"
            " FROM job j ORDER BY j.id DESC"
        ).fetchall()
        info = []
        for job in jobs:
            slices = models.build_view(conn, job)
            info.append(
                {
                    "row": job,
                    "total": len(slices),
                    "agreed": sum(s["state"] == models.AGREED for s in slices),
                    "conflict": sum(s["state"] == models.CONFLICT for s in slices),
                    "missing": sum(s["state"] == models.MISSING for s in slices),
                    "pending_conflict": sum(
                        s["state"] == models.CONFLICT and s["result"] is None for s in slices
                    ),
                    "ready": models.gold_ready(slices),
                }
            )
    return render_template("index.html", jobs=info)


@bp.route("/jobs/new", methods=["POST"])
def new_job():
    conn = get_db()
    duration_ms = _int_arg("duration_ms")
    name = request.form.get("name", "").strip()
    file_a = request.files.get("csv_a")
    file_b = request.files.get("csv_b")
    if not file_a or not file_b or not file_a.filename or not file_b.filename:
        flash("请同时上传两名标注员（A/B）的 CSV", "error")
        return redirect(url_for("main.index"))
    try:
        # 文件解析在事务外完成；create_job 内部原子提交
        rows_a = models.parse_csv_text(models.decode_upload(file_a))
        rows_b = models.parse_csv_text(models.decode_upload(file_b))
        job_id = models.create_job(conn, name, duration_ms, rows_a, rows_b)
    except models.ValidationError as exc:
        flash(f"建任务失败，未写入任何数据：{exc}", "error")
        return redirect(url_for("main.index"))
    except sqlite3.OperationalError:
        flash("数据库繁忙，请稍后重试（未写入任何数据）", "error")
        return redirect(url_for("main.index"))
    flash(f"已创建任务 #{job_id}", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>")
def job_detail(job_id: int):
    conn = get_db()
    with models.read_tx(conn):
        try:
            job = models.get_job(conn, job_id)
        except models.ValidationError:
            abort(404)
        slices = models.build_view(conn, job)
        voided = conn.execute(
            "SELECT * FROM adjudication WHERE job_id = ? AND active = 0 ORDER BY id",
            (job_id,),
        ).fetchall()
        stats = {
            "total": len(slices),
            "agreed": sum(s["state"] == models.AGREED for s in slices),
            "conflict": sum(s["state"] == models.CONFLICT for s in slices),
            "missing": sum(s["state"] == models.MISSING for s in slices),
            "pending": sum(
                s["state"] == models.CONFLICT and s["result"] is None for s in slices
            ),
            "ready": models.gold_ready(slices),
        }
    return render_template(
        "job.html",
        job=job,
        slices=slices,
        stats=stats,
        voided=voided,
        models=models,
    )


@bp.route("/jobs/<int:job_id>/replace", methods=["POST"])
def replace_table(job_id: int):
    conn = get_db()
    annotator = request.form.get("annotator", "")
    upload = request.files.get("csv_new")
    if not upload or not upload.filename:
        flash("请选择要替换的新 CSV", "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    try:
        expected_a = _int_arg("version_a")
        expected_b = _int_arg("version_b")
        # 文件解析在事务外完成；replace_table 内部原子提交
        new_rows = models.parse_csv_text(models.decode_upload(upload))
        models.replace_table(conn, job_id, annotator, new_rows, expected_a, expected_b)
    except models.StaleVersionError as exc:
        flash(str(exc), "error")
    except models.ValidationError as exc:
        flash(f"新表无效，原标注和裁决均未改动：{exc}", "error")
    except sqlite3.OperationalError:
        flash("数据库繁忙，请稍后重试（未改动任何数据）", "error")
    else:
        flash(f"标注员 {annotator} 的表已更新；原判未变部分的裁决已保留，其余裁决已作废", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>/adjudicate", methods=["POST"])
def adjudicate(job_id: int):
    conn = get_db()
    try:
        start_ms = _int_arg("start_ms")
        end_ms = _int_arg("end_ms")
        label = models.parse_label(request.form.get("label", ""))
        expected_a = _int_arg("version_a")
        expected_b = _int_arg("version_b")
        models.adjudicate(conn, job_id, start_ms, end_ms, label, expected_a, expected_b)
    except models.StaleVersionError as exc:
        flash(str(exc), "error")
    except models.ValidationError as exc:
        flash(f"裁决未提交：{exc}", "error")
    except sqlite3.OperationalError:
        flash("数据库繁忙，请稍后重试（未改动任何数据）", "error")
    else:
        flash(f"已对 [{start_ms}, {end_ms}) 作出裁决：{models.LABEL_CN[label]}", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>/gold.csv")
def gold_download(job_id: int):
    conn = get_db()
    try:
        with models.read_tx(conn):
            job = models.get_job(conn, job_id)
            slices = models.build_view(conn, job)
            body = models.gold_csv(slices)
    except models.ValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    filename = f"gold_job{job_id}_v{job['version_a']}-{job['version_b']}.csv"
    return Response(
        "﻿" + body,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@bp.route("/jobs/demo", methods=["POST"])
def create_demo():
    """用内置示例数据一键建任务，方便打开网页直接试换表与裁决。

    dataset=basic：10000ms，含一致/分歧/缺标（配 samples/a_v*.csv、b_v*.csv 试换表）。
    dataset=full ：12000ms，全段覆盖、恰好两处分歧——两个窗口各裁一处即可
                  下载金标，用于演示并发裁决不丢失（配 samples/full_*.csv）。
    """
    from pathlib import Path

    conn = get_db()
    base = Path(__file__).resolve().parent.parent / "samples"
    if request.form.get("dataset") == "full":
        name, duration, files = "并发演示录音（两处分歧，裁完出金标）", 12000, (
            "full_a_v1.csv",
            "full_b_v1.csv",
        )
    else:
        name, duration, files = "示例录音（可试换表/裁决）", 10000, (
            "a_v1.csv",
            "b_v1.csv",
        )
    try:
        rows_a = models.parse_csv_text((base / files[0]).read_text(encoding="utf-8"))
        rows_b = models.parse_csv_text((base / files[1]).read_text(encoding="utf-8"))
        job_id = models.create_job(conn, name, duration, rows_a, rows_b)
    except (OSError, models.ValidationError) as exc:
        flash(f"示例创建失败：{exc}", "error")
        return redirect(url_for("main.index"))
    return redirect(url_for("main.job_detail", job_id=job_id))
