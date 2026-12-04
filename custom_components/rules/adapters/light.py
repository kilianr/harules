"""Light domain adapter.

Supported properties:
  state       → light.turn_on / light.turn_off
  brightness  → light.turn_on(brightness=…)   0–255, optional tolerance
  color_temp_kelvin → light.turn_on(color_temp_kelvin=…)   kelvin, optional tolerance

Colour temperature is ``color_temp_kelvin`` only — HA removed mireds from
light.turn_on.

Multiple properties are bundled into a single light.turn_on call.
The call is suppressed only when state and every numeric property are
already within tolerance — partial updates (e.g. only brightness changed)
still produce exactly one call.
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_light(
    intent: Intent,
    entity: EntitySnapshot | None,
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    eid = intent.entity_id
    current_state = entity.state if entity else None
    desired_state = str(props["state"].value) if "state" in props else None

    if desired_state == "off":
        if current_state != "off":
            return [("light.turn_off", {"entity_id": eid})]
        return []

    data: dict[str, Any] = {"entity_id": eid}
    needs_call = desired_state == "on" and current_state != "on"

    if "brightness" in props:
        desired = int(props["brightness"].value)
        tolerance = props["brightness"].tolerance or 0.0
        current = entity.attributes.get("brightness") if entity else None
        if current is None or abs(float(current) - desired) > tolerance:
            data["brightness"] = desired
            needs_call = True

    if "color_temp_kelvin" in props:
        desired = int(props["color_temp_kelvin"].value)
        tolerance = props["color_temp_kelvin"].tolerance or 0.0
        current = entity.attributes.get("color_temp_kelvin") if entity else None
        if current is None or abs(float(current) - desired) > tolerance:
            data["color_temp_kelvin"] = desired
            needs_call = True

    if needs_call:
        return [("light.turn_on", data)]
    return []
