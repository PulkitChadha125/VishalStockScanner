/**
 * Index Scanner page: manage the entry and exit index filters and show each index's
 * last closed candle colour.
 */
(function () {
  const API_BASE = "/api/index-scanner";
  const STATUS_URL = `${API_BASE}/status`;
  const POLL_MS = 3000;
  const CUSTOM = "__custom__";

  const tbody = document.getElementById("index-tbody");
  const exitTbody = document.getElementById("exit-tbody");
  const modal = document.getElementById("index-modal");
  const form = document.getElementById("index-form");
  const modalTitle = document.getElementById("index-modal-title");
  const formError = document.getElementById("index-form-error");
  const presetSelect = document.getElementById("index-preset");
  const customField = document.getElementById("index-custom-field");
  const customInput = document.getElementById("index-custom");
  const tfSelect = document.getElementById("index-timeframe");
  const reasonEl = document.getElementById("index-reason");
  const exitReasonEl = document.getElementById("exit-reason");
  const exitSignalEl = document.getElementById("exit-signal");

  let editingId = null;
  let purpose = "entry"; // which filter the open form belongs to
  let statusTimer = null;
  let statusInFlight = false;
  let statusQueued = false;
  let presets = [];
  let tfLabels = {};

  function toast(message) {
    if (typeof window.showAppToast === "function") window.showAppToast(message);
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function formatPrice(value) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    return Number(value).toLocaleString("en-IN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function colourTag(status) {
    switch (status) {
      case "green":
        return '<span class="tag tag--buy">Green</span>';
      case "red":
        return '<span class="tag tag--sell">Red</span>';
      case "doji":
        return '<span class="tag tag--warn">Doji</span>';
      case "error":
        return '<span class="tag tag--sell">Error</span>';
      case "login_required":
        return '<span class="tag tag--muted">Login</span>';
      default:
        return '<span class="tag tag--muted">Waiting</span>';
    }
  }

  function candleLabel(row) {
    if (row.candle_start && row.candle_end) return `${row.candle_start} – ${row.candle_end}`;
    if (row.candle_date) return row.candle_date;
    return "—";
  }

  function allowedLabel(summary, allowed) {
    if (summary.skipped) return '<span class="tag tag--muted">Gate off</span>';
    if (allowed === "BUY") return '<span class="tag tag--buy">BUY only</span>';
    if (allowed === "SELL") return '<span class="tag tag--sell">SELL only</span>';
    return '<span class="tag tag--muted">No trade</span>';
  }

  function renderSummary(data) {
    const summary = data.summary || {};
    document.getElementById("index-summary-total").textContent = summary.total ?? 0;
    document.getElementById("index-summary-green").textContent = summary.green_count ?? 0;
    document.getElementById("index-summary-red").textContent = summary.red_count ?? 0;
    document.getElementById("index-summary-other").textContent = summary.other_count ?? 0;
    document.getElementById("index-summary-allowed").innerHTML = allowedLabel(
      summary,
      data.allowed_signal
    );

    if (summary.reason) {
      reasonEl.hidden = false;
      reasonEl.textContent = summary.reason;
      reasonEl.dataset.side = summary.skipped ? "off" : data.allowed_signal || "none";
    } else {
      reasonEl.hidden = true;
    }
  }

  function renderExit(exit) {
    const summary = exit.summary || {};
    exitReasonEl.hidden = !summary.reason;
    exitReasonEl.textContent = summary.reason || "";
    // Coloured like the candles: red candles close a BUY, green ones close a SELL.
    const candleSide = { BUY: "SELL", SELL: "BUY" }[exit.closes_side];
    exitReasonEl.dataset.side = summary.skipped ? "off" : candleSide || "none";
    if (summary.skipped) {
      exitSignalEl.innerHTML = '<span class="tag tag--muted">Exit filter off</span>';
    } else if (exit.closes_side) {
      const cls = exit.closes_side === "BUY" ? "tag--sell" : "tag--buy";
      exitSignalEl.innerHTML = `<span class="tag ${cls}">Closes ${exit.closes_side}</span>`;
    } else {
      exitSignalEl.innerHTML = '<span class="tag tag--muted">No exit</span>';
    }
  }

  function renderTable(tbody, rows) {
    tbody.querySelectorAll("tr:not(.empty-row)").forEach((tr) => tr.remove());
    tbody.querySelector(".empty-row").hidden = rows.length > 0;

    rows.forEach((r) => {
      const tr = document.createElement("tr");
      tr.dataset.status = r.status || "waiting";
      const symbolNote =
        r.display_name !== r.symbol_name
          ? `<span class="index-cell__symbol">${escapeHtml(r.symbol_name)}</span>`
          : "";
      tr.innerHTML = `
        <td data-label="Index">
          <span class="index-cell">
            <strong>${escapeHtml(r.display_name)}</strong>
            ${symbolNote}
          </span>
        </td>
        <td data-label="Timeframe">${escapeHtml(tfLabels[r.time_frame] || r.time_frame)}</td>
        <td data-label="Last closed candle" class="mono">${escapeHtml(candleLabel(r))}</td>
        <td data-label="Open" class="mono">${formatPrice(r.open)}</td>
        <td data-label="Close" class="mono">${formatPrice(r.close)}</td>
        <td data-label="Colour">
          <span class="index-colour">
            ${colourTag(r.status)}
            ${r.message ? `<span class="index-colour__note">${escapeHtml(r.message)}</span>` : ""}
          </span>
        </td>
        <td data-label="Next check" class="mono">${escapeHtml(r.next_check || "—")}</td>
        <td class="col-actions">
          <div class="action-group">
            <button type="button" class="btn btn--sm btn--edit" data-edit="${r.id}">Edit</button>
            <button type="button" class="btn btn--sm btn--delete" data-delete="${r.id}">Delete</button>
          </div>
        </td>
      `;
      tbody.appendChild(tr);
    });
  }

  async function loadStatus() {
    if (statusInFlight) {
      statusQueued = true; // refresh again once the pending one returns
      return;
    }
    statusInFlight = true;
    try {
      const res = await fetch(STATUS_URL);
      if (!res.ok) throw new Error("status failed");
      const data = await res.json();
      renderSummary(data);
      renderTable(tbody, data.symbols || []);
      const exit = data.exit || {};
      renderExit(exit);
      renderTable(exitTbody, exit.symbols || []);
      document.getElementById("index-updated").textContent = `Updated: ${data.updated_at || "—"}`;
    } catch {
      toast("Could not load index scanner status.");
    } finally {
      statusInFlight = false;
      if (statusQueued) {
        statusQueued = false;
        loadStatus();
      }
    }
  }

  async function loadOptions() {
    try {
      const res = await fetch(`${API_BASE}/options`);
      const data = await res.json();
      presets = data.presets || [];
      tfLabels = {};
      tfSelect.innerHTML = "";
      (data.timeframes || []).forEach((tf) => {
        tfLabels[tf.value] = tf.label;
        tfSelect.add(new Option(tf.label, tf.value));
      });
      presetSelect.innerHTML = "";
      presetSelect.add(new Option("Select index", ""));
      presets.forEach((p) => presetSelect.add(new Option(p.label, p.symbol)));
      presetSelect.add(new Option("Other (type Fyers symbol)…", CUSTOM));
    } catch {
      toast("Could not load index options.");
    }
  }

  function syncCustomField() {
    const custom = presetSelect.value === CUSTOM;
    customField.hidden = !custom;
    if (custom) customInput.focus();
  }

  function openModal(filter, data = null) {
    purpose = filter;
    const name = filter === "exit" ? "Exit Index" : "Entry Index";
    modalTitle.textContent = `${data ? "Edit" : "Add"} ${name}`;
    // A daily candle never closes during a trade, so it cannot be an exit.
    Array.from(tfSelect.options).forEach((opt) => {
      opt.hidden = opt.disabled = filter === "exit" && opt.value === "1d";
    });
    formError.hidden = true;
    formError.textContent = "";
    editingId = data?.id ?? null;

    const symbol = data?.symbol_name || "";
    const isPreset = presets.some((p) => p.symbol === symbol);
    presetSelect.value = !symbol ? "" : isPreset ? symbol : CUSTOM;
    customInput.value = !symbol || isPreset ? "" : symbol;
    tfSelect.value = data?.time_frame || (filter === "exit" ? "1m" : "15m");
    customField.hidden = presetSelect.value !== CUSTOM;

    modal.classList.add("is-open");
    modal.setAttribute("aria-hidden", "false");
    presetSelect.focus();
  }

  function closeModal() {
    modal.classList.remove("is-open");
    modal.setAttribute("aria-hidden", "true");
    editingId = null;
    form.reset();
    customField.hidden = true;
  }

  function showFormError(message) {
    formError.textContent = message;
    formError.hidden = false;
  }

  presetSelect.addEventListener("change", syncCustomField);

  document.getElementById("btn-add-index").addEventListener("click", () => {
    openModal("entry");
  });
  document.getElementById("btn-add-exit-index").addEventListener("click", () => {
    openModal("exit");
  });

  async function onTableClick(e) {
    const editBtn = e.target.closest("[data-edit]");
    const deleteBtn = e.target.closest("[data-delete]");

    if (editBtn) {
      const res = await fetch(`${API_BASE}/${Number(editBtn.dataset.edit)}`);
      if (!res.ok) {
        toast("Could not load index.");
        return;
      }
      const row = await res.json();
      openModal(row.purpose, row);
      return;
    }

    if (deleteBtn) {
      if (!window.confirm("Delete this index from the Index Scanner?")) return;
      const res = await fetch(`${API_BASE}/${Number(deleteBtn.dataset.delete)}`, {
        method: "DELETE",
      });
      const data = await res.json();
      if (!res.ok) {
        toast(data.error || "Delete failed.");
        return;
      }
      toast("Index deleted.");
      await loadStatus();
    }
  }
  tbody.addEventListener("click", onTableClick);
  exitTbody.addEventListener("click", onTableClick);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    formError.hidden = true;

    const preset = presetSelect.value;
    const symbol = preset === CUSTOM ? customInput.value.trim() : preset;
    if (!symbol) {
      showFormError(preset === CUSTOM ? "Type a Fyers index symbol." : "Select an index.");
      return;
    }
    if (!tfSelect.value) {
      showFormError("Select a timeframe.");
      return;
    }

    const wasEditing = Boolean(editingId);
    try {
      const res = await fetch(wasEditing ? `${API_BASE}/${editingId}` : API_BASE, {
        method: wasEditing ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol_name: symbol, time_frame: tfSelect.value, purpose }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Save failed");
      closeModal();
      toast(wasEditing ? "Index updated." : "Index added.");
      await loadStatus();
    } catch (err) {
      showFormError(err.message);
    }
  });

  modal.querySelectorAll("[data-close-modal]").forEach((el) => {
    el.addEventListener("click", closeModal);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && modal.classList.contains("is-open")) closeModal();
  });

  loadOptions().then(loadStatus);
  statusTimer = setInterval(() => {
    if (!document.hidden) loadStatus();
  }, POLL_MS);

  window.addEventListener("beforeunload", () => {
    if (statusTimer) clearInterval(statusTimer);
  });
})();
