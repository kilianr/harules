/**
 * <harules-rule-editor> — visual rule editor built from Home Assistant's own
 * editor components.
 *
 * Page:      hass-subpage (back arrow, title, toolbar icons, save button in
 *            the "fab" slot) — same as HA's automation editor.
 * Sections:  ha-card + ha-form with HA selectors (basics, desired, override),
 *            ha-automation-condition (conditions), ha-automation-action
 *            inside ha-expansion-panel (hooks), ha-yaml-editor (YAML mode).
 * Backend:   rules/get_rule, rules/validate_rule (debounced live check — the
 *            exact save checks incl. HA's own action validation for hooks),
 *            rules/save_rule, rules/delete_rule, rules/editor_schema.
 *
 * HA only defines its editor elements once the automation editor has been
 * opened; loadHaElements() loads that route the way other custom panels do
 * (Alarmo, scheduler-card). If that fails the editor still works in a plain
 * YAML mode (ha-code-editor + YAML text), so a HA update can never lock the
 * user out of editing.
 *
 * Model: one rule object (`this._rule`) — exactly what goes into the YAML
 * file. Forms and YAML are two views of it; helpers in
 * harules-editor-utils.js convert between the object and each form's data.
 *
 * Events (bubbling, composed): editor-close, editor-saved {rule_id},
 * editor-deleted {rule_id}.
 */

const VERSION_QUERY = new URL(import.meta.url).search;
const U = await import(new URL(`./harules-editor-utils.js${VERSION_QUERY}`, import.meta.url).href);

const NEW_RULE = '__new__';

const REQUIRED_ELEMENTS = [
  'ha-form', 'ha-automation-condition', 'ha-automation-action', 'ha-yaml-editor',
  'ha-card', 'ha-expansion-panel', 'ha-alert', 'ha-button', 'ha-icon-button',
];

const HOOK_LABELS = {
  activation: ['When the rule becomes active', 'on_activation — once per activation'],
  deactivation: ['When the rule becomes inactive', 'on_deactivation — also when disabled'],
  win: ['When the rule takes over an entity', 'on_win — per entity'],
  lose: ['When the rule stops controlling an entity', 'on_lose — per entity'],
  override: ['When someone overrides an entity manually', 'on_override — per entity'],
  resume: ['When the rule takes back control after an override', 'on_resume — per entity'],
};

const LABELS = {
  name: 'Name',
  id: 'Rule ID',
  file: 'File',
  fallback: 'Fallback rule (priority ∞ — applies when no other rule does)',
  priority: 'Priority',
  enabled: 'Enabled',
  cancel_overrides_on_activate: 'Clear manual overrides when the rule becomes active',
  mode: 'Target',
  domain: 'Domain',
  labels: 'Labels',
  entity_id: 'Entity',
  timeout: 'Keep a manual change for',
  confirm_within: 'Confirmation window after the change was put back',
  timeout_after_confirmed: 'Keep a confirmed change for',
  cancel: 'Stop a running hook',
  reasons: 'Stop it when the rule…',
};

const HELPERS = {
  id: 'Unique; used in the rules list, links and hook variables.',
  file: 'YAML file in the rules directory that the new rule is added to.',
  priority: 'Lower number wins. Negative = safety rule (beats manual overrides). 0 is reserved.',
  timeout: 'Empty: a manual change is kept until the rule stops being active.',
  confirm_within: 'Repeating the change within this window makes it a confirmed override.',
  timeout_after_confirmed: 'How long a confirmed override is kept.',
};

const REASON_LABELS = {
  deactivated: 'becomes inactive', disabled: 'is disabled',
  outranked: 'loses to a more important rule', overridden: 'is overridden manually',
};

/* -------------------------------------------------------------------------
 * Loading HA's editor elements
 * ---------------------------------------------------------------------- */

let haLoad = null;

export function loadHaElements(hass) {
  if (!haLoad) haLoad = doLoadHaElements();
  return Promise.all([haLoad, loadEditorTranslations(hass)]).then(([ok]) => {
    if (!ok) haLoad = null;  // try again on the next open
    return ok;
  });
}

/**
 * HA's editor texts (condition/action descriptions, buttons) live in the
 * "config" translation fragment, which HA loads only when Settings is opened.
 * Without it every label of HA's editors renders empty. Loading it makes HA
 * push a new hass object (with the extended localize) to the panel.
 */
let translationsLoaded = false;
async function loadEditorTranslations(hass) {
  if (translationsLoaded || typeof hass?.loadFragmentTranslation !== 'function') return;
  try {
    await hass.loadFragmentTranslation('config');
    translationsLoaded = true;
  } catch (err) {
    console.warn('HArules: could not load HA editor translations:', err);
  }
}

async function doLoadHaElements() {
  const ready = () => REQUIRED_ELEMENTS.every(n => customElements.get(n));
  if (ready()) return true;
  try {
    await customElements.whenDefined('partial-panel-resolver');
    const ppr = document.createElement('partial-panel-resolver');
    const panels = [{ component_name: 'config', url_path: 'harules-tmp' }];
    const routes = typeof ppr._getRoutes === 'function' ? ppr._getRoutes(panels)
      : typeof ppr.getRoutes === 'function' ? ppr.getRoutes(panels) : null;
    await routes?.routes?.['harules-tmp']?.load?.();
    await customElements.whenDefined('ha-panel-config');
    const cfg = document.createElement('ha-panel-config');
    await cfg?.routerOptions?.routes?.automation?.load?.();
  } catch (err) {
    console.warn('HArules: could not load HA editor components:', err);
  }
  const timeout = new Promise(resolve => setTimeout(resolve, 8000));
  await Promise.race([Promise.all(REQUIRED_ELEMENTS.map(n => customElements.whenDefined(n))), timeout]);
  if (!ready()) {
    console.warn('HArules: visual editor unavailable, missing:',
      REQUIRED_ELEMENTS.filter(n => !customElements.get(n)));
  }
  return ready();
}

/* -------------------------------------------------------------------------
 * Styles
 * ---------------------------------------------------------------------- */

const STYLES = `
  :host { display: block; height: 100%; }
  .page { max-width: 1040px; margin: 0 auto; padding: 16px 16px 96px; box-sizing: border-box; }
  .fallback-header {
    display: flex; align-items: center; gap: 8px; padding: 8px 12px;
    background: var(--app-header-background-color, var(--primary-color));
    color: var(--app-header-text-color, #fff); position: sticky; top: 0; z-index: 2;
  }
  .fallback-header .title { flex: 1; font-size: 20px; }
  .fallback-header button {
    background: transparent; color: inherit; border: 1px solid currentColor;
    border-radius: 16px; padding: 4px 14px; cursor: pointer;
  }
  ha-card { display: block; margin-bottom: 16px; }
  .card-content { padding: 0 16px 16px; }
  .section-intro { color: var(--secondary-text-color); margin: 0 0 12px; font-size: 14px; }
  ha-alert { display: block; margin-bottom: 16px; }
  .desired-row {
    border: 1px solid var(--divider-color); border-radius: 12px;
    padding: 12px 8px 4px 12px; margin-bottom: 12px; position: relative;
  }
  .desired-row .row-head { display: flex; justify-content: flex-end; margin: -8px -4px 0 0; }
  .add-row { display: flex; gap: 8px; margin-top: 4px; }
  ha-expansion-panel { margin-bottom: 8px; --expansion-panel-summary-padding: 0 16px; }
  .hook-body { padding: 0 8px 12px; }
  .hook-cancel { margin-top: 12px; }
  .note { color: var(--secondary-text-color); font-size: 13px; margin: 8px 0 0; }
  .yaml-card { padding: 8px 0; }
  .center { padding: 48px 16px; text-align: center; color: var(--secondary-text-color); }
  ha-button[slot="fab"] { --mdc-theme-primary: var(--primary-color); }
  .leave-backdrop {
    position: fixed; inset: 0; z-index: 10; background: rgba(0,0,0,.4);
    display: flex; align-items: center; justify-content: center; padding: 16px;
  }
  .leave-dialog {
    background: var(--card-background-color, #fff); color: var(--primary-text-color);
    border-radius: var(--ha-dialog-border-radius, 28px); padding: 24px; max-width: 440px; width: 100%;
    box-shadow: 0 8px 32px rgba(0,0,0,.3);
  }
  .leave-dialog h2 { margin: 0 0 12px; font-size: 22px; font-weight: 400; }
  .leave-dialog p { margin: 0 0 24px; color: var(--secondary-text-color); line-height: 1.5; }
  .leave-actions { display: flex; justify-content: flex-end; gap: 8px; }
  .leave-actions button {
    border: none; background: none; color: var(--primary-color); font: inherit; font-weight: 500;
    padding: 10px 16px; border-radius: 20px; cursor: pointer;
  }
  .leave-actions button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .fab-save {
    position: fixed; right: 24px; bottom: 24px; z-index: 3;
  }
`;

/* -------------------------------------------------------------------------
 * Element
 * ---------------------------------------------------------------------- */

class HaRulesRuleEditor extends HTMLElement {
  constructor() {
    super();
    this._shadow = this.attachShadow({ mode: 'open' });
    this._hass = null;
    this._narrow = false;
    this.rules = [];          // rules list from rules/list_rules (priorities, ids)
    this.rulesDir = '';
    this._ruleId = null;      // rule being edited, NEW_RULE, or null
    this._rule = null;        // the rule object
    this._original = '';      // JSON of the last loaded/saved rule (dirty check)
    this._editable = true;    // false: rule lives outside rules.yaml (read-only, like HA)
    this._sourceFile = '';    // file of the open rule (read-only notice)
    this.pendingCopy = null;  // rule to start a new rule from (Duplicate)
    this._idTouched = false;
    this._mode = 'visual';    // 'visual' | 'yaml'
    this._isTemplate = false; // rule template (for_each): YAML only
    this._visualOk = null;    // HA elements loaded?
    this._schema = null;      // rules/editor_schema
    this._loading = false;
    this._loadToken = 0;
    this._saving = false;
    this._saveError = null;
    this._validation = null;  // {valid, error}
    this._validateTimer = null;
    this._validateToken = 0;
    this._yamlError = null;
    this._yamlText = '';      // plain-YAML fallback mode
    this._lostExtras = null;  // {before, keys} when HA's editor dropped HArules keys
    this._haEls = new Set();  // HA elements that need .hass
    this._published = false;  // last dirty state published to HA / the browser
    this._leavePrompt = null;
    this._onBeforeUnload = e => { e.preventDefault(); e.returnValue = ''; };
  }

  set hass(hass) {
    this._hass = hass;
    for (const el of this._haEls) {
      if (el.isConnected) el.hass = hass; else this._haEls.delete(el);
    }
  }
  get hass() { return this._hass; }

  set narrow(narrow) {
    this._narrow = !!narrow;
    if (this._page && 'narrow' in this._page) this._page.narrow = this._narrow;
  }
  get narrow() { return this._narrow; }

  /* ---------------------------------------------------------------------
   * Public API used by the panel
   * ------------------------------------------------------------------ */

  /** Open a rule (id) or a new rule (NEW_RULE). Re-opening the current rule keeps its state. */
  async open(ruleId) {
    if (ruleId === this._ruleId && this._rule) { this._render(); return; }
    const token = ++this._loadToken;
    this._ruleId = ruleId;
    this._rule = null;
    this._saveError = null;
    this._validation = null;
    this._yamlError = null;
    this._lostExtras = null;
    this._loading = true;
    this._mode = 'visual';  // like HA's editors: every rule opens in the visual view
    this._render();

    this._visualOk = await loadHaElements(this._hass);
    if (!this._visualOk) this._mode = 'yaml';
    if (!this._schema) {
      try {
        this._schema = await this._hass.callWS({ type: 'rules/editor_schema' });
      } catch (_) {
        this._schemaFallback = { domains: {}, rules_dir: this.rulesDir };  // retried next open
      }
    }
    if (token !== this._loadToken) return;

    try {
      if (ruleId === NEW_RULE) {
        const priority = U.suggestPriority(this.rules.map(r => (r.is_infinity ? '.inf' : r.priority)));
        const copy = this.pendingCopy;
        this.pendingCopy = null;
        this._rule = copy ? U.duplicateRule(copy, priority, this.rules.map(r => r.id)) : U.newRule(priority);
        this._editable = true;
        this._sourceFile = '';
        this._idTouched = !!copy;
        this._yamlText = `id: \nname: \npriority: ${priority}\ndesired: {}\n`;
      } else {
        const res = await this._hass.callWS({ type: 'rules/get_rule', rule_id: ruleId });
        if (token !== this._loadToken) return;
        this._rule = res.rule ?? {};
        this._yamlText = res.yaml_content ?? '';
        this._idTouched = true;
        this._editable = res.editable !== false;
        this._sourceFile = res.source_file ?? '';
        if (!this._editable) this._mode = 'yaml';
      }
      // A rule template uses placeholders and entity selectors the
      // visual editor can't show: it is edited as YAML.
      this._isTemplate = !!this._rule?.for_each;
      if (this._isTemplate) {
        this._mode = 'yaml';
      }
      this._original = this._snapshot();
    } catch (err) {
      this._saveError = err?.message ?? String(err);
    }
    this._loading = false;
    this._render();
  }

  /** Forget the open rule (next open() reloads it). */
  reset() {
    this._loadToken++;
    this._ruleId = null;
    this._rule = null;
    this._yamlError = null;
    clearTimeout(this._validateTimer);
    this._publishDirty();
  }

  isDirty() {
    if (this._loading || !this._ruleId) return false;
    if (!this._rule) return false;
    if (this._yamlError) return true;  // like HA: invalid, unapplied YAML is unsaved work
    return this._snapshot() !== this._original;
  }

  /**
   * Ask before leaving with unsaved changes — HA's "Save changes?" choice:
   * Save, Discard or Cancel.  Resolves true when leaving may proceed.
   */
  confirmLeave() {
    if (!this.isDirty()) return Promise.resolve(true);
    if (this._leavePrompt) return this._leavePrompt;
    this._leavePrompt = new Promise(resolve => {
      const box = document.createElement('div');
      box.className = 'leave-backdrop';
      box.innerHTML = `<div class="leave-dialog" role="dialog" aria-modal="true">
          <h2>Save changes?</h2>
          <p>You have made changes to this rule. You can save them, or discard them and leave.</p>
          <div class="leave-actions">
            <button data-choice="cancel">Cancel</button>
            <button data-choice="discard">Discard</button>
            <button data-choice="save" class="primary">Save</button>
          </div></div>`;
      const done = ok => { box.remove(); this._leavePrompt = null; resolve(ok); };
      box.addEventListener('click', async e => {
        const choice = e.target.closest('[data-choice]')?.dataset.choice;
        if (!choice && e.target === box) return done(false);
        if (choice === 'cancel') done(false);
        if (choice === 'discard') { this._original = this._snapshot(); this._yamlError = null; this._publishDirty(); done(true); }
        if (choice === 'save') {
          await this._save();
          done(!this.isDirty());
        }
      });
      box.addEventListener('keydown', e => { if (e.key === 'Escape') done(false); });
      this._shadow.appendChild(box);
      box.querySelector('.primary').focus();
    });
    return this._leavePrompt;
  }

  /**
   * Mirror HA's own dirty-state handling: the global window.isDirtyState
   * (HA then postpones automatic reloads for a new frontend version) and a
   * browser warning when the tab is closed or reloaded.
   */
  _publishDirty() {
    const dirty = this.isConnected && this.isDirty();
    if (dirty === this._published) return;
    this._published = dirty;
    if (dirty) window.addEventListener('beforeunload', this._onBeforeUnload);
    else window.removeEventListener('beforeunload', this._onBeforeUnload);
    if (window.isDirtyState !== dirty) {
      window.isDirtyState = dirty;
      window.dispatchEvent(new CustomEvent('dirty-state-changed', { detail: { isDirty: dirty } }));
    }
  }

  disconnectedCallback() {
    const was = this._published;
    this._published = false;
    window.removeEventListener('beforeunload', this._onBeforeUnload);
    if (was && window.isDirtyState) {
      window.isDirtyState = false;
      window.dispatchEvent(new CustomEvent('dirty-state-changed', { detail: { isDirty: false } }));
    }
  }

  connectedCallback() { this._publishDirty(); }

  /* ---------------------------------------------------------------------
   * State helpers
   * ------------------------------------------------------------------ */

  _schemaOrFallback() { return this._schema ?? this._schemaFallback ?? null; }

  _snapshot() {
    return this._mode === 'yaml' && !this._visualOk ? this._yamlText : JSON.stringify(this._rule);
  }

  _isNew() { return this._ruleId === NEW_RULE; }

  /** Replace the rule object (from a form) and schedule a live check. */
  _setRule(rule, { rerender = [] } = {}) {
    this._rule = rule;
    for (const section of rerender) this._renderSection(section);
    this._updateChrome();
    this._scheduleValidate();
    this._publishDirty();
  }

  _fire(type, detail = {}) {
    this.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true }));
  }

  _ha(tag, props = {}) {
    const el = document.createElement(tag);
    if (this._hass) el.hass = this._hass;
    Object.assign(el, props);
    this._haEls.add(el);
    return el;
  }

  /* ---------------------------------------------------------------------
   * Validation, save, delete, back
   * ------------------------------------------------------------------ */

  _wireMessage(type) {
    const msg = { type };
    if (this._mode === 'yaml' && !this._visualOk) msg.yaml_content = this._yamlText;
    else msg.rule = U.toWire(U.orderRule(this._rule));
    if (!this._isNew()) msg.original_rule_id = this._ruleId;
    return msg;
  }

  _scheduleValidate() {
    if (!this._editable) return;
    clearTimeout(this._validateTimer);
    this._validateTimer = setTimeout(() => this._validate(), 600);
  }

  async _validate() {
    if (!this._rule && !this._yamlText) return;
    if (this._yamlError) return;
    const token = ++this._validateToken;
    try {
      const res = await this._hass.callWS(this._wireMessage('rules/validate_rule'));
      if (token !== this._validateToken) return;
      this._validation = res;
    } catch (err) {
      if (token !== this._validateToken) return;
      this._validation = { valid: false, error: err?.message ?? String(err) };
    }
    this._renderAlerts();
  }

  async _save() {
    if (this._saving || this._loading) return;
    if (this._yamlError) { this._saveError = `YAML: ${this._yamlError}`; this._renderAlerts(); return; }
    this._saving = true;
    this._saveError = null;
    this._updateChrome();
    try {
      const res = await this._hass.callWS(this._wireMessage('rules/save_rule'));
      const id = res.rule_id;
      this._ruleId = id;
      this._original = this._snapshot();
      this._validation = { valid: true };
      this._fire('editor-saved', { rule_id: id });
    } catch (err) {
      this._saveError = err?.message ?? String(err);
    }
    this._saving = false;
    this._renderAlerts();
    this._updateChrome();
    this._publishDirty();
  }

  async _delete() {
    if (this._isNew()) { this._back(); return; }
    const name = this._rule?.name || this._ruleId;
    if (!confirm(`Delete rule "${name}"? This cannot be undone.`)) return;
    try {
      await this._hass.callWS({ type: 'rules/delete_rule', rule_id: this._ruleId });
      const id = this._ruleId;
      this.reset();
      this._fire('editor-deleted', { rule_id: id });
    } catch (err) {
      this._saveError = `Delete failed: ${err?.message ?? err}`;
      this._renderAlerts();
    }
  }

  /** Editable copy of a read-only rule, saved into rules.yaml (like HA's Duplicate). */
  _duplicate() {
    this._fire('editor-duplicate', { rule: U.toWire(this._rule) });
  }

  async _back() {
    if (!(await this.confirmLeave())) return;
    this.reset();
    this._fire('editor-close');
  }

  _toggleMode() {
    if (!this._visualOk) return;
    if (this._mode === 'yaml') {
      if (this._yamlError) { this._renderAlerts(); return; }
      this._mode = 'visual';
    } else {
      this._mode = 'yaml';
    }
    this._render();
  }

  /* ---------------------------------------------------------------------
   * Rendering — page chrome
   * ------------------------------------------------------------------ */

  _title() {
    if (this._isNew()) return this._rule?.name ? this._rule.name : 'New rule';
    return this._rule?.name || this._ruleId || 'Rule';
  }

  _render() {
    this._haEls.clear();
    this._shadow.innerHTML = `<style>${STYLES}</style>`;

    const useSubpage = !!customElements.get('hass-subpage');
    let page;
    if (useSubpage) {
      page = this._ha('hass-subpage', { narrow: this.narrow, header: this._title(), backCallback: () => this._back() });
      page.mainPage = false;
      this._addToolbarIcons(page);
    } else {
      page = document.createElement('div');
      const head = document.createElement('div');
      head.className = 'fallback-header';
      head.innerHTML = `<button data-act="back">←</button><span class="title"></span>
        <button data-act="mode"></button><button data-act="delete">Delete</button><button data-act="save">Save</button>`;
      head.querySelector('.title').textContent = this._title();
      head.addEventListener('click', e => {
        const act = e.target.closest('[data-act]')?.dataset.act;
        if (act === 'back') this._back();
        if (act === 'mode') this._toggleMode();
        if (act === 'delete') this._delete();
        if (act === 'save') this._save();
      });
      page.appendChild(head);
    }
    this._page = page;

    const body = document.createElement('div');
    body.className = 'page';
    this._body = body;
    page.appendChild(body);

    this._alerts = document.createElement('div');
    body.appendChild(this._alerts);

    if (this._loading || !this._rule) {
      const msg = document.createElement('div');
      msg.className = 'center';
      msg.textContent = this._loading ? 'Loading…' : '';
      body.appendChild(msg);
    } else if (this._mode === 'yaml') {
      body.appendChild(this._renderYaml());
    } else {
      this._sections = {};
      for (const name of ['basics', 'conditions', 'desired', 'override', 'hooks']) {
        const holder = document.createElement('div');
        this._sections[name] = holder;
        body.appendChild(holder);
        this._renderSection(name);
      }
    }

    if (useSubpage) {
      this._saveBtn = this._ha('ha-button', {});
      this._saveBtn.slot = 'fab';
      this._saveBtn.classList.add('fab-save');
      this._saveBtn.setAttribute('raised', '');
      this._saveBtn.setAttribute('size', 'l');
      this._saveBtn.addEventListener('click', () => this._save());
      page.appendChild(this._saveBtn);
    }

    this._shadow.appendChild(page);
    this._renderAlerts();
    this._updateChrome();
  }

  _addToolbarIcons(page) {
    const mk = (icon, label, onClick) => {
      const btn = this._ha('ha-icon-button', { label });
      btn.slot = 'toolbar-icon';
      btn.title = label;
      const ic = document.createElement('ha-icon');
      ic.icon = icon;
      ic.setAttribute('icon', icon);
      btn.appendChild(ic);
      btn.addEventListener('click', onClick);
      page.appendChild(btn);
      return btn;
    };
    if (!this._editable) {
      mk('mdi:content-copy', 'Duplicate', () => this._duplicate());
      return;
    }
    if (this._visualOk && !this._isTemplate) {
      this._modeBtn = mk(this._mode === 'yaml' ? 'mdi:form-select' : 'mdi:code-braces',
        this._mode === 'yaml' ? 'Edit in visual editor' : 'Edit in YAML', () => this._toggleMode());
    }
    if (!this._isNew()) mk('mdi:delete', 'Delete rule', () => this._delete());
  }

  /** Save button state, title, fallback header labels. */
  _updateChrome() {
    const dirty = this._editable && (this.isDirty() || this._isNew());
    if (this._saveBtn) {
      this._saveBtn.textContent = this._saving ? 'Saving…' : 'Save';
      this._saveBtn.disabled = this._saving || this._loading;
      this._saveBtn.style.display = dirty ? '' : 'none';
    }
    if (this._page && 'header' in this._page) this._page.header = this._title();
    const modeBtn = this._shadow.querySelector('.fallback-header [data-act="mode"]');
    if (modeBtn) {
      modeBtn.textContent = this._mode === 'yaml' ? 'Visual' : 'YAML';
      modeBtn.style.display = this._visualOk && !this._isTemplate ? '' : 'none';
    }
  }

  _renderAlerts() {
    if (!this._alerts) return;
    this._alerts.innerHTML = '';
    const add = (type, title, text, action) => {
      if (customElements.get('ha-alert')) {
        const a = document.createElement('ha-alert');
        a.setAttribute('alert-type', type);
        if (title) a.setAttribute('title', title);
        a.textContent = text;
        if (action) { action.slot = 'action'; a.appendChild(action); }
        this._alerts.appendChild(a);
      } else {
        const d = document.createElement('div');
        d.className = 'note';
        d.textContent = `${title ? `${title}: ` : ''}${text}`;
        if (action) d.appendChild(action);
        this._alerts.appendChild(d);
      }
    };
    if (!this._editable && this._rule) {
      const dup = this._ha('ha-button', {});
      dup.textContent = 'Duplicate';
      dup.addEventListener('click', () => this._duplicate());
      const file = (this._sourceFile || '').split('/').pop();
      add('info', 'Read-only',
        `This rule can't be edited from the UI, because it is stored in ${file}, not in rules.yaml. ` +
        'Duplicate it to get an editable copy, or edit the file directly.', dup);
    }
    if (this._isTemplate) {
      add('info', 'Rule template', U.templateNote(this._rule?.for_each));
    }
    if (this._visualOk === false) {
      add('warning', 'Visual editor unavailable',
        'Home Assistant\'s editor components could not be loaded — editing as YAML.');
    }
    if (this._saveError) add('error', 'Not saved', this._saveError);
    else if (this._yamlError) add('error', 'Invalid YAML', this._yamlError);
    else if (this._validation && !this._validation.valid) add('error', 'This rule cannot be saved yet', this._validation.error);
    if (this._lostExtras) {
      const undo = this._ha('ha-button', {});
      undo.textContent = 'Undo';
      undo.addEventListener('click', () => {
        const before = this._lostExtras.before;
        this._lostExtras = null;
        this._setRule({ ...this._rule, conditions: before }, { rerender: ['conditions'] });
        this._renderAlerts();
      });
      add('warning', 'HArules settings removed',
        `The last change removed ${this._lostExtras.keys.join(', ')} from a condition. ` +
        'If that was not intended, undo it.', undo);
    }
  }

  /* ---------------------------------------------------------------------
   * YAML mode
   * ------------------------------------------------------------------ */

  _renderYaml() {
    const card = this._card(null);
    card.classList.add('yaml-card');
    if (this._visualOk) {
      const ed = this._ha('ha-yaml-editor', { readOnly: !this._editable });
      const view = { ...this._rule };
      if (U.isInfinity(view.priority)) view.priority = Infinity;
      ed.defaultValue = U.orderRule(view);
      ed.addEventListener('value-changed', ev => {
        ev.stopPropagation();
        const { value, isValid } = ev.detail ?? {};
        if (isValid === false) { this._yamlError = 'not valid YAML'; this._renderAlerts(); this._publishDirty(); return; }
        if (!value || typeof value !== 'object' || Array.isArray(value)) {
          this._yamlError = 'the rule must be a mapping (id, name, priority, …)';
          this._renderAlerts();
          this._publishDirty();
          return;
        }
        this._yamlError = null;
        const rule = { ...value };
        if (U.isInfinity(rule.priority)) rule.priority = '.inf';
        this._setRule(rule);
        this._renderAlerts();
      });
      card.appendChild(ed);
    } else {
      const ed = this._ha('ha-code-editor', {
        mode: 'yaml', autocompleteEntities: true, linewrap: true, readOnly: !this._editable,
      });
      ed.value = this._yamlText;
      ed.addEventListener('value-changed', ev => {
        this._yamlText = ev.detail?.value ?? ed.value;
        this._updateChrome();
        this._scheduleValidate();
        this._publishDirty();
      });
      card.appendChild(ed);
    }
    return card;
  }

  /* ---------------------------------------------------------------------
   * Visual mode — sections
   * ------------------------------------------------------------------ */

  _card(header, intro) {
    const card = this._ha('ha-card', {});
    if (header) card.setAttribute('header', header);
    if (intro) {
      const p = document.createElement('div');
      p.className = 'card-content';
      const t = document.createElement('p');
      t.className = 'section-intro';
      t.textContent = intro;
      p.appendChild(t);
      card.appendChild(p);
    }
    return card;
  }

  _content(card) {
    let c = card.querySelector(':scope > .card-content');
    if (!c) { c = document.createElement('div'); c.className = 'card-content'; card.appendChild(c); }
    return c;
  }

  _form(schema, data, onChange) {
    const form = this._ha('ha-form', {
      schema, data,
      computeLabel: s => LABELS[s.name] ?? s.label ?? s.name,
      computeHelper: s => HELPERS[s.name] ?? s.helper ?? '',
    });
    form.addEventListener('value-changed', ev => {
      ev.stopPropagation();
      onChange(ev.detail.value, form);
    });
    return form;
  }

  _renderSection(name) {
    const holder = this._sections?.[name];
    if (!holder) return;
    holder.innerHTML = '';
    const card = {
      basics: () => this._basicsCard(),
      conditions: () => this._conditionsCard(),
      desired: () => this._desiredCard(),
      override: () => this._overrideCard(),
      hooks: () => this._hooksCard(),
    }[name]();
    if (card) holder.appendChild(card);
  }

  /* --- basics --------------------------------------------------------- */

  _basicsSchema(data) {
    return [
      { name: 'name', required: true, selector: { text: {} } },
      { name: 'id', required: true, selector: { text: {} } },
      { name: 'fallback', selector: { boolean: {} } },
      ...(data.fallback ? [] : [{ name: 'priority', required: true, selector: { number: { mode: 'box', step: 'any' } } }]),
      { name: 'enabled', selector: { boolean: {} } },
      { name: 'cancel_overrides_on_activate', selector: { boolean: {} } },
    ];
  }

  _basicsCard() {
    const card = this._card('Rule');
    const data = U.basicsFromRule(this._rule);
    const form = this._form(this._basicsSchema(data), data, (value, f) => {
      const next = { ...value };
      if (this._isNew() && !this._idTouched && next.name !== data.name) {
        next.id = U.toSnakeCase(next.name);
      }
      if (next.id !== data.id && next.name === data.name) this._idTouched = true;
      const fallbackChanged = !!next.fallback !== !!data.fallback;
      Object.assign(data, next);
      f.data = { ...data };
      if (fallbackChanged) f.schema = this._basicsSchema(data);
      this._setRule(U.applyBasics(this._rule, next),
        { rerender: fallbackChanged ? ['conditions'] : [] });
    });
    this._content(card).appendChild(form);
    return card;
  }

  /* --- conditions ----------------------------------------------------- */

  _conditionsCard() {
    if (U.isInfinity(this._rule.priority)) return null;
    const card = this._card('Conditions',
      'The rule is active while all of these are true. A rule without conditions is always active. ' +
      'Conditions with HArules timing (activation / deactivation) are edited as YAML inside their row.');
    const content = this._content(card);
    const notes = document.createElement('div');
    const list = this._ha('ha-automation-condition', { conditions: [...(this._rule.conditions ?? [])] });
    list.addEventListener('value-changed', ev => {
      ev.stopPropagation();
      const value = ev.detail.value ?? [];
      list.conditions = value;  // controlled component
      const before = this._rule.conditions ?? [];
      const lost = U.droppedExtras(before, value);
      // A later change that loses nothing clears the warning (its Undo would
      // otherwise throw that change away).
      const hadWarning = !!this._lostExtras;
      this._lostExtras = lost.length ? { before, keys: [...new Set(lost)] } : null;
      const next = { ...this._rule };
      if (value.length) next.conditions = value; else delete next.conditions;
      this._setRule(next);
      this._renderDaysNotes(notes);
      if (lost.length || hadWarning) this._renderAlerts();
    });
    content.appendChild(list);
    content.appendChild(notes);
    this._renderDaysNotes(notes);
    return card;
  }

  _renderDaysNotes(holder) {
    holder.innerHTML = '';
    for (const n of U.daysOfMonthNotes(this._rule.conditions)) {
      const p = document.createElement('p');
      p.className = 'note';
      p.textContent = `Time condition (${n.label}) is also limited to days of the month ${n.days.join(', ')} ` +
        '— HA\'s time editor doesn\'t show this HArules setting; edit it as YAML.';
      holder.appendChild(p);
    }
  }

  /* --- desired -------------------------------------------------------- */

  _domains() { return Object.keys(this._schemaOrFallback()?.domains ?? {}).sort(); }

  /** HA selector for one desired property (from HA's service description where possible). */
  _propertySelector(domain, prop, entityId) {
    const spec = this._schemaOrFallback()?.domains?.[domain]?.[prop] ?? {};
    const stateObj = entityId ? this._hass?.states?.[entityId] : null;
    const attrOptions = spec.options_attribute && stateObj?.attributes?.[spec.options_attribute];
    if (Array.isArray(attrOptions) && attrOptions.length) {
      return { select: { options: attrOptions.map(String), mode: 'dropdown' } };
    }
    if (spec.options) return { select: { options: spec.options, mode: 'dropdown' } };
    if (spec.write_only) return { text: { type: 'password' } };
    if (spec.service && spec.field) {
      const [d, s] = spec.service.split('.');
      const field = findField(this._hass?.services?.[d]?.[s]?.fields, spec.field);
      if (field?.selector) return field.selector;
    }
    return spec.numeric ? { number: { mode: 'box', step: 'any' } } : { text: {} };
  }

  _propertySchema(domain, entityId) {
    const props = this._schemaOrFallback()?.domains?.[domain] ?? {};
    const out = [];
    for (const [prop, spec] of Object.entries(props)) {
      out.push({ name: prop, label: prop, selector: this._propertySelector(domain, prop, entityId) });
      if (spec.numeric) {
        out.push({ name: `${prop}__tolerance`, label: `${prop} tolerance`,
          helper: 'No service call while the value is within ± this much.',
          selector: { number: { mode: 'box', step: 'any', min: 0 } } });
      }
    }
    return out;
  }

  /** Form data ↔ desired properties (value + tolerance fields). */
  _propsToData(props) {
    const data = {};
    for (const [k, raw] of Object.entries(props ?? {})) {
      const { value, tolerance } = U.splitProperty(raw);
      data[k] = value;
      if (tolerance !== undefined) data[`${k}__tolerance`] = tolerance;
    }
    return data;
  }

  _dataToProps(domain, data) {
    const props = {};
    for (const prop of Object.keys(this._schemaOrFallback()?.domains?.[domain] ?? {})) {
      const v = U.joinProperty(data[prop], data[`${prop}__tolerance`]);
      if (v !== undefined) props[prop] = v;
    }
    return props;
  }

  _desiredCard() {
    const card = this._card('Desired state',
      'What the rule sets while it is active and wins: explicit entities, or every entity of a domain carrying all given labels.');
    const content = this._content(card);
    const desired = U.desiredFromRule(this._rule);
    const commit = () => this._setRule(U.applyDesired(this._rule, desired));

    const modeForm = this._form([{ name: 'mode', selector: { select: { mode: 'box', options: [
      { value: 'entities', label: 'Entities' }, { value: 'label', label: 'All entities with labels' },
    ] } } }], { mode: desired.mode }, value => {
      desired.mode = value.mode;
      if (desired.mode === 'label' && !desired.label.domain) {
        desired.label.domain = U.domainOf(desired.entities[0]?.entity_id) || 'light';
      }
      commit();
      this._renderSection('desired');
    });
    content.appendChild(modeForm);

    if (desired.mode === 'label') {
      const lbl = desired.label;
      const schemaFor = () => [
        { name: 'domain', required: true, selector: { select: { mode: 'dropdown', options: this._domains() } } },
        { name: 'labels', required: true, selector: { label: { multiple: true } } },
        ...this._propertySchema(lbl.domain),
      ];
      const data = { domain: lbl.domain, labels: lbl.labels, ...this._propsToData(lbl.props) };
      const form = this._form(schemaFor(), data, (value, f) => {
        const domainChanged = value.domain !== lbl.domain;
        lbl.domain = value.domain;
        lbl.labels = value.labels ?? [];
        lbl.props = domainChanged ? {} : this._dataToProps(lbl.domain, value);
        f.data = { domain: lbl.domain, labels: lbl.labels, ...this._propsToData(lbl.props) };
        if (domainChanged) f.schema = schemaFor();
        commit();
      });
      content.appendChild(form);
      return card;
    }

    desired.entities.forEach(row => content.appendChild(this._desiredRow(desired, row, commit)));
    const add = this._ha('ha-button', {});
    add.textContent = 'Add entity';
    add.addEventListener('click', () => {
      desired.entities.push({ entity_id: '', props: {} });
      content.insertBefore(this._desiredRow(desired, desired.entities.at(-1), commit), addRow);
    });
    const addRow = document.createElement('div');
    addRow.className = 'add-row';
    addRow.appendChild(add);
    content.appendChild(addRow);
    return card;
  }

  _desiredRow(desired, row, commit) {
    const box = document.createElement('div');
    box.className = 'desired-row';
    const head = document.createElement('div');
    head.className = 'row-head';
    const del = this._ha('ha-icon-button', { label: 'Remove entity' });
    del.title = 'Remove entity';
    const ic = document.createElement('ha-icon');
    ic.setAttribute('icon', 'mdi:close');
    del.appendChild(ic);
    del.addEventListener('click', () => {
      const i = desired.entities.indexOf(row);
      if (i >= 0) desired.entities.splice(i, 1);
      box.remove();
      commit();
    });
    head.appendChild(del);
    box.appendChild(head);

    const domains = this._domains();
    const taken = () => desired.entities.filter(r => r !== row).map(r => r.entity_id).filter(Boolean);
    const schemaFor = () => [
      { name: 'entity_id', required: true, selector: { entity: {
        filter: [{ domain: domains }], exclude_entities: taken() } } },
      ...(row.entity_id ? this._propertySchema(U.domainOf(row.entity_id), row.entity_id) : []),
    ];
    const form = this._form(schemaFor(), { entity_id: row.entity_id, ...this._propsToData(row.props) },
      (value, f) => {
        const entityChanged = (value.entity_id ?? '') !== row.entity_id;
        const domainChanged = U.domainOf(value.entity_id) !== U.domainOf(row.entity_id);
        row.entity_id = value.entity_id ?? '';
        row.props = domainChanged ? {} : this._dataToProps(U.domainOf(row.entity_id), value);
        f.data = { entity_id: row.entity_id, ...this._propsToData(row.props) };
        if (entityChanged) f.schema = schemaFor();
        commit();
      });
    box.appendChild(form);
    return box;
  }

  /* --- override ------------------------------------------------------- */

  _overrideCard() {
    const card = this._card('Manual overrides',
      'When someone changes a controlled entity by hand, HArules keeps that change for a while before putting the rule\'s state back.');
    const dur = { duration: { enable_day: false } };
    const schema = [
      { name: 'timeout', selector: dur },
      { name: 'confirm_within', selector: dur },
      { name: 'timeout_after_confirmed', selector: dur },
    ];
    const form = this._form(schema, U.overrideFromRule(this._rule), (value, f) => {
      f.data = value;
      this._setRule(U.applyOverride(this._rule, value));
    });
    this._content(card).appendChild(form);
    return card;
  }

  /* --- hooks ---------------------------------------------------------- */

  _hooksCard() {
    const card = this._card('Hooks',
      'Home Assistant actions that run when something happens to this rule — the same actions as in automations. ' +
      'A running hook is stopped when the opposite event happens.');
    const content = this._content(card);
    for (const kind of U.HOOK_KINDS) content.appendChild(this._hookPanel(kind));
    return card;
  }

  _hookPanel(kind) {
    const hook = U.hookFromRule(this._rule, kind);
    const [title, sub] = HOOK_LABELS[kind];
    const panel = this._ha('ha-expansion-panel', { header: title, secondary: sub });
    panel.setAttribute('outlined', '');
    panel.expanded = hook.actions.length > 0;
    const body = document.createElement('div');
    body.className = 'hook-body';

    const actions = this._ha('ha-automation-action', { actions: [...hook.actions] });
    actions.addEventListener('value-changed', ev => {
      ev.stopPropagation();
      hook.actions = ev.detail.value ?? [];
      actions.actions = hook.actions;  // controlled component
      this._setRule(U.applyHook(this._rule, kind, hook));
    });
    body.appendChild(actions);

    const reasons = U.CANCEL_REASONS[kind];
    const options = [
      { value: 'always', label: 'Always, when the opposite event happens' },
      { value: 'never', label: 'Never — let it finish' },
      ...(reasons ? [{ value: 'reasons', label: 'Only for some reasons' }] : []),
    ];
    const schemaFor = () => [
      { name: 'cancel', selector: { select: { mode: 'dropdown', options } } },
      ...(hook.cancel === 'reasons' && reasons ? [{ name: 'reasons', selector: { select: {
        multiple: true, mode: 'list', options: reasons.map(r => ({ value: r, label: REASON_LABELS[r] ?? r })),
      } } }] : []),
    ];
    const cancelForm = this._form(schemaFor(), { cancel: hook.cancel, reasons: hook.reasons }, (value, f) => {
      const modeChanged = value.cancel !== hook.cancel;
      hook.cancel = value.cancel;
      hook.reasons = value.reasons ?? [];
      f.data = { cancel: hook.cancel, reasons: hook.reasons };
      if (modeChanged) f.schema = schemaFor();
      this._setRule(U.applyHook(this._rule, kind, hook));
    });
    const wrap = document.createElement('div');
    wrap.className = 'hook-cancel';
    wrap.appendChild(cancelForm);
    body.appendChild(wrap);

    panel.appendChild(body);
    return panel;
  }
}

/** A service field by name, also inside HA's collapsible field sections. */
function findField(fields, name) {
  if (!fields || typeof fields !== 'object') return null;
  if (fields[name]) return fields[name];
  for (const f of Object.values(fields)) {
    if (f && typeof f === 'object' && f.fields) {
      const found = findField(f.fields, name);
      if (found) return found;
    }
  }
  return null;
}

if (!customElements.get('harules-rule-editor')) {
  customElements.define('harules-rule-editor', HaRulesRuleEditor);
}

export { NEW_RULE };
