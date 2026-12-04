# HArules — Rule examples

A growing collection of real-world rule patterns.

---

## Night setback for climate (label target, overnight time window)

Turn all thermostats with the label `night_setback` down to 16 °C between 22:00 and 06:30.

```yaml
id: night_setback
name: Night setback — 16 °C
priority: 30

conditions:
  - condition: or
    conditions:
      - condition: time
        after: "22:00"
      - condition: time
        before: "06:30"

desired:
  domain: climate
  labels:
    - night_setback
  hvac_mode: heat
  temperature: 16
```

A single `condition: time` with `after: "22:00"` and `before: "06:30"` works just as well:
when `after` is later than `before`, the window crosses midnight. Two time conditions in a
`condition: or` are only needed when you also restrict by `weekday`, because `weekday` is checked against
the current day (02:00 already belongs to the next day).

If your thermostats should stay in whatever mode they are already in (e.g. `auto` on a
heat-pump), omit `hvac_mode` and only set `temperature: 16`.

**Typical priority stack for climate:**

| Priority | Rule |
|---|---|
| `10` | Away mode (all climate off) |
| `20` | Guest / comfort override |
| `30` | Night setback ← this rule |
| `.inf` | Daytime default temperature |

---

## Window open → heating off (simple state condition)

```yaml
id: window_open_heating_off
name: Window open → heating off
priority: 10

conditions:
  - condition: state
    entity_id: binary_sensor.living_room_window
    state: "on"

desired:
  climate.living_room:
    hvac_mode: "off"
```

Add `for: "5min"` (or the equivalent `activation: { offset: "5min" }`) to the condition to
avoid toggling when the window is only briefly opened (the window must stay open for 5 minutes
before the rule activates; see [how-to section 6.1](how-to.md#61-ignore-brief-changes-positive-activation-offset)).

To react to any of several windows, list them and add `match: any`:

```yaml
conditions:
  - condition: state
    entity_id:
      - binary_sensor.living_room_window
      - binary_sensor.living_room_door
    state: "on"
    match: any
```

To re-enforce after a manual override (e.g. someone turns the heating back on
while the window is still open), add an `override:` block:

```yaml
  override:
    timeout: "10s"
```

To let someone keep the heating on deliberately, add a confirmation: switching it on
again within 1 min after HArules switched it off keeps it on for 30 min
(see [how-to section 8.5](how-to.md#85-confirming-an-override-confirm_within)):

```yaml
  override:
    timeout: "10s"
    confirm_within: "1min"
    timeout_after_confirmed: "30min"
```

Duration strings accepted: `10s`, `30s`, `2min`, `1h`, `0:00:10` (quote them in YAML).

---

## All shutters up by default (infinity / label rule)

```yaml
id: shutters_up_default
name: All shutters up by default
priority: .inf

desired:
  domain: cover
  labels:
    - shutters_outdoor
  position: 100
```

`.inf` rules have no `conditions:` and act as an always-active floor.
Any finite-priority rule (e.g. solar protection at priority 10) wins over it.

---

## Rule templates (`for_each`)

A complete rule file for a house where safety rules repeat per room and per door. Each
template below is written once; the comments say which rules HArules generates from it.
The house: areas `kitchen`, `dining_room` (open plan with the kitchen), `living_room`,
`office`, `bathroom`; the areas with windows that should switch the heating off carry the
label `window_heating`; the door sensors are template binary sensors with an attribute
`cover:` naming the shutter in front of the door.

```yaml
version: 2

area_groups:
  kitchen_dining: {name: Kitchen & dining, areas: [kitchen, dining_room]}

rules:
  # Generates one rule per labelled room — and one for kitchen + dining room together:
  #   heating_off_window_open__kitchen_dining   any window in kitchen or dining room → both thermostats off
  #   heating_off_window_open__office           office windows → office thermostat off
  #   …
  - id: heating_off_window_open
    name: Heating off – window open
    priority: -50
    for_each:
      area_group: {label_id: window_heating}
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

  # Generates one rule per shutter that a door names in its `cover:` attribute:
  #   shutter_up_door_open__cover_terrace       terrace door open → terrace shutter up
  #   shutter_up_door_open__cover_office        either balcony door open → office shutter up
  - id: shutter_up_door_open
    name: Shutter up while a door is open
    priority: -40
    for_each: {entity: {domain: cover}}
    conditions:
      - condition: state
        entity_id: {domain: binary_sensor, device_class: door, attribute: {cover: this}}
        state: "on"
        match: any
    desired:
      target: {entity_id: this, domain: cover}
      state: open

  # Generates one rule per room with a thermostat, each reading the room's own
  # "heating allowed" sensor (binary_sensor.heating_kitchen, binary_sensor.heating_office, …):
  - id: heating_blocked
    name: Heating blocked
    priority: 49
    for_each: area
    conditions:
      - condition: state
        entity_id: binary_sensor.heating_[[area_id]]
        state: "off"
    desired:
      target: {area_id: this, domain: climate}
      hvac_mode: "off"

  # Generates one rule per ZHA device that has both a battery sensor and a climate entity:
  #   thermostat_off_battery_low__<device id>   (shown as "Thermostat off on low battery (<device name>)")
  - id: thermostat_off_battery_low
    name: Thermostat off on low battery
    priority: 30
    for_each: {device: {integration: zha}}
    conditions:
      - condition: numeric_state
        entity_id: {device_id: this, device_class: battery}
        below: 10
    desired:
      target: {device_id: this, domain: climate}
      hvac_mode: "off"
```

In the panel each template is one row (*for each room · 5*); expand it to see the
generated rules and switch single ones off. A new thermostat, a new labelled room or a
changed `cover:` attribute is picked up without editing the file.
