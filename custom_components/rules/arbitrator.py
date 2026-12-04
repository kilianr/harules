"""Active-rule collection and priority arbitration.

Pure functions:
    evaluate_rules(...)  → (active per rule, new hysteresis state)   conditions, once per cycle
    select_winners(active_rules) → intents                          priority arbitration
    arbitrate(...)       → both in one call

For each entity targeted by at least one active rule, the rule with the lowest
priority number wins.  The result is an Intent per entity describing what the
engine should enforce.

LabelTargets are skipped here — the engine expands them into EntityTargets
(expander.py) before arbitration.
Rules whose condition evaluates to None (unknown) are treated as inactive.

## Evaluation model — global (entity-independent)

Rule activity is evaluated **globally**: a rule's hysteresis state is tracked
per EntityCondition node, independent of whether the rule is currently winning
the arbitration for any entity.  A rule that is active-but-losing to a higher-
priority rule maintains its hysteresis hold and can become the winner once the
higher-priority rule deactivates.

The alternative (contextual / per-entity) model would only preserve hysteresis
while the rule is the enforcing winner for a given entity.  That model was
considered and rejected.
"""
from __future__ import annotations

import datetime
import logging
import math
from dataclasses import dataclass

from .evaluator import HysteresisState, Snapshot, evaluate
from .models import DesiredProperty, EntityTarget, LabelTarget, Rule

_LOGGER = logging.getLogger(__name__)


@dataclass
class Intent:
    """Desired state for one entity, as determined by the winning rule."""
    entity_id: str
    rule: Rule
    properties: dict[str, DesiredProperty]


def evaluate_rules(
    rules: list[Rule],
    snapshot: Snapshot,
    hysteresis_state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None = None,
    previous: dict[str, bool] | None = None,
    only: set[str] | None = None,
    keep_while_unknown: set[str] | None = None,
) -> tuple[dict[str, bool], HysteresisState]:
    """Evaluate rule conditions — the only place they are evaluated in a cycle.

    Args:
        rules:            All loaded rules (enabled and disabled).
        snapshot:         Current entity states (incl. unavailable ones).
        hysteresis_state: State from the previous cycle.  Never mutated.
        now / local_dt:   Clock values for timers and time conditions.
        previous:         rule id → active, from the previous evaluation.
        only:             Evaluate only these rule ids; every other enabled
                          rule keeps its ``previous`` result.  ``None`` (or a
                          rule missing from ``previous``) means evaluate.
                          The engine passes the rules whose condition entities
                          changed plus every time-dependent rule (see
                          ``volatile_rule_ids``).
        keep_while_unknown: Rules that were active before a restart.  Their
                          condition state (hysteresis) is not persisted, so
                          right after a start a condition entity that is not
                          back yet (an integration still connecting) makes the
                          result unknown.  These rules stay active while their
                          result is unknown; an id is *removed from the set*
                          as soon as its rule has a definite result.

    Returns:
        (active, new_state): rule id → active for every *enabled* rule (an
        unknown result counts as inactive), and the updated hysteresis state.
    """
    state = dict(hysteresis_state)
    active: dict[str, bool] = {}
    for rule in rules:
        if not rule.enabled:
            continue  # no entry: re-enabling forces a fresh evaluation
        if rule.condition is None:
            active[rule.id] = True
        elif only is not None and previous is not None and rule.id not in only and rule.id in previous:
            active[rule.id] = previous[rule.id]
        else:
            result, state = evaluate(rule.condition, snapshot, state, now, local_dt)
            if keep_while_unknown is not None and rule.id in keep_while_unknown:
                if result is None:
                    active[rule.id] = True
                    continue
                keep_while_unknown.discard(rule.id)
            active[rule.id] = result is True  # None (unknown) → inactive
    return active, state


def select_winners(active_rules: list[Rule]) -> dict[str, Intent]:
    """The winning rule per targeted entity among already-active rules.

    Lowest priority number wins.  Two or more ``.inf`` rules claiming the same
    entity collide: both are excluded for it (a finite rule may still win).
    """
    candidates: dict[str, list[tuple[float, Rule, EntityTarget]]] = {}
    for rule in active_rules:
        for target in rule.desired:
            if isinstance(target, LabelTarget):
                continue  # expanded to EntityTargets before arbitration
            assert isinstance(target, EntityTarget)
            candidates.setdefault(target.entity_id, []).append((rule.priority, rule, target))

    intents: dict[str, Intent] = {}
    for entity_id, contenders in candidates.items():
        inf_contenders = [c for c in contenders if math.isinf(c[0]) and c[0] > 0]
        if len(inf_contenders) >= 2:
            names = [r.name for _, r, _ in inf_contenders]
            _LOGGER.warning(
                "harules: infinity-rule collision for %s — rules %s both claim it; "
                "neither will be enforced for this entity",
                entity_id,
                names,
            )
            contenders = [c for c in contenders if not (math.isinf(c[0]) and c[0] > 0)]
            if not contenders:
                continue
        _, winning_rule, winning_target = min(contenders, key=lambda c: c[0])
        intents[entity_id] = Intent(
            entity_id=entity_id, rule=winning_rule, properties=winning_target.properties,
        )
    return intents


def arbitrate(
    rules: list[Rule],
    snapshot: Snapshot,
    hysteresis_state: HysteresisState,
    now: float,
    local_dt: datetime.datetime | None = None,
) -> tuple[dict[str, Intent], HysteresisState]:
    """evaluate_rules + select_winners in one call (all rules evaluated)."""
    active, state = evaluate_rules(rules, snapshot, hysteresis_state, now, local_dt)
    return select_winners([r for r in rules if active.get(r.id)]), state


def volatile_rule_ids(rules: list[Rule]) -> set[str]:
    """Rules whose result can change without a state change of their entities.

    Time conditions, activation/deactivation timers and look-ahead, and
    conditions Home Assistant evaluates (sun, template, …) — the engine
    evaluates these every cycle.
    """
    from .models import (  # noqa: PLC0415
        AllCondition, AnyCondition, EntityCondition, HACondition, NotCondition, TimeCondition,
    )

    def volatile(node: object) -> bool:
        if isinstance(node, (TimeCondition, HACondition)):
            return True
        if isinstance(node, EntityCondition):
            return node.activation is not None or node.deactivation is not None
        if isinstance(node, (AllCondition, AnyCondition)):
            return any(volatile(c) for c in node.children)
        if isinstance(node, NotCondition):
            return volatile(node.child)
        return False

    return {r.id for r in rules if r.condition is not None and volatile(r.condition)}
