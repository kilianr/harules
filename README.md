# HArules

A declarative, priority-based automation rule engine for [Home Assistant](https://www.home-assistant.io/). Instead of writing automations that react to individual events, you describe the desired state of your devices and let HArules continuously enforce it — resolving conflicts, respecting manual overrides, and recovering from silent device drift.

## How it works

You write rule files in YAML. Each rule says:

- **conditions** — when the rule applies, written in Home Assistant's own condition syntax (`state`, `numeric_state`, `time`, `and` / `or` / `not`), plus HArules timing and hysteresis
- **desired** — the state you want one or more entities to have
- **priority** — a float that determines who wins when two active rules target the same entity (lower number = higher precedence)

Every time any tracked entity changes, HArules evaluates all rules, picks the highest-priority winner for each entity, and issues the minimum set of HA service calls needed to bring reality in line with the desired state. If a user manually overrides a device, HArules creates a temporary phantom rule — and optionally fights back according to the rule's override policy.

## What you can do with it

- **Shading:** close the shutters of every sunny room in the afternoon, open them again at dusk — and keep a shutter where it is for an hour when someone moves it by hand.
- **Heating:** set every room's thermostat from one rule template, drop to frost protection while a window is open (a safety rule beats all others), and fall back to a default when nothing applies.
- **Lighting:** a night light that stays dim until morning, unless someone turns it up.
- **Holidays and presence:** higher-priority rules for "away" that win over everyday rules and step back by themselves.

The [how-to guide](docs/how-to.md#13-recipes) has complete recipes.

## Installation

**Prerequisites:** Home Assistant 2026.11 or later; an admin account for the panel.

1. Install HArules from the Marketplace (*Settings → Marketplace*), or copy `custom_components/rules/` into your HA `config/custom_components/` directory.
2. Restart Home Assistant.

To remove it, see [Removing HArules](docs/configuration.md#removing-harules).

**Option A — UI setup (recommended)**

Go to Settings → Integrations → Add Integration and search for **HArules**. Enter the path to your rule directory (it will be created automatically). Change options later via the integration's Options button.

> **Reload open browsers and apps after setting up or updating HArules.** Home Assistant passes frontend add-ons to the browser only when the page loads, so the HArules line in entity dialogs (setting `more_info_status`) appears only after a reload. In a browser, reload the page; in the Home Assistant companion app, close the app completely and reopen it (or use *Settings → Companion app → Debugging → Reset frontend cache* where available). The same applies after every HArules update — otherwise the app keeps showing the previous version of the panel and the status line. The **Rules** sidebar entry itself appears without a reload.

**Option B — YAML (auto-imported)**

Add to `configuration.yaml`:

```yaml
rules:
  rules_dir: /config/rules
  dry_run: false   # set true to evaluate without issuing any service calls
```

On the next restart HArules creates a config entry from the YAML block. While the block exists it is authoritative: changes apply on HA start or via `rules.reload` (*Developer tools → YAML → HArules*) without a restart. Remove the block to manage the settings in the UI (*Configure*) instead.

The sidebar shows a **Rules** panel with two tabs and a rule editor:
- **Entities** — live status of every managed entity with friendly names, state-aware icons (lit lightbulb when on, etc.), last-changed time, active override with expiry countdown, and a Clear button
- **Rules** — all configured rules with priority, active/inactive status, time-since-last-transition, enable/disable toggle (persists across restarts), three-dot menu to edit or delete; active phantom overrides shown below
- **Rule editor** (**+ Add rule**, or **Edit** on a rule) — built from Home Assistant's own automation-editor components: HA's condition editor, HA's action editor for hooks, HA's entity / label / duration pickers, and the controls HA uses for each service field. The code icon in the header switches to YAML. Every change is checked live with exactly the checks a save runs

## Rule file format

Rules live in YAML files inside your `rules_dir` (default `/config/rules`). Like Home Assistant's `automations.yaml`, **`rules.yaml` belongs to the panel editor**: new rules go there and only its rules can be edited in the panel; rules in other files are read-only there (with *Duplicate*), so hand-written files keep their comments. Each file has the structure:

```yaml
version: 2

rules:
  - id: night_lights
    name: Night mode — dim living room
    priority: 10
    conditions:
      - condition: state
        entity_id: binary_sensor.night_mode
        state: "on"
    desired:
      light.living_room:
        brightness: 50
        state: "on"
```

Multiple rule files are loaded from the directory; files are merged at startup and on reload. See the [how-to guide](docs/how-to.md) for worked examples and [docs/configuration.md](docs/configuration.md) for the full schema.

## Rule templates: one rule for every room, device or entity

Write a repeated rule once with `for_each:`, and HArules creates one ordinary rule per room (or area group, floor, label, device, entity, list item) and keeps them up to date as you change things in Home Assistant. Inside the template, `this` means "the current item":

```yaml
  - id: heating_off_window_open
    name: Heating off – window open
    priority: -50
    for_each: area                      # one rule per room …
    conditions:
      - condition: state
        entity_id: {area_id: this, domain: binary_sensor, device_class: [window, door]}
        state: "on"
        match: any                      # … any of its windows / doors open
    desired:
      target: {area_id: this, domain: climate}   # … its own thermostats off
      hvac_mode: "off"
```

This becomes `heating_off_window_open__kitchen`, `heating_off_window_open__office`, … — one rule per room that has both window sensors and thermostats. Relations HA doesn't know (which door belongs to which shutter) go through an entity attribute: `for_each: {entity: {domain: cover}}` with `entity_id: {device_class: door, attribute: {cover: this}}`. See [how-to §4.5](docs/how-to.md#45-one-rule-for-every-room-device-or-entity-for_each).

## Priority system

| Value | Tier | Notes |
|---|---|---|
| Negative float | Safety rules | Beat everything except engine-generated safety phantoms |
| `0` | Reserved | Engine-generated phantom rules only; user rules may not use 0 |
| Positive float | Normal rules | Most rules live here; lower number wins |
| `.inf` | Infinity rules (always-active) | No `conditions:` allowed; beaten by every finite rule |

No two user-defined rules may share the same priority. Inserting a rule between existing priorities never requires renumbering — just use a float like `15.5` to sit between `10` and `20`.

**Infinity rules** are always active — useful for fallback defaults ("lights off when nothing else applies"). When two infinity rules both target the same entity, both are deactivated for that entity (hold behavior) and a warning is emitted.

**Safety rules** (negative priority) enforce hard constraints. They beat manual overrides of normal rules (those phantoms sit at priority 0). If someone overrides a safety rule itself, the phantom is placed at a midpoint priority between that safety rule and the next more important rule, so it beats only that safety rule. How long such an override lasts is decided by the safety rule's own `override:` policy, like for any other rule.

## Override policies

When a user manually changes a device the engine controls, the engine detects the deviation (via `process_overrides`) and responds according to the rule's `override:` block:

```yaml
override:
  timeout: "10s"                    # hold a manual change for 10 s, then enforce the rule again
  confirm_within: "1min"            # optional: repeat the change within 1 min after it was put back …
  timeout_after_confirmed: "30min"  # … and the confirmed override is held for 30 min
```

| Key | Behavior |
|---|---|
| (no `timeout`, default) | Manual change is held until the rule stops being active |
| `timeout` | Manual change is held for `timeout`, then the rule re-enforces (`"0s"` = put back immediately) |
| `confirm_within` | Requires `timeout`. If the change is repeated within this time after HArules put the device back, the new override is *confirmed* |
| `timeout_after_confirmed` | Requires `confirm_within`. How long a confirmed override is held (omitted: until the rule stops being active) |

Typical use: a safety rule keeps a thermostat off while the window is open, but touching the thermostat to read it gives you 10 s, and switching it on again within a minute keeps it on for 30 min — see [how-to section 8.5](docs/how-to.md#85-confirming-an-override-confirm_within).

An override also ends when the device is set back to the rule's desired state, when it is cleared in the panel, or when no active rule targets the entity any more.

## Lifecycle hooks

Hooks are full Home Assistant action sequences (the same syntax as an automation's `actions:`, including `delay`, `choose`, scripts and notifications):

```yaml
on_activation:
  - action: notify.mobile_app
    data:
      message: "{{ rule.name }} activated"

on_override:
  - action: notify.mobile_app
    data:
      message: "{{ entity_id }} was manually overridden"
```

Available hooks: `on_activation`, `on_deactivation`, `on_win`, `on_lose`, `on_override` and `on_resume`. Hooks run in the background and never block enforcement; a running hook is stopped automatically when the opposite event happens. See [Lifecycle hooks](docs/configuration.md#lifecycle-hooks) in the configuration reference and [section 10 of the how-to guide](docs/how-to.md#10-lifecycle-hooks).

## Supported device types

HArules has adapters for 15 domains:

| Domain | Controls |
|---|---|
| `light` | on/off, brightness (0–255), color temperature (`color_temp_kelvin`) |
| `switch` | on/off |
| `cover` | open/closed/stopped, position, tilt position |
| `climate` | HVAC mode, target temperature |
| `fan` | on/off, percentage |
| `lock` | lock/unlock |
| `valve` | open/closed, position |
| `humidifier` | on/off, humidity target |
| `media_player` | on/off, playing/paused, volume |
| `alarm_control_panel` | arm/disarm modes (+ optional code) |
| `input_boolean` | on/off |
| `input_select` | option selection |
| `input_number` | numeric value (with tolerance) |
| `number` | numeric value (with tolerance) |
| `select` | option selection |

Only the properties listed in the [domain property reference](docs/configuration.md#domain-property-reference) can be set; any other key, or a value that doesn't fit (e.g. `state: onn`), is a load error.

Read-only domains (sensors, binary sensors, weather, person, etc.) may appear in `conditions:` but never in `desired:`.

## Diagnostics

Problems in rule files (files that don't load, invalid hooks, conflicts across files) are raised in **Settings → System → Repairs** and cleared once fixed. The integration's **Download diagnostics** saves the settings, rule files, rules, winners and overrides (codes redacted) for bug reports.

A `sensor.harules_engine` entity reports `starting` until the first evaluation cycle, then `running`; its attributes are `rule_count`, `active_rule_count`, `phantom_count` and `dry_run`. Per-entity diagnostic sensors (`sensor.harules_<entity>`, state `ok` / `diverged` / `overridden` / `no_rule` / `unavailable`) report which rule is winning, override status, and expiry — see [Diagnostic sensors](docs/configuration.md#diagnostic-sensors). All live data is also accessible via the sidebar panel and the WebSocket API.

## Live updates

After every evaluation cycle HArules fires a `harules_state_changed` event on the HA bus. Subscribe from the frontend or automations to react immediately:

```javascript
hass.connection.subscribeEvents("harules_state_changed", () => {
  // re-fetch data
});
```

## WebSocket API

Thirteen commands are available (admin only). See [docs/websocket-api.md](docs/websocket-api.md) for the full reference.

| Command | Description |
|---|---|
| `rules/list_rules` | All rules with active flag and target count |
| `rules/list_entity_states` | Per-entity diagnostic records |
| `rules/cancel_override` | Remove a phantom for one entity |
| `rules/disable_rule` | Toggle a rule's enabled flag (persists across restarts) |
| `rules/get_rule` | One rule as YAML text and as an object (for the editor) |
| `rules/save_rule` | Write an updated rule back to its YAML file |
| `rules/validate_rule` | Run every save check without writing (live check in the editor) |
| `rules/editor_schema` | Settable properties per domain (for the editor) |
| `rules/delete_rule` | Remove a rule from its YAML file |
| `rules/entity_detail` | Everything the entity detail page needs in one call |
| `rules/entity_status` | Compact status for the line in HA's entity dialog |
| `rules/extend_override` | Push back the expiry of an entity's timed override |

## Architecture

```
config.py      Load and validate YAML rule files → Rule objects
properties.py  Settable properties per domain (loader check + editor)
duration.py    Duration strings ("10s", "5min", "1:30:00")
evaluator.py   Evaluate rule conditions against entity snapshots
ha_conditions.py Conditions evaluated by HA itself (sun, template, zone, …)
expander.py    Resolve label-based targets to concrete entity IDs; expand rule templates
templates.py   Rule templates: for_each kinds, entity selectors, placeholders
arbitrator.py  Pick the highest-priority winner per entity
override.py    Detect manual overrides → phantom rules
reconciler.py  Diff desired vs actual → HA service calls
hooks.py       Detect hook events; build hook variables
hook_runner.py Validate and run hooks with HA's script engine
records.py     Build per-entity diagnostic records (sensors, panel)
diagnostics.py Diagnostics download (rule files, rules, winners; codes redacted)
issues.py      Repair issues for rule-file problems
history.py     Per-entity event log for the entity detail page
engine.py      Coordinate the above; subscribe to HA events
config_flow.py UI setup flow and options (HarulesConfigFlow, HarulesOptionsFlow)
settings.py    Integration settings: YAML block ↔ config entry
websocket.py   WebSocket API handlers
sensor.py      Diagnostic sensor entities
```

## Documentation

- [How-to guide](docs/how-to.md) — real-world examples for every option, hooks, recipes, troubleshooting
- [Configuration reference](docs/configuration.md) — full YAML schema
- [Examples](docs/examples.md) — complete rule files, including rule templates
- [WebSocket API reference](docs/websocket-api.md) — all 13 commands

## License

HArules is free software under the [GNU General Public License v3.0](LICENSE): you may use, change and share it, and anyone who distributes a modified version must publish its source under the same license.
