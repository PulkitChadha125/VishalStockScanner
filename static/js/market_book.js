/**
 * Polls cached WebSocket book totals — non-blocking, pauses when tab is hidden.
 */
(function () {
  const API = "/api/symbols/market-book";
  const POLL_MS = 2500;

  const tbody = document.getElementById("market-book-tbody");
  const emptyRow = document.getElementById("market-book-empty");
  const updatedEl = document.getElementById("market-book-updated");
  const bannerEl = document.getElementById("market-book-banner");
  const hoursEl = document.getElementById("market-book-hours");
  const scannerEl = document.getElementById("market-book-scanner");
  const indexEl = document.getElementById("market-book-index");

  if (!tbody) return;

  let timerId = null;
  let inFlight = false;
  let abortCtrl = null;
  let lastJson = "";
  let lastGood = null;

  function formatQty(n) {
    if (n == null || Number.isNaN(n)) return "—";
    return Number(n).toLocaleString("en-IN", { maximumFractionDigits: 0 });
  }

  function formatPrice(n) {
    if (n == null || Number.isNaN(n)) return "—";
    return Number(n).toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function statusLabel(row, marketMessage) {
    switch (row.status) {
      case "live":
        return null;
      case "market_closed":
        return marketMessage || "Market not open";
      case "login_required":
        return "Log in required";
      case "waiting_totals":
        return "Waiting for book totals…";
      case "waiting":
        return "Waiting for feed…";
      default:
        return "—";
    }
  }

  function renderMixBar(bidPct) {
    const buy = Math.min(100, Math.max(0, bidPct || 0));
    const sell = 100 - buy;
    return `
      <div class="book-mix" title="Buy side ${buy.toFixed(1)}% / Sell side ${sell.toFixed(1)}%">
        <div class="book-mix__bar">
          <span class="book-mix__buy" style="width:${buy}%"></span>
          <span class="book-mix__sell" style="width:${sell}%"></span>
        </div>
        <span class="book-mix__label">${buy.toFixed(1)}% / ${sell.toFixed(1)}%</span>
      </div>
    `;
  }

  function signalBadge(signal) {
    if (!signal) return '<span class="book-signal book-signal--none">—</span>';
    const cls = signal === "BUY" ? "book-signal--buy" : "book-signal--sell";
    return `<span class="book-signal ${cls}">${escapeHtml(signal)}</span>`;
  }

  function vwapBadge(row) {
    if (row.already_traded_today) {
      return `<span class="book-signal book-signal--none" title="Already traded today">DONE</span>`;
    }
    if (!row.signal) return '<span class="book-signal book-signal--none">—</span>';
    if (row.trade_ready) {
      const cls = row.vwap_signal === "BUY" ? "book-signal--buy" : "book-signal--sell";
      return `<span class="book-signal ${cls} book-signal--ready" title="Scanner + depth + VWAP all pass">READY ${escapeHtml(row.vwap_signal)}</span>`;
    }
    if (row.vwap_ok && row.scanner_ok === false) {
      return `<span class="book-signal book-signal--none" title="${escapeHtml(row.vwap_reason || "Scanner majority does not match")}">SCANNER</span>`;
    }
    if (row.vwap_ok && row.scanner_ok && row.index_ok === false) {
      return `<span class="book-signal book-signal--none" title="${escapeHtml(row.vwap_reason || "Index candle colour does not match")}">INDEX</span>`;
    }
    if (row.vwap_signal) {
      const cls = row.vwap_signal === "BUY" ? "book-signal--buy" : "book-signal--sell";
      return `<span class="book-signal ${cls}" title="Depth + VWAP match — waiting for strategy">${escapeHtml(row.vwap_signal)}</span>`;
    }
    return `<span class="book-signal book-signal--none" title="${escapeHtml(row.vwap_reason || "VWAP not in confluence")}">BLOCKED</span>`;
  }

  function renderBanner(data) {
    if (!bannerEl) return;

    const messages = [];
    if (data.market_open === false && data.market_message) {
      messages.push(data.market_message);
      bannerEl.classList.add("market-book__banner--closed");
    } else {
      bannerEl.classList.remove("market-book__banner--closed");
    }

    if (data.trade_block_reason) {
      messages.push(data.trade_block_reason);
      bannerEl.classList.add("market-book__banner--warn");
    } else {
      bannerEl.classList.remove("market-book__banner--warn");
    }

    if (messages.length) {
      bannerEl.hidden = false;
      bannerEl.textContent = messages.join(" · ");
    } else {
      bannerEl.hidden = true;
      bannerEl.textContent = "";
    }

    if (hoursEl && data.start_time && data.stop_time) {
      const tz = data.timezone ? ` ${data.timezone}` : "";
      hoursEl.textContent = `${data.start_time}–${data.stop_time}${tz}`;
    }

    if (scannerEl) {
      const sc = data.scanner;
      if (!sc || sc.skipped) {
        scannerEl.textContent = "Scanner: skipped (empty list)";
      } else if (sc.allowed_signal) {
        scannerEl.textContent =
          `Scanner: ${sc.allowed_signal} only (${sc.buy_count} BUY / ${sc.sell_count} SELL, need ${sc.majority} of ${sc.total})`;
      } else {
        scannerEl.textContent =
          `Scanner: NEUTRAL (${sc.buy_count} BUY / ${sc.sell_count} SELL, need ${sc.majority} of ${sc.total})`;
      }
    }

    if (indexEl) {
      const ig = data.index_gate;
      indexEl.dataset.side = (ig && ig.allowed_signal) || "none";
      if (!ig || ig.skipped) {
        indexEl.textContent = "Index: off (no indexes)";
      } else if (ig.allowed_signal) {
        const colour = ig.allowed_signal === "BUY" ? "green" : "red";
        indexEl.textContent = `Index: ${ig.allowed_signal} only (all ${ig.total} ${colour})`;
      } else {
        indexEl.textContent = `Index: no trade · ${ig.reason || "waiting"}`;
      }
    }
  }

  function renderRows(data) {
    const symbols = data.symbols || [];
    const connected = data.connected;
    const marketOpen = data.market_open !== false;
    const marketMessage = data.market_message || "Market not open";

    tbody.querySelectorAll("tr:not(#market-book-empty)").forEach((r) => r.remove());

    if (!symbols.length) {
      emptyRow.hidden = false;
      if (!marketOpen) {
        emptyRow.querySelector("td").textContent = marketMessage;
      } else {
        emptyRow.querySelector("td").textContent = connected
          ? "Add symbols above to see book totals."
          : "Log in to API to see live book totals.";
      }
      return;
    }

    emptyRow.hidden = true;

    symbols.forEach((row) => {
      const tr = document.createElement("tr");
      if (row.status !== "live") {
        tr.innerHTML = `
          <td><strong>${escapeHtml(row.symbol_name)}</strong></td>
          <td colspan="8" class="market-book__status">${escapeHtml(
            statusLabel(row, marketMessage)
          )}</td>
        `;
        tbody.appendChild(tr);
        return;
      }

      tr.innerHTML = `
        <td><strong>${escapeHtml(row.symbol_name)}</strong></td>
        <td class="qty-buy">${formatQty(row.book_buy_qty)}</td>
        <td class="qty-sell">${formatQty(row.book_sell_qty)}</td>
        <td>${renderMixBar(row.bid_pct)}</td>
        <td>${formatPrice(row.bid_price)}</td>
        <td>${formatPrice(row.ask_price)}</td>
        <td>${formatPrice(row.ltp)}</td>
        <td>${signalBadge(row.signal)}</td>
        <td>${vwapBadge(row)}</td>
      `;
      tbody.appendChild(tr);
    });
  }

  async function refresh() {
    if (inFlight || document.hidden) return;

    inFlight = true;
    abortCtrl?.abort();
    abortCtrl = new AbortController();

    try {
      const res = await fetch(API, {
        signal: abortCtrl.signal,
        headers: { Accept: "application/json" },
      });
      if (!res.ok) throw new Error("fetch failed");
      const data = await res.json();
      renderBanner(data);
      if (updatedEl) {
        if (data.market_open === false) {
          updatedEl.textContent = data.now
            ? `Now ${data.now} (${data.timezone || "—"})`
            : "—";
        } else {
          const src = data.symbols?.[0]?.book_source === "rest" ? "REST" : "WS";
          const ws = data.ws_active ? src : "REST";
          updatedEl.textContent = data.updated_at
            ? `Updated ${data.updated_at} IST (${ws}, 1 API call/sec)`
            : "—";
        }
      }
      const snapshot = JSON.stringify({
        market_open: data.market_open,
        market_message: data.market_message,
        scanner: data.scanner,
        symbols: data.symbols,
      });
      lastGood = data;
      if (snapshot !== lastJson) {
        lastJson = snapshot;
        renderRows(data);
      }
    } catch (err) {
      if (err.name === "AbortError") return;
      if (lastGood) {
        if (updatedEl) updatedEl.textContent = "Update failed — showing last book";
        return;
      }
      if (updatedEl) updatedEl.textContent = "Update failed — retrying…";
    } finally {
      inFlight = false;
    }
  }

  function schedulePoll() {
    clearInterval(timerId);
    timerId = setInterval(refresh, POLL_MS);
  }

  function start() {
    refresh();
    schedulePoll();
  }

  function stop() {
    clearInterval(timerId);
    abortCtrl?.abort();
    inFlight = false;
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      abortCtrl?.abort();
      inFlight = false;
    } else {
      refresh();
    }
  });

  window.addEventListener("pagehide", stop);

  window.addEventListener("session-reset", () => {
    lastJson = "";
    lastGood = null;
    renderBanner({ market_open: false, market_message: "Session reset — log in again." });
    renderRows({
      symbols: [],
      connected: false,
      market_open: false,
      market_message: "Session reset — log in again.",
    });
    if (updatedEl) updatedEl.textContent = "Session reset";
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
