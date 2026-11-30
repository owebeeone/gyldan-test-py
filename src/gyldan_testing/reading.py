"""Combined view/value/default/schema reads for object facades."""

from types import MappingProxyType

from gyldan_core import (
    NotAcceptable,
    NotThere,
    PropertyReading,
    PropertyType,
    QueryKey,
    QueryMetadata,
    QueryView,
)

from ._migration_metadata import heads
from .map_order import ordered_entries
from .queries import _descriptors
from .schema import _definitions, _entries, _is_a, _slot
from .state import _ABSENT, _identity, _migration_authority, _raw, _version


def _token(view, tx):
    return QueryView(
        _version(view),
        None if tx is None else tx.identity,
        0 if tx is None else tx.revision,
    )


def _schema_view(view, tx, actual):
    authority = _migration_authority(view, tx)
    if (
        authority is not view
        and _identity(view, actual) is not _ABSENT
        and _is_a(view, actual, tx.migration.prepared.proposal.subject_concept)
    ):
        return authority
    return view


def _describe(view, tx, identity, graph=None):
    actual = _identity(view, identity, tx)
    if actual is _ABSENT:
        raise NotThere("instance")
    schema_view = _schema_view(view, tx, actual)
    if graph is None:
        graph = _descriptors(schema_view, (actual,))
    return QueryMetadata(
        identity,
        actual,
        _token(view, tx),
        _version(schema_view),
        graph,
        actual in graph,
        bool(heads(view, actual, tx)),
    )


def _reading(handle, identity, name, key, *, cached, entries, entry_order, committed):
    selector = _slot(identity, name, key)
    if (
        type(entries) is not bool
        or type(committed) is not bool
        or entry_order not in ("canonical", "insertion")
        or (entry_order == "insertion" and (not entries or selector.property_instance_id is not None))
    ):
        raise NotAcceptable("invalid_read_options")
    view, tx = handle._read()
    if committed and (tx is not None or handle._fixed is None):
        # A committed-only read may evaluate virtually under the committed
        # schema without enlisting a live attempt.
        return _reading(
            type(handle)(
                handle._storage,
                handle._unit,
                view,
                migration_runner=handle._migration_runner,
            ),
            identity,
            name,
            key,
            cached=cached,
            entries=entries,
            entry_order=entry_order,
            committed=False,
        )
    view, tx = handle._read_record(identity)
    token = _token(view, tx)
    scope = handle._storage._session.owner.identity
    if isinstance(cached, PropertyReading) and (
        cached.database_identity is scope
        and cached.instance_id == identity
        and cached.property_name == name
        and cached.key == QueryKey(key)
        and cached.view == token
        and (cached.entries is not None) == entries
        and cached.entry_order == entry_order
    ):
        return cached
    actual = _identity(view, identity, tx)
    if actual is _ABSENT:
        raise NotThere("instance")
    definition = _definitions(view, actual, tx).get(name)
    if definition is None:
        raise NotAcceptable("undefined_property")
    value = _raw(view, selector, tx)
    value = None if value is _ABSENT else value
    pairs = None
    if entry_order == "insertion":
        pairs = ordered_entries(view, (identity, name), tx)
    elif entries:
        pairs = tuple(
            sorted(
                ((QueryKey(k), v) for k, v in _entries(view, identity, name, tx)),
                key=lambda pair: pair[0],
            )
        )
    scalar = value if value is not None else definition.default
    references = {}
    roots = [actual]
    for k, v in pairs or ():
        if v.property_type is PropertyType.CONCEPT_INSTANCE and v.value is not None:
            target = _identity(view, v.value, tx)
            if target is _ABSENT:
                raise NotThere("reference")
            roots.append(target)
            references[k] = v.value
    reference = None
    if (
        scalar is not None
        and scalar.property_type is PropertyType.CONCEPT_INSTANCE
        and scalar.value is not None
    ):
        target = _identity(view, scalar.value, tx)
        if target is _ABSENT:
            raise NotThere("reference")
        roots.append(target)
        reference = scalar.value
    schema_view = _schema_view(view, tx, actual)
    graph = _descriptors(schema_view, roots)
    metadata = _describe(view, tx, identity, graph)

    def describe_reference(record):
        ref_schema = _schema_view(view, tx, _identity(view, record, tx))
        return _describe(view, tx, record, graph if ref_schema is schema_view else None)

    return PropertyReading(
        scope,
        identity,
        name,
        QueryKey(key),
        value,
        definition,
        token,
        metadata,
        None if reference is None else describe_reference(reference),
        pairs,
        MappingProxyType({k: describe_reference(v) for k, v in references.items()}),
        entry_order,
    )
