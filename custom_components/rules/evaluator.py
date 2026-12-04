"""Condition evaluator.

Pure function: evaluate(condition, snapshot, state, now) → (bool | None, new_state)

Three-valued result:
  True  — condition is satisfied
  False — condition is not satisfied
  None  — result is unknown (entity unavailable or attribute missing)

Hysteresis state is passed in and returned; the caller owns it and must
persist it between evaluation cycles.  The input state dict is never mutated.
"""
from __future__ import annotations

import calendar
import datetime
from dataclasses import dataclass, field
from typing import Any

from .duration import parse_duration
from .models import (
    Activation,
    AllCondition,
    AnyCondition,
    ConditionNode,
    Deactivation,
    EntityCondition,
    HACondition,
    NotCondition,
    TimeCondition,
)

_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}


# ---------------------------------------------------------------------------
# Snapshot types
# ---------------------------------------------------------------------------

@dataclass
class EntitySnapshot:
    """State of one entity at evaluation time."""
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)


Snapshot = dict[str, EntitySnapshot]

# Hysteresis/timer state per EntityCondition, keyed by EntityCondition.state_key().
HysteresisState = dict["str | int", "HysteresisEntry"]

_UNAVAILABLE = frozenset({"unavailable", "unknown"})

# How long after a predicted event (negative offset look-ahead) the look-ahead
# still holds while the entity has not changed yet. HA's sun moves next_rising to
# the next day at the rising event but switches to above_horizon only with its
# next position update, often a minute later; without this the condition would
# drop out for that minute.
_EVENT_GRACE_SECONDS = 600.0
_EVENT_DUE_TOLERANCE_SECONDS = 60.0


# ---------------------------------------------------------------------------
# Hysteresis state
# ---------------------------------------------------------------------------

@dataclass
class HysteresisEntry:
    """Persisted state for one EntityCondition with activation / deactivation.

    Keyed by EntityCondition.state_key(): rule id + position + definition,
    so a reload keeps the state of conditions that did not change.
    """
    active: bool
    delay_since: float | None = None              # monotonic ts: deactivate delay timer start
    unavailable_since: float | None = None        # monotonic ts: when entity went unavailable
    activation_pending_since: float | None = None # monotonic ts: positive-offset timer start
    # Look-ahead (negative offsets): local time of the predicted event, kept until the
    # entity follows (or _EVENT_GRACE_SECONDS after the event).
    anticipated_start: datetime.datetime | None = None  # activation look-ahead
    anticipated_end: datetime.datetime | None = None    # early deactivation


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def evaluate(
    condition: ConditionNode,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None = None,
) -> tuple[bool | None, HysteresisState]:
    """Evaluate a condition tree against an entity state snapshot.

    Args:
        condition:  Root of the condition tree (from Rule.condition).
        snapshot:   entity_id → EntitySnapshot, representing the current HA state.
        state:      Hysteresis state from the previous call.  Never mutated.
        now:        Monotonic clock value in seconds (for delay tracking).
        local_dt:   Current local datetime for TimeCondition nodes (weekday, time-of-day,
                    day-of-month) and negative-offset lookahead.
                    Pass None when unavailable — TimeConditions yield unknown.

    Returns:
        (result, new_state)
        result: True, False, or None (unknown).
        new_state: updated hysteresis state to store for the next call.
    """
    new_state = dict(state)
    result = _eval_node(condition, snapshot, new_state, now, local_dt)
    return result, new_state


# ---------------------------------------------------------------------------
# Node dispatch — all children always visited for hysteresis state updates
# ---------------------------------------------------------------------------

def _eval_node(
    node: ConditionNode,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None,
) -> bool | None:
    if isinstance(node, AllCondition):
        return _eval_all(node, snapshot, state, now, local_dt)
    if isinstance(node, AnyCondition):
        return _eval_any(node, snapshot, state, now, local_dt)
    if isinstance(node, NotCondition):
        child = _eval_node(node.child, snapshot, state, now, local_dt)
        return None if child is None else not child
    if isinstance(node, EntityCondition):
        return _eval_entity(node, snapshot, state, now, local_dt)
    if isinstance(node, TimeCondition):
        return _eval_time(node, local_dt)
    if isinstance(node, HACondition):
        return node.result  # evaluated by Home Assistant (ha_conditions.py)
    raise TypeError(f"Unknown condition node type: {type(node).__name__}")


def _eval_all(
    node: AllCondition,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None,
) -> bool | None:
    # Visit ALL children so hysteresis timers stay current even under short-circuit.
    result: bool | None = True
    for child in node.children:
        child_result = _eval_node(child, snapshot, state, now, local_dt)
        if child_result is False:
            result = False
        elif child_result is None and result is True:
            result = None
    return result


def _eval_any(
    node: AnyCondition,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None,
) -> bool | None:
    result: bool | None = False
    for child in node.children:
        child_result = _eval_node(child, snapshot, state, now, local_dt)
        if child_result is True:
            result = True
        elif child_result is None and result is False:
            result = None
    return result


# ---------------------------------------------------------------------------
# TimeCondition
# ---------------------------------------------------------------------------

def _eval_time(node: TimeCondition, local_dt: datetime.datetime | None) -> bool | None:
    if local_dt is None:
        return None

    local_time = local_dt.time().replace(second=0, microsecond=0)

    # --- after / before ---
    after = datetime.time.fromisoformat(node.after) if node.after else None
    before = datetime.time.fromisoformat(node.before) if node.before else None

    if after is not None or before is not None:
        if after is not None and before is not None:
            if after <= before:
                time_ok = after <= local_time < before
            else:
                # Cross-midnight range, e.g. after=22:00, before=06:00
                time_ok = local_time >= after or local_time < before
        elif after is not None:
            time_ok = local_time >= after
        else:
            time_ok = local_time < before  # type: ignore[operator]
        if not time_ok:
            return False

    # --- weekday ---
    if node.weekday is not None:
        current_wd = local_dt.weekday()  # 0=Mon … 6=Sun
        if not any(_WEEKDAY_MAP[wd] == current_wd for wd in node.weekday):
            return False

    # --- day of month ---
    if node.days_of_month is not None:
        days_in_month = calendar.monthrange(local_dt.year, local_dt.month)[1]
        effective = {
            d if d > 0 else days_in_month + d + 1
            for d in node.days_of_month
        }
        if local_dt.day not in effective:
            return False

    return True


# ---------------------------------------------------------------------------
# EntityCondition
# ---------------------------------------------------------------------------

def _eval_entity(
    node: EntityCondition,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None = None,
) -> bool | None:
    if node.activation is None and node.deactivation is None:
        return _eval_entity_raw(node, snapshot)
    return _eval_entity_stateful(node, snapshot, state, now, local_dt)


def _seconds_until_event(
    entity: EntitySnapshot,
    attribute: str,
    local_dt: datetime.datetime,
) -> float | None:
    """Parse an entity datetime attribute and return seconds until that event.

    Returns None if the attribute is missing, unparseable, or belongs to an
    all-day calendar event (no precise time to compare against).
    """
    # All-day calendar events have no meaningful time component.
    if entity.attributes.get("all_day") is True:
        return None
    raw = entity.attributes.get(attribute)
    if raw is None:
        return None
    try:
        next_event = datetime.datetime.fromisoformat(str(raw))
    except (ValueError, TypeError):
        return None
    try:
        return (next_event - local_dt).total_seconds()
    except TypeError:
        # Mixed aware/naive: strip tzinfo for comparison.
        try:
            return (
                next_event.replace(tzinfo=None) - local_dt.replace(tzinfo=None)
            ).total_seconds()
        except Exception:  # noqa: BLE001
            return None


def _eval_entity_stateful(
    node: EntityCondition,
    snapshot: Snapshot,
    state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None,
) -> bool | None:
    """Unified state machine for EntityConditions with activation and/or deactivation blocks."""
    key = node.state_key()
    entry = state.get(key, HysteresisEntry(active=False))
    entity = snapshot.get(node.entity)
    # A condition that asks for "unavailable"/"unknown" itself (e.g. "offline for
    # 10 min") evaluates that state normally instead of the unavailable handling.
    is_unavailable = (entity is None or entity.state in _UNAVAILABLE) and not _asks_for_unavailable(node)
    act = node.activation
    deact = node.deactivation

    if entry.active:
        # ------------------------------------------------------------------
        # ACTIVE branch — look for exit conditions
        # ------------------------------------------------------------------

        # 1. Negative deactivation offset: early exit when within anticipation window.
        if (
            deact is not None
            and deact.offset is not None
            and not is_unavailable
            and deact.anticipation_event
            and entity is not None
            and local_dt is not None
        ):
            deact_secs = parse_duration(deact.offset)
            if deact_secs < 0:
                secs = _seconds_until_event(entity, deact.anticipation_event, local_dt)
                if secs is not None and 0.0 <= secs <= abs(deact_secs):
                    state[key] = HysteresisEntry(
                        active=False,
                        anticipated_end=local_dt + datetime.timedelta(seconds=secs),
                    )
                    return False

        # 2. Unavailability arm.
        if is_unavailable:
            if deact is not None and deact.unavailable_after is not None:
                new_unavail = entry.unavailable_since if entry.unavailable_since is not None else now
                if now - new_unavail >= parse_duration(deact.unavailable_after):
                    state[key] = HysteresisEntry(active=False)
                    return False
                state[key] = HysteresisEntry(
                    active=True,
                    delay_since=entry.delay_since,
                    unavailable_since=new_unavail,
                )
            else:
                state[key] = HysteresisEntry(
                    active=True,
                    delay_since=entry.delay_since,
                    unavailable_since=entry.unavailable_since,
                )
            return True  # Stay active while unavailable (no rule says otherwise).

        # Entity is available: clear unavailable timer.

        # 3. Threshold or raw exit criterion.
        has_threshold = deact is not None and (
            deact.below is not None or deact.above is not None
        )
        if has_threshold:
            exit_met = _threshold_exit_met(node, entity)
        elif deact is not None:
            # No threshold: exit when raw goes False.
            raw = _eval_entity_raw(node, snapshot)
            exit_met = raw is False
        else:
            # Activation-only (no deactivation block): exit on raw False.
            raw = _eval_entity_raw(node, snapshot)
            exit_met = raw is not True  # False or None both deactivate.

        if exit_met:
            if deact is not None and deact.offset is not None:
                deact_secs = parse_duration(deact.offset)
                if deact_secs > 0:
                    # Positive offset: timer-based hold.
                    new_delay = entry.delay_since if entry.delay_since is not None else now
                    if now - new_delay >= deact_secs:
                        state[key] = HysteresisEntry(active=False)
                        return False
                    state[key] = HysteresisEntry(active=True, delay_since=new_delay)
                    return True  # Holding.
                # Negative/zero offset without anticipation: no hold timer.
            state[key] = HysteresisEntry(active=False)
            return False

        # Exit criterion not met: reset deactivation timer and stay active.
        state[key] = HysteresisEntry(active=True, delay_since=None, unavailable_since=None)
        return True

    else:
        # ------------------------------------------------------------------
        # INACTIVE branch — look for activation conditions
        # ------------------------------------------------------------------

        # Suppress re-activation while inside the negative deactivation window.
        # This prevents oscillation after an early deactivation (raw still True).
        if (
            deact is not None
            and deact.offset is not None
            and not is_unavailable
            and deact.anticipation_event
            and entity is not None
            and local_dt is not None
        ):
            deact_secs = parse_duration(deact.offset)
            if deact_secs < 0:
                secs = _seconds_until_event(entity, deact.anticipation_event, local_dt)
                if secs is not None and 0.0 <= secs <= abs(deact_secs):
                    return False  # Still in early-deactivation window.
                # The event has passed (its attribute moved on) but the entity has not
                # changed yet: stay off until it does or the grace period ends.
                if _within_grace(entry.anticipated_end, local_dt):
                    if _eval_entity_raw(node, snapshot) is True:
                        return False
        if entry.anticipated_end is not None:
            entry = HysteresisEntry(active=False, activation_pending_since=entry.activation_pending_since,
                                    anticipated_start=entry.anticipated_start)
            state[key] = entry

        if act is not None and act.offset is not None:
            offset_secs = parse_duration(act.offset)

            if offset_secs > 0:
                # Positive activation offset: delay timer.
                if is_unavailable:
                    if entry.activation_pending_since is not None:
                        state[key] = HysteresisEntry(active=False)
                    return None
                raw = _eval_entity_raw(node, snapshot)
                if raw is True:
                    pend = entry.activation_pending_since
                    if pend is None:
                        state[key] = HysteresisEntry(
                            active=False, activation_pending_since=now
                        )
                        return False
                    if now - pend >= offset_secs:
                        state[key] = HysteresisEntry(active=True)
                        return True
                    return False  # Timer still running.
                if entry.activation_pending_since is not None:
                    state[key] = HysteresisEntry(active=False)
                return False if raw is False else None

            elif offset_secs < 0:
                # Negative activation offset: lookahead (stateless — no active flag set).
                if is_unavailable:
                    return None
                raw = _eval_entity_raw(node, snapshot)
                if raw is True:
                    # Raw actually became True: transition to truly active.
                    state[key] = HysteresisEntry(active=True)
                    return True
                if raw is None:
                    return None
                # Raw False: check the anticipation attribute.
                if local_dt is None:
                    return None  # Can't determine lookahead window without current time.
                if act.anticipation_event and entity is not None:
                    secs = _seconds_until_event(entity, act.anticipation_event, local_dt)
                    if secs is not None and 0.0 <= secs <= abs(offset_secs):
                        # In lookahead window: return True without setting active,
                        # so deactivation tracking only starts when raw is truly True.
                        state[key] = HysteresisEntry(
                            active=False,
                            anticipated_start=local_dt + datetime.timedelta(seconds=secs),
                        )
                        return True
                    # The event has passed (its attribute moved on) but the entity has
                    # not changed yet: keep the look-ahead until it does.
                    if _within_grace(entry.anticipated_start, local_dt):
                        return True
                    if entry.anticipated_start is not None:
                        state[key] = HysteresisEntry(active=False)
                    if secs is None:
                        return None  # Attribute missing or unparseable.
                return False

        # No activation offset (or zero): activate immediately when raw is True.
        if is_unavailable:
            return None
        raw = _eval_entity_raw(node, snapshot)
        if raw is True:
            state[key] = HysteresisEntry(active=True)
            return True
        return False if raw is False else None


def _within_grace(event: datetime.datetime | None, local_dt: datetime.datetime | None) -> bool:
    """True from the predicted event until _EVENT_GRACE_SECONDS after it.

    Only once the event is due: a prediction that moved away before its time
    (a calendar event rescheduled or deleted) ends the look-ahead at once.
    A small tolerance covers a cycle that runs just before the event time.
    """
    if event is None or local_dt is None:
        return False
    try:
        delta = (local_dt - event).total_seconds()
    except TypeError:  # mixed aware/naive
        return False
    return -_EVENT_DUE_TOLERANCE_SECONDS <= delta <= _EVENT_GRACE_SECONDS


def _asks_for_unavailable(node: EntityCondition) -> bool:
    if node.state is None or node.attribute is not None:
        return False
    wanted = node.state if isinstance(node.state, tuple) else (node.state,)
    return any(str(w) in _UNAVAILABLE for w in wanted)


def _eval_entity_raw(node: EntityCondition, snapshot: Snapshot) -> bool | None:
    """Stateless evaluation — no hysteresis (HA state / numeric_state semantics)."""
    entity = snapshot.get(node.entity)
    if entity is None:
        return None

    is_unavailable = entity.state in _UNAVAILABLE

    if node.state is not None:
        wanted = node.state if isinstance(node.state, tuple) else (node.state,)
        if node.attribute is not None:
            # HA: compare the attribute's value instead of the main state.
            if is_unavailable:
                return None
            if node.attribute not in entity.attributes:
                return False
            value = entity.attributes[node.attribute]
            return any(value == w or str(value) == str(w) for w in wanted)
        # Allow explicitly checking for "unavailable"/"unknown" as literal states.
        # Any other state comparison against an unavailable entity is unknown.
        if is_unavailable and not any(str(w) in _UNAVAILABLE for w in wanted):
            return None
        return entity.state in {str(w) for w in wanted}

    if is_unavailable:
        return None

    raw = entity.attributes.get(node.attribute) if node.attribute is not None else entity.state
    if raw is None:
        return None

    try:
        value = float(raw)
    except (ValueError, TypeError):
        return None

    above = _resolve_threshold(node.above, snapshot)
    below = _resolve_threshold(node.below, snapshot)
    if above is _UNKNOWN or below is _UNKNOWN:
        return None

    result = True
    if above is not None:
        result = result and value > above
    if below is not None:
        result = result and value < below
    return result


_UNKNOWN = object()


def _resolve_threshold(threshold: float | str | None, snapshot: Snapshot) -> Any:
    """A numeric threshold: the number itself, or the numeric state of an entity.

    Returns None when no threshold is set and ``_UNKNOWN`` when the threshold
    entity is missing, unavailable or not numeric.
    """
    if threshold is None or isinstance(threshold, (int, float)):
        return threshold
    entity = snapshot.get(threshold)
    if entity is None or entity.state in _UNAVAILABLE:
        return _UNKNOWN
    try:
        return float(entity.state)
    except (ValueError, TypeError):
        return _UNKNOWN


def _threshold_exit_met(node: EntityCondition, entity: EntitySnapshot | None) -> bool:
    """Return True when the threshold-based exit criterion in node.deactivation is met."""
    deactivation = node.deactivation
    if deactivation is None or (deactivation.below is None and deactivation.above is None):
        return False
    if entity is None:
        return False

    raw = entity.attributes.get(node.attribute) if node.attribute is not None else entity.state
    if raw is None:
        return False
    try:
        value = float(raw)
    except (ValueError, TypeError):
        return False

    if deactivation.below is not None and value >= deactivation.below:
        return False  # Not below the exit threshold yet.
    if deactivation.above is not None and value <= deactivation.above:
        return False  # Not above the exit threshold yet.
    return True
