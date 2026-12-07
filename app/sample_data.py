"""样例数据与演示用扰动新表生成（确定性随机，便于复现）。"""

import random

HOURS = 24
SAMPLE_SEED = 20261206
SAMPLE_DATE = "2026-12-06"


def build_sample(n_orders=200, seed=SAMPLE_SEED, date=SAMPLE_DATE):
    """生成一份自洽的初始化 JSON：站表 = 订单逐小时合计，用电 <= 上限。

    每单模拟一次充电行为：从某个小时开始连续充 1~5 小时，
    每小时 3~30 kWh，上限再留 0~20 kWh 余量。
    """
    rng = random.Random(seed)
    orders = []
    for i in range(n_orders):
        oid = f"EV{date.replace('-', '')}-{i + 1:04d}"
        start = rng.randrange(0, HOURS)
        duration = rng.randrange(1, 6)
        hours = [0] * HOURS
        caps = [0] * HOURS
        for k in range(duration):
            h = (start + k) % HOURS
            wh = rng.randrange(3_000, 30_001)
            hours[h] = wh
            caps[h] = wh + rng.randrange(0, 20_001)
        orders.append({"id": oid, "hours": hours, "cap": caps})
    station = [0] * HOURS
    for o in orders:
        for h in range(HOURS):
            station[h] += o["hours"][h]
    return {"date": date, "station": station, "orders": orders}


def suggest_correction(orders_hours, seed=None, n_shifts=40):
    """在当前明细基础上做若干次合法搬移，返回对应的「新站表」数组。

    orders_hours: [(order_id, hours[24], caps[24]), ...]（可变的副本）
    每次搬移保持该单总量与各小时上限约束，因此生成的新表必然可解。
    """
    rng = random.Random(seed)
    movable_orders = [o for o in orders_hours if any(o[1])]
    station = [0] * HOURS
    for _oid, hours, _caps in orders_hours:
        for h in range(HOURS):
            station[h] += hours[h]
    for _ in range(n_shifts):
        if not movable_orders:
            break
        _oid, hours, caps = rng.choice(movable_orders)
        src = [h for h in range(HOURS) if hours[h] > 0]
        dst = [h for h in range(HOURS) if caps[h] > hours[h]]
        if not src or not dst:
            continue
        h1, h2 = rng.choice(src), rng.choice(dst)
        if h1 == h2:
            continue
        amt = rng.randrange(1, min(hours[h1], caps[h2] - hours[h2]) + 1)
        hours[h1] -= amt
        hours[h2] += amt
        station[h1] -= amt
        station[h2] += amt
    return station
