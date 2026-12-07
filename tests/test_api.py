"""API 端到端测试：初始化、更正对平、锁定乐观并发、原子性、并发、性能。"""
import sqlite3
import sys, os
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.web import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app({"DB_PATH": str(tmp_path / "test.db"), "TESTING": True})
    with app.test_client() as c:
        yield c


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


def init_small(client):
    r = client.post("/api/init", json=small_payload())
    assert r.status_code == 200, r.get_json()


def state(client):
    return client.get("/api/state").get_json()


def order(client, oid):
    return client.get(f"/api/orders/{oid}").get_json()


# ---------------------------------------------------------------------------
# 初始化
# ---------------------------------------------------------------------------

def test_init_and_state_consistent(client):
    init_small(client)
    st = state(client)
    assert st["initialized"] and st["date"] == "2026-12-06"
    assert st["station"] == st["hour_sums"]
    assert st["total_wh"] == 15
    assert {o["id"] for o in st["orders"]} == {"A", "B"}


def test_not_initialized(client):
    assert client.get("/api/state").get_json() == {"initialized": False}
    r = client.post("/api/correct", json={"station": [0] * 24})
    assert r.status_code == 400


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda p: p["station"].pop(), "长度"),
        (lambda p: p["station"].__setitem__(0, -1), "不能为负"),
        (lambda p: p["station"].__setitem__(0, 1.5), "非负整数"),
        (lambda p: p["station"].__setitem__(0, True), "非负整数"),
        (lambda p: p.update(date="06/12/2026"), "YYYY-MM-DD"),
        (lambda p: p["orders"].append(p["orders"][0]), "重复"),
        (lambda p: p["orders"][0]["hours"].__setitem__(0, 25), "超过可充上限"),
        (lambda p: p["station"].__setitem__(0, 11), "不平"),
    ],
)
def test_init_validation(client, mutate, needle):
    p = small_payload()
    mutate(p)
    r = client.post("/api/init", json=p)
    assert r.status_code == 400
    assert needle in r.get_json()["error"]
    assert state(client)["initialized"] is False


def test_sample_endpoint_self_consistent(client):
    p = client.get("/api/sample?n=120").get_json()
    assert len(p["orders"]) == 120
    sums = [0] * 24
    for o in p["orders"]:
        for h in range(24):
            assert 0 <= o["hours"][h] <= o["cap"][h]
            sums[h] += o["hours"][h]
    assert sums == p["station"]
    r = client.post("/api/init", json=p)
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# 更正：试算与入仓
# ---------------------------------------------------------------------------

def test_correct_preview_then_apply(client):
    init_small(client)
    new_station = [8, 5, 2] + [0] * 21

    before = state(client)
    r = client.post("/api/correct", json={"station": new_station, "apply": False})
    assert r.status_code == 200
    data = r.get_json()
    assert data["feasible"] and not data["applied"]
    assert data["objective"] == 8  # A: H0->H1 移 2；B: H1->H2 移 2
    assert state(client) == before, "试算不得改动任何数据"

    r = client.post("/api/correct", json={"station": new_station, "apply": True})
    data = r.get_json()
    assert data["feasible"] and data["applied"] and data["objective"] == 8
    st = state(client)
    assert st["station"] == new_station == st["hour_sums"], "入仓后须逐小时对平"
    a, b = order(client, "A"), order(client, "B")
    assert a["hours"][:3] == [8, 2, 0] and b["hours"][:3] == [0, 3, 2]
    assert a["total_wh"] == 10 and b["total_wh"] == 5, "每单总电量不变"
    assert a["version"] == 2 and b["version"] == 2, "被调整订单版本应 +1"


def test_correct_total_mismatch_keeps_old(client):
    init_small(client)
    before = state(client)
    bad = [10, 5, 1] + [0] * 21  # 总量 16 != 15
    r = client.post("/api/correct", json={"station": bad, "apply": True})
    data = r.get_json()
    assert not data["feasible"] and not data["applied"]
    assert "不一致" in data["reason"]
    assert state(client) == before, "无解必须沿用旧账"


def test_correct_infeasible_by_caps_keeps_old(client):
    init_small(client)
    before = state(client)
    impossible = [0, 0, 15] + [0] * 21  # H2 上限合计只有 10
    r = client.post("/api/correct", json={"station": impossible, "apply": True})
    data = r.get_json()
    assert not data["feasible"] and "缺口" in data["reason"]
    assert state(client) == before


def test_correct_noop_when_identical(client):
    init_small(client)
    same = small_payload()["station"]
    r = client.post("/api/correct", json={"station": same, "apply": True})
    data = r.get_json()
    assert data["feasible"] and data["objective"] == 0 and data["changes"] == []
    assert state(client)["station"] == same


# ---------------------------------------------------------------------------
# 锁定
# ---------------------------------------------------------------------------

def test_lock_and_unlock(client):
    init_small(client)
    r = client.post("/api/lock", json={"order_id": "A", "version": 1})
    assert r.status_code == 200 and r.get_json()["locked"]
    assert order(client, "A")["locked"]
    # 重复锁定幂等
    assert client.post("/api/lock", json={"order_id": "A", "version": 1}).status_code == 200
    r = client.post("/api/unlock", json={"order_id": "A", "version": 1})
    assert r.status_code == 200 and not r.get_json()["locked"]


def test_lock_unknown_order(client):
    init_small(client)
    assert client.post("/api/lock", json={"order_id": "ZZ", "version": 1}).status_code == 404


def test_lock_stale_version_rejected(client):
    """更正改变了明细 => 旧版本锁定必须 409，重新核对（取新版本）后才行。"""
    init_small(client)
    new_station = [8, 5, 2] + [0] * 21
    client.post("/api/correct", json={"station": new_station, "apply": True})

    r = client.post("/api/lock", json={"order_id": "A", "version": 1})
    assert r.status_code == 409
    assert "重新核对" in r.get_json()["message"]
    assert not order(client, "A")["locked"], "版本不符不得锁定"

    v = order(client, "A")["version"]
    r = client.post("/api/lock", json={"order_id": "A", "version": v})
    assert r.status_code == 200 and order(client, "A")["locked"]


def test_locked_order_preserved_in_correction(client):
    """锁定 A 后更正：A 明细原样保留，对平只靠 B。"""
    init_small(client)
    client.post("/api/lock", json={"order_id": "A", "version": 1})
    new_station = [10, 3, 2] + [0] * 21  # 只需 B: H1->H2 移 2
    r = client.post("/api/correct", json={"station": new_station, "apply": True})
    data = r.get_json()
    assert data["feasible"] and data["applied"]
    assert order(client, "A")["hours"][:3] == [10, 0, 0], "锁定订单必须保留原明细"
    assert order(client, "A")["version"] == 1, "锁定订单版本不变"
    assert order(client, "B")["hours"][:3] == [0, 3, 2]
    assert state(client)["hour_sums"] == new_station


def test_correction_blocked_when_locked_make_it_impossible(client):
    """A 锁定后，新表第 0 时低于 A 的用电量 => 无解，沿用旧账。"""
    init_small(client)
    client.post("/api/lock", json={"order_id": "A", "version": 1})
    before = state(client)
    new_station = [8, 5, 2] + [0] * 21
    r = client.post("/api/correct", json={"station": new_station, "apply": True})
    assert not r.get_json()["feasible"]
    assert state(client) == before


# ---------------------------------------------------------------------------
# 原子性：保存中途失败 => 全部回滚
# ---------------------------------------------------------------------------

def test_correction_rolls_back_on_save_failure(client, monkeypatch):
    init_small(client)
    before = state(client)
    new_station = [8, 5, 2] + [0] * 21

    import app.web as web

    real_get_db = web.get_db

    class FlakyConn:
        """写入 events 表时模拟磁盘故障，其余语句正常。"""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO events" in sql:
                raise sqlite3.OperationalError("模拟磁盘故障")
            return self._real.execute(sql, *args, **kwargs)

        def executemany(self, *args, **kwargs):
            return self._real.executemany(*args, **kwargs)

    monkeypatch.setattr(web, "get_db", lambda: FlakyConn(real_get_db()))
    r = client.post("/api/correct", json={"station": new_station, "apply": True})
    assert r.status_code == 500
    assert "沿用旧账" in r.get_json()["error"]
    monkeypatch.undo()
    assert state(client) == before, "保存失败必须完整回滚、沿用旧账"


# ---------------------------------------------------------------------------
# 并发：锁定与更正同时提交
# ---------------------------------------------------------------------------

def test_concurrent_lock_and_correct(tmp_path):
    """锁定与更正并发提交：无论谁先谁后，最终账目必须自洽，
    且已锁定订单保留原明细。"""
    app = create_app({"DB_PATH": str(tmp_path / "conc.db"), "TESTING": True})
    payload = None
    with app.test_client() as c:
        p = c.get("/api/sample?n=80").get_json()
        assert c.post("/api/init", json=p).status_code == 200
        payload = p
        target = c.get("/api/suggest_correction").get_json()["station"]
        orig_hours = {o["id"]: o["hours"] for o in payload["orders"]}
        versions = {o["id"]: 1 for o in state(c)["orders"]}

    victim = payload["orders"][0]["id"]
    results = {}

    def do_lock():
        with app.test_client() as c:
            r = c.post("/api/lock", json={"order_id": victim, "version": 1})
            results["lock"] = r.status_code

    def do_correct():
        with app.test_client() as c:
            r = c.post("/api/correct", json={"station": target, "apply": True})
            results["correct"] = r.get_json()["applied"]

    threads = [threading.Thread(target=do_lock), threading.Thread(target=do_correct)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with app.test_client() as c:
        st = state(c)
        assert st["station"] == st["hour_sums"], "任何交错下账都必须对平"
        detail = order(c, victim)
        if detail["locked"]:
            assert detail["hours"] == orig_hours[victim], (
                "已锁定订单必须保留原明细"
            )
        # 总电量守恒
        assert sum(o["total_wh"] for o in st["orders"]) == sum(st["station"])


# ---------------------------------------------------------------------------
# 性能：数百单规模
# ---------------------------------------------------------------------------

def test_performance_500_orders_end_to_end(tmp_path):
    app = create_app({"DB_PATH": str(tmp_path / "perf.db"), "TESTING": True})
    with app.test_client() as c:
        t0 = time.perf_counter()
        p = c.get("/api/sample?n=500").get_json()
        assert c.post("/api/init", json=p).status_code == 200
        target = c.get("/api/suggest_correction").get_json()["station"]
        r = c.post("/api/correct", json={"station": target, "apply": True})
        elapsed = time.perf_counter() - t0
        data = r.get_json()
        assert data["feasible"] and data["applied"]
        st = state(c)
        assert st["station"] == st["hour_sums"] == target
        # 目标值与返回明细一致
        assert data["objective"] == sum(
            abs(ch["new"] - ch["old"]) for ch in data["changes"]
        )
        print(f"\n500 单 初始化+建议+更正入仓 共耗时 {elapsed:.2f}s，"
              f"调整 {data['changed_orders']} 单，改动量 {data['objective']} Wh")
        assert elapsed < 15.0
