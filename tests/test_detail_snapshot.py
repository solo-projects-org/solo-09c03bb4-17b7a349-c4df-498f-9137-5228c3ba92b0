"""展开明细的快照一致性回归测试。

对应前端缺陷修复：
- /api/orders/<id> 的版本/锁定状态/24 小时用量/上限必须来自同一份已提交
  账目（读事务内一次性读取），更正与明细读取交错时只可能返回完整的
  旧快照或完整的新快照，不得返回跨版本拼接的数据；
- 锁定版本冲突 409 响应需带上服务器当前 locked，供界面提示与同步。
"""
import os
import sqlite3
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db as dbmod
from app.web import create_app


def small_payload():
    """两单三小时的微型账：A 可 H0<->H1，B 可 H1<->H2。"""
    h1 = [10, 0, 0] + [0] * 21
    c1 = [20, 20, 0] + [0] * 21
    h2 = [0, 5, 0] + [0] * 21
    c2 = [0, 10, 10] + [0] * 21
    return {
        "date": "2026-12-06",
        "station": [10, 5, 0] + [0] * 21,
        "orders": [
            {"id": "A", "hours": h1, "cap": c1},
            {"id": "B", "hours": h2, "cap": c2},
        ],
    }


STATION_V1 = [10, 5, 0] + [0] * 21  # 初始账
STATION_V2 = [8, 5, 2] + [0] * 21  # 入仓后 A=[8,2,0], B=[0,3,2]


@pytest.fixture()
def app_client(tmp_path):
    app = create_app({"DB_PATH": str(tmp_path / "snap.db"), "TESTING": True})
    with app.test_client() as c:
        assert c.post("/api/init", json=small_payload()).status_code == 200
        yield app, c


def detail(c, oid="A"):
    r = c.get(f"/api/orders/{oid}")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_detail_after_correction_is_one_complete_snapshot(app_client):
    _app, c = app_client
    r = c.post("/api/correct", json={"station": STATION_V2, "apply": True})
    assert r.status_code == 200 and r.get_json()["applied"]

    d = detail(c)
    assert d["id"] == "A"
    assert d["version"] == 2
    assert d["locked"] is False
    assert d["total_wh"] == 10
    assert d["hours"][:3] == [8, 2, 0]
    assert d["caps"][:3] == [20, 20, 0]  # 上限不被更正改动，仍随同一行读出
    assert sum(d["hours"]) == d["total_wh"]


def test_lock_conflict_body_reports_current_lock_state(app_client):
    _app, c = app_client
    c.post("/api/correct", json={"station": STATION_V2, "apply": True})
    assert c.post("/api/lock", json={"order_id": "A", "version": 2}).status_code == 200

    # 拿着更正前的 v1 去锁定：409，并告知当前版本与当前锁定状态（另一页已锁）
    r = c.post("/api/lock", json={"order_id": "A", "version": 1})
    assert r.status_code == 409
    body = r.get_json()
    assert "重新核对" in body["message"]
    assert body["version"] == 2
    assert body["locked"] is True

    # 旧版本解锁同样被拒，且不得改变锁定状态
    r = c.post("/api/unlock", json={"order_id": "A", "version": 1})
    assert r.status_code == 409
    assert detail(c)["locked"] is True

    # 用所见的新版本解锁成功
    r = c.post("/api/unlock", json={"order_id": "A", "version": 2})
    assert r.status_code == 200 and r.get_json()["locked"] is False


class _SpyConn:
    """记录 execute 调用序列的连接代理。"""

    def __init__(self, real):
        self._real = real
        self.calls = []

    def execute(self, sql, *args, **kwargs):
        self.calls.append(" ".join(str(sql).split()))
        return self._real.execute(sql, *args, **kwargs)


def test_load_order_detail_wraps_reads_in_one_transaction(tmp_path):
    db_path = tmp_path / "tx.db"
    app = create_app({"DB_PATH": str(db_path), "TESTING": True})
    with app.test_client() as c:
        assert c.post("/api/init", json=small_payload()).status_code == 200

    raw = sqlite3.connect(str(db_path), isolation_level=None)
    raw.row_factory = sqlite3.Row
    spy = _SpyConn(raw)
    try:
        d = dbmod.load_order_detail(spy, "A")
        assert d["version"] == 1 and d["hours"][0] == 10
        assert spy.calls[0].upper().startswith("BEGIN")
        assert spy.calls[-1].upper() == "COMMIT"
        # orders 行与 order_hours 读取之间不得提交，确保同一快照
        mid = [sql.upper() for sql in spy.calls]
        select_orders = next(i for i, s in enumerate(mid) if s.startswith("SELECT * FROM ORDERS"))
        select_hours = next(i for i, s in enumerate(mid) if "FROM ORDER_HOURS" in s)
        assert select_orders < select_hours
        assert not any(
            "COMMIT" in s or "ROLLBACK" in s for s in mid[select_orders:select_hours]
        )
    finally:
        raw.close()


def test_detail_reads_stay_consistent_under_interleaved_corrections(tmp_path):
    """更正与明细读取交错：每次读到的 (version, hours) 必须是某个完整已提交
    快照，而不是两条 SELECT 之间被更正切开的拼接结果。"""
    db_path = tmp_path / "race.db"
    app = create_app({"DB_PATH": str(db_path), "TESTING": True})
    with app.test_client() as c:
        assert c.post("/api/init", json=small_payload()).status_code == 200

    expected_hours = {1: [10, 0, 0] + [0] * 21}
    stop = threading.Event()
    errors = []
    checks = {"n": 0}
    lock = threading.Lock()

    def reader():
        try:
            while not stop.is_set():
                with app.test_client() as c:
                    d = c.get("/api/orders/A").get_json()
                checks["n"] += 1
                assert d["id"] == "A"
                # 结构自洽
                assert sum(d["hours"]) == 10
                assert all(0 <= h <= cap for h, cap in zip(d["hours"], d["caps"]))
                with lock:
                    want = expected_hours.get(d["version"])
                if want is not None:
                    # 版本与该版本下的完整用量必须严格对应（防拼接快照）
                    assert d["hours"] == want, (
                        f"version={d['version']} hours={d['hours'][:3]} "
                        f"expected={want[:3]}"
                    )
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in readers:
        t.start()

    try:
        with app.test_client() as c:
            station = STATION_V2
            for i in range(16):
                r = c.post(
                    "/api/correct", json={"station": station, "apply": True}
                )
                assert r.status_code == 200 and r.get_json()["applied"]
                d = c.get("/api/orders/A").get_json()
                expected_hours[d["version"]] = d["hours"]
                station = STATION_V1 if station == STATION_V2 else STATION_V2
                time.sleep(0.002)
    finally:
        stop.set()
        for t in readers:
            t.join(timeout=10)

    assert not errors, errors[:1]
    assert checks["n"] > 50, checks
    # 版本随每次交替更正递增，且两种完整形态都被读到过
    assert set(expected_hours[1][:3]) == {10, 0}
    assert any(v >= 16 for v in expected_hours)
