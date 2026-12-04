"""Project schema proposals through ordinary property slots in detached views."""

from dataclasses import replace

from gyldan_core import (
    ROOT_CONCEPT_ID,
    ROOT_PROPERTY_CONCEPT_ID,
    ConceptDescriptor,
    HandleEnum,
    LayerChange,
    NotAcceptable,
    PropertyDescriptor,
    PropertyType,
    PropertyValue,
    Version,
)
from gyldan_core.migrations import encode_graph
from gyldan_core.values import _text, _uuid

from . import map_order
from .history import _append
from .queries import _descriptors
from .schema import (
    _definition,
    _definitions,
    _entry_type,
    _is_a,
    _own_definitions,
    _parents,
    _slot,
    _validate_assignment,
    _validate_topology,
)
from .state import _ABSENT, _DELETED, _frozen, _identity, _instances, _replace_live, _version

_DEFINITION_METADATA = (
    "python_name",
    "shape",
    "element_type",
    "value_type",
    "target_concept",
    "validator",
)
_BINDING_METADATA = ("shape", "element_type", "value_type", "target_concept")


def _field(definition, name):
    value = dict(definition.metadata).get(name)
    return None if value is None else value.value


def _same_binding(left, right):
    return (
        left is not None
        and right is not None
        and (
            left.identity == right.identity
            and left.name == right.name
            and left.property_type is right.property_type
            and all(
                _field(left, name) == _field(right, name) for name in _BINDING_METADATA
            )
        )
    )


def _describe_fallback_binding(definition):
    details = [
        f"type={definition.property_type.value}",
        f"shape={_field(definition, 'shape') or 'unspecified'}",
    ]
    for name in ("element_type", "value_type", "target_concept"):
        if (value := _field(definition, name)) is not None:
            details.append(f"{name}={value}")
    return f"{definition.identity} ({', '.join(details)})"


def _validate_migration_definition(definition):
    kind = definition.property_type
    shape = _field(definition, "shape")
    try:
        for name in ("element_type", "value_type"):
            if (tag := _field(definition, name)) is not None:
                PropertyType(tag)
        entry = _entry_type(definition)
    except ValueError as error:
        raise NotAcceptable("invalid_migration") from error
    if (
        shape not in (None, "scalar", "reference", "list", "map")
        or shape == "reference"
        and kind is not PropertyType.CONCEPT_INSTANCE
        or shape == "scalar"
        and kind is PropertyType.CONCEPT_INSTANCE
        or shape in ("list", "map")
        and entry is PropertyType.UNKNOWN
        or _field(definition, "target_concept") is not None
        and entry is not PropertyType.CONCEPT_INSTANCE
        or definition.default is not None
        and (shape in ("list", "map") or kind is PropertyType.UNKNOWN)
    ):
        raise NotAcceptable("invalid_migration")


def _ordered_properties(properties):
    return tuple(sorted(properties, key=lambda p: (p.name.encode("utf-8"), p.identity)))


def _normalize_graph(graph, version):
    concepts = {}
    for concept in graph:
        if not isinstance(concept, ConceptDescriptor):
            raise NotAcceptable("invalid_migration")
        _uuid(concept.identity)
        _text(concept.name, nonempty=True)
        if concept.identity in concepts:
            raise NotAcceptable("invalid_migration")
        parents = tuple(_uuid(parent) for parent in concept.parents)
        if len(parents) != len(set(parents)):
            raise NotAcceptable("invalid_migration")
        if concept.python_name is not None:
            _text(concept.python_name, nonempty=True)
        properties = {}
        property_ids = set()
        for definition in concept.properties:
            if not isinstance(definition, PropertyDescriptor):
                raise NotAcceptable("invalid_migration")
            _uuid(definition.identity)
            _text(definition.name, nonempty=True)
            if (
                definition.name in properties
                or definition.identity in property_ids
                or not isinstance(definition.property_type, PropertyType)
                or type(definition.required) is not bool
                or definition.default is not None
                and not isinstance(definition.default, PropertyValue)
            ):
                raise NotAcceptable("invalid_migration")
            fields = {}
            for name, value in definition.metadata:
                kind = (
                    PropertyType.CONCEPT_INSTANCE
                    if name == "target_concept"
                    else PropertyType.STRING
                )
                if (
                    name not in _DEFINITION_METADATA
                    or name in fields
                    or not isinstance(value, PropertyValue)
                    or value.property_type is not kind
                ):
                    raise NotAcceptable("invalid_migration")
                fields[name] = value
            properties[definition.name] = replace(
                definition,
                metadata=tuple(
                    (name, fields[name])
                    for name in _DEFINITION_METADATA
                    if name in fields
                ),
            )
            property_ids.add(definition.identity)
        concepts[concept.identity] = replace(
            concept,
            schema_view=version,
            parents=parents,
            properties=_ordered_properties(properties.values()),
        )
    return tuple(concepts[key] for key in sorted(concepts))


def _affected_concepts(view, subject):
    return tuple(
        sorted(
            identity
            for identity in _instances(view)
            if _identity(view, identity) == ROOT_CONCEPT_ID
            and _is_a(view, identity, subject)
        )
    )


def _graph(view):
    concepts = (
        identity
        for identity in _instances(view)
        if _identity(view, identity) == ROOT_CONCEPT_ID
    )
    captured = _descriptors(view, concepts)
    return _normalize_graph(captured.values(), _version(view))


def _validate_changed_definitions(source, target):
    before = {
        concept.identity: {
            definition.name: definition for definition in concept.properties
        }
        for concept in source
    }
    for concept in target:
        old = before.get(concept.identity, {})
        for definition in concept.properties:
            if old.get(definition.name) != definition:
                _validate_migration_definition(definition)


def _unrelated_bindings(source, target, subject, view):
    affected = set(_affected_concepts(view, subject))
    prior = {concept.identity: concept for concept in source}
    for concept in target:
        if concept.identity in affected:
            continue
        old = {
            definition.name: definition
            for definition in prior[concept.identity].properties
        }
        for definition in concept.properties:
            if old.get(definition.name) != definition:
                yield concept.identity, definition


def _definition_edits(definition):
    prop_id = definition.identity
    fields = {
        "name": PropertyValue(definition.name, PropertyType.STRING),
        "property_type": PropertyValue(
            definition.property_type.value, PropertyType.STRING
        ),
        "required": PropertyValue(definition.required, PropertyType.BOOLEAN),
        "default": _DELETED if definition.default is None else definition.default,
    }
    fields.update(dict.fromkeys(_DEFINITION_METADATA, _DELETED))
    fields.update(definition.metadata)
    return {_slot(prop_id, name): value for name, value in fields.items()}


def _apply_detached(view, owner, created, edits):
    """Replace the publishing subview on live paths without adding a change."""
    def apply(node):
        publication = node.publication
        slots = dict(publication.slots)
        for slot, value in edits.items():
            slots[slot] = _append(slots.get(slot, ()), publication.number + 1, value)
        return replace(node, publication=replace(
            publication,
            links=node.links,
            slots=_frozen(slots),
            created=_frozen({**publication.created, **created}),
            binding_links=map_order.binding_links(node, edits),
        ))

    return _replace_live(view, owner, apply)


def _target_version(version, publisher):
    nodes = version.graph.nodes
    transformed = []
    for index, node in enumerate(nodes):
        subview = version.subview(index)
        root = subview.layers[0]
        transformed.append(Version.compose(
            LayerChange(root.handle_uuid, root.change_number + (root.handle_uuid == publisher)),
            tuple((HandleEnum.COW, version.subview(edge.target)) if edge.mode else
                  (HandleEnum.OVERLAY, transformed[edge.target]) for edge in node.links),
        ))
    return transformed[-1]


def _project_publisher(view, proposal):
    subject = proposal.subject_concept
    current = _descriptors(view, (subject,)).get(subject)
    target = next(
        (concept for concept in proposal.target_graph if concept.identity == subject),
        None,
    )
    if (
        current is None
        or target is None
        or subject in (ROOT_CONCEPT_ID, ROOT_PROPERTY_CONCEPT_ID)
    ):
        raise NotAcceptable("invalid_migration")
    if (current.name, current.python_name, current.parents) != (
        target.name,
        target.python_name,
        target.parents,
    ):
        raise NotAcceptable("invalid_migration")
    old_own = _own_definitions(view, subject)
    new_effective = {prop.name: prop for prop in target.properties}
    inherited = {
        name: prop
        for parent in current.parents
        for name, prop in _definitions(view, parent).items()
    }
    for name, prop in inherited.items():
        if name not in new_effective or encode_graph(
            (replace(target, properties=(prop,)),)
        ) != encode_graph((replace(target, properties=(new_effective[name],)),)):
            raise NotAcceptable("invalid_migration")
    new_own = {
        name: prop
        for name, prop in new_effective.items()
        if name not in inherited or name in old_own
    }
    created = {}
    edits = {
        _slot(subject, "properties", name): _DELETED
        for name in old_own
        if name not in new_own
    }
    for name, definition in new_own.items():
        old = old_own.get(name)
        if old == definition:
            continue
        prior_kind = _identity(view, definition.identity)
        if prior_kind is _ABSENT:
            created[definition.identity] = ROOT_PROPERTY_CONCEPT_ID
            edits.update(_definition_edits(definition))
        elif prior_kind == ROOT_PROPERTY_CONCEPT_ID:
            prior = _definition(view, definition.identity)
            if prior != definition:
                if (
                    old is None
                    or not _same_binding(prior, definition)
                    or name in inherited
                ):
                    raise NotAcceptable("invalid_migration")
                _check_unrelated_users(view, subject, definition.identity)
                edits.update(_definition_edits(definition))
        else:
            raise NotAcceptable("invalid_migration")
        edits[_slot(subject, "properties", name)] = PropertyValue(
            definition.identity, PropertyType.CONCEPT_INSTANCE
        )
    projected = _apply_detached(view, view[0][0], created, edits)
    _validate_topology(projected, None)
    for slot, value in edits.items():
        if value is not _DELETED:
            _validate_assignment(projected, slot, value, None)
    graph = _graph(projected)
    proposed = {concept.identity: concept for concept in proposal.target_graph}
    reproduced = {concept.identity: concept for concept in graph}
    for identity, descriptor in proposed.items():
        if identity not in reproduced or encode_graph((descriptor,)) != encode_graph(
            (reproduced[identity],)
        ):
            raise NotAcceptable("invalid_migration")
    return projected, graph


def _check_unrelated_users(view, subject, definition):
    for concept in _instances(view):
        if (
            _identity(view, concept) == ROOT_CONCEPT_ID
            and not _is_a(view, concept, subject)
            and any(
                p.identity == definition for p in _definitions(view, concept).values()
            )
        ):
            raise NotAcceptable("invalid_migration")


def _nearest_definitions(view, concept):
    """Nearest definitions for structural comparison, before strict conflict checks."""
    return {name: options[0] for name, options in _binding_candidates(view, concept).items()}


def _binding_candidates(view, concept):
    """Collect bindings even when a prospective concept graph disagrees."""
    bindings = {}
    pending, seen, active = [(concept, False)], set(), set()
    while pending:
        current, exiting = pending.pop()
        if exiting:
            active.remove(current)
            seen.add(current)
            continue
        if current in active:
            raise NotAcceptable("concept_cycle")
        if current in seen:
            continue
        active.add(current)
        for name, definition in _own_definitions(view, current).items():
            bindings.setdefault(name, {})[definition.identity] = definition
        pending.append((current, True))
        pending.extend((parent, False) for parent in reversed(_parents(view, current)))
    return {name: tuple(values.values()) for name, values in bindings.items()}


def _visible_ancestors(view, ancestor_view, concept):
    if _identity(ancestor_view, concept) == ROOT_CONCEPT_ID:
        yield concept
        return
    for parent in _parents(view, concept):
        yield from _visible_ancestors(view, ancestor_view, parent)


def _fallback_conflicts(source, target, subject):
    """Find changed ancestor bindings that could leak a future write to an overlay."""
    for concept in _affected_concepts(source, subject):
        before = _nearest_definitions(source, concept)
        after = _nearest_definitions(target, concept)
        conflicts = {}
        for source_parent, target_parent, _ in _live_ancestors(source, target):
            for ancestor in _visible_ancestors(source, source_parent, concept):
                old_fields = _nearest_definitions(source_parent, ancestor)
                for name, parent_prop in _nearest_definitions(
                    target_parent, ancestor
                ).items():
                    child_prop = after.get(name)
                    if (
                        child_prop is not None
                        and not _same_binding(parent_prop, child_prop)
                        and (
                            not _same_binding(parent_prop, old_fields.get(name))
                            or not _same_binding(child_prop, before.get(name))
                        )
                    ):
                        conflicts[name] = child_prop
        yield from ((concept, conflicts[name]) for name in sorted(conflicts))


def _live_ancestors(source, target):
    pending = [(source, target, (target.unit.identity,))]
    seen = set()
    while pending:
        before, after, path = pending.pop()
        key = id(before), id(after)
        if key in seen:
            continue
        seen.add(key)
        if before is not source:
            yield before, after, path
        for (_, old), (mode, new) in reversed(tuple(zip(before.links, after.links, strict=True))):
            if mode is HandleEnum.OVERLAY:
                pending.append((old, new, (*path, new.unit.identity)))


def _check_birth_bindings(view):
    ancestors = tuple(_live_ancestors(view, view))
    if not ancestors:
        return
    for concept in _instances(view):
        if _identity(view, concept) != ROOT_CONCEPT_ID:
            continue
        selected = _nearest_definitions(view, concept)
        for _, ancestor, path in ancestors:
            for actual in _visible_ancestors(view, ancestor, concept):
                for name, inherited in _nearest_definitions(ancestor, actual).items():
                    current = selected.get(name)
                    if current is not None and not _same_binding(current, inherited):
                        raise NotAcceptable(
                            "migration_conflict",
                            f"migration_conflict: {' -> '.join(path)}: {concept}.{name} selects "
                            f"{_describe_fallback_binding(current)}; live fallback supplies "
                            f"{_describe_fallback_binding(inherited)}",
                        )
