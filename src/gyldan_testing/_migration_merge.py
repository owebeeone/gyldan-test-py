"""Detached conversion and exact binding checks for a direct merge hop."""

from collections import defaultdict
from dataclasses import replace

from gyldan_core import (
    HandleEnum,
    NotAcceptable,
    NotAllowed,
    PropertyType,
    QueryKey,
    SchemaChanged,
    WriterBusy,
)

from . import _migration_metadata as metadata
from ._migration_live import (
    ReadCapture,
    _compatible_tail,
    _graph_binding,
    stage_created,
)
from ._migration_publication import _protected_changes
from ._migration_schema import _apply_detached, _field, _same_binding
from .migrations import _capture_views, _slot_shape
from .queries import _descriptors
from .schema import _definitions, _entries, _slot
from .state import (
    _ABSENT,
    _DELETED,
    _capture,
    _frozen,
    _identity,
    _instances,
    _raw,
    _version,
)


def internal(view, identity):
    return (
        identity in metadata.RESERVED_IDS
        or _identity(view, identity) in metadata._TYPES
    )


def internal_slot(view, slot):
    return internal(view, slot.record_id) or slot == _slot(
        metadata.C, "properties", "migration_head"
    )


def private_slot(source, target, slot, *, all_fields):
    if internal_slot(source, slot):
        if not all_fields:
            raise NotAllowed("immutable_migration_metadata")
        return True
    if (
        slot.property_name == "migration_head"
        and _identity(source, slot.record_id) == metadata.C
    ):
        if _raw(source, slot) != _raw(target, slot):
            raise NotAcceptable("migration_conflict")
        return True
    return False


def managed(source, target, actual, candidate=None):
    return actual is not _ABSENT and (
        (_identity(source, actual) == metadata.C and metadata.heads(source, actual))
        or (
            _identity(target, actual, candidate) == metadata.C
            and metadata.heads(target, actual, candidate)
        )
    )


def _live_units(view):
    for unit, _ in view:
        yield unit
        if unit.mode is HandleEnum.COW:
            break


def _pin(child, parent, source, target, held):
    units = set(_live_units(source)) | set(_live_units(target))
    for unit in sorted(units - set(held), key=lambda unit: unit.identity):
        if not unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy")
        held.append(unit)
    owner = parent._storage._session.owner
    with owner.lock:
        if _version(source) != _version(_capture(child._unit)) or _version(
            target
        ) != _version(_capture(parent._unit)):
            raise NotAcceptable("migration_conflict")


def _reject_schema_changes(parent, source, candidate):
    target = candidate.base
    changed = {
        slot.record_id
        for slot, value in candidate.edits.items()
        if _identity(target, slot.record_id, candidate) in (metadata.C, metadata.P)
        and _raw(target, slot) != (_ABSENT if value is _DELETED else value)
    }
    changed.update(
        identity
        for identity, actual in candidate.created.items()
        if actual in (metadata.C, metadata.P)
    )
    if not changed:
        return
    for actual in _instances(source):
        if _identity(source, actual) != metadata.C or not metadata.heads(
            source, actual
        ):
            continue
        graph = _descriptors(source, (actual,))
        relevant = changed.intersection(graph) or any(
            prop.identity in changed
            for concept in graph.values()
            for prop in concept.properties
        )
        if relevant:
            raise NotAcceptable("migration_conflict")
    with parent._storage._session.owner.lock:
        _, views = _capture_views(parent, include_retained=False)
    if next(_protected_changes(candidate, views), None) is not None or any(
        actual == metadata.C and metadata.heads(target, identity, candidate)
        for identity, actual in candidate.created.items()
    ):
        raise NotAcceptable("migration_conflict")


def _compatible_source(source, snapshot, record, actual):
    visible = _descriptors(source, (actual,))
    expected = {descriptor.identity: descriptor for descriptor in snapshot.graph}
    if actual not in expected or any(
        not (
            _compatible_tail(visible[identity], expected[identity])
            or _compatible_tail(expected[identity], visible[identity])
        )
        for identity in visible.keys() & expected.keys()
    ):
        return False
    names = {prop.name for prop in visible[actual].properties} ^ {
        prop.name for prop in expected[actual].properties
    }
    return not any(
        _raw(source, _slot(record, name)) is not _ABSENT
        or any(_entries(source, record, name))
        for name in names
    )


def _selected_definitions(source, record, definitions, selected):
    allowed = set()
    for name, definition in definitions.items():
        scalar = _slot(record, name)
        keys = {_slot(record, name, key) for key, _ in _entries(source, record, name)}
        if keys:
            complete = keys <= selected and (
                _raw(source, scalar) is _ABSENT or scalar in selected
            )
        else:
            complete = scalar in selected and _field(definition, "shape") not in (
                "list",
                "map",
            )
        if complete:
            allowed.add(definition.identity)
    return allowed


def _authorize(source, record, actual, path, definitions, selected, incompatible):
    allowed = _selected_definitions(source, record, definitions, selected)
    if not incompatible <= allowed:
        raise NotAcceptable("migration_dependency_missing")
    covered = set()
    for step in path:
        proposal = step.edge.proposal
        if proposal.script is None:
            inputs, outputs = set(), set()
        else:
            inputs, outputs = (
                set(proposal.input_definitions),
                set(proposal.output_definitions),
            )
            if not inputs or not outputs or not inputs <= allowed:
                raise NotAcceptable("migration_dependency_missing")
        old_schema, new_schema = (
            _graph_binding(step.source, actual),
            _graph_binding(step.target, actual),
        )
        if old_schema is None or new_schema is None:
            raise NotAcceptable("migration_dependency_missing")
        covered.update(inputs)
        before = {prop.name: prop for prop in old_schema.properties}
        surviving = {
            prop.identity
            for prop in new_schema.properties
            if _same_binding(before.get(prop.name), prop)
        }
        allowed = (allowed & surviving) | outputs
    if not incompatible <= covered:
        raise NotAcceptable("migration_dependency_missing")


def _changes(step, definition):
    proposal = step.edge.proposal
    return (
        definition is not None
        and proposal.script is not None
        and (
            not proposal.output_definitions
            or definition.identity in proposal.output_definitions
        )
    )


def _trial_writes(
    capture, record, actual, source, path, definitions, selected, incompatible
):
    if not _compatible_source(source, path[0].source, record, actual):
        raise NotAcceptable("migration_conflict")
    _authorize(source, record, actual, path, definitions, selected, incompatible)
    result = capture.merge_trial(source, record, actual, path)
    writes = {}
    final = _definitions(capture.view, actual, capture.tx)
    approved = frozenset(
        identity for step in path for identity in step.edge.proposal.output_definitions
    )
    for slot, effect in result.writes.items():
        target = final.get(slot.property_name)
        if (
            target is None
            or target.identity != effect.definition
            or effect.definition not in approved
        ):
            raise NotAcceptable("migration_dependency_missing")
        writes[slot] = _DELETED if effect.value is None else effect.value
    return writes


def _project_record(
    source, record, actual, slots, selected, child_capture, detached, *, all_fields
):
    target, candidate = detached.view, detached.tx
    before = _definitions(source, actual)
    after = _definitions(target, actual, candidate)
    writes, incompatible = {}, set()
    from_path, to_path = child_capture._path_for(actual), detached._path_for(actual)
    prefix = 0
    for left, right in zip(from_path, to_path):
        if left.edge.identity != right.edge.identity:
            break
        prefix += 1
    from_tail, to_tail = from_path[prefix:], to_path[prefix:]
    mapped = False
    direct = []
    for slot in slots:
        name = slot.property_name
        original, receiving = before.get(name), after.get(name)
        if original is None:
            # A removed binding's raw history is neither an incoming value nor a deletion.
            if receiving is None:
                if _raw(source, slot) is _ABSENT:
                    continue
                if all_fields and not child_capture._pending_path(record, actual):
                    continue
            raise NotAcceptable("migration_dependency_missing")
        compatible = _same_binding(original, receiving)
        forward_input = any(
            original.identity in step.edge.proposal.input_definitions
            for step in to_tail
        )
        if (
            not compatible
            or any(_changes(step, original) for step in from_tail)
            or any(_changes(step, receiving) for step in to_tail)
            or forward_input
        ):
            if from_tail and to_tail:
                raise NotAcceptable("migration_conflict")
            if from_tail or not to_tail:
                raise NotAcceptable("migration_dependency_missing")
            if not compatible:
                incompatible.add(original.identity)
            elif forward_input:
                direct.append(slot)
            mapped = True
            continue
        direct.append(slot)
    if (mapped and from_path) or any(
        _changes(step, before[slot.property_name])
        for step in from_path
        for slot in direct
    ):
        pending = child_capture.inspect(record, actual)
        if pending is not None:
            source = _apply_detached(source, source[0][0], {}, pending.edits)
    for slot in direct:
        value = _raw(source, slot)
        writes[slot] = _DELETED if value is _ABSENT else value
    if mapped:
        converted = _trial_writes(
            detached, record, actual, source, to_tail, before, selected, incompatible
        )
        for slot, value in converted.items():
            if slot in writes and writes[slot] != value:
                raise NotAcceptable("migration_conflict")
            writes[slot] = value
    return writes


def project(child, parent, source, candidate, selected, held, *, all_fields):
    target, tx = candidate.base, parent._tx
    if (
        _identity(source, metadata.MIGRATION) is _ABSENT
        and _identity(target, metadata.MIGRATION) is _ABSENT
    ):
        return candidate
    _reject_schema_changes(parent, source, candidate)
    selected = frozenset(selected)
    edits = dict(candidate.edits)
    affected = defaultdict(dict)
    for slot, value in candidate.edits.items():
        actual = _identity(source, slot.record_id)
        if actual is _ABSENT:
            actual = _identity(target, slot.record_id)
        if managed(source, target, actual, candidate):
            affected[slot.record_id][slot] = value
            del edits[slot]
    created = {
        record: actual
        for record, actual in candidate.created.items()
        if managed(source, target, actual, candidate)
    }
    if not affected and not created:
        return candidate
    if any(len(unit.parents) > 1 for unit, _ in (*source, *target)):
        raise NotAcceptable("migration_conflict")
    _pin(child, parent, source, target, held)

    child_capture = ReadCapture(child, source, None, transient=True)
    detached = ReadCapture(parent, target, candidate, transient=True)
    receiver = ReadCapture(parent, target, tx)
    changed = set()
    for record, raw in affected.items():
        actual = _identity(source, record)
        if actual is _ABSENT:
            continue
        if not all_fields and any(slot.record_id == record for slot in selected):
            raw = raw.keys() & selected
        try:
            projected = _project_record(
                source,
                record,
                actual,
                raw,
                selected,
                child_capture,
                detached,
                all_fields=all_fields,
            )
        except SchemaChanged as error:
            raise NotAcceptable("migration_conflict") from error
        if record in created:
            edits.update(projected)
        elif projected:
            logical = receiver.inspect(record, actual)
            for slot, value in projected.items():
                if _raw(target, slot, logical) != (
                    _ABSENT if value is _DELETED else value
                ):
                    edits[slot] = value
                    changed.add(record)

    pending = receiver.attach_inspected(tx, sorted(changed))
    candidate = parent._stage(created=candidate.created, edits=edits)
    if pending is not tx:
        candidate = replace_with_baseline(candidate, pending)
    for slot, value in edits.items():
        if slot.record_id in affected:
            definition = _definitions(
                target, _identity(target, slot.record_id, candidate), candidate
            )[slot.property_name]
            kind = _slot_shape(definition, QueryKey(slot.property_instance_id))
            if value is _DELETED:
                if (
                    slot.property_instance_id is None
                    and definition.required
                    and definition.default is None
                ):
                    raise NotAcceptable("invalid_migration_result")
            elif kind is not PropertyType.UNKNOWN and value.property_type is not kind:
                raise NotAcceptable("property_type_mismatch")
    for record, actual in created.items():
        if not metadata.heads(target, actual, candidate):
            continue
        for definition in _definitions(target, actual, candidate).values():
            if (
                definition.required
                and definition.default is None
                and _field(definition, "shape") not in ("list", "map")
                and _raw(target, _slot(record, definition.name), candidate) is _ABSENT
            ):
                raise NotAcceptable("invalid_migration_result")
        candidate = stage_created(parent, candidate, record, actual)
    return candidate


def replace_with_baseline(candidate, baseline):
    return replace(
        candidate,
        created=_frozen({**baseline.created, **candidate.created}),
        edits=_frozen({**baseline.edits, **candidate.edits}),
        stores=baseline.stores,
        materialized=baseline.materialized,
        owned_writes=baseline.owned_writes,
    )
