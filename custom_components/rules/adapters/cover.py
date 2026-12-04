"""Cover domain adapter.

Translates a winning cover Intent into HA service call pairs. Returns
list[tuple[str, dict]] — (service_name, call_data) — so the reconciler
can wrap them without importing HA.

Supported properties:
  position       → cover.set_cover_position   (with optional tolerance)
  tilt_position  → cover.set_cover_tilt_position (with optional tolerance)
  state          → cover.open_cover / cover.close_cover / cover.stop_cover
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot
from ..properties import state_satisfies

_STATE_SERVICE: dict[str, str] = {
    "open":    "cover.open_cover",
    "closed":  "cover.close_cover",
    "stopped": "cover.stop_cover",
}


def reconcile_cover(
    intent: Intent,
    entity: EntitySnapshot | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Compute HA service calls needed to satisfy a cover intent.

    Skips any call where the entity is already within tolerance of the
    desired value. Returns an empty list when everything is in sync.
    """
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "position" in props:
        desired = int(props["position"].value)
        tolerance = props["position"].tolerance or 0.0
        current = entity.attributes.get("current_position") if entity else None
        if current is None or abs(float(current) - desired) > tolerance:
            calls.append(("cover.set_cover_position", {"entity_id": eid, "position": desired}))

    if "tilt_position" in props:
        desired = int(props["tilt_position"].value)
        tolerance = props["tilt_position"].tolerance or 0.0
        current = entity.attributes.get("current_tilt_position") if entity else None
        if current is None or abs(float(current) - desired) > tolerance:
            calls.append(("cover.set_cover_tilt_position", {"entity_id": eid, "tilt_position": desired}))

    if "state" in props:
        desired_state = str(props["state"].value)
        current_state = entity.state if entity else None
        service = _STATE_SERVICE.get(desired_state)
        if service and not state_satisfies(desired_state, current_state):
            calls.append((service, {"entity_id": eid}))

    return calls
