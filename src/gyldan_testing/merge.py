"""Prepare dependency-complete parent effects before one atomic publication."""

from dataclasses import replace

from gyldan_core import (
    AllKeysEnum,
    NotAcceptable,
    NotAllowed,
    PropertyKey,
    PropertyType,
    WriterBusy,
)

from . import _migration_merge as migration
from . import map_order
from .schema import (
    _definitions,
    _slot,
    _validate_assignment,
    _validate_topology,
)
from .state import _ABSENT, _DELETED, _capture, _identity, _raw, _slots


def _merge(child, keys, *, parent=None):
    child._check(mutable=True)
    if not child._unit.parents:
        raise NotAllowed("root_merge")
    if child._tx is not None:
        raise NotAllowed("transaction_open")
    if keys is not AllKeysEnum.ALL and (
        not isinstance(keys, (set, frozenset))
        or any(not isinstance(k, PropertyKey) for k in keys)
    ):
        raise NotAcceptable("invalid_selection")
    if parent is None:
        if len(child._unit.parents) != 1:
            raise NotAcceptable("merge_parent_required")
        parent = child._storage._handle(child._unit.parents[0])
    elif not isinstance(parent, type(child)):
        raise NotAcceptable("invalid_merge_parent")
    if parent._storage._session.owner is not child._storage._session.owner:
        raise NotAcceptable("foreign_parent")
    if parent._unit not in child._unit.parents:
        raise NotAcceptable("not_direct_parent")
    parent._check(mutable=True)
    if parent._tx is not None:
        raise NotAllowed("transaction_open")
    acquired = []
    for unit in sorted((child._unit, parent._unit), key=lambda u: u.identity):
        if not unit.writer.acquire(blocking=False):
            for held in reversed(acquired):
                held.writer.release()
            raise WriterBusy("writer_busy", unit.identity)
        acquired.append(unit)
    parent_reserved = True
    try:
        child._check(mutable=True)
        parent._begin_locked()
        parent_reserved = False  # The parent transaction now owns its guard.
        try:
            owner = child._storage._session.owner
            with owner.lock:
                view = _capture(child._unit)
            tx = parent._tx
            selected = (
                list(view[0][1].slots)
                if keys is AllKeysEnum.ALL
                else sorted(
                    keys,
                    key=lambda k: (
                        k.record_id,
                        k.property_name,
                        repr(k.property_instance_id),
                    ),
                )
            )
            selected = [
                slot
                for slot in selected
                if not migration.private_slot(
                    view, tx.base, slot, all_fields=keys is AllKeysEnum.ALL
                )
            ]
            named = frozenset(selected) if keys is not AllKeysEnum.ALL else frozenset()
            named_owners = {slot.record_id for slot in named}
            created = {}
            edits = {}
            visited = set()
            missing = []

            def include(identity):
                if (
                    identity in visited
                    or _identity(tx.base, identity, tx) is not _ABSENT
                ):
                    return
                visited.add(identity)
                concept = _identity(view, identity)
                if concept is _ABSENT:
                    raise NotAcceptable("missing_merge_dependency")
                if migration.internal(view, identity):
                    raise NotAcceptable("migration_dependency_missing")
                include(concept)
                created[identity] = concept
                # Copy all fields for an instance newly entering the parent;
                # existing instances receive only selected fields below.
                selected_only = identity in named_owners and migration.managed(
                    view, tx.base, concept
                )
                for slot in _slots(view):
                    if (
                        slot.record_id == identity
                        and (not selected_only or slot in named)
                        and not migration.internal_slot(view, slot)
                    ):
                        value = _raw(view, slot)
                        if value is not _ABSENT:
                            edits[slot] = value
                            if (
                                value.property_type is PropertyType.CONCEPT_INSTANCE
                                and value.value is not None
                            ):
                                include(value.value)

            if keys is AllKeysEnum.ALL:
                for identity in view[0][1].created:
                    if not migration.internal(view, identity):
                        include(identity)
            for slot in selected:
                value = _raw(view, slot)
                if value is _ABSENT:
                    if _identity(tx.base, slot.record_id, tx) is not _ABSENT:
                        edits[slot] = _DELETED
                    else:
                        actual = _identity(view, slot.record_id)
                        if slot in named and migration.managed(view, (), actual):
                            include(slot.record_id)
                        missing.append(slot)
                    continue
                include(slot.record_id)
                concept = _identity(view, slot.record_id)
                if migration.managed(view, tx.base, concept):
                    if (
                        value.property_type is PropertyType.CONCEPT_INSTANCE
                        and value.value is not None
                    ):
                        include(value.value)
                    edits[slot] = value
                    continue
                definition = _definitions(view, concept).get(slot.property_name)
                if definition is None:
                    raise NotAcceptable("undefined_merge_property")
                # A selected value may need a child-created schema definition.
                include(definition.identity)
                attach = _slot(concept, "properties", definition.name)
                # Preserve inheritance: attach only a definition owned by concept.
                attached = _raw(view, attach)
                if attached is not _ABSENT:
                    edits[attach] = attached
                if (
                    value.property_type is PropertyType.CONCEPT_INSTANCE
                    and value.value is not None
                ):
                    include(value.value)
                edits[slot] = value
            for slot in missing:
                actual = created.get(slot.record_id, _ABSENT)
                if migration.managed(view, tx.base, actual):
                    edits[slot] = _DELETED
            transferred = {}
            for slot, value in edits.items():
                address = map_order.collection(slot)
                if (
                    slot.property_instance_id is not None and value is not _DELETED
                    and map_order.shape(map_order.definition(view, address)) == "map"
                ):
                    transferred[slot] = map_order.effective_position(view, slot)
            candidate = parent._stage(created=created, edits=edits, track_positions=False)
            candidate = migration.project(
                child,
                parent,
                view,
                candidate,
                selected,
                acquired,
                all_fields=keys is AllKeysEnum.ALL,
            )
            candidate = map_order.track_unplaced(candidate, transferred)
            _validate_topology(tx.base, candidate)
            for slot, value in candidate.edits.items():
                if value is not _DELETED:
                    _validate_assignment(tx.base, slot, value, candidate)
            parent._tx = replace(candidate, merge_source=view)
            return parent._commit_guarded(held_units=acquired)
        except BaseException:
            if parent._tx is not None:
                parent.rollback()
            raise
    finally:
        for unit in reversed(acquired):
            if unit is not parent._unit or parent_reserved:
                unit.writer.release()
