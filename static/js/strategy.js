const STRATEGY_API = "/api/strategy";

const els = {
  apiStatus: document.getElementById("api-status"),
  strategyStatus: document.getElementById("strategy-status"),
  balanceStatus: document.getElementById("balance-status"),
  btnLogin: document.getElementById("btn-api-login"),
  btnStart: document.getElementById("btn-strategy-start"),
  btnStop: document.getElementById("btn-strategy-stop"),
  btnSaveSettings: document.getElementById("btn-save-settings"),
  startTime: document.getElementById("strategy-start-time"),
  stopTime: document.getElementById("strategy-stop-time"),
  maxTrades: document.getElementById("strategy-max-trades"),
  timezone: document.getElementById("strategy-timezone"),
  vwapEnabled: document.getElementById("strategy-vwap-enabled"),
  leverage: document.getElementById("strategy-leverage"),
  hint: document.getElementById("strategy-hint"),
  alert: document.getElementById("strategy-alert"),
};

const hasFullStrategyBar = Boolean(
  els.startTime && els.btnStart && els.btnLogin
);

let state = {
  api_connected: false,
  is_running: false,
  start_time: "09:30",
  stop_time: "15:00",
  max_trades: 2,
  timezone: "Asia/Kolkata",
  trades_taken_today: 0,
  available_balance: null,
  vwap_enabled: true,
  leverage_multiplier: 5,
};

let pollTimer = null;
let pollInFlight = false;

window.showAppToast = function showAppToast(message) {
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(showAppToast._timer);
  showAppToast._timer = setTimeout(() => {
    toast.hidden = true;
  }, 3200);
};

function toInputTime(hhmm) {
  return hhmm.length === 5 ? hhmm : "09:30";
}

function fromInputTime(value) {
  return value || "09:30";
}

function isStrategyRunning() {
  return Boolean(state.is_running || state.engine_alive);
}

function renderState() {
  if (!els.apiStatus || !els.strategyStatus) return;

  const apiOn = state.api_connected;
  const running = isStrategyRunning();

  els.apiStatus.dataset.state = apiOn ? "connected" : "disconnected";
  els.apiStatus.querySelector(".status-pill__text").textContent = apiOn
    ? "API on"
    : "API off";

  els.strategyStatus.dataset.state = running ? "running" : "stopped";
  els.strategyStatus.querySelector(".status-pill__text").textContent = running
    ? (state.closing ? "Closing" : "Running")
    : "Stopped";

  if (els.alert) {
    const alerts = state.alerts || [];
    els.alert.hidden = alerts.length === 0;
    els.alert.textContent = alerts.join("\n");
  }

  if (els.balanceStatus) {
    const balText =
      typeof state.available_balance === "number"
        ? `Balance: ₹${state.available_balance.toLocaleString(undefined, {
            maximumFractionDigits: 2,
          })}`
        : "Balance: --";
    els.balanceStatus.querySelector(".status-pill__text").textContent = balText;
  }

  if (els.btnLogin) {
    els.btnLogin.textContent = apiOn ? "Logout" : "Login";
    els.btnLogin.classList.toggle("btn--outline", !apiOn);
    els.btnLogin.classList.toggle("btn--ghost", apiOn);
  }

  if (els.btnStart) els.btnStart.disabled = running;
  if (els.btnStop) els.btnStop.disabled = !running;

  if (els.startTime) els.startTime.disabled = running;
  if (els.stopTime) els.stopTime.disabled = running;
  if (els.maxTrades) els.maxTrades.disabled = running;
  if (els.timezone) els.timezone.disabled = running;
  if (els.vwapEnabled) els.vwapEnabled.disabled = running;
  if (els.leverage) els.leverage.disabled = running;
  if (els.btnSaveSettings) els.btnSaveSettings.disabled = running;

  if (!els.hint) return;

  const max = state.max_trades ?? 2;
  const taken = state.trades_taken_today ?? 0;
  const tradesLeft = Math.max(0, max - taken);

  const tz =
    els.timezone?.value || state.timezone || "Asia/Kolkata";
  if (running && hasFullStrategyBar) {
    els.hint.textContent = `Running · ${state.start_time}–${state.stop_time} (${tz}) · ${taken}/${max} trades today (${tradesLeft} left).`;
  } else if (!apiOn && hasFullStrategyBar) {
    els.hint.textContent = `Stop → edit start/stop/timezone → Save → Start. Window uses ${tz}.`;
  } else if (hasFullStrategyBar) {
    els.hint.textContent = `${state.start_time}–${state.stop_time} (${tz}) · max ${max}/day · ${taken} used, ${tradesLeft} left.`;
  }
}

function schedulePayload() {
  const leverageRaw = els.leverage?.value ?? state.leverage_multiplier ?? 5;
  const leverage = parseFloat(leverageRaw);
  return {
    start_time: fromInputTime(els.startTime?.value || state.start_time),
    stop_time: fromInputTime(els.stopTime?.value || state.stop_time),
    max_trades: parseInt(els.maxTrades?.value || state.max_trades, 10),
    timezone: els.timezone?.value || state.timezone || "Asia/Kolkata",
    vwap_enabled: els.vwapEnabled ? els.vwapEnabled.checked : state.vwap_enabled !== false,
    leverage_multiplier: Number.isFinite(leverage) && leverage > 0 ? leverage : 5,
  };
}

function updatePolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  // Always poll so scheduler auto-start/stop updates Start/Stop buttons.
  pollTimer = setInterval(async () => {
    // Skip while hidden or while the previous poll is still pending, so a
    // slow server cannot pile up requests.
    if (pollInFlight || document.hidden) return;
    pollInFlight = true;
    try {
      state = await apiRequest(STRATEGY_API);
      renderState();
    } catch {
      // ignore background poll errors
    } finally {
      pollInFlight = false;
    }
  }, isStrategyRunning() ? 1000 : 2000);
}

async function apiRequest(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(body.error || body.message || "Request failed");
  }
  return body;
}

async function loadStrategy() {
  try {
    state = await apiRequest(STRATEGY_API);
    if (els.startTime) els.startTime.value = toInputTime(state.start_time);
    if (els.stopTime) els.stopTime.value = toInputTime(state.stop_time);
    if (els.maxTrades) els.maxTrades.value = state.max_trades ?? 2;
    if (els.timezone) {
      const tz = state.timezone || "Asia/Kolkata";
      const hasOption = [...els.timezone.options].some((o) => o.value === tz);
      els.timezone.value = hasOption ? tz : "Asia/Kolkata";
      state.timezone = els.timezone.value;
    }
    if (els.vwapEnabled) {
      els.vwapEnabled.checked = state.vwap_enabled !== false;
    }
    if (els.leverage) {
      els.leverage.value = state.leverage_multiplier ?? 5;
    }
    renderState();
    updatePolling();
  } catch {
    showAppToast("Could not load strategy settings.");
  }
}

async function saveSettings() {
  const payload = schedulePayload();
  if (els.maxTrades) {
    const maxTrades = parseInt(els.maxTrades.value, 10);
    if (!Number.isFinite(maxTrades) || maxTrades < 1) {
      showAppToast("Max trades must be at least 1.");
      return;
    }
    payload.max_trades = maxTrades;
  }
  if (!Number.isFinite(payload.leverage_multiplier) || payload.leverage_multiplier <= 0) {
    showAppToast("Leverage must be a positive number.");
    return;
  }
  try {
    state = await apiRequest(`${STRATEGY_API}/times`, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    renderState();
    updatePolling();
    showAppToast(
      hasFullStrategyBar
        ? `Settings saved: ${state.start_time}–${state.stop_time} (${state.timezone}), max ${state.max_trades}/day`
        : `VWAP filter ${state.vwap_enabled ? "enabled" : "disabled"}.`
    );
    if (window.AppLogger) {
      AppLogger.log(
        "strategy",
        `Saved settings: ${state.start_time}–${state.stop_time}, max trades ${state.max_trades}`
      );
    }
  } catch (err) {
    showAppToast(err.message);
  }
}

if (els.btnSaveSettings) {
  els.btnSaveSettings.addEventListener("click", saveSettings);
}

if (els.timezone) {
  els.timezone.addEventListener("change", () => {
    state.timezone = els.timezone.value;
    renderState();
  });
}

if (els.btnLogin) {
  els.btnLogin.addEventListener("click", async () => {
  try {
    if (state.api_connected) {
      const body = await apiRequest(`${STRATEGY_API}/logout`, { method: "POST" });
      state = body;
      showAppToast(body.message || "Logged out.");
    } else {
      const body = await apiRequest(`${STRATEGY_API}/login`, { method: "POST" });
      state = body;
      showAppToast(body.message || "Login successful (stub).");
    }
    renderState();
    updatePolling();
  } catch (err) {
    showAppToast(err.message);
  }
  });
}

if (els.btnStart) {
  els.btnStart.addEventListener("click", async () => {
  const maxTrades = parseInt(els.maxTrades?.value || state.max_trades, 10);
  if (!Number.isFinite(maxTrades) || maxTrades < 1) {
    showAppToast("Max trades must be at least 1.");
    return;
  }

  const payload = schedulePayload();
  payload.max_trades = maxTrades;
  if (!Number.isFinite(payload.leverage_multiplier) || payload.leverage_multiplier <= 0) {
    showAppToast("Leverage must be a positive number.");
    return;
  }

  try {
    const body = await apiRequest(`${STRATEGY_API}/start`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state = body;
    renderState();
    updatePolling();
    const msg =
      body.message || "Strategy started (re-logged in to Fyers).";
    showAppToast(msg);
    if (body.outside_trading_window) {
      window.alert(msg);
    }
    if (window.AppLogger) AppLogger.log("strategy", "Strategy start button clicked");
  } catch (err) {
    showAppToast(err.message);
  }
  });
}

if (els.btnStop) {
  els.btnStop.addEventListener("click", async () => {
  try {
    const body = await apiRequest(`${STRATEGY_API}/stop`, { method: "POST" });
    if (body.closing) {
      // An exit was rejected: still logged in and retrying.
      state = body;
      renderState();
      updatePolling();
      showAppToast(body.message);
      return;
    }
    state = {
      ...body,
      api_connected: false,
      is_running: false,
      available_balance: null,
    };
    renderState();
    updatePolling();
    showAppToast(body.message || "Strategy stopped and session reset.");
    window.dispatchEvent(new CustomEvent("session-reset"));
    if (window.AppLogger) AppLogger.log("strategy", "Strategy stop — session reset");
  } catch (err) {
    showAppToast(err.message);
  }
  });
}

if (els.apiStatus) {
  loadStrategy();
}
