/**
 * Pure helpers for the visual rule editor (no DOM, no HA objects).
 *
 * The editor keeps one rule object — exactly what is written to the YAML
 * file — and shows it either as forms (HA components) or as YAML.  These
 * helpers convert between that object and the data each form works with.
 * Every apply* function returns a NEW rule object and only touches the keys
 * its section owns, so keys the editor doesn't know survive unchanged.
 *
 * Tested with node:test (tests/js/editor_utils.test.mjs).
 */

export const HOOK_KINDS = ['activation', 'deactivation', 'win', 'lose', 'override', 'resume'];

/** Reasons selectable in `cancel_on` (mirrors config._CANCEL_REASONS). */
export const CANCEL_REASONS = {
  win: ['deactivated', 'disabled', 'outranked', 'overridden'],
  activation: ['deactivated', 'disabled'],
};

/** HArules-only keys inside HA conditions. */
export const HARULES_CONDITION_KEYS = ['activation', 'deactivation', 'days_of_month'];

const isObj = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const isEmpty = v => v === undefined || v === null || v === '' ||
  (Array.isArray(v) && v.length === 0);

/* -------------------------------------------------------------------------
 * Durations — rule files use "10s" / "5min" / "1:30:00"; HA's duration
 * selector uses {hours, minutes, seconds}.
 * ---------------------------------------------------------------------- */

const UNITS = {
  days: 86400, day: 86400, d: 86400,
  hrs: 3600, hr: 3600, h: 3600,
  min: 60, m: 60,
  sec: 1, s: 1,
};
const UNIT_RE = new RegExp(
  `^(\\d+(?:\\.\\d+)?)\\s*(${Object.keys(UNITS).sort((a, b) => b.length - a.length).join('|')})$`,
);
const HMS_RE = /^(\d+):(\d{2})(?::(\d{2}))?$/;
const DICT_UNITS = { days: 86400, hours: 3600, minutes: 60, seconds: 1, milliseconds: 0.001 };

/** Seconds for a rule-file duration (string, number = seconds, or HA mapping); null if invalid. */
export function parseDuration(value) {
  if (value === undefined || value === null || value === '') return null;
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (isObj(value)) {
    let total = 0;
    for (const [k, v] of Object.entries(value)) {
      if (!(k in DICT_UNITS) || typeof v !== 'number') return null;
      total += v * DICT_UNITS[k];
    }
    return total;
  }
  if (typeof value !== 'string') return null;
  let s = value.trim();
  let sign = 1;
  if (s.startsWith('-')) { sign = -1; s = s.slice(1).trim(); } else if (s.startsWith('+')) s = s.slice(1).trim();
  let m = HMS_RE.exec(s);
  if (m) {
    const mins = Number(m[2]); const secs = m[3] ? Number(m[3]) : 0;
    if (mins > 59 || secs > 59) return null;
    return sign * (Number(m[1]) * 3600 + mins * 60 + secs);
  }
  m = UNIT_RE.exec(s);
  if (m) return sign * Number(m[1]) * UNITS[m[2]];
  return null;
}

/** Rule-file duration → HA duration-selector value ({hours, minutes, seconds}). */
export function durationToSelector(value) {
  const secs = parseDuration(value);
  if (secs === null) return undefined;
  const abs = Math.abs(Math.round(secs));
  return { hours: Math.floor(abs / 3600), minutes: Math.floor((abs % 3600) / 60), seconds: abs % 60 };
}

/** HA duration-selector value → compact rule-file string ("90s", "5min", "2h"); undefined if empty/zero. */
export function selectorToDuration(value) {
  const secs = parseDuration(value);
  if (secs === null || secs <= 0) return undefined;
  return compactDuration(secs);
}

export function compactDuration(secs) {
  const s = Math.round(secs);
  if (s % 3600 === 0) return `${s / 3600}h`;
  if (s % 60 === 0) return `${s / 60}min`;
  return `${s}s`;
}

/* -------------------------------------------------------------------------
 * Small shared helpers
 * ---------------------------------------------------------------------- */

export function toSnakeCase(str) {
  return String(str ?? '').trim().toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
}

export function isInfinity(priority) {
  return priority === Infinity || (typeof priority === 'string' &&
    ['.inf', 'inf', '+inf', 'infinity'].includes(priority.trim().toLowerCase()));
}

/** Copy of the rule that survives JSON (Infinity → ".inf"). */
export function toWire(rule) {
  const out = structuredCloneSafe(rule);
  if (isInfinity(out.priority)) out.priority = '.inf';
  return out;
}

function structuredCloneSafe(v) {
  return JSON.parse(JSON.stringify(v, (_k, x) => (x === Infinity ? '.inf' : x)));
}

/** Copy `rule` with `key` set to `value`, or removed when the value is empty. */
function withKey(rule, key, value) {
  const out = { ...rule };
  if (isEmpty(value) || (isObj(value) && Object.keys(value).length === 0)) delete out[key];
  else out[key] = value;
  return out;
}

/* -------------------------------------------------------------------------
 * Basics: id, name, priority, enabled, cancel_overrides_on_activate
 * ---------------------------------------------------------------------- */

export function basicsFromRule(rule) {
  const fallback = isInfinity(rule.priority);
  return {
    name: rule.name ?? '',
    id: rule.id ?? '',
    fallback,
    priority: fallback ? undefined : rule.priority,
    enabled: rule.enabled !== false,
    cancel_overrides_on_activate: rule.cancel_overrides_on_activate === true,
  };
}

/** Rule keys are written in this order for new rules (matches the docs). */
const KEY_ORDER = ['id', 'name', 'priority', 'enabled', 'conditions', 'desired',
  'override', 'cancel_overrides_on_activate', ...HOOK_KINDS.map(k => `on_${k}`)];

export function orderRule(rule) {
  const out = {};
  for (const k of KEY_ORDER) if (k in rule) out[k] = rule[k];
  for (const k of Object.keys(rule)) if (!(k in out)) out[k] = rule[k];
  return out;
}

export function applyBasics(rule, data) {
  let out = { ...rule, name: data.name ?? '', id: data.id ?? '' };
  out.priority = data.fallback ? '.inf' : data.priority;
  if (data.fallback) delete out.conditions;  // fallback rules may not have conditions
  out = data.enabled === false ? { ...out, enabled: false } : withKey(out, 'enabled', undefined);
  out = data.cancel_overrides_on_activate
    ? { ...out, cancel_overrides_on_activate: true }
    : withKey(out, 'cancel_overrides_on_activate', undefined);
  return out;
}

/* -------------------------------------------------------------------------
 * Override policy
 * ---------------------------------------------------------------------- */

const OVERRIDE_DURATIONS = ['timeout', 'confirm_within', 'timeout_after_confirmed'];

export function overrideFromRule(rule) {
  const o = isObj(rule.override) ? rule.override : {};
  const data = {};
  for (const k of OVERRIDE_DURATIONS) {
    const v = durationToSelector(o[k]);
    if (v) data[k] = v;
  }
  return data;
}

export function applyOverride(rule, data) {
  const o = { ...(isObj(rule.override) ? rule.override : {}) };
  for (const k of OVERRIDE_DURATIONS) {
    const v = selectorToDuration(data[k]);
    if (v === undefined) delete o[k]; else o[k] = v;
  }
  return withKey(rule, 'override', o);
}

/* -------------------------------------------------------------------------
 * Hooks — short form (list of actions) or long form {actions, cancel_on}
 * ---------------------------------------------------------------------- */

export function hookFromRule(rule, kind) {
  const raw = rule[`on_${kind}`];
  if (raw === undefined || raw === null) return { actions: [], cancel: 'always', reasons: [] };
  let actions = raw;
  let cancelOn = true;
  if (isObj(raw) && 'actions' in raw) {
    actions = raw.actions;
    if ('cancel_on' in raw) cancelOn = raw.cancel_on;
  }
  if (isObj(actions)) actions = [actions];
  if (!Array.isArray(actions)) actions = [];
  if (Array.isArray(cancelOn)) return { actions, cancel: 'reasons', reasons: [...cancelOn] };
  return { actions, cancel: cancelOn === false ? 'never' : 'always', reasons: [] };
}

export function applyHook(rule, kind, hook) {
  const key = `on_${kind}`;
  const actions = hook.actions ?? [];
  if (actions.length === 0) return withKey(rule, key, undefined);
  let cancelOn = true;
  if (hook.cancel === 'never') cancelOn = false;
  else if (hook.cancel === 'reasons' && CANCEL_REASONS[kind]) cancelOn = [...(hook.reasons ?? [])];
  return { ...rule, [key]: cancelOn === true ? actions : { cancel_on: cancelOn, actions } };
}

/* -------------------------------------------------------------------------
 * Desired — explicit entities, or one label target
 * ---------------------------------------------------------------------- */

/** {value, tolerance} for a desired property (short or long form). */
export function splitProperty(raw) {
  if (isObj(raw) && 'value' in raw) return { value: raw.value, tolerance: raw.tolerance };
  return { value: raw, tolerance: undefined };
}

export function joinProperty(value, tolerance) {
  if (isEmpty(value)) return undefined;
  if (tolerance === undefined || tolerance === null || tolerance === '') return value;
  return { value, tolerance };
}

export function desiredFromRule(rule) {
  const d = isObj(rule.desired) ? rule.desired : {};
  if ('domain' in d) {
    const { domain, labels, ...props } = d;
    return { mode: 'label', entities: [], label: { domain, labels: [...(labels ?? [])], props: { ...props } } };
  }
  return {
    mode: 'entities',
    entities: Object.entries(d).map(([entity_id, props]) => ({ entity_id, props: isObj(props) ? { ...props } : {} })),
    label: { domain: undefined, labels: [], props: {} },
  };
}

export function applyDesired(rule, desired) {
  if (desired.mode === 'label') {
    const { domain, labels, props } = desired.label;
    return { ...rule, desired: { domain, labels: labels ?? [], ...cleanProps(props) } };
  }
  const out = {};
  for (const row of desired.entities) {
    if (!row.entity_id) continue;
    out[row.entity_id] = cleanProps(row.props);
  }
  return { ...rule, desired: out };
}

function cleanProps(props) {
  const out = {};
  for (const [k, v] of Object.entries(props ?? {})) if (!isEmpty(v)) out[k] = v;
  return out;
}

export function domainOf(entityId) {
  return typeof entityId === 'string' && entityId.includes('.') ? entityId.split('.')[0] : '';
}

/* -------------------------------------------------------------------------
 * Conditions — guard for HArules keys
 * ---------------------------------------------------------------------- */

/**
 * Every HArules-only key in a condition list, as "<type>|<entity>|<key>"
 * (one entry per occurrence).  The value is not part of it: editing a value
 * inside a condition's YAML is not a lost key.
 */
export function harulesExtras(conditions) {
  const out = [];
  const walk = (list) => {
    for (const c of Array.isArray(list) ? list : []) {
      if (!isObj(c)) continue;
      for (const key of HARULES_CONDITION_KEYS) {
        if (key in c) out.push(`${c.condition}|${JSON.stringify(c.entity_id ?? null)}|${key}`);
      }
      if (Array.isArray(c.conditions)) walk(c.conditions);
    }
  };
  walk(conditions);
  return out;
}

/**
 * HArules keys that vanished although a condition of the same type and entity
 * still exists — i.e. dropped by an editor, not deleted together with the
 * condition.  Returns the lost keys' names (e.g. ["deactivation"]).
 */
export function droppedExtras(before, after) {
  const count = list => list.reduce((m, fp) => m.set(fp, (m.get(fp) ?? 0) + 1), new Map());
  const beforeCount = count(harulesExtras(before));
  const afterCount = count(harulesExtras(after));
  const remaining = new Map();
  const walk = (list) => {
    for (const c of Array.isArray(list) ? list : []) {
      if (!isObj(c)) continue;
      const id = `${c.condition}|${JSON.stringify(c.entity_id ?? null)}`;
      remaining.set(id, (remaining.get(id) ?? 0) + 1);
      if (Array.isArray(c.conditions)) walk(c.conditions);
    }
  };
  walk(after);
  const lost = [];
  for (const [fp, n] of beforeCount) {
    const missing = n - (afterCount.get(fp) ?? 0);
    const [type, entity, key] = fp.split('|');
    if (missing > 0 && remaining.has(`${type}|${entity}`)) lost.push(key);
  }
  return lost;
}

/** Time conditions carrying `days_of_month` (HA's time form doesn't show it). */
export function daysOfMonthNotes(conditions) {
  const out = [];
  const walk = (list) => {
    for (const c of Array.isArray(list) ? list : []) {
      if (!isObj(c)) continue;
      if (c.condition === 'time' && c.days_of_month !== undefined) {
        const parts = [c.after && `after ${c.after}`, c.before && `before ${c.before}`].filter(Boolean);
        out.push({ label: parts.join(', ') || 'time condition', days: [].concat(c.days_of_month) });
      }
      if (Array.isArray(c.conditions)) walk(c.conditions);
    }
  };
  walk(conditions);
  return out;
}

/* -------------------------------------------------------------------------
 * New rules
 * ---------------------------------------------------------------------- */

export function suggestPriority(usedPriorities) {
  const used = new Set(usedPriorities.filter(p => !isInfinity(p)).map(Number));
  let p = 10;
  while (used.has(p)) p += 10;
  return p;
}

export function newRule(priority) {
  return { id: '', name: '', priority, desired: {} };
}

/** A copy of a rule as a new rule: free id ("<id>_copy", "_copy_2", …), "(copy)" name, free priority. */
export function duplicateRule(rule, priority, usedIds = []) {
  const used = new Set(usedIds);
  let id = `${rule.id}_copy`;
  for (let n = 2; used.has(id); n += 1) id = `${rule.id}_copy_${n}`;
  return { ...JSON.parse(JSON.stringify(rule)), id, name: `${rule.name ?? rule.id} (copy)`, priority };
}

const FOR_EACH_NOUNS = {
  area: 'room', area_group: 'area group', floor: 'floor', label: 'label',
  device: 'device', entity: 'entity',
};

/** The editor's note on a rule template: what HArules generates from its for_each. */
export function templateNote(forEach) {
  let what;
  if (Array.isArray(forEach)) {
    what = `item of its list (${forEach.length} ${forEach.length === 1 ? 'item' : 'items'})`;
  } else {
    const kind = typeof forEach === 'string' ? forEach : Object.keys(forEach || {})[0];
    const filter = typeof forEach === 'object' && forEach ? forEach[kind] : null;
    const noun = FOR_EACH_NOUNS[kind] || 'item';
    const filtered = filter && typeof filter === 'object' && Object.keys(filter).length > 0;
    what = filtered ? `matching ${noun}` : noun;
  }
  return `HArules generates one rule per ${what} from this template. The generated rules are ` +
    'listed under it in the Rules tab, where each can be switched off. Templates can only be edited as YAML.';
}
