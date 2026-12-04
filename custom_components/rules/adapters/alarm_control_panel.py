"""Alarm control panel adapter.

Supported properties:
  state  → arm/disarm service call matching the desired arm mode
  code   → passed through to the service call when provided

State → service mappings:
  "disarmed"       → alarm_control_panel.alarm_disarm
  "armed_home"     → alarm_control_panel.alarm_arm_home
  "armed_away"     → alarm_control_panel.alarm_arm_away
  "armed_night"    → alarm_control_panel.alarm_arm_night
  "armed_vacation" → alarm_control_panel.alarm_arm_vacation
  "armed_custom_bypass" → alarm_control_panel.alarm_arm_custom_bypass
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot
from ..properties import state_satisfies

_STATE_SERVICE: dict[str, str] = {
    "disarmed":            "alarm_control_panel.alarm_disarm",
    "armed_home":          "alarm_control_panel.alarm_arm_home",
    "armed_away":          "alarm_control_panel.alarm_arm_away",
    "armed_night":         "alarm_control_panel.alarm_arm_night",
    "armed_vacation":      "alarm_control_panel.alarm_arm_vacation",
    "armed_custom_bypass": "alarm_control_panel.alarm_arm_custom_bypass",
}


def reconcile_alarm_control_panel(
    intent: Intent, entity: EntitySnapshot | None
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "state" not in props:
        return []

    desired = str(props["state"].value)
    current = entity.state if entity else None
    if state_satisfies(desired, current):
        return []

    service = _STATE_SERVICE.get(desired)
    if service is None:
        return []

    data: dict[str, Any] = {"entity_id": intent.entity_id}
    if "code" in props:
        data["code"] = props["code"].value

    return [(service, data)]
