"""求解器单元测试：正确性、最优性（与暴力枚举对照）、无解识别、性能。"""
import itertools
import random
import sys, os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.solver import solve_adjustment, max_transferable, HOURS


def apply_changes(current, changes):
    new = [row[:] for row in current]
    for i, h, old, nw in changes:
        assert new[i][h] == old
        new[i][h] = nw
    return new


def check_solution(current, caps, target, changes, objective):
    """验证方案满足全部约束、目标值真实，且不小于理论下界 2P。"""
    new = apply_changes(current, changes)
    for i, row in enumerate(new):
        assert sum(row) == sum(current[i]), "每单总电量必须不变"
        for h in range(HOURS):
            assert 0 <= row[h] <= caps[i][h], "不能为负且不能超上限"
            assert isinstance(row[h], int)
    for h in range(HOURS):
        assert sum(row[h] for row in new) == target[h], "逐小时必须对平"
    cur_sums = [sum(row[h] for row in current) for h in range(HOURS)]
    need = sum(max(0, target[h] - cur_sums[h]) for h in range(HOURS))
    real_obj = sum(
        abs(new[i][h] - current[i][h])
        for i in range(len(current)) for h in range(HOURS)
    )
    assert real_obj == objective, "上报目标值必须等于真实改动量"
    assert objective >= 2 * need, "目标值不得小于理论下界 2P"
    assert objective % 2 == 0


def test_no_change_needed():
    cur = [[10, 5, 0] + [0] * 21, [0, 7, 3] + [0] * 21]
    caps = [[20] * 24, [20] * 24]
    target = [10, 12, 3] + [0] * 21
    changes, obj, short = solve_adjustment(cur, caps, target)
    assert changes == [] and obj == 0 and short == 0


def test_simple_shift():
    cur = [[10, 0] + [0] * 22]
    caps = [[20, 20] + [0] * 22]
    target = [4, 6] + [0] * 22
    changes, obj, short = solve_adjustment(cur, caps, target)
    assert short == 0
    check_solution(cur, caps, target, changes, obj)
    assert obj == 12  # 6 Wh 直接搬移，双向各计 6


def test_chain_shift_costs_more():
    """链式搬移：A 只能 H0->H1，B 只能 H1->H2，目标 H0-1/H2+1。
    必须搬 2 次，最小改动量 = 4 > 2P = 2。"""
    cur = [[2, 0, 0] + [0] * 21, [0, 1, 0] + [0] * 21]
    caps = [[2, 2, 0] + [0] * 21, [0, 2, 2] + [0] * 21]
    target = [1, 1, 1] + [0] * 21
    changes, obj, short = solve_adjustment(cur, caps, target)
    assert short == 0
    check_solution(cur, caps, target, changes, obj)
    assert obj == 4


def test_infeasible_by_cap():
    cur = [[10, 0] + [0] * 22]
    caps = [[20, 3] + [0] * 22]  # 第 1 小时上限 3，装不下
    target = [4, 6] + [0] * 22
    changes, obj, short = solve_adjustment(cur, caps, target)
    assert changes is None and short > 0


def test_infeasible_when_nothing_movable():
    cur = [[10, 0] + [0] * 22]
    caps = [[10, 0] + [0] * 22]  # 没有任何余量
    target = [8, 2] + [0] * 22
    changes, obj, short = solve_adjustment(cur, caps, target)
    assert changes is None and short == 2


def test_max_transferable():
    cur = [[10, 0] + [0] * 22]
    caps = [[20, 3] + [0] * 22]
    target = [4, 6] + [0] * 22
    need, achieved = max_transferable(cur, caps, target)
    assert need == 6 and achieved == 3


def brute_force_best(current, caps, target, active_hours):
    """2 单小 case 暴力枚举：枚举第 0 单各小时取值，第 1 单由列和决定。"""
    best = None
    ranges = [range(0, caps[0][h] + 1) for h in active_hours]
    for combo in itertools.product(*ranges):
        if sum(combo) != sum(current[0]):
            continue
        row0 = [0] * HOURS
        for h, v in zip(active_hours, combo):
            row0[h] = v
        row1 = [target[h] - row0[h] for h in range(HOURS)]
        if sum(row1) != sum(current[1]):
            continue
        if any(row1[h] < 0 or row1[h] > caps[1][h] for h in range(HOURS)):
            continue
        obj = sum(
            abs(row0[h] - current[0][h]) + abs(row1[h] - current[1][h])
            for h in range(HOURS)
        )
        if best is None or obj < best:
            best = obj
    return best


def test_against_brute_force():
    rng = random.Random(42)
    hours = [0, 1, 2]
    for _ in range(300):
        cur, caps = [], []
        for _o in range(2):
            row = [0] * HOURS
            cap = [0] * HOURS
            for h in hours:
                cap[h] = rng.randrange(0, 5)
                row[h] = rng.randrange(0, cap[h] + 1)
            cur.append(row)
            caps.append(cap)
        target = [0] * HOURS
        for h in hours:
            target[h] = cur[0][h] + cur[1][h]
        # 随机扰动 target（保持总量）
        for _ in range(3):
            a, b = rng.choice(hours), rng.choice(hours)
            if target[a] > 0:
                target[a] -= 1
                target[b] += 1
        changes, obj, short = solve_adjustment(cur, caps, target)
        best = brute_force_best(cur, caps, target, hours)
        if best is None:
            assert changes is None, "暴力无解时求解器必须报无解"
        else:
            assert changes is not None, "暴力有解时求解器必须给出方案"
            assert obj == best, f"目标值必须等于暴力最优 {best}，得到 {obj}"
            check_solution(cur, caps, target, changes, obj)


def random_feasible_case(rng, n_orders):
    cur, caps = [], []
    for _ in range(n_orders):
        row = [0] * HOURS
        cap = [0] * HOURS
        start = rng.randrange(0, HOURS)
        for k in range(rng.randrange(1, 6)):
            h = (start + k) % HOURS
            cap[h] = rng.randrange(5_000, 50_001)
            row[h] = rng.randrange(0, cap[h] + 1)
        cur.append(row)
        caps.append(cap)
    # 在副本上做合法搬移，以其逐小时合计为一定可行的目标表
    pert = [row[:] for row in cur]
    for _ in range(n_orders // 2 + 1):
        o = rng.randrange(n_orders)
        movable = [h for h in range(HOURS) if pert[o][h] > 0]
        growable = [h for h in range(HOURS) if caps[o][h] > pert[o][h]]
        if not movable or not growable:
            continue
        h1, h2 = rng.choice(movable), rng.choice(growable)
        if h1 == h2:
            continue
        amt = rng.randrange(1, min(pert[o][h1], caps[o][h2] - pert[o][h2]) + 1)
        pert[o][h1] -= amt
        pert[o][h2] += amt
    target = [sum(row[h] for row in pert) for h in range(HOURS)]
    return cur, caps, target


def test_random_large_cases():
    rng = random.Random(7)
    for n in (1, 5, 50, 200):
        cur, caps, target = random_feasible_case(rng, n)
        changes, obj, short = solve_adjustment(cur, caps, target)
        assert changes is not None
        check_solution(cur, caps, target, changes, obj)


def test_performance_hundreds_of_orders():
    rng = random.Random(2026)
    cur, caps, target = random_feasible_case(rng, 500)
    t0 = time.perf_counter()
    changes, obj, short = solve_adjustment(cur, caps, target)
    elapsed = time.perf_counter() - t0
    assert changes is not None
    check_solution(cur, caps, target, changes, obj)
    assert elapsed < 5.0, f"500 单求解耗时 {elapsed:.3f}s，超限"
    print(f"\n500 单求解耗时 {elapsed*1000:.1f} ms，调整格子数 {len(changes)}")
