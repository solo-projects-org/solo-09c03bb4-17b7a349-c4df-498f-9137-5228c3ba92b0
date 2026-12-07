"""SQLite 数据访问层。单站一天一张账：站表 24 行 + 订单及其 24 小时明细。"""

import os
import sqlite3
from contextlib import contextmanager

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS station_readings (
  hour INTEGER PRIMARY KEY CHECK (hour BETWEEN 0 AND 23),
  wh   INTEGER NOT NULL CHECK (wh >= 0)
);
CREATE TABLE IF NOT EXISTS orders (
  id       TEXT PRIMARY KEY,
  total_wh INTEGER NOT NULL CHECK (total_wh >= 0),
  locked   INTEGER NOT NULL DEFAULT 0,
  version  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS order_hours (
  order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  hour     INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  wh       INTEGER NOT NULL CHECK (wh >= 0),
  cap_wh   INTEGER NOT NULL CHECK (cap_wh >= 0),
  PRIMARY KEY (order_id, hour)
);
CREATE TABLE IF NOT EXISTS events (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      TEXT NOT NULL,
  type    TEXT NOT NULL,
  summary TEXT NOT NULL
);
"""


def init_db(app):
    """建库建表（幂等）。SQLite 文件目录不存在时自动创建。"""
    path = app.config["DB_PATH"]
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.commit()
    finally:
        conn.close()


def get_db():
    """每请求一个连接；isolation_level=None 表示手动控制事务。"""
    if "db" not in g:
        db = sqlite3.connect(
            current_app.config["DB_PATH"], timeout=30, isolation_level=None
        )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 30000")
        g.db = db
    return g.db


@contextmanager
def read_snapshot(db):
    """把一组 SELECT 包在同一个只读事务里。

    连接以 isolation_level=None 打开（自动提交），若逐条 SELECT 读取，
    更正事务可能恰好在两条查询之间提交，使一次展开拿到「新版本号 +
    旧小时用量」之类的拼接快照。只读事务在第一条 SELECT 时确立快照，
    事务内所有读取都来自同一份已提交账目（WAL 下不阻塞写者）。
    """
    db.execute("BEGIN")
    try:
        yield
    except Exception:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def load_summary(db):
    """页面/接口用的总览。未初始化时返回 None。"""
    with read_snapshot(db):
        row = db.execute("SELECT v FROM meta WHERE k = 'date'").fetchone()
        if row is None:
            return None
        station = [0] * 24
        for r in db.execute("SELECT hour, wh FROM station_readings"):
            station[r["hour"]] = r["wh"]
        orders = [
            {
                "id": r["id"],
                "total_wh": r["total_wh"],
                "locked": bool(r["locked"]),
                "version": r["version"],
            }
            for r in db.execute("SELECT * FROM orders ORDER BY id")
        ]
        hour_sums = [0] * 24
        for r in db.execute("SELECT hour, SUM(wh) AS s FROM order_hours GROUP BY hour"):
            hour_sums[r["hour"]] = r["s"]
        events = [
            {"ts": r["ts"], "type": r["type"], "summary": r["summary"]}
            for r in db.execute(
                "SELECT ts, type, summary FROM events ORDER BY id DESC LIMIT 30"
            )
        ]
        return {
            "date": row["v"],
            "station": station,
            "hour_sums": hour_sums,
            "orders": orders,
            "events": events,
        }


def load_order_detail(db, order_id):
    """单个订单的完整明细：版本/锁定状态/24 小时用量/上限必须来自同一
    份已提交快照（见 read_snapshot）。订单不存在返回 None。"""
    with read_snapshot(db):
        row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        hours = [0] * 24
        caps = [0] * 24
        for r in db.execute(
            "SELECT hour, wh, cap_wh FROM order_hours WHERE order_id = ?", (order_id,)
        ):
            hours[r["hour"]] = r["wh"]
            caps[r["hour"]] = r["cap_wh"]
        return {
            "id": row["id"],
            "total_wh": row["total_wh"],
            "locked": bool(row["locked"]),
            "version": row["version"],
            "hours": hours,
            "caps": caps,
        }


def load_all_hours(db):
    """{order_id: (hours[24], caps[24])}，供更正计算用。"""
    result = {}
    for r in db.execute("SELECT order_id, hour, wh, cap_wh FROM order_hours"):
        hours, caps = result.setdefault(r["order_id"], ([0] * 24, [0] * 24))
        hours[r["hour"]] = r["wh"]
        caps[r["hour"]] = r["cap_wh"]
    return result
