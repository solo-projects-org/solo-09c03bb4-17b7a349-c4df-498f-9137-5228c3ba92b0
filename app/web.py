"""Flask 应用：充电站单日账单的分时抄表更正、订单锁定与对平入仓。"""

import os
import sqlite3
import threading
from datetime import datetime

from flask import Flask, g, jsonify, render_template, request

from . import sample_data
from .db import get_db, init_db, load_all_hours, load_order_detail, load_summary
from .solver import solve_adjustment
from .validation import PayloadError, validate_init_payload, validate_station

# 所有写操作（初始化/更正/锁定）共用一把锁串行执行：
# 并发提交等价于按某种顺序依次执行，锁定与更正同时到达时结果仍一致。
WRITE_LOCK = threading.Lock()

HOURS = 24


def create_app(config=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = os.environ.get(
        "DB_PATH", os.path.join(os.getcwd(), "data", "billing.db")
    )
    if config:
        app.config.update(config)
    init_db(app)

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def err(status, message):
        return jsonify({"error": message}), status

    def now_str():
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def log_event(db, type_, summary):
        db.execute(
            "INSERT INTO events (ts, type, summary) VALUES (?, ?, ?)",
            (now_str(), type_, summary),
        )

    def json_body():
        body = request.get_json(silent=True)
        if body is None:
            raise PayloadError("请求体必须是 JSON")
        return body

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------

    @app.get("/")
    def index():
        return render_template("index.html")

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    @app.get("/api/state")
    def api_state():
        summary = load_summary(get_db())
        if summary is None:
            return jsonify({"initialized": False})
        summary["initialized"] = True
        summary["total_wh"] = sum(o["total_wh"] for o in summary["orders"])
        return jsonify(summary)

    @app.get("/api/orders/<order_id>")
    def api_order(order_id):
        detail = load_order_detail(get_db(), order_id)
        if detail is None:
            return err(404, f"订单不存在: {order_id}")
        return jsonify(detail)

    @app.get("/api/sample")
    def api_sample():
        n = request.args.get("n", default=200, type=int) or 200
        n = max(1, min(n, 2000))
        return jsonify(sample_data.build_sample(n))

    @app.get("/api/suggest_correction")
    def api_suggest_correction():
        """演示辅助：基于当前未锁定订单生成一张必然可解的扰动新表。"""
        db = get_db()
        summary = load_summary(db)
        if summary is None:
            return err(400, "尚未初始化，请先上传初始化 JSON")
        hours_map = load_all_hours(db)
        mutable = [
            (o["id"], hours_map[o["id"]][0][:], hours_map[o["id"]][1][:])
            for o in summary["orders"]
            if not o["locked"]
        ]
        station = sample_data.suggest_correction(mutable)
        # 锁定订单的贡献加回去（mutable 只含未锁定，station 目前只合计了它们）
        locked_sums = [0] * HOURS
        for o in summary["orders"]:
            if o["locked"]:
                oh = hours_map[o["id"]][0]
                for h in range(HOURS):
                    locked_sums[h] += oh[h]
        station = [station[h] + locked_sums[h] for h in range(HOURS)]
        return jsonify({"station": station})

    # ------------------------------------------------------------------
    # 初始化（整份覆盖）
    # ------------------------------------------------------------------

    @app.post("/api/init")
    def api_init():
        try:
            date, station, orders = validate_init_payload(json_body())
        except PayloadError as e:
            return err(400, str(e))
        with WRITE_LOCK:
            db = get_db()
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM order_hours")
                db.execute("DELETE FROM orders")
                db.execute("DELETE FROM station_readings")
                db.execute("DELETE FROM meta")
                db.execute("INSERT INTO meta (k, v) VALUES ('date', ?)", (date,))
                db.executemany(
                    "INSERT INTO station_readings (hour, wh) VALUES (?, ?)",
                    [(h, station[h]) for h in range(HOURS)],
                )
                db.executemany(
                    "INSERT INTO orders (id, total_wh) VALUES (?, ?)",
                    [(oid, sum(hours)) for oid, hours, _caps in orders],
                )
                db.executemany(
                    "INSERT INTO order_hours (order_id, hour, wh, cap_wh)"
                    " VALUES (?, ?, ?, ?)",
                    [
                        (oid, h, hours[h], caps[h])
                        for oid, hours, caps in orders
                        for h in range(HOURS)
                    ],
                )
                log_event(
                    db,
                    "init",
                    f"初始化 {date}：{len(orders)} 单，"
                    f"总电量 {sum(station)} Wh（旧账已覆盖）",
                )
                db.execute("COMMIT")
            except Exception as e:
                db.execute("ROLLBACK")
                return err(500, f"初始化保存失败，未改动任何数据: {e}")
        return jsonify({"ok": True, "date": date, "orders": len(orders)})

    # ------------------------------------------------------------------
    # 锁定 / 解锁（乐观并发：须带上所见版本）
    # ------------------------------------------------------------------

    def set_lock(locked):
        try:
            body = json_body()
        except PayloadError as e:
            return err(400, str(e))
        oid = body.get("order_id")
        ver = body.get("version")
        if not isinstance(oid, str) or isinstance(ver, bool) or not isinstance(ver, int):
            return err(400, "参数应为 {order_id: 字符串, version: 整数}")
        with WRITE_LOCK:
            db = get_db()
            row = db.execute(
                "SELECT id, locked, version FROM orders WHERE id = ?", (oid,)
            ).fetchone()
            if row is None:
                return err(404, f"订单不存在: {oid}")
            if row["version"] != ver:
                return (
                    jsonify(
                        {
                            "error": "stale_version",
                            "message": "该订单明细已变更（期间可能发生过更正），"
                            "请重新核对后再锁定",
                            "version": row["version"],
                            "locked": bool(row["locked"]),
                        }
                    ),
                    409,
                )
            if bool(row["locked"]) != locked:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "UPDATE orders SET locked = ? WHERE id = ?",
                        (1 if locked else 0, oid),
                    )
                    log_event(db, "lock" if locked else "unlock",
                              f"{'锁定' if locked else '解锁'}订单 {oid}")
                    db.execute("COMMIT")
                except Exception as e:
                    db.execute("ROLLBACK")
                    return err(500, f"保存失败: {e}")
        return jsonify({"ok": True, "id": oid, "locked": locked, "version": ver})

    @app.post("/api/lock")
    def api_lock():
        return set_lock(True)

    @app.post("/api/unlock")
    def api_unlock():
        return set_lock(False)

    # ------------------------------------------------------------------
    # 站表更正：试算（apply=false）或入仓（apply=true）
    # ------------------------------------------------------------------

    @app.post("/api/correct")
    def api_correct():
        try:
            body = json_body()
            station_new = validate_station(body.get("station"))
        except PayloadError as e:
            return err(400, str(e))
        apply = bool(body.get("apply"))

        with WRITE_LOCK:
            db = get_db()
            summary = load_summary(db)
            if summary is None:
                return err(400, "尚未初始化，请先上传初始化 JSON")
            hours_map = load_all_hours(db)

            total_all = sum(o["total_wh"] for o in summary["orders"])
            total_new = sum(station_new)
            if total_new != total_all:
                return jsonify(
                    {
                        "feasible": False,
                        "applied": False,
                        "reason": f"新站表总电量 {total_new} Wh 与全部订单总电量 "
                        f"{total_all} Wh 不一致，无法对平；已沿用旧账",
                    }
                )

            locked_sums = [0] * HOURS
            un_ids, un_hours, un_caps = [], [], []
            for o in summary["orders"]:
                hours, caps = hours_map[o["id"]]
                if o["locked"]:
                    for h in range(HOURS):
                        locked_sums[h] += hours[h]
                else:
                    un_ids.append(o["id"])
                    un_hours.append(hours)
                    un_caps.append(caps)

            residual = [station_new[h] - locked_sums[h] for h in range(HOURS)]
            for h in range(HOURS):
                if residual[h] < 0:
                    return jsonify(
                        {
                            "feasible": False,
                            "applied": False,
                            "reason": f"第 {h} 时新表抄表量 {station_new[h]} Wh 小于"
                            f"已锁定订单合计 {locked_sums[h]} Wh，无法对平；已沿用旧账",
                        }
                    )

            try:
                changes, objective, shortfall = solve_adjustment(
                    un_hours, un_caps, residual
                )
            except RuntimeError as e:
                return err(500, f"求解失败，已沿用旧账: {e}")

            if changes is None:
                return jsonify(
                    {
                        "feasible": False,
                        "applied": False,
                        "reason": "受可充上限与锁定订单约束，逐小时对平存在"
                        f" {shortfall} Wh 缺口，无解；已沿用旧账",
                    }
                )

            change_list = [
                {
                    "order_id": un_ids[i],
                    "hour": h,
                    "old": old,
                    "new": new,
                }
                for (i, h, old, new) in changes
            ]
            changed_ids = sorted({c["order_id"] for c in change_list})
            result = {
                "feasible": True,
                "applied": False,
                "objective": objective,
                "changed_orders": len(changed_ids),
                "changes": change_list,
                "station": station_new,
            }

            if apply:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.executemany(
                        "UPDATE station_readings SET wh = ? WHERE hour = ?",
                        [(station_new[h], h) for h in range(HOURS)],
                    )
                    db.executemany(
                        "UPDATE order_hours SET wh = ?"
                        " WHERE order_id = ? AND hour = ?",
                        [
                            (c["new"], c["order_id"], c["hour"])
                            for c in change_list
                        ],
                    )
                    db.executemany(
                        "UPDATE orders SET version = version + 1 WHERE id = ?",
                        [(oid,) for oid in changed_ids],
                    )
                    log_event(
                        db,
                        "correct",
                        f"站表更正入仓：调整 {len(changed_ids)} 单、"
                        f"{len(change_list)} 个小时格子，"
                        f"总改动量 {objective} Wh",
                    )
                    db.execute("COMMIT")
                except Exception as e:
                    db.execute("ROLLBACK")
                    return err(500, f"保存失败，已沿用旧账: {e}")
                result["applied"] = True

        return jsonify(result)

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000, threaded=True)
