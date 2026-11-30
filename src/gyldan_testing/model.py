"""Thin instance facades and atomic compound creation/definition helpers."""

from gyldan_core import (
    ROOT_CONCEPT_ID as C,
)
from gyldan_core import (
    ROOT_PROPERTY_CONCEPT_ID as P,
)
from gyldan_core import (
    ConceptBuilder,
    ConceptInstance,
    NotAcceptable,
    NotAllowed,
    NotThere,
)
from gyldan_core import (
    PropertyType as T,
)
from gyldan_core import (
    PropertyValue as V,
)
from gyldan_core._property_validator import property_validator_json
from gyldan_core.migrations import reject_migration_reentry
from gyldan_core.values import _text

from . import _migration_metadata as migration_metadata
from .schema import (
    _definition,
    _definitions,
    _get,
    _own_definitions,
    _require_concept,
    _slot,
    _validate_assignment,
    _validate_topology,
)
from .state import _ABSENT, _DELETED, _identity, _raw


class _Instance(ConceptInstance):
    def __init__(self, handle, identity, known_concept=None):
        self._handle = handle
        self._identity = identity
        self._known_concept = known_concept

    def get_handle(self):
        self._handle._check()
        return self._handle

    def get_instance_id(self):
        self._handle._check()
        return self._identity

    def get_concept_id(self):
        self._handle._check()
        if self._known_concept is not None:
            return self._known_concept
        view, tx = self._handle._read()
        result = _identity(view, self._identity, tx)
        if result is _ABSENT:
            raise NotThere("instance")
        return result

    def get_concept_name(self):
        view, tx = self._handle._read()
        concept = _identity(view, self._identity, tx)
        if concept is _ABSENT:
            raise NotThere("instance")
        value = _get(view, self._identity if concept == C else concept, "name", tx)
        if value is _ABSENT:
            raise NotThere("concept_name")
        return value.value

    def get_property_definitions(self):
        view, tx = self._handle._read()
        return {
            name: _Instance(self._handle, definition.identity, P)
            for name, definition in _definitions(view, self._identity, tx).items()
        }

    def get_own_property_definitions(self):
        view, tx = self._handle._read()
        return {
            name: _Instance(self._handle, definition.identity, P)
            for name, definition in _own_definitions(view, self._identity, tx).items()
        }

    def get_property_keys(self, property_name):
        from gyldan_core import QueryKey
        from gyldan_core.values import _text

        from .schema import _entries

        _text(property_name)
        view, tx = self._handle._read_record(self._identity)
        return tuple(
            sorted(
                QueryKey(key)
                for key, _ in _entries(view, self._identity, property_name, tx)
            )
        )

    def remove_keyed_property(self, property_name, key):
        from gyldan_core.values import _key

        if _key(key)[0] == 0:
            raise NotAcceptable("no_entry_key")
        self._handle._remove(self._identity, property_name, key)

    def get_property_definition(self, property_name):
        _text(property_name)
        definitions = self.get_property_definitions()
        if property_name not in definitions:
            raise NotAcceptable("undefined_property")
        return definitions[property_name]

    def define_property(
        self, name, property_type, required, default=None, *, validator=None
    ):
        _text(name, nonempty=True)
        if (
            not isinstance(property_type, T)
            or type(required) is not bool
            or (
                default is not None
                and (
                    not isinstance(default, V)
                    or default.property_type is not property_type
                )
            )
        ):
            raise NotAcceptable("invalid_definition")
        handle = self._handle
        tx = handle._writing()
        migration_metadata.guard_slot(
            tx.base, tx, _slot(self._identity, "properties", name)
        )
        own = _own_definitions(tx.base, self._identity, tx)
        validator_document = property_validator_json(validator, property_type, default)
        identity = (
            own[name].identity
            if name in own
            else handle._storage._session.owner.allocate()
        )
        edits = {
            _slot(identity, "name"): V(name, T.STRING),
            _slot(identity, "property_type"): V(property_type.value, T.STRING),
            _slot(identity, "required"): V(required, T.BOOLEAN),
            _slot(identity, "default"): _DELETED if default is None else default,
            _slot(identity, "validator"): (
                _DELETED
                if validator_document is None
                else V(validator_document, T.STRING)
            ),
            _slot(self._identity, "properties", name): V(identity, T.CONCEPT_INSTANCE),
        }
        created = {} if name in own else {identity: P}
        candidate = handle._stage(created=created, edits=edits)
        name_slot = _slot(identity, "name")
        _validate_assignment(tx.base, name_slot, edits[name_slot], candidate)
        _validate_topology(tx.base, candidate)
        if (
            default is not None
            and default.property_type is T.CONCEPT_INSTANCE
            and default.value is not None
            and _identity(tx.base, default.value, candidate) is _ABSENT
        ):
            raise NotAcceptable("invisible_reference")
        handle._tx = candidate
        return identity

    def use_property(self, property_id):
        tx = self._handle._writing()
        _require_concept(tx.base, self._identity, tx)
        definition = _definition(tx.base, property_id, tx)
        migration_metadata.guard_slot(
            tx.base, tx, _slot(self._identity, "properties", definition.name)
        )
        candidate = self._handle._stage(
            edits={
                _slot(self._identity, "properties", definition.name): V(
                    property_id, T.CONCEPT_INSTANCE
                )
            }
        )
        _validate_topology(tx.base, candidate)
        self._handle._tx = candidate

    def create_instance(self):
        return _Builder(self._handle, self._identity, "").build()

    def get_concept_builder(self, concept_name):
        self._handle._check()
        return _Builder(self._handle, self._identity, concept_name)

    def get_property(self, property_name):
        return self.get_keyed_property(property_name, None)

    def get_property_or(self, property_name, default=None):
        slot = _slot(self._identity, property_name)
        view, tx = self._handle._read_record(self._identity)
        value = _raw(view, slot, tx)
        return default if value is _ABSENT else value

    def get_keyed_property(self, property_name, property_instance_id):
        from gyldan_core import QueryKey

        if isinstance(property_instance_id, QueryKey):
            property_instance_id = property_instance_id.value
        slot = _slot(self._identity, property_name, property_instance_id)
        view, tx = self._handle._read_record(self._identity)
        concept = _identity(view, self._identity, tx)
        if concept is _ABSENT:
            raise NotThere("instance")
        value = _raw(view, slot, tx)
        if property_instance_id is not None:
            if value is _ABSENT:
                raise NotThere("property")
            return value
        definition = _definitions(view, concept, tx).get(property_name)
        if definition is None:
            raise NotAcceptable("undefined_property")
        if value is not _ABSENT:
            return value
        if definition.required:
            raise NotAcceptable("required_property")
        if definition.default is not None:
            return definition.default
        raise NotThere("property")

    def set_property(self, property_name, value):
        self.set_keyed_property(property_name, None, value)

    def set_keyed_property(self, property_name, property_instance_id, value):
        self._handle._assign(self._identity, property_name, property_instance_id, value)

    def move_map_entry_to_end(self, property_name, key, value):
        self._handle._assign(self._identity, property_name, key, value, move=True)

    def remove_property(self, property_name):
        self._handle._remove(self._identity, property_name)


class _Builder(ConceptBuilder):
    def __init__(self, handle, concept, name):
        self._handle = handle
        self._concept = concept
        self._name = name
        self._values = {}
        self._built = False

    def _check(self):
        self._handle._check()
        if self._built:
            raise NotAllowed("builder_consumed")

    def get_concept_name(self):
        self._check()
        return self._name

    def set_property(self, property_name, value):
        self.set_keyed_property(property_name, None, value)

    def set_keyed_property(self, property_name, property_instance_id, value):
        reject_migration_reentry()
        self._check()
        # Use the concept UUID temporarily to validate selector syntax without
        # consuming a real identity or consulting database state.
        slot = _slot(self._concept, property_name, property_instance_id)
        if not isinstance(value, V):
            raise NotAcceptable("invalid_value")
        self._values[slot] = value

    def build(self):
        from ._migration_live import stage_created

        self._check()
        tx = self._handle._writing()
        _text(self._name)
        _require_concept(tx.base, self._concept, tx)
        migration_metadata.guard_creation(self._concept)
        identity = self._handle._storage._session.owner.allocate()
        values = {
            _slot(identity, slot.property_name, slot.property_instance_id): value
            for slot, value in self._values.items()
        }
        if self._name:
            values[_slot(identity, "name")] = V(self._name, T.STRING)
        candidate = self._handle._stage(created={identity: self._concept}, edits=values)
        for slot, value in values.items():
            _validate_assignment(tx.base, slot, value, candidate)
        _validate_topology(tx.base, candidate)
        self._handle._tx = stage_created(
            self._handle, candidate, identity, self._concept
        )
        self._built = True
        return identity
