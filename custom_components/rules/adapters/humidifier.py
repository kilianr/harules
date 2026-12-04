"""Humidifier domain adapter.

Supported properties:
  state     → humidifier.turn_on / humidifier.turn_off
  humidity  → humidifier.set_humidity  (%, optional tolerance)
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_humidifier(intent: Intent, entity: EntitySnapshot | None) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "state" in props:
        desired = str(props["state"].value)
        current = entity.state if entity else None
        if desired != current:
            service = "humidifier.turn_on" if desired == "on" else "humidifier.turn_off"
            calls.append((service, {"entity_id": eid}))

    if "humidity" in props:
        target = int(props["humidity"].value)
        tolerance = props["humidity"].tolerance or 0.0
        current = entity.attributes.get("humidity") if entity else None
        if current is None or abs(float(current) - target) > tolerance:
            calls.append(("humidifier.set_humidity", {"entity_id": eid, "humidity": target}))

    return calls
