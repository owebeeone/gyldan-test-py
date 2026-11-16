"""Schema is ordinary property data, resolved through one captured view."""

from gyldan_core import (
    ROOT_CONCEPT_ID as C,
)
from gyldan_core import (
    ROOT_PROPERTY_CONCEPT_ID as P,
)
from gyldan_core import (
    NotAcceptable,
    NotThere,
    PropertyDescriptor,
    PropertyKey,
)
from gyldan_core import (
    PropertyType as T,
)
from gyldan_core import (
    PropertyValue as V,
)
from gyldan_core.builtins import _DEFINITIONS

from .state import _ABSENT, _identity, _instances, _raw, _slots


def _slot(identity, name, key=None):
    return PropertyKey(identity, name, key)


def _get(view, identity, name, tx=None):
    return _raw(view, _slot(identity, name), tx)


def _entries(view, identity, name, tx=None):
    for slot in _slots(view, tx):
        if (
            slot.record_id == identity
            and slot.property_name == name
            and slot.property_instance_id is not None
        ):
            value = _raw(view, slot, tx)
            if value is not _ABSENT:
                yield slot.property_instance_id, value


def _require_concept(view, identity, tx=None):
    if _identity(view, identity, tx) != C:
        raise NotAcceptable("not_concept")


def _parents(view, identity, tx=None):
    _require_concept(view, identity, tx)
    result = []
    for _, value in _entries(view, identity, "extends", tx):
        if value.property_type is not T.CONCEPT_INSTANCE or value.value is None:
            raise NotAcceptable("invalid_parent")
        _require_concept(view, value.value, tx)
        if value.value not in result:
            result.append(value.value)
    return tuple(result)


def _is_a(view, concept, expected, tx=None, path=()):
    if concept == expected:
        return True
    if concept in path:
        raise NotAcceptable("concept_cycle")
    return any(
        _is_a(view, parent, expected, tx, path + (concept,))
        for parent in _parents(view, concept, tx)
    )


def _definition(view, identity, tx=None):
    if _identity(view, identity, tx) != P:
        raise NotAcceptable("not_property_definition")
    name = _get(view, identity, "name", tx)
    kind = _get(view, identity, "property_type", tx)
    required = _get(view, identity, "required", tx)
    default = _get(view, identity, "default", tx)
    if (
        name is _ABSENT
        or kind is _ABSENT
        or required is _ABSENT
        or (
            name.property_type is not T.STRING
            or not name.value
            or kind.property_type is not T.STRING
            or required.property_type is not T.BOOLEAN
        )
    ):
        raise NotAcceptable("invalid_definition")
    try:
        declared = T(kind.value)
    except ValueError as error:
        raise NotAcceptable("invalid_property_type") from error
    if (
        default is not _ABSENT
        and declared is not T.UNKNOWN
        and default.property_type is not declared
    ):
        raise NotAcceptable("default_type_mismatch")
    metadata = tuple(
        (n, v)
        for n in (
            "python_name",
            "shape",
            "element_type",
            "value_type",
            "target_concept",
        )
        if (v := _get(view, identity, n, tx)) is not _ABSENT
    )
    target = dict(metadata).get("target_concept")
    if target is not None and target.value is not None:
        _require_concept(view, target.value, tx)
    if (
        default is not _ABSENT
        and default.property_type is T.CONCEPT_INSTANCE
        and default.value is not None
    ):
        actual = _identity(view, default.value, tx)
        if actual is _ABSENT:
            raise NotAcceptable("invisible_reference")
        if (
            target is not None
            and target.value is not None
            and not _is_a(view, actual, target.value, tx)
        ):
            raise NotAcceptable("reference_target_mismatch")
    return PropertyDescriptor(
        identity,
        name.value,
        declared,
        required.value,
        None if default is _ABSENT else default,
        metadata,
    )


def _own_definitions(view, concept, tx=None):
    _require_concept(view, concept, tx)
    result = {}
    for key, value in _entries(view, concept, "properties", tx):
        if value.property_type is not T.CONCEPT_INSTANCE or value.value is None:
            raise NotAcceptable("invalid_definition")
        definition = _definition(view, value.value, tx)
        if key != definition.name:
            raise NotAcceptable("definition_name_mismatch")
        result[definition.name] = definition
    return result


def _definitions(view, concept, tx=None, path=()):
    if concept in path:
        raise NotAcceptable("concept_cycle")
    result = _own_definitions(view, concept, tx)
    for parent in _parents(view, concept, tx):
        for name, definition in _definitions(
            view, parent, tx, path + (concept,)
        ).items():
            if name in result and result[name].identity != definition.identity:
                raise NotAcceptable("definition_conflict")
            result[name] = definition
    return result


def _validate_topology(view, tx):
    names = set()
    for identity in _instances(view, tx):
        if _identity(view, identity, tx) == C:
            _definitions(view, identity, tx)
            name = _get(view, identity, "name", tx)
            if name is _ABSENT or name.property_type is not T.STRING or not name.value:
                raise NotAcceptable("invalid_concept_name")
            if name.value in names:
                raise NotAcceptable("duplicate_concept_name")
            names.add(name.value)


def _validate_assignment(view, slot, value, tx):
    concept = _identity(view, slot.record_id, tx)
    if concept is _ABSENT:
        raise NotThere("instance")
    definition = _definitions(view, concept, tx).get(slot.property_name)
    if definition is None:
        raise NotAcceptable("undefined_property")
    if not isinstance(value, V):
        raise NotAcceptable("invalid_value")
    if (
        definition.property_type is not T.UNKNOWN
        and definition.property_type is not value.property_type
    ):
        raise NotAcceptable("property_type_mismatch")
    if value.property_type is T.CONCEPT_INSTANCE and value.value is not None:
        target_concept = _identity(view, value.value, tx)
        if target_concept is _ABSENT:
            raise NotAcceptable("invisible_reference")
        target = dict(definition.metadata).get("target_concept")
        if (
            target is not None
            and target.value is not None
            and not _is_a(view, target_concept, target.value, tx)
        ):
            raise NotAcceptable("reference_target_mismatch")


def _bootstrap():
    created = {C: C, P: C}
    slots = {}

    def put(identity, name, value, kind, key=None):
        slots[_slot(identity, name, key)] = ((0, V(value, kind)),)

    for identity, name, python_name, owner in (
        (C, "concept", "Concept", "concept"),
        (P, "property", "Property", "property"),
    ):
        put(identity, "name", name, T.STRING)
        put(identity, "python_name", python_name, T.STRING)
        for did, dname, _, _, applies, _, _ in _DEFINITIONS:
            if applies in ("both", owner):
                put(identity, "properties", did, T.CONCEPT_INSTANCE, dname)
    for identity, name, kind, required, _, shape, target in _DEFINITIONS:
        created[identity] = P
        put(identity, "name", name, T.STRING)
        put(identity, "property_type", kind.value, T.STRING)
        put(identity, "required", required, T.BOOLEAN)
        if shape is not None:
            put(identity, "shape", shape, T.STRING)
        if target is not None:
            put(identity, "target_concept", target, T.CONCEPT_INSTANCE)
    return created, slots
