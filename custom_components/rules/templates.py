"""Rule templates: ``for_each``, entity selectors, expansion.

A rule with ``for_each`` is a *template*.  It is written once and expanded
into one ordinary rule per *item*:

* ``area``        — HA area (room)
* ``area_group``  — rooms that form one space, defined in a rule file under
  ``area_groups:``; rooms in no group are groups of their own
* ``floor``       — HA floor (its rooms)
* ``label``       — HA label
* ``device``      — HA device
* ``entity``      — entity, picked with an entity selector
* a list          — ``for_each: [...]`` like HA's ``repeat: for_each``; items
  are strings or mappings with an ``id``

Short form ``for_each: area`` (no filter) or ``for_each: {kind: {filter}}``.

Inside a template:

* **Entity selectors** pick entities, with the vocabulary of HA's target /
  entity selector, as ``entity_id`` of any condition and as ``desired.target``
  (which then needs ``domain``)::

      entity_id: {area_id: this, domain: binary_sensor, device_class: [window, door]}
      entity_id: {domain: binary_sensor, device_class: door, attribute: {cover: this}}

  Keys: ``entity_id``, ``device_id``, ``area_id``, ``floor_id``,
  ``label_id``, ``domain``, ``device_class``, ``integration``, ``attribute``
  (state attributes: value or list of values; an attribute holding a list
  matches if it contains one), ``exclude_entities``.  All given keys must
  match.  ``this`` refers to the current item: ``area_id: this`` its rooms,
  ``floor_id`` / ``label_id`` / ``device_id`` / ``entity_id: this`` the item
  itself (or, for an entity, its device), an attribute value ``this`` the
  item's id.  Like HA's target expansion, area / device / label matches skip
  hidden entities and entities with an entity category; ``entity_id`` given
  explicitly always matches.

* **Label targets** (``desired: {domain: cover, labels: [a, "[[item.b]]"]}``)
  work as in plain rules — entities carrying *all* labels themselves — but are
  resolved per item, so placeholders can pick the labels.

* **Placeholders** ``[[id]]``, ``[[name]]`` (every kind), ``[[<kind>_id]]`` /
  ``[[<kind>_name]]`` (e.g. ``[[device_name]]``), ``[[area_id]]`` /
  ``[[area_name]]`` (the item's first room), ``[[area_ids]]`` (all its rooms,
  comma-separated), ``[[item]]`` / ``[[item.key]]``
  (list items) are replaced in every string and mapping key.  (Not ``{{ }}``:
  that is HA template syntax, evaluated at runtime in hooks and template
  conditions.)

An instance is skipped when a selector matches nothing.  Instance id
``<template id>__<item id>``, name ``<name> (<item name>)``.

Pure Python: the engine supplies the registry data (``RegistryView``).
"""
from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .models import AreaGroup, ForEach

SELECTOR_KEYS = frozenset({
    "entity_id", "device_id", "area_id", "floor_id", "label_id",
    "domain", "device_class", "integration", "attribute", "exclude_entities",
})
FOR_EACH_KINDS = ("area", "area_group", "floor", "label", "device", "entity")
# Filters per kind (``entity`` takes a whole entity selector).
FILTER_KEYS: dict[str, tuple[str, ...]] = {
    "area": ("area_id", "floor_id", "label_id"),
    "area_group": ("area_id", "floor_id", "label_id"),
    "floor": ("floor_id",),
    "label": ("label_id",),
    "device": ("device_id", "area_id", "floor_id", "label_id", "integration", "manufacturer", "model"),
}
_PLACEHOLDER_RE = re.compile(r"\[\[([a-z_]+(?:\.[A-Za-z0-9_]+)?)\]\]")


class TemplateError(Exception):
    """Invalid template / area group definition (message without path prefix)."""


def slugify(value: str) -> str:
    """Stable ASCII id (HA's slugify for the common cases)."""
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "item"


# ---------------------------------------------------------------------------
# Registry view (filled by the engine from HA's registries and states)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AreaInfo:
    id: str
    name: str
    floor_id: str | None = None
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DeviceInfo:
    id: str
    name: str
    area_id: str | None = None
    labels: frozenset[str] = frozenset()
    manufacturer: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class EntityInfo:
    entity_id: str
    area_id: str | None = None          # own area, else the device's area
    device_class: str | None = None     # registry device_class, else original
    platform: str | None = None         # integration
    labels: frozenset[str] = frozenset()
    device_id: str | None = None
    name: str | None = None             # registry name / original name
    hidden: bool = False                # hidden_by or entity_category set

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


def _no_attributes(_entity_id: str) -> Mapping[str, Any]:
    return {}


@dataclass
class RegistryView:
    areas: dict[str, AreaInfo] = field(default_factory=dict)
    entities: list[EntityInfo] = field(default_factory=list)
    floors: dict[str, str] = field(default_factory=dict)    # floor id → name
    devices: dict[str, DeviceInfo] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)    # label id → name
    # State attributes of an entity (HA's state machine); {} when unknown.
    attributes: Callable[[str], Mapping[str, Any]] = _no_attributes

    def entity(self, entity_id: str) -> EntityInfo | None:
        if not hasattr(self, "_by_id"):
            self._by_id = {e.entity_id: e for e in self.entities}  # noqa: SLF001
        return self._by_id.get(entity_id)

    def device_integrations(self, device_id: str) -> set[str]:
        return {e.platform for e in self.entities if e.device_id == device_id and e.platform}

    def entity_name(self, entity_id: str) -> str:
        name = self.attributes(entity_id).get("friendly_name")
        info = self.entity(entity_id)
        return str(name or (info.name if info else None) or entity_id)


@dataclass(frozen=True)
class Item:
    """One thing a template is expanded for."""
    id: str
    name: str
    areas: tuple[str, ...]
    kind: str
    ref: str = ""                       # what ``this`` refers to (entity / device / label / floor id)
    device_id: str | None = None        # entity items: the entity's device
    data: Mapping[str, Any] | str | None = None  # list items

    def variables(self, registry: RegistryView) -> dict[str, str]:
        first = self.areas[0] if self.areas else ""
        out = {
            "id": self.id, "name": self.name,
            "area_id": first,
            "area_name": registry.areas.get(first, AreaInfo(first, first)).name if first else "",
            "area_ids": ",".join(self.areas),
        }
        if self.kind != "list":
            out[f"{self.kind}_id"] = self.ref or self.id
            out[f"{self.kind}_name"] = self.name
        if isinstance(self.data, Mapping):
            out.update({f"item.{k}": str(v) for k, v in self.data.items()})
        elif self.data is not None:
            out["item"] = str(self.data)
        return out


# ---------------------------------------------------------------------------
# Parsing (load time, no registry)
# ---------------------------------------------------------------------------

def _id_list(value: Any, what: str) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    if not values or not all(isinstance(v, str) and v for v in values):
        raise TemplateError(f"{what}: must be an id or a list of ids")
    return tuple(values)


def parse_for_each(raw: Any) -> ForEach:
    """``for_each: kind`` / ``{kind: {filter}}`` / ``[items]``."""
    if isinstance(raw, list):
        return ForEach(kind="list", items=_parse_list_items(raw))
    if isinstance(raw, str) and raw in FOR_EACH_KINDS:
        if raw == "entity":
            raise TemplateError("entity: needs an entity selector, e.g. {entity: {domain: cover}}")
        return ForEach(kind=raw)
    if not isinstance(raw, dict) or len(raw) != 1 or next(iter(raw)) not in FOR_EACH_KINDS:
        raise TemplateError(
            f"must be one of {', '.join(FOR_EACH_KINDS)} or a list, e.g. {{area: {{label_id: heating}}}}"
        )
    kind, flt = next(iter(raw.items()))
    flt = flt or {}
    if not isinstance(flt, dict):
        raise TemplateError(f"{kind}: filter must be a mapping")
    if kind == "entity":
        if not flt:
            raise TemplateError("entity: needs an entity selector, e.g. {entity: {domain: cover}}")
        check_selector(flt, "for_each.entity", allow_this=False)
        return ForEach(kind=kind, filter=copy.deepcopy(flt))
    allowed = FILTER_KEYS[kind]
    unknown = set(flt) - set(allowed)
    if unknown:
        raise TemplateError(f"{kind}: unknown filter keys {sorted(unknown)} (allowed: {', '.join(allowed)})")
    return ForEach(kind=kind, filter={k: _id_list(v, f"{kind}.{k}") for k, v in flt.items()})


def _parse_list_items(raw: list[Any]) -> tuple[Any, ...]:
    if not raw:
        raise TemplateError("list: needs at least one item")
    items: list[tuple[str, str | dict[str, str]]] = []
    seen: set[str] = set()
    for i, it in enumerate(raw):
        data: str | dict[str, str]
        if isinstance(it, (str, int, float)) and not isinstance(it, bool):
            iid, data = slugify(str(it)), str(it)
        elif isinstance(it, dict):
            if not isinstance(it.get("id"), str) or slugify(it["id"]) != it["id"]:
                raise TemplateError(f"list[{i}]: a mapping item needs an 'id' (lowercase, digits, '_')")
            if not all(isinstance(k, str) and isinstance(v, (str, int, float)) for k, v in it.items()):
                raise TemplateError(f"list[{i}]: values must be text or numbers")
            iid, data = it["id"], {k: str(v) for k, v in it.items()}
        else:
            raise TemplateError(f"list[{i}]: items are text or mappings with an 'id'")
        if iid in seen:
            raise TemplateError(f"list[{i}]: duplicate item id '{iid}'")
        seen.add(iid)
        items.append((iid, data))
    return tuple(items)


def parse_area_groups(raw: Any) -> dict[str, AreaGroup]:
    """``area_groups:`` — ``{id: [areas]}`` or ``{id: {name: …, areas: [...]}}``."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TemplateError("area_groups: must be a mapping of group id → areas")
    groups: dict[str, AreaGroup] = {}
    seen: dict[str, str] = {}
    for gid, spec in raw.items():
        if not isinstance(gid, str) or not gid.replace("_", "").isalnum() or gid != gid.lower():
            raise TemplateError(f"area_groups.{gid}: group ids use lowercase letters, digits and '_'")
        if isinstance(spec, dict):
            unknown = set(spec) - {"name", "areas"}
            if unknown:
                raise TemplateError(f"area_groups.{gid}: unknown fields {sorted(unknown)}")
            name, areas = spec.get("name", gid), spec.get("areas")
        else:
            name, areas = gid, spec
        areas = _id_list(areas, f"area_groups.{gid}.areas")
        if len(areas) < 2:
            raise TemplateError(f"area_groups.{gid}: a group needs at least two areas")
        for a in areas:
            if a in seen:
                raise TemplateError(f"area_groups.{gid}: area '{a}' is already in group '{seen[a]}'")
            seen[a] = gid
        groups[gid] = AreaGroup(id=gid, name=str(name), areas=areas)
    return groups


def check_selector(sel: dict[str, Any], what: str, need_domain: bool = False, allow_this: bool = True) -> None:
    unknown = set(sel) - SELECTOR_KEYS
    if unknown:
        raise TemplateError(f"{what}: unknown selector keys {sorted(unknown)}")
    for key in ("entity_id", "device_id", "area_id", "floor_id", "label_id"):
        if key in sel:
            if sel[key] == "this":
                if not allow_this:
                    raise TemplateError(f"{what}.{key}: 'this' is not available here")
                continue
            _id_list(sel[key], f"{what}.{key}")
    for key in ("device_class", "integration", "exclude_entities"):
        if key in sel:
            _id_list(sel[key], f"{what}.{key}")
    if "attribute" in sel:
        attrs = sel["attribute"]
        if not isinstance(attrs, dict) or not attrs or not all(isinstance(k, str) for k in attrs):
            raise TemplateError(f"{what}.attribute: must map attribute names to values, e.g. {{cover: this}}")
        for name, value in attrs.items():
            if value == "this" and not allow_this:
                raise TemplateError(f"{what}.attribute.{name}: 'this' is not available here")
            values = value if isinstance(value, list) else [value]
            if not values or not all(isinstance(v, (str, int, float, bool)) for v in values):
                raise TemplateError(f"{what}.attribute.{name}: must be a value or a list of values")
    if need_domain and not (isinstance(sel.get("domain"), str) and sel["domain"]):
        raise TemplateError(f"{what}: needs exactly one 'domain' (the properties depend on it)")
    if "domain" in sel and not isinstance(sel["domain"], (str, list)):
        raise TemplateError(f"{what}.domain: must be a domain or a list")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def substitute(value: Any, variables: dict[str, str]) -> Any:
    """Replace ``[[name]]`` placeholders in every string and mapping key."""
    if isinstance(value, str):
        return _PLACEHOLDER_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), value)
    if isinstance(value, list):
        return [substitute(v, variables) for v in value]
    if isinstance(value, dict):
        return {substitute(k, variables): substitute(v, variables) for k, v in value.items()}
    return value


def unknown_placeholders(value: Any) -> set[str]:
    """Placeholders still left after substitution."""
    found: set[str] = set()
    if isinstance(value, str):
        found |= set(_PLACEHOLDER_RE.findall(value))
    elif isinstance(value, list):
        for v in value:
            found |= unknown_placeholders(v)
    elif isinstance(value, dict):
        for k, v in value.items():
            found |= unknown_placeholders(k) | unknown_placeholders(v)
    return found


# Results of pruning a condition whose selector matched nothing.
_FALSE, _TRUE = object(), object()


# resolve(selector, "condition" | "target") → entity ids;
# resolve_labels(domain, labels) → entity ids of a plain label target.
Resolver = Callable[[Any, str], list[str]]
LabelResolver = Callable[[Any, list[str]], list[str]]


def _prune(cond: Any, resolve: Resolver) -> Any:
    """Resolve selectors in one condition; a selector matching nothing makes
    its condition never true (``_FALSE``), which propagates logically:
    ``and`` with a false part is false, ``or`` drops false branches (false if
    none is left), ``not`` drops false parts (always true if none is left).
    So "window **or** door open" in a room with windows but no door keeps the
    window part instead of dropping the room.
    """
    if not isinstance(cond, dict):
        return cond
    kind, key = None, None
    if cond.get("condition") in ("and", "or", "not") and "conditions" in cond:
        kind, key = cond["condition"], "conditions"
    else:
        for short in ("and", "or", "not"):
            if short in cond and "condition" not in cond:
                kind, key = short, short
                break
    if kind is not None:
        children = cond[key] if isinstance(cond[key], list) else [cond[key]]
        results = [_prune(c, resolve) for c in children]
        if kind == "and":
            if any(r is _FALSE for r in results):
                return _FALSE
            kept = [r for r in results if r is not _TRUE]
            if not kept:
                return _TRUE
        elif kind == "or":
            if any(r is _TRUE for r in results):
                return _TRUE
            kept = [r for r in results if r is not _FALSE]
            if not kept:
                return _FALSE
        else:  # not: true while none of its parts is true
            if any(r is _TRUE for r in results):
                return _FALSE
            kept = [r for r in results if r is not _FALSE]
            if not kept:
                return _TRUE
        return {**cond, key: kept}
    if isinstance(cond.get("entity_id"), dict):  # a selector (keys checked at load)
        ids = resolve(cond["entity_id"], "condition")
        if not ids:
            return _FALSE
        return {**cond, "entity_id": ids}
    return cond


def _map_selectors(
    raw: dict[str, Any], resolve: Resolver, resolve_labels: LabelResolver | None = None,
) -> dict[str, Any] | None:
    """Replace selectors in conditions and desired via ``resolve(sel, kind)``.

    ``resolve`` returns a list of entity ids.  A label target in ``desired``
    (``domain`` + ``labels``) is resolved with ``resolve_labels(domain,
    labels)``.  None (skip the item) when the conditions can never be true or
    the target matches nothing.
    """
    out = copy.deepcopy(raw)
    if "conditions" in out:
        result = _prune({"and": out["conditions"]}, resolve)
        if result is _FALSE:
            return None
        if result is _TRUE:  # e.g. "not motion" in a room without motion sensors
            del out["conditions"]
        else:
            out["conditions"] = result["and"]
    desired = out.get("desired")
    if isinstance(desired, dict) and "target" in desired:
        props = {k: v for k, v in desired.items() if k != "target"}
        ids = resolve(desired["target"], "target")
        if not ids:
            return None
        out["desired"] = {eid: copy.deepcopy(props) for eid in ids}
    elif isinstance(desired, dict) and "labels" in desired and resolve_labels is not None:
        props = {k: v for k, v in desired.items() if k not in ("domain", "labels")}
        labels = desired["labels"]
        labels = [labels] if isinstance(labels, str) else labels
        if not isinstance(labels, list) or not labels or not all(isinstance(x, str) for x in labels):
            raise TemplateError("desired.labels: must be a non-empty list of label ids")
        ids = resolve_labels(desired.get("domain"), labels)
        if not ids:
            return None
        out["desired"] = {eid: copy.deepcopy(props) for eid in ids}
    return out


def label_target_entities(registry: RegistryView, domain: Any, labels: list[str]) -> list[str]:
    """Entities of ``domain`` carrying all ``labels`` themselves — the plain label target."""
    if not isinstance(domain, str):
        raise TemplateError("desired: a label target needs a domain")
    wanted = set(labels)
    return sorted(e.entity_id for e in registry.entities if e.domain == domain and wanted <= e.labels)


def _probe_variables(for_each: ForEach) -> dict[str, str]:
    """Stand-in placeholder values for validating a template at load time."""
    if for_each.kind == "list":
        iid, data = for_each.items[0]
        item = Item(iid, data.get("name", iid) if isinstance(data, dict) else data, (), "list", data=data)
        return item.variables(RegistryView())
    out = {"id": "probe", "name": "probe", "area_id": "probe", "area_name": "probe", "area_ids": "probe",
           f"{for_each.kind}_id": "probe", f"{for_each.kind}_name": "probe"}
    if for_each.kind == "entity":
        domain = for_each.filter.get("domain")
        domain = domain if isinstance(domain, str) else (domain[0] if domain else "sensor")
        out["entity_id"] = f"{domain}.probe"
    return out


def validate_template(raw: dict[str, Any], for_each: ForEach) -> dict[str, Any]:
    """A concrete stand-in rule for validating a template at load time.

    Selectors become probe entities of their domain; placeholders get probe
    values (a list template: the first item's values).
    """
    raw = {k: v for k, v in raw.items() if k != "for_each"}
    counter = iter(range(10_000))

    def probe(sel: dict[str, Any], kind: str) -> list[str]:
        check_selector(sel, "desired.target" if kind == "target" else "condition entity_id",
                       need_domain=kind == "target")
        _check_this(sel, for_each.kind)
        domain = sel.get("domain")
        domain = domain if isinstance(domain, str) else (domain[0] if domain else "sensor")
        return [f"{domain}.probe_{kind}_{next(counter)}"]

    desired = raw.get("desired")
    if isinstance(desired, dict) and "target" in desired and not isinstance(desired["target"], dict):
        raise TemplateError("desired.target: must be a selector, e.g. {area_id: this, domain: climate}")
    if isinstance(desired, dict) and "labels" in desired and "target" in desired:
        raise TemplateError("desired: use either a label target (domain + labels) or target:, not both")
    rendered = substitute(raw, _probe_variables(for_each))
    left = unknown_placeholders(rendered)
    if left:
        raise TemplateError(
            f"unknown placeholders {sorted('[[' + p + ']]' for p in left)} for for_each {for_each.kind}"
        )
    def probe_labels(domain: Any, labels: list[str]) -> list[str]:
        label_target_entities(RegistryView(), domain, labels)  # checks the domain
        return [f"{domain}.probe_labels_{next(counter)}"]

    rendered = _map_selectors(rendered, probe, probe_labels)
    assert rendered is not None
    return rendered


# Which "this" references each kind provides.
_THIS_KEYS: dict[str, frozenset[str]] = {
    "area": frozenset({"area_id"}),
    "area_group": frozenset({"area_id"}),
    "floor": frozenset({"area_id", "floor_id"}),
    "label": frozenset({"label_id"}),
    "device": frozenset({"area_id", "device_id"}),
    "entity": frozenset({"area_id", "device_id", "entity_id"}),
    "list": frozenset(),
}


def _check_this(sel: dict[str, Any], kind: str) -> None:
    for key in ("entity_id", "device_id", "area_id", "floor_id", "label_id"):
        if sel.get(key) == "this" and key not in _THIS_KEYS[kind]:
            raise TemplateError(f"'{key}: this' is not available with for_each {kind}")
    attrs = sel.get("attribute") or {}
    if kind == "list" and any(v == "this" for v in attrs.values()):
        raise TemplateError("'attribute: this' is not available with a for_each list")


# ---------------------------------------------------------------------------
# Expansion (engine, with registry data)
# ---------------------------------------------------------------------------

def items_for(for_each: ForEach, groups: dict[str, AreaGroup], registry: RegistryView) -> list[Item]:
    """The items a template applies to, after its filter."""
    kind = for_each.kind
    flt = dict(for_each.filter)

    if kind == "list":
        return [Item(iid, str(data.get("name", iid)) if isinstance(data, dict) else data, (), "list",
                     ref=iid, data=data)
                for iid, data in for_each.items]

    if kind == "entity":
        root = Item("", "", (), "entity")
        out = []
        for eid in select_entities(flt, root, registry):
            info = registry.entity(eid)
            area = info.area_id if info else None
            out.append(Item(slugify(eid), registry.entity_name(eid), (area,) if area else (), "entity",
                            ref=eid, device_id=info.device_id if info else None))
        return out

    if kind == "device":
        out = []
        for did, dev in sorted(registry.devices.items()):
            if "device_id" in flt and did not in flt["device_id"]:
                continue
            if "area_id" in flt and dev.area_id not in flt["area_id"]:
                continue
            if "floor_id" in flt and registry.areas.get(dev.area_id or "", AreaInfo("", "")).floor_id \
                    not in flt["floor_id"]:
                continue
            if "label_id" in flt and not (dev.labels & set(flt["label_id"])):
                continue
            if "manufacturer" in flt and dev.manufacturer not in flt["manufacturer"]:
                continue
            if "model" in flt and dev.model not in flt["model"]:
                continue
            if "integration" in flt and not (registry.device_integrations(did) & set(flt["integration"])):
                continue
            out.append(Item(did, dev.name, (dev.area_id,) if dev.area_id else (), "device", ref=did))
        return out

    if kind == "label":
        return [Item(lid, name, (), "label", ref=lid) for lid, name in sorted(registry.labels.items())
                if "label_id" not in flt or lid in flt["label_id"]]

    if kind == "floor":
        return [Item(fid, name, tuple(a for a, info in sorted(registry.areas.items()) if info.floor_id == fid),
                     "floor", ref=fid)
                for fid, name in sorted(registry.floors.items())
                if "floor_id" not in flt or fid in flt["floor_id"]]

    def area_matches(area_id: str) -> bool:
        info = registry.areas.get(area_id)
        if info is None:
            return False
        if "area_id" in flt and area_id not in flt["area_id"]:
            return False
        if "floor_id" in flt and info.floor_id not in flt["floor_id"]:
            return False
        return not ("label_id" in flt and not (info.labels & set(flt["label_id"])))

    if kind == "area":
        return [Item(a, info.name, (a,), "area", ref=a) for a, info in sorted(registry.areas.items())
                if area_matches(a)]

    in_group = {a for g in groups.values() for a in g.areas}
    candidates = [Item(g.id, g.name, tuple(a for a in g.areas if a in registry.areas), "area_group", ref=g.id)
                  for g in groups.values()]
    candidates += [Item(a, info.name, (a,), "area_group", ref=a)
                   for a, info in registry.areas.items() if a not in in_group]
    return sorted((it for it in candidates if it.areas and any(area_matches(a) for a in it.areas)),
                  key=lambda it: it.id)


def _attr_matches(actual: Any, wanted: set[Any]) -> bool:
    values = actual if isinstance(actual, (list, tuple, set)) else [actual]
    return any(isinstance(v, Hashable) and v in wanted for v in values)


def select_entities(sel: dict[str, Any], item: Item, registry: RegistryView) -> list[str]:
    """Entity ids matching a selector for one item (HA target semantics)."""
    def as_set(key: str) -> set[str] | None:
        if key not in sel:
            return None
        v = sel[key]
        if v == "this":
            if key == "area_id":
                return set(item.areas)
            if key == "device_id" and item.kind == "entity":
                return {item.device_id} if item.device_id else set()
            return {item.ref}
        return set(v) if isinstance(v, list) else {v}

    explicit = as_set("entity_id")
    devices, areas, floors = as_set("device_id"), as_set("area_id"), as_set("floor_id")
    labels, domains = as_set("label_id"), as_set("domain")
    classes, platforms = as_set("device_class"), as_set("integration")
    excluded = as_set("exclude_entities") or set()
    attrs = {name: set(v if isinstance(v, list) else [v]) for name, v in (sel.get("attribute") or {}).items()}
    for name, wanted in attrs.items():
        if "this" in wanted:
            attrs[name] = (wanted - {"this"}) | {item.ref}

    # Entities picked by area / device / label skip hidden ones (HA's target
    # expansion does the same); explicitly named entities always count.
    implicit = explicit is None and (devices is not None or areas is not None or floors is not None
                                     or labels is not None)
    candidates = list(registry.entities)
    if explicit is not None:  # also entities without registry entry
        known = {e.entity_id for e in candidates}
        candidates += [EntityInfo(eid) for eid in sorted(explicit - known)]

    out = []
    for e in candidates:
        if e.entity_id in excluded:
            continue
        if explicit is not None and e.entity_id not in explicit:
            continue
        if implicit and e.hidden:
            continue
        if devices is not None and e.device_id not in devices:
            continue
        if areas is not None and e.area_id not in areas:
            continue
        if floors is not None and registry.areas.get(e.area_id or "", AreaInfo("", "")).floor_id not in floors:
            continue
        if labels is not None:
            dev = registry.devices.get(e.device_id or "")
            area = registry.areas.get(e.area_id or "")
            own = set(e.labels) | (dev.labels if dev else set()) | (area.labels if area else set())
            if not (own & labels):
                continue
        if domains is not None and e.domain not in domains:
            continue
        if classes is not None and e.device_class not in classes:
            continue
        if platforms is not None and e.platform not in platforms:
            continue
        if attrs:
            state_attrs = registry.attributes(e.entity_id)
            if not all(_attr_matches(state_attrs.get(n), wanted) for n, wanted in attrs.items()):
                continue
        out.append(e.entity_id)
    return sorted(out)


def attribute_watch(for_each: ForEach | None, template: dict[str, Any] | None) -> dict[str, set[str] | None]:
    """State attributes a template's expansion depends on → the domains whose
    entities can matter (None: any domain).  The engine re-expands when one changes."""
    watch: dict[str, set[str] | None] = {}

    def add(sel: dict[str, Any]) -> None:
        domain = sel.get("domain")
        domains = None if domain is None else set(domain if isinstance(domain, list) else [domain])
        for name in sel["attribute"]:
            if domains is None or (name in watch and watch[name] is None):
                watch[name] = None
            else:
                watch[name] = (watch.get(name) or set()) | domains

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("attribute"), dict) and set(value) <= SELECTOR_KEYS:
                add(value)
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    if for_each is not None and for_each.kind == "entity":
        walk(dict(for_each.filter))
    if template:
        walk({k: v for k, v in template.items() if k in ("conditions", "desired")})
    return watch


def attribute_names(for_each: ForEach | None, template: dict[str, Any] | None) -> set[str]:
    """Names of the state attributes a template's expansion depends on."""
    return set(attribute_watch(for_each, template))


def render_instance(template: dict[str, Any], template_id: str, item: Item, registry: RegistryView) -> dict[str, Any] | None:
    """The raw rule for one item, or None if a selector matches nothing."""
    raw = {k: v for k, v in template.items() if k != "for_each"}
    raw = substitute(raw, item.variables(registry))
    rendered = _map_selectors(raw, lambda sel, _kind: select_entities(sel, item, registry),
                              lambda domain, labels: label_target_entities(registry, domain, labels))
    if rendered is None:
        return None
    rendered["id"] = f"{template_id}__{item.id}"
    rendered["name"] = f"{rendered.get('name', template_id)} ({item.name})"
    return rendered
