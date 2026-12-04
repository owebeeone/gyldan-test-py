"""Ordinary model records used by the reference migration reader."""

import struct
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID, uuid5

from gyldan_core import (
    ROOT_CONCEPT_ID as C,
)
from gyldan_core import (
    ROOT_PROPERTY_CONCEPT_ID as P,
)
from gyldan_core import (
    ConceptDescriptor,
    LayerChange,
    NotAcceptable,
    NotAllowed,
    PropertyDescriptor,
    QueryKey,
    Version,
)
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core.builtins import NAME_VALIDATOR_JSON
from gyldan_core.migrations import (
    MigrationProposal,
    MigrationReadEvidence,
    MigrationSchemaSnapshot,
    PythonMigrationScript,
    ValidatorRetention,
    canonical_json,
    encode_graph,
    encode_key,
    encode_read,
    encode_version,
    parse_canonical_json,
)
from gyldan_core.values import _key, _text, _uuid

from .schema import _is_a, _parents, _slot, _validate_topology
from .state import _ABSENT, _identity, _instances, _project, _raw, _slots, _version

MIGRATION = "a9f61e0a-8b79-5df8-b068-10a06b9f4aac"
SCHEMA = "c786eb11-0858-5841-a29c-1b886245620e"
BINDING = "f0d502b8-cd5b-544f-bd3b-eca20a7b9c19"
APPLIED = "80512920-38b5-59ad-b7de-6a6c4a087a14"
HEAD = "cf749cb5-f5da-5fc5-9e5f-9b7ea76141cb"
_NAMESPACE = UUID("56f5715e-1c28-51b0-9d9a-bc13c4544663")
_TYPES = frozenset((MIGRATION, SCHEMA, BINDING, APPLIED))
_FORMAT = {
    MIGRATION: "gyldan.migration.v1",
    SCHEMA: "gyldan.migration_schema.v1",
    BINDING: "gyldan.migration_binding.v1",
    APPLIED: "gyldan.migration_applied.v1",
}


def text(value):
    return V(value, T.STRING)


def reference(identity):
    return V(identity, T.CONCEPT_INSTANCE)


def json_text(value):
    encoded = canonical_json(value)
    if len(encoded) > 4 * 1024 * 1024:
        raise NotAcceptable("value_too_large")
    return text(encoded.decode("utf-8"))


def _manifest():
    created, slots = {}, {}

    def field(owner, label, name, spec, optional=False):
        identity = (
            HEAD
            if name == "migration_head"
            else str(uuid5(_NAMESPACE, f"migration.v1/property/{label}.{name}"))
        )
        created[identity] = P
        slots[_slot(owner, "properties", name)] = reference(identity)
        shape, target = (None, None)
        if isinstance(spec, tuple):
            shape, target = spec
            spec = T.CONCEPT_INSTANCE
        for prop, value in (
            ("name", text(name)),
            ("property_type", text(spec.value)),
            ("required", V(not optional, T.BOOLEAN)),
        ):
            slots[_slot(identity, prop)] = value
        slots[_slot(identity, "shape")] = text(
            shape or ("reference" if spec is T.CONCEPT_INSTANCE else "scalar")
        )
        if target is not None:
            slots[_slot(identity, "target_concept")] = reference(target)
        if owner == MIGRATION and name == "name":
            slots[_slot(identity, "validator")] = text(NAME_VALIDATOR_JSON)

    for label, identity, fields, optional in (
        (
            "Migration",
            MIGRATION,
            {
                **dict.fromkeys(
                    (
                        "format",
                        "name",
                        "kind",
                        "python_source",
                        "python_class",
                        "source_digest",
                        "runtime_manifest",
                        "input_definitions",
                        "output_definitions",
                        "validator_policy",
                        "assessment_digest",
                    ),
                    T.STRING,
                ),
                "concept": (None, C),
                "source_schema": (None, SCHEMA),
                "target_schema": (None, SCHEMA),
                "depends_on": ("map", MIGRATION),
                "bindings": ("map", BINDING),
            },
            (
                "python_source",
                "python_class",
                "source_digest",
                "runtime_manifest",
                "depends_on",
                "bindings",
            ),
        ),
        (
            "MigrationSchema",
            SCHEMA,
            {
                **dict.fromkeys(("format", "view", "graph", "digest"), T.STRING),
                "concept": (None, C),
            },
            (),
        ),
        (
            "MigrationBinding",
            BINDING,
            {
                **dict.fromkeys(
                    (
                        "format",
                        "handle_uuid",
                        "source_version",
                        "role",
                        "topology_digest",
                        "scan_digest",
                    ),
                    T.STRING,
                ),
                "migration": (None, MIGRATION),
                "source_schema": (None, SCHEMA),
                "target_schema": (None, SCHEMA),
                "closed": T.BOOLEAN,
            },
            (),
        ),
        (
            "MigrationApplied",
            APPLIED,
            {
                **dict.fromkeys(
                    (
                        "format",
                        "owner_uuid",
                        "record_uuid",
                        "kind",
                        "path",
                        "source_version",
                        "runtime_digest",
                        "read_set",
                        "retained",
                        "writes_digest",
                    ),
                    T.STRING,
                ),
                "concept": (None, C),
                "target_schema": (None, SCHEMA),
                "source_schema": (None, SCHEMA),
            },
            ("source_schema", "source_version", "runtime_digest"),
        ),
    ):
        created[identity] = C
        slots[_slot(identity, "name")] = text(label)
        for name, spec in fields.items():
            field(identity, label, name, spec, name in optional)
    field(C, "concept", "migration_head", (None, MIGRATION), optional=True)
    return created, slots


_VOCABULARY, _VOCABULARY_SLOTS = _manifest()
RESERVED_IDS = frozenset(_VOCABULARY)


def install(handle):
    tx = handle._writing()
    existing = [_identity(tx.base, identity, tx) for identity in _VOCABULARY]
    if any(actual is not _ABSENT for actual in existing):
        if (
            existing != list(_VOCABULARY.values())
            or any(
                _raw(tx.base, slot, tx) != value
                for slot, value in _VOCABULARY_SLOTS.items()
            )
            or any(
                slot.record_id in RESERVED_IDS
                and slot not in _VOCABULARY_SLOTS
                and _raw(tx.base, slot, tx) is not _ABSENT
                for slot in _slots(tx.base, tx)
            )
        ):
            raise NotAcceptable("migration_vocabulary_conflict")
        return
    if _raw(tx.base, _slot(C, "properties", "migration_head"), tx) is not _ABSENT:
        # The keyed binding is part of the protected vocabulary.
        raise NotAcceptable("migration_vocabulary_conflict")
    staged = handle._stage(created=_VOCABULARY, edits=_VOCABULARY_SLOTS)
    try:
        _validate_topology(tx.base, staged)
    except NotAcceptable as error:
        raise NotAcceptable("migration_vocabulary_conflict") from error
    handle._tx = staged


def guard_slot(view, tx, slot):
    if (
        slot.record_id in RESERVED_IDS
        or _identity(view, slot.record_id, tx) in _TYPES
        or slot.property_name == "migration_head"
        and _identity(view, slot.record_id, tx) == C
        or slot == _slot(C, "properties", "migration_head")
    ):
        raise NotAllowed("immutable_migration_metadata")


def guard_creation(concept):
    if concept in _TYPES:
        raise NotAllowed("immutable_migration_metadata")


def _invalid():
    return NotAcceptable("invalid_migration")


def _field(view, identity, name, kind, tx=None, *, optional=False, key=None):
    value = _raw(view, _slot(identity, name, key), tx)
    if optional and value is _ABSENT:
        return None
    if value is _ABSENT or value.property_type is not kind or value.value is None:
        raise _invalid()
    return value.value


def _require_record(view, identity, type_id, tx=None):
    if (
        _identity(view, identity, tx) != type_id
        or _field(view, identity, "format", T.STRING, tx) != _FORMAT[type_id]
    ):
        raise _invalid()


def _decimal(text_value):
    if type(text_value) is not str or not text_value:
        raise _invalid()
    digits = text_value.removeprefix("-")
    if (
        not digits
        or not digits.isascii()
        or not digits.isdecimal()
        or (digits[0] == "0" and text_value != "0")
    ):
        raise _invalid()
    # Avoid the interpreter's bounded decimal conversion for model bigints.
    value = 0
    for start in range(0, len(digits), 18):
        part = digits[start : start + 18]
        value = value * 10 ** len(part) + int(part)
    return -value if text_value.startswith("-") else value


def _digest(value):
    if type(value) is not str or len(value) != 64 or value != value.lower():
        raise _invalid()
    try:
        digest = bytes.fromhex(value)
    except ValueError as error:
        raise _invalid() from error
    if len(digest) != 32:
        raise _invalid()
    return digest


def _version_value(value):
    return Version(
        tuple(LayerChange(_uuid(owner), _decimal(number)) for owner, number in value)
    )


def _value(raw):
    if raw is None:
        return None
    tag, *payload = raw
    if tag == "null" and not payload:
        return V(None, T.NULL)
    (data,) = payload
    if tag == "bigint":
        return V(_decimal(data), T.BIGINT)
    if tag == "integer":
        return V(_decimal(data), T.NUMBER)
    if tag == "real":
        return V(struct.unpack(">d", bytes.fromhex(data))[0], T.NUMBER)
    if tag == "bytes":
        value = bytes.fromhex(data)
        if data != value.hex():
            raise _invalid()
        return V(value, T.BYTES)
    return V(
        data,
        {"text": T.STRING, "boolean": T.BOOLEAN, "reference": T.CONCEPT_INSTANCE}[tag],
    )


def _definition(item):
    return PropertyDescriptor(
        _uuid(item["definition"]),
        item["name"],
        T(item["type"]),
        item["required"],
        _value(item["default_value"]),
        tuple(
            (
                name,
                V(
                    item[name],
                    T.CONCEPT_INSTANCE if name == "target_concept" else T.STRING,
                ),
            )
            for name in (
                "python_name",
                "shape",
                "element_type",
                "value_type",
                "target_concept",
                "validator",
            )
            if item[name] is not None
        ),
    )


def snapshot(view, identity, subject):
    _require_record(view, identity, SCHEMA)
    if _field(view, identity, "concept", T.CONCEPT_INSTANCE) != subject:
        raise _invalid()
    version_text = _field(view, identity, "view", T.STRING)
    graph_text = _field(view, identity, "graph", T.STRING)
    digest = _digest(_field(view, identity, "digest", T.STRING))
    try:
        version = _version_value(parse_canonical_json(version_text))
        graph = tuple(
            ConceptDescriptor(
                _uuid(item["concept_id"]),
                item["name"],
                tuple(_uuid(p) for p in item["extends"]),
                tuple(_definition(p) for p in item["properties"]),
                version,
                item["python_name"],
            )
            for item in parse_canonical_json(graph_text)
        )
        canonical = canonical_json(encode_graph(graph))
        if (
            canonical != graph_text.encode()
            or sha256(canonical).digest() != digest
            or canonical_json(encode_version(version)) != version_text.encode()
        ):
            raise _invalid()
    except (TypeError, ValueError, LookupError, struct.error) as error:
        raise _invalid() from error
    return MigrationSchemaSnapshot(identity, subject, version, graph, digest)


def _ids(view, identity, name, tx=None):
    raw = parse_canonical_json(_field(view, identity, name, T.STRING, tx))
    if not isinstance(raw, list):
        raise _invalid()
    ids = tuple(_uuid(item) for item in raw)
    unique = set(ids)
    if len(ids) != len(unique) or (name != "path" and ids != tuple(sorted(unique))):
        raise _invalid()
    return ids


def view_at(owner, version):
    try:
        publications = {
            coord.handle_uuid: owner.units[coord.handle_uuid].envelope.history[
                coord.change_number
            ]
            for coord in version.layers
        }
        first = owner.units[version.layers[0].handle_uuid]
        result = _project(first, publications)
    except (LookupError, NotAcceptable) as error:
        raise NotAcceptable("migration_dependency_missing") from error
    if _version(result) != version:
        raise NotAcceptable("migration_dependency_missing")
    return result


def heads(view, actual, tx=None):
    if _identity(view, MIGRATION, tx) != C or actual in (C, P, *_TYPES):
        return ()
    result, pending, seen = [], [actual], set()
    while pending:
        concept = pending.pop()
        if concept in seen:
            continue
        seen.add(concept)
        head = _field(
            view, concept, "migration_head", T.CONCEPT_INSTANCE, tx, optional=True
        )
        if head is not None:
            result.append(head)
        pending.extend(_parents(view, concept, tx))
    return tuple(dict.fromkeys(result))


@dataclass(frozen=True)
class Transition:
    identity: str
    proposal: MigrationProposal
    source: MigrationSchemaSnapshot
    target: MigrationSchemaSnapshot
    publisher: str

    @property
    def subject(self):
        return self.proposal.subject_concept


def transition(view, identity):
    from .migrations import _manifest_digest

    _require_record(view, identity, MIGRATION)
    subject = _field(view, identity, "concept", T.CONCEPT_INSTANCE)
    source = snapshot(
        view, _field(view, identity, "source_schema", T.CONCEPT_INSTANCE), subject
    )
    target = snapshot(
        view, _field(view, identity, "target_schema", T.CONCEPT_INSTANCE), subject
    )
    kind = _field(view, identity, "kind", T.STRING)
    script = None
    if kind == "python":
        script = PythonMigrationScript(
            _field(view, identity, "python_source", T.STRING),
            _field(view, identity, "python_class", T.STRING),
            _field(view, identity, "runtime_manifest", T.STRING),
            _digest(_field(view, identity, "source_digest", T.STRING)),
        )
        if sha256(script.source.encode()).digest() != script.source_digest:
            raise _invalid()
        _manifest_digest(script.runtime_manifest)
    elif kind != "identity":
        raise _invalid()
    dependencies = tuple(
        _uuid(slot.property_instance_id)
        for slot in _effective_keys(view, identity, "depends_on")
    )
    for dependency in dependencies:
        if (
            _field(view, identity, "depends_on", T.CONCEPT_INSTANCE, key=dependency)
            != dependency
        ):
            raise _invalid()
    policy = ValidatorRetention(_field(view, identity, "validator_policy", T.STRING))
    publisher = target.anchor.layers[0].handle_uuid
    return Transition(
        identity,
        MigrationProposal(
            subject,
            _field(view, identity, "name", T.STRING),
            target.graph,
            script,
            tuple(sorted(dependencies)),
            _ids(view, identity, "input_definitions"),
            _ids(view, identity, "output_definitions"),
            policy,
        ),
        source,
        target,
        publisher,
    )


def _effective_keys(view, identity, name):
    return (
        slot
        for slot in _slots(view)
        if slot.record_id == identity
        and slot.property_name == name
        and slot.property_instance_id is not None
        and _raw(view, slot) is not _ABSENT
    )


def visible_transitions(view, actual, planned=None):
    enabled = heads(view, actual)
    if not enabled:
        return (), {}
    catalog = {}
    for identity in _instances(view):
        if _identity(view, identity) == MIGRATION:
            subject = _field(view, identity, "concept", T.CONCEPT_INSTANCE)
            if _is_a(view, actual, subject):
                catalog[identity] = transition(view, identity)
    if planned is not None:
        catalog[planned.identity] = planned
    if not set(enabled).issubset(catalog):
        raise NotAcceptable("migration_dependency_missing")
    return enabled, catalog


def binding(view, edge, owner_id):
    identity = _field(
        view, edge.identity, "bindings", T.CONCEPT_INSTANCE, optional=True, key=owner_id
    )
    if identity is None:
        return None
    _require_record(view, identity, BINDING)
    if (
        _field(view, identity, "handle_uuid", T.STRING) != owner_id
        or _field(view, identity, "migration", T.CONCEPT_INSTANCE) != edge.identity
    ):
        raise _invalid()
    source = snapshot(
        view, _field(view, identity, "source_schema", T.CONCEPT_INSTANCE), edge.subject
    )
    target = snapshot(
        view, _field(view, identity, "target_schema", T.CONCEPT_INSTANCE), edge.subject
    )
    expected = _version_value(
        parse_canonical_json(_field(view, identity, "source_version", T.STRING))
    )
    if expected != source.anchor:
        raise _invalid()
    return source, target


def receipt_store_key(identity, target_schema):
    return "migration_applied", _key(f"{identity}/{target_schema}")


def _read_key(encoded):
    if encoded == ["none"]:
        return QueryKey(None)
    kind, value = encoded
    if kind == "integer":
        value = _decimal(value)
    elif kind == "float":
        value = struct.unpack(">d", bytes.fromhex(value))[0]
    key = QueryKey(value)
    if encode_key(key) != encoded:
        raise _invalid()
    return key


def source_evidence(reads, path, owner, primary):
    for item in reads:
        try:
            if item["side"] == "target" or item["record"] == primary:
                continue
            row = MigrationReadEvidence(
                _uuid(item["handle"]),
                _version_value(item["version"]),
                _uuid(item["record"]),
                None if item["definition"] is None else _uuid(item["definition"]),
                _text(item["property"]),
                _read_key(item["key"]),
                item["kind"],
                _uuid(item["step"]),
                item["side"],
                _digest(item["digest"]),
            )
            if (
                row.handle != owner
                or row.step not in path
                or row.side != "source"
                or row.kind not in ("existence", "schema", "slot", "keys", "ordered_keys")
                or encode_read(row) != item
            ):
                raise _invalid()
        except (
            LookupError,
            TypeError,
            ValueError,
            struct.error,
            NotAcceptable,
        ) as error:
            raise _invalid() from error
        yield row


def receipt(view, identity, target_schema, tx=None):
    unit, publication = view[0]
    key = receipt_store_key(identity, target_schema)
    pointer = tx.stores.get(key) if tx is not None else None
    if pointer is None and key in publication.stores:
        pointer = publication.stores[key][-1][1]
    if pointer is None:
        return None
    if pointer.property_type is not T.CONCEPT_INSTANCE or pointer.value is None:
        raise _invalid()
    _require_record(view, pointer.value, APPLIED, tx)
    if (
        _field(view, pointer.value, "owner_uuid", T.STRING, tx) != unit.identity
        or _field(view, pointer.value, "record_uuid", T.STRING, tx) != identity
        or _field(view, pointer.value, "target_schema", T.CONCEPT_INSTANCE, tx)
        != target_schema
        or _field(view, pointer.value, "concept", T.CONCEPT_INSTANCE, tx)
        != _identity(view, identity, tx)
    ):
        raise _invalid()
    kind = _field(view, pointer.value, "kind", T.STRING, tx)
    path = _ids(view, pointer.value, "path", tx)
    if kind not in ("created", "converted") or bool(path) != (kind == "converted"):
        raise _invalid()
    _digest(_field(view, pointer.value, "writes_digest", T.STRING, tx))
    reads, retained = (
        parse_canonical_json(_field(view, pointer.value, field, T.STRING, tx))
        for field in ("read_set", "retained")
    )
    if not isinstance(reads, list) or not isinstance(retained, list):
        raise _invalid()
    if kind == "converted":
        source = _field(view, pointer.value, "source_schema", T.CONCEPT_INSTANCE, tx)
        _require_record(view, source, SCHEMA, tx)
        version = _version_value(
            parse_canonical_json(
                _field(view, pointer.value, "source_version", T.STRING, tx)
            )
        )
        if version.layers[0].handle_uuid != unit.identity:
            raise _invalid()
    return pointer.value, kind, path, reads
