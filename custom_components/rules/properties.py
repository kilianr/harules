"""Desired-state property registry — one source of truth per actuatable domain.

For every domain with an adapter it lists the properties a rule may set in
``desired:``.  Used by the loader (unknown properties are a load error) and by
the visual editor (``rules/editor_schema``), which builds each property's
input from Home Assistant's own service description: ``service`` + ``field``
name the service field whose selector HA's UI uses for the same value.

Keys per property:
    service / field     HA service field that sets the value (selector source)
    numeric             value is a number; ``tolerance`` may be given
    options             fixed list of allowed values (state-like properties)
    options_attribute   entity attribute listing the allowed values, preferred
                        over ``options`` when the entity is known
    write_only          never read back or shown (alarm ``code``)

Keep in sync with ``adapters/`` — tests check every adapter's properties.
"""
from __future__ import annotations

from typing import Any

_ON_OFF = ["on", "off"]


def _state(options: list[str]) -> dict[str, Any]:
    return {"options": options}


def _num(service: str, field: str) -> dict[str, Any]:
    return {"service": service, "field": field, "numeric": True}


DOMAIN_PROPERTIES: dict[str, dict[str, dict[str, Any]]] = {
    "light": {
        "state": _state(_ON_OFF),
        "brightness": _num("light.turn_on", "brightness"),
        "color_temp_kelvin": _num("light.turn_on", "color_temp_kelvin"),
    },
    "switch": {"state": _state(_ON_OFF)},
    "input_boolean": {"state": _state(_ON_OFF)},
    "cover": {
        "state": _state(["open", "closed", "stopped"]),
        "position": _num("cover.set_cover_position", "position"),
        "tilt_position": _num("cover.set_cover_tilt_position", "tilt_position"),
    },
    "climate": {
        "hvac_mode": {"service": "climate.set_hvac_mode", "field": "hvac_mode",
                      "options_attribute": "hvac_modes",
                      "options": ["off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"]},
        "temperature": _num("climate.set_temperature", "temperature"),
    },
    "fan": {
        "state": _state(_ON_OFF),
        "percentage": _num("fan.set_percentage", "percentage"),
    },
    "lock": {"state": _state(["locked", "unlocked"])},
    "valve": {
        "state": _state(["open", "closed"]),
        "position": _num("valve.set_valve_position", "position"),
    },
    "humidifier": {
        "state": _state(_ON_OFF),
        "humidity": _num("humidifier.set_humidity", "humidity"),
    },
    "media_player": {
        "state": _state(["on", "off", "idle", "standby", "playing", "paused"]),
        "volume_level": _num("media_player.volume_set", "volume_level"),
    },
    "alarm_control_panel": {
        "state": _state(["disarmed", "armed_home", "armed_away", "armed_night",
                         "armed_vacation", "armed_custom_bypass"]),
        "code": {"service": "alarm_control_panel.alarm_disarm", "field": "code",
                 "write_only": True},
    },
    "input_number": {"value": _num("input_number.set_value", "value")},
    "number": {"value": _num("number.set_value", "value")},
    "input_select": {"option": {"service": "input_select.select_option", "field": "option",
                                "options_attribute": "options"}},
    "select": {"option": {"service": "select.select_option", "field": "option",
                          "options_attribute": "options"}},
}


# Device states that already fulfil a desired state: a media player that plays
# is "on", a cover that is opening is on its way to "open".  Without this the
# engine re-sends the command on every cycle and reports "diverged".
_ON_LIKE = frozenset({"on", "idle", "standby", "playing", "paused", "buffering"})
_ON_LIKE_DESIRED = frozenset({"on", "idle", "standby"})
_TRANSITIONAL = {
    "open": "opening", "closed": "closing", "locked": "locking", "unlocked": "unlocking",
}


def state_satisfies(desired: object, actual: object) -> bool:
    """True if the device's ``actual`` state fulfils the ``desired`` state."""
    if actual is None:
        return False
    desired, actual = str(desired), str(actual)
    if desired == actual:
        return True
    if desired in _ON_LIKE_DESIRED and actual in _ON_LIKE:
        return True  # media_player: playing / paused / idle are all "on"
    if _TRANSITIONAL.get(desired) == actual:
        return True  # cover, valve, lock: already moving there
    return desired.startswith("armed_") and actual == "arming"  # alarm panel


def supported_properties(domain: str) -> list[str]:
    """Property names a rule may set for entities of ``domain``."""
    return list(DOMAIN_PROPERTIES.get(domain, {}))
