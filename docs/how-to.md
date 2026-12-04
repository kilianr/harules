# HArules How-To Guide

A practical guide for Home Assistant power users. It explains every option HArules offers, each with a small real-world scenario, a minimal YAML snippet, and a short "what happens" explanation.

If you only want the exact schema, see [configuration.md](configuration.md). This guide is about *how to use it*.

---

## Table of contents

1. [The mental model in 5 minutes](#1-the-mental-model-in-5-minutes)
2. [Getting started](#2-getting-started)
3. [Rule anatomy at a glance](#3-rule-anatomy-at-a-glance)
4. [Targets: `desired:`](#4-targets-desired)
5. [Conditions: `conditions:`](#5-conditions-conditions)
6. [Timing and hysteresis: `activation:` and `deactivation:`](#6-timing-and-hysteresis-activation-and-deactivation)
7. [Priorities: normal, safety and infinity rules](#7-priorities-normal-safety-and-infinity-rules)
8. [Manual overrides: `override:`](#8-manual-overrides-override)
9. [Turning rules on and off](#9-turning-rules-on-and-off)
10. [Lifecycle hooks](#10-lifecycle-hooks)
11. [The panel](#11-the-panel)
12. [Using HArules from regular automations](#12-using-harules-from-regular-automations)
13. [Recipes](#13-recipes)
14. [Troubleshooting and FAQ](#14-troubleshooting-and-faq)
15. [Reference tables](#15-reference-tables)

---

## 1. The mental model in 5 minutes

### Desired state instead of events

A normal HA automation says *"when X happens, do Y"*. If you have ten automations touching the same thermostat, you have to make sure they don't fight each other, that nothing gets missed after a restart, and that manual changes are respected.

An HArules **rule** says *"while these conditions are true, this device should look like this"*:

```yaml
- id: bedroom_window_heating_off
  name: Bedroom window open → heating off
  priority: -10
  conditions:
    - condition: state
      entity_id: binary_sensor.bedroom_window
      state: "on"
  desired:
    climate.bedroom:
      hvac_mode: "off"
```

HArules continuously compares the desired state with reality and only makes a service call when they differ. If the device drifts (power glitch, lost Zigbee message), it is corrected on the next evaluation.

### Priorities: lower number wins

Several rules may want the same device at the same time. HArules picks exactly one **winner** per entity: the active rule with the **lowest priority number**.

| Priority | Meaning |
|---|---|
| negative (`-10`, `-100`) | **Safety rules**. Beat everything, including manual overrides of normal rules. |
| `0` | Reserved. HArules uses it internally for manual overrides. You cannot use it. |
| positive (`10`, `25.5`, `200`) | **Normal rules**. Most rules live here. |
| `.inf` | **Infinity rule**: always active fallback ("when nothing else applies"). No `conditions:` allowed. |

### Conditions are read-only

Entities in `conditions:` are only *looked at*, never changed. An entity cannot appear in both `conditions:` and `desired:` of the same rule. HArules is not a puzzle solver; it never "makes a condition true" by switching something.

### Overrides

When someone changes a managed device by hand (wall switch, HA dashboard, voice assistant), HArules notices that it didn't cause that change and records a **manual override** for that entity. Internally this is a temporary rule at priority 0 (a "phantom rule"), so the override simply takes part in normal priority arbitration:

- it beats all normal rules (positive priorities),
- it loses to safety rules (negative priorities).

Each rule decides how long overrides of it last via its `override:` policy: as long as the rule stays active, or a fixed `timeout` — optionally with a longer hold when you *confirm* the change by repeating it right after HArules put the device back.

### Worked example

```yaml
version: 2
rules:
  - id: bedroom_comfort
    name: Bedroom comfort
    priority: .inf
    desired:
      climate.bedroom:
        hvac_mode: heat
        temperature: 20
    override:
      timeout: "2h"

  - id: bedroom_night
    name: Bedroom night setback
    priority: 100
    conditions:
      - condition: time
        after: "23:00"
        before: "06:30"
    desired:
      climate.bedroom:
        hvac_mode: heat
        temperature: 17

  - id: bedroom_window_heating_off
    name: Bedroom window open → heating off
    priority: -10
    conditions:
      - condition: state
        entity_id: binary_sensor.bedroom_window
        state: "on"
    desired:
      climate.bedroom:
        hvac_mode: "off"
```

| Time | Situation | Active rules | Winner | Thermostat |
|---|---|---|---|---|
| 18:00 | normal evening | comfort (`.inf`) | comfort | heat, 20 °C |
| 19:00 | you turn it up to 22 °C by hand | comfort + override (0) | override | heat, 22 °C (held for 2 h) |
| 19:30 | window opens | comfort, override, window (-10) | window | off |
| 19:40 | window closes | comfort | comfort | heat, 20 °C (the window rule's enforcement ended the old override) |
| 23:00 | night | comfort, night (100) | night | heat, 17 °C |
| 06:30 | morning | comfort | comfort | heat, 20 °C |

No automation had to know about any other.

---

## 2. Getting started

### Install

1. Copy `custom_components/rules/` into your HA `config/custom_components/` folder.
2. Restart Home Assistant.

### Set up the integration

**UI (recommended):** *Settings → Devices & services → Add integration → HArules*. Enter the rules directory (default `/config/rules`; it is created if missing).

Later, open the integration and click **Configure** to change:

| Option | Default | What it does |
|---|---|---|
| `rules_dir` | `/config/rules` | Folder scanned for rule files. |
| `dry_run` | `false` | Evaluate everything but **don't call any services** and **don't run hooks**. Intended calls are logged and shown in the panel's event log as "Dry-run: would call …". |
| `assume_override_on_startup` | `false` | What to do with devices that don't match their winning rule when the integration starts. `false`: correct them (good after power glitches). `true`: treat the difference as a manual override (good if people change devices while HA is down). |
| `more_info_status` | `true` | One HArules line at the top of Home Assistant's entity dialog (section 11). |

Saving options reloads the integration; no HA restart needed. (If you also have a `rules:` block in `configuration.yaml`, it wins, see below.)

**YAML (alternative):** add to `configuration.yaml` and restart:

```yaml
rules:
  rules_dir: /config/rules
  dry_run: true
  assume_override_on_startup: false
```

While the `rules:` block exists, **YAML is authoritative**. On every HA start, and whenever you call `rules.reload` (also available as *Developer tools → YAML → HArules*), HArules re-reads the block. If a value changed, it reloads the whole integration with the new settings; no restart is needed. Values set in the UI (**Configure**) for the same keys are replaced by the YAML values. To manage the settings in the UI instead, delete the block; the last imported values stay in place.

### Rule files

- Every `*.yaml` file directly inside `rules_dir` is loaded (not `.yml`, not sub-folders).
- Each file has exactly two top-level keys:

```yaml
version: 2        # required, must be 2
rules:            # required, a list
  - id: hallway_night_light
    name: Hallway night light
    priority: 50
    conditions:
      - condition: time
        after: "22:00"
        before: "06:00"
    desired:
      light.hallway:
        state: "on"
        brightness: 25
```

- Organise files however you like (`heating.yaml`, `shutters.yaml`, …). Rule `id`s must be unique across all files.
- If a file has an error, **that whole file is skipped** and the error is logged; the other files still load. The panel editor validates before saving, so it never writes a broken file.

### Go live safely

1. Turn on `dry_run`.
2. Write your rules.
3. Open the **Rules** panel in the sidebar and check the Entities tab and each entity's event log: "Dry-run: would call `climate.set_hvac_mode`…".
4. Happy? Turn `dry_run` off.

### Two YAML habits that save hours

- **Quote `"on"`, `"off"`, `"yes"`, `"no"`.** Unquoted, YAML turns them into booleans and the comparison silently fails. This applies to `state:` in conditions *and* to `state:` / `hvac_mode:` in `desired:`.
- **Quote durations and times.** Unquoted, YAML reads `1:30:00` as the number 5400 and `after: 22:00` as 1320. HArules repairs both when the file loads, but `"10min"`, `"1:30:00"` and `"22:00"` are unambiguous. Invalid values (`"fortnight"`, `"25:00"`) are reported as load errors.

---

## 3. Rule anatomy at a glance

A schematic overview; `[...]` and `{...}` are placeholders explained in the following sections.

```yaml
- id: living_room_movie            # required, unique string
  name: Movie mode                 # required, shown in the panel
  priority: 20                     # required, number or .inf (not 0)
  enabled: true                    # optional, default true
  conditions: [...]                # optional (not allowed on .inf rules)
  desired: {...}                   # required
  cancel_overrides_on_activate: false   # optional
  override: {...}                  # optional
  on_activation: [...]             # optional hooks (section 10)
  on_deactivation: [...]
  on_win: [...]
  on_lose: [...]
  on_override: [...]
  on_resume: [...]
```

Any other key is rejected with an "unknown fields" error.

---

## 4. Targets: `desired:`

### 4.1 Explicit entities

**Scenario:** while a movie plays, dim the living room and close the blinds.

```yaml
desired:
  light.living_room_ceiling:
    state: "on"
    brightness: 40
  cover.living_room_blinds:
    position: 0
```

**What happens:** each entity is a separate target. HArules issues only the calls needed: if the blinds are already closed, only the light is touched. Each target entity has its own winner, so another rule can win the blinds while this one wins the light.

Only these 15 domains can be targets: `light`, `switch`, `cover`, `climate`, `fan`, `lock`, `valve`, `humidifier`, `media_player`, `alarm_control_panel`, `input_boolean`, `input_select`, `input_number`, `number`, `select`. Sensors, binary sensors, persons etc. are read-only and can only be used in `conditions:`.

### 4.2 Properties per domain

Only use the properties listed here. They are what HArules knows how to set *and* how to read back.

| Domain | Property | Values | Service used |
|---|---|---|---|
| `light` | `state` | `"on"`, `"off"` | `light.turn_on` / `light.turn_off` |
| | `brightness` | 0–255 | `light.turn_on` |
| | `color_temp_kelvin` | kelvin, e.g. `2700` (warm) … `6500` (cold) | `light.turn_on` |
| `switch`, `input_boolean` | `state` | `"on"`, `"off"` | `turn_on` / `turn_off` |
| `cover` | `position` | 0–100 (100 = open) | `cover.set_cover_position` |
| | `tilt_position` | 0–100 | `cover.set_cover_tilt_position` |
| | `state` | `"open"`, `"closed"`, `"stopped"` | `open_cover` / `close_cover` / `stop_cover` |
| `valve` | `position` | 0–100 | `valve.set_valve_position` |
| | `state` | `"open"`, `"closed"` | `open_valve` / `close_valve` |
| `climate` | `hvac_mode` | `"heat"`, `"cool"`, `"auto"`, `"off"`, … | `climate.set_hvac_mode` |
| | `temperature` | number | `climate.set_temperature` |
| `fan` | `state` | `"on"`, `"off"` | `fan.turn_on` / `fan.turn_off` |
| | `percentage` | 0–100 | `fan.set_percentage` |
| `humidifier` | `state` | `"on"`, `"off"` | `turn_on` / `turn_off` |
| | `humidity` | number | `humidifier.set_humidity` |
| `lock` | `state` | `"locked"`, `"unlocked"` | `lock.lock` / `lock.unlock` |
| `media_player` | `state` | `"on"`, `"idle"`, `"standby"`, `"off"`, `"playing"`, `"paused"` | `turn_on` / `turn_off` / `media_play` / `media_pause` |
| | `volume_level` | 0.0–1.0 | `media_player.volume_set` |
| `alarm_control_panel` | `state` | `"disarmed"`, `"armed_home"`, `"armed_away"`, `"armed_night"`, `"armed_vacation"`, `"armed_custom_bypass"` | `alarm_arm_*` / `alarm_disarm` |
| | `code` | string | passed along with the arm/disarm call |
| `input_select`, `select` | `option` | an option string | `select_option` |
| `input_number`, `number` | `value` | number | `set_value` |

Tip: for a light, `state: "off"` wins over everything else (brightness is ignored while off). `brightness` alone turns the light on.

Slow devices: HArules does not send the same command to an entity again within 60 s while the entity has reported no change — a blind that reports only when it has finished moving is left to finish. A different command, or any reported change of the entity, lifts this at once; a failed call is retried on the next cycle.

### 4.3 Tolerance

**Scenario:** your thermostat reports 20.5 °C when you asked for 20 °C, or a shutter stops at 98 % instead of 100 %. Without tolerance, HArules would keep re-sending the command and treat the small difference as "diverged".

```yaml
desired:
  cover.office_shutter:
    position:
      value: 100
      tolerance: 3
  climate.office:
    temperature:
      value: 20
      tolerance: 0.5
```

**What happens:** any numeric property can be written in long form `{value: …, tolerance: …}`. Anything within ±tolerance counts as "already correct": no service call, status `ok`, and it is not treated as a manual override either.

### 4.4 Label targets

**Scenario:** you have 14 outdoor shutters. Instead of listing them, label them `shutters_outdoor` in HA (*Settings → Areas, labels & zones → Labels*, then assign the label to each entity).

```yaml
- id: shutters_up_default
  name: Shutters up by default
  priority: .inf
  desired:
    domain: cover
    labels:
      - shutters_outdoor
    position: 100
```

**What happens:** HArules targets every `cover` entity that has **all** listed labels. When you add or remove a label in HA, the rule updates automatically, no reload needed.

Rules for label targets:

- Use the label's **ID** (what HA shows in the label's URL / entity registry, usually the lower-case, underscore form of the name).
- `domain`, `labels` and at least one property are required.
- A rule's `desired:` is either a label target or a list of explicit entities, not both. Need two domains or a mix? Write two rules.
- Multiple labels mean AND: `labels: [shutters_outdoor, south]` matches only entities that have both.

### 4.5 One rule for every room, device or entity: `for_each`

Many rules are the same rule repeated: "window open → heating off" for every room, "door open → shutter up" for every door. With `for_each:` you write such a rule once as a **template**; HArules creates one ordinary rule per room (or device, entity, …) from it and keeps that list up to date when you change things in HA.

Two tools make this work:

- **`this`** inside an entity selector means "the current item": `{area_id: this, domain: climate}` = *the thermostats in this room*.
- **Placeholders** `[[…]]` are replaced by the current item's id or name: `binary_sensor.heating_[[area_id]]` = *binary_sensor.heating_kitchen* in the kitchen's rule.

#### Per room

**Scenario:** every room with window sensors and a thermostat needs "window open → heating off".

```yaml
  - id: heating_off_window_open
    name: Heating off – window open
    priority: -50
    for_each: area                          # every HA area …
    conditions:
      - condition: state
        entity_id: {area_id: this, domain: binary_sensor, device_class: [window, door]}
        state: "on"
        match: any                          # … any of its windows / doors open
    desired:
      target: {area_id: this, domain: climate}   # … its thermostats off
      hvac_mode: "off"
```

**What happens:** HArules creates `heating_off_window_open__kitchen`, `heating_off_window_open__office`, … — one rule per area that has both a window/door sensor **and** a thermostat (an area without either gets no rule). Each watches only its own room's sensors and switches only its own room's thermostats. A thermostat or sensor you later assign to a room in HA is picked up automatically.

To limit the rooms, give `for_each` a filter: `for_each: {area: {label_id: window_heating}}` (only areas with this label), `{area: {floor_id: ground_floor}}`, `{area: {area_id: [kitchen, office]}}`.

**Per-room helper entities** use placeholders — here a per-room "heating allowed" switch:

```yaml
  - id: heating_blocked
    name: Heating blocked
    priority: 49
    for_each: area
    conditions:
      - condition: state
        entity_id: binary_sensor.heating_[[area_id]]     # binary_sensor.heating_kitchen, …
        state: "off"
    desired:
      target: {area_id: this, domain: climate}
      hvac_mode: "off"
```

#### Open-plan rooms: area groups

A kitchen and a dining room are two HA areas, but one thermostat may heat both, and a window in either should turn it off. Group them:

```yaml
version: 2
area_groups:
  kitchen_dining: {name: Kitchen & dining, areas: [kitchen, dining_room]}
rules:
  - id: heating_off_window_open
    # … as above, but:
    for_each: area_group
```

`for_each: area_group` creates one rule per group (`…__kitchen_dining`: any window in kitchen *or* dining room → thermostats in both off) and one per remaining area, as before.

#### Per floor and per label

```yaml
  - id: floor_heating_off
    name: Floor heating off
    priority: 48
    for_each: floor                         # one rule per HA floor
    conditions:
      - condition: state
        entity_id: input_boolean.heating_[[floor_id]]    # input_boolean.heating_ground_floor, …
        state: "off"
    desired:
      target: {area_id: this, domain: climate}           # thermostats in all rooms of the floor
      hvac_mode: "off"

  - id: group_lights_off
    name: Lights off per group
    priority: 47
    for_each: {label: {label_id: [cellar_lights, garden_lights]}}   # one rule per listed label
    conditions:
      - condition: state
        entity_id: input_boolean.[[label_id]]_off
        state: "on"
    desired:
      target: {label_id: this, domain: light}           # lights with that label (or in a device / area with it)
      state: "off"
```

#### Per device

**Scenario:** a radiator thermostat whose battery runs low should be switched off cleanly instead of failing half-open.

```yaml
  - id: thermostat_off_battery_low
    name: Thermostat off on low battery
    priority: 30
    for_each: {device: {integration: zha}}  # every ZHA device …
    conditions:
      - condition: numeric_state
        entity_id: {device_id: this, device_class: battery}   # … its own battery sensor
        below: 10
    desired:
      target: {device_id: this, domain: climate}              # … its own climate entity
      hvac_mode: "off"
```

Devices without a battery sensor or without a climate entity get no rule. Filters: `device_id`, `area_id`, `floor_id`, `label_id`, `integration`, `manufacturer`, `model`.

#### Per entity

**Scenario:** each bathroom fan should run while the humidity in its own room is high.

```yaml
  - id: fan_on_humid
    name: Fan on while humid
    priority: 40
    for_each: {entity: {domain: fan, area_id: [bathroom, laundry]}}   # each of these fans …
    conditions:
      - condition: numeric_state
        entity_id: {area_id: this, device_class: humidity}           # … the humidity sensor in its room
        above: 70
    desired:
      target: {entity_id: this, domain: fan}                         # … that fan on
      state: "on"
```

**Relations between entities.** HA doesn't know which door belongs to which shutter. Give the door sensors an attribute naming the shutter (e.g. `cover: cover.terrace` on a template binary sensor) and run the rule per shutter:

```yaml
  - id: shutter_up_door_open
    name: Shutter up while a door is open
    priority: -40
    for_each: {entity: {domain: cover}}                 # each shutter …
    conditions:
      - condition: state
        entity_id: {domain: binary_sensor, device_class: door,
                    attribute: {cover: this}}            # … the doors whose `cover` attribute names it
        state: "on"
        match: any
    desired:
      target: {entity_id: this, domain: cover}           # … up
      state: open
```

Two doors that share a shutter both raise it; a shutter no door names gets no rule. Changing the attribute (or reloading the template entities) rebuilds the rules within a second.

#### Explicit list

When HA has no way to express the pairing, list it — like `repeat: for_each` in an HA script:

```yaml
  - id: shutter_up_door_open
    name: Shutter up while a door is open
    priority: -40
    for_each:
      - {id: terrace, name: Terrace, door: binary_sensor.terrace_door, cover: cover.terrace}
      - {id: balcony, name: Balcony, door: binary_sensor.balcony_door, cover: cover.balcony}
    conditions:
      - {condition: state, entity_id: "[[item.door]]", state: "on"}
    desired:
      "[[item.cover]]": {state: open}
```

Text items work too: `for_each: [kitchen, hallway]` with `light.[[item]]`.

A list also carries **settings per item**, and a **label target** picks the entities by
label. Sun shading per facade: each direction has its own sun sector, the blinds carry
the labels `blind` and `facing_east` / `facing_south` / `facing_west`:

```yaml
  - id: shade_blinds
    name: Shade blinds
    priority: 30
    cancel_overrides_on_activate: true
    for_each:
      - {id: east,  name: East,  label: facing_east,  azimuth_from: 0,   azimuth_to: 140}
      - {id: south, name: South, label: facing_south, azimuth_from: 93,  azimuth_to: 240}
      - {id: west,  name: West,  label: facing_west,  azimuth_from: 180, azimuth_to: 360}
    conditions:
      - condition: numeric_state
        entity_id: sensor.outdoor_temperature
        above: 20
        deactivation: {below: 18, offset: 10min}
      - condition: numeric_state
        entity_id: sun.sun
        attribute: azimuth
        above: "[[item.azimuth_from]]"
        below: "[[item.azimuth_to]]"
    desired:
      domain: cover
      labels: [blind, "[[item.label]]"]   # entities with both labels
      state: closed
```

This generates `shade_blinds__east`, `shade_blinds__south` and `shade_blinds__west`, each
closing only the blinds of its facade while the sun is in front of it. A label target in a
template works as in a plain rule (the entity itself must carry **all** labels), except that
it is resolved per item. An item whose labels match nothing gets no rule.

Tips:

- Limit matches with `integration:` (e.g. `integration: template` to leave out an oven door sensor) or `exclude_entities:`.
- Items without a matching entity get no rule. Inside `or` only the empty branch is dropped ("window or door open" works in a room without a door); inside `not` an empty selector counts as "none". A placeholder that names a non-existing entity gives a rule whose condition simply never holds — check the rule's page.
- In the panel the template is one row; expand it to see the rule for each item, and switch single ones off there. The template's own switch applies to all items, also ones added later.
- The full list of kinds, filters, selector keys and placeholders is in the [configuration reference](configuration.md#rule-templates-for_each).

---

## 5. Conditions: `conditions:`

A rule without `conditions:` is always active. With `conditions:`, it is active only while the conditions are true.

Conditions use **Home Assistant's own condition syntax**, the same you write under `conditions:` in an automation. That is deliberate: the panel's rule editor reuses HA's condition editor. HArules adds a few extras of its own (`activation:`, `deactivation:`, `days_of_month:`); they are explained below and in section 6.

HArules evaluates `state`, `numeric_state`, `time`, `and`, `or` and `not` itself (these support HArules timing). Every other HA condition — `sun`, `zone`, `template`, `device`, integration conditions — is evaluated by Home Assistant itself (section 5.8).

### 5.1 Combining conditions

**List = all must be true (AND).** Use this even for a single condition:

```yaml
conditions:
  - condition: state
    entity_id: binary_sensor.bedroom_window
    state: "on"
```

**`condition: or` = at least one:**

```yaml
conditions:
  - condition: or
    conditions:
      - condition: state
        entity_id: input_boolean.party_mode
        state: "on"
      - condition: state
        entity_id: input_boolean.guest_mode
        state: "on"
```

**`condition: and` = explicit AND, `condition: not` = negation:**

```yaml
conditions:
  - condition: and
    conditions:
      - condition: state
        entity_id: person.alex
        state: home
      - condition: not
        conditions:
          - condition: state
            entity_id: input_boolean.vacation_mode
            state: "on"
```

`condition: not` is true when **none** of its conditions is true (HA semantics). To negate several conditions at once, list them all: `not: [a, b]` means "neither a nor b".

Conditions nest freely:

```yaml
conditions:
  - condition: state
    entity_id: sun.sun
    state: below_horizon
  - condition: or
    conditions:
      - condition: state
        entity_id: binary_sensor.hallway_motion
        state: "on"
      - condition: state
        entity_id: binary_sensor.front_door
        state: "on"
  - condition: not
    conditions:
      - condition: state
        entity_id: input_boolean.sleep_mode
        state: "on"
```

HA's shorthand works too: `- or: [...]`, `- and: [...]` and `- not: [...]` are the same as the long form.

**Scenario:** the terrace heater may run when someone is on the terrace *or* the terrace door is open.

```yaml
conditions:
  - or:
      - condition: state
        entity_id: binary_sensor.terrace_motion
        state: "on"
      - condition: state
        entity_id: binary_sensor.terrace_door
        state: "on"
```

### 5.2 State conditions

**Scenario:** when anyone is home.

```yaml
conditions:
  - condition: state
    entity_id: group.family
    state: home
```

**What happens:** true when the entity's state string equals `home`. Numbers work too (`state: 3`). Remember to quote `"on"` / `"off"`.

**Several allowed states:** `state:` may be a list; any of them matches.

**Scenario:** run the floor-heating pump whenever the thermostat is in `heat` or `auto` mode.

```yaml
conditions:
  - condition: state
    entity_id: climate.bathroom
    state: [heat, auto]
```

**Several entities:** `entity_id:` may list several entities; **all** of them must be in the state. Add `match: any` if one is enough.

**Scenario:** turn off the heating if any bedroom window is open.

```yaml
conditions:
  - condition: state
    entity_id:
      - binary_sensor.bedroom_window_left
      - binary_sensor.bedroom_window_right
    state: "on"
    match: any
```

Without `match: any` the rule would only be active while *both* windows are open. An `activation:` / `deactivation:` block on such a condition applies to each entity separately.

**`for:` = must have held that long.** Like in an HA automation, `for:` makes the condition true only after the state has been in place continuously for that time.

**Scenario:** only turn the heating down to "away" once the house has been empty for 10 minutes.

```yaml
conditions:
  - condition: state
    entity_id: group.family
    state: not_home
    for: "10min"
```

`for:` is exactly the same as `activation: {offset: "10min"}` (section 6.1); use one or the other, not both (that is a load error). Like every duration in HArules, it can also be written in HA's mapping form: `for: {hours: 1, minutes: 30}`.

### 5.3 Numeric conditions: `above` / `below`

**Scenario:** turn on the dehumidifier when humidity is high.

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.basement_humidity
    above: 65
```

**What happens:** true while the value is strictly greater than 65. Use both for a range:

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.outdoor_temperature
    above: 5
    below: 18
```

If the state is not a number, the condition is "unknown" (see 5.6).

**Thresholds from an entity:** `above` / `below` may name an entity instead of a number, e.g. an `input_number` you adjust on the dashboard.

**Scenario:** heat the greenhouse while it is colder than the setpoint slider.

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.greenhouse_temperature
    below: input_number.greenhouse_setpoint
```

**What happens:** the current value of `input_number.greenhouse_setpoint` is the threshold; moving the slider re-evaluates the rule right away. If the threshold entity is unavailable or not a number, the condition is unknown. The threshold entity is a condition entity like any other, so it is read-only for this rule: it may not appear in the same rule's `desired:`.

### 5.4 Attribute conditions

**Scenario:** the living room thermostat's measured temperature is below 18 °C.

```yaml
conditions:
  - condition: numeric_state
    entity_id: climate.living_room
    attribute: current_temperature
    below: 18
```

**What happens:** `attribute:` makes `above` / `below` read that attribute instead of the state.

`attribute:` works on `state` conditions too: then `state:` is compared with the attribute's value instead of the main state.

**Scenario:** only while the living room thermostat is actually heating.

```yaml
conditions:
  - condition: state
    entity_id: climate.living_room
    attribute: hvac_action
    state: heating
```

If the entity has no such attribute, the condition is false.

### 5.5 Time conditions

All keys of one `condition: time` must be true together.

**`after` / `before`** (local time, `"HH:MM"`). `after` is inclusive, `before` exclusive, resolution is one minute. Ranges across midnight work:

```yaml
conditions:
  - condition: time
    after: "22:30"
    before: "06:00"
```

**`weekday`**: one or a list of `mon tue wed thu fri sat sun`:

```yaml
conditions:
  - condition: time
    weekday: [mon, tue, wed, thu, fri]
    after: "06:00"
    before: "08:00"
```

**`days_of_month`** (an HArules extra, not part of HA's time condition): day numbers 1–31; negative counts from the end of the month (`-1` = last day):

```yaml
- id: garden_watering_monthly_flush
  name: Flush irrigation on the 1st and the last day of the month
  priority: 60
  conditions:
    - condition: time
      days_of_month: [1, -1]
      after: "07:00"
      before: "07:10"
  desired:
    valve.garden_main:
      state: "open"
```

Gotcha: `weekday` is checked against the *current* day. A window `after: "22:00"`, `before: "06:00"`, `weekday: fri` is true Friday 22:00–24:00 only, because 02:00 is already Saturday. Use `condition: or` with two time conditions if you need the early-morning part.

HArules schedules an evaluation exactly at every `after` / `before` boundary, so time rules switch on the minute.

### 5.6 Unknown and unavailable entities

If a condition entity is `unavailable` / `unknown`, or a numeric value can't be read, the condition is **unknown**. A rule whose overall result is unknown is treated as **inactive**. With `condition: or`, one true child is still enough; with `condition: and` / a list, one unknown child makes the rule inactive (unless another child is false, which makes it plainly false).

Exception: a condition with an `activation:` or `deactivation:` block that is already active **stays active** while its entity is unavailable (so a flaky window sensor doesn't turn your heating back on). Use `deactivation.unavailable_after` to limit that (section 6.5).

To react to an entity being offline, ask for it explicitly — such a condition is evaluated normally, `for:` included:

```yaml
conditions:
  - condition: state
    entity_id: sensor.bedroom_temperature
    state: [unavailable, unknown]
    for: "10min"          # offline for 10 minutes
```

### 5.7 Disabling and labelling a condition: `enabled`, `alias`, `note`

**Scenario:** the hallway motion sensor is being replaced next week. You want the rule to ignore it for now without deleting the condition.

```yaml
conditions:
  - condition: state
    alias: Somebody in the hallway
    note: Sensor is being replaced, re-enable afterwards
    entity_id: binary_sensor.hallway_motion
    state: "on"
    enabled: false
  - condition: time
    after: "18:00"
    before: "23:00"
```

**What happens:** a condition with `enabled: false` is ignored, as if it weren't there (here the rule depends on the time only). It is still checked when the file loads, so a typo in it is reported. `alias:` and `note:` are free text for you (and for HA's condition editor); HArules ignores them.

### 5.8 Conditions Home Assistant evaluates: `sun`, `template`, `zone`, …

Every condition type HArules doesn't evaluate itself is handed to Home Assistant, which evaluates it exactly as in an automation: `sun`, `zone`, `template` (also the shorthand `- "{{ … }}"`), `device`, conditions that integrations provide (such as `light.is_on`), `numeric_state` with `value_template`, and `time` with `after` / `before` taken from an entity.

**Scenario:** close the shutters 30 minutes after sunset.

```yaml
conditions:
  - condition: sun
    after: sunset
    after_offset: "00:30:00"
```

**Scenario:** the hall light rule only applies while it is dark outside — by a light sensor, with your own threshold logic.

```yaml
conditions:
  - condition: template
    value_template: "{{ states('sensor.outdoor_lux') | float(0) < 500 and is_state('input_boolean.guests', 'off') }}"
```

**Scenario:** heating comfort mode from the wake-up time you set in the dashboard.

```yaml
conditions:
  - condition: time
    after: input_datetime.wake_up
    before: "22:00"
```

**What happens:** Home Assistant validates these when the rules load (and when you save in the editor). They are re-checked when an entity they name changes, when HA reports a possible change (for templates: every entity the template reads), and once a minute for time-dependent types like `sun`. A condition HA can't evaluate (e.g. a template error) counts as *unknown*: the rule stays inactive and the log says why.

**Limits:**
- No `activation:` / `deactivation:` on these — HArules timing needs one entity value to follow. Put the timing on a `state` / `numeric_state` condition. Before sunrise/sunset *with look-ahead*, keep using a `state` condition on `sun.sun` (section 6.4).
- Entities read only inside a template are not covered by the read-only check.
- `condition: trigger` is rejected — rules have no trigger.

---

## 6. Timing and hysteresis: `activation:` and `deactivation:`

Both blocks are HArules extras attached to a single `state` or `numeric_state` condition. They control *when* that condition flips. Because Home Assistant's condition editor doesn't know these keys, the rule editor shows conditions that use them in YAML mode (nothing is lost).

| Block | Key | Meaning |
|---|---|---|
| `activation` | `offset: "5min"` | Must be true continuously for 5 min before it counts (same as `for:` on a `state` condition). |
| | `offset: "-30min"` | Becomes true up to 30 min **before** a predicted event (look-ahead). Needs `anticipation_event` (auto for `sun.sun` and calendars). |
| | `anticipation_event` | Attribute holding the next event's date/time. Only with a negative offset. |
| `deactivation` | `below` / `above` | Different exit threshold (hysteresis). |
| | `offset: "10min"` | Exit condition must hold for 10 min before it switches off. |
| | `offset: "-30min"` | Switch off 30 min **before** a predicted end. Needs `anticipation_event` (auto for `sun.sun` and calendars). |
| | `unavailable_after` | Give up after the entity has been unavailable this long. |
| | `anticipation_event` | Attribute holding the predicted end time. Only with a negative offset. |

`activation:` needs at least `offset`. `deactivation:` needs at least one of `below`, `above`, `offset`, `unavailable_after`.

### 6.1 Ignore brief changes: positive activation offset

**Scenario:** only turn off the heating if the window has been open for 2 minutes (airing for a moment shouldn't flip the thermostat).

```yaml
conditions:
  - condition: state
    entity_id: binary_sensor.bedroom_window
    state: "on"
    activation:
      offset: "2min"
```

**What happens:** the window must stay open continuously for 2 minutes. Closing it earlier resets the timer.

On a `state` condition, `for: "2min"` does the same (section 5.2); a `numeric_state` condition needs `activation: {offset: …}`.

### 6.2 Stay on a bit longer: positive deactivation offset

**Scenario:** keep the bathroom fan running 10 minutes after the shower humidity drops.

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.bathroom_humidity
    above: 70
    deactivation:
      offset: "10min"
```

**What happens:** the condition turns true above 70 %, and only turns false after the humidity has been back at ≤ 70 % for 10 minutes. If it rises again in between, the timer resets.

### 6.3 Avoid flapping: deactivation thresholds

**Scenario:** ventilate when CO₂ goes above 1000 ppm, but don't stop at 999; wait until it's really fresh.

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.office_co2
    above: 1000
    deactivation:
      below: 700
```

**What happens:** on at >1000 ppm, off only when the value drops below 700 ppm. Between 700 and 1000 it keeps its previous state.

The opposite direction works the same way:

```yaml
conditions:
  - condition: numeric_state
    entity_id: sensor.nursery_temperature
    below: 18
    deactivation:
      above: 20
```

Combine a threshold with an offset to require "below 700 for 5 minutes":

```yaml
    deactivation:
      below: 700
      offset: "5min"
```

Hysteresis state belongs to the rule, not to who is winning. A rule that is active but currently outranked keeps its hold and takes over as soon as the higher-priority rule lets go.

### 6.4 Look-ahead: negative offsets and `anticipation_event`

**Scenario (sun):** open the bedroom shutters 30 minutes before sunrise.

```yaml
conditions:
  - condition: state
    entity_id: sun.sun
    state: above_horizon
    activation:
      offset: "-30min"
```

**What happens:** `sun.sun` has a `next_rising` attribute; HArules reads it automatically and treats the condition as true from 30 minutes before sunrise.

**Scenario (sun, early end):** keep the shutters open while the sun is up, but close them 20 minutes before sunset.

```yaml
conditions:
  - condition: state
    entity_id: sun.sun
    state: above_horizon
    deactivation:
      offset: "-20min"
```

**Scenario (sun + temperature):** on hot days, keep the living room shutters closed while the sun is up — but only until 30 minutes before sunset, and only while it is warmer than 20 °C outside.

```yaml
- id: shutters_closed_hot_afternoon
  name: Shutters closed on hot days until 30 min before sunset
  priority: 30
  conditions:
    - condition: state
      entity_id: sun.sun
      state: above_horizon
      deactivation:
        offset: "-30min"        # turns false 30 min before sunset
    - condition: numeric_state
      entity_id: sensor.outdoor_temperature
      above: 20
      deactivation:
        below: 19               # hysteresis: only reopen below 19 °C
  desired:
    cover.living_room_shutter:
      position: 0
```

**What happens:** the rule is active while both conditions are true. The sun condition turns false 30 minutes before the predicted sunset (`next_setting`), so the shutters are released in time for the evening. The temperature condition becomes true above 20 °C but only turns false again below 19 °C — without that band, the shutters would open and close repeatedly while the temperature hovers around 20 °C.

The same time window can also be written with Home Assistant's `sun` condition (section 5.8):

```yaml
  conditions:
    - condition: sun
      after: sunrise
      before: sunset
      before_offset: "-00:30:00"
    - condition: numeric_state
      entity_id: sensor.outdoor_temperature
      above: 20
      deactivation:
        below: 19
```

Both end at the same moment. The `sun.sun` version can carry HArules timing of its own (e.g. an extra `activation` delay); the `sun` condition is evaluated by Home Assistant and shown as a normal form in the visual editor, while conditions with `activation` / `deactivation` appear as YAML there.

Auto-detected attributes:

| Condition | activation look-ahead uses | deactivation early-end uses |
|---|---|---|
| `sun.sun` `state: above_horizon` | `next_rising` | `next_setting` |
| `sun.sun` `state: below_horizon` | `next_setting` | `next_rising` |
| any `calendar.*` with `state: "on"` | `start_time` | `end_time` |

**Scenario (calendar):** pre-heat the guest room 1 hour before a "Guests" calendar event starts.

```yaml
conditions:
  - condition: state
    entity_id: calendar.guests
    state: "on"
    activation:
      offset: "-1h"
```

All-day calendar events have no exact time, so the look-ahead doesn't apply to them; the condition simply becomes true when the event starts.

**Scenario (custom attribute):** any entity with an attribute holding an ISO date/time works if you name the attribute. For example a template binary sensor `binary_sensor.guest_arriving` with an attribute `arrival`:

```yaml
conditions:
  - condition: state
    entity_id: binary_sensor.guest_arriving
    state: "on"
    activation:
      offset: "-45min"
      anticipation_event: arrival
```

A negative offset on any other entity without `anticipation_event` is rejected at load time.

### 6.5 Flaky sensors: `unavailable_after`

**Scenario:** the bedroom window sensor's battery dies while the window is open. You want the heating to stay off for a while, but not forever.

```yaml
conditions:
  - condition: state
    entity_id: binary_sensor.bedroom_window
    state: "on"
    deactivation:
      unavailable_after: "2h"
```

**What happens:** while the condition is active and the sensor goes unavailable, the condition stays true. After 2 hours unavailable it gives up and becomes false. Without `unavailable_after` (but with some activation/deactivation block) it would stay true until the sensor comes back.

### 6.6 How exact is the timing?

HArules evaluates all rules when a watched entity changes, at time-condition boundaries, when an override expires, and at least every 5 minutes. Offsets and look-ahead windows are checked at those moments, so on a quiet system a timed transition can be up to a few minutes late. Activation/deactivation timers are kept in memory: a restart or a rule reload starts them fresh.

---

## 7. Priorities: normal, safety and infinity rules

### 7.1 Normal rules

Any positive number; decimals are fine, so you never have to renumber: put a new rule at `15.5` between `10` and `20`.

A suggested layout:

| Range | Use |
|---|---|
| `-100 … -1` | Safety (window open, storm, smoke, frost) |
| `1 … 99` | Situations (away, guests, movie, sleep) |
| `100 … 999` | Schedules (night setback, morning routine) |
| `.inf` | Defaults |

**No two rules may share a priority** (`.inf` excepted). Within a file this is a load error. Across files the later rule (by file name, then position) is loaded but **disabled** until you change one of the priorities — the Rules tab marks it with ⚠ conflict and names the other rule and file. A duplicate **rule id** across files means the later rule is not loaded at all; it is listed at the top of the Rules tab. The panel editor refuses to save either duplicate.

### 7.2 Safety rules (negative priority)

**Scenario:** storm protection must beat everything, including a shutter someone just moved by hand.

```yaml
- id: storm_shutters_up
  name: Storm → shutters up
  priority: -50
  conditions:
    - condition: numeric_state
      entity_id: sensor.wind_speed
      above: 60
      deactivation:
        below: 40
        offset: "15min"
  desired:
    domain: cover
    labels: [shutters_outdoor]
    position: 100
```

**What happens:** a safety rule beats manual overrides of normal rules. If you override a *safety* rule itself by hand, that override beats only this safety rule (it is placed just above it), not more important safety rules. How long such an override lasts is decided by the safety rule's `override:` policy (section 8).

### 7.3 Infinity rules (`.inf`)

**Scenario:** "When nothing else says otherwise, lights in the garden are off."

```yaml
- id: garden_lights_default_off
  name: Garden lights off by default
  priority: .inf
  desired:
    domain: light
    labels: [garden]
    state: "off"
  override:
    timeout: "1h"
```

**What happens:** always active, beaten by every finite rule. A `.inf` rule may not have `conditions:`.

Tip: give `.inf` rules an override `timeout`. Otherwise a manual change (e.g. turning the garden light on) is kept until some other rule takes over.

### 7.4 Infinity collisions

If two `.inf` rules target the same entity, HArules can't decide, so **both are ignored for that entity** (a warning is logged). Finite rules can still win it; if none is active, the entity is left as it is.

```yaml
# Both target light.porch → neither is enforced for light.porch.
- id: porch_default_off
  name: Porch off
  priority: .inf
  desired:
    light.porch:
      state: "off"
- id: outdoor_default_dim
  name: Outdoor dim
  priority: .inf
  desired:
    domain: light
    labels: [outdoor]       # light.porch has this label
    brightness: 30
```

Fix: give one of them a finite priority (e.g. `1000`) or remove the overlap.

---

## 8. Manual overrides: `override:`

The whole policy is three optional keys:

```yaml
override:
  timeout: "10s"                    # how long a manual change is held before the rule is enforced again
  confirm_within: "1min"            # optional: repeat the change this soon after it was put back → confirmed
  timeout_after_confirmed: "30min"  # optional: how long a confirmed override is held
```

Without an `override:` block (or without `timeout`) a manual change is held until the rule stops being active.

### 8.1 How an override is detected

An override is created when **a target entity changes, HArules didn't cause it, and the new state differs from what the winning rule wants**. HArules recognises its own service calls (and changes made by its hooks), so it never mistakes its own work for yours. Changes to *condition* entities never create overrides, and neither do differences found on startup or during the 5-minute check (unless `assume_override_on_startup` is on).

The override holds the device at whatever you set: the properties the rule controls are recorded ("Holding" in the panel).

### 8.2 When an override ends

An override ends when any of these happens:

- its `timeout` (or `timeout_after_confirmed`) expires,
- you set the device back to what the winning rule wants,
- you click **Clear override** in the panel, or a script or automation calls `rules.cancel_override` (see below),
- a rule with `cancel_overrides_on_activate: true` that targets the entity becomes active,
- no active rule targets the entity any more.

Then the winning rule is enforced again immediately. Overrides survive HA restarts; time spent while HA was down counts toward the timeout.

**Handing a device back from a script: `rules.cancel_override`.** Sometimes the end of a manual phase is known to a script, not to HArules. Example: for window cleaning you raise all blinds and keep them up, which HArules rightly treats as manual overrides. When you are done, the blinds should go back to whatever rule wins *now* (shading, a night rule, or the default), not to a fixed position:

```yaml
script:
  window_cleaning_done:
    sequence:
      - action: input_boolean.turn_off
        target:
          entity_id: input_boolean.window_cleaning
      - action: rules.cancel_override
        target:
          label_id: blinds
```

It takes any target (entities, areas, devices, labels), clears the overrides of those entities and enforces the winning rule right away, like **Clear override** in the panel. Entities without an override are left alone. `on_resume` hooks run with `reason: cleared`. The action returns once the winning rule's commands have been sent; with `response_variable` you get `{"removed": [...]}`, the entities that had an override. A change made just before the call (a blind still finishing its last move, say) does not count as a new override — only changes after it do.

Note that an override is tied to the *entity*, not to one rule: if the winner changes (e.g. night rule hands over to the `.inf` default) and the device is still at your manual setting, the override continues. A safety rule that enforces its state ends an override as soon as the device matches the safety rule.

### 8.3 No timeout (default)

**Scenario:** "Living room evening light" — if someone dims the light by hand, respect that for the rest of the evening.

```yaml
- id: living_room_evening
  name: Living room evening light
  priority: 120
  conditions:
    - condition: state
      entity_id: sun.sun
      state: below_horizon
  desired:
    light.living_room:
      state: "on"
      brightness: 180
```

**What happens:** there is no `override:` block, so the manual setting is kept until one of the end conditions in 8.2 (typically: the rule deactivates at sunrise).

### 8.4 `timeout`

**Scenario:** someone turns the office heating up. Fine, but after 2 hours the schedule should take over again.

```yaml
override:
  timeout: "2h"
```

**What happens:** the override lasts 2 hours from the moment it starts, then HArules re-enforces. Changing the device to yet another value restarts the 2 hours. The panel shows a countdown and lets you extend it (+10 min, +1 h, or a custom amount).

**Scenario (fight back fast):** a safety rule that should correct manual changes almost immediately:

```yaml
override:
  timeout: "10s"
```

`timeout: "0s"` puts the device back on the very next cycle.

### 8.5 Confirming an override: `confirm_within`

A short `timeout` is great against accidental changes, but sometimes the change *is* intended. `confirm_within` lets you say "yes, I really mean it" by simply repeating the change shortly after HArules put the device back.

**Scenario:** when the bedroom window is open, a safety rule switches the bedroom thermostat off. But the thermostat turns itself on whenever you touch it — and touching it is how you read the room temperature. So:

- after a touch, leave it on for **10 s** so you can read the display, then switch it off again;
- if someone really wants heat, they touch / switch it on again **within 1 min** after it switched off;
- that keeps the heating on for **30 min**.

```yaml
- id: bedroom_window_heating_off
  name: Bedroom window open → heating off
  priority: -10
  conditions:
    - condition: state
      entity_id: binary_sensor.bedroom_window
      state: "on"
  desired:
    climate.bedroom:
      hvac_mode: "off"
  override:
    timeout: "10s"                    # time to read the display
    confirm_within: "1min"            # switch it on again within 1 min after it went off …
    timeout_after_confirmed: "30min"  # … and it stays on for 30 min
```

**What happens** (window open the whole time):

| Time | What you do | What HArules does | Thermostat |
|---|---|---|---|
| 18:05:00 | touch the thermostat (it turns on) | records an override, held for 10 s | on |
| 18:05:10 | — | `timeout` ran out: puts it back off, opens a confirmation window until 18:06:10 | off |
| 18:05:40 | switch it on again | change is inside the window → **confirmed** override, held for 30 min | on |
| 18:35:40 | — | confirmed override expired: puts it back off (no new window) | off |
| 19:10:00 | touch it again to read the temperature | fresh start: ordinary override, held for 10 s | on |
| 19:10:10 | — | puts it back off, opens a new 1 min window | off |

The rules in short:

- The confirmation window only opens when an **unconfirmed** timed override expires and HArules puts the device back. It lasts `confirm_within`.
- A manual change inside the window creates a confirmed override, held for `timeout_after_confirmed` (omit it to hold the confirmed override until the rule stops being active — here: until the window is closed).
- There is one confirmation step only; there is no counting. After a confirmed override ends, the next manual change starts fresh with the short `timeout`.
- Changing the device again *during* an override restarts its timer and keeps its confirmed status.
- `confirm_within` requires `timeout`, and `timeout_after_confirmed` requires `confirm_within`; otherwise the file does not load.

**Caveat:** HArules can't tell *why* you touched the device. If you touch the thermostat twice within a minute just to read the temperature, the second touch also counts as a confirmation and the heating stays on for 30 minutes. Two things help: a shorter `confirm_within` (e.g. `"30s"`), and a notification when the window opens, so a confirmation is always a deliberate choice:

```yaml
  on_resume:
    - if:
        - condition: template
          value_template: "{{ confirm_until is not none }}"
      then:
        - action: notify.mobile_app_pixel_8
          data:
            message: >-
              Bedroom heating switched off (window open). Touch the thermostat
              again before {{ as_timestamp(confirm_until) | timestamp_custom('%H:%M:%S') }}
              to keep heating on for 30 min.
  on_override:
    - if:
        - condition: template
          value_template: "{{ confirmed }}"
      then:
        - action: notify.mobile_app_pixel_8
          data:
            message: "Bedroom heating stays on for 30 min although the window is open."
```

`confirm_until` is an ISO timestamp when a confirmation window just opened (otherwise `null`); `confirmed` is `true` on a confirmed override. In the panel the entity's event log shows "Repeat the change until … to confirm it" when the window opens and "confirmed override" when you confirm, and the entity detail page shows **Confirmed: yes**.

### 8.6 Overrides at startup: `assume_override_on_startup`

| Setting | Device differs from its rule at startup | Good when |
|---|---|---|
| `false` (default) | HArules corrects it | power outages, devices that reset |
| `true` | HArules records it as a manual override | people adjust devices while HA is offline |

This applies when the integration starts (HA start, or reloading the integration / changing its options). It does not apply to `rules.reload` or saving rules in the panel.

### 8.7 `cancel_overrides_on_activate`

**Scenario:** at bedtime, all downstairs lights must go off, even ones someone switched on by hand an hour ago (which would normally be protected as an override).

```yaml
- id: bedtime_downstairs_off
  name: Bedtime → downstairs off
  priority: 30
  cancel_overrides_on_activate: true
  conditions:
    - condition: state
      entity_id: input_boolean.bedtime
      state: "on"
  desired:
    domain: light
    labels: [downstairs]
    state: "off"
```

**What happens:** at the moment this rule becomes active, existing overrides on its target entities are discarded, so it takes effect right away. Overrides made *after* activation are handled normally by its override policy.

---

## 9. Turning rules on and off

### 9.1 `enabled:` in YAML

```yaml
- id: christmas_lights
  name: Christmas lights evening
  priority: 140
  enabled: false
  conditions:
    - condition: state
      entity_id: sun.sun
      state: below_horizon
  desired:
    switch.christmas_lights:
      state: "on"
```

A disabled rule is loaded and shown in the panel, but never becomes active.

### 9.2 The toggle in the panel

The **Enabled** switch on the Rules tab turns a rule on or off at runtime. This is stored and survives restarts and rule reloads. A rule disabled in the panel stays disabled even if its YAML says `enabled: true`. A rule with `enabled: false` in YAML can be switched on in the panel temporarily, but the YAML setting applies again at the next reload; change the YAML to make it permanent.

Disabling a rule that currently wins hands its entities to the next rule immediately. Its hooks see the reason `disabled` (section 10).

---

## 10. Lifecycle hooks

Hooks let a rule *do* something when its situation changes: notify you, log, call a script, wait and remind you. HArules stays in charge of device **state**; hooks are for everything around it.

### 10.1 The hooks

| Hook | Level | Fires when | Runs for |
|---|---|---|---|
| `on_activation` | rule | the rule's conditions became true | once |
| `on_deactivation` | rule | the conditions became false, or the rule was disabled | once |
| `on_win` | entity | this rule became the **winning** rule for a target entity | once per entity |
| `on_lose` | entity | this rule stopped being the winner for a target entity | once per entity |
| `on_override` | entity | a manual change of an entity this rule was controlling was detected (also when you change it again while overridden) | once per entity |
| `on_resume` | entity | the override ended and HArules controls the entity again | once per entity |

### 10.2 Hooks are normal HA action sequences

Everything you can put under an automation's `actions:` works: `action:` with `target:` / `data:`, `delay`, `wait_for_trigger`, `wait_template`, `choose`, `if` / `then` / `else`, `condition`, `variables`, `repeat`, `stop`, `parallel`, calling scripts, notifications. The legacy `service:` + `data:` form still works. Templates are real HA templates (`states()`, `state_attr()`, `now()`, `area_name()`, …).

**Short form** (a list of actions):

```yaml
on_activation:
  - action: notify.mobile_app_pixel_8
    data:
      message: "{{ rule.name }} is now active"
```

**Long form** (a mapping), when you need `cancel_on`:

```yaml
on_win:
  cancel_on: [deactivated, disabled]
  actions:
    - delay: "00:20:00"
    - action: notify.mobile_app_pixel_8
      data:
        message: "Still open!"
```

### 10.3 Variables available in hooks

| Variable | Content | Available in |
|---|---|---|
| `rule.id`, `rule.name`, `rule.priority` | the rule | all |
| `hook` | `activation`, `deactivation`, `win`, `lose`, `override`, `resume` | all |
| `entity_id` | the entity this run is about | entity-level hooks (empty string in rule-level hooks) |
| `targets` | list of the rule's target entity ids | all |
| `desired` | this rule's desired properties for `entity_id`, e.g. `desired.temperature` | entity-level hooks (empty in rule-level hooks) |
| `winner`, `previous_winner` | rule ids before/after the change (an override shows up as an internal id starting with `__phantom__`) | `on_win`, `on_lose` |
| `reason` | why it happened: `deactivated`, `disabled`, `outranked`, `overridden` | `on_lose`; `on_deactivation` (`deactivated` / `disabled`) |
| `override_properties` | what the user set the device to, e.g. `override_properties.temperature` | `on_override` |
| `confirmed` | `true` if this override was a confirmation (repeated within `confirm_within`, section 8.5), else `false` | `on_override` |
| `confirm_until` | ISO timestamp until which the change can be confirmed, when a confirmation window just opened; otherwise `null` | `on_resume` |

### 10.4 Automatic cancellation

A hook that is still running (typically waiting in a `delay` or `wait_for_trigger`) is **stopped automatically** when its opposite happens for the same rule (and the same entity, for entity-level hooks):

| Running hook | is stopped by |
|---|---|
| `on_win` | `on_lose` |
| `on_lose` | `on_win` |
| `on_activation` | `on_deactivation` |
| `on_deactivation` | `on_activation` |
| `on_override` | `on_resume` |
| `on_resume` | `on_override` |

This is on by default. Set `cancel_on: false` (long form) to let a hook always run to the end.

For `on_win` and `on_activation`, `cancel_on` can also be a **list of reasons**, so the hook is only stopped for those:

| Hook | Allowed reasons | Meaning |
|---|---|---|
| `on_win` | `deactivated` | the rule's conditions are no longer true |
| | `disabled` | the rule was switched off |
| | `outranked` | a higher-priority rule now wins this entity |
| | `overridden` | someone changed the device by hand |
| `on_activation` | `deactivated`, `disabled` | as above |

Example: `cancel_on: [deactivated, disabled]` keeps a reminder running even if someone overrides the device by hand, but stops it once the situation is over.

**Restart mode:** if the same hook fires again for the same rule and entity while a previous run is still going, the old run is stopped and a new one starts (like HA's `mode: restart`).

### 10.5 Guarantees and limits

- Hooks run in the background. A 20-minute `delay` never blocks or slows down the engine.
- Each run is logged in the entity's event log in the panel: started, finished, failed, cancelled (rule-level hooks appear on each of the rule's target entities). Errors also go to the HA log.
- If a hook changes a device HArules manages, that is recognised as HArules' own change, not as a manual override.
- In `dry_run` mode hooks are **not executed**, only logged.
- Hooks are validated with HA's own action schema when rules load and when you click **Save** in the panel editor. A rule with an invalid hook is still enforced; only the invalid hook is skipped (and reported).
- Restarting HA or saving/reloading rules does **not** re-fire hooks for rules whose state didn't change.
- A pending `delay` inside a running hook is lost when HA restarts (same as HA automations).
- Saving or reloading rules keeps running hooks running. Hooks of deleted rules are stopped.

### 10.6 Flagship example: "window still open" reminder

**Scenario:** bedroom window opens → a safety rule turns the bedroom heating off. If the window is still open 20 minutes later, send a notification. If it closes earlier, no notification.

```yaml
- id: bedroom_window_heating_off
  name: Bedroom window open → heating off
  priority: -10
  conditions:
    - condition: state
      entity_id: binary_sensor.bedroom_window
      state: "on"
  desired:
    climate.bedroom:
      hvac_mode: "off"
  on_win:
    - delay: "00:20:00"
    - action: notify.mobile_app_pixel_8
      data:
        title: "Bedroom window"
        message: >-
          The bedroom window has been open for 20 minutes.
          Heating in {{ area_name(entity_id) }} is off.
    - action: notify.signal_family
      data:
        message: "Bedroom window still open (20 min)."
```

**What happens:**

1. Window opens → rule activates → it wins `climate.bedroom` → heating off, `on_win` starts and waits.
2. Window closes after 5 min → rule deactivates → it loses `climate.bedroom` (`on_lose`, reason `deactivated`) → the waiting `on_win` is cancelled. No message.
3. Window stays open 20 min → notifications go out.

No helper, no extra automation, no timer entity.

### 10.7 Repeating reminder until the window is closed

```yaml
  on_win:
    - delay: "00:15:00"
    - repeat:
        while:
          - condition: state
            entity_id: binary_sensor.bedroom_window
            state: "on"
        sequence:
          - action: notify.mobile_app_pixel_8
            data:
              message: "Bedroom window still open, heating is off."
          - delay: "00:10:00"
```

**What happens:** first reminder after 15 min, then every 10 min. Closing the window cancels the whole run anyway (via `on_lose`), the `while` is just a second safety net.

### 10.8 Actionable notification with "Snooze"

```yaml
  on_win:
    - delay: "00:20:00"
    - repeat:
        while:
          - condition: state
            entity_id: binary_sensor.bedroom_window
            state: "on"
        sequence:
          - action: notify.mobile_app_pixel_8
            data:
              title: "Bedroom window open"
              message: "Heating is off. Close the window or snooze."
              data:
                actions:
                  - action: HARULES_BEDROOM_SNOOZE
                    title: "Snooze 1 h"
          - wait_for_trigger:
              - trigger: event
                event_type: mobile_app_notification_action
                event_data:
                  action: HARULES_BEDROOM_SNOOZE
            timeout: "00:15:00"
            continue_on_timeout: true
          - if:
              - condition: template
                value_template: "{{ wait.trigger is not none }}"
            then:
              - delay: "01:00:00"
```

**What happens:** you get a reminder every 15 minutes; tapping **Snooze 1 h** pauses it for an hour. Closing the window stops everything.

### 10.9 `on_lose` with `reason`

**Scenario:** the "away" heating rule tells you *why* it stopped controlling a thermostat.

```yaml
- id: away_heating_eco
  name: Away → heating eco
  priority: 10
  conditions:
    - condition: state
      entity_id: group.family
      state: not_home
  desired:
    climate.living_room:
      hvac_mode: heat
      temperature: 16
  on_lose:
    - choose:
        - conditions: "{{ reason == 'overridden' }}"
          sequence:
            - action: notify.mobile_app_pixel_8
              data:
                message: "Someone changed {{ entity_id }} by hand while everyone is away."
        - conditions: "{{ reason == 'outranked' }}"
          sequence:
            - action: logbook.log
              data:
                name: HArules
                message: "{{ rule.name }} handed {{ entity_id }} to {{ winner }}"
                entity_id: "{{ entity_id }}"
      default:
        - stop: "Deactivated or disabled, nothing to report"
```

### 10.10 Rule-level hooks: "vacation mode" announcement

```yaml
- id: vacation_mode
  name: Vacation mode
  priority: 5
  conditions:
    - condition: state
      entity_id: input_boolean.vacation_mode
      state: "on"
  desired:
    domain: climate
    labels: [heated_rooms]
    hvac_mode: heat
    temperature: 15
  on_activation:
    - action: notify.family
      data:
        message: >-
          Vacation mode is on. {{ targets | count }} thermostats set to 15 °C.
  on_deactivation:
    - if:
        - condition: template
          value_template: "{{ reason == 'deactivated' }}"
      then:
        - action: notify.family
          data:
            message: "Welcome home! Vacation mode is off."
```

**What happens:** one message when vacation mode starts, one when it ends, regardless of how many thermostats the label covers. Disabling the rule in the panel (`reason: disabled`) sends nothing.

### 10.11 `on_override` and `on_resume`

**Scenario:** log every manual change of the office heating, and tell you when HArules takes over again.

```yaml
- id: office_schedule
  name: Office heating schedule
  priority: 110
  conditions:
    - condition: time
      weekday: [mon, tue, wed, thu, fri]
      after: "07:00"
      before: "18:00"
  desired:
    climate.office:
      hvac_mode: heat
      temperature: 21
  override:
    timeout: "1h"
  on_override:
    - action: logbook.log
      data:
        name: HArules
        message: >-
          {{ state_attr(entity_id, 'friendly_name') }} changed by hand to
          {{ override_properties.temperature | default('?') }} °C
          (schedule wants {{ desired.temperature }} °C)
        entity_id: "{{ entity_id }}"
  on_resume:
    - action: notify.mobile_app_pixel_8
      data:
        message: "Office heating back on schedule ({{ desired.temperature }} °C)."
```

**What happens:** each manual change writes a logbook entry. When the 1 h override expires (or you clear it), `on_resume` notifies you. If someone changes it again before the hour is over, a still-running `on_resume` would be cancelled by the new `on_override`.

With `confirm_within` (section 8.5), `on_override` also gets `confirmed` and `on_resume` gets `confirm_until`; the bedroom thermostat example there uses both.

### 10.12 `on_activation` vs `on_win`: which one?

Use **`on_activation`** when you care about the *situation* ("vacation started", "storm detected"). Use **`on_win`** when you care about a *device actually being controlled by this rule*.

They differ when:

- **The rule has several targets.** `on_activation` runs once; `on_win` runs once per entity.
- **A higher-priority rule owns a target.** The rule can be active without winning that entity: `on_activation` runs, `on_win` does not (for that entity) until the other rule lets go.
- **Someone overrides a device.** The rule stays active (no `on_deactivation`), but loses the entity (`on_lose`, reason `overridden`). When the override ends, it wins again (`on_resume` and `on_win` fire).

**Concrete example:**

```yaml
- id: evening_lights
  name: Evening lights
  priority: 150
  conditions:
    - condition: state
      entity_id: sun.sun
      state: below_horizon
  desired:
    light.living_room:
      state: "on"
    light.kitchen:
      state: "on"
    light.tv_backlight:
      state: "on"
  on_activation:
    - action: logbook.log
      data:
        name: HArules
        message: "Evening started"
  on_win:
    - action: logbook.log
      data:
        name: HArules
        message: "Evening lights now control {{ entity_id }}"

- id: movie_mode
  name: Movie mode
  priority: 20
  conditions:
    - condition: state
      entity_id: input_boolean.movie_mode
      state: "on"
  desired:
    light.tv_backlight:
      state: "off"
```

At sunset with movie mode on: "Evening started" is logged once; "now control …" is logged for `light.living_room` and `light.kitchen` only. When movie mode ends, `on_win` runs for `light.tv_backlight`; `on_activation` does not run again.

---

## 11. The panel

The **Rules** entry in the sidebar (admins only) has two tabs (Entities, Rules), detail pages for entities and rules, and the rule editor.

### Entities tab

Every managed entity with its current state, status (`ok`, `diverged`, `overridden`, …), winning rule, last change and override countdown. Click an entity to open its detail page.

### Entity detail page (`/harules/entity/<entity_id>`)

- **Current decision:** status, winning rule (and since when), rules that are *also active* but lose, rules *suppressed by override*, and a Desired / Actual table per property (mismatches highlighted).
- **Manual override active** (only when there is one): what is being held, which rule is overridden, since when, expiry, and **Confirmed: yes** for a confirmed override (section 8.5).
  - **+10 min**, **+1 h**, or a custom amount in min / h extend any *timed* override (one with a `timeout`, confirmed or not). Overrides without a timeout can't be extended.
  - **Clear override** ends it immediately; the winning rule is enforced right away.
- **Rules for this entity:** every rule that targets it, with priority, state (winning / active · not winning / inactive / disabled) and conditions.
- **Winner history:** a timeline (6 h / 24 h / 7 d) of which rule controlled the entity.
- **Event log:** winner and status changes, overrides created / confirmed / extended / cleared / expired (when a confirmation window opens, the expiry entry says "Repeat the change until … to confirm it"), hook runs, and (with **Show service calls**) every service call HArules made, failed, or would have made in dry-run. Kept for 7 days (max. 300 events per entity) and survives restarts.

### Status line in Home Assistant's entity dialog

When you open an entity HArules controls anywhere in Home Assistant (dashboard tile, entity list, map …), its dialog shows one HArules line at the top (admins only):

- **Controlled by** *rule name* — the rule currently in charge, with its priority;
- **Manual override** — until when, whether it is confirmed, which rule it overrides, and a **Clear** button that hands the entity back to the rules right away;
- **HArules: no rule active** — HArules controls the entity, but no rule applies at the moment.

Tap the line to jump to the entity's HArules page (the dialog closes). It updates live while the dialog is open. Turn it off with the setting `more_info_status: false` (YAML) or in *Configure*.

**Don't see the line?** Home Assistant loads it only when the page loads. After setting up or updating HArules, or after turning the setting back on, reload the browser page — in the companion app, close the app completely and reopen it (or *Settings → Companion app → Debugging → Reset frontend cache*). It is also shown only to admins and only for entities HArules controls.

### Rules tab

All rules with priority, active/inactive, "status since", targets and the **Enabled** toggle. The ⋮ menu offers **Details**, **Edit** and **Delete**; **+ Add rule** opens the editor for a new rule. Below the list, **Active overrides** shows all current overrides with their expiry and a **Clear** button.

### Rule detail page (`/harules/rule/<rule_id>`)

The rule's definition, current winner status, and its target entities with their state. **Edit** opens the rule editor.

### Rule editor (`/harules/edit/<rule_id>`, `/harules/new`)

A full page like Home Assistant's automation editor, built from HA's own components:

- **Rule:** name, id, priority (or **Fallback rule** for `.inf`), enabled, clear overrides on activation. For a new rule the id follows the name; new rules are saved into `rules.yaml`.
- **Which rules are editable:** like Home Assistant's `automations.yaml`, only rules stored in `rules.yaml` can be edited and deleted here. Rules in other files open read-only, with a **Duplicate** button that creates an editable copy (new id and priority) in `rules.yaml`.
- **Conditions:** HA's condition editor. Conditions that use HArules timing (`activation` / `deactivation`) are shown as YAML inside their row; `days_of_month` on a time condition is listed below the editor. If a change ever removes such a setting from a condition you kept, the editor warns and offers **Undo**.
- **Desired state:** pick entities (only the 15 supported domains), or switch to **All entities with labels**. Each entity shows the properties HArules can set for its domain, with HA's own control for that value (e.g. the brightness slider of `light.turn_on`, the entity's own HVAC modes); numeric properties have an optional tolerance.
- **Manual overrides:** the three durations with HA's duration picker.
- **Hooks:** HA's action editor for each hook, plus when a running hook is stopped.
- The code icon in the header switches to **YAML**; both views edit the same rule.

Every change is checked in the background with exactly the checks **Save** runs (the loader's validation, hooks with HA's own action schema, unique id, and priority unique across *all* files); problems are shown at the top. **Save** writes the file and reloads the rules; nothing is written while a check fails. The trash icon deletes the rule.

If Home Assistant's editor components can't be loaded (e.g. after a HA update changed them), the editor falls back to plain YAML.

**Unsaved changes** are handled like in Home Assistant's automation editor: leaving the editor (back arrow, tabs, links, the browser's back / forward buttons) asks *Save changes?* with **Save**, **Discard** or **Cancel**; closing or reloading the browser tab shows the browser's warning; and while you have unsaved changes Home Assistant doesn't reload the page for a new frontend version. Invalid YAML that hasn't been applied counts as unsaved. One limit: leaving the HArules panel through Home Assistant's sidebar can't be intercepted by a custom panel.

Note: saving from the editor rewrites `rules.yaml`, so **YAML comments in that file are lost** (as in Home Assistant's `automations.yaml`). Keep hand-written rules with comments in other files — the editor never writes to them — and call `rules.reload` after editing them.

---

## 12. Using HArules from regular automations

### 12.1 Diagnostic sensors

For every entity HArules tracks there is a sensor named `sensor.harules_<entity_id with . replaced by _>`, e.g. `sensor.harules_climate_bedroom`.

**State** = HArules status:

| State | Meaning |
|---|---|
| `ok` | device matches the winning rule |
| `diverged` | device differs; HArules is (or will be) correcting it |
| `overridden` | a manual override is in charge |
| `no_rule` | no active rule targets it |
| `unavailable` | the device is unavailable |

**Attributes:**

| Attribute | Example |
|---|---|
| `winner_rule` | `bedroom_window_heating_off` |
| `winner_priority` | `-10` |
| `is_phantom_winner` | `true` when a manual override wins |
| `also_active` | `[{rule_id: bedroom_night, priority: 100}]` |
| `phantom_overrides` | rules suppressed by the override |
| `override_status` | `none`, `overridden` |
| `override_expires_at` | ISO timestamp, or `null` for permanent / no override |
| `desired` | `{hvac_mode: "off"}` |
| `actual` | `{hvac_mode: "heat"}` |

Every entity that appears in some rule's `desired:` gets a sensor. Sensors are added and removed automatically when rules are saved or reloaded. Entities used only in conditions get no sensor. When none of an entity's rules is active, the sensor shows `no_rule` and `winner_rule` is empty.

There is also `sensor.harules_engine` (state `running`) with `rule_count`, `active_rule_count` and `phantom_count` (number of active overrides).

### 12.2 Automation alternative to a hook

The "window open for 20 minutes" reminder from 10.6, as a plain automation:

```yaml
automation:
  - alias: "Bedroom window open 20 min → remind"
    triggers:
      - trigger: state
        entity_id: sensor.harules_climate_bedroom
        attribute: winner_rule
        to: bedroom_window_heating_off
        for: "00:20:00"
    conditions:
      - condition: state
        entity_id: binary_sensor.bedroom_window
        state: "on"
    actions:
      - action: notify.mobile_app_pixel_8
        data:
          message: "Bedroom window open for 20 minutes, heating is off."
```

**Trade-offs:**

| | Hook (`on_win`) | Automation on the sensor |
|---|---|---|
| Lives next to the rule | yes | no, separate file/UI |
| Auto-cancel when the situation ends | built in, per entity | via `for:` (resets when the attribute changes) |
| Knows *why* (`reason`, `override_properties`, `desired`) | yes | no |
| HA automation traces and editor | no (event log in the HArules panel instead) | yes |
| Works in `dry_run` | logged only | runs normally |
| Survives HA restart mid-wait | no | no (`for:` restarts too) |

Keep the extra condition (window still open) in the automation; it makes it robust against edge cases such as the rule being disabled.

### 12.3 Other automation hooks into HArules

- **Conditions on the sensor:** "only notify if HArules isn't already handling it":

  ```yaml
  conditions:
    - condition: state
      entity_id: sensor.harules_climate_living_room
      attribute: override_status
      state: "none"
  ```

- **Templates:** `{{ state_attr('sensor.harules_climate_bedroom', 'winner_rule') }}`.
- **`harules_state_changed` event:** fired after every evaluation cycle (no event data). Useful to refresh dashboards or template sensors; too frequent to drive logic on its own.
- **`rules.reload` service:** re-reads all rule files, and the `rules:` block in `configuration.yaml` (if any; changed settings reload the integration). Also available as *Developer tools → YAML → HArules*. Call it after editing files by hand, or from a script:

  ```yaml
  - action: rules.reload
  ```

- **`rules.cancel_override` service:** hands entities back to their rules (clears their overrides, enforces the winner). See [§8.2](#82-when-an-override-ends).

---

## 13. Recipes

Complete multi-rule setups. Put each in its own file (e.g. `/config/rules/heating.yaml`), starting with `version: 2` and `rules:`.

### 13.1 Heating: schedule + window safety + manual override with timeout + away

```yaml
version: 2
rules:
  - id: heating_window_open_living
    name: Living room window open → heating off
    priority: -20
    conditions:
      - condition: state
        entity_id: binary_sensor.living_room_window
        state: "on"
        activation:
          offset: "1min"
        deactivation:
          unavailable_after: "2h"
    desired:
      climate.living_room:
        hvac_mode: "off"
    override:
      timeout: "10min"
    on_win:
      - delay: "00:30:00"
      - action: notify.mobile_app_pixel_8
        data:
          message: "Living room window open for 30 min."

  - id: heating_away
    name: Away → eco
    priority: 10
    cancel_overrides_on_activate: true
    conditions:
      - condition: state
        entity_id: group.family
        state: not_home
        activation:
          offset: "30min"
    desired:
      domain: climate
      labels: [heated_rooms]
      hvac_mode: heat
      temperature: 16

  - id: heating_night
    name: Night setback
    priority: 200
    conditions:
      - condition: time
        after: "22:30"
        before: "06:00"
    desired:
      domain: climate
      labels: [heated_rooms]
      hvac_mode: heat
      temperature: 17

  - id: heating_comfort
    name: Comfort default
    priority: .inf
    desired:
      domain: climate
      labels: [heated_rooms]
      hvac_mode: heat
      temperature:
        value: 21
        tolerance: 0.5
    override:
      timeout: "2h"
```

**How it plays out:** all thermostats labelled `heated_rooms` (including `climate.living_room`) get 21 °C by default; 17 °C at night; 16 °C once everyone has been gone for 30 min (and any manual tweaks are wiped when that starts). A living room window open for over a minute turns that room off; a manual change against that lasts only 10 min. Manual changes during the day last 2 h.

### 13.2 Shutters: sun protection + storm safety + night + default open

```yaml
version: 2
rules:
  - id: shutters_storm
    name: Storm → all shutters up
    priority: -50
    conditions:
      - condition: numeric_state
        entity_id: sensor.wind_gust_speed
        above: 55
        deactivation:
          below: 35
          offset: "20min"
    desired:
      domain: cover
      labels: [shutters_outdoor]
      position: 100
    override:
      timeout: "30s"
    on_activation:
      - action: notify.family
        data:
          message: "Storm protection: shutters are up."

  - id: shutters_night
    name: Night → shutters closed
    priority: 50
    conditions:
      - condition: state
        entity_id: sun.sun
        state: below_horizon
        deactivation:
          offset: "-20min"     # open again 20 min before sunrise
    desired:
      domain: cover
      labels: [shutters_outdoor]
      position: 0
    # no override: block → a manual change is kept until the rule deactivates

  - id: shutters_sun_protection_south
    name: Sun protection south
    priority: 80
    conditions:
      - condition: numeric_state
        entity_id: sun.sun
        attribute: azimuth
        above: 120
        below: 250
      - condition: numeric_state
        entity_id: sun.sun
        attribute: elevation
        above: 15
      - condition: numeric_state
        entity_id: sensor.outdoor_temperature
        above: 24
        deactivation:
          below: 21
          offset: "30min"
    desired:
      domain: cover
      labels: [shutters_outdoor, south]
      position:
        value: 25
        tolerance: 3
    override:
      timeout: "5min"                  # a single manual change is undone after 5 min
      confirm_within: "2min"           # move them again within 2 min after that …
      timeout_after_confirmed: "3h"    # … and they stay as you set them for 3 h

  - id: shutters_default_open
    name: Shutters open by default
    priority: .inf
    desired:
      domain: cover
      labels: [shutters_outdoor]
      position:
        value: 100
        tolerance: 3
    override:
      timeout: "2h"
```

**How it plays out:** storm beats everything and fights manual changes within 30 s. At night all shutters close and stay as you leave them until 20 min before sunrise. On hot afternoons the south shutters go to 25 %; if you move them, they go back after 5 min, unless you move them again within 2 min after that — then they stay as you set them for 3 h. Otherwise open.

### 13.3 Lights: presence + night mode + default off

```yaml
version: 2
rules:
  - id: hallway_night_dim
    name: Hallway night → dim on motion
    priority: 40
    conditions:
      - condition: time
        after: "23:00"
        before: "06:00"
      - condition: state
        entity_id: binary_sensor.hallway_motion
        state: "on"
        deactivation:
          offset: "2min"
    desired:
      light.hallway:
        state: "on"
        brightness: 20

  - id: hallway_evening_motion
    name: Hallway evening → bright on motion
    priority: 60
    conditions:
      - condition: state
        entity_id: sun.sun
        state: below_horizon
      - condition: state
        entity_id: binary_sensor.hallway_motion
        state: "on"
        deactivation:
          offset: "5min"
    desired:
      light.hallway:
        state: "on"
        brightness: 200

  - id: lights_default_off
    name: Managed lights off by default
    priority: .inf
    desired:
      domain: light
      labels: [auto_off]
      state: "off"
    override:
      timeout: "30min"
```

**How it plays out:** give `light.hallway` (and every other light that should switch off on its own) the label `auto_off`. At night, motion gives a dim light for 2 min after the last motion; in the evening a bright one for 5 min; then the `.inf` rule turns it off. If someone switches a labelled light on by hand when no rule needs it, it goes off again after 30 min.

### 13.4 Vacation mode with labels and hooks

```yaml
version: 2
rules:
  - id: vacation_heating
    name: Vacation → heating 15 °C
    priority: 5
    cancel_overrides_on_activate: true
    conditions:
      - condition: state
        entity_id: input_boolean.vacation_mode
        state: "on"
    desired:
      domain: climate
      labels: [heated_rooms]
      hvac_mode: heat
      temperature: 15
    override:
      timeout: "30min"
    on_activation:
      - action: notify.family
        data:
          message: "Vacation mode on: heating at 15 °C, alarm armed."
    on_override:
      - action: notify.mobile_app_pixel_8
        data:
          message: "{{ entity_id }} was changed by hand during vacation!"

  - id: vacation_alarm
    name: Vacation → alarm armed
    priority: 6
    conditions:
      - condition: state
        entity_id: input_boolean.vacation_mode
        state: "on"
    desired:
      alarm_control_panel.home:
        state: armed_vacation

  - id: vacation_mode_from_calendar
    name: Trip in calendar → vacation mode on
    priority: 4
    conditions:
      - condition: state
        entity_id: calendar.family_trips
        state: "on"
        deactivation:
          offset: "-3h"       # end 3 h before the trip's end time
    desired:
      input_boolean.vacation_mode:
        state: "on"

  - id: vacation_mode_default_off
    name: Vacation mode off by default
    priority: .inf
    desired:
      input_boolean.vacation_mode:
        state: "off"
```

**How it plays out:** during a trip in the calendar, `vacation_mode` is switched on. 3 hours before the trip's end time the calendar rule lets go, the `.inf` rule switches `vacation_mode` off, the heating rule deactivates and the normal schedule warms the house before you arrive. You can still switch vacation mode on by hand outside trips: that is a manual override of the `.inf` rule and lasts until you switch it off again.

Note: rules may *control* an entity that *other* rules use as a condition; only the same rule can't do both. The look-ahead needs timed calendar events; for all-day events the rule simply ends when the event ends.

### 13.5 CO₂ ventilation with hysteresis

```yaml
version: 2
rules:
  - id: office_co2_ventilation
    name: Office CO₂ → ventilate
    priority: -30
    conditions:
      - condition: numeric_state
        entity_id: sensor.office_co2
        above: 1000
        deactivation:
          below: 700
          offset: "5min"
          unavailable_after: "30min"
    desired:
      fan.office_ventilation:
        state: "on"
        percentage: 100
    override:
      timeout: "2min"
      confirm_within: "2min"
      timeout_after_confirmed: "1h"
    on_override:
      - if:
          - condition: template
            value_template: "{{ confirmed }}"
        then:
          - action: notify.mobile_app_pixel_8
            data:
              message: "Ventilation override accepted for 1 h."

  - id: office_ventilation_base
    name: Office ventilation base level
    priority: .inf
    desired:
      fan.office_ventilation:
        state: "on"
        percentage:
          value: 30
          tolerance: 5
```

### 13.6 Bathroom fan after a shower

```yaml
version: 2
rules:
  - id: bathroom_fan_humidity
    name: Bathroom humid → fan on
    priority: 70
    conditions:
      - condition: numeric_state
        entity_id: sensor.bathroom_humidity
        above: 70
        deactivation:
          below: 60
          offset: "10min"
    desired:
      switch.bathroom_fan:
        state: "on"

  - id: bathroom_fan_default
    name: Bathroom fan off
    priority: .inf
    desired:
      switch.bathroom_fan:
        state: "off"
    override:
      timeout: "20min"
```

### 13.7 Quiet hours for speakers

```yaml
version: 2
rules:
  - id: quiet_hours_volume
    name: Quiet hours → speakers low
    priority: 90
    conditions:
      - condition: or
        conditions:
          - condition: time
            after: "21:30"
          - condition: time
            before: "07:00"
    desired:
      domain: media_player
      labels: [speakers]
      volume_level:
        value: 0.2
        tolerance: 0.05
    override:
      timeout: "45min"
```

The `condition: or` with two time conditions is an alternative to a single cross-midnight `after`/`before` block; both work.

### 13.8 Front door: lock when everyone has left

```yaml
version: 2
rules:
  - id: front_door_lock_away
    name: Everyone away → lock front door
    priority: -5
    conditions:
      - condition: state
        entity_id: group.family
        state: not_home
        activation:
          offset: "5min"
    desired:
      lock.front_door:
        state: locked
    override:
      timeout: "15min"
    on_override:
      - action: notify.family
        data:
          message: "Front door was unlocked while everyone is away. Re-locking in 15 min."
```

---

## 14. Troubleshooting and FAQ

### "My rule doesn't apply"

Check in this order:

1. **Did the file load?** Look at **Settings → System → Repairs**: HArules raises a repair for rule files that could not be loaded, invalid parts of rules (hooks, conditions HA rejected) and conflicts across files, and clears it once a reload is clean. The HA log has the same messages (`harules: error loading <file>`). One error skips the whole file. Common causes: unknown key, missing `version: 2`, a property value that doesn't fit (e.g. `state: onn`), `condition: trigger`, HArules timing on a condition HA evaluates (section 5.8), duplicate priority within the file, a condition entity also used in `desired:`, priority `0`.
2. **Is the rule active?** Rules tab: active / inactive. If inactive, check the conditions. Common causes: unquoted `on` / `off`, a condition entity that is `unavailable` (makes the rule inactive), `state:` combined with `attribute:` (compares the attribute, not the main state), several `entity_id`s without `match: any` (all must match), a condition left at `enabled: false`, a time window with `weekday` crossing midnight.
3. **Is it winning?** On the entity detail page, see whether it's listed as *active · not winning*: a lower priority number, a safety rule, or a manual override (priority 0) is in front of it. Manual overrides beat every normal rule; use `cancel_overrides_on_activate` or clear the override.
4. **Is it disabled?** In YAML or via the panel toggle (which survives reloads).
5. **Is `dry_run` on?** The event log then says "Dry-run: would call …".
6. **Does the device accept the property?** Only the properties in section 4.2 are supported. A failing service call shows "Failed to call …" in the event log.
7. **Two `.inf` rules on the same entity?** Both are ignored (section 7.4).

### "Why was an override created?"

The entity changed, HArules didn't cause it, and it differed from the winner. Typical non-human causes:

- a device that reports back a slightly different value (thermostat rounding, shutter stopping at 98 %): add a `tolerance`,
- another HA automation or integration changing the device: let HArules own the device, or move that logic into a rule,
- a device that "snaps back" after a power cycle.

The event log shows "Manual change detected — override created" with the values that were recorded and which rule was overridden.

### "Duplicate priority" error

Every non-`.inf` rule needs its own priority. Use decimals (`25.5`) to squeeze a rule in between.

### "It took a few minutes to switch"

Activation/deactivation offsets and look-ahead windows are checked when HArules evaluates: on state changes of watched entities, at time-condition boundaries, at override expiry, and at least every 5 minutes. See 6.6.

### "After saving a rule, a hold / delay started over"

Activation and deactivation timers restart after a restart or a rule reload. Overrides, disabled flags, event history and running hooks are preserved.

### "My YAML comments are gone"

The panel editor only writes `rules.yaml` (and rewrites it on save). Keep hand-written rules with comments in other files — they are read-only in the editor — and reload with `rules.reload`.

### "Can a rule make a condition true?"

No. Conditions are read-only. If you want "turn on the fan when the switch is on", the switch belongs in `conditions:` and the fan in `desired:`.

### Reading the entity event log

Open the entity from the Entities tab. Read it bottom-up as a story: who won, status changes, overrides, hook runs (started / finished / failed / cancelled). Tick **Show service calls** to see each call HArules made, including failed ones and "entity unavailable, skipped".

### Diagnostics download

*Settings → Devices & services → HArules → ⋮ → Download diagnostics* saves a JSON file with the effective settings, every rule file as written, the loaded rules with their status, the winner per entity and the active overrides. Alarm and lock codes are replaced by `**REDACTED**`. Attach it when you report a problem.

### Debug logging

```yaml
logger:
  default: warning
  logs:
    custom_components.rules: debug
```

Or on the integration page: **⋮ → Enable debug logging**. Debug output explains every cycle: which rules are active, which overrides were created or suppressed (and why), and which calls were made.

---

## 15. Reference tables

### Durations

Used by `timeout`, `confirm_within`, `timeout_after_confirmed`, `offset`, `unavailable_after`, `for`. Always quote them. All are checked when the file loads (`"fortnight"` or a negative value is a load error; only `offset` may be negative). A bare number counts as seconds; note that YAML reads an unquoted `1:30:00` as the number 5400, which is then taken as 5400 s.

| Format | Examples |
|---|---|
| number + unit | `"30s"`, `"30sec"`, `"2m"`, `"2min"`, `"1.5h"`, `"1hr"`, `"1hrs"`, `"1d"`, `"1day"`, `"2days"`, `"2 min"` |
| `HH:MM` or `HH:MM:SS` | `"0:05"` (5 min), `"00:20:00"`, `"1:30:00"` |
| sign (offsets only) | `"-30min"`, `"+10min"` |
| HA mapping (`days`, `hours`, `minutes`, `seconds`, `milliseconds`) | `{minutes: 5}`, `{hours: 1, minutes: 30}` |

Decimals only work in the unit form.

### Rule keys

| Key | Required | Type | Section |
|---|---|---|---|
| `id` | yes | string | 3 |
| `name` | yes | string | 3 |
| `priority` | yes | number or `.inf`, not `0` | 7 |
| `desired` | yes | mapping | 4 |
| `enabled` | no | bool, default `true` | 9 |
| `conditions` | no | list of HA conditions (AND) | 5 |
| `cancel_overrides_on_activate` | no | bool, default `false` | 8.7 |
| `override` | no | mapping | 8 |
| `on_activation`, `on_deactivation`, `on_win`, `on_lose`, `on_override`, `on_resume` | no | action list or `{actions, cancel_on}` | 10 |

### Condition keys

Every condition may also have `alias`, `note` (free text) and `enabled` (bool, default `true`).

| Condition | Key | Notes |
|---|---|---|
| `state` | `entity_id` | required; one id, a list, or comma-separated |
| | `state` | required; string / number, or a list (any matches) |
| | `attribute` | compare this attribute instead of the main state |
| | `match` | `all` (default) or `any`, for several entities |
| | `for` | duration; same as `activation.offset` (not both) |
| | `activation`, `deactivation` | HArules extras, section 6 |
| `numeric_state` | `entity_id` | required; one id, a list, or comma-separated (all must match) |
| | `above`, `below` | numeric, strict; a number or an entity id; at least one required |
| | `attribute` | read this attribute instead of the main state |
| | `activation`, `deactivation` | HArules extras, section 6 |
| `time` | `after`, `before` | `"HH:MM"` |
| | `weekday` | list or single |
| | `days_of_month` | HArules extra; list or single, negative = from end |
| `and`, `or`, `not` | `conditions` | required, a list; `not` = none of them is true |

A `time` condition needs at least one of its keys. `activation` takes `offset`, `anticipation_event`; `deactivation` takes `below`, `above`, `offset`, `unavailable_after`, `anticipation_event`.

### Override keys

| Key | Requires | Notes |
|---|---|---|
| `timeout` | — | hold time of a manual change; omitted → until the rule stops being active; `"0s"` → put back on the next cycle |
| `confirm_within` | `timeout` | window after HArules put the device back in which repeating the change confirms it |
| `timeout_after_confirmed` | `confirm_within` | hold time of a confirmed override; omitted → until the rule stops being active |
