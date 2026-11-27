"""SQLite 连接管理与建表。

表结构见 SCHEMA，核心表：
- job           一次校对任务（一段录音），含时长与两侧标注版本号
- annotation    标注区间（按 job + 标注员 A/B + 版本）
- adjudication  审核员裁决（区间 + 裁决时的双侧原判快照，支持作废标记）

连接约定（并发安全的关键）：
- ``isolation_level = None``：关闭 Python 层的隐式事务，读语句自动提交，
  写操作一律由 models 层的 ``BEGIN IMMEDIATE`` 显式事务包裹（见 models.write_tx），
  保证「读-校验-改-写」是一个原子单元，不会出现两个请求各读旧快照再互相覆盖。
- ``busy_timeout``：写锁被占用时最多等待 5 秒。单个写事务只做内存计算和
  几次 SQL 写入（毫秒级），因此并发提交表现为短暂排队，而不是
  「database is locked」错误或静默丢数据。
- 数据库文件处于 WAL 模式（见 SCHEMA）：只读快照不阻塞写，写也不阻塞读，
  换表重算期间其他页面照常打开、其他录音照常保存裁决。
"""
from __future__ import annotations

import sqlite3

from flask import Flask, current_app, g

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS job (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    duration_ms     INTEGER NOT NULL,                  -- 录音毫秒时长（全段 [0, duration_ms)）
    version_a       INTEGER NOT NULL DEFAULT 0,        -- A 侧当前表版本
    version_b       INTEGER NOT NULL DEFAULT 0,        -- B 侧当前表版本
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS annotation (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job(id),
    annotator   TEXT NOT NULL CHECK (annotator IN ('A', 'B')),
    version     INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    label       TEXT NOT NULL CHECK (label IN ('voice', 'silence')),
    UNIQUE (job_id, annotator, version, start_ms, end_ms)
);
CREATE INDEX IF NOT EXISTS idx_annotation_lookup
    ON annotation (job_id, annotator, version);

CREATE TABLE IF NOT EXISTS adjudication (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job(id),
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    label       TEXT NOT NULL CHECK (label IN ('voice', 'silence')),
    -- 裁决时该区间上 A/B 两侧的原始标签（缺标的一侧为 NULL），作为保留裁决的比对依据
    basis_a     TEXT,
    basis_b     TEXT,
    active      INTEGER NOT NULL DEFAULT 1,            -- 1 有效；0 已作废（永不恢复）
    void_reason TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_adjudication_job ON adjudication (job_id, active);
"""

# 写锁等待上限：单个写事务都是毫秒级，5 秒足够排队；超时说明系统异常繁忙
BUSY_TIMEOUT_MS = 5000


def connect(database_path: str) -> sqlite3.Connection:
    """建立按本项目约定配置的连接（路由与测试共用同一套参数）。"""
    conn = sqlite3.connect(
        database_path,
        detect_types=sqlite3.PARSE_DECLTYPES,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    # 关闭隐式事务：写操作由 models.write_tx 用 BEGIN IMMEDIATE 显式开启，
    # 避免「SELECT 自动提交、DML 才开事务」造成的读-改-写断裂。
    conn.isolation_level = None
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        conn = get_db()
        conn.executescript(SCHEMA)
        conn.commit()
