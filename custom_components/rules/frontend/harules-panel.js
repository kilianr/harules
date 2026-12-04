/**
 * HArules custom panel — rule engine status, detail pages and rule editor.
 *
 * Registered as a HA custom panel (sidebar entry "Rules").
 * Communicates exclusively via the HArules WebSocket API and subscribes to
 * "harules_state_changed" events for live updates.
 *
 * Views (URL-routed below the panel's url_path, so back/forward + deep links work)
 * -----
 * /                 Entities tab — managed entities, status, winning rule, overrides
 * /rules            Rules tab — rules, status, enable toggle, active overrides
 * /edit/<rule>      Rule editor — visual editor built from HA's own editor
 *                   components, with YAML mode (harules-rule-editor.js)
 * /new              Rule editor for a new rule
 * /entity/<id>      Entity detail — rules targeting it, current decision,
 *                   override (with quick extend), winner timeline + history log
 * /rule/<id>        Rule detail — targets with their current winner, definition
 *
 * Entity icons are rendered with HA's own <state-badge> element so icons,
 * state colours and user/device-configured icons match every other HA view.
 */

/* -------------------------------------------------------------------------
 * Small helpers
 * ---------------------------------------------------------------------- */
const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ESC_MAP[c]);
}

const PHANTOM_PREFIX = '__phantom__';
function isPhantomId(ruleId) {
  return typeof ruleId === 'string' && ruleId.startsWith(PHANTOM_PREFIX);
}

/** Render a {property: value} mapping as compact chips. */
function propsHtml(props) {
  const entries = Object.entries(props || {});
  if (entries.length === 0) return '<span class="ts-main">—</span>';
  return entries.map(([k, v]) =>
    `<span class="prop"><span class="prop-k">${esc(k)}</span>${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</span>`
  ).join(' ');
}

function fmtDuration(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m`;
  return `${s}s`;
}

function fmtSecs(secs) {
  if (secs % 3600 === 0) return `${secs / 3600} h`;
  if (secs % 60 === 0) return `${secs / 60} min`;
  return fmtDuration(secs * 1000);
}

/* -------------------------------------------------------------------------
 * Chip / badge helpers
 * ---------------------------------------------------------------------- */
function statusChip(status) {
  const labels = {
    ok: '✓ ok',
    diverged: '⚠ diverged',
    overridden: '⤷ overridden',
    no_rule: '— no rule',
    unavailable: '✕ unavailable',
  };
  return `<span class="chip chip-${esc(status)}">${esc(labels[status] ?? status)}</span>`;
}

function ruleStatusChip(rule) {
  if (rule.conflict) return `<span class="chip chip-conflict" title="${esc(rule.conflict)}">⚠ conflict</span>`;
  if (!rule.enabled) return `<span class="chip chip-disabled">disabled</span>`;
  if (rule.active)   return `<span class="chip chip-active">active</span>`;
  return `<span class="chip chip-inactive">inactive</span>`;
}

/**
 * Rules tab rows: plain rules, plus one row per rule template with
 * its generated instances grouped under it; sorted by priority.
 */
function groupRules(rules, templates) {
  const byTpl = new Map((templates || []).map(t => [t.id, { ...t, kind: 'template', instances: [] }]));
  const top = [];
  for (const r of rules || []) {
    const t = r.template_id ? byTpl.get(r.template_id) : null;
    if (t) t.instances.push(r);
    else top.push({ ...r, kind: 'rule' });
  }
  top.push(...byTpl.values());
  const key = x => (x.is_infinity ? Infinity : Number(x.priority));
  return top.sort((a, b) => key(a) - key(b) || String(a.id).localeCompare(String(b.id)));
}

/** What a generated rule acts for: its `template_item`, else parsed from
 * "Heating off (Kitchen)" → "Kitchen". */
function instanceItem(instanceName, templateName, item) {
  if (item) return String(item);
  const n = String(instanceName ?? '');
  const t = String(templateName ?? '');
  if (t && n.startsWith(`${t} (`) && n.endsWith(')')) return n.slice(t.length + 2, -1);
  return n;
}

/** Words for a template's items, by for_each kind: [one, many, column]. */
const FOR_EACH_WORDS = {
  area: ['room', 'rooms', 'Room'],
  area_group: ['room / area group', 'rooms / area groups', 'Room / area group'],
  floor: ['floor', 'floors', 'Floor'],
  label: ['label', 'labels', 'Label'],
  device: ['device', 'devices', 'Device'],
  entity: ['entity', 'entities', 'Entity'],
  list: ['item', 'items', 'Item'],
};
function forEachWords(kind) {
  const [one, many, column] = FOR_EACH_WORDS[kind] || FOR_EACH_WORDS.list;
  return { one, many, column };
}

function templateStatusChip(t) {
  if (t.conflict) return `<span class="chip chip-conflict" title="${esc(t.conflict)}">⚠ conflict</span>`;
  if (!t.enabled) return `<span class="chip chip-disabled">disabled</span>`;
  const n = (t.instance_ids || []).length;
  if (t.active_count) return `<span class="chip chip-active">active · ${t.active_count} of ${n}</span>`;
  return `<span class="chip chip-inactive">inactive</span>`;
}

function priorityBadge(priority, isSafety, isInfinity) {
  if (isInfinity) return `<span class="priority-badge infinity">∞</span>`;
  if (isSafety)   return `<span class="priority-badge safety">${esc(priority)}</span>`;
  return `<span class="priority-badge">${esc(priority)}</span>`;
}

/* -------------------------------------------------------------------------
 * Time helpers
 * ---------------------------------------------------------------------- */
function relativeTime(isoString) {
  if (!isoString) return null;
  const dt = new Date(isoString);
  if (isNaN(dt)) return null;
  const diffMs = Date.now() - dt.getTime();
  if (diffMs < -60000) return 'in the future';  // tolerate small clock skew
  const s = Math.floor(diffMs / 1000);
  if (s < 10) return 'just now';
  if (s < 60) return `${s} s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} h ago`;
  return `${Math.floor(h / 24)} d ago`;
}

function shortDate(isoString) {
  if (!isoString) return '';
  const dt = new Date(isoString);
  if (isNaN(dt)) return '';
  return dt.toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}

function shortTime(ms) {
  return new Date(ms).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

function formatRemainingMs(remainingMs) {
  if (remainingMs === null || remainingMs === undefined) return null;
  if (remainingMs <= 0) return { text: 'expired', soon: false };
  const s = Math.floor(remainingMs / 1000);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  let text = '';
  if (h > 0) text += `${h}h `;
  if (m > 0 || h > 0) text += `${m}m `;
  text += `${sec}s`;
  return { text: text.trim(), soon: s < 300 };
}

function expiryAbsMs(expiresInSecs, loadedAt) {
  if (expiresInSecs === null || expiresInSecs === undefined) return null;
  return loadedAt + expiresInSecs * 1000;
}

/** Live-updating countdown cell (ticked by the panel's 1 s interval). */
function expiryHtml(absMs, emptyText) {
  if (!absMs) return emptyText ? `<span class="ts-main">${esc(emptyText)}</span>` : '';
  const fmt = formatRemainingMs(absMs - Date.now());
  return `<div data-expiry-abs="${absMs}">
      <span class="expiry-count ts-main${fmt && fmt.soon ? ' soon' : ''}">in ${fmt ? fmt.text : ''}</span>
      <span class="ts-abs">${shortDate(new Date(absMs).toISOString())}</span>
    </div>`;
}

/* -------------------------------------------------------------------------
 * Winner timeline
 * ---------------------------------------------------------------------- */
const TIMELINE_COLORS = [
  '#4e79a7', '#f28e2b', '#59a14f', '#b07aa1', '#76b7b2', '#edc948', '#ff9da7', '#9c755f', '#e15759',
];
const UNKNOWN_SEGMENT = '__unknown__';

/**
 * Build winner segments for the last `hours` from "winner" history events.
 * Returns { segs: [{id, a, b}], start, end }.
 */
function buildWinnerTimeline(history, record, hours, now = Date.now()) {
  const start = now - hours * 3600e3;
  const events = (history || [])
    .filter(e => e.kind === 'winner')
    .map(e => ({ t: Date.parse(e.ts), from: e.from ?? null, to: e.to ?? null }))
    .filter(e => !isNaN(e.t))
    .sort((a, b) => a.t - b.t);
  const before = events.filter(e => e.t <= start);
  const inside = events.filter(e => e.t > start);

  const segs = [];
  let cur;
  let t = start;
  if (before.length) {
    cur = before[before.length - 1].to;
  } else if (inside.length) {
    cur = inside[0].from;
  } else {
    cur = record?.winner_rule ?? null;
    const since = record?.winner_since ? Date.parse(record.winner_since) : NaN;
    if (!isNaN(since) && since > start) {
      segs.push({ id: UNKNOWN_SEGMENT, a: start, b: since });
      t = since;
    }
  }
  for (const e of inside) {
    if (e.t > t) segs.push({ id: cur, a: t, b: e.t });
    cur = e.to;
    t = Math.max(t, e.t);
  }
  if (now > t) segs.push({ id: cur, a: t, b: now });
  return { segs, start, end: now };
}

/* -------------------------------------------------------------------------
 * CSS
 * ---------------------------------------------------------------------- */
const STYLES = `
  :host {
    display: block;
    background: var(--primary-background-color);
    min-height: 100%;
    font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif);
    font-size: 14px;
    color: var(--primary-text-color);
  }

  .toolbar {
    display: flex;
    align-items: center;
    gap: 16px;
    padding: 12px 20px;
    background: var(--app-header-background-color, var(--primary-color));
    color: var(--app-header-text-color, #fff);
    box-shadow: 0 2px 4px rgba(0,0,0,.2);
    position: sticky;
    top: 0;
    z-index: 10;
  }

  .toolbar-title { font-size: 20px; font-weight: 500; flex: 1; }
  #menu-btn { display: none; margin: -8px 0 -8px -8px; color: var(--app-header-text-color, #fff); }
  :host([narrow]) #menu-btn { display: inline-block; }

  .tabs { display: flex; gap: 4px; }

  .tab-btn {
    padding: 6px 18px;
    border: none;
    border-radius: 20px;
    background: transparent;
    color: var(--app-header-text-color, #fff);
    opacity: 0.7;
    cursor: pointer;
    font-size: 14px;
    font-weight: 500;
    transition: opacity 0.15s, background 0.15s;
  }
  .tab-btn.active { background: rgba(255,255,255,0.2); opacity: 1; }
  .tab-btn:hover  { opacity: 1; }

  .content {
    padding: 20px;
    max-width: 1400px;
    margin: 0 auto;
  }

  /* Rule editor: full page with its own header (hass-subpage), like HA's editors */
  :host(.editor-mode) .toolbar { display: none; }
  :host(.editor-mode) .content { padding: 0; max-width: none; }
  #editor-host { height: 100vh; height: 100dvh; }


  /* Search bar */
  .search-bar {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 14px;
  }

  .search-input {
    flex: 1;
    max-width: 340px;
    padding: 7px 12px 7px 32px;
    border: 1px solid var(--divider-color);
    border-radius: 20px;
    background: var(--card-background-color);
    color: var(--primary-text-color);
    font-size: 14px;
    outline: none;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24'%3E%3Cpath fill='%23999' d='M9.5 3A6.5 6.5 0 0 1 16 9.5c0 1.61-.59 3.09-1.56 4.23l.27.27h.79l5 5-1.5 1.5-5-5v-.79l-.27-.27A6.516 6.516 0 0 1 9.5 16 6.5 6.5 0 0 1 3 9.5 6.5 6.5 0 0 1 9.5 3m0 2C7 5 5 7 5 9.5S7 14 9.5 14 14 12 14 9.5 12 5 9.5 5z'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: 10px center;
    transition: border-color 0.15s;
  }
  .search-input:focus { border-color: var(--primary-color); }

  .search-count {
    font-size: 13px;
    color: var(--secondary-text-color);
    white-space: nowrap;
  }

  /* Loading / error */
  .state-msg {
    text-align: center;
    padding: 48px 16px;
    color: var(--secondary-text-color);
  }

  .spinner {
    width: 36px; height: 36px;
    border: 3px solid var(--divider-color);
    border-top-color: var(--primary-color);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
    margin: 0 auto 12px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* Table */
  .data-table {
    width: 100%;
    border-collapse: collapse;
    background: var(--card-background-color);
    border-radius: 8px;
    overflow: hidden;
    box-shadow: 0 1px 3px rgba(0,0,0,0.1);
  }
  .data-table th {
    text-align: left;
    padding: 12px 16px;
    font-weight: 500;
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--secondary-text-color);
    border-bottom: 1px solid var(--divider-color);
    background: var(--table-header-background-color, var(--card-background-color));
  }
  .data-table td {
    padding: 10px 16px;
    border-bottom: 1px solid var(--divider-color);
    vertical-align: middle;
  }
  .data-table tr:last-child td { border-bottom: none; }
  .data-table tr:hover td      { background: var(--secondary-background-color); }
  .data-table tr.hidden-row    { display: none; }

  /* Chips */
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 10px;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 500;
    white-space: nowrap;
  }
  .chip-ok         { background: rgba(76,175,80,.15);  color: #388e3c; }
  .chip-diverged   { background: rgba(255,152,0,.15);  color: #e65100; }
  .chip-overridden { background: rgba(33,150,243,.15); color: #1565c0; }
  .chip-no_rule    { background: var(--divider-color); color: var(--secondary-text-color); }
  .chip-unavailable{ background: rgba(244,67,54,.15);  color: #c62828; }
  .chip-active     { background: rgba(76,175,80,.15);  color: #388e3c; }
  .chip-inactive   { background: var(--divider-color); color: var(--secondary-text-color); }
  .chip-disabled   { background: rgba(255,152,0,.15);  color: #e65100; }
  .chip-conflict   { background: rgba(244,67,54,.15);  color: #c62828; cursor: help; }
  .conflict-note   { color: #c62828; font-size: 12px; margin-top: 2px; }
  .conflict-box    { border-left: 4px solid #e53935; background: rgba(244,67,54,.08);
                     padding: 10px 14px; border-radius: 6px; margin: 0 0 16px; }
  .conflict-box ul { margin: 6px 0 0; padding-left: 18px; }
  .chip-phantom    { background: rgba(33,150,243,.15); color: #1565c0; }

  /* Priority badge */
  .priority-badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 4px;
    font-size: 12px;
    font-family: monospace;
    background: var(--secondary-background-color);
    color: var(--primary-text-color);
  }
  .priority-badge.safety   { background: rgba(244,67,54,.1);  color: #c62828; }
  .priority-badge.infinity { background: rgba(156,39,176,.1); color: #7b1fa2; }
  .priority-badge.phantom  { background: rgba(33,150,243,.1); color: #1565c0; }

  /* Timestamps */
  .ts-main { font-size: 12px; color: var(--secondary-text-color); }
  .ts-main.soon { color: #e65100; font-weight: 500; }
  .ts-abs  { font-size: 11px; color: var(--secondary-text-color); display: block; margin-top: 2px; }
  .since-stack { display: flex; flex-direction: column; gap: 2px; }
  .since-row   { display: flex; align-items: baseline; gap: 4px; }
  .since-label { font-size: 10px; color: var(--secondary-text-color); opacity: 0.7; min-width: 38px; }

  /* Buttons */
  .btn {
    padding: 4px 12px;
    border-radius: 4px;
    border: 1px solid var(--divider-color);
    background: var(--card-background-color);
    color: var(--primary-text-color);
    cursor: pointer;
    font-size: 12px;
    transition: background 0.15s;
  }
  .btn:hover    { background: var(--secondary-background-color); }
  .btn:disabled { opacity: 0.4; cursor: default; }
  .btn-danger {
    border-color: #e53935;
    color: #e53935;
  }
  .btn-danger:hover { background: rgba(229,57,53,.08); }
  .btn-primary {
    border-color: var(--primary-color);
    background: var(--primary-color);
    color: #fff;
  }
  .btn-primary:hover { opacity: 0.9; }

  /* Toggle switch */
  .toggle { position: relative; display: inline-block; width: 36px; height: 20px; }
  .toggle input { opacity: 0; width: 0; height: 0; }
  .toggle-slider {
    position: absolute; cursor: pointer; inset: 0;
    background: var(--divider-color); border-radius: 20px; transition: 0.2s;
  }
  .toggle-slider::before {
    content: '';
    position: absolute;
    width: 14px; height: 14px; left: 3px; bottom: 3px;
    background: #fff; border-radius: 50%; transition: 0.2s;
  }
  input:checked + .toggle-slider { background: var(--primary-color); }
  input:checked + .toggle-slider::before { transform: translateX(16px); }

  /* Section header */
  .section-header {
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 12px;
  }
  .section-header h2 { margin: 0; font-size: 16px; font-weight: 500; }

  .section-divider { margin: 28px 0 16px; }
  .section-divider h3 {
    margin: 0 0 12px;
    font-size: 13px;
    font-weight: 500;
    color: var(--secondary-text-color);
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }

  .count-badge {
    display: inline-flex; align-items: center; justify-content: center;
    min-width: 20px; height: 20px; padding: 0 6px;
    border-radius: 10px;
    background: var(--secondary-background-color);
    color: var(--secondary-text-color);
    font-size: 12px;
    margin-left: 8px;
  }

  /* Entity cell */
  .entity-cell { display: flex; align-items: center; gap: 4px; }
  .entity-info { display: flex; flex-direction: column; min-width: 0; }
  .entity-name { font-weight: 500; }
  .entity-id-sub { font-family: monospace; font-size: 11px; color: var(--secondary-text-color); }

  /* Rule name cell */
  .rule-name-cell { display: flex; flex-direction: column; }
  .rule-name-main { font-weight: 500; }
  .rule-id-sub { font-family: monospace; font-size: 11px; color: var(--secondary-text-color); }
  .item-sub { color: var(--secondary-text-color); }
  .data-table tr.instance-row.collapsed { display: none; }
  .data-table tr.instance-row td { background: var(--secondary-background-color, rgba(0,0,0,.03)); }
  .instance-name { padding-left: 16px; border-left: 2px solid var(--divider-color); }
  .expand-btn {
    display: inline-flex; align-items: center; gap: 2px; align-self: flex-start;
    margin-top: 2px; padding: 0 6px 0 0; border: none; background: none; cursor: pointer;
    color: var(--primary-color); font: inherit; font-size: 12px;
  }
  .expand-btn ha-icon { --mdc-icon-size: 18px; }
  .generated-note { margin-bottom: 16px; }
  .rule-ref    { font-family: monospace; font-size: 12px; color: var(--secondary-text-color); }

  /* -----------------------------------------------------------------------
   * Three-dot kebab menu
   * -------------------------------------------------------------------- */
  .kebab-btn {
    background: none;
    border: none;
    cursor: pointer;
    padding: 4px 6px;
    border-radius: 4px;
    font-size: 18px;
    line-height: 1;
    color: var(--secondary-text-color);
    transition: background 0.15s, color 0.15s;
  }
  .kebab-btn:hover { background: var(--secondary-background-color); color: var(--primary-text-color); }

  .rule-menu {
    position: fixed;
    z-index: 1000;
    background: var(--card-background-color);
    border: 1px solid var(--divider-color);
    border-radius: 6px;
    box-shadow: 0 4px 16px rgba(0,0,0,.18);
    min-width: 160px;
    padding: 4px 0;
    animation: menu-in 0.1s ease;
  }
  @keyframes menu-in { from { opacity:0; transform:scale(.95) } to { opacity:1; transform:scale(1) } }

  .rule-menu-item {
    display: block;
    width: 100%;
    padding: 9px 16px;
    border: none;
    background: none;
    text-align: left;
    cursor: pointer;
    font-size: 14px;
    color: var(--primary-text-color);
    white-space: nowrap;
    transition: background 0.1s;
  }
  .rule-menu-item:hover   { background: var(--secondary-background-color); }
  .rule-menu-item.danger  { color: #e53935; }
  .rule-menu-item.danger:hover { background: rgba(229,57,53,.08); }

  @media (max-width: 600px) {
    .content { padding: 12px; }
    .data-table th, .data-table td { padding: 8px 10px; }
    .hide-mobile { display: none; }
  }

  /* -----------------------------------------------------------------------
   * Links, icon buttons, badges
   * -------------------------------------------------------------------- */
  a.link, .link {
    color: var(--primary-color);
    text-decoration: none;
    cursor: pointer;
  }
  a.link:hover, .link:hover { text-decoration: underline; }

  .icon-btn {
    background: none;
    border: none;
    cursor: pointer;
    padding: 6px;
    border-radius: 50%;
    color: var(--secondary-text-color);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    --mdc-icon-size: 20px;
    transition: background 0.15s, color 0.15s;
  }
  .icon-btn:hover { background: var(--secondary-background-color); color: var(--primary-text-color); }
  .row-actions { display: flex; align-items: center; gap: 2px; justify-content: flex-end; white-space: nowrap; }

  state-badge.entity-badge { flex-shrink: 0; }

  /* -----------------------------------------------------------------------
   * Detail pages
   * -------------------------------------------------------------------- */
  .back-link {
    display: inline-flex; align-items: center; gap: 4px;
    margin-bottom: 12px; font-size: 13px;
    --mdc-icon-size: 18px;
  }
  .detail-header {
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
    margin-bottom: 16px;
  }
  .detail-title { display: flex; flex-direction: column; min-width: 0; flex: 1; }
  .detail-title h1 { margin: 0; font-size: 22px; font-weight: 400; }
  .detail-sub { font-family: monospace; font-size: 12px; color: var(--secondary-text-color); }
  .detail-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }

  .card {
    background: var(--card-background-color);
    border-radius: var(--ha-card-border-radius, 12px);
    box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,0.1));
    border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color));
    padding: 16px;
    margin-bottom: 16px;
  }
  .card h3 {
    margin: 0 0 12px; font-size: 15px; font-weight: 500;
    display: flex; align-items: center; gap: 8px;
  }
  .card .data-table { box-shadow: none; border-radius: 0; }
  .card-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }
  .card-grid > .card { margin-bottom: 0; min-width: 0; }
  /* Wide tables scroll inside their card instead of overflowing it. */
  .table-wrap { overflow-x: auto; max-width: 100%; }
  .card-grid + .card, .card-grid + .card-grid { margin-top: 16px; }

  .kv { display: grid; grid-template-columns: max-content 1fr; gap: 8px 16px; align-items: center; }
  .kv-k { font-size: 12px; color: var(--secondary-text-color); }

  .prop {
    display: inline-flex; align-items: baseline; gap: 4px;
    padding: 1px 7px; border-radius: 4px; margin: 1px 0;
    background: var(--secondary-background-color);
    font-size: 12px; font-family: monospace;
  }
  .prop-k { color: var(--secondary-text-color); }
  .mismatch { color: #e65100; font-weight: 500; }

  .override-box {
    border-left: 4px solid #1e88e5;
  }
  .override-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 14px; }
  .extend-custom { display: inline-flex; gap: 4px; align-items: center; }
  .extend-custom input, .extend-custom select {
    padding: 4px 8px; font-size: 13px;
    border: 1px solid var(--divider-color); border-radius: 4px;
    background: var(--card-background-color); color: var(--primary-text-color);
  }
  .extend-custom input { width: 64px; }
  .inline-error { color: #c62828; font-size: 12px; margin-top: 8px; }

  .chip-winning { background: rgba(76,175,80,.2); color: #2e7d32; }
  .chip-losing  { background: rgba(255,152,0,.15); color: #e65100; }

  /* Timeline */
  .timeline-toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
  .seg-btn { padding: 3px 10px; border-radius: 12px; }
  .seg-btn.active { background: var(--primary-color); color: #fff; border-color: var(--primary-color); }
  .timeline {
    display: flex; height: 28px; border-radius: 4px; overflow: hidden;
    background: var(--secondary-background-color);
  }
  .timeline .seg { height: 100%; min-width: 1px; }
  .timeline .seg + .seg { box-shadow: inset 1px 0 0 rgba(255,255,255,.5); }
  .seg-none { background: var(--divider-color); }
  .seg-unknown {
    background: repeating-linear-gradient(45deg, var(--divider-color) 0 4px, transparent 4px 8px);
  }
  .seg-phantom {
    background: repeating-linear-gradient(45deg, #1e88e5 0 6px, #64b5f6 6px 12px);
  }
  .timeline-axis {
    display: flex; justify-content: space-between;
    font-size: 11px; color: var(--secondary-text-color); margin-top: 4px;
  }
  .legend { display: flex; flex-wrap: wrap; gap: 6px 16px; margin-top: 10px; font-size: 12px; }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .swatch { width: 12px; height: 12px; border-radius: 3px; display: inline-block; flex-shrink: 0; }

  /* History list */
  .hist-list { list-style: none; margin: 12px 0 0; padding: 0; }
  .hist-item {
    display: grid; grid-template-columns: 110px 22px 1fr; gap: 8px;
    padding: 7px 0; border-bottom: 1px solid var(--divider-color);
    align-items: start; font-size: 13px;
  }
  .hist-item:last-child { border-bottom: none; }
  .hist-time { font-size: 12px; color: var(--secondary-text-color); }
  .hist-icon { --mdc-icon-size: 18px; color: var(--secondary-text-color); }
  .hist-icon.ok { color: #43a047; }
  .hist-icon.fail { color: #e53935; }
  .hist-icon.override { color: #1e88e5; }
  .hist-detail { font-size: 12px; color: var(--secondary-text-color); margin-top: 2px; }
  .hist-filter { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }

  pre.yaml-view {
    margin: 0; padding: 12px; overflow: auto;
    background: var(--code-editor-background-color, var(--secondary-background-color));
    border-radius: 6px; font-size: 12px; line-height: 1.5;
  }


  @media (max-width: 600px) {
    .hist-item { grid-template-columns: 80px 20px 1fr; }
    .card { padding: 12px; }
  }
`;

/* -------------------------------------------------------------------------
 * Panel web component
 * ---------------------------------------------------------------------- */
class HaRulesPanel extends HTMLElement {
  constructor() {
    super();
    this._hass      = null;
    this._panel     = null;
    this._shadow    = this.attachShadow({ mode: 'open' });

    // Data
    this._rules     = [];
    this._phantoms  = [];
    this._conflicts = [];
    this._templates = [];          // rule templates
    this._expandedTpl = new Set(); // templates whose generated rules are shown
    this._entities  = [];
    this._rulesDir  = '';
    this._loading   = true;
    this._error     = null;
    this._loadedAt  = 0;
    this._pendingLoad = false;
    this._reloadQueued = false;

    // Detail-page data
    this._entityDetail = null;   // { id, data, error, loadedAt }
    this._ruleYaml     = {};     // rule_id → { yaml, error }

    // Routing: { kind: 'tab', tab } | { kind: 'entity', id } | { kind: 'rule', id }
    this._view      = { kind: 'tab', tab: 'entities' };
    this._routePath = null;
    this._heldPath  = null;   // route held while the leave dialog is open
    this._histIdx   = history.state?.harulesIdx ?? 0;

    // Per-view UI state (kept across re-renders)
    this._entityFilter = '';
    this._ruleFilter   = '';
    this._histHours     = 24;
    this._histShowCalls = true;
    this._histLimit     = 100;
    this._extendAmount  = '';
    this._extendUnit    = '60';
    this._extendError   = null;

    // Rule editor (<harules-rule-editor>, loaded on first use)
    this._editorEl      = null;
    this._editorModule  = null;
    this._editorError   = null;
    this._narrow        = false;

    this._unsub          = null;
    this._countdownTimer = null;
    this._onLocation     = () => this._syncFromLocation();
  }

  /* -----------------------------------------------------------------------
   * HA-provided properties
   * -------------------------------------------------------------------- */
  set hass(hass) {
    const firstSet = this._hass === null;
    this._hass = hass;
    if (this._editorEl) this._editorEl.hass = hass;
    this._syncMenuButton();
    if (firstSet) this._init();
    else this._hydrateBadges();
  }

  set panel(panel) { this._panel = panel; }

  set narrow(narrow) {
    this._narrow = narrow;
    if (this._editorEl) this._editorEl.narrow = narrow;
    this.toggleAttribute('narrow', !!narrow);
    this._syncMenuButton();
  }

  /** HA's sidebar toggle — needed on phones, where the sidebar is hidden. */
  _syncMenuButton() {
    const btn = this._shadow.getElementById('menu-btn');
    if (!btn) return;
    btn.hass = this._hass;
    btn.narrow = this._narrow;
  }
  get narrow() { return this._narrow; }

  set route(route) {
    // HA passes the sub-path below the panel's url_path.
    if (route && typeof route.path === 'string') this._applyRoute(route.path);
  }

  connectedCallback() {
    window.addEventListener('location-changed', this._onLocation);
    window.addEventListener('popstate', this._onLocation);
    if (this._hass && !this._unsub) {
      this._subscribeEvents();
      this._loadData();
    }
    this._startCountdown();
  }

  disconnectedCallback() {
    window.removeEventListener('location-changed', this._onLocation);
    window.removeEventListener('popstate', this._onLocation);
    if (this._unsub) { this._unsub(); this._unsub = null; }
    this._stopCountdown();
    this._closeRuleMenu();
  }

  /* -----------------------------------------------------------------------
   * Initialisation
   * -------------------------------------------------------------------- */
  _init() {
    this._renderFrame();
    this._syncMenuButton();
    // A route may have arrived before hass; re-apply it now that we can render.
    const pending = this._routePath;
    this._routePath = null;
    if (pending !== null) this._applyRoute(pending);
    else this._syncFromLocation();
    this._ensureHaElements();
    this._loadData();
    this._subscribeEvents();
    this._startCountdown();
  }

  _subscribeEvents() {
    // hass may arrive before or after connectedCallback: subscribe only once.
    if (this._unsub || this._subscribing) return;
    this._subscribing = true;
    this._hass.connection.subscribeEvents(
      () => this._loadData(),
      'harules_state_changed'
    ).then(unsub => {
      if (this.isConnected) this._unsub = unsub;
      else unsub();
    }).catch(err => console.warn('HArules: could not subscribe to events:', err))
      .finally(() => { this._subscribing = false; });
  }

  /**
   * <state-badge> is part of HA's frontend but loaded lazily.  Creating an
   * entity row through the card helpers pulls it in; elements already in our
   * DOM upgrade automatically once it is defined.
   */
  _ensureHaElements() {
    if (customElements.get('state-badge')) return;
    customElements.whenDefined('state-badge').then(() => this._hydrateBadges());
    Promise.resolve(window.loadCardHelpers?.())
      .then(helpers => {
        if (!helpers) return;
        const anyEntity = Object.keys(this._hass?.states || {})[0];
        if (anyEntity) helpers.createRowElement({ entity: anyEntity });
      })
      .catch(err => console.debug('HArules: could not preload HA elements:', err));
  }

  /* -----------------------------------------------------------------------
   * Routing
   * -------------------------------------------------------------------- */
  _basePath() {
    return `/${this._panel?.url_path || 'harules'}`;
  }

  _syncFromLocation() {
    const base = this._basePath();
    const path = window.location.pathname;
    if (path !== base && !path.startsWith(`${base}/`)) return;  // another panel
    this._applyRoute(path.slice(base.length));
  }

  /** True when `path` leaves the editor view. */
  _leavesEditor(path) {
    return this._view.kind === 'editor' && !(path.startsWith('/edit/') || path === '/new');
  }

  _applyRoute(path) {
    path = path || '/';
    if (path === this._routePath || path === this._heldPath) return;
    // Browser back/forward away from unsaved editor changes: hold the route
    // and ask, as HA does; on Cancel go back to the editor's history entry.
    if (this._leavesEditor(path) && this._editorEl?.isDirty()) {
      this._heldPath = path;
      const fromIdx = this._histIdx;
      const toIdx = history.state?.harulesIdx;
      this._editorEl.confirmLeave().then(ok => {
        this._heldPath = null;
        if (ok) { this._applyRoute(path); return; }
        if (typeof toIdx === 'number' && typeof fromIdx === 'number' && toIdx !== fromIdx) {
          history.go(fromIdx - toIdx);  // back to the editor entry, forward history kept
        } else {
          history.pushState({ harulesIdx: fromIdx }, '', this._basePath() + this._routePath);
        }
      });
      return;
    }
    this._routePath = path;
    if (typeof history.state?.harulesIdx === 'number') this._histIdx = history.state.harulesIdx;

    const [head, ...rest] = path.split('/').filter(Boolean);
    const arg = rest.length ? decodeURIComponent(rest.join('/')) : null;
    let view;
    switch (head) {
      case 'rules':  view = { kind: 'tab', tab: 'rules' }; break;
      case 'edit':   view = arg ? { kind: 'editor', id: arg } : { kind: 'tab', tab: 'rules' }; break;
      case 'new':    view = { kind: 'editor', id: '__new__' }; break;
      case 'entity': view = arg ? { kind: 'entity', id: arg } : { kind: 'tab', tab: 'entities' }; break;
      case 'rule':   view = arg ? { kind: 'rule', id: arg } : { kind: 'tab', tab: 'rules' }; break;
      default:       view = { kind: 'tab', tab: 'entities' };
    }

    if (this._view.kind === 'editor' && view.kind !== 'editor') this._editorEl?.reset();

    this._view = view;
    if (view.kind === 'entity' && this._entityDetail?.id !== view.id) {
      this._entityDetail = null;
      this._extendError = null;
      this._histLimit = 100;
    }
    if (!this._hass) return;  // _init renders once hass arrives

    this._render();
    if (view.kind === 'entity') this._loadEntityDetail(view.id);
    if (view.kind === 'rule') this._loadRuleYaml(view.id);
    if (view.kind === 'editor') this._openEditor(view.id);
  }

  async _navigate(path, { replace = false } = {}) {
    if (this._leavesEditor(path) && !(await this._editorEl?.confirmLeave() ?? true)) return;
    const url = path === '/' ? this._basePath() : this._basePath() + path;
    // History entries carry a position (to undo a cancelled back/forward) and
    // `from`, which HA's own back handling uses.
    if (replace) {
      history.replaceState({ ...(history.state ?? {}), harulesIdx: this._histIdx }, '', url);
    } else {
      this._histIdx += 1;
      history.pushState({ from: window.location.pathname, harulesIdx: this._histIdx }, '', url);
    }
    window.dispatchEvent(new CustomEvent('location-changed', { detail: { replace } }));
    this._applyRoute(path);  // in case HA does not echo the route back
  }

  _showMoreInfo(entityId) {
    const ev = new Event('hass-more-info', { bubbles: true, composed: true });
    ev.detail = { entityId };
    this.dispatchEvent(ev);
  }

  /* -----------------------------------------------------------------------
   * Data loading
   * -------------------------------------------------------------------- */
  _loadData() {
    if (!this._hass) return;
    if (this._pendingLoad) { this._reloadQueued = true; return; }
    this._pendingLoad = true;

    const requests = [
      this._hass.callWS({ type: 'rules/list_rules' }),
      this._hass.callWS({ type: 'rules/list_entity_states' }),
    ];
    Promise.all(requests).then(([rulesRes, entitiesRes]) => {
      this._rules    = rulesRes.rules ?? [];
      this._phantoms = rulesRes.phantoms ?? [];
      this._conflicts = rulesRes.conflicts ?? [];
      this._templates = rulesRes.templates ?? [];
      this._rulesDir = rulesRes.rules_dir ?? '';
      this._entities = entitiesRes.entities ?? [];
      this._loading  = false;
      this._error    = null;
      this._loadedAt = Date.now();
      // Drop cached rule YAML only when the rule set itself changed (reload).
      const sig = JSON.stringify(this._rules.map(r => [r.id, r.name, r.priority, r.target_entities]));
      if (sig !== this._rulesSig) { this._rulesSig = sig; this._ruleYaml = {}; }
      this._refresh();
      if (this._view.kind === 'entity') this._loadEntityDetail(this._view.id);
      if (this._view.kind === 'rule') this._loadRuleYaml(this._view.id);
    }).catch(err => {
      this._error   = err.message ?? 'Failed to load HArules data';
      this._loading = false;
      // A mounted editor keeps its unsaved state; the next successful load
      // clears the error.
      if (!(this._view.kind === 'editor' && this._editorEl?.isConnected)) this._render();
    }).finally(() => {
      this._pendingLoad = false;
      if (this._reloadQueued) { this._reloadQueued = false; this._loadData(); }
    });
  }

  _loadEntityDetail(entityId) {
    if (!this._hass) return;
    this._hass.callWS({ type: 'rules/entity_detail', entity_id: entityId })
      .then(data => {
        if (this._view.kind !== 'entity' || this._view.id !== entityId) return;
        this._entityDetail = { id: entityId, data, error: null, loadedAt: Date.now() };
        this._render();
      })
      .catch(err => {
        if (this._view.kind !== 'entity' || this._view.id !== entityId) return;
        this._entityDetail = { id: entityId, data: null, error: err.message ?? String(err), loadedAt: Date.now() };
        this._render();
      });
  }

  _loadRuleYaml(ruleId) {
    if (!this._hass || this._ruleYaml[ruleId]) return;
    this._ruleYaml[ruleId] = { yaml: null, error: null, loading: true };
    this._hass.callWS({ type: 'rules/get_rule', rule_id: ruleId })
      .then(res => { this._ruleYaml[ruleId] = { yaml: res.yaml_content ?? '', error: null }; })
      .catch(err => { this._ruleYaml[ruleId] = { yaml: null, error: err.message ?? String(err) }; })
      .finally(() => { if (this._view.kind === 'rule' && this._view.id === ruleId) this._render(); });
  }

  /* -----------------------------------------------------------------------
   * Entity / rule lookups
   * -------------------------------------------------------------------- */
  _stateObj(entityId) { return this._hass?.states?.[entityId]; }

  _friendlyName(entityId) {
    return this._stateObj(entityId)?.attributes?.friendly_name
      || this._entities.find(e => e.entity_id === entityId)?.friendly_name
      || entityId;
  }

  _formatState(entityId) {
    const so = this._stateObj(entityId);
    if (!so) return 'unavailable';
    try {
      if (typeof this._hass.formatEntityState === 'function') return this._hass.formatEntityState(so);
    } catch (_) { /* fall through */ }
    return so.state;
  }

  _ruleName(ruleId) {
    if (isPhantomId(ruleId) || ruleId === '__manual__') return 'Manual override';
    return this._rules.find(r => r.id === ruleId)?.name
      ?? this._templateById(ruleId)?.name ?? ruleId;
  }

  _templateById(id) { return this._templates.find(t => t.id === id) ?? null; }

  /** The template a generated rule belongs to (null for plain rules). */
  _parentTemplate(ruleId) {
    const tid = this._rules.find(r => r.id === ruleId)?.template_id;
    return tid ? this._templateById(tid) : null;
  }

  /** The rule the user wrote: a generated rule's template, else the rule itself. */
  _parentId(ruleId) { return this._parentTemplate(ruleId)?.id ?? ruleId; }

  /** Clickable reference to a rule (or override chip for phantoms). */
  _ruleLink(ruleId, entityId = null) {
    if (!ruleId) return '<span class="ts-main">—</span>';
    if (isPhantomId(ruleId) || ruleId === '__manual__') {
      const eid = entityId || (isPhantomId(ruleId) ? ruleId.slice(PHANTOM_PREFIX.length) : null);
      return eid
        ? `<a class="chip chip-phantom link" data-nav="/entity/${encodeURIComponent(eid)}">⤷ Manual override</a>`
        : '<span class="chip chip-phantom">⤷ Manual override</span>';
    }
    // A generated rule is shown as its template (the rule the user wrote),
    // with the item (room, device, …) it acts for.
    const tpl = this._parentTemplate(ruleId);
    if (tpl) {
      const item = instanceItem(this._ruleName(ruleId), tpl.name, this._rules.find(r => r.id === ruleId)?.template_item);
      return `<a class="link" data-nav="/rule/${encodeURIComponent(tpl.id)}" title="${esc(ruleId)}">${esc(tpl.name)}</a>`
        + (item ? ` <span class="item-sub">· ${esc(item)}</span>` : '');
    }
    const known = this._rules.some(r => r.id === ruleId) || !!this._templateById(ruleId);
    if (!known) return `<span class="rule-ref" title="rule no longer exists">${esc(ruleId)}</span>`;
    return `<a class="link" data-nav="/rule/${encodeURIComponent(ruleId)}" title="${esc(ruleId)}">${esc(this._ruleName(ruleId))}</a>`;
  }

  _entityLink(entityId) {
    return `<a class="link entity-name" data-nav="/entity/${encodeURIComponent(entityId)}">${esc(this._friendlyName(entityId))}</a>`;
  }

  /** HA's own <state-badge>; properties are assigned in _hydrateBadges(). */
  _badge(entityId) {
    return `<state-badge class="entity-badge" data-badge="${esc(entityId)}"></state-badge>`;
  }

  _hydrateBadges(root = this._shadow) {
    if (!this._hass) return;
    root.querySelectorAll('state-badge[data-badge]').forEach(el => {
      const so = this._stateObj(el.dataset.badge);
      el.hass = this._hass;
      el.stateColor = true;
      if (so) {
        if (el.stateObj !== so) el.stateObj = so;
      } else {
        // Entity missing from HA: show a neutral placeholder.
        el.stateObj = {
          entity_id: el.dataset.badge, state: 'unavailable',
          attributes: { icon: 'mdi:help-circle-outline' },
          last_changed: '', last_updated: '', context: {},
        };
      }
    });
  }

  /* -----------------------------------------------------------------------
   * Rule editor
   * -------------------------------------------------------------------- */
  _editorModuleUrl() {
    const mod = this._panel?.config?._panel_custom?.module_url || '';
    return mod.includes('harules-panel.js')
      ? mod.replace('harules-panel.js', 'harules-rule-editor.js')
      : '/harules_static/harules-rule-editor.js';
  }

  /** Show the editor for a rule id or '__new__' (loads the editor module once). */
  _openEditor(ruleId) {
    if (this._loading) return;  // _refresh opens it once the rules are loaded
    this._editorError = null;
    if (!this._editorModule) this._editorModule = import(this._editorModuleUrl());
    this._editorModule.then(() => {
      if (this._view.kind !== 'editor' || this._view.id !== ruleId) return;
      if (!this._editorEl) {
        const el = document.createElement('harules-rule-editor');
        el.addEventListener('editor-close', () => this._navigate('/rules'));
        el.addEventListener('editor-saved', e => {
          const id = e.detail.rule_id;
          delete this._ruleYaml[id];
          this._loadData();
          if (this._view.kind === 'editor' && this._view.id !== id) {
            this._navigate(`/edit/${encodeURIComponent(id)}`, { replace: true });
          }
        });
        el.addEventListener('editor-duplicate', e => {
          el.pendingCopy = e.detail.rule;
          this._navigate('/new');
        });
        el.addEventListener('editor-deleted', e => {
          delete this._ruleYaml[e.detail.rule_id];
          this._loadData();
          this._navigate('/rules', { replace: true });
        });
        this._editorEl = el;
      }
      const el = this._editorEl;
      el.hass = this._hass;
      el.narrow = this._narrow;
      el.rules = this._rules;
      el.rulesDir = this._rulesDir;
      this._mountEditor();
      el.open(ruleId);
    }).catch(err => {
      this._editorModule = null;
      this._editorError = `Could not load the rule editor: ${err?.message ?? err}`;
      this._render();
    });
  }

  _mountEditor() {
    const host = this._shadow.getElementById('editor-host');
    if (host && this._editorEl && this._editorEl.parentNode !== host) host.appendChild(this._editorEl);
  }

  _deleteRule(ruleId) {
    const label = this._ruleName(ruleId);
    const tpl = this._templateById(ruleId);
    const extra = tpl ? ` This removes it for all ${tpl.instance_ids.length} ${forEachWords(tpl.for_each).many}.` : '';
    if (!confirm(`Delete rule "${label}"?${extra} This cannot be undone.`)) return;
    this._hass.callWS({ type: 'rules/delete_rule', rule_id: ruleId })
      .then(() => {
        delete this._ruleYaml[ruleId];
        if (this._view.kind === 'rule' && this._view.id === ruleId) {
          this._navigate('/rules', { replace: true });
        }
        this._loadData();
      })
      .catch(err => alert(`Delete failed: ${err.message ?? err}`));
  }

  /* -----------------------------------------------------------------------
   * Countdown ticker
   * -------------------------------------------------------------------- */
  _startCountdown() {
    if (this._countdownTimer) return;
    this._countdownTimer = setInterval(() => this._tickCountdown(), 1000);
  }

  _stopCountdown() {
    if (this._countdownTimer) { clearInterval(this._countdownTimer); this._countdownTimer = null; }
  }

  _tickCountdown() {
    const now = Date.now();
    this._shadow.querySelectorAll('[data-expiry-abs]').forEach(el => {
      const fmt = formatRemainingMs(parseFloat(el.dataset.expiryAbs) - now);
      const countEl = el.querySelector('.expiry-count');
      if (!fmt || !countEl) return;
      countEl.textContent = fmt.text === 'expired' ? 'expired' : `in ${fmt.text}`;
      countEl.className   = `expiry-count ts-main${fmt.soon ? ' soon' : ''}`;
    });
  }

  /* -----------------------------------------------------------------------
   * Rendering — frame and dispatch
   * -------------------------------------------------------------------- */
  _renderFrame() {
    this._shadow.innerHTML = `
      <style>${STYLES}</style>
      <div class="toolbar">
        <ha-menu-button id="menu-btn"></ha-menu-button>
        <span class="toolbar-title">HArules</span>
        <div class="tabs">
          <button class="tab-btn" data-nav="/">Entities</button>
          <button class="tab-btn" data-nav="/rules">Rules</button>
        </div>
      </div>
      <div class="content" id="content">
        <div class="state-msg"><div class="spinner"></div>Loading…</div>
      </div>
    `;
    // One set of delegated listeners for the whole panel — survives re-renders.
    this._shadow.addEventListener('click', e => this._onClick(e));
    this._shadow.addEventListener('change', e => this._onChange(e));
    this._shadow.addEventListener('input', e => this._onInput(e));
    this._shadow.addEventListener('keydown', e => this._onKeydown(e));
  }

  _activeTabName() {
    if (this._view.kind === 'entity') return 'entities';
    if (this._view.kind === 'rule' || this._view.kind === 'editor') return 'rules';
    return this._view.tab;
  }

  /** Re-render after new data arrived, without disturbing an open editor. */
  _refresh() {
    if (this._view.kind === 'editor') {
      // Never re-render a mounted editor; only hand it fresh data.  A deep link
      // (/edit/<id>, /new) arrives while loading: the editor host and the
      // editor itself are only created once the data is there.
      if (!this._shadow.getElementById('editor-host')) {
        this._render();
        this._openEditor(this._view.id);
        return;
      }
      if (this._editorEl) { this._editorEl.rules = this._rules; this._editorEl.rulesDir = this._rulesDir; }
      return;
    }
    this._render();
  }

  _render() {
    const content = this._shadow.getElementById('content');
    if (!content) return;

    const tab = this._activeTabName();
    this._shadow.querySelectorAll('.tab-btn').forEach(b => {
      const t = b.dataset.nav === '/' ? 'entities' : b.dataset.nav.slice(1);
      b.classList.toggle('active', t === tab);
    });

    // Preserve focus + caret in text inputs across re-renders.
    const active = this._shadow.activeElement;
    const focusId = active && active.id && active.tagName === 'INPUT' ? active.id : null;
    const selStart = focusId ? active.selectionStart : null;
    const selEnd   = focusId ? active.selectionEnd : null;

    if (this._loading) {
      content.innerHTML = `<div class="state-msg"><div class="spinner"></div>Loading…</div>`;
      return;
    }
    if (this._error) {
      content.innerHTML = `<div class="state-msg">⚠ ${esc(this._error)}</div>`;
      return;
    }

    // Detach the editor before replacing the DOM so it is not destroyed with it.
    this._editorEl?.remove();
    this._shadow.host.classList.toggle('editor-mode', this._view.kind === 'editor');

    let html;
    switch (this._view.kind) {
      case 'entity': html = this._renderEntityDetail(); break;
      case 'rule':   html = this._renderRuleDetail(); break;
      case 'editor':
        html = this._editorError
          ? `<div class="state-msg">⚠ ${esc(this._editorError)}</div>`
          : '<div id="editor-host"></div>';
        break;
      default:
        html = this._view.tab === 'rules' ? this._renderRulesTab()
             : this._renderEntitiesTab();
    }
    content.innerHTML = html;
    // Real hrefs on navigation links: reachable with Tab, "open in new tab"
    // works; plain clicks are still routed in-app by _onClick.
    content.querySelectorAll('a[data-nav]:not([href])').forEach(a => {
      a.setAttribute('href', this._basePath() + (a.dataset.nav === '/' ? '' : a.dataset.nav));
    });
    this._hydrateBadges(content);

    if (this._view.kind === 'editor') this._mountEditor();

    if (focusId) {
      const el = this._shadow.getElementById(focusId);
      if (el) {
        el.focus();
        try { el.setSelectionRange(selStart, selEnd); } catch (_) { /* number inputs */ }
      }
    }
  }

  /* -----------------------------------------------------------------------
   * Entities tab
   * -------------------------------------------------------------------- */
  _entityMatches(e, q) {
    return !q || `${e.entity_id} ${this._friendlyName(e.entity_id)}`.toLowerCase().includes(q);
  }

  _renderEntitiesTab() {
    if (this._entities.length === 0) {
      return `<div class="state-msg">No managed entities yet. Add rules to your rules directory and reload.</div>`;
    }
    const q = this._entityFilter.toLowerCase();

    const rows = this._entities.map(e => {
      const hasOverride = e.override_status && e.override_status !== 'none';
      const absMs = expiryAbsMs(e.phantom_expires_in_secs, this._loadedAt);
      const eid = e.entity_id;
      const enc = encodeURIComponent(eid);

      const winnerHtml = e.is_phantom_winner
        ? this._ruleLink(e.winner_rule, eid)
        : this._ruleLink(e.winner_rule);

      const since = (label, iso) => `
        <div class="since-row">
          <span class="since-label">${label}</span>
          ${iso ? `<span class="ts-main" title="${esc(shortDate(iso))}">${esc(relativeTime(iso))}</span>`
                : '<span class="ts-main">—</span>'}
        </div>`;

      const clearBtn = hasOverride
        ? `<button class="btn btn-danger" data-action="cancel_override" data-entity="${esc(eid)}">Clear</button>`
        : '';

      return `
        <tr class="${this._entityMatches(e, q) ? '' : 'hidden-row'}" data-filter="${esc(`${eid} ${this._friendlyName(eid)}`.toLowerCase())}">
          <td>
            <div class="entity-cell">
              ${this._badge(eid)}
              <div class="entity-info">
                <a class="link entity-name" data-nav="/entity/${enc}">${esc(this._friendlyName(eid))}</a>
                <span class="entity-id-sub">${esc(eid)} · ${esc(this._formatState(eid))}</span>
              </div>
            </div>
          </td>
          <td>${statusChip(e.status)}</td>
          <td>${winnerHtml}</td>
          <td class="hide-mobile"><div class="since-stack">${since('Status', e.status_since)}${since('Winner', e.winner_since)}</div></td>
          <td class="hide-mobile">${expiryHtml(absMs, hasOverride ? 'permanent' : '')}</td>
          <td>
            <div class="row-actions">
              ${clearBtn}
              <button class="icon-btn" data-nav="/entity/${enc}" title="HArules details"><ha-icon icon="mdi:information-outline"></ha-icon></button>
              <button class="icon-btn" data-action="more_info" data-entity="${esc(eid)}" title="Open in Home Assistant"><ha-icon icon="mdi:open-in-new"></ha-icon></button>
            </div>
          </td>
        </tr>`;
    }).join('');

    const visible = this._entities.filter(e => this._entityMatches(e, q)).length;
    return `
      <div class="section-header">
        <h2>Managed entities <span class="count-badge">${this._entities.length}</span></h2>
      </div>
      <div class="search-bar">
        <input class="search-input" id="entity-search" type="search" placeholder="Search entities…"
               value="${esc(this._entityFilter)}" autocomplete="off">
        <span class="search-count">${q ? `${visible} of ${this._entities.length}` : ''}</span>
      </div>
      <div class="table-wrap"><table class="data-table" id="entity-table">
        <thead>
          <tr>
            <th>Entity</th>
            <th>Status</th>
            <th>Winning rule</th>
            <th class="hide-mobile">Changed</th>
            <th class="hide-mobile">Override expiry</th>
            <th></th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table></div>`;
  }

  /* -----------------------------------------------------------------------
   * Rules tab
   * -------------------------------------------------------------------- */
  _ruleMatches(r, q) {
    return !q || `${r.id} ${r.name}`.toLowerCase().includes(q);
  }

  /** Rules not loaded because their id is already used in another file. */
  _conflictBox() {
    if (!this._conflicts.length) return '';
    return `<div class="conflict-box"><strong>⚠ Rules not loaded — duplicate rule id</strong><ul>${
      this._conflicts.map(c => `<li>${esc(c.message)}</li>`).join('')}</ul></div>`;
  }

  _renderRulesTab() {
    if (this._rules.length === 0 && this._phantoms.length === 0) {
      return `${this._conflictBox()}<div class="section-header"><h2>Rules</h2>
          <button class="btn btn-primary" data-nav="/new">+ Add rule</button></div>
        <div class="state-msg">No rules loaded yet. Create one with <strong>+ Add rule</strong>, or put rule files into ${esc(this._rulesDir || 'the rules directory')}.</div>`;
    }
    const q = this._ruleFilter.toLowerCase();
    let html = this._conflictBox();

    if (this._rules.length > 0) {
      const toggle = (id, enabled, conflict, what) => `
            <label class="toggle" title="${conflict ? esc(`Resolve the conflict first: ${conflict}`) : (enabled ? 'Disable' : 'Enable') + ' ' + what}">
              <input type="checkbox" ${enabled ? 'checked' : ''} ${conflict ? 'disabled' : ''} data-action="toggle_rule" data-rule="${esc(id)}">
              <span class="toggle-slider"></span>
            </label>`;
      const since = r => (r.status_since
        ? `<span class="ts-main" title="${esc(shortDate(r.status_since))}">${r.active ? 'Active' : 'Inactive'} ${esc(relativeTime(r.status_since))}</span>`
        : '<span class="ts-main">—</span>');
      const targets = n => (n > 0 ? `<span class="count-badge">${n}</span>` : '<span class="ts-main">—</span>');
      const kebab = id => `<td style="padding-left:4px">
              <button class="kebab-btn" data-action="rule_menu" data-rule="${esc(id)}"
                      title="More actions" aria-label="More actions">⋮</button>
            </td>`;

      const groups = groupRules(this._rules, this._templates);
      const rows = groups.map(g => {
        const enc = encodeURIComponent(g.id);
        if (g.kind === 'rule') {
          return `
          <tr class="top-row ${this._ruleMatches(g, q) ? '' : 'hidden-row'}" data-filter="${esc(`${g.id} ${g.name}`.toLowerCase())}">
            <td>${priorityBadge(g.priority, g.is_safety, g.is_infinity)}</td>
            <td>
              <div class="rule-name-cell">
                <a class="link rule-name-main" data-nav="/rule/${enc}">${esc(g.name)}</a>
                <span class="rule-id-sub">${esc(g.id)}</span>
                ${g.conflict ? `<span class="conflict-note">${esc(g.conflict)}</span>` : ''}
              </div>
            </td>
            <td>${ruleStatusChip(g)}</td>
            <td class="hide-mobile">${since(g)}</td>
            <td>${targets(g.target_count)}</td>
            <td>${toggle(g.id, g.enabled, g.conflict, 'rule')}</td>
            ${kebab(g.id)}
          </tr>`;
        }
        // Rule template: one row; its generated rules on request.
        const open = this._expandedTpl.has(g.id);
        const words = forEachWords(g.for_each);
        const filter = [g.id, g.name, ...g.instances.flatMap(i => [i.id, i.name])].join(' ').toLowerCase();
        const sub = g.instances.map(i => `
          <tr class="instance-row ${open ? '' : 'collapsed'}" data-tpl="${esc(g.id)}">
            <td></td>
            <td>
              <div class="rule-name-cell instance-name">
                <a class="link" data-nav="/rule/${encodeURIComponent(i.id)}">${esc(instanceItem(i.name, g.name, i.template_item))}</a>
                <span class="rule-id-sub">${esc(i.id)}</span>
                ${i.conflict ? `<span class="conflict-note">${esc(i.conflict)}</span>` : ''}
              </div>
            </td>
            <td>${ruleStatusChip(i)}</td>
            <td class="hide-mobile">${since(i)}</td>
            <td>${targets(i.target_count)}</td>
            <td>${toggle(i.id, i.enabled, i.conflict, `this ${words.one}`)}</td>
            <td></td>
          </tr>`).join('');
        return `
          <tr class="top-row ${!q || filter.includes(q) ? '' : 'hidden-row'}" data-filter="${esc(filter)}">
            <td>${priorityBadge(g.priority, g.is_safety, g.is_infinity)}</td>
            <td>
              <div class="rule-name-cell">
                <a class="link rule-name-main" data-nav="/rule/${enc}">${esc(g.name)}</a>
                <span class="rule-id-sub">${esc(g.id)}</span>
                <button class="expand-btn" data-action="toggle_tpl" data-tpl="${esc(g.id)}" aria-expanded="${open}"
                        title="${open ? 'Hide' : 'Show'} the rule for each ${words.one}">
                  <ha-icon icon="${open ? 'mdi:chevron-up' : 'mdi:chevron-down'}"></ha-icon>
                  for each ${words.one} · ${g.instances.length}
                </button>
                ${g.conflict ? `<span class="conflict-note">${esc(g.conflict)}</span>` : ''}
              </div>
            </td>
            <td>${templateStatusChip(g)}</td>
            <td class="hide-mobile"><span class="ts-main">—</span></td>
            <td>${targets(g.target_count)}</td>
            <td>${toggle(g.id, g.enabled, g.conflict, `rule for all ${words.many}`)}</td>
            ${kebab(g.id)}
          </tr>${sub}`;
      }).join('');

      const total = groups.length;
      const visible = groups.filter(g => (g.kind === 'rule' ? this._ruleMatches(g, q)
        : !q || [g.id, g.name, ...g.instances.flatMap(i => [i.id, i.name])].join(' ').toLowerCase().includes(q))).length;
      html += `
        <div class="section-header">
          <h2>Rules <span class="count-badge">${total}</span></h2>
          <button class="btn btn-primary" data-nav="/new">+ Add rule</button>
        </div>
        <div class="search-bar">
          <input class="search-input" id="rule-search" type="search" placeholder="Search rules…"
                 value="${esc(this._ruleFilter)}" autocomplete="off">
          <span class="search-count">${q ? `${visible} of ${total}` : ''}</span>
        </div>
        <div class="table-wrap"><table class="data-table" id="rule-table">
          <thead>
            <tr>
              <th>Priority</th><th>Name</th><th>Status</th>
              <th class="hide-mobile">Status since</th><th>Targets</th><th>Enabled</th><th></th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table></div>`;
    }

    if (this._phantoms.length > 0) {
      const phantomRows = this._phantoms.map(p => {
        const absMs = expiryAbsMs(p.expires_in_secs, this._loadedAt);
        const overridden = p.overridden_rule_id && p.overridden_rule_id !== '__manual__'
          ? this._ruleLink(p.overridden_rule_id)
          : '<span class="ts-main">manual</span>';
        return `
          <tr>
            <td><span class="priority-badge phantom">0</span></td>
            <td>
              <div class="entity-cell">
                ${this._badge(p.entity_id)}
                <div class="entity-info">
                  ${this._entityLink(p.entity_id)}
                  <span class="entity-id-sub">${esc(p.entity_id)}</span>
                </div>
              </div>
            </td>
            <td><span class="chip chip-phantom">override</span></td>
            <td>${overridden}</td>
            <td class="hide-mobile">${expiryHtml(absMs, 'permanent')}</td>
            <td><button class="btn btn-danger" data-action="cancel_override" data-entity="${esc(p.entity_id)}">Clear</button></td>
          </tr>`;
      }).join('');

      html += `
        <div class="section-divider">
          <h3>Active overrides <span class="count-badge">${this._phantoms.length}</span></h3>
        </div>
        <div class="table-wrap"><table class="data-table">
          <thead>
            <tr><th>Priority</th><th>Entity</th><th>Type</th><th>Overriding rule</th><th class="hide-mobile">Expiry</th><th></th></tr>
          </thead>
          <tbody>${phantomRows}</tbody>
        </table></div>`;
    }
    return html;
  }

  /* -----------------------------------------------------------------------
   * Entity detail page
   * -------------------------------------------------------------------- */
  _renderEntityDetail() {
    const eid = this._view.id;
    const back = `<a class="link back-link" data-nav="/"><ha-icon icon="mdi:arrow-left"></ha-icon>Entities</a>`;
    const detail = this._entityDetail;
    if (!detail || detail.id !== eid) {
      return `${back}<div class="state-msg"><div class="spinner"></div>Loading…</div>`;
    }
    if (detail.error) {
      return `${back}<div class="state-msg">⚠ ${esc(detail.error)}</div>`;
    }
    const d = detail.data;
    const rec = d.record;

    const header = `
      ${back}
      <div class="detail-header">
        ${this._badge(eid)}
        <div class="detail-title">
          <h1>${esc(this._friendlyName(eid))}</h1>
          <span class="detail-sub">${esc(eid)} · ${esc(this._formatState(eid))}</span>
        </div>
        <div class="detail-actions">
          <button class="btn" data-action="more_info" data-entity="${esc(eid)}">
            Open in Home Assistant
          </button>
        </div>
      </div>`;

    // Current decision
    let current;
    if (rec) {
      const keys = [...new Set([...Object.keys(rec.desired || {}), ...Object.keys(rec.actual || {})])];
      const rows = keys.map(k => {
        const want = rec.desired?.[k];
        const have = rec.actual?.[k];
        const differs = rec.desired && want !== undefined && JSON.stringify(want) !== JSON.stringify(have);
        return `<tr><td class="kv-k">${esc(k)}</td><td>${esc(JSON.stringify(want ?? null))}</td>
                <td class="${differs ? 'mismatch' : ''}">${esc(JSON.stringify(have ?? null))}</td></tr>`;
      }).join('');
      current = `
        <div class="card">
          <h3>Current decision</h3>
          <div class="kv">
            <span class="kv-k">Status</span><span>${statusChip(rec.status)}</span>
            <span class="kv-k">Winning rule</span><span>${this._ruleLink(rec.winner_rule, eid)}
              ${rec.winner_since ? `<span class="ts-main" title="${esc(shortDate(rec.winner_since))}"> · since ${esc(relativeTime(rec.winner_since))}</span>` : ''}</span>
            ${rec.also_active?.length ? `<span class="kv-k">Also active</span><span>${rec.also_active.map(x => this._ruleLink(x.rule_id)).join(', ')}</span>` : ''}
            ${rec.phantom_overrides?.length ? `<span class="kv-k">Suppressed by override</span><span>${rec.phantom_overrides.map(x => this._ruleLink(x.rule_id)).join(', ')}</span>` : ''}
          </div>
          ${keys.length ? `
            <div class="table-wrap"><table class="data-table" style="margin-top:12px">
              <thead><tr><th>Property</th><th>Desired</th><th>Actual</th></tr></thead>
              <tbody>${rows}</tbody>
            </table></div>` : ''}
        </div>`;
    } else {
      current = `<div class="card"><h3>Current decision</h3><span class="ts-main">No evaluation yet.</span></div>`;
    }

    // Override
    let override = '';
    if (d.phantom) {
      const p = d.phantom;
      const absMs = expiryAbsMs(p.expires_in_secs, detail.loadedAt);
      const timed = absMs !== null;
      override = `
        <div class="card override-box">
          <h3><ha-icon icon="mdi:hand-back-right-outline"></ha-icon> Manual override active</h3>
          <div class="kv">
            <span class="kv-k">Holding</span><span>${propsHtml(p.properties)}</span>
            <span class="kv-k">Overriding</span><span>${p.overridden_rule_id && p.overridden_rule_id !== '__manual__' ? this._ruleLink(p.overridden_rule_id) : '<span class="ts-main">—</span>'}</span>
            <span class="kv-k">Since</span><span class="ts-main" title="${esc(shortDate(p.created_at))}">${esc(relativeTime(p.created_at) ?? '—')}</span>
            <span class="kv-k">Expires</span><span>${timed ? expiryHtml(absMs) : '<span class="ts-main">never (permanent)</span>'}</span>
            ${p.confirmed ? '<span class="kv-k">Confirmed</span><span class="ts-main">yes — repeated within the confirmation window</span>' : ''}
          </div>
          <div class="override-actions">
            ${timed ? `
              <button class="btn" data-action="extend" data-entity="${esc(eid)}" data-secs="600">+10 min</button>
              <button class="btn" data-action="extend" data-entity="${esc(eid)}" data-secs="3600">+1 h</button>
              <span class="extend-custom">
                <input type="number" id="extend-amount" min="1" step="1" placeholder="30"
                       value="${esc(this._extendAmount)}" aria-label="Extend by">
                <select id="extend-unit" aria-label="Unit">
                  <option value="60" ${this._extendUnit === '60' ? 'selected' : ''}>min</option>
                  <option value="3600" ${this._extendUnit === '3600' ? 'selected' : ''}>h</option>
                </select>
                <button class="btn" data-action="extend_custom" data-entity="${esc(eid)}">Extend</button>
              </span>` : ''}
            <button class="btn btn-danger" data-action="cancel_override" data-entity="${esc(eid)}">Clear override</button>
          </div>
          ${this._extendError ? `<div class="inline-error">${esc(this._extendError)}</div>` : ''}
        </div>`;
    }

    // Rules targeting this entity
    const ruleRows = d.rules.map(r => {
      let state;
      if (!r.enabled) state = '<span class="chip chip-disabled">disabled</span>';
      else if (r.is_winner) state = '<span class="chip chip-winning">★ winning</span>';
      else if (r.active) state = '<span class="chip chip-losing">active · not winning</span>';
      else state = '<span class="chip chip-inactive">inactive</span>';
      return `<tr>
          <td>${priorityBadge(r.priority, r.is_safety, r.is_infinity)}</td>
          <td><div class="rule-name-cell">${this._ruleLink(r.id)}<span class="rule-id-sub">${esc(r.parent?.id ?? this._parentId(r.id))}</span></div></td>
          <td>${state}</td>
          <td>${propsHtml(r.desired)}</td>
          <td class="hide-mobile">${r.has_condition ? '<span class="ts-main">conditional</span>' : '<span class="ts-main">always</span>'}</td>
        </tr>`;
    }).join('');
    const rulesCard = `
      <div class="card">
        <h3>Rules for this entity <span class="count-badge">${d.rules.length}</span></h3>
        ${d.rules.length ? `
          <div class="table-wrap"><table class="data-table">
            <thead><tr><th>Priority</th><th>Rule</th><th>State</th><th>Desired</th><th class="hide-mobile">When</th></tr></thead>
            <tbody>${ruleRows}</tbody>
          </table></div>` : '<span class="ts-main">No rules target this entity.</span>'}
      </div>`;

    return `${header}
      ${override}
      <div class="card-grid">${current}${rulesCard}</div>
      ${this._renderHistoryCard(d, rec)}`;
  }

  _timelineColor(id, colorMap) {
    if (id === UNKNOWN_SEGMENT) return { cls: 'seg-unknown', style: '' };
    if (id === null || id === undefined) return { cls: 'seg-none', style: '' };
    if (isPhantomId(id)) return { cls: 'seg-phantom', style: '' };
    if (!colorMap.has(id)) colorMap.set(id, TIMELINE_COLORS[colorMap.size % TIMELINE_COLORS.length]);
    return { cls: '', style: `background:${colorMap.get(id)}` };
  }

  _renderHistoryCard(d, rec) {
    const history = d.history || [];
    const { segs, start, end } = buildWinnerTimeline(history, rec, this._histHours);
    const span = Math.max(1, end - start);

    // Stable colours: rules in priority order first.
    const colorMap = new Map();
    d.rules.forEach(r => this._timelineColor(r.id, colorMap));

    const totals = new Map();
    const segHtml = segs.map(s => {
      const { cls, style } = this._timelineColor(s.id, colorMap);
      totals.set(s.id, (totals.get(s.id) || 0) + (s.b - s.a));
      const label = s.id === UNKNOWN_SEGMENT ? 'No data' : s.id ? this._ruleName(s.id) : 'No rule';
      const title = `${label}\n${shortTime(s.a)} – ${shortTime(s.b)} (${fmtDuration(s.b - s.a)})`;
      return `<div class="seg ${cls}" style="width:${((s.b - s.a) / span) * 100}%;${style}" title="${esc(title)}"></div>`;
    }).join('');

    const legend = [...totals.entries()].map(([id, ms]) => {
      const { cls, style } = this._timelineColor(id, colorMap);
      const label = id === UNKNOWN_SEGMENT ? 'No data' : id ? this._ruleName(id) : 'No rule';
      return `<span class="legend-item"><span class="swatch ${cls}" style="${style}"></span>${esc(label)}
              <span class="ts-main">${fmtDuration(ms)}</span></span>`;
    }).join('');

    const axisDate = h => new Date(start + span * h).toLocaleString(undefined,
      this._histHours > 24 ? { weekday: 'short', hour: '2-digit', minute: '2-digit' } : { hour: '2-digit', minute: '2-digit' });

    const windows = [[6, '6 h'], [24, '24 h'], [168, '7 d']].map(([h, l]) =>
      `<button class="btn seg-btn ${this._histHours === h ? 'active' : ''}" data-action="hist_window" data-hours="${h}">${l}</button>`
    ).join('');

    const events = history
      .filter(e => this._histShowCalls || e.kind !== 'enforced')
      .slice().reverse();
    const shown = events.slice(0, this._histLimit);
    const items = shown.map(e => this._renderHistoryItem(e)).join('');

    return `
      <div class="card">
        <h3>Winner history</h3>
        <div class="timeline-toolbar">${windows}</div>
        <div class="timeline">${segHtml}</div>
        <div class="timeline-axis"><span>${axisDate(0)}</span><span>${axisDate(0.5)}</span><span>now</span></div>
        <div class="legend">${legend}</div>
      </div>
      <div class="card">
        <h3>Event log <span class="count-badge">${events.length}</span>
          <span style="flex:1"></span>
          <label class="hist-filter"><input type="checkbox" data-action="hist_show_calls" ${this._histShowCalls ? 'checked' : ''}>Show service calls</label>
        </h3>
        ${items ? `<ul class="hist-list">${items}</ul>` : '<span class="ts-main">No events recorded yet. History is kept for 7 days.</span>'}
        ${events.length > shown.length ? `<div style="margin-top:10px"><button class="btn" data-action="hist_more">Show more</button></div>` : ''}
      </div>`;
  }

  _renderHistoryItem(e) {
    let icon = 'mdi:circle-small';
    let iconCls = '';
    let text = '';
    let detail = '';
    switch (e.kind) {
      case 'winner':
        icon = 'mdi:trophy-outline';
        text = `Winner: ${this._ruleLink(e.from)} → ${this._ruleLink(e.to)}`;
        break;
      case 'status':
        icon = 'mdi:swap-horizontal';
        text = `Status: ${statusChip(e.from)} → ${statusChip(e.to)}`;
        break;
      case 'override_created':
        icon = 'mdi:hand-back-right-outline'; iconCls = 'override';
        text = e.confirmed
          ? 'Manual change repeated within the confirmation window — confirmed override'
          : 'Manual change detected — override created';
        detail = `${propsHtml(e.properties)}${e.overridden_rule ? ` · overriding ${this._ruleLink(e.overridden_rule)}` : ''}`
          + (e.expires_at ? ` · until ${esc(shortDate(e.expires_at))}` : ' · permanent');
        break;
      case 'override_extended':
        icon = 'mdi:timer-plus-outline'; iconCls = 'override';
        text = `Override extended by ${esc(fmtSecs(e.added_secs))}`;
        detail = e.expires_at ? `until ${esc(shortDate(e.expires_at))}` : '';
        break;
      case 'override_cleared':
        icon = 'mdi:hand-back-right-off-outline';
        text = e.via === 'action' ? 'Override cleared by the rules.cancel_override action' : 'Override cleared from panel';
        break;
      case 'override_ended': {
        icon = 'mdi:hand-back-right-off-outline';
        const reasons = {
          expired: 'Override expired',
          cancelled_by_rule: 'Override cancelled by rule activation',
        };
        text = reasons[e.reason] || 'Override ended';
        if (e.confirm_until) {
          detail = `Repeat the change until ${esc(shortDate(e.confirm_until))} to confirm it`;
        }
        break;
      }
      case 'hook': {
        const name = `<code>on_${esc(e.hook)}</code>`;
        const by = e.rule ? ` of ${this._ruleLink(e.rule)}` : '';
        const labels = {
          started: 'started', finished: 'finished', failed: 'failed',
          cancelled: 'cancelled', dry_run: 'skipped (dry run)',
        };
        icon = e.status === 'failed' ? 'mdi:script-text-outline' : 'mdi:script-text-play-outline';
        iconCls = e.status === 'failed' ? 'fail' : e.status === 'finished' ? 'ok' : '';
        text = `Hook ${name}${by} ${esc(labels[e.status] ?? e.status)}`;
        const parts = [];
        if (e.reason) parts.push(`reason: ${esc(e.reason)}`);
        if (e.cancelled_by) parts.push(`stopped by: ${esc(e.cancelled_by)}`);
        if (e.error) parts.push(`<span class="mismatch">${esc(e.error)}</span>`);
        detail = parts.join(' · ');
        break;
      }
      case 'enforced': {
        const ok = e.ok;
        icon = ok ? 'mdi:check-circle-outline' : 'mdi:alert-circle-outline';
        iconCls = ok ? 'ok' : 'fail';
        const by = e.rule ? ` by ${this._ruleLink(e.rule)}` : '';
        if (e.reason === 'unavailable') text = `Enforcement skipped — entity unavailable${by}`;
        else text = `${e.dry_run ? 'Dry-run: would call' : ok ? 'Called' : 'Failed to call'} <code>${esc(e.service)}</code>${by}`;
        if (e.data && Object.keys(e.data).length) detail = propsHtml(e.data);
        break;
      }
      default:
        text = esc(e.kind);
    }
    return `<li class="hist-item">
        <span class="hist-time" title="${esc(shortDate(e.ts))}">${esc(shortDate(e.ts))}</span>
        <ha-icon class="hist-icon ${iconCls}" icon="${icon}"></ha-icon>
        <div><div>${text}</div>${detail ? `<div class="hist-detail">${detail}</div>` : ''}</div>
      </li>`;
  }

  /* -----------------------------------------------------------------------
   * Rule detail page
   * -------------------------------------------------------------------- */
  _renderRuleDetail() {
    const id = this._view.id;
    const back = `<a class="link back-link" data-nav="/rules"><ha-icon icon="mdi:arrow-left"></ha-icon>Rules</a>`;
    const tpl = this._templateById(id);
    if (tpl) return this._renderTemplateDetail(tpl, back);
    const r = this._rules.find(x => x.id === id);
    if (!r) {
      return `${back}<div class="state-msg">Rule <code>${esc(id)}</code> not found — it may have been renamed or deleted.</div>`;
    }
    const parent = r.template_id ? this._templateById(r.template_id) : null;
    const enc = encodeURIComponent(parent ? parent.id : id);
    const entityById = new Map(this._entities.map(e => [e.entity_id, e]));

    const targetRows = (r.target_entities || []).map(eid => {
      const e = entityById.get(eid);
      let decision = '<span class="ts-main">—</span>';
      if (e) {
        if (e.winner_rule === id) decision = '<span class="chip chip-winning">★ this rule</span>';
        else if (e.winner_rule) decision = `<span class="ts-main">lost to</span> ${this._ruleLink(e.winner_rule, eid)}`;
        else decision = '<span class="ts-main">no winner</span>';
      }
      return `<tr>
          <td><div class="entity-cell">${this._badge(eid)}<div class="entity-info">
            ${this._entityLink(eid)}<span class="entity-id-sub">${esc(eid)} · ${esc(this._formatState(eid))}</span></div></div></td>
          <td>${propsHtml(r.desired_by_entity?.[eid])}</td>
          <td>${e ? statusChip(e.status) : ''}</td>
          <td>${decision}</td>
          <td><div class="row-actions">
            <button class="icon-btn" data-action="more_info" data-entity="${esc(eid)}" title="Open in Home Assistant"><ha-icon icon="mdi:open-in-new"></ha-icon></button>
          </div></td>
        </tr>`;
    }).join('');

    const y = this._ruleYaml[id];
    const yamlHtml = !y || y.loading ? '<span class="ts-main">Loading…</span>'
      : y.error ? `<span class="inline-error">${esc(y.error)}</span>`
      : `<pre class="yaml-view">${esc(y.yaml)}</pre>`;

    return `
      ${back}
      <div class="detail-header">
        ${priorityBadge(r.priority, r.is_safety, r.is_infinity)}
        <div class="detail-title">
          <h1>${esc(r.name)}</h1>
          <span class="detail-sub">${esc(r.id)}</span>
        </div>
        <div class="detail-actions">
          ${ruleStatusChip(r)}
          ${r.status_since ? `<span class="ts-main" title="${esc(shortDate(r.status_since))}">${r.active ? 'active' : 'inactive'} ${esc(relativeTime(r.status_since))}</span>` : ''}
          <label class="toggle" title="${r.conflict ? esc(`Resolve the conflict first: ${r.conflict}`) : (r.enabled ? 'Disable' : 'Enable') + ' rule'}">
            <input type="checkbox" ${r.enabled ? 'checked' : ''} ${r.conflict ? 'disabled' : ''} data-action="toggle_rule" data-rule="${esc(r.id)}">
            <span class="toggle-slider"></span>
          </label>
          <button class="btn btn-primary" data-nav="/edit/${enc}">${r.editable === false ? 'View' : 'Edit'}${parent ? ' rule' : ''}</button>
          ${r.editable === false || parent ? '' : `<button class="btn btn-danger" data-action="delete_rule" data-rule="${esc(r.id)}">Delete</button>`}
        </div>
      </div>
      ${parent ? `<div class="card generated-note">Generated by
        <a class="link" data-nav="/rule/${enc}">${esc(parent.name)}</a>
        for <strong>${esc(instanceItem(r.name, parent.name, r.template_item))}</strong>. Edit that rule to change it for all ${forEachWords(parent.for_each).many}.</div>` : ''}
      ${r.conflict ? `<div class="conflict-box"><strong>⚠ Disabled because of a conflict</strong><br>${esc(r.conflict)}</div>` : ''}
      <div class="card">
        <h3>Target entities <span class="count-badge">${r.target_count}</span></h3>
        ${targetRows ? `
          <div class="table-wrap"><table class="data-table">
            <thead><tr><th>Entity</th><th>Desired</th><th>Status</th><th>Current winner</th><th></th></tr></thead>
            <tbody>${targetRows}</tbody>
          </table></div>` : '<span class="ts-main">No explicit targets (label targets resolve to no entities).</span>'}
      </div>
      <div class="card">
        <h3>Definition</h3>
        ${yamlHtml}
      </div>`;
  }

  /** Detail page of a rule template. */
  _renderTemplateDetail(t, back) {
    const id = t.id;
    const enc = encodeURIComponent(id);
    const instances = this._rules.filter(r => r.template_id === id);
    const words = forEachWords(t.for_each);
    const open = this._expandedTpl.has(id);
    const rows = instances.map(i => `<tr>
        <td><div class="rule-name-cell">
          <a class="link rule-name-main" data-nav="/rule/${encodeURIComponent(i.id)}">${esc(instanceItem(i.name, t.name, i.template_item))}</a>
          <span class="rule-id-sub">${esc(i.id)}</span>
          ${i.conflict ? `<span class="conflict-note">${esc(i.conflict)}</span>` : ''}</div></td>
        <td>${ruleStatusChip(i)}</td>
        <td>${(i.target_entities || []).map(eid => this._entityLink(eid)).join('<br>') || '<span class="ts-main">—</span>'}</td>
        <td>
          <label class="toggle" title="${i.conflict ? esc(`Resolve the conflict first: ${i.conflict}`) : (i.enabled ? 'Disable' : 'Enable') + ` this ${words.one}`}">
            <input type="checkbox" ${i.enabled ? 'checked' : ''} ${i.conflict ? 'disabled' : ''} data-action="toggle_rule" data-rule="${esc(i.id)}">
            <span class="toggle-slider"></span>
          </label>
        </td>
      </tr>`).join('');

    const y = this._ruleYaml[id];
    const yamlHtml = !y || y.loading ? '<span class="ts-main">Loading…</span>'
      : y.error ? `<span class="inline-error">${esc(y.error)}</span>`
      : `<pre class="yaml-view">${esc(y.yaml)}</pre>`;
    const active = instances.filter(i => i.active).length;

    return `
      ${back}
      <div class="detail-header">
        ${priorityBadge(t.priority, t.is_safety, t.is_infinity)}
        <div class="detail-title">
          <h1>${esc(t.name)}</h1>
          <span class="detail-sub">${esc(id)} · for each ${esc(words.one)}</span>
        </div>
        <div class="detail-actions">
          ${templateStatusChip(t)}
          <label class="toggle" title="${t.conflict ? esc(`Resolve the conflict first: ${t.conflict}`) : (t.enabled ? 'Disable' : 'Enable') + ` for all ${words.many}`}">
            <input type="checkbox" ${t.enabled ? 'checked' : ''} ${t.conflict ? 'disabled' : ''} data-action="toggle_rule" data-rule="${esc(id)}">
            <span class="toggle-slider"></span>
          </label>
          <button class="btn btn-primary" data-nav="/edit/${enc}">${t.editable === false ? 'View' : 'Edit'}</button>
          ${t.editable === false ? '' : `<button class="btn btn-danger" data-action="delete_rule" data-rule="${esc(id)}">Delete</button>`}
        </div>
      </div>
      ${t.conflict ? `<div class="conflict-box"><strong>⚠ Disabled because of a conflict</strong><br>${esc(t.conflict)}</div>` : ''}
      <div class="card">
        <h3>For each ${esc(words.one)} <span class="count-badge">${instances.length}</span></h3>
        <div class="ts-main">${active} active · ${t.target_count} target entities</div>
        <button class="expand-btn" data-action="toggle_tpl" data-tpl="${esc(id)}" aria-expanded="${open}">
          <ha-icon icon="${open ? 'mdi:chevron-up' : 'mdi:chevron-down'}"></ha-icon>${open ? 'Hide' : 'Show'} the generated rules
        </button>
        ${open ? `
          <div class="table-wrap"><table class="data-table">
            <thead><tr><th>${esc(words.column)}</th><th>Status</th><th>Targets</th><th>Enabled</th></tr></thead>
            <tbody>${rows}</tbody>
          </table></div>` : ''}
      </div>
      <div class="card">
        <h3>Definition</h3>
        ${yamlHtml}
      </div>`;
  }

  /* -----------------------------------------------------------------------
   * Kebab (⋮) menu
   * -------------------------------------------------------------------- */
  _openRuleMenu(ruleId, anchorEl) {
    this._closeRuleMenu();
    const menu = document.createElement('div');
    menu.className = 'rule-menu';
    menu.dataset.menuFor = ruleId;
    const enc = encodeURIComponent(ruleId);
    const editable = (this._rules.find(r => r.id === ruleId) ?? this._templateById(ruleId))?.editable !== false;
    [
      { text: 'Details', action: () => this._navigate(`/rule/${enc}`) },
      { text: editable ? 'Edit' : 'View (read-only)', action: () => this._navigate(`/edit/${enc}`) },
      ...(editable ? [{ text: 'Delete', action: () => this._deleteRule(ruleId), danger: true }] : []),
    ].forEach(({ text, action, danger }) => {
      const btn = document.createElement('button');
      btn.className = `rule-menu-item${danger ? ' danger' : ''}`;
      btn.textContent = text;
      btn.addEventListener('click', e => { e.stopPropagation(); this._closeRuleMenu(); action(); });
      menu.appendChild(btn);
    });
    const rect = anchorEl.getBoundingClientRect();
    menu.style.top  = `${rect.bottom + 4}px`;
    menu.style.left = `${Math.min(rect.left, window.innerWidth - 180)}px`;
    this._shadow.appendChild(menu);

    this._menuDismiss = e => {
      if (!e.composedPath().includes(menu)) this._closeRuleMenu();
    };
    // The menu is position:fixed — close it on scroll instead of letting it float away.
    this._menuClose = e => { if (e.type !== 'keydown' || e.key === 'Escape') this._closeRuleMenu(); };
    setTimeout(() => document.addEventListener('click', this._menuDismiss), 0);
    window.addEventListener('scroll', this._menuClose, true);
    window.addEventListener('keydown', this._menuClose);
    menu.querySelector('button')?.focus();
  }

  _closeRuleMenu() {
    const existing = this._shadow.querySelector('.rule-menu');
    if (existing) existing.remove();
    if (this._menuDismiss) { document.removeEventListener('click', this._menuDismiss); this._menuDismiss = null; }
    if (this._menuClose) {
      window.removeEventListener('scroll', this._menuClose, true);
      window.removeEventListener('keydown', this._menuClose);
      this._menuClose = null;
    }
  }

  /* -----------------------------------------------------------------------
   * Delegated event handling
   * -------------------------------------------------------------------- */
  _filterRows(selector, q, hiddenCls) {
    let visible = 0;
    let total = 0;
    this._shadow.querySelectorAll(selector).forEach(el => {
      total++;
      const match = !q || (el.dataset.filter || '').includes(q);
      el.classList.toggle(hiddenCls, !match);
      if (match) visible++;
    });
    return { visible, total };
  }

  _onInput(e) {
    const t = e.target;
    switch (t.id) {
      case 'entity-search': {
        this._entityFilter = t.value;
        const q = t.value.toLowerCase();
        const { visible, total } = this._filterRows('#entity-table tbody tr', q, 'hidden-row');
        const c = this._shadow.querySelector('.search-count');
        if (c) c.textContent = q ? `${visible} of ${total}` : '';
        break;
      }
      case 'rule-search': {
        this._ruleFilter = t.value;
        const q = t.value.toLowerCase();
        const { visible, total } = this._filterRows('#rule-table tbody tr.top-row', q, 'hidden-row');
        const c = this._shadow.querySelector('.search-count');
        if (c) c.textContent = q ? `${visible} of ${total}` : '';
        break;
      }
      case 'extend-amount':
        this._extendAmount = t.value;
        break;
      default:
    }
  }

  _onKeydown(e) {
    if (e.target.id === 'extend-amount' && e.key === 'Enter') {
      const btn = this._shadow.querySelector('[data-action="extend_custom"]');
      if (btn) btn.click();
    }
  }

  _onChange(e) {
    const t = e.target;
    if (t.id === 'extend-unit') { this._extendUnit = t.value; return; }
    const action = t.dataset?.action;
    if (action === 'toggle_rule') {
      const enabled = t.checked;
      this._hass.callWS({ type: 'rules/disable_rule', rule_id: t.dataset.rule, enabled })
        .then(() => this._loadData())
        .catch(err => { console.error('HArules: toggle rule failed:', err); t.checked = !enabled; });
    } else if (action === 'hist_show_calls') {
      this._histShowCalls = t.checked;
      this._render();
    }
  }

  _onClick(e) {
    const el = e.target.closest('[data-nav], [data-action]');
    if (!el || !this._shadow.contains(el)) return;

    if (el.dataset.nav !== undefined && !el.dataset.action) {
      // Let the browser handle new-tab / new-window clicks on real links.
      if (el.tagName === 'A' && (e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0)) return;
      e.preventDefault();
      this._navigate(el.dataset.nav);
      return;
    }

    const action = el.dataset.action;
    switch (action) {
      case 'more_info':
        this._showMoreInfo(el.dataset.entity);
        break;

      case 'cancel_override': {
        const entityId = el.dataset.entity;
        const label = el.textContent;
        el.disabled = true; el.textContent = 'Clearing…';
        this._hass.callWS({ type: 'rules/cancel_override', entity_id: entityId })
          .then(() => this._loadData())
          .catch(err => {
            console.error('HArules: cancel override failed:', err);
            el.disabled = false; el.textContent = label;
          });
        break;
      }

      case 'extend':
        this._extendOverride(el.dataset.entity, Number(el.dataset.secs), el);
        break;

      case 'extend_custom': {
        const amount = Number(this._extendAmount);
        if (!amount || amount <= 0) {
          this._extendError = 'Enter a positive number.';
          this._render();
          return;
        }
        this._extendOverride(el.dataset.entity, amount * Number(this._extendUnit), el, true);
        break;
      }

      case 'hist_window':
        this._histHours = Number(el.dataset.hours);
        this._render();
        break;

      case 'hist_more':
        this._histLimit += 200;
        this._render();
        break;

      case 'rule_menu': {
        e.stopPropagation();
        const ruleId = el.dataset.rule;
        const open = this._shadow.querySelector('.rule-menu');
        if (open && open.dataset.menuFor === ruleId) this._closeRuleMenu();
        else this._openRuleMenu(ruleId, el);
        break;
      }

      case 'delete_rule':
        this._deleteRule(el.dataset.rule);
        break;

      case 'toggle_tpl': {
        const id = el.dataset.tpl;
        if (this._expandedTpl.has(id)) this._expandedTpl.delete(id);
        else this._expandedTpl.add(id);
        this._render();
        break;
      }

      default:
    }
  }

  _extendOverride(entityId, seconds, btn, clearInput = false) {
    this._extendError = null;
    if (btn) btn.disabled = true;
    this._hass.callWS({ type: 'rules/extend_override', entity_id: entityId, seconds })
      .then(() => {
        if (clearInput) this._extendAmount = '';
        this._loadEntityDetail(entityId);
      })
      .catch(err => {
        this._extendError = err.message ?? 'Could not extend override';
        if (btn) btn.disabled = false;
        this._render();
      });
  }
}

// The HA app can load the module twice (e.g. a long-running session after an HA
// restart); a second define would throw.
if (!customElements.get('harules-panel')) {
  customElements.define('harules-panel', HaRulesPanel);
}
