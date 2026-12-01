"use strict";

const maintenanceDesk = (() => {
  const pane = document.getElementById("maintenance");
  const form = document.getElementById("maintenance-form");
  let preview = null;
  let revision = 0;
  let reading = false;
  let finishing = null;

  function pendingKey() { return JSON.stringify(["maintenance", board.date]); }
  function outstanding() { return board && pendingRequests.get(pendingKey()); }

  function message(text, error = false) {
    const area = byId("maintenance-notice");
    area.textContent = text;
    area.hidden = !text;
    area.className = error ? "error" : "";
  }

  function poolName(id) {
    return board.pools.find(p => p.id === id)?.name || id;
  }

  function populate() {
    const first = minutes(board.starts_at), last = minutes(board.ends_at), step = board.slot_minutes;
    const times = Array.from({length: (last - first) / step + 1}, (_, i) => clock(first + i * step));
    setOptions("maint-start", times.slice(0, -1).map(t => [t, t]), "10:00");
    setOptions("maint-end", times.slice(1).map(t => [t, t]), "12:00");
    setOptions("maint-pool", board.pools.map(p => [p.id, p.name + " · " + p.model + " · " + p.capacity + " 卡"]), "atlas-a");
    const operation = outstanding();
    if (operation?.input) {
      for (const [name, value] of Object.entries(operation.input)) form.elements.namedItem(name).value = value;
    }
  }

  function updateControls() {
    byId("maintenance-fields").disabled = !board || mutation || loadingBoard || Boolean(outstanding());
    byId("maint-preview").disabled = reading || mutation || loadingBoard;
  }

  function renderSlots(data) {
    const table = element("table", "slot-table");
    table.setAttribute("aria-label", "每半小时维护容量");
    const headings = table.createTHead().insertRow();
    for (const label of ["半小时时段", "现有可用", "下线后缺口"]) {
      const th = element("th", "", label);
      th.scope = "col";
      headings.append(th);
    }
    const body = table.createTBody();
    for (const slot of data.slots) {
      const row = body.insertRow();
      row.append(element("td", "", slot.start + "–" + slot.end), element("td", "", slot.free_gpus + " 卡"),
        element("td", slot.shortfall ? "deficit" : "", slot.shortfall + " 卡"));
    }
    return table;
  }

  function renderResult() {
    const result = byId("maintenance-result");
    result.replaceChildren();
    const pending = outstanding();
    if (pending) {
      const end = pending.kind === "finish";
      result.append(element("h3", "", "维护回执待核"),
        element("p", "message", end ? "核对「" + pending.label + "」的结束回执。重复提交会沿用同一个维护窗口。" :
          "核对「" + pending.input.label + "」在 " + pending.input.start + "–" + pending.input.end + " 的安排。重发使用原预演凭据与请求编号。若上次未送达且条件仍满足，将完成原安排。"),
        button("找回维护回执", "primary", () => submit(pending)));
      return;
    }
    if (!preview) {
      result.append(element("h3", "", "维护预演"),
        element("p", "empty", reading ? "正在按半小时时段核对维护影响…" : "选择资源池和下线卡数，预演会列出各时段的可用卡数、缺口与占用明细。"));
      return;
    }
    const {input, data} = preview;
    const ready = data.status === "ready";
    result.append(element("h3", "", ready ? "可安排维护" : "维护时段存在冲突"),
      element("p", "message", poolName(input.pool_id) + " · " + input.start + "–" + input.end + " · 计划下线 " + input.gpus + " 卡"),
      renderSlots(data));
    if (data.conflicts.length) {
      const conflicts = element("div", "maint-conflicts message");
      conflicts.append(element("strong", "", "冲突明细"));
      const items = element("ul");
      for (const item of data.conflicts) {
        items.append(element("li", "", (item.kind === "maintenance" ? "维护" : "预约") + " · " + item.label + " · " + item.start + "–" + item.end + " · " + item.gpus + " 卡"));
      }
      conflicts.append(items);
      result.append(conflicts);
    }
    if (ready) {
      result.append(button("确认安排维护", "primary", () => submit({
        kind: "schedule", input, previewId: data.preview_id, key: newRequestKey()
      })));
    } else if (data.alternative) {
      const next = data.alternative;
      result.append(element("p", "message", "建议改至 " + next.start + "–" + next.end + "，保留原资源池、下线卡数与时长。"),
        button("采用建议时段", "outline-button", () => {
          byId("maint-start").value = next.start;
          byId("maint-end").value = next.end;
          form.requestSubmit();
        }));
    } else {
      result.append(element("p", "message", "当日没有可替代的完整时段。可调整计划后重新预演。"));
    }
  }

  function renderWindows() {
    const list = byId("maintenance-list");
    list.replaceChildren();
    if (!board) return;
    const windows = board.maintenance_windows || [];
    const active = windows.filter(w => w.status === "scheduled").length;
    byId("maintenance-count").textContent = active + " 项已安排";
    if (!windows.length) list.append(element("p", "empty", "尚无通过预演确认的维护窗口。"));
    for (const item of windows) {
      const row = element("article", "maint-row");
      row.id = "maint-window-" + item.id;
      const spec = element("div", "", poolName(item.pool_id) + " · 下线 " + item.gpus + " 卡");
      spec.append(element("small", "", item.start + "–" + item.end));
      row.append(element("strong", "", item.label), spec,
        element("span", "", item.status === "scheduled" ? "已安排" : "已结束"));
      if (item.status === "scheduled" && !outstanding()) {
        const actions = element("div", "booking-actions");
        if (finishing === item.id) {
          actions.append(element("p", "", "归还下线卡数并检查候补。"),
            button("确认结束", "minor-button", () => submit({kind: "finish", id: item.id, label: item.label})),
            button("保留维护", "minor-button", () => { finishing = null; renderWindows(); }));
        } else {
          actions.append(button("提前结束", "minor-button", () => { finishing = item.id; renderWindows(); }));
        }
        row.append(actions);
      }
      list.append(row);
    }
  }

  function render() {
    renderResult();
    renderWindows();
  }

  function discardPreview() {
    revision++;
    reading = false;
    preview = null;
    updateControls();
    renderResult();
  }

  async function inspect(event) {
    event.preventDefault();
    if (!board || mutation || loadingBoard || outstanding()) return;
    const id = ++revision;
    const input = Object.fromEntries(new FormData(form));
    input.label = input.label.trim();
    input.gpus = Number(input.gpus);
    reading = true;
    preview = null;
    message("");
    updateControls();
    renderResult();
    try {
      const data = await request("/api/maintenance/preview", input);
      if (revision === id) preview = {input, data};
    } catch (err) {
      if (revision === id) message(err.message, true);
    } finally {
      if (revision === id) {
        reading = false;
        updateControls();
        renderResult();
      }
    }
  }

  async function submit(operation) {
    if (mutation || loadingBoard || !board) return;
    const key = pendingKey();
    operation = outstanding() || operation;
    const finish = operation.kind === "finish";
    rememberRequest(key, operation);
    mutation = true;
    finishing = null;
    discardPreview();
    clearPlan();
    controls();
    renderRecords();
    try {
      const path = finish ? "/api/maintenance/" + encodeURIComponent(operation.id) + "/finish" : "/api/maintenance";
      const body = finish ? {} : {...operation.input, preview_id: operation.previewId, idempotency_key: operation.key};
      const receipt = await request(path, body);
      rememberRequest(key, null);
      const item = receipt.maintenance;
      let text;
      if (finish) {
        const tasks = receipt.promotions || [];
        text = "「" + item.label + "」维护已结束，已接续 " + tasks.length + " 项候补" +
          (tasks.length ? "：" + tasks.map(e => "「" + e.label + "」").join("、") : "") + "。";
      } else {
        text = (receipt.replayed ? "已找回维护回执。" : "已安排维护。") + poolName(item.pool_id) + " · " + item.label + " · " +
          item.start + "–" + item.end + " · " + item.gpus + " 卡" + (item.status === "finished" ? "，该维护已结束。" : "。");
      }
      message(text);
      try { await refresh(); } catch { message(text + " 看板读取失败，请点击刷新。", true); }
    } catch (err) {
      const rejected = err.status >= 400 && err.status < 500 && err.status !== 408;
      if (rejected) rememberRequest(key, null);
      const next = !rejected ? " 请找回维护回执后继续。" : !finish && err.status === 409 ? " 请重新预演维护。" : "";
      message(err.message + next, true);
      if (rejected && err.status === 409) {
        try { await refresh(); } catch { message(err.message + next + " 看板读取失败，请点击刷新。", true); }
      }
    } finally {
      mutation = false;
      controls();
      renderRecords();
      renderPlan();
    }
  }

  form.addEventListener("submit", inspect);
  form.addEventListener("input", () => { discardPreview(); message(""); });
  document.querySelector('nav a[href="#maintenance"]').addEventListener("click", () => { pane.open = true; });
  function openAnchor() {
    if (location.hash === "#maintenance" || location.hash.startsWith("#maint-window-")) pane.open = true;
  }
  window.addEventListener("hashchange", openAnchor);
  openAnchor();
  return {populate, controls: updateControls, render};
})();
