// Invoice Reports UI. Talks only to this server's /api endpoints.
// All report data is rendered with textContent (never innerHTML): invoice
// text comes from user-uploaded documents and must not become markup.
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const RECENT_KEY = "invoice-reports.recent";
  const FOLDER_RE = /^\d{1,24}$/;

  const els = {
    form: $("request-form"), input: $("folder-id"), submit: $("submit-btn"), cancel: $("cancel-btn"),
    fieldError: $("folder-error"), recent: $("recent"), recentList: $("recent-list"),
    status: $("status-pill"),
    progress: $("progress"), progressLabel: $("progress-label"), progressFill: $("progress-fill"),
    progressElapsed: $("progress-elapsed"),
    error: $("error"), errorMessage: $("error-message"),
    results: $("results"), clients: $("clients"), noClients: $("no-clients"), filter: $("client-filter"),
    failuresCard: $("failures-card"), failures: $("failures"), truncated: $("truncated"),
  };

  let controller = null;
  let timer = null;
  let current = null; // { report, text }

  // --- helpers --------------------------------------------------------------
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function money(amount, currency) {
    const value = Number(amount) || 0;
    try {
      return new Intl.NumberFormat(undefined, { style: "currency", currency: currency || "USD" }).format(value);
    } catch (_) { // unknown/invalid currency code from the document
      return value.toFixed(2) + " " + (currency || "");
    }
  }

  function totals(byCurrency) {
    const entries = Object.entries(byCurrency || {});
    return entries.length ? entries.map(([c, v]) => money(v, c)).join(" + ") : money(0, "USD");
  }

  function show(node, visible) { node.hidden = !visible; }

  function readRecent() {
    try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]").filter((v) => FOLDER_RE.test(v)); }
    catch (_) { return []; }
  }

  function saveRecent(folderId) {
    const list = [folderId, ...readRecent().filter((v) => v !== folderId)].slice(0, 5);
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(list)); } catch (_) { /* storage unavailable */ }
    renderRecent();
  }

  function renderRecent() {
    const list = readRecent();
    els.recentList.replaceChildren(...list.map((id) => {
      const chip = el("button", id, "chip");
      chip.type = "button";
      chip.addEventListener("click", () => { els.input.value = id; els.form.requestSubmit(); });
      return chip;
    }));
    show(els.recent, list.length > 0);
  }

  function download(filename, content, type) {
    const url = URL.createObjectURL(new Blob([content], { type }));
    const a = el("a");
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function csvCell(value) {
    let text = value === null || value === undefined ? "" : String(value);
    if (/^[=+\-@\t\r]/.test(text)) text = "'" + text; // block spreadsheet formula injection
    return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  // --- service status -----------------------------------------------------------
  async function refreshStatus() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      const body = await res.json();
      const ok = res.ok && body.orchestrator;
      els.status.textContent = ok ? "Service online" : "Agents unavailable";
      els.status.className = "pill " + (ok ? "pill-ok" : "pill-down");
    } catch (_) {
      els.status.textContent = "UI server unreachable";
      els.status.className = "pill pill-down";
    }
  }

  // --- progress -----------------------------------------------------------------
  function startProgress() {
    const started = Date.now();
    els.progressLabel.textContent = "Connecting to the orchestrator…";
    els.progressFill.classList.add("indeterminate");
    els.progressFill.style.width = "";
    els.progressElapsed.textContent = "";
    clearInterval(timer);
    timer = setInterval(() => {
      const s = Math.round((Date.now() - started) / 1000);
      els.progressElapsed.textContent = s < 60 ? s + "s" : Math.floor(s / 60) + "m " + (s % 60) + "s";
    }, 1000);
    show(els.progress, true);
  }

  function updateProgress(p) {
    els.progressLabel.textContent = p.label || "Working…";
    const bar = els.progressFill.parentElement;
    if (p.stage === "extracting" && p.total > 0) {
      const pct = Math.round((p.done / p.total) * 100);
      els.progressFill.classList.remove("indeterminate");
      els.progressFill.style.width = pct + "%";
      bar.setAttribute("aria-valuenow", String(pct));
    } else if (p.stage === "reporting") {
      els.progressFill.classList.remove("indeterminate");
      els.progressFill.style.width = "100%";
      bar.setAttribute("aria-valuenow", "100");
    }
  }

  function stopProgress() {
    clearInterval(timer);
    show(els.progress, false);
  }

  function setBusy(busy) {
    els.submit.disabled = busy;
    els.input.readOnly = busy;
    show(els.cancel, busy);
  }

  function showError(message) {
    els.errorMessage.textContent = message;
    show(els.error, true);
  }

  // --- results ------------------------------------------------------------------
  function renderClient(client) {
    const node = $("client-template").content.firstElementChild.cloneNode(true);
    node.dataset.name = client.client_name.toLowerCase();
    node.querySelector(".client-name").textContent = client.client_name;
    node.querySelector(".client-meta").textContent =
      client.invoice_count + (client.invoice_count === 1 ? " invoice" : " invoices");
    node.querySelector(".client-total").textContent = totals(client.totals_by_currency);

    const products = node.querySelector(".products");
    if (client.products.length) products.append(...client.products.map((p) => el("span", p, "chip")));
    else products.append(el("span", "None listed", "muted"));

    const rows = node.querySelector(".invoices");
    for (const inv of client.invoices) {
      const tr = el("tr");
      const idCell = el("td", inv.invoice_id || "(no id)");
      for (const w of inv.warnings || []) idCell.append(el("span", "⚠ " + w, "warn-note"));
      tr.append(idCell, el("td", inv.invoice_date || "—"), el("td", money(inv.total_amount, inv.currency), "num"),
        el("td", inv.source_file || "—"));
      rows.append(tr);
    }
    return node;
  }

  function renderReport(payload) {
    current = payload;
    const r = payload.report;
    $("r-folder").textContent = r.folder_id;
    $("r-generated").textContent = "Generated " + new Date(r.generated_at).toLocaleString();
    $("t-files").textContent = r.files_found;
    $("t-extracted").textContent = r.invoices_extracted;
    $("t-clients").textContent = r.clients.length;
    $("t-failed").textContent = r.failures.length;
    show(els.truncated, Boolean(r.truncated));

    els.clients.replaceChildren(...r.clients.map(renderClient));
    if (r.clients.length === 1) els.clients.firstElementChild.open = true;
    show(els.noClients, r.clients.length === 0);
    els.filter.value = "";
    show(els.filter, r.clients.length > 3);

    els.failures.replaceChildren(...r.failures.map((f) => {
      const tr = el("tr");
      const tag = el("span", f.status, "status-tag" + (f.status === "error" ? " error" : ""));
      const status = el("td");
      status.append(tag);
      tr.append(el("td", f.file_name || f.file_id), status, el("td", f.error || "—"));
      return tr;
    }));
    show(els.failuresCard, r.failures.length > 0);
    show(els.results, true);
  }

  function toCsv(report) {
    const header = ["client_name", "invoice_id", "invoice_date", "currency", "total_amount", "source_file", "warnings"];
    const lines = [header.join(",")];
    for (const c of report.clients) {
      for (const inv of c.invoices) {
        lines.push([c.client_name, inv.invoice_id, inv.invoice_date, inv.currency, inv.total_amount,
          inv.source_file, (inv.warnings || []).join("; ")].map(csvCell).join(","));
      }
    }
    return lines.join("\r\n") + "\r\n";
  }

  // --- streaming request --------------------------------------------------------
  // Minimal SSE parser over fetch(): unlike EventSource it exposes HTTP error
  // bodies and never auto-reconnects (a reconnect would re-run the report).
  async function readEvents(response, onEvent) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += value.replace(/\r\n/g, "\n");
      let idx;
      while ((idx = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        let event = "message";
        const data = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
        }
        if (data.length) onEvent(event, JSON.parse(data.join("\n")));
      }
    }
  }

  async function run(folderId) {
    controller = new AbortController();
    setBusy(true);
    show(els.error, false);
    show(els.results, false);
    startProgress();
    let finished = false;
    try {
      const res = await fetch("/api/reports/stream?folder_id=" + encodeURIComponent(folderId), {
        headers: { Accept: "text/event-stream" }, cache: "no-store", signal: controller.signal,
      });
      if (!res.ok) {
        let message = "Request failed (" + res.status + ").";
        try { message = (await res.json()).error || message; } catch (_) { /* non-JSON body */ }
        throw new Error(message);
      }
      await readEvents(res, (event, data) => {
        if (event === "progress") updateProgress(data);
        else if (event === "report") {
          finished = true;
          renderReport(data);
          saveRecent(folderId);
          history.replaceState(null, "", "?folder_id=" + encodeURIComponent(folderId));
        }
        else if (event === "failed") { finished = true; showError(data.message); }
      });
      if (!finished) throw new Error("The connection closed before the report was ready.");
    } catch (err) {
      if (err.name === "AbortError") showError("Cancelled. Work already started on the server may still finish.");
      else showError(err.message || String(err));
    } finally {
      stopProgress();
      setBusy(false);
      controller = null;
    }
  }

  // --- wiring -------------------------------------------------------------------
  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    const value = els.input.value.trim();
    const valid = FOLDER_RE.test(value);
    els.input.setAttribute("aria-invalid", String(!valid));
    els.fieldError.textContent = valid ? "" : "Enter a numeric Box folder ID (digits only).";
    show(els.fieldError, !valid);
    if (valid && !controller) run(value);
  });
  els.cancel.addEventListener("click", () => controller && controller.abort());
  els.filter.addEventListener("input", () => {
    const q = els.filter.value.trim().toLowerCase();
    for (const node of els.clients.children) node.hidden = q !== "" && !node.dataset.name.includes(q);
  });
  $("dl-json").addEventListener("click", () => current &&
    download("invoice-report-" + current.report.folder_id + ".json", JSON.stringify(current.report, null, 2), "application/json"));
  $("dl-csv").addEventListener("click", () => current &&
    download("invoice-report-" + current.report.folder_id + ".csv", toCsv(current.report), "text/csv"));
  $("copy-text").addEventListener("click", async (e) => {
    if (!current) return;
    const btn = e.currentTarget;
    try { await navigator.clipboard.writeText(current.text); btn.textContent = "Copied"; }
    catch (_) { btn.textContent = "Copy failed"; }
    setTimeout(() => { btn.textContent = "Copy text report"; }, 1500);
  });

  renderRecent();
  refreshStatus();
  // Deep link: /?folder_id=123 pre-fills and runs the report.
  const linked = new URLSearchParams(location.search).get("folder_id");
  if (linked && FOLDER_RE.test(linked)) { els.input.value = linked; els.form.requestSubmit(); }
  setInterval(refreshStatus, 30000);
})();
