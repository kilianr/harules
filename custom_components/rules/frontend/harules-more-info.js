/**
 * HArules status line in Home Assistant's entity dialog.
 *
 * Loaded on every frontend page via frontend.add_extra_js_url while the
 * setting `more_info_status` is on.  HA renders the body of its entity dialog
 * for every domain with one component, <ha-more-info-info>; after each of its
 * updates we make sure our own <harules-entity-status> element sits at the
 * top of its `.content`.  HA's component is not changed otherwise, and if a
 * HA update renames or restructures it, the line simply doesn't appear.
 *
 * The line: the controlling rule, or the manual override (with "Clear"), or
 * "no rule active".  Clicking it opens the HArules entity page and closes
 * the dialog.  Admins only (the HArules panel is admin-only).  Live updates
 * via the `harules_state_changed` event while the dialog is open.
 */

const STATUS_TAG = 'harules-entity-status';
const PANEL_PATH = '/harules';

/* -------------------------------------------------------------------------
 * Pure helpers (node-tested)
 * ---------------------------------------------------------------------- */

/** "until 14:32", "until Sat 06:00", or "until the rule ends" (no expiry). */
export function formatUntil(iso, now = new Date(), locale = undefined) {
  if (!iso) return 'until the rule ends';
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return '';
  const time = t.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit' });
  const sameDay = t.getFullYear() === now.getFullYear() && t.getMonth() === now.getMonth()
    && t.getDate() === now.getDate();
  if (sameDay) return `until ${time}`;
  return `until ${t.toLocaleDateString(locale, { weekday: 'short' })} ${time}`;
}

function priorityText(priority) {
  return priority === 'infinity' ? 'fallback rule' : `priority ${priority}`;
}

/**
 * What to show for a rules/entity_status result; null = show nothing.
 * Returns {kind, icon, title, detail, canClear}.
 */
export function statusView(status, now = new Date(), locale = undefined) {
  if (!status || !status.enabled || !status.managed) return null;
  if (status.override) {
    const o = status.override;
    const parts = [formatUntil(o.expires_at, now, locale)];
    if (o.confirmed) parts.push('confirmed');
    if (o.rule) parts.push(`rule: ${o.rule.name}`);
    return { kind: 'override', icon: 'mdi:hand-back-right', title: 'Manual override',
      detail: parts.filter(Boolean).join(' · '), canClear: true };
  }
  if (status.winner) {
    return { kind: 'winner', icon: 'mdi:cog-transfer-outline',
      title: `Controlled by ${status.winner.name}`,
      detail: `HArules · ${priorityText(status.winner.priority)}`, canClear: false };
  }
  return { kind: 'idle', icon: 'mdi:cog-transfer-outline', title: 'HArules: no rule active',
    detail: 'No rule applies to this entity right now', canClear: false };
}

/* -------------------------------------------------------------------------
 * <harules-entity-status>
 * ---------------------------------------------------------------------- */

const STYLES = `
  :host { display: block; margin-bottom: var(--ha-space-4, 16px); }
  :host([hidden]) { display: none; }
  .row {
    display: flex; align-items: center; gap: 12px; width: 100%; box-sizing: border-box;
    padding: 8px 8px 8px 12px; border: none; cursor: pointer; text-align: start;
    border-radius: var(--ha-card-border-radius, 12px);
    background: var(--secondary-background-color); color: var(--primary-text-color);
    font: inherit;
  }
  .row:hover { filter: brightness(0.97); }
  .row.override { background: rgba(var(--rgb-warning-color, 255, 166, 0), 0.15); }
  ha-icon { color: var(--secondary-text-color); flex: none; --mdc-icon-size: 22px; }
  .row.override ha-icon { color: var(--warning-color, #ffa600); }
  .text { flex: 1; min-width: 0; }
  .title { font-weight: 500; font-size: 14px; line-height: 20px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .detail { color: var(--secondary-text-color); font-size: 12px; line-height: 16px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .clear {
    flex: none; border: 1px solid var(--divider-color); border-radius: 16px;
    background: var(--card-background-color, transparent); color: var(--primary-color);
    padding: 4px 12px; font: inherit; font-size: 13px; cursor: pointer;
  }
  .clear[disabled] { opacity: 0.5; cursor: default; }
  .chevron { color: var(--secondary-text-color); flex: none; }
`;

export class HarulesEntityStatus extends HTMLElement {
  constructor() {
    super();
    this._shadow = this.attachShadow({ mode: 'open' });
    this._hass = null;
    this._entityId = null;
    this._status = null;
    this._token = 0;
    this._unsub = null;
    // No attributes here: the custom-element spec forbids them in the
    // constructor (createElement would throw). _render sets `hidden`.
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) { this._subscribe(); this._fetch(); }
  }

  set entityId(entityId) {
    if (entityId === this._entityId) return;
    this._entityId = entityId;
    this._status = null;
    this._render();
    this._fetch();
  }

  connectedCallback() {
    if (!this._status) this.hidden = true;
    this._subscribe();
  }

  disconnectedCallback() {
    const unsub = this._unsub;
    this._unsub = null;
    if (unsub) Promise.resolve(unsub).then(fn => { try { fn?.(); } catch (_) { /* gone */ } });
  }

  _isAdmin() { return !!this._hass?.user?.is_admin; }

  _subscribe() {
    if (this._unsub || !this.isConnected || !this._isAdmin() || !this._hass?.connection) return;
    this._unsub = this._hass.connection
      .subscribeEvents(() => this._fetch(), 'harules_state_changed')
      .catch(() => null);
  }

  async _fetch() {
    if (!this._hass || !this._entityId || !this._isAdmin()) { this._status = null; this._render(); return; }
    const token = ++this._token;
    try {
      const status = await this._hass.callWS({ type: 'rules/entity_status', entity_id: this._entityId });
      if (token !== this._token) return;
      this._status = status;
    } catch (_) {
      if (token !== this._token) return;
      this._status = null;  // HArules not running / older version: show nothing
    }
    this._render();
  }

  _render() {
    const view = statusView(this._status, new Date(), this._hass?.locale?.language);
    this.hidden = !view;
    if (!view) { this._shadow.innerHTML = ''; return; }
    this._shadow.innerHTML = `<style>${STYLES}</style>
      <div class="row ${view.kind}" role="link" tabindex="0" title="Open in HArules">
        <ha-icon></ha-icon>
        <div class="text"><div class="title"></div><div class="detail"></div></div>
        ${view.canClear ? '<button class="clear" type="button">Clear</button>' : ''}
        <ha-icon class="chevron" icon="mdi:chevron-right"></ha-icon>
      </div>`;
    const row = this._shadow.querySelector('.row');
    row.querySelector('ha-icon').setAttribute('icon', view.icon);
    row.querySelector('.title').textContent = view.title;
    row.querySelector('.detail').textContent = view.detail;
    row.addEventListener('click', () => this._open());
    row.addEventListener('keydown', e => {
      if (e.target !== row) return;  // Enter/Space on the Clear button presses the button
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); this._open(); }
    });
    const clear = this._shadow.querySelector('.clear');
    clear?.addEventListener('click', e => {
      e.stopPropagation();
      clear.disabled = true;
      clear.textContent = 'Clearing…';
      this._hass.callWS({ type: 'rules/cancel_override', entity_id: this._entityId })
        .catch(() => null)
        .finally(() => this._fetch());
    });
  }

  /** Open the HArules entity page, then close HA's dialog (as HA does for device links). */
  _open() {
    history.pushState(null, '', `${PANEL_PATH}/entity/${encodeURIComponent(this._entityId)}`);
    window.dispatchEvent(new CustomEvent('location-changed', { detail: { replace: false } }));
    this.dispatchEvent(new CustomEvent('close-dialog', { bubbles: true, composed: true }));
  }
}

/* -------------------------------------------------------------------------
 * Hook into HA's entity dialog
 * ---------------------------------------------------------------------- */

function attach(host) {
  const root = host.shadowRoot;
  if (!root) return;
  const anchor = root.querySelector('.content') ?? root.querySelector('.container');
  if (!anchor) return;
  let el = root.querySelector(STATUS_TAG);
  if (!el) {
    el = document.createElement(STATUS_TAG);
    anchor.prepend(el);
  } else if (el.parentNode !== anchor) {
    anchor.prepend(el);
  }
  el.hass = host.hass;
  el.entityId = host.entityId;
}

function patchMoreInfo() {
  const cls = customElements.get('ha-more-info-info');
  if (!cls || cls.prototype.__harulesPatched) return;
  const original = cls.prototype.updated;
  cls.prototype.updated = function patchedUpdated(changed) {
    if (original) original.call(this, changed);
    try { attach(this); } catch (err) { console.debug('HArules: status line not attached', err); }
  };
  cls.prototype.__harulesPatched = true;
}

if (typeof customElements !== 'undefined' && !customElements.get(STATUS_TAG)) {
  customElements.define(STATUS_TAG, HarulesEntityStatus);
  customElements.whenDefined('ha-more-info-info').then(patchMoreInfo);
}
