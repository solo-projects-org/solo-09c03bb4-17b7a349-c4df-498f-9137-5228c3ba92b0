/* 充电站日账单更正台前端逻辑 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const fmt = (n) => Number(n).toLocaleString("zh-CN");

function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

let stateCache = null; // 最近一次 /api/state 的结果（列表总览，可能晚于某次展开）
const stateOrderById = new Map(); // orderId -> 最新列表概要 {id,locked,version,...}
const orderRowEls = new Map(); // orderId -> 当前列表行 <tr>（每次渲染重建）

/*
 * 展开明细的唯一事实来源是一次 GET /api/orders/<id> 返回的完整快照：
 * 版本号、锁定状态、24 小时用量与上限必须来自同一份已提交账目。
 *
 * 不变量：
 *  - 每个订单至多一个明细条目（detailEntries）和一条 .detail-row；
 *  - 锁定/解锁始终按该展开快照显示的状态进行，并提交快照里的 version，
 *    绝不使用列表行里可能更旧的 o.version；
 *  - 每次请求带 seq 令牌；收起（或重新加载）后，迟到的响应因令牌/条目
 *    失配而被丢弃，不能把已收起的明细重新打开。
 */
const detailEntries = new Map(); // orderId -> entry
let detailSeq = 0;

async function api(path, options = {}) {
  const res = await fetch(path, options);
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    /* 非 JSON 响应 */
  }
  return { status: res.status, data };
}

function postJSON(path, payload) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

function setMsg(el, text, kind) {
  el.textContent = text || "";
  el.className = "msg " + (kind || "");
}

function setOrdersMsg(text, kind) {
  const el = $("#orders-msg");
  if (el) setMsg(el, text, kind);
}

/* ------------------------------------------------------------------ */
/* 状态渲染                                                            */
/* ------------------------------------------------------------------ */

async function refreshState() {
  // 后台刷新失败（网络抖动等）不应让点击处理变成未处理拒绝；
  // 保留当前画面，下一次操作或切回标签页时会再刷新。
  try {
    const { data } = await api("/api/state");
    stateCache = data;
    renderState(data);
  } catch (e) {
    console.warn("刷新总览状态失败：", e);
  }
}

function renderState(st) {
  const initialized = st && st.initialized;
  $("#state-empty").hidden = !!initialized;
  $("#state-body").hidden = !initialized;
  $("#state-date").textContent = initialized ? st.date : "";
  $("#order-count").textContent = initialized ? st.orders.length : 0;

  if (initialized) {
    const head = $("#station-head");
    const rowS = $("#station-row");
    const rowC = $("#hoursum-row");
    head.innerHTML = "<th class='l'>小时</th>";
    rowS.innerHTML = "<td class='l'><b>站表抄表</b></td>";
    rowC.innerHTML = "<td class='l'><b>订单合计</b></td>";
    for (let h = 0; h < 24; h++) {
      head.innerHTML += `<th>${h}</th>`;
      rowS.innerHTML += `<td>${fmt(st.station[h])}</td>`;
      rowC.innerHTML += `<td>${fmt(st.hour_sums[h])}</td>`;
    }
    head.innerHTML += "<th>合计</th>";
    rowS.innerHTML += `<td><b>${fmt(st.station.reduce((a, b) => a + b, 0))}</b></td>`;
    rowC.innerHTML += `<td><b>${fmt(st.hour_sums.reduce((a, b) => a + b, 0))}</b></td>`;
    $("#total-wh").textContent = fmt(st.total_wh);
    const balanced = st.station.every((v, h) => v === st.hour_sums[h]);
    $("#balance-state").innerHTML = balanced
      ? "<span style='color:var(--ok)'>站表与订单逐小时对平 ✓</span>"
      : "<span style='color:var(--danger)'>站表与订单不平！</span>";
    renderOrders(st.orders);
    renderEvents(st.events);
  } else {
    detailEntries.clear(); // 账目被重置：所有展开条目随之失效
    orderRowEls.clear();
    stateOrderById.clear();
    $("#orders-body").innerHTML = "";
    $("#events-list").innerHTML = "";
  }
}

function renderOrders(orders) {
  const body = $("#orders-body");
  body.innerHTML = "";
  orderRowEls.clear();
  stateOrderById.clear();
  for (const o of orders) {
    stateOrderById.set(o.id, o);
    const tr = document.createElement("tr");
    tr.dataset.orderId = o.id;
    if (o.locked) tr.className = "locked-row";
    tr.innerHTML =
      `<td class="l">${escapeHtml(o.id)}</td>` +
      `<td>${fmt(o.total_wh)}</td>` +
      `<td><span class="badge ${o.locked ? "locked" : "open"}">` +
      `${o.locked ? "已锁定" : "未锁定"}</span></td>` +
      `<td>v${o.version}</td>` +
      `<td class="ops-cell"></td>`;
    const ops = tr.lastElementChild;

    const btnDetail = document.createElement("button");
    btnDetail.type = "button";
    btnDetail.className = "small btn-detail";
    btnDetail.dataset.action = "detail";
    btnDetail.textContent = "明细";
    btnDetail.setAttribute("aria-expanded", "false");
    btnDetail.title = "展开/收起该订单的完整明细";
    btnDetail.addEventListener("click", () => toggleDetail(o.id));
    ops.appendChild(btnDetail);
    ops.appendChild(document.createTextNode(" "));

    const btnLock = document.createElement("button");
    btnLock.type = "button";
    btnLock.className = "small btn-row-lock";
    btnLock.dataset.action = "row-lock";
    btnLock.addEventListener("click", () => onRowLockClick(o.id));
    ops.appendChild(btnLock);

    body.appendChild(tr);
    orderRowEls.set(o.id, tr);
    syncRowLockButton(o.id);
  }
  // 列表重渲染会清掉旧明细行：把仍打开的展开面板按其快照重新挂回，
  // 每个订单依旧只有一份明细。
  reconcileOpenDetails();
}

/* ------------------------------------------------------------------ */
/* 展开明细：快照条目、生命周期与竞态防护                                */
/* ------------------------------------------------------------------ */

function attachPanel(entry) {
  const trd = document.createElement("tr");
  trd.className = "detail-row";
  trd.dataset.orderId = entry.id;
  const td = document.createElement("td");
  td.colSpan = 5;
  const box = document.createElement("div");
  box.className = "detail-panel";
  td.appendChild(box);
  trd.appendChild(td);
  entry.panel = trd;
  entry.bodyEl = box;
  const row = orderRowEls.get(entry.id);
  if (row && row.parentElement) {
    row.after(trd);
  } else {
    $("#orders-body").appendChild(trd);
  }
  return trd;
}

function toggleDetail(id) {
  if (detailEntries.has(id)) {
    closeDetail(id); // 再次点击 = 收起
    return;
  }
  const entry = {
    id,
    seq: 0, // 每次请求/收起都递增；旧响应凭此判废
    status: "loading", // loading | ready | error
    snapshot: null, // 本次展开所见的完整快照（不可变，直到“重新核对”）
    notice: null, // {tone: 'stale'|'error'|'ok', text}
    busy: false, // 锁定/解锁请求进行中
    panel: null,
    bodyEl: null,
  };
  detailEntries.set(id, entry);
  attachPanel(entry);
  paintEntry(entry);
  syncDetailToggleButton(id);
  loadDetail(entry);
}

function closeDetail(id) {
  const entry = detailEntries.get(id);
  if (!entry) return;
  entry.seq += 1; // 使在途的明细响应失效
  detailEntries.delete(id);
  if (entry.panel) entry.panel.remove();
  syncDetailToggleButton(id);
  syncRowLockButton(id);
}

async function loadDetail(entry) {
  const seq = ++entry.seq;
  entry.status = "loading";
  entry.notice = null;
  paintEntry(entry);

  let res;
  try {
    res = await api("/api/orders/" + encodeURIComponent(entry.id));
  } catch (e) {
    res = { status: 0, data: null };
  }

  // 收起后迟到、被更新的一次加载取代、或条目已被重置：一律不得渲染。
  if (detailEntries.get(entry.id) !== entry || entry.seq !== seq) return;

  if (res.status === 200 && res.data && res.data.id === entry.id) {
    entry.snapshot = res.data; // 完整一致的一份已提交账目
    entry.status = "ready";
  } else {
    entry.status = "error";
    entry.notice = {
      tone: "error",
      text:
        res.status === 404
          ? `订单不存在：${entry.id}`
          : "获取订单明细失败，请检查服务后重试",
    };
  }
  paintEntry(entry);
  syncRowLockButton(entry.id);
  syncDetailToggleButton(entry.id);
}

function reloadDetail(entry) {
  if (entry.busy) return;
  loadDetail(entry); // 新令牌；旧响应自动作废，取一份最新完整明细
}

function noticeHtml(notice) {
  if (!notice || !notice.text) return "";
  const tone =
    notice.tone === "stale" ? "stale" : notice.tone === "ok" ? "ok" : "error";
  const icon = tone === "stale" ? "⚠" : tone === "ok" ? "✓" : "✕";
  const reloadBtn =
    tone === "stale"
      ? `<button type="button" class="small btn-reload-inline" data-action="reload-detail">重新核对明细</button>`
      : "";
  return (
    `<div class="detail-notice ${tone}" role="alert">` +
    `<span class="notice-icon" aria-hidden="true">${icon}</span>` +
    `<span class="notice-text">${escapeHtml(notice.text)}</span>` +
    reloadBtn +
    `</div>`
  );
}

function paintEntry(entry) {
  const box = entry.bodyEl;
  if (!box) return;

  if (entry.status === "loading") {
    box.innerHTML =
      `<div class="detail-head">` +
      `<div class="hint">正在加载订单 <b>${escapeHtml(entry.id)}</b> 的完整明细` +
      `（版本 · 锁定状态 · 24 小时用量与上限）…</div>` +
      `<div class="detail-actions">` +
      `<button type="button" class="small" data-action="collapse-detail">收起明细</button>` +
      `</div></div><div class="detail-loading" aria-live="polite">加载中…</div>`;
    wirePanelButtons(entry);
    return;
  }

  if (entry.status === "error" || !entry.snapshot) {
    box.innerHTML =
      `<div class="detail-head"><div class="hint">订单 <b>${escapeHtml(entry.id)}</b></div>` +
      `<div class="detail-actions">` +
      `<button type="button" class="small btn-reload" data-action="reload-detail">重试加载</button>` +
      `<button type="button" class="small" data-action="collapse-detail">收起明细</button>` +
      `</div></div>` +
      noticeHtml(entry.notice || { tone: "error", text: "获取明细失败" }) +
      `<div class="hint">未取得该单的完整明细，因此没有提交任何锁定/解锁操作。</div>`;
    wirePanelButtons(entry);
    return;
  }

  const d = entry.snapshot;
  const lockText = d.locked ? "解锁" : "锁定";
  let html =
    `<div class="detail-head">` +
    `<div class="detail-summary hint">` +
    `订单 <b>${escapeHtml(d.id)}</b> · 明细版本 <b class="ver-tag">v${d.version}</b> · ` +
    `状态 <span class="badge ${d.locked ? "locked" : "open"}">` +
    `${d.locked ? "已锁定" : "未锁定"}</span> · 总电量 ${fmt(d.total_wh)} Wh` +
    `<span class="snapshot-note">（本面板的版本/状态/用量/上限取自同一份已提交账目）</span>` +
    `</div>` +
    `<div class="detail-actions">` +
    `<button type="button" class="small btn-reload" data-action="reload-detail"${entry.busy ? " disabled" : ""}>重新核对</button>` +
    `<button type="button" class="small primary btn-panel-lock" data-action="panel-lock"${entry.busy ? " disabled" : ""}>` +
    `${entry.busy ? "提交中…" : lockText}</button>` +
    `<button type="button" class="small" data-action="collapse-detail">收起明细</button>` +
    `</div></div>` +
    noticeHtml(entry.notice) +
    `<table class="grid detail-grid"><thead><tr><th class="l">小时</th>`;
  for (let h = 0; h < 24; h++) html += `<th>${h}</th>`;
  html += `</tr></thead><tbody><tr><td class="l"><b>用电</b></td>`;
  for (let h = 0; h < 24; h++) html += `<td>${fmt(d.hours[h])}</td>`;
  html += `</tr><tr><td class="l"><b>上限</b></td>`;
  for (let h = 0; h < 24; h++) html += `<td>${fmt(d.caps[h])}</td>`;
  html += `</tr></tbody></table>`;
  box.innerHTML = html;
  wirePanelButtons(entry);
}

function wirePanelButtons(entry) {
  const box = entry.bodyEl;
  if (!box) return;
  box.querySelectorAll('[data-action="collapse-detail"]').forEach((b) => {
    b.addEventListener("click", () => closeDetail(entry.id));
  });
  box.querySelectorAll('[data-action="reload-detail"]').forEach((b) => {
    b.addEventListener("click", () => reloadDetail(entry));
  });
  const lockBtn = box.querySelector('[data-action="panel-lock"]');
  if (lockBtn) lockBtn.addEventListener("click", () => submitLock(entry));
}

function reconcileOpenDetails() {
  for (const entry of detailEntries.values()) {
    attachPanel(entry); // 列表重渲染后旧行已随 innerHTML 移除，重新挂接
    paintEntry(entry);
    syncRowLockButton(entry.id);
  }
}

function syncDetailToggleButton(id) {
  const tr = orderRowEls.get(id);
  const btn = tr && tr.querySelector(".btn-detail");
  if (btn) btn.setAttribute("aria-expanded", detailEntries.has(id) ? "true" : "false");
}

/* 列表行上的锁定按钮：明细展开时镜像展开快照的状态与版本；
 * 未展开时使用最近一次 /api/state 的列表概要。 */
function syncRowLockButton(id) {
  const tr = orderRowEls.get(id);
  if (!tr) return;
  const btn = tr.querySelector(".btn-row-lock");
  syncDetailToggleButton(id);
  if (!btn) return;
  const entry = detailEntries.get(id);
  if (entry) {
    if (entry.status === "ready" && entry.snapshot) {
      btn.textContent = entry.snapshot.locked ? "解锁" : "锁定";
      btn.disabled = entry.busy;
      btn.title = `按展开明细 v${entry.snapshot.version} 显示的状态提交${
        entry.snapshot.locked ? "解锁" : "锁定"
      }`;
    } else if (entry.status === "loading") {
      btn.textContent = "明细加载中…";
      btn.disabled = true;
      btn.title = "正在加载该订单的完整明细";
    } else {
      btn.textContent = "重试明细";
      btn.disabled = entry.busy;
      btn.title = "明细加载失败，点击重新加载";
    }
    return;
  }
  const o = stateOrderById.get(id);
  btn.textContent = o && o.locked ? "解锁" : "锁定";
  btn.disabled = false;
  btn.title = "";
}

function onRowLockClick(id) {
  const entry = detailEntries.get(id);
  if (entry) {
    if (entry.status === "ready") return submitLock(entry);
    if (entry.status === "error") return reloadDetail(entry);
    return; // loading 中按钮已禁用
  }
  const o = stateOrderById.get(id);
  if (!o) return;
  toggleLock(id, o.locked, o.version);
}

/* ------------------------------------------------------------------ */
/* 锁定 / 解锁：提交展开快照所见版本                                    */
/* ------------------------------------------------------------------ */

async function submitLock(entry) {
  if (entry.busy || entry.status !== "ready" || !entry.snapshot) return;
  const snap = entry.snapshot;
  const willLock = !snap.locked; // 动作方向严格按面板所显示的状态

  entry.busy = true;
  entry.notice = null;
  paintEntry(entry);
  syncRowLockButton(entry.id);

  let res;
  try {
    res = await postJSON(willLock ? "/api/lock" : "/api/unlock", {
      order_id: snap.id,
      version: snap.version, // 提交“所见明细版本”，而非列表缓存版本
    });
  } catch (e) {
    res = { status: 0, data: null };
  }

  entry.busy = false;
  // 请求期间用户可能已收起（或已重新展开）：不得再操作旧面板；
  // 但写请求可能已在服务端生效，仍刷新一次列表与日志以保持全局一致。
  if (detailEntries.get(entry.id) !== entry) {
    refreshState();
    return;
  }

  if (res.status === 409) {
    const d = res.data || {};
    entry.notice = {
      tone: "stale",
      text:
        d.message ||
        "该订单明细已变更（期间可能发生过更正），请重新核对后再锁定",
    };
    paintEntry(entry);
    syncRowLockButton(entry.id);
    setOrdersMsg(
      `订单 ${entry.id} 的明细已被更正改动（服务器当前 v${d.version ?? "?"}），` +
        "请点「重新核对」获取最新完整明细；服务器上的锁定状态与操作日志均已保留",
      "err"
    );
    // 刷新列表状态与日志（服务端数据未被本次拒绝改变）；
    // reconcile 会保留当前展开面板与重核提示。
    await refreshState();
    return;
  }

  if (res.status !== 200) {
    const text =
      (res.data && (res.data.error || res.data.message)) ||
      `操作失败（HTTP ${res.status}）`;
    entry.notice = { tone: "error", text };
    paintEntry(entry);
    syncRowLockButton(entry.id);
    setOrdersMsg(`订单 ${entry.id} 锁定/解锁失败：${text}`, "err");
    return;
  }

  // 锁定/解锁不递增版本，只翻转 locked；以服务器回显为准更新快照状态。
  if (res.data && typeof res.data.locked === "boolean") {
    snap.locked = res.data.locked;
  }
  entry.notice = {
    tone: "ok",
    text: `已按所见 v${snap.version} 明细${snap.locked ? "锁定" : "解锁"}订单 ${snap.id}。`,
  };
  paintEntry(entry);
  syncRowLockButton(entry.id);
  setOrdersMsg(
    `订单 ${snap.id} 已${snap.locked ? "锁定" : "解锁"}（提交版本 v${snap.version}）`,
    "ok"
  );
  await refreshState();
}

/* 未展开明细时，列表行按钮的快捷锁定/解锁（使用最近一次 state 版本）。 */
async function toggleLock(orderId, locked, version) {
  setOrdersMsg(`正在${locked ? "解锁" : "锁定"}订单 ${orderId}（v${version}）…`, "");
  let res;
  try {
    res = await postJSON(locked ? "/api/unlock" : "/api/lock", {
      order_id: orderId,
      version: version,
    });
  } catch (e) {
    setOrdersMsg("网络错误，锁定操作未完成", "err");
    return;
  }
  if (res.status === 409) {
    const d = res.data || {};
    setOrdersMsg(d.message || "明细已变更，请重新核对后再锁定", "err");
    await refreshState();
    toggleDetail(orderId); // 自动展开最新完整明细，供重新核对
    return;
  }
  if (res.status !== 200) {
    setOrdersMsg(
      (res.data && (res.data.error || res.data.message)) || "操作失败",
      "err"
    );
    return;
  }
  setOrdersMsg(
    `订单 ${orderId} 已${res.data.locked ? "锁定" : "解锁"}`,
    "ok"
  );
  await refreshState();
}

function renderEvents(events) {
  const ul = $("#events-list");
  ul.innerHTML = "";
  for (const e of events) {
    const li = document.createElement("li");
    li.innerHTML = `<span class="ts">${escapeHtml(e.ts)}</span>${escapeHtml(e.summary)}`;
    ul.appendChild(li);
  }
  if (!events.length) {
    ul.innerHTML = "<li class='hint'>暂无操作</li>";
  }
}

/* ------------------------------------------------------------------ */
/* 初始化                                                              */
/* ------------------------------------------------------------------ */

$("#btn-fill-sample").onclick = async () => {
  const { data } = await api("/api/sample");
  $("#init-json").value = JSON.stringify(data, null, 2);
  $("#sample-note").textContent =
    `已填入样例：${data.date}，${data.orders.length} 单`;
};

$("#btn-init").onclick = async () => {
  const msg = $("#init-msg");
  let payload;
  try {
    payload = JSON.parse($("#init-json").value);
  } catch (e) {
    setMsg(msg, "JSON 解析失败：" + e.message, "err");
    return;
  }
  if (
    stateCache &&
    stateCache.initialized &&
    !confirm("已存在账单数据，初始化将整份覆盖，确定继续？")
  ) {
    return;
  }
  const { status, data } = await postJSON("/api/init", payload);
  if (status === 200) {
    setMsg(msg, `初始化成功：${data.date}，${data.orders} 单`, "ok");
    await refreshState();
  } else {
    setMsg(msg, (data && data.error) || "初始化失败", "err");
  }
};

/* ------------------------------------------------------------------ */
/* 站表更正                                                            */
/* ------------------------------------------------------------------ */

function parseStation(text) {
  text = text.trim();
  if (!text) throw new Error("请先输入 24 个小时的抄表量");
  let arr;
  if (text.startsWith("[")) {
    arr = JSON.parse(text);
  } else {
    arr = text.split(/[,\s]+/).filter((s) => s.length > 0).map(Number);
  }
  if (
    !Array.isArray(arr) ||
    arr.length !== 24 ||
    arr.some((v) => !Number.isInteger(v) || v < 0)
  ) {
    throw new Error("需要 24 个非负整数（Wh）");
  }
  return arr;
}

$("#btn-suggest").onclick = async () => {
  const { status, data } = await api("/api/suggest_correction");
  if (status !== 200) {
    setMsg($("#correct-msg"), (data && data.error) || "生成失败", "err");
    return;
  }
  $("#new-station").value = JSON.stringify(data.station);
  setMsg($("#correct-msg"), "已填入一张必然可解的扰动新表，可试算", "ok");
};

async function doCorrect(apply) {
  const msg = $("#correct-msg");
  let station;
  try {
    station = parseStation($("#new-station").value);
  } catch (e) {
    setMsg(msg, e.message, "err");
    return;
  }
  const { status, data } = await postJSON("/api/correct", {
    station: station,
    apply: apply,
  });
  if (status !== 200) {
    setMsg(msg, (data && data.error) || "操作失败", "err");
    $("#correct-result").innerHTML = "";
    return;
  }
  renderCorrectResult(data);
  if (data.applied) await refreshState();
}

$("#btn-preview").onclick = () => doCorrect(false);
$("#btn-apply").onclick = () => {
  if (confirm("确认将新站表与调整明细一并入仓？此操作单事务生效。")) {
    doCorrect(true);
  }
};

function renderCorrectResult(data) {
  const box = $("#correct-result");
  const msg = $("#correct-msg");
  if (!data.feasible) {
    setMsg(msg, "无解", "err");
    box.innerHTML =
      `<div class="result-box failed"><b>无法对平：</b>${escapeHtml(data.reason)}</div>`;
    return;
  }
  setMsg(
    msg,
    data.applied ? "已入仓" : "试算完成（未入仓）",
    data.applied ? "ok" : ""
  );
  const n = data.changes.length;
  let html =
    `<div class="result-box ${data.applied ? "applied" : ""}">` +
    `<b>${data.applied ? "更正已入仓" : "试算结果"}：</b>` +
    `最小总改动量 <b>${fmt(data.objective)}</b> Wh，` +
    `涉及 <b>${data.changed_orders}</b> 单、<b>${n}</b> 个小时格子。` +
    (n > 0
      ? "<table class='grid'><thead><tr>" +
        "<th class='l'>订单</th><th>小时</th><th>原用电</th>" +
        "<th>新用电</th><th>变化</th></tr></thead><tbody>"
      : "（新表与当前明细一致，无需调整）");
  const limit = Math.min(n, 1000);
  for (let i = 0; i < limit; i++) {
    const c = data.changes[i];
    const d = c.new - c.old;
    html +=
      `<tr><td class="l">${escapeHtml(c.order_id)}</td><td>${c.hour}</td>` +
      `<td>${fmt(c.old)}</td><td>${fmt(c.new)}</td>` +
      `<td class="${d > 0 ? "diff-pos" : "diff-neg"}">` +
      `${d > 0 ? "+" : ""}${fmt(d)}</td></tr>`;
  }
  if (n > limit) {
    html += `<tr><td colspan="5" class="l">… 其余 ${n - limit} 条从略</td></tr>`;
  }
  if (n > 0) html += "</tbody></table>";
  html += "</div>";
  box.innerHTML = html;
}

/* 切回标签页时刷新列表总览与日志，方便两个标签页交叉演示；
 * 已展开的明细快照保持“一次展开一份账目”，不被后台刷新悄悄替换。 */
window.addEventListener("focus", () => {
  refreshState();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") refreshState();
});

refreshState();
