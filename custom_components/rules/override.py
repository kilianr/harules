"""Manual override detection and phantom rule management.

When a target entity's state diverges from the winning rule's intent (and
the change was not caused by the engine), the engine inserts a phantom rule
at priority 0.  The phantom participates in normal arbitration — no special-
casing required — and holds the entity in its overridden state until the
override expires, the user re-instates the rule intent, or the rule
deactivates.

Public API
----------
process_overrides(base_intents, snapshot, phantoms, now, confirm_until=…)
    Returns an updated phantom dict.  Never mutates its inputs, except the
    optional ``confirm_until`` dict (confirmation windows, see below).

Confirmation (``confirm_within`` / ``timeout_after_confirmed``)
--------------------------------------------------------------
When a timed override expires and HArules puts the device back, a
confirmation window of ``confirm_within`` opens for that entity.  A manual
change inside the window creates a *confirmed* override held for
``timeout_after_confirmed`` (``None`` → until the rule stops being active).

make_phantom_rule(phantom)
    Converts a PhantomState to a Rule for injection into arbitrate().

phantom_to_dict / phantom_from_dict
    JSON-serialisable round-trip for HA storage persistence.
"""
from __future__ import annotations

import datetime
import math
import time
from dataclasses import dataclass
from typing import Any, Iterable

from .arbitrator import Intent
from .duration import parse_duration
from .evaluator import EntitySnapshot, Snapshot
from .properties import state_satisfies
from .models import DesiredProperty, EntityTarget, Rule

# ---------------------------------------------------------------------------
# Property name conventions
# ---------------------------------------------------------------------------

# Properties whose current value lives in entity.state, not entity.attributes.
# number/input_number keep their value and select/input_select their option
# in the state (e.g. "21.5" / "Eco").
_STATE_PROPERTIES: frozenset[str] = frozenset({"state", "hvac_mode", "value", "option"})

# State-backed properties compared as strings (everything else numerically,
# with tolerance, falling back to string comparison).
_STRING_PROPERTIES: frozenset[str] = frozenset({"state", "hvac_mode", "option"})

# Passed to the service call but never readable back from the entity (alarm
# code).  Never compared, never copied into an override, never displayed.
WRITE_ONLY_PROPERTIES: frozenset[str] = frozenset({"code"})

# HA stores some attributes with a "current_" prefix; we expose them without it
_ATTR_ALIASES: dict[str, str] = {
    "position": "current_position",
    "tilt_position": "current_tilt_position",
}


# ---------------------------------------------------------------------------
# Phantom state
# ---------------------------------------------------------------------------

@dataclass
class PhantomState:
    """Persistent state for one active phantom (manual-override temp rule).

    One instance per entity; replaced wholesale when the entity is re-overridden.
    All timestamps are monotonic (seconds).
    """
    entity_id: str
    properties: dict[str, DesiredProperty]  # what the user set the device to
    overridden_rule_id: str
    created_at: float
    expires_at: float | None   # None → never expires on its own (no timeout)
    phantom_priority: float = 0.0  # 0 for normal rules; midpoint for safety-rule overrides
    confirmed: bool = False    # created inside a confirm_within window


# ---------------------------------------------------------------------------
# Safety-rule phantom priority
# ---------------------------------------------------------------------------

def compute_safety_phantom_priority(
    safety_priority: float,
    all_priorities: list[float],
) -> float:
    """Return the priority for a phantom that overrides a safety rule.

    The phantom must beat the safety rule in arbitration (lower priority number)
    without colliding with any other configured rule.

    Strategy: find the nearest configured rule that already beats the safety
    rule (has a lower priority number) and place the phantom at the midpoint.
    If no such rule exists, use safety_priority − 1.0 as a safe fallback.

    Args:
        safety_priority: Priority of the safety rule being overridden (< 0).
        all_priorities:  Priority values of all user-configured rules.
    """
    more_important = [p for p in all_priorities if p < safety_priority]
    if more_important:
        nearest = max(more_important)  # highest number still more important than safety rule
        return (safety_priority + nearest) / 2.0
    return safety_priority - 1.0


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def process_overrides(
    base_intents: dict[str, Intent],
    snapshot: Snapshot,
    phantoms: dict[str, PhantomState],
    now: float,
    all_rule_priorities: list[float] | None = None,
    confirm_until: dict[str, float] | None = None,
) -> dict[str, PhantomState]:
    """Detect manual overrides and advance phantom state.

    Args:
        base_intents:        Winning intents from user rules only (no phantoms).
        snapshot:            Current entity states.
        phantoms:            Existing phantom state from the previous cycle.
        now:                 Monotonic clock in seconds.
        all_rule_priorities: Priority values of every configured user rule.
                             Used to compute midpoint priorities for safety-rule
                             overrides.  Omit (or pass None) to use the fallback
                             of safety_priority − 1.0.
        confirm_until:       entity_id → monotonic end of its confirmation
                             window.  Updated in place: windows open when an
                             unconfirmed timed override expires, and expired
                             windows are pruned.  ``None`` disables confirmation.

    Returns:
        Updated phantom dict.  Entities absent from base_intents have their
        phantoms discarded (activation-scope rule: override state is tied to
        the rule's active period).  Expired phantoms are also removed, which
        causes the engine to re-enforce on the next cycle.
    """
    _all_priorities: list[float] = all_rule_priorities or []
    new_phantoms: dict[str, PhantomState] = {}
    # Track entities whose phantom just expired this cycle.  We skip override
    # creation for them so the reconciler can re-enforce before a new phantom
    # is installed (otherwise the expired phantom is immediately re-created).
    just_expired: set[str] = set()

    windows: dict[str, float] = confirm_until if confirm_until is not None else {}
    for eid in [e for e, until in windows.items() if until < now]:
        del windows[eid]

    for entity_id, intent in base_intents.items():
        entity = snapshot.get(entity_id)
        existing = phantoms.get(entity_id)

        # Discard expired phantom — engine re-enforces on next reconcile
        if existing is not None and existing.expires_at is not None and now >= existing.expires_at:
            just_expired.add(entity_id)
            policy = intent.rule.override_policy
            if (
                confirm_until is not None
                and not existing.confirmed
                and policy is not None
                and policy.confirm_within is not None
            ):
                # HArules puts the device back now → confirmation window opens
                windows[entity_id] = now + parse_duration(policy.confirm_within)
            existing = None

        if entity is None:
            # Entity unavailable; preserve phantom so it resumes when entity comes back
            if existing is not None:
                new_phantoms[entity_id] = existing
            continue

        # Re-instatement: user manually returned device to rule's desired state
        if matches_intent(intent.properties, entity):
            continue  # Phantom not carried forward — cleared

        # Don't install a new phantom on the same cycle one just expired —
        # give the reconciler a chance to re-enforce first.
        if entity_id in just_expired:
            continue

        # Compute phantom priority: midpoint for safety rules, 0 for normal rules.
        if intent.rule.is_safety:
            phantom_priority = compute_safety_phantom_priority(
                intent.rule.priority, _all_priorities
            )
        else:
            phantom_priority = 0.0

        # Entity diverges from rule's desired state → override
        policy = intent.rule.override_policy

        if policy is None or policy.timeout is None:
            result = _handle_none(entity_id, intent, entity, existing, now, phantom_priority)
        else:
            in_window = windows.get(entity_id, -math.inf) >= now
            result = _handle_time(
                entity_id, intent, entity, existing, policy, now, phantom_priority, in_window,
            )

        if result is not None:
            new_phantoms[entity_id] = result

    return new_phantoms


# ---------------------------------------------------------------------------
# Policy handlers
# ---------------------------------------------------------------------------

def _handle_none(
    entity_id: str,
    intent: Intent,
    entity: EntitySnapshot,
    existing: PhantomState | None,
    now: float,
    phantom_priority: float = 0.0,
) -> PhantomState:
    """No timeout (or no policy): the phantom holds until the rule stops being active."""
    if existing is not None:
        if not _matches_phantom(existing, entity):
            # User re-overrode while phantom was active; update properties
            return PhantomState(
                entity_id=entity_id,
                properties=_read_properties(entity, intent.properties),
                overridden_rule_id=intent.rule.id,
                created_at=existing.created_at,
                expires_at=None,
                phantom_priority=phantom_priority,
            )
        return existing
    return PhantomState(
        entity_id=entity_id,
        properties=_read_properties(entity, intent.properties),
        overridden_rule_id=intent.rule.id,
        created_at=now,
        expires_at=None,
        phantom_priority=phantom_priority,
    )


def _handle_time(
    entity_id: str,
    intent: Intent,
    entity: EntitySnapshot,
    existing: PhantomState | None,
    policy: Any,
    now: float,
    phantom_priority: float = 0.0,
    in_confirm_window: bool = False,
) -> PhantomState:
    """timeout set: hold the override for ``timeout``, then re-enforce.

    A new override inside a confirmation window is *confirmed* and held for
    ``timeout_after_confirmed`` instead (``None`` → no expiry).
    """
    if existing is not None and _matches_phantom(existing, entity):
        return existing  # Same override; keep existing timer running

    # New override, or re-override (entity moved to a different value) —
    # a re-override keeps its confirmed status and restarts its timer.
    confirmed = existing.confirmed if existing is not None else in_confirm_window
    if confirmed:
        expires_at = (
            now + parse_duration(policy.timeout_after_confirmed)
            if policy.timeout_after_confirmed is not None else None
        )
    else:
        expires_at = now + parse_duration(policy.timeout)
    return PhantomState(
        entity_id=entity_id,
        properties=_read_properties(entity, intent.properties),
        overridden_rule_id=intent.rule.id,
        created_at=existing.created_at if existing is not None else now,
        expires_at=expires_at,
        phantom_priority=phantom_priority,
        confirmed=confirmed,
    )


# ---------------------------------------------------------------------------
# Phantom → Rule
# ---------------------------------------------------------------------------

def make_phantom_rule(phantom: PhantomState) -> Rule:
    """Convert a PhantomState into a Rule for injection into arbitrate().

    For normal rule overrides: priority 0 (beats all normal rules, loses to
    all safety rules).  For safety-rule overrides: the stored phantom_priority
    (midpoint between the overridden safety rule and the nearest more-important
    rule) so the phantom wins only the specific safety rule it targets.
    """
    return Rule(
        id=f"__phantom__{phantom.entity_id}",
        name=f"Override: {phantom.entity_id}",
        priority=phantom.phantom_priority,
        desired=[EntityTarget(
            entity_id=phantom.entity_id,
            properties=phantom.properties,
        )],
    )


# ---------------------------------------------------------------------------
# Serialisation (for HA storage persistence)
# ---------------------------------------------------------------------------

def phantom_to_dict(phantom: PhantomState) -> dict[str, Any]:
    """Serialise PhantomState to a JSON-safe dict for HA storage.

    Timestamps are stored as UTC ISO-8601 strings, so time elapsed during a
    HA restart counts against override windows (monotonic clocks restart).
    """
    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    def _mono_to_utc(mono: float | None) -> str | None:
        if mono is None:
            return None
        return (now_utc + datetime.timedelta(seconds=mono - now_mono)).isoformat()

    return {
        "entity_id": phantom.entity_id,
        "properties": {
            k: {"value": v.value, "tolerance": v.tolerance}
            for k, v in phantom.properties.items()
        },
        "overridden_rule_id": phantom.overridden_rule_id,
        "phantom_priority": phantom.phantom_priority,
        "confirmed": phantom.confirmed,
        "created_at_utc": _mono_to_utc(phantom.created_at),
        "expires_at_utc": _mono_to_utc(phantom.expires_at),
    }


def phantom_from_dict(data: dict[str, Any]) -> PhantomState:
    """Restore a PhantomState from a previously serialised dict.

    The ``*_utc`` timestamps are converted back to monotonic time, so time
    elapsed while HA was stopped counts against override windows.

    Callers should discard entries where expires_at is not None and
    expires_at <= time.monotonic() (expired while HA was stopped).
    """
    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    def _to_mono(iso: str) -> float:
        utc = datetime.datetime.fromisoformat(iso)
        if utc.tzinfo is None:
            utc = utc.replace(tzinfo=datetime.timezone.utc)
        return now_mono + (utc - now_utc).total_seconds()

    def _utc_to_mono(iso: str | None) -> float | None:
        return None if iso is None else _to_mono(iso)

    return PhantomState(
        entity_id=data["entity_id"],
        properties={
            k: DesiredProperty(value=v["value"], tolerance=v.get("tolerance"))
            for k, v in data["properties"].items()
        },
        overridden_rule_id=data["overridden_rule_id"],
        created_at=_to_mono(data["created_at_utc"]),
        expires_at=_utc_to_mono(data.get("expires_at_utc")),
        phantom_priority=data["phantom_priority"],
        confirmed=bool(data.get("confirmed", False)),
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def get_property_value(entity: EntitySnapshot, prop_name: str) -> Any:
    """Read a property's current value from an entity snapshot."""
    if prop_name in _STATE_PROPERTIES:
        return entity.state
    attr = _ATTR_ALIASES.get(prop_name, prop_name)
    return entity.attributes.get(attr)




def property_matches(name: str, desired: DesiredProperty, current: Any) -> bool:
    """True if one property's current value satisfies the desired value."""
    if current is None:
        return False
    if name == "state":
        return state_satisfies(desired.value, current)
    if name in _STRING_PROPERTIES:
        return str(current) == str(desired.value)
    tolerance = desired.tolerance or 0.0
    try:
        return abs(float(current) - float(desired.value)) <= tolerance
    except (TypeError, ValueError):
        return str(current) == str(desired.value)


def matches_intent(props: dict[str, DesiredProperty], entity: EntitySnapshot) -> bool:
    """True if entity is at the desired state (within tolerance) for every
    readable property.  Write-only properties (alarm ``code``) are skipped."""
    for name, desired in props.items():
        if name in WRITE_ONLY_PROPERTIES:
            continue
        if not property_matches(name, desired, get_property_value(entity, name)):
            return False
    return True


def _matches_phantom(phantom: PhantomState, entity: EntitySnapshot) -> bool:
    """True if entity is still at the state the phantom was created for."""
    return matches_intent(phantom.properties, entity)


def _read_properties(
    entity: EntitySnapshot,
    prop_names: Iterable[str],
) -> dict[str, DesiredProperty]:
    """Read current entity values for the given property names."""
    result: dict[str, DesiredProperty] = {}
    for name in prop_names:
        if name in WRITE_ONLY_PROPERTIES:
            continue
        val = get_property_value(entity, name)
        if val is not None:
            result[name] = DesiredProperty(value=val)
    return result
