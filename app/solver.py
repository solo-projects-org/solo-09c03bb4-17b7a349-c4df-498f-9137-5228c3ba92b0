"""分时用电对平调整求解器。

数学模型
--------
变量 x[o][h] = 调整后订单 o 在小时 h 的用电量（非负整数 Wh）。
约束：
  1) sum_h x[o][h] = 订单 o 当前总电量      —— 每单总电量不变
  2) sum_o x[o][h] = 目标[h]                —— 全站逐小时对平
  3) 0 <= x[o][h] <= cap[o][h]              —— 各小时用电不超可充上限
目标：min  sum |x[o][h] - cur[o][h]|        —— 以当前明细为基准的最小改动

等价变形：令 d+/d- 为每单每小时相对当前明细的增/减量（均非负），则
|Δ| = d+ + d-，问题化为最小费用流：

  min  sum(d+ + d-)
  s.t. sum_h d+[o][h] - sum_h d-[o][h] = 0          （每单总量不变）
       sum_o d+[o][h] - sum_o d-[o][h] = D[h]       （逐小时对平，D=目标-当前合计）
       0 <= d+[o][h] <= cap[o][h] - cur[o][h]
       0 <= d-[o][h] <= cur[o][h]

注意链式搬移（订单 A 把 H1 的电挪到 H2、订单 B 再把 H2 的挪到 H3）可能
不可避免，此时每单位调整成本 > 2，故最小值一般大于 2*sum(正差量)，
必须用最小费用流而非简单最大流求解。

求解分两步：
  1) 纯 Python Dinic 最大流判定可行性并给出缺口（源->盈余小时->订单->
     缺口小时->汇，最大流 == 正差量之和 当且仅当存在可行方案）；
  2) 可行时调用 HiGHS 单纯形解上述 LP。约束矩阵为节点-弧关联矩阵
     （全单模），右端全为整数，故顶点最优解必为整数；解出后仍做完整
     校验（总量/对平/上限/整数性），校验不过按失败处理、沿用旧账。
"""

from collections import deque

HOURS = 24


# ---------------------------------------------------------------------------
# 第一步：最大流可行性判定（纯 Python，无第三方依赖）
# ---------------------------------------------------------------------------

class _Edge:
    __slots__ = ("to", "rev", "cap")

    def __init__(self, to, rev, cap):
        self.to = to
        self.rev = rev
        self.cap = cap


class _Dinic:
    """Dinic 最大流。网络最深路径为 源->小时->订单->小时->汇，递归增广
    深度不超过 5，安全。"""

    def __init__(self, n):
        self.g = [[] for _ in range(n)]

    def add_edge(self, fr, to, cap):
        fwd = _Edge(to, len(self.g[to]), cap)
        bwd = _Edge(fr, len(self.g[fr]), 0)
        self.g[fr].append(fwd)
        self.g[to].append(bwd)
        return fwd

    def max_flow(self, s, t):
        flow = 0
        n = len(self.g)
        g = self.g
        INF = 1 << 62
        while True:
            level = [-1] * n
            level[s] = 0
            q = deque([s])
            while q:
                v = q.popleft()
                lv = level[v] + 1
                for e in g[v]:
                    if e.cap and level[e.to] < 0:
                        level[e.to] = lv
                        q.append(e.to)
            if level[t] < 0:
                return flow
            it = [0] * n

            def dfs(v, f):
                if v == t:
                    return f
                gv = g[v]
                while it[v] < len(gv):
                    e = gv[it[v]]
                    if e.cap and level[e.to] == level[v] + 1:
                        d = dfs(e.to, f if f < e.cap else e.cap)
                        if d:
                            e.cap -= d
                            g[e.to][e.rev].cap += d
                            return d
                    it[v] += 1
                return 0

            while True:
                pushed = dfs(s, INF)
                if not pushed:
                    break
                flow += pushed


def hour_deltas(current, target):
    """各小时差量 D[h] = 目标[h] - 当前逐小时合计[h]。"""
    cur_sums = [0] * HOURS
    for row in current:
        for h in range(HOURS):
            cur_sums[h] += row[h]
    return [target[h] - cur_sums[h] for h in range(HOURS)]


def max_transferable(current, caps, target):
    """返回 (need, achieved)：need 为各小时正差量之和（即必须搬入缺口小时
    的电量），achieved 为受上限约束下实际最多可搬移的电量。
    achieved == need 当且仅当存在可行对平方案。"""
    n_orders = len(current)
    delta = hour_deltas(current, target)
    need = sum(d for d in delta if d > 0)
    if need == 0:
        return (0, 0)

    SRC, SNK = 0, 1
    hour_node = [2 + h for h in range(HOURS)]
    order_node = [2 + HOURS + i for i in range(n_orders)]
    din = _Dinic(2 + HOURS + n_orders)
    for h in range(HOURS):
        if delta[h] < 0:
            din.add_edge(SRC, hour_node[h], -delta[h])
        elif delta[h] > 0:
            din.add_edge(hour_node[h], SNK, delta[h])
    for i in range(n_orders):
        o = order_node[i]
        row_c = current[i]
        row_cap = caps[i]
        for h in range(HOURS):
            if row_c[h] > 0:
                din.add_edge(hour_node[h], o, row_c[h])       # 可减少量
            if row_cap[h] > row_c[h]:
                din.add_edge(o, hour_node[h], row_cap[h] - row_c[h])  # 可增加量
    return (need, din.max_flow(SRC, SNK))


# ---------------------------------------------------------------------------
# 第二步：最小费用流 LP（HiGHS 单纯形，整数顶点解）
# ---------------------------------------------------------------------------

def solve_adjustment(current, caps, target):
    """求最小改动调整方案。

    参数（仅包含参与调整的订单，即未锁定订单）：
      current: list[list[int]]  每单 24 小时当前用电量 (Wh)
      caps:    list[list[int]]  每单 24 小时可充上限 (Wh)
      target:  list[int]        调整目标：新站表扣除锁定订单贡献后的
                                24 小时剩余量 (Wh)

    返回 (changes, objective, shortfall)：
      可行时 changes = [(order_pos, hour, old_wh, new_wh), ...]（仅变化的
      格子，按订单、小时排序），objective = 各单各小时改动量绝对值之和
      （最小值），shortfall = 0。
      无解时 changes = None，shortfall = 缺口电量 (Wh)。

    前置条件：sum(target) == 所有参与订单的总电量之和（调用方校验）。
    求解结果异常（LP 数值问题等）时抛出 RuntimeError，调用方按失败处理。
    """
    need, achieved = max_transferable(current, caps, target)
    if achieved < need:
        return (None, 0, need - achieved)
    if need == 0:
        return ([], 0, 0)

    from scipy.optimize import linprog
    from scipy.sparse import coo_matrix

    n = len(current)
    # 变量：d+[i][h]（仅 cap>cur 的格子）、d-[i][h]（仅 cur>0 的格子）
    plus_id, minus_id = {}, {}
    bounds = []
    for i in range(n):
        for h in range(HOURS):
            slack = caps[i][h] - current[i][h]
            if slack > 0:
                plus_id[(i, h)] = len(plus_id)
                bounds.append((0, slack))
    n_plus = len(plus_id)
    for i in range(n):
        for h in range(HOURS):
            if current[i][h] > 0:
                minus_id[(i, h)] = len(minus_id) + n_plus
                bounds.append((0, current[i][h]))
    nvars = n_plus + len(minus_id)

    # 等式约束：n 行订单平衡 + 24 行小时平衡
    rows, cols, data = [], [], []
    rhs = [0] * (n + HOURS)
    for (i, h), v in plus_id.items():
        rows.append(i); cols.append(v); data.append(1.0)        # 订单行
        rows.append(n + h); cols.append(v); data.append(1.0)    # 小时行
    for (i, h), v in minus_id.items():
        rows.append(i); cols.append(v); data.append(-1.0)
        rows.append(n + h); cols.append(v); data.append(-1.0)
    delta = hour_deltas(current, target)
    for h in range(HOURS):
        rhs[n + h] = float(delta[h])
    a_eq = coo_matrix(
        (data, (rows, cols)), shape=(n + HOURS, nvars)
    ).tocsr()

    res = linprog(
        [1.0] * nvars, A_eq=a_eq, b_eq=rhs, bounds=bounds, method="highs-ds"
    )
    if res.status == 2:
        return (None, 0, 1)  # LP 判不可行（与最大流结论不一致时的兜底）
    if res.status != 0:
        raise RuntimeError(f"LP 求解失败 (status={res.status}): {res.message}")

    # 取解、取整、完整校验
    x = res.x
    new_rows = [row[:] for row in current]
    for (i, h), v in plus_id.items():
        val = x[v]
        if val > 1e-6:
            new_rows[i][h] += int(round(val))
    for (i, h), v in minus_id.items():
        val = x[v]
        if val > 1e-6:
            new_rows[i][h] -= int(round(val))

    changes = []
    objective = 0
    for i in range(n):
        if sum(new_rows[i]) != sum(current[i]):
            raise RuntimeError("LP 解校验失败：订单总电量发生变化")
        for h in range(HOURS):
            nv = new_rows[i][h]
            if not 0 <= nv <= caps[i][h]:
                raise RuntimeError("LP 解校验失败：越界或超上限")
            diff = nv - current[i][h]
            if diff:
                changes.append((i, h, current[i][h], nv))
                objective += abs(diff)
    for h in range(HOURS):
        if sum(new_rows[i][h] for i in range(n)) != target[h]:
            raise RuntimeError("LP 解校验失败：逐小时未对平")
    changes.sort()
    return (changes, objective, 0)
