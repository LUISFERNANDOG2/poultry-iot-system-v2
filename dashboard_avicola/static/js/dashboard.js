// Dashboard JavaScript. Los gases llegan en ppm desde la API; aquí no se calibra nada.
let temperatureChart, humidityChart, ammoniaChart, coChart, co2Chart, oxygenChart;
let lastRealUpdate = null;   // Timestamp de la última lectura del sensor (para mostrar en UI)
let lastApiSuccess = null;   // Momento en que live-data respondió OK (para estado de conexión)
let airVelocityChart = null;  // se crea la primera vez que se muestra la velocidad del aire
let previousLiveData = null;   // lectura anterior, para los indicadores ▲/▼

// =========================================================
// DELTA ▲/▼ ENTRE LECTURA ACTUAL Y ANTERIOR
// =========================================================

function updateDelta(elementId, current, previous, unit) {
  const el = document.getElementById(elementId);
  if (!el) return;
  if (current == null || previous == null) {
    el.replaceChildren();   // sin lectura anterior: no se muestra nada
    return;
  }
  const diff = current - previous;
  // Mostrado con 1 decimal: por debajo de 0.05 se vería como "▲ 0.0".
  if (Math.abs(diff) < 0.05) {
    el.innerHTML = '<span class="delta-neutral">— sin cambio</span>';
    return;
  }
  const sign = diff > 0 ? '▲' : '▼';
  const cls  = diff > 0 ? 'delta-up' : 'delta-down';
  el.innerHTML = `<span class="${cls}">${sign} ${Math.abs(diff).toFixed(1)} ${unit}</span>`;
}

function updateAllDeltas(current, previous) {
  if (!previous) return;
  updateDelta('temp_delta',   current.temperatura,    previous.temperatura,    '°C');
  updateDelta('hum_delta',    current.humedad,        previous.humedad,        '%');
  updateDelta('nh3_delta',    current.amoniaco,       previous.amoniaco,       'ppm');
  updateDelta('co_delta',     current.co,             previous.co,             'ppm');
  updateDelta('co2_delta',    current.co2,            previous.co2,            'ppm');
  updateDelta('oxygen_delta', current.oxigeno,        previous.oxigeno,        '%');
  updateDelta('air_velocity_delta', current.velocidad_aire, previous.velocidad_aire, 'm/s');
}

// =========================================================
// MINI ALERTAS EN DASHBOARD
// =========================================================

function escapeMiniAlertText(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[ch]);
}

async function loadMiniAlerts() {
  try {
    const res = await fetch(`${getBaseUrl()}/api/alerts?status=active&limit=3`);
    if (!res.ok) return;
    const alerts = await res.json();
    const section = document.getElementById('miniAlertsSection');
    const list    = document.getElementById('miniAlertsList');
    if (!section || !list || !Array.isArray(alerts)) return;

    if (!alerts.length) { section.style.display = 'none'; return; }

    section.style.display = '';
    list.innerHTML = alerts.map(a => {
      const dotClass = a.prioridad === 'critical' ? 'critical' : a.prioridad === 'warning' ? 'warning' : 'info';
      const ago = formatTimeAgo(new Date(a.timestamp));
      return `<div class="mini-alert-item">
        <span class="mini-alert-dot ${dotClass}"></span>
        <span>${escapeMiniAlertText(a.mensaje)} <span class="text-muted" style="font-size:0.75rem;">— ${escapeMiniAlertText(ago)}</span></span>
      </div>`;
    }).join('');
  } catch (e) { /* silencioso si falla */ }
}

// =========================================================
// VARIABLES VISIBLES
// Cada usuario elige qué variables ve en el tablero. Solo cambia la vista:
// las lecturas se siguen guardando y las alertas se siguen evaluando en la
// API aunque la variable esté oculta. La preferencia se guarda en este
// navegador, separada por usuario.
// =========================================================

// La velocidad del aire empieza apagada: no todos los nodos tienen anemómetro.
const DASHBOARD_VARIABLES = {
  temp: true, hum: true, nh3: true, co: true, co2: true, o2: true, vel: false,
};
const LEGACY_AIR_VELOCITY_KEY = 'air_velocity_enabled';

function visibleVarsStorageKey() {
  const username = (window.dashboardUser && window.dashboardUser.username) || 'anon';
  return `dashboard_visible_vars:${username}`;
}

function readStorage(key) {
  try { return localStorage.getItem(key); } catch (e) { return null; }
}

function getVisibleVars() {
  const visible = { ...DASHBOARD_VARIABLES };
  const stored = readStorage(visibleVarsStorageKey());
  if (stored) {
    try {
      const parsed = JSON.parse(stored);
      Object.keys(visible).forEach(key => {
        if (typeof parsed[key] === 'boolean') visible[key] = parsed[key];
      });
    } catch (e) { /* preferencia dañada: se usan los valores por defecto */ }
  } else if (readStorage(LEGACY_AIR_VELOCITY_KEY) === 'true') {
    visible.vel = true;  // respeta el interruptor de velocidad del aire anterior
  }
  return visible;
}

function isVariableVisible(key) {
  return getVisibleVars()[key] === true;
}

function isAirVelocityEnabled() {
  return isVariableVisible('vel');
}

// Columnas de la rejilla de tarjetas: tantas como quepan (mínimo
// SENSOR_CARD_MIN_PX cada una), repartiendo las tarjetas visibles en filas
// lo más parejas posible para no dejar huecos (6 → 3+3, 7 → 4+3).
const SENSOR_CARD_MIN_PX = 170;
const SENSOR_GRID_MAX_COLS = 7;

function layoutSensorGrid() {
  const grid = document.getElementById('sensorGrid');
  if (!grid) return;
  const visibleCount = grid.querySelectorAll('.sensor-cell:not(.var-hidden)').length;
  if (visibleCount === 0) return;
  const gap = parseFloat(getComputedStyle(grid).columnGap) || 0;
  const fit = Math.floor((grid.clientWidth + gap) / (SENSOR_CARD_MIN_PX + gap));
  const maxCols = Math.max(1, Math.min(fit, SENSOR_GRID_MAX_COLS, visibleCount));
  const rows = Math.ceil(visibleCount / maxCols);
  const cols = Math.ceil(visibleCount / rows);
  grid.style.setProperty('--sensor-cols-template', `repeat(${cols}, minmax(0, 1fr))`);
}

function setupVariableToggles() {
  const grid = document.getElementById('sensorGrid');
  if (grid && 'ResizeObserver' in window) {
    new ResizeObserver(() => layoutSensorGrid()).observe(grid);
  }
  document.querySelectorAll('[data-var-toggle]').forEach(input => {
    input.addEventListener('change', () => onVariableToggle(input.dataset.varToggle, input.checked));
  });
  applyVariableVisibility(getVisibleVars());
}

function onVariableToggle(key, enabled) {
  const visible = getVisibleVars();
  visible[key] = enabled;
  try {
    localStorage.setItem(visibleVarsStorageKey(), JSON.stringify(visible));
  } catch (e) { /* sin almacenamiento: el cambio dura hasta recargar */ }
  applyVariableVisibility(visible);
}

function applyVariableVisibility(visible) {
  Object.keys(DASHBOARD_VARIABLES).forEach(key => {
    const shown = visible[key] === true;
    document.querySelectorAll(`[data-var="${key}"]`).forEach(el => {
      el.classList.toggle('var-hidden', !shown);
    });
    const input = document.querySelector(`[data-var-toggle="${key}"]`);
    if (input) input.checked = shown;
  });

  layoutSensorGrid();
  const anyVisible = Object.keys(DASHBOARD_VARIABLES).some(key => visible[key] === true);
  const emptyMsg = document.getElementById('noVariablesMsg');
  if (emptyMsg) emptyMsg.hidden = anyVisible;

  // La gráfica de velocidad del aire se crea la primera vez que se muestra.
  if (visible.vel && !airVelocityChart) {
    const canvas = document.getElementById('airVelocityChart');
    if (canvas) {
      airVelocityChart = initChart(canvas, t('dashboard.chart_air_velocity'), null);
      const range = document.getElementById('rangeSelect');
      if (range && range.value !== 'custom') loadHistorical(range.value);
    }
  }
}

// =========================================================
// ACTUALIZACIÓN DE TARJETAS (ESTRUCTURA CORREGIDA)
// =========================================================

function updateMetricCards(data) {
  if (!data) return;

  const setMetric = (elementId, value, decimals, unit) => {
    const element = document.getElementById(elementId);
    if (!element) return;

    // Número y unidad van en elementos separados para que la unidad no
    // empuje al número ni cambie el ancho de la tarjeta.
    const numericValue = (value === null || value === undefined || value === "")
      ? NaN : Number(value);
    if (!Number.isFinite(numericValue)) {
      // El módulo no envió esta variable (sin sensor o sin respuesta):
      // se dice con texto en vez de un guion que parece un valor.
      const none = document.createElement('span');
      none.className = 'sensor-novalue';
      none.textContent = t('dashboard.no_reading');
      element.replaceChildren(none);
      return;
    }
    const number = document.createElement('span');
    number.className = 'sensor-number';
    number.textContent = numericValue.toFixed(decimals);
    const unitEl = document.createElement('span');
    unitEl.className = 'sensor-unit';
    unitEl.textContent = unit;
    element.replaceChildren(number, unitEl);
  };

  setMetric("temp", data.temperatura, 1, "°C");
  setMetric("hum", data.humedad, 1, "%");
  // Los sensores de gas no resuelven centésimas de ppm: 1 decimal basta.
  setMetric("ammonia", data.amoniaco, 1, "ppm");
  setMetric("co", data.co, 1, "ppm");
  setMetric("co2", data.co2, 0, "ppm");
  setMetric("oxygen", data.oxigeno, 1, "%");

  const airVelocityEnabled = isAirVelocityEnabled();
  if (airVelocityEnabled) {
    setMetric("air_velocity", data.velocidad_aire, 1, "m/s");
  }

  lastLiveData = data;
  applyCardStates();
}

// =========================================================
// ESTADO DE LA NAVE
// Cada tarjeta se pinta solo si su variable alcanzó un umbral (precaución,
// peligro o crítico). El oxígeno se evalúa al revés: el riesgo es que baje.
// La franja de estado resume en una frase la peor condición de la nave.
// =========================================================

const CARD_DEFS = [
  { varKey: 'temp', el: 'temp',         field: 'temperatura',    threshold: 'temperatura', label: 'dashboard.card_temp',         unit: '°C',  decimals: 1 },
  { varKey: 'hum',  el: 'hum',          field: 'humedad',        threshold: 'humedad',     label: 'dashboard.card_hum',          unit: '%',   decimals: 1 },
  { varKey: 'nh3',  el: 'ammonia',      field: 'amoniaco',       threshold: 'amoniaco',    label: 'dashboard.card_ammonia',      unit: 'ppm', decimals: 1 },
  { varKey: 'co',   el: 'co',           field: 'co',             threshold: 'co',          label: 'dashboard.card_co',           unit: 'ppm', decimals: 1 },
  { varKey: 'co2',  el: 'co2',          field: 'co2',            threshold: 'co2',         label: 'dashboard.card_co2',          unit: 'ppm', decimals: 0 },
  { varKey: 'o2',   el: 'oxygen',       field: 'oxigeno',        threshold: 'oxigeno',     label: 'dashboard.card_oxygen',       unit: '%',   decimals: 1 },
  { varKey: 'vel',  el: 'air_velocity', field: 'velocidad_aire', threshold: null,          label: 'dashboard.card_air_velocity', unit: 'm/s', decimals: 1 },
];
const STATE_RANK = { none: 0, ok: 1, warn: 2, serious: 3, crit: 4 };
const STATE_ICONS = {
  ok: 'bi-check-circle-fill', warn: 'bi-exclamation-circle-fill',
  serious: 'bi-exclamation-triangle-fill', crit: 'bi-x-octagon-fill',
  stale: 'bi-clock-history', pending: 'bi-hourglass-split', none: 'bi-sliders',
  offline: 'bi-wifi-off',
};
// El nodo publica cada 10 s; más de 60 s sin lecturas = datos viejos.
const STALE_AFTER_MS = 60000;

let currentThresholds = {};   // variable -> {valor_medio, valor_alto, valor_grave, direccion}
let lastLiveData = null;
const previousCardStates = {};

async function loadCardThresholds() {
  try {
    const res = await fetch(`${getBaseUrl()}/api/umbrales`);
    if (!res.ok) return;
    const rows = await res.json();
    currentThresholds = {};
    (Array.isArray(rows) ? rows : []).forEach(row => { currentThresholds[row.variable] = row; });
    applyCardStates();
    refreshChartThresholds();
  } catch (e) { /* sin umbrales: tarjetas neutras */ }
}

// Devuelve { state, level, limit } para un valor; state 'ok' si está en rango.
function evaluateThreshold(variable, value) {
  const th = currentThresholds[variable];
  if (!th || value === null || value === undefined || !Number.isFinite(Number(value))) {
    return { state: 'none' };
  }
  const v = Number(value);
  const lower = th.direccion === 'baja';
  const reached = limit => (lower ? v <= limit : v >= limit);
  if (reached(th.valor_grave)) return { state: 'crit', limit: th.valor_grave, lower };
  if (reached(th.valor_alto)) return { state: 'serious', limit: th.valor_alto, lower };
  if (reached(th.valor_medio)) return { state: 'warn', limit: th.valor_medio, lower };
  return { state: 'ok', lower };
}

function isLiveDataStale() {
  return !lastRealUpdate || (Date.now() - lastRealUpdate.getTime()) > STALE_AFTER_MS;
}

function formatValue(def, value) {
  return `${Number(value).toFixed(def.decimals)} ${def.unit}`;
}

function applyCardStates() {
  const stale = isLiveDataStale();
  CARD_DEFS.forEach(def => {
    const valueEl = document.getElementById(def.el);
    const card = valueEl && valueEl.closest('.sensor-card');
    if (!card) return;
    const value = lastLiveData ? lastLiveData[def.field] : null;
    const result = def.threshold && !stale ? evaluateThreshold(def.threshold, value) : { state: 'none' };
    const state = STATE_RANK[result.state] >= STATE_RANK.warn ? result.state : 'ok';

    if (previousCardStates[def.varKey] && previousCardStates[def.varKey] !== state) {
      card.classList.remove('state-changed');
      void card.offsetWidth;
      card.classList.add('state-changed');
    }
    previousCardStates[def.varKey] = state;
    card.dataset.state = state;
    card.dataset.stale = String(stale && !!lastLiveData);

    const statusEl = document.getElementById(`${def.el}_status`);
    if (statusEl) {
      statusEl.replaceChildren();
      if (state !== 'ok') {
        const icon = document.createElement('i');
        icon.className = `bi ${STATE_ICONS[state]}`;
        icon.setAttribute('aria-hidden', 'true');
        const level = document.createElement('span');
        level.textContent = t('status.level_' + state);
        const limit = document.createElement('span');
        limit.className = 'status-limit';
        limit.textContent = `${result.lower ? '≤' : '≥'} ${result.limit} ${def.unit}`;
        statusEl.append(icon, level, limit);
      }
    }
  });
  renderStatusBand();
}

function setStatusBand(state, headline, detail) {
  const band = document.getElementById('statusBand');
  if (!band) return;
  band.dataset.state = state;
  const icon = document.getElementById('statusIcon');
  if (icon) icon.className = `bi ${STATE_ICONS[state] || STATE_ICONS.pending} status-band-icon`;
  const h = document.getElementById('statusHeadline');
  if (h) { h.removeAttribute('data-i18n'); h.textContent = headline; }
  const d = document.getElementById('statusDetail');
  if (d) d.textContent = detail || '';
}

function renderStatusBand() {
  const moduleSelect = document.getElementById('moduleSelect');
  const modulo = moduleSelect && moduleSelect.value ? moduleSelect.value : '';

  if (!lastLiveData || !lastRealUpdate) {
    setStatusBand('pending', t('status.waiting'), modulo ? `${t('dashboard.lbl_module')} ${modulo}` : '');
    return;
  }
  if (isLiveDataStale()) {
    setStatusBand('stale', `${t('status.stale_title')} ${modulo}`.trim(),
      `${t('status.stale_detail')} ${formatTimeAgo(lastRealUpdate).toLowerCase()}`);
    return;
  }
  if (Object.keys(currentThresholds).length === 0) {
    setStatusBand('none', t('status.no_thresholds'), t('status.no_thresholds_detail'));
    return;
  }

  const findings = CARD_DEFS
    .filter(def => def.threshold)
    .map(def => ({ def, value: lastLiveData[def.field], ...evaluateThreshold(def.threshold, lastLiveData[def.field]) }))
    .filter(f => STATE_RANK[f.state] >= STATE_RANK.warn)
    .sort((a, b) => STATE_RANK[b.state] - STATE_RANK[a.state]);

  if (findings.length === 0) {
    const measured = CARD_DEFS.filter(def => def.threshold && currentThresholds[def.threshold] &&
      lastLiveData[def.field] !== null && lastLiveData[def.field] !== undefined).length;
    setStatusBand('ok', t('status.all_ok'), t('status.all_ok_detail').replace('{n}', measured));
    return;
  }

  const worst = findings[0];
  const name = t(worst.def.label);
  const headline = `${name} ${t('status.in_level_' + worst.state)}: ${formatValue(worst.def, worst.value)}`;
  const sign = worst.lower ? t('status.below') : t('status.above');
  let detail = `${sign} ${t('status.threshold_of_' + worst.state)} (${worst.limit} ${worst.def.unit})`;
  if (worst.def.varKey && !isVariableVisible(worst.def.varKey)) {
    detail += `. ${t('status.hidden_variable')}`;
  }
  if (findings.length > 1) {
    const others = findings.slice(1).map(f => t(f.def.label)).join(', ');
    detail += `. ${t('status.also_out')}: ${others}`;
  }
  setStatusBand(worst.state, headline, detail);
}

// =========================================================
// INICIALIZACIÓN DEL DASHBOARD
// =========================================================

async function initializeDashboard() {
  // Poblar selector de módulos desde la API
  await populateModuleSelector();
  updateParvadaInfo();

  // Configurar selector de rango
  setupRangeSelector();

  // Inicializar gráficas siempre visibles
  temperatureChart = initChart(document.getElementById('temperatureChart'), t('dashboard.chart_temp'), 'temperatura');
  humidityChart = initChart(document.getElementById('humidityChart'), t('dashboard.chart_hum'), 'humedad');
  ammoniaChart = initChart(document.getElementById('ammoniaChart'), t('dashboard.chart_nh3'), 'amoniaco');
  coChart = initChart(document.getElementById('coChart'), t('dashboard.chart_co'), 'co');
  co2Chart = initChart(document.getElementById('co2Chart'), t('dashboard.chart_co2'), 'co2');
  oxygenChart = initChart(document.getElementById('oxygenChart'), t('dashboard.chart_oxygen'), 'oxigeno');

  // La gráfica de velocidad del aire se crea en applyVariableVisibility()

  // Cargar datos iniciales (la primera lectura sin esperar al intervalo)
  updateLiveData();
  loadCardThresholds();
  loadHistorical("24h");
  loadMiniAlerts();
}

setInterval(loadCardThresholds, 60000);

// =========================================================
// FUNCIONES DE GRÁFICAS
// =========================================================

// Colores para diferentes módulos
const MODULE_COLORS = {
  'M1': { primary: '#43a047', secondary: '#43a04733' },
  'M2': { primary: '#1e88e5', secondary: '#1e88e533' },
  'M3': { primary: '#fb8c00', secondary: '#fb8c0033' },
  'M4': { primary: '#e53935', secondary: '#e5393533' },
  'M5': { primary: '#8e24aa', secondary: '#8e24aa33' }
};

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

// Líneas de umbral (precaución / peligro / crítico) dentro de la gráfica.
const thresholdLinesPlugin = {
  id: 'thresholdLines',
  afterDatasetsDraw(chart) {
    const th = chart.$thresholdVariable && currentThresholds[chart.$thresholdVariable];
    if (!th) return;
    const { ctx, chartArea: { left, right, top, bottom }, scales: { y } } = chart;
    [['valor_medio', 'warn'], ['valor_alto', 'serious'], ['valor_grave', 'crit']].forEach(([key, state]) => {
      const value = th[key];
      if (value === null || value === undefined) return;
      const py = y.getPixelForValue(value);
      if (py < top || py > bottom) return;
      ctx.save();
      ctx.strokeStyle = cssVar(`--s-${state}`);
      ctx.lineWidth = 1.5;
      ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.moveTo(left, py); ctx.lineTo(right, py); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = cssVar(`--s-${state}-ink`);
      ctx.font = "600 11px 'Inter', sans-serif";
      ctx.textAlign = 'right';
      // Junto al borde superior la etiqueta va debajo de la línea para no cortarse.
      const below = py - 16 < top;
      ctx.textBaseline = below ? 'top' : 'bottom';
      ctx.fillText(`${t('status.level_' + state)} ${value}`, right - 4, below ? py + 3 : py - 3);
      ctx.restore();
    });
  },
};

// Gráfica sin lecturas en el rango: se dice en vez de mostrar ejes vacíos.
const emptyStatePlugin = {
  id: 'emptyState',
  afterDraw(chart) {
    const hasData = chart.data.datasets[0].data.some(p => p && p.y !== null && p.y !== undefined);
    if (hasData) return;
    const { ctx, chartArea: { left, right, top, bottom } } = chart;
    ctx.save();
    ctx.fillStyle = cssVar('--c-surface');
    ctx.globalAlpha = 0.82;
    ctx.fillRect(left, top, right - left, bottom - top);
    ctx.globalAlpha = 1;
    ctx.fillStyle = cssVar('--c-ink-2');
    ctx.font = "500 13px 'Inter', sans-serif";
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    // En gráficas angostas el mensaje se parte en dos líneas.
    const text = t('dashboard.chart_no_data');
    const cx = (left + right) / 2;
    const cy = (top + bottom) / 2;
    if (ctx.measureText(text).width <= right - left - 24) {
      ctx.fillText(text, cx, cy);
    } else {
      const words = text.split(' ');
      const half = Math.ceil(words.length / 2);
      ctx.fillText(words.slice(0, half).join(' '), cx, cy - 9);
      ctx.fillText(words.slice(half).join(' '), cx, cy + 9);
    }
    ctx.restore();
  },
};

// Línea vertical bajo el cursor, para leer valor y hora.
const crosshairPlugin = {
  id: 'crosshair',
  afterDraw(chart) {
    const active = chart.tooltip && chart.tooltip.getActiveElements();
    if (!active || !active.length) return;
    const x = active[0].element.x;
    const { ctx, chartArea: { top, bottom } } = chart;
    ctx.save();
    ctx.strokeStyle = cssVar('--c-line-strong');
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke();
    ctx.restore();
  },
};

function chartThemeOptions() {
  const ink2 = cssVar('--c-ink-2');
  const grid = cssVar('--c-grid');
  return {
    ticks: { color: ink2, font: { family: "'Inter', sans-serif", size: 11 } },
    grid: { color: grid, drawTicks: false },
    border: { color: cssVar('--c-line') },
  };
}

function applyChartTheme(chart) {
  if (!chart) return;
  const theme = chartThemeOptions();
  const ds = chart.data.datasets[0];
  ds.borderColor = cssVar('--c-data');
  ds.backgroundColor = cssVar('--c-data-fill');
  ds.pointHoverBackgroundColor = cssVar('--c-data');
  ds.pointHoverBorderColor = cssVar('--c-surface');
  ['x', 'y'].forEach(axis => {
    Object.assign(chart.options.scales[axis].ticks, theme.ticks);
    Object.assign(chart.options.scales[axis].grid, theme.grid);
    chart.options.scales[axis].border = theme.border;
  });
  chart.options.scales.x.grid.display = false;
  const tip = chart.options.plugins.tooltip;
  tip.backgroundColor = cssVar('--c-surface');
  tip.titleColor = cssVar('--c-ink-2');
  tip.bodyColor = cssVar('--c-ink');
  tip.borderColor = cssVar('--c-line-strong');
  chart.update('none');
}

// Ajusta el eje Y para que se vea el umbral más cercano (precaución).
function applyChartThreshold(chart) {
  if (!chart) return;
  const th = chart.$thresholdVariable && currentThresholds[chart.$thresholdVariable];
  chart.options.scales.y.suggestedMax = undefined;
  chart.options.scales.y.suggestedMin = undefined;
  if (th) {
    if (th.direccion === 'baja') chart.options.scales.y.suggestedMin = th.valor_medio;
    else chart.options.scales.y.suggestedMax = th.valor_medio;
  }
  chart.update('none');
}

function allCharts() {
  return [temperatureChart, humidityChart, ammoniaChart, coChart, co2Chart, oxygenChart, airVelocityChart].filter(Boolean);
}

function refreshChartThresholds() {
  allCharts().forEach(applyChartThreshold);
}

document.addEventListener('themechange', () => allCharts().forEach(applyChartTheme));

function initChart(ctx, label, thresholdVariable) {
  const chart = new Chart(ctx, {
    type: 'line',
    data: {
      labels: [],
      datasets: [{
        label,
        data: [],
        borderWidth: 2,
        fill: false,
        tension: 0.25,
        // Un punto sin vecinos (tramo corto entre huecos) se dibuja como punto.
        pointRadius: ctx => {
          const d = ctx.dataset.data, i = ctx.dataIndex;
          const has = j => d[j] && d[j].y !== null && d[j].y !== undefined;
          return has(i) && !has(i - 1) && !has(i + 1) ? 3 : 0;
        },
        pointHoverRadius: 4,
        pointHoverBorderWidth: 2,
        spanGaps: false,
      }]
    },
    plugins: [thresholdLinesPlugin, crosshairPlugin, emptyStatePlugin],
    options: {
      responsive: true,
      animation: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: false },   // una sola serie: el título ya la nombra
        tooltip: {
          displayColors: false,
          borderWidth: 1,
          padding: 10,
          cornerRadius: 8,
          titleFont: { family: "'Inter', sans-serif", weight: '500', size: 11 },
          bodyFont: { family: "'Inter', sans-serif", weight: '600', size: 13 },
          callbacks: {
            label: item => `${item.formattedValue}`,
          },
        }
      },
      scales: {
        x: {
          type: 'time',
          time: {
            tooltipFormat: 'dd/MM/yyyy HH:mm:ss',
            displayFormats: {
              minute: 'HH:mm',
              hour:   'HH:mm',   // el día se muestra en la marca mayor (cambio de día)
              day:    'd MMM',
              week:   'd MMM',
              month:  'MMM yyyy',
            }
          },
          adapters: { date: { locale: 'es' } },
          bounds: 'data',
          ticks: { maxRotation: 0, autoSkipPadding: 24, align: 'inner', maxTicksLimit: 6, includeBounds: false, major: { enabled: true } },
          grid: {},
        },
        y: {
          beginAtZero: false,
          ticks: { maxTicksLimit: 6 },
          grid: {},
        }
      }
    }
  });
  chart.$thresholdVariable = thresholdVariable;
  applyChartTheme(chart);
  applyChartThreshold(chart);
  return chart;
}


function clearAllCharts() {
  // Limpiar completamente todas las gráficas
  const charts = [temperatureChart, humidityChart, ammoniaChart, coChart, co2Chart, oxygenChart, airVelocityChart];
  
  charts.forEach(chart => {
    if (chart) {
      // Limpiar datos
      chart.data.labels = [];
      chart.data.datasets[0].data = [];
      
      // Resetear escalas
      if (chart.options.scales && chart.options.scales.x) {
        chart.options.scales.x.min = null;
        chart.options.scales.x.max = null;
      }
      
      // Actualizar gráfica vacía
      chart.update('none');
    }
  });
}


function getRangeFromUI() {
  const rangeSelect = document.getElementById('rangeSelect');
  if (!rangeSelect) return null;
  const range = rangeSelect.value;
  const now = new Date();

  if (range === 'custom') {
    const from = document.getElementById('fromDate').value;
    const to   = document.getElementById('toDate').value;
    return (from && to)
      ? { min: new Date(from.replace(' ', 'T')), max: new Date(to.replace(' ', 'T')) }
      : null;
  }

  const msMap = {
    '1m': 60000, '10m': 600000, '30m': 1800000,
    '1h': 3600000, '2h': 7200000, '12h': 43200000,
    '24h': 86400000, '3d': 259200000, '7d': 604800000,
  };
  const ms = msMap[range];
  return ms ? { min: new Date(now - ms), max: now } : null;
}

function updateChart(chart, timestamps, data) {
  if (!chart) return;

  const points = [];
  (timestamps || []).forEach((timestamp, index) => {
    const rawValue = (data || [])[index];
    if (rawValue === null || rawValue === undefined || rawValue === "") return;
    const value = Number(rawValue);
    const date = parseTimestamp(timestamp);
    if (!Number.isFinite(value) || Number.isNaN(date.getTime())) return;
    points.push({ x: date.getTime(), y: value });
  });
  points.sort((a, b) => a.x - b.x);

  // Si entre dos lecturas pasa mucho más tiempo que el intervalo habitual
  // (nodo apagado, sin red), se inserta un punto nulo para cortar la línea
  // y no dibujar una recta que sugiera datos que nunca existieron.
  const steps = points.slice(1).map((p, i) => p.x - points[i].x).filter(d => d > 0).sort((a, b) => a - b);
  const typicalStep = steps.length ? steps[Math.floor(steps.length / 2)] : 0;
  const gapAfter = Math.max(typicalStep * 6, 120000);
  const series = [];
  points.forEach((p, i) => {
    if (i > 0 && p.x - points[i - 1].x > gapAfter) {
      series.push({ x: points[i - 1].x + 1, y: null });
    }
    series.push(p);
  });

  // Eje de tiempo real: un hueco de 2 h ocupa el espacio de 2 h. Empieza en
  // la primera lectura (si el módulo lleva menos tiempo que el rango, los
  // datos no quedan apretados en la orilla) y termina en "ahora", así se ve
  // si el módulo dejó de enviar.
  const x = chart.options.scales.x;
  const range = getRangeFromUI();
  x.type = 'time';
  if (range) {
    const first = points.length ? points[0].x : range.min.getTime();
    x.min = Math.max(range.min.getTime(), first);
    x.max = range.max.getTime();
  } else {
    x.min = undefined;
    x.max = undefined;
  }
  x.adapters.date.locale = window.currentLang === 'en' ? 'en' : 'es';

  chart.data.labels = [];
  chart.data.datasets[0].data = series;
  chart.update("none");
}

// =========================================================
// PARVADA: selector de módulos y semana de parvada
// =========================================================

async function populateModuleSelector() {
  const sel = document.getElementById('moduleSelect');
  if (!sel) return;
  try {
    const res = await fetch(`${getBaseUrl()}/api/modulos`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const modulos = await res.json();
    if (!modulos.length) throw new Error('empty');
    const current = sel.value;
    sel.innerHTML = '';
    modulos.forEach(m => {
      const opt = document.createElement('option');
      opt.value = m.codigo;
      let label = m.codigo;
      if (m.nave) label += ` (${m.nave.nombre}`;
      if (m.granja) label += ` · ${m.granja.nombre}`;
      if (m.nave) label += ')';
      opt.textContent = label;
      sel.appendChild(opt);
    });
    if (current && sel.querySelector(`option[value="${current}"]`)) {
      sel.value = current;
    }
  } catch {
    // Fallback si la API no responde o no hay módulos registrados
    if (!sel.options.length) {
      ['M1', 'M2'].forEach(c => {
        const opt = document.createElement('option');
        opt.value = c;
        opt.textContent = c;
        sel.appendChild(opt);
      });
    }
  }
}

async function updateParvadaInfo() {
  const sel = document.getElementById('moduleSelect');
  const card = document.getElementById('parvadaCard');
  if (!sel || !card) return;
  const modulo = sel.value;
  if (!modulo) { card.style.display = 'none'; return; }
  try {
    const res = await fetch(`${getBaseUrl()}/api/parvada/${modulo}`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (!data.parvada) { card.style.display = 'none'; setDashboardTitle(null); return; }

    const { semana, dia_semana } = data.parvada;
    const granja = data.granja ? data.granja.nombre : null;
    const nave = data.nave ? data.nave.nombre : null;

    document.getElementById('parvadaGranja').textContent = granja || '—';
    document.getElementById('parvadaNave').textContent   = nave || '—';
    document.getElementById('parvadaSemanaNum').textContent = `${t('dashboard.flock_week')} ${semana}`;
    document.getElementById('parvadaDia').textContent       = `${t('dashboard.flock_day')} ${dia_semana} ${t('dashboard.flock_of')} 7`;
    setDashboardTitle(granja && nave ? `${granja} / ${nave}` : (nave || granja));

    card.style.display = '';
  } catch {
    card.style.display = 'none';
    setDashboardTitle(null);
  }
}

// El título del tablero es el lugar (granja / nave); sin parvada, "Tablero".
function setDashboardTitle(place) {
  const title = document.getElementById('dashTitle');
  if (!title) return;
  if (place) {
    title.removeAttribute('data-i18n');
    title.textContent = place;
  } else {
    title.setAttribute('data-i18n', 'dashboard.title');
    title.textContent = t('dashboard.title');
  }
}

// =========================================================
// FUNCIONES UTILITARIAS
// =========================================================

function setupRangeSelector() {
  const rangeSelect = document.getElementById('rangeSelect');
  const customContainer = document.getElementById('customRangeContainer');
  const moduleSelect = document.getElementById('moduleSelect');

  if (!rangeSelect || !customContainer) return;

  const updateVisibility = () => {
    const isCustom = rangeSelect.value === 'custom';
    customContainer.classList.toggle('d-none', !isCustom);
    customContainer.classList.toggle('d-flex', isCustom);
  };

  // Flatpickr — date+time pickers
  const fpConfig = {
    enableTime: true,
    time_24hr: true,
    allowInput: true,
    dateFormat: 'Y-m-d H:i',
  };

  const fromPicker = flatpickr('#fromDate', {
    ...fpConfig,
    onChange(dates) {
      if (dates[0]) toPicker.set('minDate', dates[0]);
    },
  });

  const toPicker = flatpickr('#toDate', {
    ...fpConfig,
    onChange(dates) {
      if (dates[0]) fromPicker.set('maxDate', dates[0]);
    },
  });

  rangeSelect.addEventListener('change', () => {
    updateVisibility();
    if (rangeSelect.value === 'custom') {
      if (!fromPicker.selectedDates.length) {
        const now = new Date();
        const dayAgo = new Date(now - 24 * 60 * 60 * 1000);
        fromPicker.setDate(dayAgo);
        toPicker.setDate(now);
      }
    } else {
      fromPicker.clear();
      toPicker.clear();
      fromPicker.set('maxDate', null);
      toPicker.set('minDate', null);
      loadHistorical(rangeSelect.value, null, null, true);
    }
  });

  // Add module selector event listener
  if (moduleSelect) {
    moduleSelect.addEventListener('change', () => {
      updateParvadaInfo();
      // Update live data immediately
      updateLiveData();

      // Update historical data
      const range = rangeSelect.value;
      if (range === 'custom') {
        const from = document.getElementById('fromDate').value;
        const to = document.getElementById('toDate').value;
        if (from && to) loadHistorical("custom", from, to, true);
      } else {
        loadHistorical(range, null, null, true);
      }
    });
  }

  updateVisibility();
}

function getBaseUrl() {
  return window.location.origin;
}

// "2026-10-28 10:00" del selector (hora local) -> ISO en UTC para la API
function localPickerToUtcIso(value) {
  const date = new Date(String(value).trim().replace(' ', 'T'));
  return isNaN(date) ? value : date.toISOString();
}

async function fetchHistoricalData(range, from = null, to = null) {
  let url = `/api/historical?range=${encodeURIComponent(range)}`;
  if (from && to) {
    url += `&from=${encodeURIComponent(localPickerToUtcIso(from))}&to=${encodeURIComponent(localPickerToUtcIso(to))}`;
  }

  // Add module parameter
  const moduleSelect = document.getElementById('moduleSelect');
  if (moduleSelect) {
    const module = moduleSelect.value;
    url += `&house=${encodeURIComponent(module)}`;
    console.log(`Fetching data for range: ${range}, module: ${module}`);
  }

  console.log(`Final URL: ${url}`);
  
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    console.log(`Data received:`, data);
    return data;
  } catch (err) {
    console.error("Error fetching data:", err);
    return null;
  }
}

function parseTimestamp(ts) {
  let date = null;
  if (typeof ts === 'string') date = new Date(ts);
  else if (typeof ts === 'number') {
    if (ts < 10000000000) ts *= 1000;
    date = new Date(ts);
  }
  return isNaN(date) ? new Date() : date;
}

function formatTimeAgo(date) {
  const now = new Date();
  const diff = now - date;
  const seconds = Math.floor(diff / 1000);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const days = Math.floor(hours / 24);

  const rtf = new Intl.RelativeTimeFormat(window.currentLang === 'en' ? 'en' : 'es', { numeric: 'always' });
  let text;
  if (seconds < 60) text = rtf.format(-seconds, 'second');
  else if (minutes < 60) text = rtf.format(-minutes, 'minute');
  else if (hours < 24) text = rtf.format(-hours, 'hour');
  else text = rtf.format(-days, 'day');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

async function loadHistorical(range, from = null, to = null, clearFirst = false) {
  const historicalStatus =
    document.getElementById("historicalStatus") || createHistoricalStatus();

  historicalStatus.style.display = "none";

  if (clearFirst) clearAllCharts();

  const data = await fetchHistoricalData(range, from, to);

  if (!data || !data.timestamps || data.timestamps.length === 0) {
    historicalStatus.textContent = "Sin datos históricos";
    historicalStatus.className = "badge bg-warning";
    historicalStatus.style.display = "";
    return;
  }

  const chartsReady =
    temperatureChart &&
    humidityChart &&
    ammoniaChart &&
    coChart &&
    co2Chart &&
    oxygenChart;

  if (!chartsReady) {
    historicalStatus.textContent = "Gráficas no inicializadas";
    historicalStatus.className = "badge bg-warning";
    historicalStatus.style.display = "";
    return;
  }

  try {
    updateChart(temperatureChart, data.timestamps, data.temperature);
    updateChart(humidityChart, data.timestamps, data.humidity);
    updateChart(ammoniaChart, data.timestamps, data.ammonia);
    updateChart(coChart, data.timestamps, data.co);
    updateChart(co2Chart, data.timestamps, data.co2);
    updateChart(oxygenChart, data.timestamps, data.oxygen);
  } catch (error) {
    historicalStatus.textContent = `Error al graficar: ${error.message}`;
    historicalStatus.className = "badge bg-danger";
    historicalStatus.style.display = "";
    console.error("Error de gráficas:", error);
  }
  if (airVelocityChart && isAirVelocityEnabled()) {
    updateChart(airVelocityChart, data.timestamps, data.air_velocity || []);
  }
}

function applyCustomRange() {
  const from = document.getElementById('fromDate').value;
  const to = document.getElementById('toDate').value;

  if (!from || !to) {
    showDashboardAlert(t('dashboard.custom_range_required'), 'warning');
    return;
  }

  loadHistorical("custom", from, to, true);
}

// =========================================================
// DATOS EN TIEMPO REAL
// =========================================================

async function updateLiveData() {
  try {
    const moduleSelect = document.getElementById('moduleSelect');
    const module = moduleSelect ? moduleSelect.value : 'M1';

    const res = await fetch(`${getBaseUrl()}/api/live-data?modulo=${module}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);

    const data = await res.json();
    lastApiSuccess = Date.now();

    updateAllDeltas(data, previousLiveData);
    previousLiveData = data;
    updateMetricCards(data);

    if (data && data.timestamp) {
      const lastTs = parseTimestamp(data.timestamp);
      lastRealUpdate = lastTs;
      applyCardStates();

      const lastUpdateEl = document.getElementById('lastUpdate');
      if (lastUpdateEl) lastUpdateEl.textContent = formatDateTime(lastTs);
    }
  } catch (err) {
    console.error('Error actualizando live data:', err);
  }
}

// =========================================================
// MONITOREO DE CONEXIÓN
// =========================================================

setInterval(() => {
  const status  = document.getElementById("connectionStatus");
  const dot     = document.getElementById("connectionDot");
  const timeAgoEl = document.getElementById("lastUpdateTime");

  if (!lastApiSuccess) {
    if (status) status.textContent = t('status.connecting');
    if (dot)    dot.className = 'live-dot pending';
    if (timeAgoEl) timeAgoEl.textContent = "";
    return;
  }

  const apiOk = (Date.now() - lastApiSuccess) / 1000 <= 30;
  const stale = isLiveDataStale();
  let key = 'status.online';
  let dotClass = 'connected';
  if (!apiOk) { key = 'status.server_unreachable'; dotClass = 'disconnected'; }
  else if (stale) { key = 'status.no_recent_data'; dotClass = 'stale'; }

  if (status) status.textContent = t(key);
  if (dot) dot.className = `live-dot ${dotClass}`;
  if (timeAgoEl) {
    timeAgoEl.textContent = lastRealUpdate
      ? formatDateTime(lastRealUpdate, { date: false })
      : '';
  }
  // Re-evalúa estados cuando los datos envejecen aunque no lleguen lecturas.
  applyCardStates();
}, 2000);

function createHistoricalStatus() {
  const statusEl = document.createElement('span');
  statusEl.id = 'historicalStatus';
  statusEl.className = 'badge';
  statusEl.style.marginLeft = '10px';

  const connectionStatus = document.getElementById('connectionStatus');
  if (connectionStatus && connectionStatus.parentNode) {
    connectionStatus.parentNode.insertBefore(statusEl, connectionStatus.nextSibling);
  }

  return statusEl;
}

// =========================================================
// INICIALIZACIÓN Y INTERVALOS
// =========================================================

// Live data cada 1 segundo
// La actualización coincide con el firmware (5s) para ahorrar recursos
setInterval(updateLiveData, 5000); // 5000ms = 5 segundos

// Mini alertas cada 30 segundos
setInterval(loadMiniAlerts, 30000);

// Histórico cada 10 segundos
setInterval(() => {
  const range = document.getElementById('rangeSelect').value;
  if (range === 'custom') {
    const from = document.getElementById('fromDate').value;
    const to = document.getElementById('toDate').value;
    if (from && to) loadHistorical("custom", from, to);
  } else {
    loadHistorical(range);
  }
}, 10000);

// =========================================================
// GESTIÓN DE UMBRALES
// =========================================================

// Configuración de rangos para sliders de umbrales
const THRESHOLD_SLIDER_CONFIG = {
  temperatura: { min: -40, max: 125, step: 0.5 },
  humedad: { min: 0, max: 100, step: 1 },
  co: { min: 0, max: 500, step: 1 },
  co2: { min: 400, max: 5000, step: 10 },
  amoniaco: { min: 0, max: 100, step: 1 },
  oxigeno: { min: 0, max: 25, step: 0.1 }
};

// Valores sugeridos cuando una variable aún no tiene umbral (igual que
// DEFAULT_UMBRALES en la API). El oxígeno va en orden descendente: alerta al bajar.
const THRESHOLD_DEFAULTS = {
  temperatura: [25, 30, 35],
  humedad: [60, 75, 85],
  co: [10, 20, 30],
  co2: [1000, 1500, 2000],
  amoniaco: [20, 30, 40],
  oxigeno: [19.5, 19.0, 18.0],
};
const THRESHOLD_LOWER_IS_WORSE = new Set(['oxigeno']);
const THRESHOLD_LABEL_KEYS = {
  temperatura: 'dashboard.card_temp', humedad: 'dashboard.card_hum', co: 'dashboard.card_co',
  co2: 'dashboard.card_co2', amoniaco: 'dashboard.card_ammonia', oxigeno: 'dashboard.card_oxygen',
};

function getThresholdSliderConfig(variable) {
  return THRESHOLD_SLIDER_CONFIG[variable] || { min: 0, max: 100, step: 1 };
}

// ... rest of the code remains the same ...
function syncThresholdSlider(variable, level, value) {
  const slider = document.getElementById(`${variable}_${level}_slider`);
  if (!slider) return;
  const num = parseFloat(value);
  if (!isNaN(num)) slider.value = num;
}

// Sincronizar input numérico cuando cambia el slider
function syncThresholdInput(variable, level, value) {
  const input = document.getElementById(`${variable}_${level}_input`);
  if (!input) return;
  input.value = value;
}

async function loadThresholds() {
  try {
    const res = await fetch(`${getBaseUrl()}/api/umbrales`);
    if (!res.ok) throw new Error('Error loading thresholds');
    const data = await res.json();

    const tbody = document.getElementById('thresholdsTableBody');
    tbody.innerHTML = '';

    // Siempre se muestran todas las variables; las que no tienen umbral
    // guardado aparecen con los valores sugeridos.
    const order = ['temperatura', 'humedad', 'co', 'co2', 'amoniaco', 'oxigeno'];
    const saved = new Map((Array.isArray(data) ? data : []).map(item => [item.variable, item]));
    const items = order.map(variable => {
      const [medio, alto, grave] = THRESHOLD_DEFAULTS[variable];
      const current = saved.get(variable);
      return current || { variable, valor_medio: medio, valor_alto: alto, valor_grave: grave };
    });

    items.forEach(item => {
      const row = document.createElement('tr');
      const label = t(THRESHOLD_LABEL_KEYS[item.variable]);
      const directionHint = THRESHOLD_LOWER_IS_WORSE.has(item.variable)
        ? `<div class="threshold-direction">${t('dashboard.threshold_lower_hint')}</div>` : '';

      const cfg = getThresholdSliderConfig(item.variable);

      const medioVal = item.valor_medio;
      const altoVal = item.valor_alto;
      const graveVal = item.valor_grave;

      row.innerHTML = `
            <td>${label}${directionHint}</td>
            <td>
              <div class="d-flex flex-column">
                <input
                  id="${item.variable}_medio_input"
                  type="number"
                  step="${cfg.step}"
                  class="form-control form-control-sm mb-1"
                  name="${item.variable}_medio"
                  value="${medioVal}"
                  oninput="syncThresholdSlider('${item.variable}','medio', this.value)">
                <input
                  id="${item.variable}_medio_slider"
                  type="range"
                  class="form-range"
                  min="${cfg.min}"
                  max="${cfg.max}"
                  step="${cfg.step}"
                  value="${medioVal}"
                  oninput="syncThresholdInput('${item.variable}','medio', this.value)">
              </div>
            </td>
            <td>
              <div class="d-flex flex-column">
                <input
                  id="${item.variable}_alto_input"
                  type="number"
                  step="${cfg.step}"
                  class="form-control form-control-sm mb-1"
                  name="${item.variable}_alto"
                  value="${altoVal}"
                  oninput="syncThresholdSlider('${item.variable}','alto', this.value)">
                <input
                  id="${item.variable}_alto_slider"
                  type="range"
                  class="form-range"
                  min="${cfg.min}"
                  max="${cfg.max}"
                  step="${cfg.step}"
                  value="${altoVal}"
                  oninput="syncThresholdInput('${item.variable}','alto', this.value)">
              </div>
            </td>
            <td>
              <div class="d-flex flex-column">
                <input
                  id="${item.variable}_grave_input"
                  type="number"
                  step="${cfg.step}"
                  class="form-control form-control-sm mb-1"
                  name="${item.variable}_grave"
                  value="${graveVal}"
                  oninput="syncThresholdSlider('${item.variable}','grave', this.value)">
                <input
                  id="${item.variable}_grave_slider"
                  type="range"
                  class="form-range"
                  min="${cfg.min}"
                  max="${cfg.max}"
                  step="${cfg.step}"
                  value="${graveVal}"
                  oninput="syncThresholdInput('${item.variable}','grave', this.value)">
              </div>
            </td>
        `;
      tbody.appendChild(row);
    });
  } catch (err) {
    console.error('Error loading thresholds:', err);
    alert('Error cargando umbrales');
  }
}

async function saveThresholds() {
  // Solo leer los inputs numéricos (los sliders son solo para ajuste visual)
  const inputs = document.querySelectorAll('#thresholdsTableBody input[type="number"]');
  const updates = {};

  inputs.forEach(input => {
    const [variable, type] = input.name.split('_');
    if (!updates[variable]) updates[variable] = { variable: variable };

    if (type === 'medio') updates[variable].valor_medio = parseFloat(input.value);
    if (type === 'alto') updates[variable].valor_alto = parseFloat(input.value);
    if (type === 'grave') updates[variable].valor_grave = parseFloat(input.value);
  });

  const payload = Object.values(updates);

  try {
    const res = await fetch(`${getBaseUrl()}/api/umbrales`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });

    if (res.ok) {
      showDashboardAlert(t('dashboard.thresholds_saved'), 'success');
      loadCardThresholds();
      const modal = bootstrap.Modal.getInstance(document.getElementById('thresholdsModal'));
      modal.hide();
    } else {
      throw new Error(await dashboardApiError(
        res,
        t('dashboard.thresholds_error')
      ));
    }
  } catch (err) {
    console.error('Error saving thresholds:', err);
    showDashboardAlert(
      err.message || t('dashboard.thresholds_error'),
      'danger'
    );
  }
}

// Expose to window
window.saveThresholds = saveThresholds;

// Add event listener for modal open
document.addEventListener('DOMContentLoaded', () => {
  const modalEl = document.getElementById('thresholdsModal');
  if (modalEl) {
    modalEl.addEventListener('show.bs.modal', loadThresholds);
  }
});
