"""请求负载校验：初始化 JSON 与站表。所有电量必须是非负整数 Wh。"""

from datetime import datetime

HOURS = 24
MAX_WH = 2**63 - 1  # SQLite INTEGER 上限
MAX_ORDERS = 100_000


class PayloadError(ValueError):
    """负载不合法，消息可直接展示给用户。"""


def _check_wh(value, what):
    if isinstance(value, bool) or not isinstance(value, int):
        raise PayloadError(f"{what} 必须是非负整数（Wh）")
    if value < 0:
        raise PayloadError(f"{what} 不能为负")
    if value > MAX_WH:
        raise PayloadError(f"{what} 超出可存储范围")
    return value


def _check_hour_array(arr, what):
    if not isinstance(arr, list) or len(arr) != HOURS:
        raise PayloadError(f"{what} 必须是长度 {HOURS} 的数组（0~23 时）")
    return [_check_wh(v, f"{what}[{i}]") for i, v in enumerate(arr)]


def validate_station(obj):
    """校验 24 小时站表数组，返回 list[int]。"""
    return _check_hour_array(obj, "站表 station")


def validate_init_payload(obj):
    """校验初始化 JSON，返回 (date, station[24], orders[(id, hours, caps)])。

    格式：
      {
        "date": "YYYY-MM-DD",
        "station": [h0, ..., h23],                # 全站各小时抄表量 Wh
        "orders": [
          {"id": "A001",
           "hours": [w0, ..., w23],               # 该单各小时用电量 Wh
           "cap":   [c0, ..., c23]},              # 该单各小时可充上限 Wh
          ...
        ]
      }
    要求：用电量 <= 上限；各小时订单合计 == 站表（旧账须先对平）。
    """
    if not isinstance(obj, dict):
        raise PayloadError("初始化内容必须是 JSON 对象")
    date = obj.get("date")
    if not isinstance(date, str):
        raise PayloadError("缺少 date 字段（YYYY-MM-DD）")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise PayloadError("date 格式应为 YYYY-MM-DD")

    station = validate_station(obj.get("station"))

    orders_obj = obj.get("orders")
    if not isinstance(orders_obj, list):
        raise PayloadError("orders 必须是数组")
    if len(orders_obj) > MAX_ORDERS:
        raise PayloadError(f"订单数量超过上限 {MAX_ORDERS}")

    seen = set()
    orders = []
    sums = [0] * HOURS
    for idx, o in enumerate(orders_obj):
        if not isinstance(o, dict):
            raise PayloadError(f"orders[{idx}] 必须是对象")
        oid = o.get("id")
        if not isinstance(oid, str) or not oid.strip():
            raise PayloadError(f"orders[{idx}].id 缺失或不是字符串")
        oid = oid.strip()
        if len(oid) > 64:
            raise PayloadError(f"订单号过长: {oid[:20]}…")
        if oid in seen:
            raise PayloadError(f"订单号重复: {oid}")
        seen.add(oid)
        hours = _check_hour_array(o.get("hours"), f"订单 {oid} 的 hours")
        caps = _check_hour_array(o.get("cap"), f"订单 {oid} 的 cap")
        for h in range(HOURS):
            if hours[h] > caps[h]:
                raise PayloadError(f"订单 {oid} 第 {h} 时用电量超过可充上限")
            sums[h] += hours[h]
        orders.append((oid, hours, caps))

    for h in range(HOURS):
        if sums[h] != station[h]:
            raise PayloadError(
                f"第 {h} 时订单合计 {sums[h]} Wh 与站表 {station[h]} Wh 不平，"
                "请核对后再初始化"
            )
    return date, station, orders
