# 交付说明

## 本轮修复：订单展开明细的快照一致性与锁定竞态

针对题目描述的现象（旧列表展开明细时，另一页已锁定而按钮仍写「锁定」；
另一页更正后展开明细显示新用量、点锁定却因提交旧版本被拒；展开版本/状态/
用量/上限可能不属同一份账目；收起后迟到响应重开明细；同单出现多份明细），
本轮在**不改变 SQLite 数据结构、不改变 `/api/lock`、`/api/unlock` 契约、
保留 Docker Compose** 的前提下，修了后端一处读一致性缺口并重写了前端
展开/锁定流程。

### 根因

1. **前端动作绑定了列表旧快照**：列表行的锁定按钮闭包使用首次
   `/api/state` 渲染时的 `o.locked / o.version`；而展开面板的数据来自
   新的 `GET /api/orders/<id>`。于是面板显示另一页造成的新状态/新用量，
   按钮文案与提交版本却仍是旧列表的。
2. **后端明细读取非单快照**：`load_order_detail` 以自动提交连接逐条执行
   `SELECT orders` 与 `SELECT order_hours`，更正事务可能恰好提交在两条
   查询之间，返回「新版本号 + 旧小时用量」之类的拼接明细。实测旧读法在
   40 轮交替更正 + 6 读线程、2128 次读取中出现 **22 个拼接快照**。
3. **前端缺少请求代际与面板注册表**：在途点击/快速收起时无令牌校验，
   重复点击会发多个明细请求并插入多条 `.detail-row`；迟到响应无条件
   插入 DOM，可把已收起的面板重新打开。
4. **409 仅有 `alert`**，没有面板内「重新核对」入口与持久提示，也未把
   服务器当前锁定状态带回前端。

### 改动清单

| 文件 | 改动 |
| --- | --- |
| `app/db.py` | 新增 `read_snapshot()` 只读事务上下文；`load_summary`、`load_order_detail` 的全部读取包在一个 `BEGIN…COMMIT` 中，一次展开的版本/锁定/24h 用量/上限必来自同一份已提交快照（WAL 快照不阻塞写者）。 |
| `app/web.py` | 锁定版本冲突的 409 响应在原 `message/version` 基础上增加当前 `locked`；路径、请求体、状态码与既有测试契约不变。 |
| `app/static/app.js` | 重写展开/锁定前端（见下「前端语义」）；所有动态文本 HTML 转义；`refreshState` 捕获网络异常；切回标签页（`focus`/`visibilitychange`）自动刷新列表与日志，但不替换已展开快照。 |
| `app/templates/index.html` | 订单区新增 `#orders-msg`（`role=status`  aria-live）反馈行、两标签页演示说明与「在新标签页打开本页」链接；静态资源引用加 `?v=20261207` 防旧缓存。 |
| `app/static/style.css` | 新增 `.detail-panel / .detail-head / .detail-notice(stale|error|ok) / .btn-detail[aria-expanded] / .demo-link` 等样式。 |
| `tests/test_detail_snapshot.py` | **新增 4 项回归测试**：更正后明细为完整新快照；409 体携带当前 `locked` 且旧版解锁同样被拒；读事务调用序列（两条 SELECT 间无 COMMIT）；16 轮交替更正 × 4 读线程的交错一致性压测。 |
| `README.md` | 更新网页使用说明、并发与事务章节、目录结构。 |

`Dockerfile`、`docker-compose.yml`、`requirements.txt`、求解器、校验、
样例数据与既有 32 项测试均未改动。

### 前端语义（逐条对应验收要求）

- **同一份账目**：每次展开只消费一个 `GET /api/orders/<id>` 的完整响应
  作为不可变快照 `entry.snapshot`；后端保证该响应是单一提交快照，与更正
  交错时旧完整快照或新完整快照都合法。
- **按钮按所见状态、提交所见版本**：展开面板内的「锁定/解锁」按钮文案
  与动作方向严格取自 `snapshot.locked`，请求体 `version` 严格取自
  `snapshot.version`；列表行锁定按钮在该单明细展开期间镜像同一快照
  （文案、禁用态、title），未展开时才使用最近一次 `/api/state` 概要。
- **同一单只一份明细**：`detailEntries` 以订单号为键，面板行带
  `data-order-id`；列表重渲染后由 `reconcileOpenDetails()` 按条目重新
  挂回，每单至多一条 `.detail-row`；A、B 等不同订单可各开一份。
- **收起后迟到响应不重开**：每个条目有 `seq` 代际令牌；收起即删除条目并
  递增令牌，`loadDetail` 响应回来时校验「条目仍是同一对象且 seq 未变」，
  否则直接丢弃；锁定写响应在途时收起同样不触碰旧面板，仅补一次
  `refreshState()` 同步列表与日志。
- **变更提示重核、保留状态与日志**：409 时面板内出现琥珀色
  「请重新核对…」横幅（含服务器当前版本）与订单区红色提示，并提供
  「重新核对明细」按钮重新取最新完整快照；被拒提交不写库，服务器锁定
  状态不变；随后 `refreshState()` 重绘列表徽章与操作日志（日志由
  SQLite `events` 表保留，初始化也不清日志）。用新版本锁定成功后，
  以响应回显更新 `locked`（锁定不递增版本），面板变绿并显示「已锁定/
  解锁」，日志新增锁定记录。
- **两标签页演示**：页面本身即支持双标签；订单区提供新开标签链接；
  切回标签页自动刷新总览与日志。已展开面板不会被后台刷新悄悄换成新
  快照——是否重核由用户通过「重新核对」决定，符合「一次展开一份账目」。

## 实测结果

环境：Python 3.11.2 虚拟环境（`/tmp/billing-venv`，按
`requirements.txt` 安装 flask 3.1.3 / scipy 1.17.1 / gunicorn 23.0.0 /
pytest 9.2）；Node v22.23.4；另下载 Chrome for Testing 138 与
Debian bookworm 依赖库到 `/tmp` 做真实浏览器验证。

1. **全量测试**：`python -m pytest tests/ -q` →
   **36 passed**（原 32 项 + 新增 4 项），约 5 s。
2. **后端快照竞态对照**（临时脚本，未入库）：
   - 旧的无事务读法（Monkeypatch 回旧函数）：40 轮 S0↔S1 交替更正、
     6 个读线程，**2128 次明细读取中 22 次拼接快照**
     （如 `version=2` 却返回 A 的旧用量 `[10,0,0]`，应为 `[8,2,0]`）；
   - 修复后的事务读法同负载：**1944 次读取 0 拼接**；
   - 新增 pytest 竞态用例在修复代码下稳定通过。
3. **前端场景 harness（jsdom 24 加载真实 `index.html` 与真实
   `app.js`，驱动真实 gunicorn + SQLite，脚本在 `/tmp/jsdomverify/`，
   未入库）**：7 组场景 **56 项断言全部通过**，包括：
   - 另一页先锁定 → 展开面板与行按钮均显示「解锁」→ 解锁请求携带
     `version=1` → 服务端解锁、日志新增；
   - 展开后 API 更正 → 面板点锁定提交 v1 → 409 重核横幅 →
     重新核对显示 v2 用量 `[8,2,0]`、上限 `[20,20,0]` → v2 锁定成功，
     409 后锁定状态与更正日志均保留；
   - 用路由门控延迟 `/api/orders/A` 1.8 s：加载中收起 → 迟到响应后
     明细行数为 0；重新展开正常且仅 1 份；
   - 反复展开/收起同单只留一份；A/B 各一份互不干扰；
   - 两个 jsdom 页面模拟两标签：标签 B 网页「试算→确认入仓」，
     标签 A 走完 409→重核→锁定，全站逐小时对平、双方日志齐全、
     无页面 JS 错误；
   - 未展开时点行内锁定遇更正 → 409 提示并自动展开最新 v2 明细；
   - 锁定请求在途时收起 → 迟到写响应不重开面板，服务端锁定生效，
     列表按钮经后台刷新同步为「解锁」。
4. **真实 Chromium（Playwright + Chrome for Testing 138，
   `/tmp/pwverify/browser_scenarios.mjs`，脚本未入库）**：
   4 组浏览器场景 **15 项断言全部通过、0 页面错误**；关键截图存于
   `/tmp/verify/shots/`（`02-stale-409.png` 为 409 重核态：琥珀提示、
   v1 旧用量网格、红色订单区消息；`03-locked-v2.png` 为 v2 新用量
   锁定成功态；`04-collapsed-late-response.png` 证明迟到响应后无面板；
   `05-tabB-corrected.png` / `06-tabA-locked.png` 为双标签流程）。
   截图中中文显示为方块仅因该精简容器未安装 CJK 字体，DOM 文本断言
   全部通过；应用本身字体栈含「PingFang SC / Microsoft YaHei /
   Noto Sans CJK SC」，在常规桌面/镜像环境正常。
5. **Docker 启动命令实测**：用 `requirements.txt` 同版本 gunicorn 以
   Dockerfile 中完全相同的参数
   `gunicorn --workers 1 --threads 8 --bind 0.0.0.0:8000 "app.web:create_app()"`
   启动成功（gthread worker），`GET /` 200、`/static/app.js?v=...`
   200、初始化/状态/明细 API 正常；上述 jsdom 与 Playwright 验证即跑在
   该 gunicorn 进程上。`docker-compose.yml` 已用 YAML 解析校验
   （服务 `web`、`8080:8000`、卷 `billing-data:/data`）。

## 未完成项 / 说明

- **本环境没有 Docker CLI 与 `/var/run/docker.sock`，未实际执行
  `docker compose up --build`**；但 Compose/Dockerfile 未改动，启动命令
  已用同版本 gunicorn 实测，依赖均为有 wheel 的已发布版本
  （flask 3.1.3 / scipy 1.17.1 / gunicorn 23.0.0；镜像基础
  `python:3.12-slim`，本机验证用 Python 3.11）。评估环境可直接
  `docker compose up --build` 复验。
- 浏览器自动化与 jsdom 验证脚本、下载的 Chrome/依赖库均放在 `/tmp`
  （验证工具与运行时，不进入仓库、不增加评估依赖）；仓库内新增的
  自动化只有纯 Python 的 `tests/test_detail_snapshot.py`，
  `pytest tests/` 全绿。
- 沿用既有边界：重新初始化覆盖当日账目但保留操作日志；未做登录鉴权与
  操作人字段（内网工具假设）；调整明细网页最多渲染前 1000 行
  （接口返回全量）；未做多日账管理。
- 工作区 git 索引在任务开始时即为「全部文件暂存删除、工作区文件未跟踪」
  的归档状态，本轮未改动 git 索引、未创建提交；所有修改均落在
  `/workspace` 工作树中。
