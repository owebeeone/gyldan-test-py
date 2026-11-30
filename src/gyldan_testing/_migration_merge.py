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
from . import map_order
from ._migration_live import (
    ReadCapture,
    _compatible_tail,
    _graph_binding,
    _receiving_source,
    placed_receipts,
    stage_created,
)
from ._migration_schema import _apply_detached, _field, _same_binding
from .migrations import _origin_slot, _slot_shape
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


def _check_schema_changes(source, candidate):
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
    prospective = _apply_detached(
        target, target[0][0], candidate.created, candidate.edits
    )
    for actual in _instances(prospective):
        if _identity(target, actual) != metadata.C:
            continue
        after = metadata.heads(prospective, actual)
        if not after and not managed(source, target, actual):
            continue
        before = metadata.heads(target, actual)
        if before != after or not _compatible_tail(
            _descriptors(target, (actual,)).get(actual),
            _descriptors(prospective, (actual,))[actual],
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


def _selected_key_tombstone(source, record, definition, selected):
    for slot in selected:
        if (
            slot.record_id != record
            or slot.property_name != definition.name
            or slot.property_instance_id is None
        ):
            continue
        value, origin = _origin_slot(source, slot)
        if value is not None or origin is None:
            continue
        try:
            _slot_shape(definition, QueryKey(slot.property_instance_id))
        except NotAcceptable as error:
            if error.reason == "wrong_key_kind":
                continue
            raise
        return True
    return False


def _selected_definitions(source, record, definitions, selected):
    allowed = set()
    for name, definition in definitions.items():
        scalar = _slot(record, name)
        keys = {_slot(record, name, key) for key, _ in _entries(source, record, name)}
        has_scalar = _field(definition, "shape") not in ("list", "map")
        if keys or _selected_key_tombstone(source, record, definition, selected):
            applicable = has_scalar and (
                not keys
                or _origin_slot(source, scalar)[1] is not None
                or definition.default is not None
                or definition.required
            )
            complete = keys <= selected and (not applicable or scalar in selected)
        else:
            complete = has_scalar and scalar in selected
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
    capture, record, actual, source, path, definitions, selected, incompatible,
    physical, projection,
):
    if not _compatible_source(source, path[0].source, record, actual):
        raise NotAcceptable("migration_conflict")
    _authorize(source, record, actual, path, definitions, selected, incompatible)
    result = capture.merge_trial(physical, record, actual, path, projection=projection)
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
    return writes, {slot: effect.placement for slot, effect in result.writes.items() if effect.placement}


def _owned_input_route(
    capture, record, actual, slots, selected, from_path, to_path, prefix
):
    pending = capture._pending_path(record, actual)
    if not pending:
        return None
    source = _receiving_source(capture.owner, capture.view, pending[0].source.anchor)
    definitions = _definitions(source, actual)
    inputs = {
        definition
        for step in pending
        for definition in step.edge.proposal.input_definitions
        if step.edge.proposal.script is not None
    }
    local = ["layer", capture.view[0][0].identity]
    owned = any(
        slot in selected
        and (definition := definitions.get(slot.property_name)) is not None
        and definition.identity in inputs
        and _origin_slot(source, slot)[1] == local
        and _origin_slot(source, slot) == _origin_slot(capture.view, slot)
        for slot in slots
    )
    if not owned:
        return None
    if prefix != len(from_path):
        raise NotAcceptable(
            "migration_conflict"
            if prefix < len(to_path)
            else "migration_dependency_missing"
        )
    return source, to_path[len(from_path) - len(pending) :], definitions


def _receiving_path(capture, actual):
    if _identity(capture.authority, actual) == metadata.C:
        return capture._path_for(actual)
    heads = metadata.heads(capture.view, actual, capture.tx)
    if not heads:
        return ()
    if len(heads) != 1:
        raise NotAcceptable("migration_conflict")
    head = heads[0]
    if _identity(capture.authority, head) != metadata.MIGRATION:
        raise NotAcceptable("migration_dependency_missing")
    transition = metadata.transition(capture.authority, head)
    path = capture._path_for(transition.subject)
    if not path or path[-1].edge.identity != head:
        raise NotAcceptable("migration_dependency_missing")
    return path


def _project_record(
    source, record, actual, slots, selected, child_capture, detached, *, all_fields
):
    target, candidate = detached.view, detached.tx
    before = _definitions(source, actual)
    after = _definitions(target, actual, candidate)
    writes, incompatible = {}, set()
    placements, transfers = {}, {}
    from_path, to_path = (
        child_capture._path_for(actual),
        _receiving_path(detached, actual),
    )
    if from_path and _identity(detached.authority, actual) is _ABSENT:
        # Compare the complete authoritative chains. The class may have
        # been created after either chain's historical graphs were committed.
        from_path = child_capture._path_for(from_path[-1].edge.subject)
    prefix = 0
    for left, right in zip(from_path, to_path):
        if left.edge.identity != right.edge.identity:
            break
        prefix += 1
    from_tail, to_tail = from_path[prefix:], to_path[prefix:]
    route = (
        _owned_input_route(
            child_capture, record, actual, slots, selected, from_path, to_path, prefix
        )
        if all_fields and from_path
        else None
    )
    mapping_source, mapping_path, mapping_defs = route or (
        source,
        to_tail,
        before,
    )
    mapped = False
    direct = []
    for slot in slots:
        name = slot.property_name
        historical = route is not None and name in mapping_defs
        original = mapping_defs[name] if historical else before.get(name)
        receiving = after.get(name)
        if original is None:
            # A removed binding's raw history is neither an incoming value nor a deletion.
            if receiving is None:
                if _raw(source, slot) is _ABSENT:
                    continue
                if all_fields and not child_capture._pending_path(record, actual):
                    continue
            raise NotAcceptable("migration_dependency_missing")
        compatible = _same_binding(original, receiving)
        outgoing = () if historical else from_tail
        incoming = mapping_path if historical else to_tail
        forward_input = any(
            original.identity in step.edge.proposal.input_definitions
            for step in incoming
        )
        target_output = any(_changes(step, receiving) for step in incoming)
        if (
            not compatible
            or any(_changes(step, original) for step in outgoing)
            or target_output
            or forward_input
        ):
            if outgoing and incoming:
                raise NotAcceptable("migration_conflict")
            if outgoing or not incoming or route and not historical:
                raise NotAcceptable("migration_dependency_missing")
            if not compatible:
                incompatible.add(original.identity)
            elif forward_input and not target_output:
                direct.append((slot, historical))
            mapped = True
            continue
        direct.append((slot, historical))
    if mapped and _graph_binding(mapping_path[0].source, actual) is None:
        raise NotAcceptable("migration_dependency_missing")
    physical = source
    child_positions = {}
    if route is None and (
        mapped
        and from_path
        or any(
            _changes(step, before[slot.property_name])
            for step in from_path
            for slot, _ in direct
        )
    ):
        pending = child_capture.inspect(record, actual, positions=False)
        if pending is not None:
            source = _apply_detached(source, source[0][0], {}, pending.edits)
            if record in child_capture.results:
                child_positions = child_capture.results[record].writes
    for slot, historical in direct:
        value = _raw(mapping_source if historical else source, slot)
        writes[slot] = _DELETED if value is _ABSENT else value
        effect = child_positions.get(slot) if not historical else None
        if effect and effect.placement:
            placements[slot] = effect.placement
        elif value is not _ABSENT and slot.property_instance_id is not None:
            origin = mapping_source if historical else physical
            address = map_order.collection(slot)
            if (map_order.shape(map_order.definition(origin, address)) == "map"
                and _raw(origin, slot) is not _ABSENT):
                transfers[slot] = map_order.effective_position(origin, slot)
    if mapped:
        converted, order = _trial_writes(
            detached,
            record,
            actual,
            mapping_source if route else source,
            mapping_path,
            mapping_defs,
            selected,
            incompatible,
            mapping_source if route else physical,
            child_positions if route is None else {},
        )
        for slot, value in converted.items():
            if slot in writes and writes[slot] != value:
                raise NotAcceptable("migration_conflict")
            writes[slot] = value
        placements.update(order)
        for slot in order:
            transfers.pop(slot, None)
    return writes, placements, transfers


def _requested_positions(view, local, intents):
    sequences = defaultdict(list)
    for slot, intent in intents.items():
        sequences[map_order.collection(slot)].append((slot, intent))
    retained = {}
    for address, sequence in sequences.items():
        sequence.sort(key=lambda member: member[1].sequence)
        last = None
        for slot, intent in sequence:
            incoming = local.writes.get(slot) if local is not None else None
            if incoming is not None and incoming.placement is not None:
                existing = incoming.placement
                order, recipe = (True, existing.sequence), existing.recipe
            elif (_raw(view, slot) is not _ABSENT and
                  map_order.shape(map_order.definition(view, address)) == "map"):
                existing = map_order.effective_position(view, slot)
                order, recipe = (False, existing.token), existing.recipe
            else:
                order, recipe = None, None
            if order is None or recipe != intent.recipe or last is not None and last >= order:
                retained.update(sequence)
                break
            last = order
    return retained


def _prune_selected(created, edits, selected):
    selected_owners = {slot.record_id for slot in selected}
    roots = {
        slot.record_id
        for slot in edits
        if slot.record_id not in created or slot.record_id in selected_owners
    }
    references = defaultdict(set)
    for slot, value in edits.items():
        if (
            value is not _DELETED
            and value.property_type is PropertyType.CONCEPT_INSTANCE
            and value.value in created
        ):
            references[slot.record_id].add(value.value)
    for record, actual in created.items():
        if actual in created:
            references[record].add(actual)
    pending, reachable = list(roots), set()
    while pending:
        record = pending.pop()
        if record not in reachable:
            reachable.add(record)
            pending.extend(references[record])
    return (
        {record: actual for record, actual in created.items() if record in reachable},
        {slot: value for slot, value in edits.items() if slot.record_id in reachable},
    )


def project(child, parent, source, candidate, selected, held, *, all_fields):
    target, tx = candidate.base, parent._tx
    if (
        _identity(source, metadata.MIGRATION) is _ABSENT
        and _identity(target, metadata.MIGRATION) is _ABSENT
    ):
        return candidate
    _check_schema_changes(source, candidate)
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

    child_capture = ReadCapture(child, source, None, transient=True, placement_role="import")
    detached = ReadCapture(parent, target, candidate, transient=True)
    receiver = ReadCapture(parent, target, tx)
    changed = set()
    desired, transfer = {}, {}
    for record, raw in affected.items():
        actual = _identity(source, record)
        if actual is _ABSENT:
            continue
        if not all_fields and any(slot.record_id == record for slot in selected):
            raw = raw.keys() & selected
        try:
            projected, placements, transfers = _project_record(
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
            edits.update(
                (slot, value)
                for slot, value in projected.items()
                if value is not _DELETED
            )
            desired.update(placements)
            transfer.update(transfers)
        elif projected:
            logical = receiver.inspect(record, actual, positions=False)
            local = receiver.results.get(record)
            moves = _requested_positions(target, local, placements)
            for slot, value in projected.items():
                copied = transfers.get(slot)
                existing = None
                address = map_order.collection(slot)
                local_effect = local.writes.get(slot) if local is not None else None
                if (copied and _raw(target, slot) is not _ABSENT and
                    map_order.shape(map_order.definition(target, address)) == "map" and
                    not (local_effect is not None and local_effect.placement)):
                    existing = map_order.effective_position(target, slot)
                if slot in moves or copied and copied != existing or _raw(target, slot, logical) != (
                    _ABSENT if value is _DELETED else value
                ):
                    edits[slot] = value
                    changed.add(record)
                    if copied:
                        transfer[slot] = copied
            desired.update(moves)

    entries = candidate.created
    if not all_fields:
        entries, edits = _prune_selected(entries, edits, selected)
    pending = receiver.attach_inspected(tx, sorted(changed), defer_positions=True)
    candidate = parent._stage(created=entries, edits=edits, track_positions=False)
    if pending is not tx:
        candidate = replace_with_baseline(candidate, pending)
    ordered = []
    for record in sorted(changed):
        local = receiver.results.get(record)
        if local is not None:
            ordered.extend(sorted(
                ((slot, effect.placement) for slot, effect in local.writes.items()
                 if effect.placement and slot not in desired and slot not in transfer
                 and candidate.edits.get(slot) is not _DELETED),
                key=lambda member: member[1].sequence,
            ))
    ordered.extend(sorted(desired.items(), key=lambda member: member[1].sequence))
    for slot in candidate.edits:
        if slot not in transfer and slot not in desired and slot in edits and slot.record_id not in affected:
            original = _raw(source, slot)
            if (original is not _ABSENT and slot.property_instance_id is not None and
                map_order.shape(map_order.definition(source, map_order.collection(slot))) == "map"):
                transfer[slot] = map_order.effective_position(source, slot)
    candidate = map_order.track(tx, candidate, candidate.edits, transferred=transfer,
                                promoted=[(slot, intent.recipe) for slot, intent in ordered if slot in candidate.edits])
    if pending is not tx:
        candidate = placed_receipts(candidate)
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
        if record not in entries or not metadata.heads(target, actual, candidate):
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
