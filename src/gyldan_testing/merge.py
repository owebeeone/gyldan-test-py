"""Prepare dependency-complete parent effects before one atomic publication."""

from gyldan_core import (
    AllKeysEnum,
    NotAcceptable,
    NotAllowed,
    PropertyKey,
    PropertyType,
    WriterBusy,
)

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
            raise WriterBusy("writer_busy")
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
            created = {}
            edits = {}
            visited = set()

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
                include(concept)
                created[identity] = concept
                # Copy all fields for an instance newly entering the parent;
                # existing instances receive only selected fields below.
                for slot in _slots(view):
                    if slot.record_id == identity:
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
                    include(identity)
            for slot in selected:
                value = _raw(view, slot)
                if value is _ABSENT:
                    if _identity(tx.base, slot.record_id, tx) is not _ABSENT:
                        edits[slot] = _DELETED
                    continue
                include(slot.record_id)
                concept = _identity(view, slot.record_id)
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
            candidate = parent._stage(created=created, edits=edits)
            _validate_topology(tx.base, candidate)
            for slot, value in edits.items():
                if value is not _DELETED:
                    _validate_assignment(tx.base, slot, value, candidate)
            parent._tx = candidate
            return parent.commit()
        except BaseException:
            if parent._tx is not None:
                parent.rollback()
            raise
    finally:
        if parent_reserved:
            parent._unit.writer.release()
        child._unit.writer.release()
