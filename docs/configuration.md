# Configuration Reference

## Setup

**Prerequisites:** Home Assistant 2026.11 or later, and an admin account (the panel and its API are admin-only). HArules can be set up once per Home Assistant instance.

### Installation

Install HArules from the Marketplace (*Settings → Marketplace*, search for **HArules**), or copy `custom_components/rules/` into your `config/custom_components/` directory. Then restart Home Assistant.

### Option A — UI (recommended)

Go to **Settings → Devices & services → Add Integration** and search for **HArules**. The setup asks for one value:

| Field | Default | Description |
|---|---|---|
| Rules directory | `/config/rules` | Directory with your `*.yaml` rule files. It is created if it does not exist; an error is shown if that fails (check the path and permissions). |
 After the initial setup, click **Configure** on the integration to change `rules_dir`, `dry_run`, `assume_override_on_startup` or `more_info_status`.

### Option B — YAML (auto-imported)

Add a `rules:` block to `configuration.yaml`:

```yaml
rules:
  rules_dir: /config/rules          # directory containing *.yaml rule files
  dry_run: false                       # log intended calls instead of executing them
  assume_override_on_startup: false    # see below
  more_info_status: true               # status line in HA's entity dialog
```

On the next restart, HArules creates a config entry from the YAML block.

While the `rules:` block exists, **YAML is authoritative**. On every HA start, and whenever you call `rules.reload` (also available as *Developer tools → YAML → HArules*), HArules re-reads the block. If a value changed, it reloads the whole integration with the new settings; no restart is needed. Values set in the UI (**Configure**) for the same keys are replaced by the YAML values. To manage the settings in the UI instead, delete the block; the last imported values stay in place.

Without a YAML block, change the settings via *Settings → Devices & services → HArules → Configure*; saving reloads the integration immediately.

> **Reload open browsers and apps after setting up or updating HArules.** Home Assistant passes frontend add-ons to the browser only when the page loads, so the HArules line in entity dialogs (setting `more_info_status`) appears only after a reload. In a browser, reload the page; in the Home Assistant companion app, close the app completely and reopen it (or use *Settings → Companion app → Debugging → Reset frontend cache* where available). The same applies after every HArules update — otherwise the app keeps showing the previous version of the panel and the status line. The **Rules** sidebar entry itself appears without a reload.

### Integration options

| Option | Type | Default | Description |
|---|---|---|---|
| `rules_dir` | path | `/config/rules` | Directory scanned for `*.yaml` rule files. |
| `dry_run` | bool | `false` | Log intended service calls without executing them. Useful for testing rules before going live. |
| `assume_override_on_startup` | bool | `false` | How to handle entities whose state diverges from the winning rule when the integration starts (HA start, reloading the integration, or changing its options — not `rules.reload` or saving rules in the panel). `false` (default): enforce the rule immediately — correct when device drift or a power glitch caused the divergence. `true`: treat divergence as a user override and create a phantom — correct when users manually changed devices while HA was offline. |
| `more_info_status` | bool | `true` | Show one HArules line at the top of Home Assistant's entity dialog (admins only): the controlling rule, or the manual override with its expiry and a **Clear** button. Clicking it opens the entity's HArules page. Set to `false` to turn it off (open pages hide it at their next update). Turning it on — including the first setup of HArules — needs a reload of the browser / a full restart of the companion app (see the note above). |

---

## Rule files

HArules loads every `.yaml` file from the `rules_dir` directory (default `/config/rules`) on startup and whenever a reload is triggered (hidden files are skipped).

Like Home Assistant's `automations.yaml`, **`rules.yaml` is managed by the panel editor**: new rules are added there, and only rules in it can be edited or deleted in the panel; saving rewrites that file (comments in it are not kept). Rules in **any other file** are read-only in the editor — it shows them with a *Duplicate* button that creates an editable copy in `rules.yaml` — so hand-written files with comments stay exactly as you wrote them.

Each file must follow this structure:

```yaml
version: 2   # required; must be exactly 2

rules:
  - id: unique_rule_id
    name: Human-readable rule name
    priority: 10
    # ... (see below)
```

---

## Rule fields

### Required

| Field | Type | Description |
|---|---|---|
| `id` | string | Unique identifier for the rule. Must be unique across all loaded files. |
| `name` | string | Human-readable display name shown in the panel and hooks. |
| `priority` | float | Conflict resolution weight. Lower number = higher precedence. |
| `desired` | mapping | Entities to control and their desired state. |

### Optional

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | If false, rule is loaded but never activates. Togglable at runtime via WebSocket. |
| `conditions` | list of HA conditions | (always active) | Conditions that must be true for the rule to activate — see below. |
| `cancel_overrides_on_activate` | bool | `false` | Clear all phantoms for this rule's targets when it newly activates. |
| `on_activation` | hook | — | Runs once when the rule's conditions become true. |
| `on_deactivation` | hook | — | Runs once when the rule's conditions become false or it is disabled. |
| `on_win` | hook | — | Runs per entity when this rule becomes the winning rule for it. |
| `on_lose` | hook | — | Runs per entity when this rule stops winning it. |
| `on_override` | hook | — | Runs per entity when a manual override is detected. |
| `on_resume` | hook | — | Runs per entity when the engine resumes control after an override ends. |
| `override` | mapping | (held until the rule stops being active) | Override policy block: `timeout`, `confirm_within`, `timeout_after_confirmed`. |

---

## Priority

```yaml
priority: 10        # normal rule (positive float)
priority: -100      # safety rule (negative float)
priority: .inf      # infinity/fallback rule (always active)
```

- **Negative**: safety rules — enforce hard constraints; they beat manual overrides of normal rules (those phantoms sit at priority 0). A manual override of a safety rule itself gets a phantom placed between that safety rule and the next more important rule, so it beats only that safety rule. How long it lasts is decided by the safety rule's own `override:` policy — safety rules have no special re-enforcement behaviour.
- **Positive**: normal rules — higher value = lower precedence (10 beats 20)
- **`.inf`**: infinity rules — always active, no `conditions:` allowed, beaten by every finite rule
- **`0`**: reserved for engine-generated phantom rules; user rules may not use 0

No two user rules may share the same priority, and rule ids must be unique (infinity rules are exempt from priority uniqueness). Within one file a duplicate is a load error for that file. Across files, the *later* rule loses (by file name, then position): with a duplicate priority it is loaded but **disabled until the conflict is resolved** (the panel shows a ⚠ conflict chip naming the other rule and file, and its switch is locked); with a duplicate id it is **not loaded** (listed at the top of the Rules tab). Fix either rule and it is back on its own. The panel editor refuses to save a duplicate in the first place.

---

## `desired` — target entities

### Entity targets

```yaml
desired:
  light.living_room:
    state: "on"
    brightness: 200

  cover.kitchen_blinds:
    position: 50

  climate.thermostat:
    hvac_mode: heat
    temperature: 21.5
```

Keys are entity IDs (`domain.name`). Values are property mappings. Properties vary by domain — see the domain table below.

### Label targets

```yaml
desired:
  domain: light
  labels:
    - living_room
    - accent
  state: "on"
  brightness: 80
```

The engine resolves label targets to concrete entity IDs at startup (via the HA entity registry) and again whenever entity labels change. Use the label **IDs** (as stored in the entity registry, usually the lower-case underscore form of the name). An entity must carry **all** listed labels to match. `domain`, `labels` and at least one property are required, and a rule's `desired:` is either one label target or a mapping of explicit entities, not both.

### Rule templates (`for_each`)

A rule with `for_each:` is a **template**: you write it once, and HArules turns it into one ordinary rule per matching room, device or entity. Inside the template, `this` and placeholders like `[[area_id]]` stand for "the current room / device / entity".

```yaml
version: 2
area_groups:                 # rooms that form one space (optional)
  kitchen_dining: [kitchen, dining_room]
  living: {name: Living area, areas: [living_room, cinema]}
rules:
  - id: heating_off_window_open
    name: Heating off – window open
    priority: -50
    for_each:
      area_group: {label_id: window_heating}   # filter: area_id / floor_id / label_id (area labels)
    conditions:
      - condition: state
        entity_id: {area_id: this, domain: binary_sensor, device_class: [window, door]}
        state: "on"
        match: any
    desired:
      target: {area_id: this, domain: climate}
      hvac_mode: "off"
    override:
      timeout: 10s
```

**What this generates.** Say the areas `kitchen`, `living_room` and `office` carry the label `window_heating`. Kitchen and dining room form one group, living room and cinema another; the office is a group of its own. HArules creates three rules — exactly as if you had written them by hand:

| Generated rule | Watches (any open) | Turns off |
|---|---|---|
| `heating_off_window_open__kitchen_dining` — *Heating off – window open (kitchen_dining)* | all window / door sensors in kitchen **and** dining room | all thermostats in kitchen and dining room |
| `heating_off_window_open__living` — *… (Living area)* | sensors in living room and cinema | thermostats in living room and cinema |
| `heating_off_window_open__office` — *… (Office)* | sensors in the office | thermostats in the office |

They all have priority -50 and the same override timeout. Add the label to another room in HA, or a thermostat to a room, and the rules are rebuilt automatically. The panel lists the template as one row; expand it to see (and switch off) the generated rules.

**What a template runs over** — `for_each: <kind>` (all of them) or `for_each: {<kind>: {filter}}`:

| Kind | One rule per … | Filter keys (a list means any of them) | `this` in selectors means … |
|------|----------------|------------------------------------------|-----------------------------|
| `area` | HA area | `area_id`, `floor_id`, `label_id` (labels on the **area**) | `area_id: this` — the area |
| `area_group` | area group from `area_groups:`; areas in no group are groups of their own. A group matches when any of its areas matches | as `area` | `area_id: this` — all areas of the group |
| `floor` | HA floor | `floor_id` | `floor_id: this` — the floor; `area_id: this` — its areas |
| `label` | HA label | `label_id` | `label_id: this` — the label |
| `device` | HA device (with enabled entities) | `device_id`, `area_id`, `floor_id`, `label_id` (device labels), `integration`, `manufacturer`, `model` | `device_id: this` — the device; `area_id: this` — its area |
| `entity` | entity — the filter is an entity selector (required) | any selector key (see below) | `entity_id: this` — the entity; `device_id` / `area_id: this` — its device / area; `attribute: {name: this}` — entities whose attribute names it |
| a list | list item, like HA's `repeat: for_each` — text, or mappings with an `id` (lowercase, digits, `_`) and optional `name` | — | — (use `[[item]]` / `[[item.<key>]]`) |

`area_groups:` is a top-level key of a rule file: `id: [areas]` or `id: {name, areas}`; ≥ 2 areas, an area in one group only.

**Entity selectors** replace entity ids inside a template — as `entity_id` of any condition, and as `desired.target` (with `domain`; the other `desired` keys are the properties). Keys, as in HA's target / entity selector: `entity_id`, `device_id`, `area_id`, `floor_id`, `label_id` (labels on the entity, its device or its area), `domain`, `device_class`, `integration`, `attribute` (state attributes: `{cover: cover.x}`, a list of values means any; an attribute that holds a list matches if it contains one), `exclude_entities`. All given keys must match. Like HA's target expansion, matches by area / device / label / floor skip disabled and hidden entities and entities with an entity category (diagnostic, config); entities named with `entity_id` always count. An entity's area is its own or its device's.

**Relations between entities** go through an attribute. HA doesn't record which door belongs to which shutter; give each door sensor an attribute `cover:` naming its shutter (e.g. on a template binary sensor), and run the rule per shutter:

```yaml
  - id: shutter_up_door_open
    name: Shutter up while a door is open
    priority: -40
    for_each: {entity: {domain: cover}}            # one rule per shutter …
    conditions:
      - condition: state
        entity_id: {domain: binary_sensor, device_class: door,
                    attribute: {cover: this}}       # … watching the doors that name it
        state: "on"
        match: any
    desired:
      target: {entity_id: this, domain: cover}      # … and raising that shutter
      state: open
```

With `binary_sensor.terrace_door` (`cover: cover.terrace`), `binary_sensor.balcony_door` and `binary_sensor.balcony_door_2` (both `cover: cover.office`) this generates `shutter_up_door_open__cover_terrace` (terrace door → terrace shutter) and `shutter_up_door_open__cover_office` (either balcony door → office shutter). A shutter no door names gets no rule; a door whose attribute lists several shutters raises all of them.

**Placeholders** are replaced in every string and mapping key: `[[id]]`, `[[name]]` (every kind), `[[<kind>_id]]` / `[[<kind>_name]]` (`[[area_id]]`, `[[area_group_name]]`, `[[floor_id]]`, `[[label_name]]`, `[[device_name]]`, `[[entity_id]]`, `[[entity_name]]`), `[[area_id]]` / `[[area_name]]` (the item's first area), `[[area_ids]]` (all the item's areas, comma-separated, e.g. `kitchen,dining_room` for an area group — useful in hooks: `{{ '[[area_ids]]'.split(',') }}`) and, for lists, `[[item]]` (text items) or `[[item.<key>]]`:

```yaml
    for_each:
      - {id: terrace, name: Terrace, door: binary_sensor.terrace_door, cover: cover.terrace}
      - {id: balcony, door: binary_sensor.balcony_door, cover: cover.office}
    conditions:
      - {condition: state, entity_id: "[[item.door]]", state: "on"}
    desired:
      "[[item.cover]]": {state: open}
```

This generates `…__terrace` (name `… (Terrace)`) and `…__balcony` (name `… (balcony)`: without `name`, the id is shown). An unknown placeholder is a load error, also inside hooks. (`{{ }}` stays HA template syntax for hooks and template conditions.)

Generated rules get the id `<id>__<item id>` (entities: the entity id as slug, e.g. `…__cover_office`; devices: the device id) and the name `<name> (<item name>)`, share the template's priority, and are rebuilt when areas, floors, labels, devices or entities change in HA — and, for templates that use `attribute`, when one of those attributes changes (also once after HA has started, when all entities have their states). **A selector that matches nothing** makes its condition never true, and that follows the logic: in the main condition list (or an `and`) the item gets no rule — a room without window sensors gets no window rule; inside an `or` only that branch is dropped — "window **or** door open" still works in a room without a door; inside a `not` it counts as "none of them" — "no motion" in a room without motion sensors always holds. An item whose `desired.target` matches nothing gets no rule. Two items targeting the same entity is an error. A label target (`domain` + `labels`, all labels on the entity itself) works in a template too and is resolved per item — useful with placeholders, e.g. `labels: [blind, "[[item.label]]"]`; to combine labels with the item's room use a selector, `target: {label_id: …, area_id: this, domain: …}` (where `label_id` means *any* of the labels, as in HA). The panel shows the template; its generated rules are listed on request. Switching the template on or off applies to all its rules, also ones created later; switching a single generated rule overrides that for its item. Templates are edited as YAML. More examples: [how-to §4.5](how-to.md#45-one-rule-for-every-room-device-or-entity-for_each) and [examples](examples.md#rule-templates-for_each).

### Property with tolerance

```yaml
desired:
  input_number.setpoint:
    value:
      value: 21.5
      tolerance: 0.5   # no service call if actual is within ±0.5
```

The long form `{value: X, tolerance: Y}` is also accepted on any numeric property.

---

## Domain property reference

Only the properties listed here can be set: any other key, or a value that doesn't fit the property (e.g. `state: onn`, text for a number, a tolerance on a non-numeric property), is a load error. An unquoted `on` / `off` (a YAML boolean) is accepted for on/off states. Every numeric property supports the `tolerance` long form.

### `light`
| Property | Type | Notes |
|---|---|---|
| `state` | `"on"` \| `"off"` | `"off"` wins over everything else (other properties are ignored while off) |
| `brightness` | 0–255 | sent with `light.turn_on`; setting it alone also turns the light on |
| `color_temp_kelvin` | int (kelvin, e.g. `2700`) | sent with `light.turn_on`; compared with the light's `color_temp_kelvin` attribute. |

### `switch` / `input_boolean`
| Property | Type |
|---|---|
| `state` | `"on"` \| `"off"` |

### `cover`
| Property | Type | Notes |
|---|---|---|
| `state` | `"open"` \| `"closed"` \| `"stopped"` | `cover.open_cover` / `close_cover` / `stop_cover` |
| `position` | 0–100 | percentage open; `cover.set_cover_position` |
| `tilt_position` | 0–100 | `cover.set_cover_tilt_position` |

### `climate`
| Property | Type | Notes |
|---|---|---|
| `hvac_mode` | string | e.g. `"heat"`, `"cool"`, `"heat_cool"`, `"auto"`, `"dry"`, `"fan_only"`, `"off"`; `climate.set_hvac_mode` |
| `temperature` | float | `climate.set_temperature` |

### `fan`
| Property | Type |
|---|---|
| `state` | `"on"` \| `"off"` |
| `percentage` | 0–100 |

### `lock`
| Property | Type |
|---|---|
| `state` | `"locked"` \| `"unlocked"` |

### `valve`
| Property | Type |
|---|---|
| `state` | `"open"` \| `"closed"` |
| `position` | 0–100 |

### `humidifier`
| Property | Type |
|---|---|
| `state` | `"on"` \| `"off"` |
| `humidity` | int (%) |

### `media_player`
| Property | Type | Notes |
|---|---|---|
| `state` | `"on"` \| `"idle"` \| `"standby"` \| `"off"` \| `"playing"` \| `"paused"` | `on`/`idle`/`standby` → `turn_on`, `off` → `turn_off`, `playing` → `media_play`, `paused` → `media_pause` |
| `volume_level` | 0.0–1.0 | `media_player.volume_set` |

### `alarm_control_panel`
| Property | Type | Notes |
|---|---|---|
| `state` | `"disarmed"` \| `"armed_home"` \| `"armed_away"` \| `"armed_night"` \| `"armed_vacation"` \| `"armed_custom_bypass"` | |
| `code` | string | optional arm/disarm code |

### `input_select` / `select`
| Property | Type |
|---|---|
| `option` | string |

### `input_number` / `number`
| Property | Type | Notes |
|---|---|---|
| `value` | float | supports `tolerance` long-form |

---

## `conditions` — when a rule is active

`conditions:` uses **Home Assistant's condition syntax** — the same as `conditions:` in an automation — so conditions can be copied between automations and rules, and the visual editor can use HA's own condition editor. A rule without `conditions:` is always active.

```yaml
conditions:
  - condition: state
    entity_id: binary_sensor.night_mode
    state: "on"
  - condition: numeric_state
    entity_id: sensor.outdoor_temperature
    below: 5
```

The list is an implicit AND: every condition must be true.

### Condition types

HArules evaluates these itself — they support HArules timing and hysteresis:

| `condition:` | Fields | Notes |
|---|---|---|
| `state` | `entity_id`, `state`, `attribute`, `match`, `for` | `state` may be a list (any value matches). `entity_id` may list several entities: all must match, or one with `match: any`. With `attribute`, the attribute's value is compared instead of the state. Quote `"on"` / `"off"`. |
| `numeric_state` | `entity_id`, `attribute`, `above`, `below` | At least one of `above` / `below`, both exclusive. A threshold may be an entity id (`below: input_number.setpoint`); its numeric state is used. |
| `time` | `after`, `before`, `weekday`, `days_of_month` | `after` inclusive, `before` exclusive; if `after` is later than `before` the window crosses midnight. `weekday`: `mon` … `sun`, one or a list. `days_of_month` (HArules extra): 1–31, negative counts from the end (`-1` = last day). Unquoted times like `22:00` or `7:05` are fine (HArules reads rule files without YAML 1.1's base-60 numbers). |
| `and` / `or` / `not` | `conditions` | Nest freely. `not` is true when **none** of its conditions is true. The HA shorthand `- or: [...]` / `- and: [...]` / `- not: [...]` also works. |

Every condition also accepts HA's `alias`, `note` and `enabled`. A condition with `enabled: false` is ignored (but still checked when the file loads).

**Every other HA condition is evaluated by Home Assistant itself**, with the same code automations use: `sun`, `zone`, `template` (also the shorthand `- "{{ … }}"`), `device`, conditions provided by integrations (e.g. `light.is_on`), `numeric_state` with `value_template`, and `time` with `after` / `before` taken from an entity (`input_datetime`, timestamp sensor). Home Assistant checks them when the rules load and when you save in the editor; a condition it rejects counts as *unknown*, so its rule stays inactive (and the log says why).

- They're re-checked when an entity they name changes, when Home Assistant reports a possible change (templates: any entity the template reads), and once a minute for time-dependent ones such as `sun`. A re-check only starts an evaluation when a result actually changed.
- Entities they name (`entity_id`, `zone`, `target`, entity-valued thresholds / times) are read-only for the rule, like any condition entity. Entities read only inside a template are not checked.
- `activation` / `deactivation` / `days_of_month` can't be used on them — HArules timing needs one entity value to follow over time. Put the timing on a `state` / `numeric_state` condition instead.
- `condition: trigger` is rejected: it tests what triggered an automation, and a rule has no trigger.

```yaml
conditions:
  - condition: sun
    after: sunset
    after_offset: "00:30:00"
  - condition: template
    value_template: "{{ states('sensor.outdoor_lux') | float(0) < 500 }}"
```

```yaml
conditions:
  - condition: or
    conditions:
      - condition: state
        entity_id: input_boolean.party_mode
        state: "on"
      - condition: state
        entity_id: [binary_sensor.guest_room, binary_sensor.guest_bath]
        state: "on"
        match: any
  - condition: not
    conditions:
      - condition: state
        entity_id: binary_sensor.window_open
        state: "on"
```

If an entity is `unavailable` / `unknown`, or a value is not numeric, the condition is *unknown*, and a rule whose overall result is unknown is inactive (see the [how-to guide, section 5.6](how-to.md#56-unknown-and-unavailable-entities)). A `state` condition that asks for `unavailable` / `unknown` itself is evaluated normally.

### Timing and hysteresis: `for`, `activation` and `deactivation`

These go inside a `state` or `numeric_state` condition. `activation` and `deactivation` are HArules extras that Home Assistant's condition editor doesn't know: it shows such conditions in YAML mode, without losing anything.

```yaml
- condition: numeric_state
  entity_id: sensor.co2_ppm
  above: 800
  deactivation:
    below: 600
    offset: "5min"
```

Once activated, a condition with a `deactivation:` block stays true until its exit criterion is met: the `below` / `above` threshold if given, otherwise the normal condition becoming false. This prevents rapid on/off cycling near a threshold. With several entities in `entity_id`, each entity has its own timers.

`for:` (state conditions, as in HA) means the condition must have been true continuously that long; it is the same as `activation: {offset: …}` with a positive offset. Use one or the other.

`activation` fields (at least `offset` is required):

| Field | Type | Description |
|---|---|---|
| `offset` | duration | Positive (`"2min"`): the condition must be true continuously this long before it counts. Negative (`"-30min"`): the condition becomes true up to this long **before** a predicted event (look-ahead). It stays true after the event until the entity follows (at most 10 min) — HA's sun moves `next_rising` to the next day a minute or so before it reports `above_horizon`. |
| `anticipation_event` | string | Attribute holding the next event's date/time. Only valid with a negative `offset`; auto-detected for `sun.sun` (`above_horizon` / `below_horizon`) and `calendar.*` with `state: "on"`. |

`deactivation` fields (at least one of `below`, `above`, `offset`, `unavailable_after` is required):

| Field | Type | Description |
|---|---|---|
| `below` | float | Exit only when the value drops below this |
| `above` | float | Exit only when the value rises above this |
| `offset` | duration | Positive: the exit criterion must hold this long before the condition turns false (timer resets if it stops holding). Negative: turn false this long **before** a predicted end (needs `anticipation_event`, auto-detected for `sun.sun` and calendars); it stays false after the event until the entity follows (at most 10 min). |
| `unavailable_after` | duration | Turn false if the entity stays unavailable this long (an active condition with an `activation:`/`deactivation:` block otherwise stays active while its entity is unavailable) |
| `anticipation_event` | string | Attribute holding the predicted end time. Only valid with a negative `offset`. |

See the [how-to guide, section 6](how-to.md#6-timing-and-hysteresis-activation-and-deactivation) for worked examples.

### Constraint: condition entities are read-only

An entity used in `conditions:` (including an entity used as a `numeric_state` threshold) may not appear in `desired:` of the same rule. The engine is not a constraint solver — it enforces desired state; it does not modify condition entities.

---

## `override` — override policy

```yaml
override:
  timeout: "10s"                  # hold a manual change this long, then enforce again
  confirm_within: "1min"          # optional: repeat the change this soon after it was put back → confirmed
  timeout_after_confirmed: "30min"  # optional: how long a confirmed override is held
```

A manual override is a change to a target entity that HArules did not cause and that differs from what the winning rule wants. HArules records it as a phantom rule that holds the device at the manual setting; the `override:` block decides how long it is held. An override always ends when you set the device back to the rule's desired state, clear it in the panel, its timeout runs out, a rule with `cancel_overrides_on_activate: true` activates for the entity, or no active rule targets the entity any more. See the [how-to guide, section 8](how-to.md#8-manual-overrides-override).

| Field | Requires | Notes |
|---|---|---|
| `timeout` | — | How long a manual change is held, counted from the moment the override starts, before the rule is enforced again. Omitted → held until the rule stops being active. `"0s"` → put back on the next cycle. |
| `confirm_within` | `timeout` | Optional. If the manual change is repeated within this time **after** HArules put the device back, the new override is *confirmed*. |
| `timeout_after_confirmed` | `confirm_within` | Optional. How long a confirmed override is held. Omitted → held until the rule stops being active. |

Omitting `override:` (or giving no `timeout`) holds a manual change until the rule stops being active. Changing the device to yet another value during an override restarts its timer.

### Confirmation (`confirm_within`)

Without `confirm_within`, every manual change is held for `timeout` and then put back. With it, HArules gives you a second chance to say "I really mean it":

1. A manual change creates a normal override, held for `timeout`.
2. When `timeout` runs out, HArules puts the device back and a **confirmation window** of `confirm_within` opens for that entity.
3. A manual change inside the window creates a **confirmed** override, held for `timeout_after_confirmed`.
4. After a confirmed override ends, the next manual change starts fresh with the short `timeout` again.

There is only one confirmation step. Changing the device again during a confirmed override restarts its timer and keeps it confirmed. The panel shows "Confirmed: yes" on the entity detail page, and the `on_override` / `on_resume` hooks get the variables `confirmed` and `confirm_until` (see [Variables](#variables)).

A typical use is a thermostat that a safety rule keeps off while a window is open: touching it to read the temperature turns it on for 10 s, touching it again within a minute after it switched off keeps the heating on for 30 min. The full walkthrough with a timeline is in the [how-to guide, section 8.5](how-to.md#85-confirming-an-override-confirm_within).

### Load-time checks

- `confirm_within` without `timeout`, or `timeout_after_confirmed` without `confirm_within`, is a load error — without a timeout nothing is ever put back, so there is nothing to confirm.
- Override durations are validated when the file loads; a value such as `"fortnight"` or a negative duration is a load error.
- `override:` takes only `timeout`, `confirm_within` and `timeout_after_confirmed`; any other key is a load error.

---

## Lifecycle hooks

A hook is a **Home Assistant action sequence** — exactly what you write under an
automation's `actions:` (`action:`/`target:`/`data:`, `delay`, `wait_for_trigger`,
`wait_template`, `choose`, `if`, `condition`, `variables`, `repeat`, `parallel`, `stop`,
scripts, notifications…). The legacy `service:` + `data:` form keeps working. Hooks are
validated with HA's own action schema when rules load and when you click **Save** in the
panel editor, and they run through HA's script engine. See the [how-to guide](how-to.md)
for worked examples.

### When each hook runs

| Hook | Level | Runs when | Stopped automatically by |
|---|---|---|---|
| `on_activation` | rule | the rule's conditions become true | `on_deactivation` event |
| `on_deactivation` | rule | the conditions become false, or the rule is disabled | `on_activation` event |
| `on_win` | entity | this rule becomes the **winning** rule for a target entity | `on_lose` event (same entity) |
| `on_lose` | entity | this rule stops winning that entity | `on_win` event (same entity) |
| `on_override` | entity | a manual change is detected (override created or changed) | `on_resume` event |
| `on_resume` | entity | the override ended and the rule controls the entity again | `on_override` event |

"Stopped automatically" means: if the hook is still running (e.g. inside a `delay`) when
the opposite event happens for the same rule (and the same entity, for entity-level hooks),
the run is stopped. Firing the same hook again while it runs restarts it.

`on_activation` vs `on_win`: a rule can be active without winning an entity — a
higher-priority rule may win it, or you may have overridden it manually. Use `on_win` for
anything about a specific device ("the heating in this room has been off for 20 minutes"),
`on_activation` for the situation itself ("vacation mode started").

### Short and long form

```yaml
on_win:                            # short form: list of actions
  - delay: "00:20:00"
  - action: notify.signal
    data:
      message: "{{ state_attr(entity_id, 'friendly_name') }}: window still open"

on_win:                            # long form
  cancel_on: [deactivated, disabled]
  actions:
    - delay: "00:20:00"
    - action: notify.signal
      data:
        message: "Window still open"
```

`cancel_on` controls the automatic stop:

| Value | Meaning |
|---|---|
| `true` (default) | stop on the opposite event |
| `false` | never stop automatically |
| list of reasons | only for `on_win` and `on_activation`: stop only for these reasons |

Reasons — `on_lose`: `deactivated` (conditions no longer true), `disabled` (rule switched
off), `outranked` (a higher-priority rule now wins), `overridden` (manual change).
`on_deactivation`: `deactivated`, `disabled`.

### Variables

Templates are real HA templates (`states()`, `state_attr()`, `now()`, …) and can use:

| Variable | Content | Hooks |
|---|---|---|
| `rule.id`, `rule.name`, `rule.priority` | the rule | all |
| `hook` | `activation`, `deactivation`, `win`, `lose`, `override`, `resume` | all |
| `entity_id` | the affected entity (`""` for rule-level hooks) | entity-level |
| `targets` | list of the rule's target entity ids | all |
| `desired` | this rule's desired properties for `entity_id` | entity-level |
| `winner`, `previous_winner` | rule ids (phantoms: `__phantom__<entity_id>`) | `on_win`, `on_lose` |
| `reason` | see above; for `on_resume`: `resumed` (override ended), `cleared` (cleared in the panel or with `rules.cancel_override`) | `on_lose`, `on_deactivation`, `on_resume` |
| `override_properties` | what the user set the device to | `on_override` |
| `confirmed` | `true` if this override was a confirmation (made inside a `confirm_within` window) | `on_override` |
| `confirm_until` | ISO timestamp when a confirmation window just opened, else `null` | `on_resume` |

### Behaviour

- Hooks run in the background; a hook can never delay or block rule enforcement.
- Device changes made by a hook are recognised as HArules' own (never as a manual override),
  even after a long `delay`.
- `dry_run: true`: hooks are not executed, only logged.
- An invalid hook is reported (log + editor) and skipped; the rule itself is still enforced.
- Restarting HA or saving rules does **not** re-fire hooks for rules whose state did not
  change. A pending `delay` is lost on HA restart, as with HA automations. Saving rules
  keeps running hooks running; hooks of deleted rules are stopped.
- Every run (started / finished / failed / cancelled) appears in the entity's event log
  in the panel.

---

## Diagnostic sensors

All HArules sensors belong to one service device, **HArules**, and are diagnostic entities
(they don't appear in auto-generated dashboards).

`sensor.harules_engine` (**HArules Engine**) is `starting` until the first evaluation cycle,
then `running`; attributes `rule_count`, `active_rule_count`, `phantom_count`, `dry_run`.

For each target entity HArules creates `sensor.harules_<entity_id with . replaced by _>`
(e.g. `sensor.harules_climate_bedroom`, named **HArules climate.bedroom**); sensors are
added/removed automatically on reload.
State: `ok`, `diverged`, `overridden`, `no_rule` or `unavailable`.

| Attribute | Content |
|---|---|
| `tracked_entity` | the entity |
| `winner_rule`, `winner_priority` | currently winning rule (phantoms: `__phantom__<entity_id>`, priority 0) |
| `is_phantom_winner` | a manual override is winning |
| `also_active` | other active rules that lost on priority |
| `phantom_overrides` | active rules suppressed by the override |
| `override_status` | `none`, `overridden` |
| `override_expires_at` | ISO timestamp, `null` if none/permanent |
| `desired`, `actual` | desired vs. current property values |

These make plain HA automations possible, e.g. trigger on `attribute: winner_rule`
`to: window_bedroom` `for: "00:20:00"`.

---

## Actions

| Action | Description |
|---|---|
| `rules.reload` | Re-reads all rule files and the `rules:` block of `configuration.yaml` (also *Developer tools → YAML → HArules*). The rules of every file that loads are applied. If a rule file could not be loaded, or the rules directory is missing, the action fails with a message naming the files; the same problems are raised in **Repairs**. |
| `rules.cancel_override` | Clears the manual overrides of the targeted entities (any target: entities, areas, devices, labels) and enforces the winning rule right away — the same as **Clear override** in the panel. Entities without an override are ignored. `on_resume` hooks run with `reason: cleared`. Returns once the commands have been sent; optional response `{"removed": [entity ids that had an override]}`. A change made just before the call is not taken as a new override. |

HArules provides no triggers or conditions of its own. Automations can use the diagnostic
sensors above (state and attributes) and the `harules_state_changed` event, fired after every
evaluation cycle.

---

## Repairs and diagnostics

**Repairs** (*Settings → System → Repairs*) — after each load of the rules HArules raises one
repair per kind of problem and removes it once the problem is gone:

| Repair | Severity | Raised when |
|---|---|---|
| The rules directory does not exist | error | `rules_dir` is missing — no rules run |
| Rule files could not be loaded | error | a file has an error; none of its rules run |
| Parts of rules are invalid | error | Home Assistant rejected a hook or a condition it evaluates; a template expansion failed; a label target would write a condition entity |
| Rules conflict across files | warning | two files use the same priority (the later rule is disabled) or id (the later rule is not loaded) |
| Rules have warnings | warning | the rules load, but a setting may not do what you expect |

**Diagnostics download** — *Settings → Devices & services → HArules → ⋮ → Download
diagnostics*: effective settings, every rule file as written, the loaded rules (priority,
enabled, active, file), the winning rule per entity, active overrides and load problems.
`code` values are redacted.

---

## How HArules stays up to date

HArules does not poll devices. It evaluates the rules:

- when a watched entity changes (every condition and target entity) — at once;
- when a condition Home Assistant evaluates changes (`sun`, `zone`, `template`, …) — via
  Home Assistant's own change tracking, or a check every minute where HA has none;
- at time-condition boundaries, at the end of `activation` / `deactivation` holds and
  look-ahead windows, and when an override expires;
- every 5 minutes (heartbeat) — a full evaluation that also corrects silent drift;
- after `rules.reload`, a save in the panel, and changes to areas, devices, floors, labels or
  template attributes (rule templates and label targets are expanded again).

Commands go out only when a device differs from the winning rule. An identical command is not
sent again within 60 seconds while the device reports no change (slow covers).

---

## Known limitations

- **Only 15 domains can be controlled** (see the domain property reference). Every other
  entity can be used in conditions only.
- **Changes by other automations count as manual overrides.** HArules can't tell a person from
  another automation or integration: any change it didn't cause and that differs from the
  winner becomes an override. Let HArules own the devices it controls, or move that logic into
  a rule (or a hook).
- **Holds and timers restart after a restart or reload.** `activation` / `deactivation` holds
  and `for:` durations are kept in memory. Overrides, disabled flags and the event log survive.
- **Desired state, not events.** Rules describe how devices should be, continuously. One-off
  actions (a notification, a scene at a moment) belong in hooks or ordinary automations.
- **Devices that don't report their state** (assumed state) can't be checked; HArules only
  sends the command again after a change elsewhere or at the next heartbeat.
- **Rule templates** (`for_each`) open in the panel's YAML editor only.
- **The status line in entity dialogs** (`more_info_status`) hooks into Home Assistant's
  frontend; a Home Assistant update can break it until HArules is updated.
- One HArules instance per Home Assistant; the user interface is in English.

---

## Removing HArules

1. *Settings → Devices & services → HArules → ⋮ → Delete*. The engine stops, its sensors,
   device and repairs are removed. Devices keep their last state; nothing is reset.
2. If you used YAML setup, delete the `rules:` block from `configuration.yaml` — otherwise it
   creates the integration again at the next restart.
3. Uninstall it (*Settings → Marketplace → HArules → ⋮ → Remove*, or delete
   `config/custom_components/rules/`) and restart Home Assistant.
4. Optional: delete your rules directory (default `/config/rules`) and the stored state in
   `config/.storage/harules.*` (overrides, disabled rules, event log).

---

## Duration format

Duration fields (`timeout`, `confirm_within`, `timeout_after_confirmed`, `for`, `offset`, `unavailable_after`) accept either format, or HA's mapping form (`{hours: 1, minutes: 30}`, as written by HA's duration picker), and are all checked when the file loads: an invalid value (`"fortnight"`) or a negative one (except `offset`, which may carry a leading `-` for look-ahead) is a load error. A bare number is taken as seconds. Unquoted `1:30` or `1:30:00` mean what they look like (1 h 30 min) — HArules reads rule files without YAML 1.1's base-60 numbers.

**Unit-based:**

| String | Duration |
|---|---|
| `"30s"` / `"30sec"` | 30 seconds |
| `"2min"` / `"2m"` | 2 minutes |
| `"1.5h"` / `"1hr"` | 1.5 hours |
| `"1d"` / `"1day"` | 24 hours |

**HA-native `HH:MM` / `HH:MM:SS`:**

| String | Duration |
|---|---|
| `"0:05"` | 5 minutes |
| `"0:02:00"` | 2 minutes |
| `"1:30:00"` | 1.5 hours |

Fractional values are only supported in the unit-based format.

---

## Complete example

```yaml
version: 2

rules:
  # Safety rule: CO2 ventilation — a manual change is put back after 2 min;
  # repeating it within 3 min after that keeps the fan as set for 1 h
  - id: co2_ventilation
    name: CO₂ ventilation
    priority: -50
    conditions:
      - condition: numeric_state
        entity_id: sensor.co2_ppm
        above: 1000
        deactivation:
          below: 700
          offset: "10min"
    desired:
      fan.ventilation:
        state: "on"
        percentage: 100
    override:
      timeout: "2min"
      confirm_within: "3min"
      timeout_after_confirmed: "1h"
    on_activation:
      - action: notify.mobile_app
        data:
          message: "CO₂ is high — ventilation running"

  # Normal rule: night mode dims accent lights
  - id: night_accent
    name: Night mode accent lighting
    priority: 20
    conditions:
      - condition: state
        entity_id: binary_sensor.night_mode
        state: "on"
      - condition: state
        entity_id: binary_sensor.someone_home
        state: "on"
    desired:
      domain: light
      labels:
        - accent
      state: "on"
      brightness: 13
    override:
      timeout: "45min"
    cancel_overrides_on_activate: true

  # Infinity rule: default lights off when nothing else applies
  - id: lights_off_default
    name: Default lights off
    priority: .inf
    desired:
      domain: light
      labels:
        - managed
      state: "off"
```
