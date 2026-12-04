"""Valve domain adapter.

Supported properties:
  state     → valve.open_valve / valve.close_valve
  position  → valve.set_valve_position  (0–100, optional tolerance)
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot
from ..properties import state_satisfies

_STATE_SERVICE: dict[str, str] = {
    "open":   "valve.open_valve",
    "closed": "valve.close_valve",
}


def reconcile_valve(intent: Intent, entity: EntitySnapshot | None) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "position" in props:
        desired = int(props["position"].value)
        tolerance = props["position"].tolerance or 0.0
        current = entity.attributes.get("current_position") if entity else None
        if current is None or abs(float(current) - desired) > tolerance:
            calls.append(("valve.set_valve_position", {"entity_id": eid, "position": desired}))

    if "state" in props:
        desired_state = str(props["state"].value)
        current_state = entity.state if entity else None
        service = _STATE_SERVICE.get(desired_state)
        if service and not state_satisfies(desired_state, current_state):
            calls.append((service, {"entity_id": eid}))

    return calls
