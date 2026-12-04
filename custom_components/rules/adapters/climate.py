"""Climate domain adapter.

Supported properties:
  hvac_mode    → climate.set_hvac_mode   (heat/cool/auto/off/…)
  temperature  → climate.set_temperature  (float, optional tolerance)

For climate entities the HA state IS the hvac_mode; the target temperature
lives in attributes["temperature"].
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_climate(
    intent: Intent,
    entity: EntitySnapshot | None,
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "hvac_mode" in props:
        desired = str(props["hvac_mode"].value)
        current = entity.state if entity else None
        if desired != current:
            calls.append(("climate.set_hvac_mode", {"entity_id": eid, "hvac_mode": desired}))

    if "temperature" in props:
        target = float(props["temperature"].value)
        tolerance = props["temperature"].tolerance or 0.0
        current = entity.attributes.get("temperature") if entity else None
        if current is None or abs(float(current) - target) > tolerance:
            calls.append(("climate.set_temperature", {"entity_id": eid, "temperature": target}))

    return calls
