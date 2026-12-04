"""Rule lifecycle hooks — event detection and hook variables (pure Python).

Hooks let a rule run a Home Assistant action sequence when something happens
to it.  This module decides *which* hook events happened in a cycle and what
variables each run gets.  Running them (with HA's own script engine) is done
by hook_runner.py.

Hook events
-----------
Rule-level (entity_id is None):
    activation    — the rule's conditions became true
    deactivation  — the rule's conditions became false, or it was disabled
                    (``reason``: "deactivated" | "disabled")

Entity-level (one event per affected target entity):
    win           — this rule became the winning rule for the entity
    lose          — this rule stopped being the winning rule for the entity
                    (``reason``: "deactivated" | "disabled" | "outranked" |
                    "overridden")
    override      — a manual change created/changed an override (phantom);
                    ``confirmed`` is true when it was a confirmation
                    (``confirm_within``)
    resume        — an override ended and the rule controls the entity again;
                    ``confirm_until`` is set when a confirmation window opened

Cancellation pairs
------------------
An event stops a still-running run of its opposite hook for the same rule
(and the same entity for entity-level hooks), subject to that hook's
``cancel_on``: activation ↔ deactivation, win ↔ lose, override ↔ resume.

Template variables (passed to HA as script run variables)
----------------------------------------------------------
``rule`` (id, name, priority), ``hook``, ``entity_id`` ("" for rule-level
hooks), ``targets``, ``desired``, ``winner``, ``previous_winner``, ``reason``,
``override_properties``, ``confirmed``, ``confirm_until``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .arbitrator import Intent
from .models import EntityTarget, Hook, Rule
from .override import PhantomState

PHANTOM_PREFIX = "__phantom__"

# entry kind → exit kind (and reverse) for automatic cancellation
CANCEL_PAIRS: dict[str, str] = {
    "activation": "deactivation",
    "deactivation": "activation",
    "win": "lose",
    "lose": "win",
    "override": "resume",
    "resume": "override",
}

RULE_LEVEL_KINDS = frozenset({"activation", "deactivation"})


def _is_user_rule(rule_id: str | None) -> bool:
    return bool(rule_id and not rule_id.startswith(PHANTOM_PREFIX))


# ---------------------------------------------------------------------------
# Hook event
# ---------------------------------------------------------------------------

@dataclass
class HookEvent:
    """One hook event produced by a single engine evaluation cycle."""
    kind: str
    rule: Rule
    entity_id: str | None
    reason: str | None = None
    winner: str | None = None
    previous_winner: str | None = None
    override_properties: dict[str, Any] = field(default_factory=dict)
    confirmed: bool | None = None       # override: was it a confirmation?
    confirm_until: str | None = None    # resume: ISO end of confirmation window


# ---------------------------------------------------------------------------
# Event detection
# ---------------------------------------------------------------------------

def detect_hook_events(
    prev_active_rule_ids: set[str],
    curr_active_rule_ids: set[str],
    prev_phantoms: dict[str, PhantomState],
    curr_phantoms: dict[str, PhantomState],
    rules_by_id: dict[str, Rule],
    curr_intents: dict[str, Intent],
    prev_winners: dict[str, str] | None = None,
    cleared: set[str] | frozenset[str] = frozenset(),
) -> list[HookEvent]:
    """Return hook events that occurred between two consecutive engine cycles.

    Args:
        prev_active_rule_ids: Rule IDs active in the previous cycle.
        curr_active_rule_ids: Rule IDs active in this cycle.
        prev_phantoms:        Phantom state from the previous cycle.
        curr_phantoms:        Phantom state after this cycle's override processing.
        rules_by_id:          All user rules, keyed by ID.  Rules missing here
                              (deleted on reload) never fire hooks.
        curr_intents:         Final winning intents of this cycle (incl. phantoms).
        prev_winners:         entity_id → winning rule ID of the previous cycle.
                              ``None`` skips win/lose detection (no baseline yet).
        cleared:              Entities whose override was cleared by request
                              (panel / rules.cancel_override): ``resume`` gets
                              reason ``cleared`` instead of ``resumed``.

    Exit events (deactivation, lose, resume) are listed before entry events so
    cancellations are processed before new runs start.
    """
    exits: list[HookEvent] = []
    entries: list[HookEvent] = []

    # --- Rule-level: activation and deactivation ----------------------------
    for rule_id in sorted(curr_active_rule_ids - prev_active_rule_ids):
        rule = rules_by_id.get(rule_id)
        if rule is not None:
            entries.append(HookEvent("activation", rule, None))

    for rule_id in sorted(prev_active_rule_ids - curr_active_rule_ids):
        rule = rules_by_id.get(rule_id)
        if rule is not None:
            reason = "disabled" if not rule.enabled else "deactivated"
            exits.append(HookEvent("deactivation", rule, None, reason=reason))

    # --- Entity-level: win and lose -----------------------------------------
    if prev_winners is not None:
        curr_winners = {eid: intent.rule.id for eid, intent in curr_intents.items()}
        for eid in sorted(set(prev_winners) | set(curr_winners)):
            prev_w = prev_winners.get(eid)
            curr_w = curr_winners.get(eid)
            if prev_w == curr_w:
                continue
            if _is_user_rule(prev_w) and prev_w in rules_by_id:
                rule = rules_by_id[prev_w]
                if not rule.enabled:
                    reason = "disabled"
                elif prev_w not in curr_active_rule_ids:
                    reason = "deactivated"
                elif curr_w is not None and not _is_user_rule(curr_w):
                    reason = "overridden"
                else:
                    reason = "outranked"
                exits.append(HookEvent(
                    "lose", rule, eid, reason=reason, winner=curr_w, previous_winner=prev_w,
                ))
            if _is_user_rule(curr_w) and curr_w in rules_by_id:
                entries.append(HookEvent(
                    "win", rules_by_id[curr_w], eid, winner=curr_w, previous_winner=prev_w,
                ))

    # --- Entity-level: override ---------------------------------------------
    for entity_id, curr_phantom in curr_phantoms.items():
        rule = rules_by_id.get(curr_phantom.overridden_rule_id)
        if rule is None:
            continue
        props = {k: v.value for k, v in curr_phantom.properties.items()}
        prev_phantom = prev_phantoms.get(entity_id)

        # New override, or re-override (entity moved to a different state)
        if prev_phantom is None or curr_phantom.properties != prev_phantom.properties:
            entries.append(HookEvent(
                "override", rule, entity_id,
                override_properties=props, confirmed=curr_phantom.confirmed,
            ))

    # --- Entity-level: resume -----------------------------------------------
    for entity_id, prev_phantom in prev_phantoms.items():
        if entity_id not in curr_phantoms and entity_id in curr_intents:
            rule = rules_by_id.get(prev_phantom.overridden_rule_id)
            if rule is not None:
                reason = "cleared" if entity_id in cleared else "resumed"
                exits.append(HookEvent("resume", rule, entity_id, reason=reason))

    return exits + entries


# ---------------------------------------------------------------------------
# Hook selection and variables
# ---------------------------------------------------------------------------

def select_hook(rule: Rule, kind: str) -> Hook | None:
    """Return the rule's hook for an event kind, or None."""
    return getattr(rule, f"on_{kind}", None)


def rule_hooks(rule: Rule) -> dict[str, Hook]:
    """All hooks a rule defines, keyed by event kind."""
    kinds = ("activation", "deactivation", "win", "lose", "override", "resume")
    return {k: h for k in kinds if (h := select_hook(rule, k)) is not None}


def desired_for(rule: Rule, entity_id: str | None) -> dict[str, Any]:
    """The rule's desired property values for one entity."""
    if not entity_id:
        return {}
    out: dict[str, Any] = {}
    for target in rule.desired:
        if isinstance(target, EntityTarget) and target.entity_id == entity_id:
            out.update({k: v.value for k, v in target.properties.items()})
    return out


def hook_variables(event: HookEvent) -> dict[str, Any]:
    """Variables available to the hook's templates and actions."""
    rule = event.rule
    return {
        "rule": {"id": rule.id, "name": rule.name, "priority": rule.priority},
        "hook": event.kind,
        "entity_id": event.entity_id or "",
        "targets": sorted(rule.explicit_target_entity_ids()),
        "desired": desired_for(rule, event.entity_id),
        "winner": event.winner,
        "previous_winner": event.previous_winner,
        "reason": event.reason,
        "override_properties": dict(event.override_properties),
        "confirmed": event.confirmed,
        "confirm_until": event.confirm_until,
    }
