/* 充电站日账单更正台前端逻辑 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const fmt = (n) => Number(n).toLocaleString("zh-CN");

let stateCache = null; // 最近一次 /api/state 的结果（含各订单版本号）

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

/* ------------------------------------------------------------------ */
/* 状态渲染                                                            */
/* ------------------------------------------------------------------ */

async function refreshState() {
  const { data } = await api("/api/state");
  stateCache = data;
  renderState(data);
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
    $("#orders-body").innerHTML = "";
    $("#events-list").innerHTML = "";
  }
}

function renderOrders(orders) {
  const body = $("#orders-body");
  body.innerHTML = "";
  for (const o of orders) {
    const tr = document.createElement("tr");
    if (o.locked) tr.className = "locked-row";
    tr.innerHTML =
      `<td class="l">${o.id}</td>` +
      `<td>${fmt(o.total_wh)}</td>` +
      `<td><span class="badge ${o.locked ? "locked" : "open"}">` +
      `${o.locked ? "已锁定" : "未锁定"}</span></td>` +
      `<td>v${o.version}</td>` +
      `<td></td>`;
    const ops = tr.lastElementChild;
    const btnDetail = document.createElement("button");
    btnDetail.className = "small";
    btnDetail.textContent = "明细";
    btnDetail.onclick = () => toggleDetail(tr, o.id);
    ops.appendChild(btnDetail);
    ops.appendChild(document.createTextNode(" "));
    const btnLock = document.createElement("button");
    btnLock.className = "small";
    btnLock.textContent = o.locked ? "解锁" : "锁定";
    btnLock.onclick = () => toggleLock(o.id, o.locked, o.version);
    ops.appendChild(btnLock);
    body.appendChild(tr);
  }
}

async function toggleDetail(tr, orderId) {
  const next = tr.nextElementSibling;
  if (next && next.classList.contains("detail-row")) {
    next.remove();
    return;
  }
  const { status, data } = await api("/api/orders/" + encodeURIComponent(orderId));
  if (status !== 200) {
    alert("获取明细失败");
    return;
  }
  const trd = document.createElement("tr");
  trd.className = "detail-row";
  const td = document.createElement("td");
  td.colSpan = 5;
  let html =
    `<div class="hint">版本 v${data.version} · ${data.locked ? "已锁定" : "未锁定"}` +
    ` · 总电量 ${fmt(data.total_wh)} Wh</div>` +
    "<table class='grid'><thead><tr><th class='l'>小时</th>";
  for (let h = 0; h < 24; h++) html += `<th>${h}</th>`;
  html += "</tr></thead><tbody><tr><td class='l'><b>用电</b></td>";
  for (let h = 0; h < 24; h++) html += `<td>${fmt(data.hours[h])}</td>`;
  html += "</tr><tr><td class='l'><b>上限</b></td>";
  for (let h = 0; h < 24; h++) html += `<td>${fmt(data.caps[h])}</td>`;
  html += "</tr></tbody></table>";
  td.innerHTML = html;
  trd.appendChild(td);
  tr.after(trd);
}

async function toggleLock(orderId, locked, version) {
  const path = locked ? "/api/unlock" : "/api/lock";
  const { status, data } = await postJSON(path, {
    order_id: orderId,
    version: version,
  });
  if (status === 409) {
    alert(data.message || "明细已变更，请重新核对后再锁定");
    await refreshState();
    return;
  }
  if (status !== 200) {
    alert((data && data.error) || "操作失败");
    return;
  }
  await refreshState();
}

function renderEvents(events) {
  const ul = $("#events-list");
  ul.innerHTML = "";
  for (const e of events) {
    const li = document.createElement("li");
    li.innerHTML = `<span class="ts">${e.ts}</span>${e.summary}`;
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
      `<div class="result-box failed"><b>无法对平：</b>${data.reason}</div>`;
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
      `<tr><td class="l">${c.order_id}</td><td>${c.hour}</td>` +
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

/* ------------------------------------------------------------------ */

refreshState();
