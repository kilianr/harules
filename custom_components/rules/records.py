"""Decision diagnostics.

After every evaluation cycle the engine can produce a DiagnosticRecord per
managed entity, explaining exactly what happened: which rule won, which rules
lost, whether a phantom (manual override) is active, and whether the entity
is already at its desired state.

The diagnostics layer is purely descriptive — it never modifies engine state.

Public API
----------
DiagnosticRecord
    Full decision trace for one entity.

RuleSummary
    Lightweight (rule_id, priority) pair used within DiagnosticRecord.

build_diagnostics(entity_id, intents, all_active_rules, phantoms, snapshot, now)
    Build a DiagnosticRecord for one entity.

build_all_diagnostics(intents, all_active_rules, phantoms, snapshot, now)
    Build records for every entity the engine is currently managing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .arbitrator import Intent
from .evaluator import Snapshot
from .models import EntityTarget, Rule
from .override import (
    WRITE_ONLY_PROPERTIES,
    PhantomState,
    get_property_value,
    matches_intent,
)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class RuleSummary:
    """Compact rule reference used in diagnostic output."""
    rule_id: str
    priority: float


@dataclass
class DiagnosticRecord:
    """Full decision trace for one managed entity after one evaluation cycle.

    Fields
    ------
    entity_id
        The entity this record describes.
    desired
        Desired property values from the winning rule; None when no rule won.
    actual
        Current entity property values for the same keys as *desired*;
        None when the entity is unavailable.
    winner
        The winning rule (or phantom rule); None when no rule won.
    is_phantom_winner
        True when the winning rule is an engine-generated phantom (manual
        override is suppressing the user's rules).
    also_active
        Other user-defined rules that are active for this entity but lost
        normal priority arbitration (sorted ascending by priority).
    phantom_overrides
        User-defined rules that are active for this entity but suppressed
        by a phantom rule (sorted ascending by priority).
    override_status
        "none"       — no active phantom rule.
        "overridden" — phantom is actively holding the device.
    phantom_expires_at
        Monotonic timestamp when the phantom expires; None when permanent.
    status
        "no_rule"    — no rule is targeting this entity.
        "unavailable"— entity state is unknown (HA reports unavailable).
        "overridden" — a phantom rule is the winner.
        "ok"         — entity is already at its desired state (no call needed).
        "diverged"   — entity differs from desired; reconciler will re-enforce.
    timestamp
        Monotonic clock value (seconds) at which this record was produced.
    """
    entity_id: str
    desired: dict[str, Any] | None
    actual: dict[str, Any] | None
    winner: RuleSummary | None
    is_phantom_winner: bool
    also_active: list[RuleSummary]
    phantom_overrides: list[RuleSummary]
    override_status: str
    phantom_expires_at: float | None
    status: str
    timestamp: float


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------

def build_diagnostics(
    entity_id: str,
    intents: dict[str, Intent],
    all_active_rules: list[Rule],
    phantoms: dict[str, PhantomState],
    snapshot: Snapshot,
    now: float,
) -> DiagnosticRecord:
    """Build a DiagnosticRecord for *entity_id*.

    Args:
        entity_id:        The entity to describe.
        intents:          Winning intents from the final arbitration pass
                          (includes phantom rules).
        all_active_rules: User-defined rules whose conditions are currently
                          True; does NOT include phantom rules.
        phantoms:         Active phantom states from process_overrides().
        snapshot:         Current entity states.
        now:              Monotonic clock in seconds.
    """
    phantom = phantoms.get(entity_id)
    intent = intents.get(entity_id)
    entity = snapshot.get(entity_id)

    # --- Override status -------------------------------------------------------
    if phantom is None:
        override_status = "none"
    else:
        override_status = "overridden"

    # --- Winner ----------------------------------------------------------------
    winner: RuleSummary | None = None
    is_phantom_winner = False
    desired: dict[str, Any] | None = None

    if intent is not None:
        winner = RuleSummary(rule_id=intent.rule.id, priority=intent.rule.priority)
        is_phantom_winner = intent.rule.id.startswith("__phantom__")
        desired = {
            name: p.value for name, p in intent.properties.items()
            if name not in WRITE_ONLY_PROPERTIES  # never expose an alarm code
        }

    # --- Competing user rules for this entity ----------------------------------
    user_rules_here = [r for r in all_active_rules if _rule_targets(r, entity_id)]

    if is_phantom_winner:
        also_active = []
        phantom_overrides = sorted(
            [RuleSummary(r.id, r.priority) for r in user_rules_here],
            key=lambda s: s.priority,
        )
    elif winner is not None:
        also_active = sorted(
            [RuleSummary(r.id, r.priority) for r in user_rules_here if r.id != winner.rule_id],
            key=lambda s: s.priority,
        )
        phantom_overrides = []
    else:
        also_active = []
        phantom_overrides = []

    # --- Actual property values ------------------------------------------------
    actual: dict[str, Any] | None = None
    if entity is not None and desired is not None:
        actual = {name: get_property_value(entity, name) for name in desired}

    # --- Status ----------------------------------------------------------------
    if entity is None:
        status = "unavailable"
    elif intent is None:
        status = "no_rule"
    elif is_phantom_winner:
        status = "overridden"
    elif matches_intent(intent.properties, entity):
        status = "ok"
    else:
        status = "diverged"

    return DiagnosticRecord(
        entity_id=entity_id,
        desired=desired,
        actual=actual,
        winner=winner,
        is_phantom_winner=is_phantom_winner,
        also_active=also_active,
        phantom_overrides=phantom_overrides,
        override_status=override_status,
        phantom_expires_at=phantom.expires_at if phantom else None,
        status=status,
        timestamp=now,
    )


def build_all_diagnostics(
    intents: dict[str, Intent],
    all_active_rules: list[Rule],
    phantoms: dict[str, PhantomState],
    snapshot: Snapshot,
    now: float,
    target_entity_ids: set[str] | frozenset[str] = frozenset(),
) -> list[DiagnosticRecord]:
    """Build DiagnosticRecords for every entity the engine manages.

    Covers entities with a winning intent or an active phantom, plus every
    rule target passed in ``target_entity_ids`` — so an entity whose rules are
    all inactive gets a ``no_rule`` record instead of silently keeping its last
    record (stale ``winner_rule`` on its sensor, missing from the panel).
    Records are sorted by entity_id for deterministic output.
    """
    entity_ids = sorted(set(intents) | set(phantoms) | set(target_entity_ids))
    return [
        build_diagnostics(eid, intents, all_active_rules, phantoms, snapshot, now)
        for eid in entity_ids
    ]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _rule_targets(rule: Rule, entity_id: str) -> bool:
    return any(
        isinstance(t, EntityTarget) and t.entity_id == entity_id
        for t in rule.desired
    )
