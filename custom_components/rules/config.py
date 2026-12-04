"""YAML rule file loading and validation.

Raises ConfigError for any fatal schema violation.
Returns ConfigWarning objects for non-fatal issues (e.g. infinity rule collisions).
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .const import ACTUATABLE_DOMAINS, SCHEMA_VERSION
from .duration import parse_duration
from .properties import DOMAIN_PROPERTIES, supported_properties
from .templates import TemplateError, parse_area_groups, parse_for_each, validate_template
from .models import (
    Activation,
    AllCondition,
    AnyCondition,
    ConditionNode,
    Deactivation,
    DesiredProperty,
    DesiredTarget,
    EntityCondition,
    EntityTarget,
    LabelTarget,
    NotCondition,
    OverridePolicy,
    Rule,
    DEACTIVATION_REASONS,
    Hook,
    LOSE_REASONS,
    TimeCondition,
    HACondition,
    AreaGroup,
    _collect_entities,
)


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------

class _RuleYamlLoader(yaml.SafeLoader):
    """SafeLoader without YAML 1.1 sexagesimal numbers.

    Plain YAML 1.1 reads an unquoted ``22:00`` as the integer 1320 and
    ``timeout: 1:30`` (meant as 1 h 30 min) as 90 — silently.  Here such
    values stay strings, so times and ``H:MM[:SS]`` durations mean what they
    say whether quoted or not.  Everything else resolves as in SafeLoader.
    """


_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_RuleYamlLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_INT_TAG, _FLOAT_TAG)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_RuleYamlLoader.add_implicit_resolver(
    _INT_TAG,
    re.compile(r"^(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+)$"),
    list("-+0123456789"),
)
_RuleYamlLoader.add_implicit_resolver(
    _FLOAT_TAG,
    re.compile(
        r"^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?"
        r"|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)"
        r"|\.(?:nan|NaN|NAN))$"
    ),
    list("-+0123456789."),
)


def load_yaml(text: str) -> Any:
    """Parse rule-file YAML (no sexagesimal numbers — see _RuleYamlLoader)."""
    return yaml.load(text, Loader=_RuleYamlLoader)  # noqa: S506 — SafeLoader subclass


# ---------------------------------------------------------------------------
# Error / warning types
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    """Invalid rule file: the loader skips the whole file and logs this."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass
class ConfigWarning:
    """Non-fatal configuration issue."""
    message: str
    rule_ids: list[str] = field(default_factory=list)
    affected_entities: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_rule_file(path: Path) -> tuple[list[Rule], list[ConfigWarning]]:
    """Load and validate a single YAML rule file.

    Returns (rules, warnings). Raises ConfigError for any fatal error.
    """
    return parse_rule_file_data(_read_yaml(path), path)


def load_rule_file_full(path: Path) -> tuple[list[Rule], list[ConfigWarning], dict[str, AreaGroup]]:
    """load_rule_file plus the file's ``area_groups:`` (used by the engine)."""
    raw = _read_yaml(path)
    rules, warnings = parse_rule_file_data(raw, path)
    return rules, warnings, _parse_file_area_groups(raw, path)


def _parse_file_area_groups(raw: dict[str, Any], path: Path) -> dict[str, AreaGroup]:
    try:
        return parse_area_groups(raw.get("area_groups"))
    except TemplateError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def parse_rule_file_data(raw: Any, path: Path) -> tuple[list[Rule], list[ConfigWarning]]:
    """Validate already-parsed rule-file data exactly as load_rule_file would.

    Used by the editor to check a modified file *before* writing it, so a save
    can never produce a file the loader would reject (which would silently drop
    every rule in that file on reload).
    """
    _validate_top_level(raw, path)
    _parse_file_area_groups(raw, path)

    rules: list[Rule] = []
    seen_ids: set[str] = set()

    for i, raw_rule in enumerate(raw.get("rules", [])):
        rule = _parse_rule(raw_rule, f"{path}:rules[{i}]")
        rule.source_file = path
        if rule.id in seen_ids:
            raise ConfigError(f"{path}: duplicate rule id '{rule.id}'")
        seen_ids.add(rule.id)
        rules.append(rule)

    warnings = _cross_validate(rules, path)
    return rules, warnings


# ---------------------------------------------------------------------------
# Top-level structure
# ---------------------------------------------------------------------------

_TOP_LEVEL_KNOWN = {"version", "rules", "area_groups"}


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            raw = load_yaml(f.read())
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file: {exc}") from exc
    return raw if raw is not None else {}


def _validate_top_level(raw: Any, path: Path) -> None:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: file must be a YAML mapping")

    unknown = set(raw) - _TOP_LEVEL_KNOWN
    if unknown:
        raise ConfigError(f"{path}: unknown top-level fields: {sorted(unknown)}")

    if "version" not in raw:
        raise ConfigError(f"{path}: missing required field 'version'")
    if raw["version"] != SCHEMA_VERSION:
        raise ConfigError(
            f"{path}: unsupported schema version {raw['version']!r}, expected {SCHEMA_VERSION}"
        )

    if "rules" not in raw:
        raise ConfigError(f"{path}: missing required field 'rules'")
    if not isinstance(raw["rules"], list):
        raise ConfigError(f"{path}.rules: must be a list")


# ---------------------------------------------------------------------------
# Rule parsing
# ---------------------------------------------------------------------------

_RULE_REQUIRED = {"id", "name", "priority", "desired"}
_RULE_OPTIONAL = {
    "enabled",
    "for_each",
    "conditions",
    "cancel_overrides_on_activate",
    "on_activation",
    "on_deactivation",
    "on_win",
    "on_lose",
    "on_override",
    "on_resume",
    "override",
}
_RULE_KNOWN = _RULE_REQUIRED | _RULE_OPTIONAL
_RULE_ID_RE = re.compile(r"^[a-z0-9_]+$")
_TIME_OF_DAY_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def _parse_rule(raw: Any, path: str) -> Rule:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: rule must be a mapping, got {type(raw).__name__}")
    if "for_each" in raw:
        return _parse_template(raw, path)
    if isinstance(raw.get("desired"), dict) and "target" in raw["desired"]:
        raise ConfigError(
            f"{path}.desired.target: a selector target needs 'for_each' (rule templates)"
        )

    unknown = set(raw) - _RULE_KNOWN
    if unknown:
        raise ConfigError(f"{path}: unknown fields: {sorted(unknown)}")

    for req in _RULE_REQUIRED:
        if req not in raw:
            raise ConfigError(f"{path}: missing required field '{req}'")

    rule_id = raw["id"]
    if not isinstance(rule_id, str) or not _RULE_ID_RE.match(rule_id):
        raise ConfigError(
            f"{path}.id: must use lowercase letters, digits and '_' (e.g. heating_off_window)"
        )
    if rule_id.startswith("__"):
        raise ConfigError(f"{path}.id: ids starting with '__' are reserved for HArules")

    ctx = f"{path}[{rule_id}]"  # richer context for nested errors

    name = raw["name"]
    if not isinstance(name, str):
        raise ConfigError(f"{ctx}.name: must be a string")

    priority = _parse_priority(raw["priority"], f"{ctx}.priority")
    is_infinity = math.isinf(priority) and priority > 0

    if is_infinity and "conditions" in raw:
        raise ConfigError(
            f"{ctx}: infinity rules (priority: .inf) may not have 'conditions:'"
        )

    condition: ConditionNode | None = None
    if "conditions" in raw:
        condition = _parse_conditions(raw["conditions"], f"{ctx}.conditions")
        _assign_condition_keys(condition, rule_id)

    desired = _parse_desired(raw["desired"], f"{ctx}.desired")

    # Condition entities must not appear as explicit targets
    if condition is not None:
        cond_entities = _collect_entities(condition)
        for target in desired:
            if isinstance(target, EntityTarget) and target.entity_id in cond_entities:
                raise ConfigError(
                    f"{ctx}: '{target.entity_id}' appears in both 'conditions:' and 'desired:'. "
                    f"Condition entities are read-only and may not be targets."
                )

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{ctx}.enabled: must be a boolean")

    cancel = raw.get("cancel_overrides_on_activate", False)
    if not isinstance(cancel, bool):
        raise ConfigError(f"{ctx}.cancel_overrides_on_activate: must be a boolean")

    hooks = {
        kind: _parse_hook(raw.get(f"on_{kind}"), f"{ctx}.on_{kind}", kind)
        for kind in ("activation", "deactivation", "win", "lose", "override", "resume")
    }

    override_policy: OverridePolicy | None = None
    if "override" in raw:
        override_policy = _parse_override(raw["override"], f"{ctx}.override")

    return Rule(
        id=rule_id,
        name=name,
        priority=priority,
        enabled=enabled,
        condition=condition,
        desired=desired,
        cancel_overrides_on_activate=cancel,
        on_activation=hooks["activation"],
        on_deactivation=hooks["deactivation"],
        on_win=hooks["win"],
        on_lose=hooks["lose"],
        on_override=hooks["override"],
        on_resume=hooks["resume"],
        override_policy=override_policy,
    )


def _parse_template(raw: dict[str, Any], path: str) -> Rule:
    """A rule template.

    Validated through a stand-in instance (selectors → probe entities), so a
    template with errors is rejected at load time like any rule.  The engine
    expands it later (expander.expand_templates).
    """
    ctx = f"{path}[{raw.get('id')}]"
    try:
        for_each = parse_for_each(raw["for_each"])
        probe = validate_template(raw, for_each)
    except TemplateError as exc:
        raise ConfigError(f"{ctx}.for_each/selectors: {exc}") from exc
    rule = _parse_rule(probe, path)
    rule.for_each = for_each
    rule.template = copy.deepcopy(raw)
    rule.desired = []  # resolved per item at expansion
    return rule


# ---------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------

def _parse_priority(raw: Any, path: str) -> float:
    if isinstance(raw, bool):
        raise ConfigError(f"{path}: must be a number, not a boolean")
    if isinstance(raw, (int, float)):
        value = float(raw)
        if math.isnan(value):
            raise ConfigError(f"{path}: priority must not be NaN")
        # Positive infinity is the infinity-rule sentinel — allowed.
        # Negative infinity has no defined meaning — reject.
        if math.isinf(value) and value < 0:
            raise ConfigError(f"{path}: negative infinity is not a valid priority")
        if not math.isinf(value) and value == 0.0:
            raise ConfigError(
                f"{path}: priority 0 is reserved for engine-generated phantom rules"
            )
        return value
    raise ConfigError(f"{path}: must be a number (e.g. 10.0, -50.0, .inf), got {type(raw).__name__!r}")


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------

# HA condition types HArules evaluates, and the keys each accepts.  The HArules
# extras (activation, deactivation, days_of_month) are not part of HA's schema;
# HA's condition editor shows such conditions in YAML mode, without losing them.
_COND_COMMON = {"condition", "alias", "note", "enabled"}
_COND_KNOWN: dict[str, set[str]] = {
    "state": _COND_COMMON | {"entity_id", "state", "attribute", "match", "for",
                             "activation", "deactivation"},
    "numeric_state": _COND_COMMON | {"entity_id", "attribute", "above", "below",
                                     "value_template", "activation", "deactivation"},
    "time": _COND_COMMON | {"after", "before", "weekday", "days_of_month"},
    "and": _COND_COMMON | {"conditions"},
    "or": _COND_COMMON | {"conditions"},
    "not": _COND_COMMON | {"conditions"},
}
_LOGICAL_SHORTHAND = ("and", "or", "not")
_ACTIVATION_KNOWN = {"offset", "anticipation_event"}
_DEACTIVATION_KNOWN = {"below", "above", "offset", "unavailable_after", "anticipation_event"}
_VALID_WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# Auto-detected anticipation_event for known entities.
# Maps (entity_id_or_domain, state_value, is_activation) → attribute name.
_BUILTIN_ANTICIPATION_EVENTS: dict[tuple[str, str, bool], str] = {
    ("sun.sun", "above_horizon", True): "next_rising",
    ("sun.sun", "above_horizon", False): "next_setting",
    ("sun.sun", "below_horizon", True): "next_setting",
    ("sun.sun", "below_horizon", False): "next_rising",
}


def _auto_detect_anticipation_event(
    entity: str, state: Any, is_activation: bool
) -> str | None:
    """Return the auto-detected anticipation_event attribute name, or None."""
    if isinstance(state, str):
        result = _BUILTIN_ANTICIPATION_EVENTS.get((entity, state, is_activation))
        if result is not None:
            return result
    # calendar.* entities: start_time for activation, end_time for deactivation.
    if entity.startswith("calendar.") and state == "on":
        return "start_time" if is_activation else "end_time"
    return None


def _assign_condition_keys(node: ConditionNode, prefix: str) -> None:
    """Give every EntityCondition a stable hysteresis key (see EntityCondition.key)."""
    if isinstance(node, EntityCondition):
        definition = (node.entity, node.state, node.attribute, node.above, node.below,
                      node.activation, node.deactivation)
        node.key = f"{prefix}|{definition!r}"
    elif isinstance(node, (AllCondition, AnyCondition)):
        for i, child in enumerate(node.children):
            _assign_condition_keys(child, f"{prefix}/{i}")
    elif isinstance(node, NotCondition):
        _assign_condition_keys(node.child, f"{prefix}/not")


def _parse_conditions(raw: Any, path: str) -> ConditionNode:
    """Parse a rule's ``conditions:`` (a list of HA conditions, implicit AND)."""
    items = raw if isinstance(raw, list) else [raw]
    children = [
        node for i, item in enumerate(items)
        if (node := _parse_ha_condition(item, f"{path}[{i}]")) is not None
    ]
    return children[0] if len(children) == 1 else AllCondition(children=children)


def _parse_ha_condition(raw: Any, path: str) -> ConditionNode | None:
    """Parse one HA condition.  Returns None for a disabled one (``enabled: false``)."""
    if isinstance(raw, str):
        # HA's template shorthand: `- "{{ is_state('sun.sun', 'below_horizon') }}"`
        raw = {"condition": "template", "value_template": raw}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: condition must be a mapping, got {type(raw).__name__!r}")

    if "condition" not in raw:
        # HA shorthand: `- or: [...]` / `- and: [...]` / `- not: [...]`
        keys = [k for k in _LOGICAL_SHORTHAND if k in raw]
        if len(keys) != 1:
            raise ConfigError(
                f"{path}: missing 'condition:' (e.g. state, numeric_state, time, sun, template, and, or, not)"
            )
        kind = keys[0]
        raw = {**{k: v for k, v in raw.items() if k != kind}, "condition": kind,
               "conditions": raw[kind]}

    kind = raw["condition"]
    if not isinstance(kind, str) or not kind:
        raise ConfigError(f"{path}.condition: must be a condition type")
    if kind == "trigger":
        raise ConfigError(
            f"{path}: 'trigger' conditions only work in automations (they test what "
            "triggered the automation); a rule has no trigger"
        )
    if _delegate_to_ha(kind, raw):
        return _parse_delegated_condition(raw, path, kind)
    unknown = set(raw) - _COND_KNOWN[kind]
    if unknown:
        raise ConfigError(f"{path}: unknown fields in {kind} condition: {sorted(unknown)}")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{path}.enabled: must be a boolean")
    for key in ("alias", "note"):
        if key in raw and not isinstance(raw[key], str):
            raise ConfigError(f"{path}.{key}: must be a string")

    if kind == "state":
        node: ConditionNode = _parse_state_condition(raw, path)
    elif kind == "numeric_state":
        node = _parse_numeric_state_condition(raw, path)
    elif kind == "time":
        node = _parse_time_condition(raw, path)
    else:
        items = raw.get("conditions")
        if not isinstance(items, list):
            raise ConfigError(f"{path}.conditions: must be a list of conditions")
        children = [
            child for i, item in enumerate(items)
            if (child := _parse_ha_condition(item, f"{path}.conditions[{i}]")) is not None
        ]
        if kind == "and":
            node = AllCondition(children=children)
        elif kind == "or":
            node = AnyCondition(children=children)
        else:  # HA `not`: true when none of the conditions is true
            node = NotCondition(
                child=children[0] if len(children) == 1 else AnyCondition(children=children)
            )

    # Disabled conditions are validated but ignored, as in HA.
    return node if enabled else None


# HArules-only keys a delegated condition can't have (HA doesn't know them).
_HARULES_ONLY_KEYS = ("activation", "deactivation", "days_of_month")


def _delegate_to_ha(kind: str, raw: dict[str, Any]) -> bool:
    """True when Home Assistant evaluates this condition instead of HArules."""
    if kind not in _COND_KNOWN:
        return True  # sun, zone, template, device, integration conditions, …
    if kind == "numeric_state" and "value_template" in raw:
        return True
    if kind == "time":
        return any(
            isinstance(raw.get(key), str) and _ENTITY_ID_RE.match(raw[key])
            for key in ("after", "before")
        )
    return False


def _parse_delegated_condition(raw: dict[str, Any], path: str, kind: str) -> HACondition | None:
    """A condition HA evaluates.  HA validates the details when rules load."""
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{path}.enabled: must be a boolean")
    extras = [k for k in _HARULES_ONLY_KEYS if k in raw]
    if extras:
        raise ConfigError(
            f"{path}: {', '.join(extras)} can't be used on a '{kind}' condition — "
            "Home Assistant evaluates it, and HArules timing needs a single entity "
            "value to follow (use a state / numeric_state condition)"
        )
    if not enabled:
        return None
    return HACondition(kind=kind, config=dict(raw), entities=_referenced_entities(raw))


def _referenced_entities(raw: dict[str, Any]) -> frozenset[str]:
    """Entity ids a delegated condition names (they become read-only and tracked)."""
    found: set[str] = set()

    def add(value: Any) -> None:
        if isinstance(value, str):
            found.update(part.strip() for part in value.split(","))
        elif isinstance(value, list):
            for item in value:
                add(item)

    add(raw.get("entity_id"))
    add(raw.get("zone"))
    if isinstance(raw.get("target"), dict):
        add(raw["target"].get("entity_id"))
    for key in ("above", "below", "after", "before"):
        if isinstance(raw.get(key), str):
            add(raw[key])
    return frozenset(e for e in found if _ENTITY_ID_RE.match(e))


def _entity_ids(raw: Any, path: str) -> list[str]:
    """HA ``entity_id``: one id, a comma-separated string, or a list."""
    if isinstance(raw, str):
        ids = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list):
        ids = raw
    else:
        raise ConfigError(f"{path}: required (an entity id or a list of entity ids)")
    if not ids:
        raise ConfigError(f"{path}: at least one entity id is required")
    for i, eid in enumerate(ids):
        if not isinstance(eid, str) or not _ENTITY_ID_RE.match(eid):
            raise ConfigError(f"{path}[{i}]: {eid!r} is not a valid entity id")
    return list(ids)


def _combine(nodes: list[EntityCondition], match_any: bool) -> ConditionNode:
    """One node per entity: a single node, or an AND (OR with match: any) of them."""
    if len(nodes) == 1:
        return nodes[0]
    return AnyCondition(children=list(nodes)) if match_any else AllCondition(children=list(nodes))


def _parse_attribute(raw: dict[str, Any], path: str) -> str | None:
    attribute = raw.get("attribute")
    if attribute is not None and (not isinstance(attribute, str) or not attribute):
        raise ConfigError(f"{path}.attribute: must be a non-empty string")
    return attribute


def _parse_state_condition(raw: dict[str, Any], path: str) -> ConditionNode:
    entities = _entity_ids(raw.get("entity_id"), f"{path}.entity_id")
    attribute = _parse_attribute(raw, path)

    if "state" not in raw or raw["state"] is None:
        raise ConfigError(f"{path}.state: required")
    raw_states = raw["state"] if isinstance(raw["state"], list) else [raw["state"]]
    if not raw_states:
        raise ConfigError(f"{path}.state: at least one state is required")
    states: list[Any] = []
    for i, value in enumerate(raw_states):
        if isinstance(value, bool):
            # YAML 1.1 reads unquoted on/off/yes/no as booleans.
            value = "on" if value else "off"
        if not isinstance(value, (str, int, float)):
            raise ConfigError(f"{path}.state[{i}]: must be a string or number")
        states.append(value)
    state: Any = states[0] if len(states) == 1 else tuple(states)

    match = raw.get("match", "all")
    if match not in ("all", "any"):
        raise ConfigError(f"{path}.match: must be 'all' or 'any'")

    # Anticipation auto-detection (sun.sun, calendars) needs one entity and one state.
    hint_entity = entities[0] if len(entities) == 1 else ""
    hint_state = state if len(states) == 1 else None

    activation: Activation | None = None
    if "activation" in raw:
        activation = _parse_activation(raw["activation"], hint_entity, hint_state, f"{path}.activation")
    if raw.get("for") is not None:
        hold = _parse_duration_field(raw["for"], f"{path}.for")
        if activation is not None and activation.offset is not None:
            raise ConfigError(
                f"{path}: use either 'for' or 'activation.offset', not both"
            )
        activation = Activation(offset=hold)

    deactivation: Deactivation | None = None
    if "deactivation" in raw:
        deactivation = _parse_deactivation(
            raw["deactivation"], hint_entity, hint_state, f"{path}.deactivation", numeric=False,
        )

    nodes = [
        EntityCondition(entity=eid, state=state, attribute=attribute,
                        activation=activation, deactivation=deactivation)
        for eid in entities
    ]
    return _combine(nodes, match_any=match == "any")


def _parse_threshold(raw: dict[str, Any], key: str, path: str) -> float | str | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(f"{path}.{key}: must be a number or an entity id")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
        if _ENTITY_ID_RE.match(value):
            return value
    raise ConfigError(f"{path}.{key}: must be a number or an entity id")


def _parse_numeric_state_condition(raw: dict[str, Any], path: str) -> ConditionNode:
    entities = _entity_ids(raw.get("entity_id"), f"{path}.entity_id")
    attribute = _parse_attribute(raw, path)
    above = _parse_threshold(raw, "above", path)
    below = _parse_threshold(raw, "below", path)
    if above is None and below is None:
        raise ConfigError(f"{path}: numeric_state needs 'above' and/or 'below'")

    hint_entity = entities[0] if len(entities) == 1 else ""
    activation = (
        _parse_activation(raw["activation"], hint_entity, None, f"{path}.activation")
        if "activation" in raw else None
    )
    deactivation = (
        _parse_deactivation(raw["deactivation"], hint_entity, None, f"{path}.deactivation")
        if "deactivation" in raw else None
    )
    nodes = [
        EntityCondition(entity=eid, attribute=attribute, above=above, below=below,
                        activation=activation, deactivation=deactivation)
        for eid in entities
    ]
    return _combine(nodes, match_any=False)


def _parse_activation(raw: Any, entity: str, state: Any, path: str) -> Activation:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: must be a mapping")
    unknown = set(raw) - _ACTIVATION_KNOWN
    if unknown:
        raise ConfigError(f"{path}: unknown fields: {sorted(unknown)}")

    offset = raw.get("offset")
    anticipation_event = raw.get("anticipation_event")

    if offset is None and anticipation_event is None:
        raise ConfigError(
            f"{path}: activation must specify at least 'offset'"
        )

    if offset is not None:
        offset = _parse_duration_field(offset, f"{path}.offset", allow_negative=True)
        offset_secs = parse_duration(offset)

        if offset_secs < 0:
            if anticipation_event is not None:
                if not isinstance(anticipation_event, str) or not anticipation_event:
                    raise ConfigError(f"{path}.anticipation_event: must be a non-empty string")
            else:
                # Try auto-detect for known entity types
                detected = _auto_detect_anticipation_event(entity, state, is_activation=True)
                if detected is None:
                    raise ConfigError(
                        f"{path}: negative 'offset' requires 'anticipation_event' — "
                        f"specify the entity attribute holding the next-event datetime, "
                        f"or use sun.sun / a calendar entity for auto-detection"
                    )
                anticipation_event = detected
        else:
            if anticipation_event is not None:
                raise ConfigError(
                    f"{path}: 'anticipation_event' is only valid with a negative 'offset'"
                )
    else:
        if anticipation_event is not None:
            raise ConfigError(
                f"{path}: 'anticipation_event' requires a negative 'offset'"
            )

    return Activation(offset=offset, anticipation_event=anticipation_event)


def _parse_deactivation(
    raw: Any, entity: str, state: Any, path: str, numeric: bool = True,
) -> Deactivation:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: must be a mapping")
    unknown = set(raw) - _DEACTIVATION_KNOWN
    if unknown:
        raise ConfigError(f"{path}: unknown fields: {sorted(unknown)}")

    below = raw.get("below")
    above = raw.get("above")
    offset = raw.get("offset")
    unavailable_after = raw.get("unavailable_after")
    anticipation_event = raw.get("anticipation_event")

    for key, value in (("below", below), ("above", above)):
        if value is None:
            continue
        if not numeric:
            raise ConfigError(
                f"{path}.{key}: exit thresholds need a numeric_state condition "
                "(a state condition has no number to compare)"
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}.{key}: must be a number")
    if unavailable_after is not None:
        unavailable_after = _parse_duration_field(unavailable_after, f"{path}.unavailable_after")

    if not any([below is not None, above is not None, offset is not None, unavailable_after]):
        raise ConfigError(
            f"{path}: deactivation must specify at least one of: "
            f"below, above, offset, unavailable_after"
        )

    if offset is not None:
        offset = _parse_duration_field(offset, f"{path}.offset", allow_negative=True)
        offset_secs = parse_duration(offset)

        if offset_secs < 0:
            if anticipation_event is not None:
                if not isinstance(anticipation_event, str) or not anticipation_event:
                    raise ConfigError(f"{path}.anticipation_event: must be a non-empty string")
            else:
                detected = _auto_detect_anticipation_event(entity, state, is_activation=False)
                if detected is None:
                    raise ConfigError(
                        f"{path}: negative 'offset' requires 'anticipation_event' — "
                        f"specify the entity attribute holding the next-end datetime, "
                        f"or use sun.sun / a calendar entity for auto-detection"
                    )
                anticipation_event = detected
        else:
            if anticipation_event is not None:
                raise ConfigError(
                    f"{path}: 'anticipation_event' is only valid with a negative 'offset'"
                )
    else:
        if anticipation_event is not None:
            raise ConfigError(
                f"{path}: 'anticipation_event' requires a negative 'offset'"
            )

    return Deactivation(
        below=below, above=above, offset=offset,
        unavailable_after=unavailable_after, anticipation_event=anticipation_event,
    )


def _parse_time_condition(raw: dict[str, Any], path: str) -> TimeCondition:
    """HA ``time`` condition, plus the HArules extra ``days_of_month``."""
    after = _parse_time_of_day(raw["after"], f"{path}.after") if raw.get("after") is not None else None
    before = _parse_time_of_day(raw["before"], f"{path}.before") if raw.get("before") is not None else None

    weekday: list[str] | None = None
    if "weekday" in raw:
        raw_wd = raw["weekday"]
        if isinstance(raw_wd, str):
            raw_wd = [raw_wd]
        if not isinstance(raw_wd, list) or not raw_wd:
            raise ConfigError(f"{path}.weekday: must be a non-empty list of day names")
        for i, wd in enumerate(raw_wd):
            if not isinstance(wd, str) or wd not in _VALID_WEEKDAYS:
                raise ConfigError(
                    f"{path}.weekday[{i}]: {wd!r} is not a valid weekday. "
                    f"Expected one of: {sorted(_VALID_WEEKDAYS)}"
                )
        weekday = list(raw_wd)

    days_of_month: list[int] | None = None
    if "days_of_month" in raw:
        raw_dom = raw["days_of_month"]
        if isinstance(raw_dom, int):
            raw_dom = [raw_dom]
        if not isinstance(raw_dom, list) or not raw_dom:
            raise ConfigError(f"{path}.days_of_month: must be a non-empty list of day numbers (1–31)")
        for i, dom in enumerate(raw_dom):
            if not isinstance(dom, int) or isinstance(dom, bool) or dom == 0 or not (-31 <= dom <= 31):
                raise ConfigError(
                    f"{path}.days_of_month[{i}]: {dom!r} is not a valid day. "
                    f"Expected a non-zero integer between -31 and 31 "
                    f"(negative counts from end of month: -1 = last day)"
                )
        days_of_month = list(raw_dom)

    if after is None and before is None and weekday is None and days_of_month is None:
        raise ConfigError(
            f"{path}: time condition must specify at least one of: "
            f"'after', 'before', 'weekday', 'days_of_month'"
        )

    return TimeCondition(after=after, before=before, weekday=weekday, days_of_month=days_of_month)



# ---------------------------------------------------------------------------
# Desired state
# ---------------------------------------------------------------------------

_LABEL_DESIRED_STRUCTURAL = {"domain", "labels"}


def _parse_desired(raw: Any, path: str) -> list[DesiredTarget]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: must be a mapping")
    if not raw:
        raise ConfigError(f"{path}: must not be empty")

    if "domain" in raw:
        return [_parse_label_desired(raw, path)]
    return [*_parse_entity_desired(raw, path)]


def _parse_label_desired(raw: dict[str, Any], path: str) -> LabelTarget:
    domain = raw["domain"]
    if not isinstance(domain, str):
        raise ConfigError(f"{path}.domain: must be a string")
    if domain not in ACTUATABLE_DOMAINS:
        raise ConfigError(
            f"{path}.domain: '{domain}' is not an actuatable domain. "
            f"Actuatable domains: {sorted(ACTUATABLE_DOMAINS)}"
        )

    labels = raw.get("labels")
    if not isinstance(labels, list) or not labels:
        raise ConfigError(f"{path}.labels: must be a non-empty list of strings")
    for i, lbl in enumerate(labels):
        if not isinstance(lbl, str) or not lbl:
            raise ConfigError(f"{path}.labels[{i}]: must be a non-empty string")

    prop_keys = [k for k in raw if k not in _LABEL_DESIRED_STRUCTURAL]
    properties: dict[str, DesiredProperty] = {}
    for key in prop_keys:
        _check_property(domain, key, f"{path}.{key}")
        properties[key] = _check_property_value(
            domain, key, _parse_desired_property(raw[key], f"{path}.{key}"), f"{path}.{key}",
        )

    if not properties:
        raise ConfigError(f"{path}: label-based desired must specify at least one property")

    return LabelTarget(domain=domain, labels=list(labels), properties=properties)


def _parse_entity_desired(raw: dict[str, Any], path: str) -> list[EntityTarget]:
    targets: list[EntityTarget] = []
    for entity_id, props_raw in raw.items():
        ep = f"{path}.{entity_id}"

        if not isinstance(entity_id, str) or not _ENTITY_ID_RE.match(entity_id):
            raise ConfigError(
                f"{ep}: {entity_id!r} is not a valid entity ID (expected 'domain.name')"
            )

        domain = entity_id.split(".")[0]
        if domain not in ACTUATABLE_DOMAINS:
            raise ConfigError(
                f"{ep}: domain '{domain}' is not actuatable. "
                f"Only {sorted(ACTUATABLE_DOMAINS)} entities may appear in 'desired:'. "
                f"Read-only entities (sensor, binary_sensor, person, weather, …) cannot be targets."
            )

        if not isinstance(props_raw, dict) or not props_raw:
            raise ConfigError(f"{ep}: must be a non-empty mapping of properties")

        properties: dict[str, DesiredProperty] = {}
        for prop_key, prop_val in props_raw.items():
            _check_property(domain, prop_key, f"{ep}.{prop_key}")
            properties[prop_key] = _check_property_value(
                domain, prop_key, _parse_desired_property(prop_val, f"{ep}.{prop_key}"),
                f"{ep}.{prop_key}",
            )

        targets.append(EntityTarget(entity_id=entity_id, properties=properties))

    return targets


def _check_property(domain: str, key: str, path: str) -> None:
    supported = supported_properties(domain)
    if key not in supported:
        raise ConfigError(
            f"{path}: '{key}' is not a property HArules can set on {domain} entities "
            f"(supported: {', '.join(supported)})"
        )


def _check_property_value(domain: str, key: str, prop: DesiredProperty, path: str) -> DesiredProperty:
    """The value must fit the property (properties.py); returns it normalised.

    Catches what would otherwise fail silently at runtime: an unquoted
    ``state: on`` (YAML boolean), typos in a state, text for a number, or a
    tolerance on a non-numeric property.
    """
    spec = DOMAIN_PROPERTIES[domain][key]
    value = prop.value
    options = spec.get("options")
    if isinstance(value, bool):
        if options and {"on", "off"} <= set(options):
            value = "on" if value else "off"
        else:
            raise ConfigError(f"{path}: {value!r} is not valid here — quote the value")
    if spec.get("numeric"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}: must be a number, got {value!r}")
    elif prop.tolerance is not None:
        raise ConfigError(f"{path}.tolerance: only numeric properties can have a tolerance")
    if options and not spec.get("numeric") and str(value) not in options:
        raise ConfigError(f"{path}: {value!r} is not one of {', '.join(options)}")
    if value is prop.value:
        return prop
    return DesiredProperty(value=value, tolerance=prop.tolerance)


def _parse_desired_property(raw: Any, path: str) -> DesiredProperty:
    if isinstance(raw, dict):
        if "value" not in raw:
            raise ConfigError(f"{path}: property mapping must have a 'value' key")
        unknown = set(raw) - {"value", "tolerance"}
        if unknown:
            raise ConfigError(f"{path}: unknown fields in property: {sorted(unknown)}")
        tolerance = raw.get("tolerance")
        if tolerance is not None and (
            isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or tolerance < 0
        ):
            raise ConfigError(f"{path}.tolerance: must be a number ≥ 0")
        return DesiredProperty(value=raw["value"], tolerance=float(tolerance) if tolerance is not None else None)
    return DesiredProperty(value=raw)


# ---------------------------------------------------------------------------
# Override policy
# ---------------------------------------------------------------------------

_OVERRIDE_KNOWN = {"timeout", "confirm_within", "timeout_after_confirmed"}


def _parse_duration_field(raw: Any, path: str, allow_negative: bool = False) -> str:
    """Validate a duration at load time; return it as a string.

    Accepts "10s" / "5min" / "1:30:00", a bare number (seconds) and HA's
    mapping form ``{hours: 1, minutes: 30}``.
    """
    if isinstance(raw, bool):
        raise ConfigError(f"{path}: must be a duration like '10s', '15min' or '0:15:00'")
    if isinstance(raw, dict):
        raw = _duration_from_dict(raw, path)
    if isinstance(raw, (int, float)):
        raw = f"{raw}s"
    if not isinstance(raw, str):
        raise ConfigError(f"{path}: must be a duration like '10s', '15min' or '0:15:00'")
    try:
        seconds = parse_duration(raw)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if seconds < 0 and not allow_negative:
        raise ConfigError(f"{path}: must not be negative")
    return raw


_DURATION_DICT_UNITS = {
    "days": 86400.0, "hours": 3600.0, "minutes": 60.0, "seconds": 1.0, "milliseconds": 0.001,
}


def _duration_from_dict(raw: dict[str, Any], path: str) -> str:
    """HA's duration mapping (``{hours: 0, minutes: 5}``, as written by HA's
    duration selector) → a compact duration string such as ``"300s"``."""
    unknown = set(raw) - set(_DURATION_DICT_UNITS)
    if unknown or not raw:
        raise ConfigError(
            f"{path}: duration mapping takes {', '.join(_DURATION_DICT_UNITS)}"
        )
    total = 0.0
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}.{key}: must be a number")
        total += value * _DURATION_DICT_UNITS[key]
    return f"{int(total) if total == int(total) else total}s"


def _parse_time_of_day(raw: Any, path: str) -> str:
    """Validate a time of day; return it as ``"HH:MM"`` / ``"HH:MM:SS"``.

    ``7:05`` is accepted and padded to ``07:05`` (the loader keeps unquoted
    times as strings, see _RuleYamlLoader).
    """
    if not isinstance(raw, str):
        raise ConfigError(f"{path}: must be a time like \"22:00\"")
    m = _TIME_OF_DAY_RE.match(raw.strip())
    if m:
        raw = ":".join(part.zfill(2) for part in m.groups() if part is not None)
    import datetime  # noqa: PLC0415
    try:
        datetime.time.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"{path}: {raw!r} is not a valid time (expected \"HH:MM\" or \"HH:MM:SS\")") from exc
    return str(raw)


def _parse_override(raw: Any, path: str) -> OverridePolicy:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: must be a mapping")

    unknown = set(raw) - _OVERRIDE_KNOWN
    if unknown:
        raise ConfigError(f"{path}: unknown fields: {sorted(unknown)}")

    timeout = (
        _parse_duration_field(raw["timeout"], f"{path}.timeout") if "timeout" in raw else None
    )

    confirm_within = (
        _parse_duration_field(raw["confirm_within"], f"{path}.confirm_within")
        if "confirm_within" in raw else None
    )
    timeout_after_confirmed = (
        _parse_duration_field(raw["timeout_after_confirmed"], f"{path}.timeout_after_confirmed")
        if "timeout_after_confirmed" in raw else None
    )
    if confirm_within is not None and timeout is None:
        raise ConfigError(
            f"{path}: 'confirm_within' needs a 'timeout' — without one a manual change "
            "is never put back, so there is nothing to confirm"
        )
    if timeout_after_confirmed is not None and confirm_within is None:
        raise ConfigError(f"{path}: 'timeout_after_confirmed' requires 'confirm_within'")

    return OverridePolicy(
        timeout=timeout,
        confirm_within=confirm_within,
        timeout_after_confirmed=timeout_after_confirmed,
    )


# ---------------------------------------------------------------------------
# Lifecycle hooks
# ---------------------------------------------------------------------------

_HOOK_LONG_FORM_KEYS = {"actions", "cancel_on"}

# Which reasons a `cancel_on:` list may name, per hook kind.  Other hooks only
# accept a boolean (they are cancelled by exactly one kind of event).
_CANCEL_REASONS: dict[str, frozenset[str]] = {
    "win": LOSE_REASONS,
    "activation": DEACTIVATION_REASONS,
}


def _parse_hook(raw: Any, path: str, kind: str) -> Hook | None:
    """Parse a lifecycle hook.

    Accepted forms::

        on_win:                       # short form — list of HA actions
          - delay: "00:20:00"
          - action: notify.signal
            data: {message: "…"}

        on_win:                       # long form
          cancel_on: [deactivated]    # true (default) | false | list of reasons
          actions: [...]

    Only the structure is checked here.  The actions themselves are validated
    by Home Assistant's own action schema when rules are loaded or saved
    (hook_runner.async_validate_hook), so every action automations support
    works — and errors match what HA reports for automations.
    """
    if raw is None:
        return None

    cancel_on: bool | frozenset[str] = True
    if isinstance(raw, dict) and "actions" in raw and set(raw) <= _HOOK_LONG_FORM_KEYS:
        actions_raw = raw["actions"]
        if "cancel_on" in raw:
            cancel_on = _parse_cancel_on(raw["cancel_on"], f"{path}.cancel_on", kind)
        actions_path = f"{path}.actions"
    else:
        actions_raw = raw
        actions_path = path

    if isinstance(actions_raw, dict):
        actions_raw = [actions_raw]  # a single action, as HA also allows
    if not isinstance(actions_raw, list):
        raise ConfigError(f"{actions_path}: must be a list of actions")
    if not actions_raw:
        return None

    for i, item in enumerate(actions_raw):
        ip = f"{actions_path}[{i}]"
        if not isinstance(item, dict) or not item:
            raise ConfigError(f"{ip}: each action must be a non-empty mapping")
        for key in ("action", "service"):
            if key in item:
                svc = item[key]
                if not isinstance(svc, str) or ("." not in svc and "{{" not in svc):
                    raise ConfigError(f"{ip}.{key}: must be 'domain.service_name', got {svc!r}")

    return Hook(actions=list(actions_raw), cancel_on=cancel_on)


def _parse_cancel_on(raw: Any, path: str, kind: str) -> bool | frozenset[str]:
    if isinstance(raw, bool):
        return raw
    allowed = _CANCEL_REASONS.get(kind)
    if allowed is None:
        raise ConfigError(f"{path}: must be true or false for on_{kind}")
    if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
        raise ConfigError(f"{path}: must be true, false or a list of reasons {sorted(allowed)}")
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"{path}: unknown reasons {sorted(unknown)}; allowed: {sorted(allowed)}")
    return frozenset(raw)


# ---------------------------------------------------------------------------
# Cross-rule validation
# ---------------------------------------------------------------------------

def _cross_validate(rules: list[Rule], path: Path) -> list[ConfigWarning]:
    _check_duplicate_priorities(rules, path)
    return _check_infinity_collisions(rules)


def _check_duplicate_priorities(rules: list[Rule], path: Path) -> None:
    seen: dict[float, str] = {}
    for rule in rules:
        if rule.is_infinity:
            continue  # infinity rules are exempt from uniqueness
        if rule.priority in seen:
            raise ConfigError(
                f"{path}: duplicate priority {rule.priority}: "
                f"rules '{seen[rule.priority]}' and '{rule.id}'"
            )
        seen[rule.priority] = rule.id


def _check_infinity_collisions(rules: list[Rule]) -> list[ConfigWarning]:
    infinity_rules = [r for r in rules if r.is_infinity]

    # Map entity_id -> list of infinity rule IDs that target it
    entity_to_rules: dict[str, list[str]] = {}
    for rule in infinity_rules:
        for target in rule.desired:
            if isinstance(target, EntityTarget):
                entity_to_rules.setdefault(target.entity_id, []).append(rule.id)
            # LabelTarget: resolution requires the HA entity registry; deferred to runtime

    # Group colliding entities by the set of rule IDs involved
    collision_groups: dict[frozenset[str], list[str]] = {}
    for entity_id, rule_ids in entity_to_rules.items():
        if len(rule_ids) > 1:
            key = frozenset(rule_ids)
            collision_groups.setdefault(key, []).append(entity_id)

    warnings: list[ConfigWarning] = []
    for rule_ids_set, entities in collision_groups.items():
        rule_ids = sorted(rule_ids_set)
        affected = sorted(entities)
        warnings.append(ConfigWarning(
            message=(
                f"Infinity rule collision between {rule_ids}: "
                f"both deactivated for {affected} (hold behavior)."
            ),
            rule_ids=rule_ids,
            affected_entities=affected,
        ))

    return warnings
