from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Lifecycle hooks
# ---------------------------------------------------------------------------

# Reasons a rule stops winning an entity (on_lose) / stops being active
# (on_deactivation).  Used for the `reason` hook variable and for `cancel_on`.
LOSE_REASONS = frozenset({"deactivated", "disabled", "outranked", "overridden"})
DEACTIVATION_REASONS = frozenset({"deactivated", "disabled"})


@dataclass
class Hook:
    """A lifecycle hook: a Home Assistant action sequence plus cancel policy.

    actions
        Raw HA action configs (same syntax as an automation's ``actions:``).
        Validated and compiled by HA at runtime (see hook_runner.py).
    cancel_on
        When a still-running run of this hook is stopped by its opposite event
        (e.g. a running ``on_win`` when the rule loses the entity):
        ``True`` → always, ``False`` → never, or a set of reasons (only for
        ``on_win`` / ``on_activation``) — stop only for those reasons.
    """
    actions: list[dict[str, Any]]
    cancel_on: bool | frozenset[str] = True

    def cancelled_by(self, reason: str | None) -> bool:
        if isinstance(self.cancel_on, bool):
            return self.cancel_on
        return reason in self.cancel_on


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------

@dataclass
class Activation:
    """Activation timing modifiers for an entity condition."""
    offset: str | None = None           # duration string; positive = delay, negative = lookahead
    anticipation_event: str | None = None  # entity attribute holding next-event datetime


@dataclass
class Deactivation:
    """Hysteresis / exit criterion for an entity condition."""
    below: float | None = None
    above: float | None = None
    offset: str | None = None           # duration string; positive = hold timer, negative = early exit
    unavailable_after: str | None = None  # duration string
    anticipation_event: str | None = None  # entity attribute holding next-end datetime (negative offset)


@dataclass
class EntityCondition:
    """One entity checked by an HA ``state`` or ``numeric_state`` condition.

    A ``state`` condition sets ``state`` (one value or a tuple of accepted
    values); with ``attribute`` the attribute is compared instead of the main
    state (HA semantics).  A ``numeric_state`` condition sets ``above`` /
    ``below``: a number, or an entity id whose numeric state is the threshold.
    HA conditions listing several entities are expanded into one node per
    entity at load time (each with its own hysteresis state).
    """
    entity: str
    state: Any = None                   # str | tuple[str, ...] | None
    attribute: str | None = None
    above: float | str | None = None    # number, or entity id of the threshold
    below: float | str | None = None
    activation: Activation | None = None
    deactivation: Deactivation | None = None
    # Key of this node's hysteresis/timer state (set by config.py): rule id,
    # position in the condition tree and the node's own definition — stable
    # across reloads, so a reload keeps the timers of unchanged conditions.
    key: str = field(default="", compare=False)

    def state_key(self) -> str | int:
        """Key into the evaluator's hysteresis state (falls back to id())."""
        return self.key or id(self)

    def threshold_entities(self) -> frozenset[str]:
        """Entity ids used as numeric thresholds (read-only like the entity)."""
        return frozenset(v for v in (self.above, self.below) if isinstance(v, str))


@dataclass
class TimeCondition:
    """Sub-condition on the current date/time."""
    after: str | None = None            # "HH:MM"
    before: str | None = None           # "HH:MM"
    weekday: list[str] | None = None    # e.g. ["mon", "sat", "sun"]
    days_of_month: list[int] | None = None  # e.g. [1, 15]


@dataclass
class AllCondition:
    """All children must be true (logical AND)."""
    children: list[ConditionNode]


@dataclass
class AnyCondition:
    """At least one child must be true (logical OR)."""
    children: list[ConditionNode]


@dataclass
class NotCondition:
    """Inverts one child condition."""
    child: ConditionNode


@dataclass
class HACondition:
    """A condition evaluated by Home Assistant's own condition code.

    Everything HArules doesn't evaluate natively — ``sun``, ``zone``,
    ``template``, ``device``, integration-provided conditions, ``numeric_state``
    with ``value_template``, ``time`` with entity-valued ``after``/``before`` —
    is handed to ``homeassistant.helpers.condition``.  ``ha_conditions.py``
    builds the checker and writes ``result`` before every evaluation; the
    evaluator only reads it.  HArules timing (activation/deactivation) is not
    available here: there is no single value to follow over time.
    """
    kind: str
    config: dict[str, Any]
    entities: frozenset[str] = frozenset()  # entity ids named in config (read-only + tracked)
    result: bool | None = field(default=None, compare=False)


# Union of all condition node types.
ConditionNode = AllCondition | AnyCondition | NotCondition | EntityCondition | TimeCondition | HACondition


# ---------------------------------------------------------------------------
# Desired state
# ---------------------------------------------------------------------------

@dataclass
class DesiredProperty:
    """A single property value, optionally with a tolerance band."""
    value: Any
    tolerance: float | None = None


@dataclass
class EntityTarget:
    """Desired state for a single, explicitly named entity."""
    entity_id: str
    properties: dict[str, DesiredProperty]


@dataclass
class LabelTarget:
    """Desired state for all entities matching a domain + label set."""
    domain: str
    labels: list[str]
    properties: dict[str, DesiredProperty]


DesiredTarget = EntityTarget | LabelTarget


# ---------------------------------------------------------------------------
# Override policy
# ---------------------------------------------------------------------------

@dataclass
class OverridePolicy:
    """How a manual change of a target entity is handled.

    timeout
        How long a manual change is held before the rule is enforced again.
        ``None`` → held until the rule stops being active.
    confirm_within
        Optional.  If the same kind of manual change is repeated within this
        time after HArules put the device back (i.e. after ``timeout`` ran
        out), the override counts as *confirmed*.
    timeout_after_confirmed
        How long a confirmed override is held.  ``None`` → until the rule stops
        being active.
    """
    timeout: str | None = None
    confirm_within: str | None = None
    timeout_after_confirmed: str | None = None

    @property
    def mode(self) -> str:
        """``"time"`` when a timeout is set, else ``"none"`` (derived, not configurable)."""
        return "time" if self.timeout is not None else "none"


# ---------------------------------------------------------------------------
# Rule
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ForEach:
    """``for_each:`` of a rule template.

    ``kind``: ``area`` | ``area_group`` | ``floor`` | ``label`` | ``device`` |
    ``entity`` | ``list``.  ``filter`` keeps matching items (``entity``: an
    entity selector; others: lists of ids per filter key).  ``items`` holds a
    list template's ``(id, data)`` pairs.
    """
    kind: str
    filter: Any = field(default_factory=dict)
    items: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AreaGroup:
    """Rooms that form one space (open plan), defined in a rule file (``area_groups:``)."""
    id: str
    name: str
    areas: tuple[str, ...]


@dataclass
class Rule:
    id: str
    name: str
    priority: float  # float('inf') for infinity rules, negative for safety rules
    desired: list[DesiredTarget]
    enabled: bool = True
    condition: ConditionNode | None = None
    cancel_overrides_on_activate: bool = False
    on_activation: Hook | None = None
    on_deactivation: Hook | None = None
    on_win: Hook | None = None
    on_lose: Hook | None = None
    on_override: Hook | None = None
    on_resume: Hook | None = None
    override_policy: OverridePolicy | None = None
    source_file: Path | None = None  # YAML file that defines this rule
    # Rule templates.  A *template* has ``for_each`` and its raw
    # definition; the engine expands it into one instance per item (room,
    # area group, device, entity, …; ``expander.expand_templates``) and never
    # evaluates the template itself.  Instances carry ``template_id``.
    for_each: ForEach | None = None
    template: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    template_id: str | None = None
    template_item: str | None = None  # instance: the room / device / … it acts for

    @property
    def is_infinity(self) -> bool:
        return math.isinf(self.priority) and self.priority > 0

    @property
    def is_safety(self) -> bool:
        return self.priority < 0

    def condition_entities(self) -> frozenset[str]:
        """All entity IDs referenced anywhere in the condition tree."""
        if self.condition is None:
            return frozenset()
        return _collect_entities(self.condition)

    def explicit_target_entity_ids(self) -> frozenset[str]:
        """Entity IDs of EntityTarget entries (LabelTargets excluded — unknowable at load time)."""
        return frozenset(
            t.entity_id for t in self.desired if isinstance(t, EntityTarget)
        )


def _collect_entities(node: ConditionNode) -> frozenset[str]:
    if isinstance(node, EntityCondition):
        return frozenset({node.entity}) | node.threshold_entities()
    if isinstance(node, HACondition):
        return node.entities
    if isinstance(node, TimeCondition):
        return frozenset()
    if isinstance(node, (AllCondition, AnyCondition)):
        result: set[str] = set()
        for child in node.children:
            result |= _collect_entities(child)
        return frozenset(result)
    return _collect_entities(node.child)  # NotCondition
