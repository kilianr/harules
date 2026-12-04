"""Media player domain adapter.

Supported properties:
  state         → media_player.turn_on / turn_off / media_play / media_pause
  volume_level  → media_player.volume_set  (0.0–1.0, optional tolerance)

State mappings:
  "on" / "idle" / "standby"  → media_player.turn_on
  "off"                       → media_player.turn_off
  "playing"                   → media_player.media_play
  "paused"                    → media_player.media_pause
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot
from ..properties import state_satisfies

_STATE_SERVICE: dict[str, str] = {
    "on":       "media_player.turn_on",
    "idle":     "media_player.turn_on",
    "standby":  "media_player.turn_on",
    "off":      "media_player.turn_off",
    "playing":  "media_player.media_play",
    "paused":   "media_player.media_pause",
}


def reconcile_media_player(intent: Intent, entity: EntitySnapshot | None) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    props = intent.properties
    eid = intent.entity_id

    if "state" in props:
        desired = str(props["state"].value)
        current = entity.state if entity else None
        service = _STATE_SERVICE.get(desired)
        if service and not state_satisfies(desired, current):
            calls.append((service, {"entity_id": eid}))

    if "volume_level" in props:
        target = float(props["volume_level"].value)
        tolerance = props["volume_level"].tolerance or 0.0
        current = entity.attributes.get("volume_level") if entity else None
        if current is None or abs(float(current) - target) > tolerance:
            calls.append(("media_player.volume_set", {"entity_id": eid, "volume_level": target}))

    return calls
