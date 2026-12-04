"""Fan domain adapter.

Supported properties:
  state       → fan.turn_on / fan.turn_off
  percentage  → fan.set_percentage  (0–100, optional tolerance)
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_fan(
    intent: Intent,
    entity: EntitySnapshot | None,
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "state" in props:
        desired = str(props["state"].value)
        current = entity.state if entity else None
        if desired != current:
            service_map = {"on": "fan.turn_on", "off": "fan.turn_off"}
            service = service_map.get(desired)
            if service:
                calls.append((service, {"entity_id": eid}))

    if "percentage" in props:
        target = float(props["percentage"].value)
        tolerance = props["percentage"].tolerance or 0.0
        current = entity.attributes.get("percentage") if entity else None
        if current is None or abs(float(current) - target) > tolerance:
            calls.append(("fan.set_percentage", {"entity_id": eid, "percentage": target}))

    return calls
