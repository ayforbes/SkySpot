// main.js
// ========================================================
// Fetch/render + sticky-table header fix with rAF batching
// and a disconnect/reconnect ResizeObserver to avoid
// "undelivered notifications" warnings.
// - Constant TBODY spacer equals THEAD height
// - When header is stuck, TBODY is translated up by that
//   height (no layout reflow / nth-child jitter).
// ========================================================

// ------- DOM helpers -------
const $  = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// Controls
const refreshBtn = $('#refreshBtn');
const autoToggle = $('#autoRefreshToggle');
const statusMsg  = $('#statusMsg');

// Tables (tbody targets)
const tbGround   = $('#tb-ground');
const tbArrive   = $('#tb-arriving');
const tbMismatch = $('#tb-mismatch');

// Optional: Back-to-top button
const toTopBtn = $('#toTop');

let autoTimer = null;

// ------- Format helpers -------
function fmtAlt(v){
  if (v == null || Number.isNaN(v)) return '—';
  if (Math.abs(v) >= 1000) return `${Math.round(v/100)/10}k ft`;
  return `${v} ft`;
}
function fmtNM(v){
  if (v == null || Number.isNaN(v)) return '—';
  return `${(+v).toFixed(1)} NM`;
}
function route(o, d){
  const oi = o?.code || 'N/A', on = o?.name || 'N/A';
  const di = d?.code || 'N/A', dn = d?.name || 'N/A';
  return `${on} (${oi}) → ${dn} (${di})`;
}

// ------- Fetch + render -------
async function fetchFlights(){
  statusMsg.textContent = 'Loading…';
  try{
    const res  = await fetch('/flights', { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok) throw new Error(data?.error?.error || data?.error || 'Fetch failed');

    const meta = data.meta || {};
    statusMsg.textContent =
      `Last updated: ${new Date().toLocaleTimeString()} • ground ${meta.on_ground ?? 0} • ar ${meta.arriving ?? 0} • mm ${meta.mismatches ?? 0}`;

    renderOnGround(tbGround,   data.buckets?.on_ground  || []);
    renderArriving(tbArrive,   data.buckets?.arriving   || []);
    renderMismatch(tbMismatch, data.buckets?.mismatches || []);

    // Recalculate sticky spacers after rows paint
    scheduleFlush();
  }catch(err){
    console.error(err);
    statusMsg.textContent = '⚠ Error loading data';
  }
}

function detailsLinks(f){
  const fr24 = `https://www.flightradar24.com/${encodeURIComponent(f.callsign || '')}/${encodeURIComponent(f.fr24_id || '')}`;
  return `<a class="btn" href="${fr24}" target="_blank" rel="noopener">FR24</a>`;
}

function renderOnGround(target, rows){
  target.innerHTML = '';
  for (const f of rows){
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${f.callsign || 'N/A'}</td>
      <td>${f.tail || 'N/A'}</td>
      <td>${f.airline || 'N/A'} ${f.airline_code ? `<span class="mono" style="color:#555;">[${f.airline_code}]</span>` : ''}</td>
      <td>${f.type || 'N/A'}</td>
      <td title="${route(f.origin, f.destination)}">${route(f.origin, f.destination)}</td>
      <td>${fmtAlt(f.alt)}</td>
      <td>${f.gspeed ?? '—'}</td>
      <td>${f.vspeed ?? '—'}</td>
      <td>${fmtNM(f.dist_nm)}</td>
      <td>${detailsLinks(f)}</td>
    `;
    target.appendChild(tr);
  }
}

function liveryMismatch(f){
  const p = (f.painted_as || '').toUpperCase();
  const o = (f.airline_code || '').toUpperCase();
  return Boolean(p && o && p !== o);
}

function renderArriving(target, rows){
  target.innerHTML = '';
  for (const f of rows){
    const tr = document.createElement('tr');
    const statusHTML = liveryMismatch(f)
      ? `<span class="badge mm">MISMATCH</span>`
      : `<span class="badge ok">OK</span>`;
    tr.innerHTML = `
      <td>${f.callsign || 'N/A'}</td>
      <td>${f.tail || 'N/A'}</td>
      <td>${f.airline || 'N/A'} ${f.airline_code ? `<span class="mono" style="color:#555;">[${f.airline_code}]</span>` : ''}</td>
      <td>${f.type || 'N/A'}</td>
      <td title="${route(f.origin, f.destination)}">${route(f.origin, f.destination)}</td>
      <td>${fmtAlt(f.alt)}</td>
      <td>${f.vspeed ?? '—'}</td>
      <td>${fmtNM(f.dist_nm)}</td>
      <td>${statusHTML}</td>
      <td>${detailsLinks(f)}</td>
    `;
    target.appendChild(tr);
  }
}

function renderMismatch(target, rows){
  target.innerHTML = '';
  for (const f of rows){
    const tr = document.createElement('tr');
    tr.classList.add('mm-row');
    tr.innerHTML = `
      <td>${f.callsign || 'N/A'}</td>
      <td>${f.tail || 'N/A'}</td>
      <td>${f.painted_as || '—'}</td>
      <td>${f.airline_code || '—'}</td>
      <td>${f.airline || 'N/A'}</td>
      <td>${f.type || 'N/A'}</td>
      <td title="${route(f.origin, f.destination)}">${route(f.origin, f.destination)}</td>
      <td>${fmtNM(f.dist_nm)}</td>
      <td>${detailsLinks(f)}</td>
    `;
    target.appendChild(tr);
  }
}

// ------- Auto-refresh -------
function startAuto(){
  if (autoTimer) clearInterval(autoTimer);
  fetchFlights();
  autoTimer = setInterval(fetchFlights, 60_000);
}
function stopAuto(){
  if (autoTimer) clearInterval(autoTimer);
  autoTimer = null;
}

// ========================================================
// Sticky header: constant spacer + visual collapse when stuck
// with RO disconnect/reconnect + rAF batching (no warnings).
// ========================================================
const gapMemo   = new WeakMap(); // table -> last header height (px number)
const stuckMemo = new WeakMap(); // table -> last stuck bool
const OBSERVED  = new Set();     // nodes we observe (tables + containers)
let ro          = null;
let flushRAF    = null;

const px = (n) => `${Math.max(0, Math.ceil(n))}px`;
const HYST = 3; // px hysteresis to avoid boundary thrash

function controlsHeight(){
  // Supports either --controls-h or legacy --sticky-top
  const cs  = getComputedStyle(document.documentElement);
  const raw = cs.getPropertyValue('--controls-h') || cs.getPropertyValue('--sticky-top') || '56';
  const v   = parseInt(raw, 10);
  return Number.isFinite(v) ? v : 56;
}

/** READ-ONLY measurement (no writes) */
function measure(table){
  const thead = table.tHead;
  const tbody = table.tBodies && table.tBodies[0];
  if (!thead || !tbody) return null;

  table.getBoundingClientRect(); // ensure layout is current
  const thRect  = thead.getBoundingClientRect();
  const tblRect = table.getBoundingClientRect();
  const gap     = Math.ceil(thRect.height);

  const topOff    = controlsHeight();
  const lastStuck = stuckMemo.get(table) || false;

  // Hysteresis: require a few px to flip states
  const canStick   = thRect.top <= (topOff - HYST) && (tblRect.bottom - thRect.height) > topOff + 0.5;
  const canUnstick = thRect.top >= (topOff + HYST) || (tblRect.bottom - thRect.height) <= topOff + 0.5;
  const isStuck    = lastStuck ? !canUnstick ? true : false
                               :  canStick   ? true : false;

  return { tbody, gap, isStuck };
}

/** APPLY writes only if values changed (prevents loops) */
function apply(table, m){
  if (!m) return;

  const lastGap   = gapMemo.get(table);
  const lastStuck = stuckMemo.get(table);

  if (lastGap !== m.gap){
    // Keep spacer ALWAYS set (constant layout height)
    m.tbody.style.setProperty('--thead-gap', px(m.gap));
    gapMemo.set(table, m.gap);
  }
  if (lastStuck !== m.isStuck){
    // While stuck, we visually pull the body up by header height via CSS transform
    m.tbody.classList.toggle('stuck', m.isStuck);
    stuckMemo.set(table, m.isStuck);
  }
}

function readAll(){
  const results = [];
  $$('table').forEach((tbl) => results.push([tbl, measure(tbl)]));
  return results;
}

function writeAll(results){
  results.forEach(([tbl, m]) => apply(tbl, m));
}

/** Start observing all relevant nodes */
function connectObserver(){
  if (!ro){
    ro = new ResizeObserver(() => {
      // DO NOT read/write here; just schedule a flush
      scheduleFlush();
    });
  }
  // (Re)attach all targets
  OBSERVED.forEach(n => ro.observe(n));
}

/** Stop observing temporarily during writes */
function disconnectObserver(){
  if (ro) ro.disconnect();
}

/** Collect targets to observe (tables + their containers) */
function collectTargets(){
  OBSERVED.clear();
  $$('table').forEach((tbl) => {
    OBSERVED.add(tbl);
    if (tbl.parentElement) OBSERVED.add(tbl.parentElement);
  });
}

/** Single rAF-batched flush: read -> disconnect -> write -> reconnect */
function flush(){
  flushRAF = null;

  // READ phase
  const measures = readAll();

  // MUTATION phase (disconnect to avoid RO feedback)
  disconnectObserver();
  writeAll(measures);

  // RECONNECT observer
  connectObserver();
}

/** Schedule a flush in the next animation frame */
function scheduleFlush(){
  if (flushRAF) return;
  flushRAF = requestAnimationFrame(flush);
}

// Hook up general triggers
window.addEventListener('scroll',  scheduleFlush, { passive: true });
window.addEventListener('resize',  scheduleFlush);
window.addEventListener('load',    () => { collectTargets(); connectObserver(); scheduleFlush(); });
if (document.fonts && document.fonts.ready) {
  document.fonts.ready.then(scheduleFlush).catch(()=>{});
}

// Public hook: call after you finish rendering rows
window.refreshStickyTables = scheduleFlush;

// ------- Events -------
if (refreshBtn) refreshBtn.addEventListener('click', fetchFlights);
if (autoToggle) autoToggle.addEventListener('change', () =>
  autoToggle.checked ? startAuto() : stopAuto()
);
window.addEventListener('load', fetchFlights);

if (toTopBtn) {
  toTopBtn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
}