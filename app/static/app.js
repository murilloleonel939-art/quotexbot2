/* UI de quotexbot: sin framework, mobile-first, tema oscuro. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = {
    status: null,
    settings: null,
    lastSignalId: null,
    countdownTarget: null,
  };

  const PHASES = {
    idle: "En espera",
    searching: "Buscando activos OTC…",
    analyzing: "Analizando activos…",
    confirming: "Confirmando candidato…",
    result: "Señal emitida · esperando resultado",
    waiting: "Esperando el resultado de la operación pendiente",
    stopping: "Deteniendo… (esperando a que termine el ciclo)",
    stopped: "Motor detenido",
    error: "Error (reintentando)",
  };

  const OUTCOMES = { WIN: "WIN", LOSS: "LOSS", DOJI: "DOJI", UNKNOWN: "?" };

  function toast(message) {
    const el = $("toast");
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  async function api(path, options) {
    const response = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, options || {}));
    let body = null;
    try {
      body = await response.json();
    } catch (error) {
      body = null;
    }
    if (!response.ok) {
      const detail = body && body.detail ? body.detail : response.statusText;
      throw new Error(detail || "error de API");
    }
    return body;
  }

  // Hora local HH:MM:SS a partir de un epoch en segundos.
  function hhmmssLocal(ts) {
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  // Ventana de entrada en hora local. `entry_ts` es el INICIO de la vela que se
  // opera (no el cierre, como mostraba el bot original) y expira 60 s después.
  function fmtEntry(signal) {
    if (!signal || !signal.entry_ts) return "—";
    const start = Number(signal.entry_ts);
    const end = start + 60;
    const now = Date.now() / 1000;
    if (signal.status && signal.status !== "pending") {
      return "abrió " + hhmmssLocal(start) + " · expiró " + hhmmssLocal(end);
    }
    if (now < start) {
      return "ABRIR A LAS " + hhmmssLocal(start) + " · expira " + hhmmssLocal(end) +
             " · faltan " + Math.round(start - now) + "s para abrir";
    }
    if (now < end) {
      return "EN JUEGO · cierra " + hhmmssLocal(end) + " · quedan " + Math.round(end - now) + "s";
    }
    return "ventana " + hhmmssLocal(start) + "–" + hhmmssLocal(end) + " ya cerró";
  }

  function fmt(value, digits) {
    if (value === null || value === undefined) return "—";
    const number = Number(value);
    if (!Number.isFinite(number)) return "—";
    return number.toFixed(digits === undefined ? 2 : digits);
  }

  function fmtPrice(value) {
    if (value === null || value === undefined) return "—";
    const number = Number(value);
    if (!Number.isFinite(number)) return "—";
    const magnitude = Math.abs(number);
    if (magnitude >= 1000) return number.toFixed(2);
    if (magnitude >= 10) return number.toFixed(3);
    if (magnitude >= 1) return number.toFixed(4);
    return number.toFixed(5);
  }

  function hhmm(epochSeconds) {
    if (!epochSeconds) return "—";
    const date = new Date(Number(epochSeconds) * 1000);
    return String(date.getUTCHours()).padStart(2, "0") + ":" + String(date.getUTCMinutes()).padStart(2, "0");
  }

  // --- render -----------------------------------------------------------
  function renderStatus(status) {
    state.status = status;
    const running = Boolean(status.running);
    const phase = status.phase || "idle";

    $("engine-badge").textContent = running ? "activo" : "parado";
    $("engine-badge").className = "badge " + (running ? "on" : "off");

    const realMode = status.mode === "real";
    $("mode-badge").textContent = realMode ? (status.real_armed ? "real" : "real (sin armar)") : "papel";
    $("mode-badge").className = "badge " + (realMode ? "real" : "paper");

    $("phase-text").textContent = PHASES[phase] || phase;
    const dot = $("phase-dot");
    dot.className = "dot" + (phase === "error" ? " error" : running ? " live" : "");

    const progress = status.progress || { current: 0, total: 0 };
    const pct = progress.total ? Math.min(100, (progress.current / progress.total) * 100) : 0;
    $("progress-bar").style.width = pct + "%";
    $("current-asset").textContent = status.asset || "—";

    const bridge = status.bridge_ready
      ? "listo"
      : status.bridge_phase === "login"
        ? "haciendo login…"
        : "sin sesión";
    $("bridge-state").textContent = bridge;

    const risk = status.risk || {};
    $("risk-state").textContent =
      (risk.allowed ? "ok" : risk.reason) +
      " · " + fmt(risk.amount) + " · ops " + (risk.ops_day || 0) +
      " · pnl " + fmt(risk.pnl_day);

    if (status.last_error) {
      $("error-row").style.display = "";
      $("last-error").textContent = status.last_error;
    } else {
      $("error-row").style.display = "none";
    }

    $("btn-start").disabled = running;
    $("btn-stop").disabled = !running;

    if (status.last_signal) renderSignal(status.last_signal);
    renderStats(status.stats || {});
  }

  function renderSignal(signal) {
    $("signal-empty").hidden = true;
    $("signal-body").hidden = false;

    $("signal-asset").textContent = signal.display || signal.asset;
    const dir = (signal.direction || "").toUpperCase();
    const dirEl = $("signal-dir");
    dirEl.textContent = dir + " · " + fmt(signal.confirmacion);
    dirEl.className = "signal-dir " + (dir === "CALL" ? "call" : "put");

    $("m-conf").textContent = fmt(signal.confirmacion);
    $("m-base").textContent = fmt(signal.base);
    $("m-rsi").textContent = fmt(signal.rsi);
    $("m-adx").textContent = signal.adx === null || signal.adx === undefined ? "n/d" : fmt(signal.adx);
    $("m-entry").textContent = fmtPrice(signal.entry_price);
    // La operación es la vela EN CURSO: `entry_ts` es su minuto de apertura y
    // expira 60 s después. Se muestran AMBOS en hora local del usuario, con los
    // segundos que quedan para abrir (el original mostraba hora de Brasilia y
    // sólo el cierre, lo que llevaba a entrar una vela tarde).
    $("m-time").textContent = fmtEntry(signal);
    $("m-di").textContent = fmt(signal.plus_di) + " / " + fmt(signal.minus_di);

    const outcome = (signal.outcome || "").toUpperCase();
    const outcomeEl = $("m-outcome");
    outcomeEl.textContent = outcome ? (OUTCOMES[outcome] || outcome) : "pendiente";
    outcomeEl.style.color = outcome === "WIN" ? "var(--green)" : outcome === "LOSS" ? "var(--red)" : "var(--muted)";

    const img = $("signal-chart");
    if (signal.chart_path) {
      const url = "/api/charts/" + encodeURIComponent(signal.chart_path);
      if (img.getAttribute("src") !== url) {
        img.style.display = "";
        img.setAttribute("src", url);
      }
    } else {
      img.style.display = "none";
    }

    state.lastSignal = signal;
    state.countdownTarget = signal.status === "pending" ? Number(signal.entry_ts) : null;
    tickCountdown();
  }

  function tickCountdown() {
    const target = state.countdownTarget;
    const el = $("m-countdown");
    if (!target) {
      el.textContent = "—";
      return;
    }
    const now = Date.now() / 1000;
    const start = Number(target);
    const end = start + 60;
    if (now < start) {
      el.textContent = "abre en " + Math.round(start - now) + " s";
    } else if (now < end) {
      el.textContent = "quedan " + Math.round(end - now) + " s";
    } else {
      el.textContent = "cerrada hace " + Math.round(now - end) + " s";
    }
    // La línea de la ventana de entrada también envejece: se refresca aquí para
    // que los segundos restantes no se queden congelados.
    if (state.lastSignal) $("m-time").textContent = fmtEntry(state.lastSignal);
  }

  function renderStats(stats) {
    $("s-total").textContent = stats.resolved || 0;
    $("s-winrate").textContent = stats.win_rate === null || stats.win_rate === undefined ? "—" : fmt(stats.win_rate, 1) + "%";
    const pending = state.status && state.status.pending_count ? state.status.pending_count : null;
    $("s-pending").textContent = pending === null ? "—" : pending;
    renderByConfirmation(stats.by_confirmation || []);
  }

  function renderByConfirmation(buckets) {
    const body = $("byconf-body");
    if (!buckets.length) {
      body.innerHTML = '<tr><td colspan="5" class="muted">Sin datos.</td></tr>';
      return;
    }
    body.innerHTML = buckets
      .map((bucket) => {
        const rate = bucket.win_rate === null || bucket.win_rate === undefined ? "—" : fmt(bucket.win_rate, 1) + "%";
        return (
          "<tr><td class='mono'>" + fmt(bucket.confirmacion) + "</td><td>" + bucket.win +
          "</td><td>" + bucket.loss + "</td><td>" + bucket.doji + "</td><td>" + rate + "</td></tr>"
        );
      })
      .join("");
  }

  async function loadStats() {
    try {
      const stats = await api("/api/stats");
      renderStats(stats);
    } catch (error) {
      // el contador se queda como esté; no se disfraza de caída de API
      console.warn("stats", error);
    }
  }

  // Log del bridge en vivo: sin esto no se sabía si el login había pasado.
  async function loadBridgeLog() {
    const box = $("bridge-log");
    if (!box) return;
    try {
      const data = await api("/api/bridge-log?lines=14");
      const lines = (data.lines || []).filter(Boolean);
      box.textContent = lines.length ? lines.join("\n") : "sin actividad todavía";
      box.scrollTop = box.scrollHeight;
    } catch (error) {
      box.textContent = "no se pudo leer el registro";
    }
  }

  async function loadSignals() {
    try {
      const data = await api("/api/signals?limit=10");
      const body = $("history-body");
      if (!data.signals.length) {
        body.innerHTML = '<tr><td colspan="7" class="muted">Sin operaciones todavía.</td></tr>';
        return;
      }
      body.innerHTML = data.signals
        .map((signal) => {
          const outcome = (signal.outcome || "").toUpperCase();
          const cls = outcome === "WIN" ? "win" : outcome === "LOSS" ? "loss" : outcome === "DOJI" ? "doji" : "pending";
          const level = Number(signal.level || 0);
          const cycle = (signal.cycle_outcome || "").toUpperCase();
          // Columna Mart.: G0 = entrada, G1+ = martingala (al doble).
          const galeCell = level > 0
            ? "<span class='gale-badge'>G" + level + "</span>"
            : "<span class='muted'>—</span>";
          // Columna Ciclo: el resultado consolidado entrada + martingala.
          let cycleCell = "<span class='muted'>—</span>";
          if (cycle === "WIN") cycleCell = "<span class='win'>WIN</span>";
          else if (cycle === "WIN_GALE") cycleCell = "<span class='win'>WIN (con G1)</span>";
          else if (cycle === "LOSS") cycleCell = "<span class='loss'>LOSS</span>";
          else if (cycle === "DOJI") cycleCell = "<span class='doji'>DOJI</span>";
          const rowCls = level > 0 ? " class='gale-row'" : "";
          return (
            "<tr" + rowCls + "><td class='mono'>" + (signal.entry_ts ? new Date(Number(signal.entry_ts) * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : "—") + "</td><td>" +
            (signal.asset || "") + "</td><td>" + (signal.direction || "") + "</td><td class='mono'>" +
            fmt(signal.confirmacion) + "</td><td>" + galeCell + "</td><td class='" + cls + "'>" + (outcome || "pendiente") +
            "</td><td>" + cycleCell + "</td></tr>"
          );
        })
        .join("");
    } catch (error) {
      toast("No se pudo cargar el historial: " + error.message);
    }
  }

  async function loadSettings() {
    try {
      const data = await api("/api/settings");
      state.settings = data;
      const engine = data.engine || {};
      const risk = data.risk || {};
      $("set-min-payout").value = engine.min_payout ?? 0;
      $("set-max-assets").value = engine.max_assets ?? 20;
      $("set-min-base").value = engine.min_base ?? 66.67;
      $("set-entry-amount").value = risk.entry_amount ?? 1;
      $("set-mg-levels").value = risk.martingale_levels ?? 1;
      $("set-mg-mult").value = risk.martingale_multiplier ?? 2;
      $("set-max-ops").value = risk.max_ops_per_day ?? 20;
      $("set-goal").value = risk.daily_goal ?? 0;
      $("set-stop").value = risk.daily_stop ?? 0;
      $("set-excluded").value = (engine.excluded_assets || []).join(", ");
    } catch (error) {
      toast("No se pudieron cargar los ajustes: " + error.message);
    }
  }

  async function loadStatus() {
    let status;
    try {
      status = await api("/api/status");
    } catch (error) {
      $("phase-text").textContent = "API no disponible";
      return;
    }
    // El pintado va FUERA del try: un error de render no debe aparecer como
    // "API no disponible" (así se enmascaró un bug real del frontend).
    try {
      renderStatus(status);
    } catch (error) {
      console.error("renderStatus", error);
      $("phase-text").textContent = "error al pintar el estado";
    }
  }

  // --- acciones ---------------------------------------------------------
  async function withAction(fn, successMessage) {
    try {
      await fn();
      if (successMessage) toast(successMessage);
      await loadStatus();
      await loadSignals();
    } catch (error) {
      toast(error.message);
    }
  }

  $("btn-start").addEventListener("click", () =>
    withAction(async () => {
      const result = await api("/api/engine/start", { method: "POST" });
      // Si no arrancó, decirlo con el motivo en vez de fingir éxito.
      if (result && result.started === false) {
        throw new Error(
          "No se arrancó: " + (result.reason === "motor_deteniendose"
            ? "el motor anterior todavía se está deteniendo; espera unos segundos"
            : result.reason === "motor_ya_en_marcha"
              ? "ya hay un motor en marcha"
              : (result.reason || "motivo desconocido"))
        );
      }
    }, "Motor arrancado")
  );

  $("btn-stop").addEventListener("click", () =>
    withAction(async () => {
      const result = await api("/api/engine/stop", { method: "POST" });
      if (result && result.stopped === false && result.running) {
        throw new Error("El motor no se detuvo: sigue en marcha");
      }
    }, "Motor detenido")
  );

  $("btn-paper").addEventListener("click", () =>
    withAction(() => api("/api/mode", { method: "POST", body: JSON.stringify({ mode: "paper" }) }), "Modo papel")
  );

  const dialog = $("real-dialog");
  const openReal = () => {
    $("real-confirm-input").value = "";
    if (typeof dialog.showModal === "function") dialog.showModal();
    else toast("Tu navegador no soporta diálogos modales");
  };
  $("btn-real").addEventListener("click", openReal);
  $("btn-real-2").addEventListener("click", openReal);
  $("real-cancel").addEventListener("click", () => dialog.close());
  $("real-accept").addEventListener("click", () =>
    withAction(async () => {
      const confirm = $("real-confirm-input").value;
      const result = await api("/api/mode", { method: "POST", body: JSON.stringify({ mode: "real", confirm }) });
      dialog.close();
      return result;
    }, "Modo real armado (sin envío de órdenes)")
  );

  $("settings-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const payload = {
      engine: {
        min_payout: Number($("set-min-payout").value),
        max_assets: Number($("set-max-assets").value),
        min_base: Number($("set-min-base").value),
        excluded_assets: $("set-excluded").value
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean),
      },
      risk: {
        entry_amount: Number($("set-entry-amount").value),
        martingale_levels: Number($("set-mg-levels").value),
        martingale_multiplier: Number($("set-mg-mult").value),
        max_ops_per_day: Number($("set-max-ops").value),
        daily_goal: Number($("set-goal").value),
        daily_stop: Number($("set-stop").value),
      },
    };
    withAction(
      async () => {
        await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
        const ssid = ($("set-ssid").value || "").trim();
        if (ssid) {
          await api("/api/ssid", { method: "POST", body: JSON.stringify({ ssid }) });
          $("set-ssid").value = "";
        }
      },
      "Ajustes guardados"
    );
  });

  // --- websocket --------------------------------------------------------
  function connectSocket() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    let socket;
    try {
      socket = new WebSocket(proto + "://" + location.host + "/ws");
    } catch (error) {
      return;
    }
    socket.addEventListener("message", (event) => {
      let payload = null;
      try {
        payload = JSON.parse(event.data);
      } catch (error) {
        return;
      }
      if (payload.type === "status") {
        renderStatus(payload.data);
        return;
      }
      if (payload.type === "signal") {
        renderSignal(payload.data);
        loadSignals();
        return;
      }
      if (payload.type === "outcome") {
        loadStatus();
        loadSignals();
        return;
      }
      if (payload.type === "phase") {
        const phase = payload.data.phase;
        $("phase-text").textContent = PHASES[phase] || phase;
      }
      if (payload.type === "progress") {
        const progress = payload.data;
        $("current-asset").textContent = progress.asset || "—";
        if (progress.total) {
          $("progress-bar").style.width = Math.min(100, (progress.current / progress.total) * 100) + "%";
        }
      }
    });
    socket.addEventListener("close", () => setTimeout(connectSocket, 3000));
    socket.addEventListener("error", () => socket.close());
  }

  // --- arranque ---------------------------------------------------------
  window.addEventListener("DOMContentLoaded", async () => {
    await loadStatus();
    await loadSignals();
    await loadSettings();
    connectSocket();
    setInterval(loadStatus, 4000);
    setInterval(tickCountdown, 1000);
    setInterval(loadSignals, 20000);
    setInterval(loadStats, 20000);
    loadStats();
    loadBridgeLog();
    setInterval(loadBridgeLog, 5000);
  });
})();
