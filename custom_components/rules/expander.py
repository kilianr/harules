"""Label-expanded targets.

At load time, LabelTarget entries (domain + labels → properties) are expanded
into concrete EntityTarget lists by matching against the HA entity registry.

The expansion is a pure function of the rule list and a lightweight entity
snapshot, making it fully unit-testable without HA.

The HA integration layer queries er.async_get(hass) and converts each
er.RegistryEntry to an EntityEntry before calling expand_rules().

Public API
----------
EntityEntry
    Minimal entity-registry row needed for expansion.

expand_rules(rules, entities) → list[Rule]
    Return a new rule list with all LabelTargets replaced by EntityTargets.
    Input rules are never mutated.

validate_no_readonly_overlap(rules) → list[str]
drop_readonly_overlap(rules) → (rules, list[str])  — used by the engine after expansion
expand_templates(rules, area_groups, registry) → (rules, list[str])  — rule templates
    Return error strings for any entity that appears in both a condition and
    a desired block — catches violations introduced by label expansion that
    could not be detected at schema-validation time.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .models import EntityTarget, LabelTarget, Rule


@dataclass
class EntityEntry:
    """Minimal entity-registry row for label expansion."""
    entity_id: str
    labels: frozenset[str]

    @property
    def domain(self) -> str:
        return self.entity_id.split(".")[0]


def expand_rules(rules: list[Rule], entities: list[EntityEntry]) -> list[Rule]:
    """Replace every LabelTarget in every rule with matching EntityTargets.

    Returns a new list; input rules are not mutated.  A LabelTarget that
    matches no entities expands to nothing — the rule remains valid and
    simply has no targets for that label group (entities may be added later).
    """
    return [_expand_rule(rule, entities) for rule in rules]


def validate_no_readonly_overlap(rules: list[Rule]) -> list[str]:
    """Return error messages for read-only constraint violations.

    Checks that no entity introduced by label expansion appears in both the
    condition tree and the desired block of the same rule.  config.py catches
    this for explicit EntityTargets; this function handles the post-expansion
    case where the violation was invisible until entity IDs were known.
    """
    errors: list[str] = []
    for rule in rules:
        overlap = rule.condition_entities() & rule.explicit_target_entity_ids()
        for entity_id in sorted(overlap):
            errors.append(
                f"Rule '{rule.id}': '{entity_id}' appears in both "
                f"condition and desired (introduced by label expansion)."
            )
    return errors


def expand_templates(
    rules: list[Rule], area_groups: dict[str, Any], registry: Any,
) -> tuple[list[Rule], list[str]]:
    """Replace rule templates by their instances.

    Instances are parsed like hand-written rules; an instance that fails to
    parse, whose id is taken, or that would control an entity another instance
    of the same template already controls is skipped with an error.  A
    template without any instance is reported too.
    """
    from .config import ConfigError, _parse_rule  # noqa: PLC0415
    from .templates import items_for, render_instance, unknown_placeholders  # noqa: PLC0415

    taken = {r.id for r in rules if r.for_each is None}
    out: list[Rule] = []
    errors: list[str] = []
    for rule in rules:
        if rule.for_each is None:
            out.append(rule)
            continue
        controlled: dict[str, str] = {}
        count = 0
        for item in items_for(rule.for_each, area_groups, registry):
            raw = render_instance(rule.template or {}, rule.id, item, registry)
            if raw is None:
                continue  # nothing to check or nothing to control for this item
            left = unknown_placeholders(raw)
            if left:
                errors.append(f"rule template '{rule.id}', {item.name}: unknown placeholders "
                              f"{sorted('[[' + p + ']]' for p in left)}")
                continue
            try:
                inst = _parse_rule(raw, f"{rule.source_file}:{rule.id}[{item.id}]")
            except ConfigError as exc:
                errors.append(f"rule template '{rule.id}', {item.name}: {exc}")
                continue
            if inst.id in taken:
                errors.append(f"rule template '{rule.id}': instance id '{inst.id}' is already used")
                continue
            clash = [e for e in inst.explicit_target_entity_ids() if e in controlled]
            if clash:
                errors.append(
                    f"rule template '{rule.id}', {item.name}: {clash[0]} is already controlled by "
                    f"'{controlled[clash[0]]}' — skipped (each entity may belong to one item)"
                )
                continue
            for e in inst.explicit_target_entity_ids():
                controlled[e] = inst.id
            inst.source_file = rule.source_file
            inst.template_id = rule.id
            inst.template_item = item.name
            inst.enabled = rule.enabled
            taken.add(inst.id)
            out.append(inst)
            count += 1
        if count == 0:
            errors.append(f"rule template '{rule.id}' applies to nothing (check its for_each filter and selectors)")
    return out, errors


def drop_readonly_overlap(rules: list[Rule]) -> tuple[list[Rule], list[str]]:
    """Remove expanded targets that are also condition entities of their rule.

    Conditions are read-only: a label target must never make a rule
    write to an entity its own conditions read.  Returns the cleaned rules and
    an error message per removed target.
    """
    errors = validate_no_readonly_overlap(rules)
    if not errors:
        return rules, []
    cleaned: list[Rule] = []
    for rule in rules:
        overlap = rule.condition_entities() & rule.explicit_target_entity_ids()
        if overlap:
            rule = replace(rule, desired=[
                t for t in rule.desired
                if not (isinstance(t, EntityTarget) and t.entity_id in overlap)
            ])
        cleaned.append(rule)
    return cleaned, [f"{e} The target was removed from the rule." for e in errors]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _expand_rule(rule: Rule, entities: list[EntityEntry]) -> Rule:
    expanded: list[Any] = []
    for target in rule.desired:
        if isinstance(target, LabelTarget):
            expanded.extend(_expand_label_target(target, entities))
        else:
            expanded.append(target)
    return replace(rule, desired=expanded)


def _expand_label_target(
    target: LabelTarget,
    entities: list[EntityEntry],
) -> list[EntityTarget]:
    required = frozenset(target.labels)
    return [
        EntityTarget(entity_id=e.entity_id, properties=target.properties)
        for e in entities
        if e.domain == target.domain and required.issubset(e.labels)
    ]
