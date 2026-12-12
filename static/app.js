"use strict";

const byId = id => document.getElementById(id);
const form = byId("request-form");
let board = null;
let plan = null;
let planVersion = 0;
let loadingPlan = false;
let loadingBoard = false;
let mutation = false;
let releasePrompt = null;
let withdrawPrompt = null;
const waitStatus = {waiting: "等待中", allocated: "已接续", cancelled: "已撤回"};
const pendingStore = "compute-window.pending-requests";
let pendingRequests = new Map();
try {
  const saved = sessionStorage.getItem(pendingStore);
  if (saved) pendingRequests = new Map(JSON.parse(saved));
} catch {
  // Storage can be disabled; retries still reuse keys in this page.
}

function rememberRequest(fingerprint, operation) {
  if (operation) pendingRequests.set(fingerprint, operation);
  else pendingRequests.delete(fingerprint);
  try {
    if (pendingRequests.size) sessionStorage.setItem(pendingStore, JSON.stringify([...pendingRequests]));
    else sessionStorage.removeItem(pendingStore);
  } catch {
    // The in-memory record remains usable for this tab.
  }
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(label, className, action) {
  const control = element("button", className, label);
  control.type = "button";
  control.disabled = mutation || loadingBoard;
  control.addEventListener("click", action);
  return control;
}

async function request(path, payload) {
  const options = payload === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)
  };
  let response;
  try { response = await fetch(path, options); }
  catch { throw new Error("未收到服务回执，请检查连接后重试。"); }
  let data;
  try { data = await response.json(); }
  catch { throw new Error("服务回执无法读取，请刷新或重试。"); }
  if (!response.ok) {
    const err = new Error(data.error || "服务暂时无法处理请求。");
    err.status = response.status;
    throw err;
  }
  return data;
}

function notice(text, error = false) {
  const box = byId("notice");
  box.hidden = !text;
  box.className = error ? "error" : "";
  box.textContent = text;
}

function minutes(clock) {
  const [hours, mins] = clock.split(":").map(Number);
  return hours * 60 + mins;
}

function clock(mins) {
  return [Math.floor(mins / 60), mins % 60].map(n => String(n).padStart(2, "0")).join(":");
}

function setOptions(id, pairs, fallback) {
  const select = byId(id);
  const value = select.value || fallback;
  select.replaceChildren(...pairs.map(([key, title]) => new Option(title, key)));
  if ([...select.options].some(item => item.value === value)) select.value = value;
}

function renderQuota() {
  const team = board?.teams.find(item => item.id === byId("team").value);
  const line = element("div", "quota-line");
  byId("quota").replaceChildren(line);
  if (!team) return;
  line.append(element("strong", "", "团队当日配额"), element("span", "", "已用 " + team.used_gpu_hours + " / " + team.quota_gpu_hours + " GPU·时，剩余 " + team.remaining_gpu_hours + " GPU·时"));
  const bar = element("div", "quota-track");
  const fill = element("i");
  const usage = team.quota_gpu_hours ? team.used_gpu_hours / team.quota_gpu_hours : 0;
  fill.style.width = Math.min(100, Math.max(0, usage * 100)) + "%";
  bar.append(fill);
  byId("quota").append(bar);
}

function setupForm() {
  const first = minutes(board.starts_at), last = minutes(board.ends_at), step = board.slot_minutes;
  const times = Array.from({length: (last - first) / step + 1}, (_, i) => clock(first + i * step));
  setOptions("from", times.slice(0, -1).map(t => [t, t]), "09:00");
  setOptions("until", times.slice(1).map(t => [t, t]), "17:00");
  setOptions("duration", times.slice(1).map((_, i) => [String(i + 1), (i + 1) * step / 60 + " 小时"]), "4");
  setOptions("team", board.teams.map(t => [t.id, t.name]), "vision");
  const models = [...new Set(board.pools.map(p => p.model))];
  setOptions("model", models.map(m => [m, m]), "A100");
  renderQuota();
}

function renderTimeline() {
  const root = byId("timescale");
  root.replaceChildren();
  if (!board) return;
  const first = minutes(board.starts_at), last = minutes(board.ends_at), span = last - first;
  const axisRow = element("div", "axis-row"), axis = element("div", "axis");
  axisRow.append(element("span", "axis-label", "资源池 / 卡数"), axis);
  root.append(axisRow);
  for (let t = first; t <= last; t += 120) {
    const tick = element("span", "tick", clock(t));
    tick.style.left = 100 * (t - first) / span + "%";
    axis.append(tick);
  }
  const selected = plan?.data.options.find(opt => opt.id === plan.selected);
  for (const pool of board.pools) {
    const row = element("div", "pool-row"), info = element("div", "pool-info");
    info.append(element("strong", "", pool.name), element("small", "", pool.model + " · " + pool.capacity + " 卡"));
    if (pool.zone) info.title = pool.zone;
    const track = element("div", "track");
    track.style.setProperty("--tick-width", 100 * 60 / span + "%");
    const items = [...pool.bookings];
    if (selected?.pool_id === pool.id) items.push({...selected, label: "所选窗口", kind: "proposal"});
    items.sort((a, b) => a.start.localeCompare(b.start) || a.end.localeCompare(b.end));
    const lanes = [];
    for (const item of items) {
      const start = Math.max(first, minutes(item.start)), end = Math.min(last, minutes(item.end));
      if (end <= start) continue;
      let lane = lanes.findIndex(free => free <= start);
      if (lane === -1) lane = lanes.length;
      lanes[lane] = end;
      const type = item.kind === "maintenance" ? "upkeep" : item.kind === "proposal" ? "proposal" : "allocated";
      const label = item.label + " · " + item.gpus + " 卡";
      const block = element("span", "interval " + type, label);
      block.style.left = "calc(" + 100 * (start - first) / span + "% + 1px)";
      block.style.width = "calc(" + 100 * (end - start) / span + "% - 2px)";
      block.style.top = (9 + 20 * lane) + "px";
      block.title = item.start + "–" + item.end + " " + label;
      block.setAttribute("aria-label", block.title);
      track.append(block);
    }
    track.style.minHeight = Math.max(47, lanes.length * 20 + 16) + "px";
    row.append(info, track);
    root.append(row);
  }
}

function renderBookings() {
  const list = byId("booking-list");
  list.replaceChildren();
  if (!board) return;
  byId("booking-count").textContent = board.reservations.length + " 条";
  const pools = new Map(board.pools.map(item => [item.id, item.name]));
  const teams = new Map(board.teams.map(item => [item.id, item.name]));
  const items = [...board.reservations].sort((a, b) => Number(b.cancellable) - Number(a.cancellable) || a.start.localeCompare(b.start));
  if (!items.length) list.append(element("p", "empty", "该调度日尚无预约记录。"));
  for (const item of items) {
    const row = element("article", "booking-row");
    row.id = "booking-" + item.id;
    const time = element("time", "", item.start + "–" + item.end);
    row.append(element("strong", "", item.label), element("span", "", teams.get(item.team_id) || item.team_id),
      element("span", "", (pools.get(item.pool_id) || item.pool_id) + " · " + item.gpus + " 卡"), time);
    if (item.cancellable) {
      const actions = element("div", "booking-actions");
      if (releasePrompt === item.id) {
        actions.append(element("p", "", "释放后将归还时段和配额。"),
          button("确认释放", "minor-button", () => release(item)),
          button("保留预约", "minor-button", () => { releasePrompt = null; renderBookings(); }));
      } else {
        actions.append(button("释放预约", "minor-button", () => { releasePrompt = item.id; renderBookings(); }));
      }
      row.append(actions);
    }
    list.append(row);
  }
}

function renderWaitlist() {
  const list = byId("waitlist-list");
  list.replaceChildren();
  if (!board) return;
  const entries = board.waitlist || [];
  const waiting = entries.filter(e => e.status === "waiting").length;
  byId("waitlist-summary").textContent = "按入列顺序展示 · " + waiting + " 项等待中 / 共 " + entries.length + " 项";
  const filter = byId("waitlist-filter").value;
  const visible = entries.filter(e => filter === "all" || e.status === filter);
  if (!visible.length) list.append(element("p", "empty", entries.length ? "当前筛选下没有记录。" : "暂无候补。符合条件的受阻任务可在排程方案中授权候补。"));
  const teams = new Map(board.teams.map(t => [t.id, t.name]));
  const active = new Map(board.reservations.map(r => [r.id, r]));
  const maintenance = new Map((board.maintenance_windows || []).map(w => [w.id, w]));
  for (const item of visible) {
    const row = element("article", "wait-row");
    row.id = "wait-" + item.id;
    const task = element("div"), constraints = element("div");
    task.append(element("strong", "", item.label), element("small", "", teams.get(item.team_id) || item.team_id));
    constraints.append(element("span", "", item.model + " · " + item.gpus + " 卡 · " + item.duration_slots * board.slot_minutes / 60 + " 小时"),
      element("small", "", "申请窗口 " + item.earliest + "–" + item.deadline));
    const state = element("div"), action = element("div", "booking-actions");
    state.append(element("span", "wait-status is-" + item.status, waitStatus[item.status]));
    const booking = active.get(item.reservation_id);
    if (item.status === "allocated") {
      const allocation = item.allocation || booking;
      if (allocation) state.append(element("small", "", (allocation.pool_name || allocation.pool_id) + " · " + allocation.start + "–" + allocation.end));
      const receipt = element("details", "wait-receipt");
      receipt.append(element("summary", "", "接续凭证"), element("p", "", "获配预约 " + item.reservation_id));
      const source = maintenance.get(item.trigger_reservation_id);
      if (source) {
        const context = element("p", "", "触发接续的维护 ");
        const anchor = element("a", "", source.label + " · " + source.start + "–" + source.end);
        anchor.href = "#maint-window-" + encodeURIComponent(source.id);
        anchor.addEventListener("click", () => { byId("maintenance").open = true; });
        context.append(anchor);
        receipt.append(context);
      } else {
        receipt.append(element("p", "", "触发释放的预约 " + item.trigger_reservation_id));
      }
      state.append(receipt);
      if (booking) {
        const link = element("a", "", "查看预约");
        link.href = "#booking-" + encodeURIComponent(booking.id);
        link.title = "前往预约记录查看或释放此预约";
        action.append(link);
      } else {
        action.append(element("span", "message", "预约已释放"));
      }
    } else if (item.status === "waiting") {
      if (withdrawPrompt === item.id) {
        action.append(element("p", "", "撤回后停止自动预约。"),
          button("确认撤回", "minor-button", () => withdraw(item)),
          button("保留候补", "minor-button", () => { withdrawPrompt = null; renderWaitlist(); }));
      } else {
        action.append(button("撤回候补", "minor-button", () => { withdrawPrompt = item.id; renderWaitlist(); }));
      }
    }
    row.append(task, constraints, state, action);
    list.append(row);
  }
}

function renderRecords() {
  renderBookings();
  renderWaitlist();
  maintenanceDesk.render();
}

function clearPlan() {
  planVersion++;
  loadingPlan = false;
  plan = null;
  renderPlan();
  renderTimeline();
}

function controls() {
  byId("fields").disabled = !board || loadingBoard || mutation;
  byId("generate").disabled = loadingPlan || loadingBoard || mutation;
  byId("refresh").disabled = loadingBoard || mutation;
  maintenanceDesk.controls();
}

async function refresh() {
  if (loadingBoard) return;
  loadingBoard = true;
  controls();
  try {
    board = await request("/api/board");
    byId("day").textContent = board.date;
    byId("pool-summary").textContent = board.pools.length + " 个资源池 · " + board.pools.reduce((n, p) => n + p.capacity, 0) + " 张 GPU · 每格 1 小时";
    setupForm();
    maintenanceDesk.populate();
    renderTimeline();
  } finally {
    loadingBoard = false;
    controls();
    renderRecords();
    renderPlan();
  }
}

function renderTrace(data, body) {
  const details = element("details", "trace");
  details.append(element("summary", "", "Agent 核查记录（" + data.trace.length + "）"));
  const entries = element("ol");
  for (const row of data.trace) {
    const li = element("li");
    li.append(element("code", "", row.tool), document.createTextNode(row.detail));
    entries.append(li);
  }
  details.append(entries);
  body.append(details);
}

function renderWaitConsent(body) {
  if (!plan.waitPrompt) {
    const actions = element("div", "action-line");
    actions.append(element("p", "", "保持原截止时间，也可等待其他任务释放容量。"), button("加入候补", "outline-button", () => {
      plan.waitPrompt = true;
      renderPlan();
      byId("authorize-wait").focus();
    }));
    body.append(actions);
    return;
  }
  const input = plan.input, hours = input.duration_slots * board.slot_minutes / 60;
  const team = board.teams.find(t => t.id === input.team_id);
  const consent = element("div", "wait-consent");
  consent.append(element("strong", "", "授权释放后自动预约"),
    element("p", "message", "仅在 " + input.earliest + "–" + input.deadline + " 内为「" + input.label + "」寻找 " + input.gpus + " 张 " + input.model + " 的连续 " + hours + " 小时。候补期间保留原截止时间，成功接续时自动预约并从" + (team?.name || input.team_id) + "扣除 " + input.gpus * hours + " GPU·时。"));
  const actions = element("div", "wait-buttons");
  const authorize = button("授权并加入候补", "primary", joinWaitlist);
  authorize.id = "authorize-wait";
  actions.append(authorize);
  if (pendingRequests.has(plan.fingerprint)) {
    if (!mutation) consent.append(element("p", "message", "上次授权的回执尚未确认。重试会查询同一项候补申请。"));
  } else {
    actions.append(button("暂不加入", "outline-button", () => { plan.waitPrompt = false; renderPlan(); }));
  }
  consent.append(actions);
  body.append(consent);
}

function renderPlan() {
  const body = byId("plan-body"), badge = byId("plan-badge"), caption = byId("plan-caption");
  body.replaceChildren();
  badge.className = "badge";
  if (!plan) {
    badge.textContent = loadingPlan ? "核查中" : "待生成";
    caption.textContent = "提交申请后，在这里选择可用窗口。";
    body.append(element("p", "empty", loadingPlan ? "正在核查配额与连续容量…" : "候选窗口会按完成时间排序，各时段的资源余量可供比较。"));
    return;
  }
  const data = plan.data;
  if (plan.confirmed) {
    badge.classList.add("ready");
    const released = plan.confirmed.status === "released";
    badge.textContent = released ? "已释放" : "已预约";
    caption.textContent = plan.input.label;
    const r = plan.confirmed;
    const pool = board?.pools.find(p => p.id === r.pool_id);
    body.append(element("p", "message", (pool?.name || r.pool_id) + " · " + r.start + "–" + r.end + " · " + r.gpus + (released ? " 张 GPU。该预约已归还时段与配额。" : " 张 GPU。可在预约记录中释放。")));
  } else if (plan.waitEntry) {
    const entry = board?.waitlist?.find(e => e.id === plan.waitEntry.id) || plan.waitEntry;
    badge.textContent = waitStatus[entry.status];
    caption.textContent = plan.input.label;
    const receipt = element("p", "message", "原申请窗口 " + entry.earliest + "–" + entry.deadline + "。");
    const link = element("a", "queue-link", "查看候补队列");
    link.href = "#waitlist";
    receipt.append(link);
    body.append(receipt);
  } else if (plan.recovery) {
    const booking = plan.recovery === "reservation";
    badge.textContent = "回执待核";
    caption.textContent = plan.input.label;
    const receipt = element("div", "wait-consent");
    receipt.append(element("strong", "", booking ? "上次预约尚未收到回执" : "上次候补授权尚未收到回执"),
      element("p", "message", booking ? "重发原窗口的确认请求。已送达的请求会返回原预约。如果上次未送达，容量与配额仍足够时将完成原预约。" : "重发原候补授权。已送达的请求会返回当前候补状态。如果上次未送达，仍符合条件时将登记原申请。"),
      button(booking ? "找回预约回执" : "找回候补回执", "primary", booking ? confirmReservation : joinWaitlist));
    body.append(receipt);
  } else if (data.status === "blocked") {
    badge.classList.add("blocked");
    badge.textContent = "受限";
    caption.textContent = plan.input.label;
    body.append(element("p", "message blocked-note", data.reason));
    if (data.smaller_window && !pendingRequests.has(plan.fingerprint)) {
      const next = data.smaller_window, suggestion = element("div", "suggest");
      suggestion.append(element("p", "message", "保持型号、时长和截止时间，当前最多可用 " +
        next.gpus + " 张 GPU。可重新核查 " + next.pool_name + " 的 " + next.start + "–" + next.end + " 窗口。"));
      suggestion.append(button("按 " + next.gpus + " 张 GPU 重新排程", "outline-button", () => {
        byId("gpu-count").value = String(next.gpus);
        form.requestSubmit();
      }));
      body.append(suggestion);
    }
    if (data.shorter_window && !pendingRequests.has(plan.fingerprint)) {
      const next = data.shorter_window, suggestion = element("div", "suggest");
      const hours = next.duration_slots * board.slot_minutes / 60;
      suggestion.append(element("p", "message", "保持型号、卡数与截止时间，最多可连续运行 " +
        hours + " 小时。可重新核查 " + next.pool_name + " 的 " + next.start + "–" + next.end + " 窗口。"));
      suggestion.append(button("按 " + hours + " 小时重新排程", "outline-button", () => {
        byId("duration").value = String(next.duration_slots);
        form.requestSubmit();
      }));
      body.append(suggestion);
    }
    if (data.next_window && !pendingRequests.has(plan.fingerprint)) {
      const next = data.next_window, suggestion = element("div", "suggest");
      suggestion.append(element("p", "message", "保留原卡数和时长，将截止时间延后 " + next.extra_minutes + " 分钟至 " + next.suggested_deadline + "，可重新核查 " + next.pool_name + " 的 " + next.start + "–" + next.end + " 窗口。"));
      suggestion.append(button("采用建议截止时间", "outline-button", () => {
        byId("until").value = next.suggested_deadline;
        form.requestSubmit();
      }));
      body.append(suggestion);
    }
    if (data.waitlist_eligible) renderWaitConsent(body);
  } else {
    badge.classList.add("ready");
    badge.textContent = data.options.length + " 个候选";
    caption.textContent = plan.input.label + " · " + plan.input.model + " · " + plan.input.gpus + " 张 GPU";
    const choices = element("div", "options");
    choices.setAttribute("role", "radiogroup");
    choices.setAttribute("aria-label", "候选窗口");
    for (const [i, opt] of data.options.entries()) {
      const label = element("label", "option" + (opt.id === plan.selected ? " selected" : ""));
      const radio = element("input");
      radio.type = "radio";
      radio.name = "candidate";
      radio.value = opt.id;
      radio.checked = opt.id === plan.selected;
      radio.disabled = mutation || pendingRequests.has(plan.fingerprint);
      radio.addEventListener("change", () => {
        if (!radio.checked) return;
        plan.selected = opt.id;
        for (const choice of choices.children) choice.classList.toggle("selected", choice.contains(radio));
        renderTimeline();
      });
      label.append(radio, element("strong", "", opt.start + "–" + opt.end),
        element("small", "", (i === 0 ? "首选 · " : "") + opt.pool_name),
        element("small", "", opt.bottleneck_start + " 起半小时最紧张，预约后余 " + opt.remaining_gpus + " 卡"));
      choices.append(label);
    }
    body.append(choices);
  }
  renderTrace(data, body);
  if (data.status === "ready" && !plan.confirmed && !plan.recovery && !plan.waitEntry) {
    const actions = element("div", "action-line");
    actions.append(element("p", "", pendingRequests.has(plan.fingerprint) ? "原窗口已锁定，重试会核对同一预约。" : "确认时再次核对容量与配额。"),
      button(mutation ? "处理中…" : "确认预约", "primary", confirmReservation));
    body.append(actions);
  }
}

function readForm() {
  const record = Object.fromEntries(new FormData(form).entries());
  record.gpus = Number(record.gpus);
  record.duration_slots = Number(record.duration_slots);
  record.label = record.label.trim();
  return record;
}

function focusResult() {
  if (window.matchMedia("(max-width: 780px)").matches) byId("result").scrollIntoView({block: "start"});
}

async function generate(event) {
  event.preventDefault();
  if (mutation || !board) return;
  notice("");
  const version = ++planVersion;
  const input = readForm();
  plan = null;
  loadingPlan = true;
  renderTimeline();
  renderPlan();
  controls();
  try {
    const data = await request("/api/plans", input);
    if (version !== planVersion) return;
    const fingerprint = JSON.stringify([board.date, input]);
    const recovery = pendingRequests.get(fingerprint)?.kind;
    plan = {input, data, fingerprint, recovery, selected: recovery ? null : data.options[0]?.id, confirmed: null};
    focusResult();
  } catch (err) {
    if (version === planVersion) notice(err.message, true);
  } finally {
    if (version === planVersion) {
      loadingPlan = false;
      controls();
      renderPlan();
      renderTimeline();
    }
  }
}

function newRequestKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

async function confirmReservation() {
  if (mutation || loadingBoard || !plan || plan.waitEntry || plan.confirmed) return;
  const prior = pendingRequests.get(plan.fingerprint);
  if (prior ? prior.kind !== "reservation" : !plan.selected) return;
  const operation = prior || {kind: "reservation", key: newRequestKey(), option: plan.selected};
  rememberRequest(plan.fingerprint, operation);
  mutation = true;
  controls();
  renderPlan();
  renderRecords();
  try {
    const result = await request("/api/reservations", {...plan.input, option_id: operation.option, idempotency_key: operation.key});
    rememberRequest(plan.fingerprint, null);
    plan.confirmed = result.reservation;
    plan.selected = null;
    notice(result.replayed ? "已找回同一预约的回执。" : "预约成功，资源时段与团队配额已更新。");
    try { await refresh(); } catch { notice("预约已确认，时间表读取失败，请点击刷新。", true); }
  } catch (err) {
    const rejected = err.status >= 400 && err.status < 500;
    if (rejected) rememberRequest(plan.fingerprint, null);
    if (err.status === 409 || (plan.recovery && rejected)) {
      clearPlan();
      notice(err.message + " 请重新生成排程方案。", true);
      try { await refresh(); } catch { notice("排程条件发生变化。请刷新资源池并重新生成方案。", true); }
    } else {
      notice(err.message + " 可重试同一预约。", true);
    }
  } finally {
    mutation = false;
    controls();
    renderPlan();
    renderRecords();
    renderTimeline();
  }
}

async function release(item) {
  if (mutation || loadingBoard) return;
  mutation = true;
  clearPlan();
  controls();
  renderRecords();
  try {
    const result = await request("/api/reservations/" + encodeURIComponent(item.id) + "/release", {});
    releasePrompt = null;
    const promotions = result.promotions || [];
    const names = promotions.map(entry => "「" + entry.label + "」").join("、");
    const receipt = "已释放「" + item.label + "」，原预约的时段与配额已归还。已接续 " + promotions.length + " 项候补" + (names ? "：" + names : "") + "。";
    notice(receipt);
    try { await refresh(); } catch { notice(receipt + "时间表读取失败，请点击刷新。", true); }
  } catch (err) {
    notice(err.message, true);
  } finally {
    mutation = false;
    controls();
    renderRecords();
  }
}

async function joinWaitlist() {
  if (mutation || loadingBoard || !plan || plan.waitEntry) return;
  const fingerprint = plan.fingerprint;
  const prior = pendingRequests.get(fingerprint);
  if (prior && prior.kind !== "waitlist") return;
  const recovery = plan.recovery === "waitlist" && prior;
  if (!recovery && !(plan.waitPrompt && plan.data.waitlist_eligible)) return;
  const operation = prior || {kind: "waitlist", key: newRequestKey()};
  rememberRequest(fingerprint, operation);
  mutation = true;
  controls();
  renderPlan();
  renderRecords();
  try {
    const result = await request("/api/waitlist", {...plan.input, idempotency_key: operation.key});
    rememberRequest(fingerprint, null);
    plan.waitEntry = result.entry;
    byId("waitlist-filter").value = "all";
    notice(result.replayed ? "已找回同一候补的回执。" : "已加入候补，原截止时间保持为 " + plan.input.deadline + "。");
    try { await refresh(); } catch { notice("已收到候补回执，队列读取失败，请点击刷新。", true); }
  } catch (err) {
    const rejected = err.status >= 400 && err.status < 500;
    if (rejected) rememberRequest(fingerprint, null);
    if (err.status === 409 || (recovery && rejected)) {
      clearPlan();
      notice(err.message + " 请重新生成排程方案。", true);
      try { await refresh(); } catch { notice("候补条件已变化，请刷新后重新生成排程方案。", true); }
    } else {
      notice(err.message + " 可用原申请重试。", true);
    }
  } finally {
    mutation = false;
    controls();
    renderPlan();
    renderRecords();
  }
}

async function withdraw(item) {
  if (mutation || loadingBoard) return;
  mutation = true;
  controls();
  clearPlan();
  renderRecords();
  try {
    await request("/api/waitlist/" + encodeURIComponent(item.id) + "/cancel", {});
    withdrawPrompt = null;
    notice("已撤回「" + item.label + "」的候补授权。");
    try { await refresh(); } catch { notice("候补已撤回，队列读取失败，请点击刷新。", true); }
  } catch (err) {
    notice(err.message, true);
    if (err.status === 409) {
      withdrawPrompt = null;
      try { await refresh(); } catch { notice(err.message + " 请刷新候补队列。", true); }
    }
  } finally {
    mutation = false;
    controls();
    renderRecords();
  }
}

form.addEventListener("submit", generate);
byId("waitlist-filter").addEventListener("change", () => { withdrawPrompt = null; renderWaitlist(); });
form.addEventListener("input", () => { clearPlan(); controls(); renderQuota(); notice(""); });
byId("refresh").addEventListener("click", async () => {
  notice("");
  clearPlan();
  try { await refresh(); } catch (err) { notice(err.message, true); }
});
renderPlan();
refresh().catch(err => notice(err.message, true));
