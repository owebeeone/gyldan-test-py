"""Readable scan evaluator and finite, owning schema descriptor graphs."""

import math
from functools import cmp_to_key
from types import MappingProxyType
from uuid import UUID

from gyldan_core import (
    ROOT_CONCEPT_ID,
    ConceptDescriptor,
    Condition,
    NotAcceptable,
    NotAllowed,
    NotThere,
    QueryCursor,
    QueryMetadata,
    QueryView,
)
from gyldan_core import (
    ConditionKind as CK,
)
from gyldan_core import (
    LookKind as LK,
)
from gyldan_core import (
    PropertyType as T,
)
from gyldan_core import (
    TestKind as TK,
)
from gyldan_core.query import _family, _query_order
from gyldan_core.values import _uuid

from ._migration_metadata import MIGRATION, heads
from .model import _Instance
from .schema import (
    _definitions,
    _entries,
    _entry_type,
    _get,
    _is_a,
    _parents,
    _require_concept,
    _slot,
)
from .state import _ABSENT, _identity, _instances, _raw, _version


def _nan(value):
    return type(value.value) is float and math.isnan(value.value)


def _equal(left, right):
    if _nan(left) or _nan(right) or _family(left) != _family(right):
        return False
    # Python's int/float comparisons compare exactly, without rounding the int.
    return left.value == right.value


def _matches(value, test):
    if test.kind is TK.EXISTS:
        return True
    if test.kind in (TK.EQUAL, TK.IN):
        return any(_equal(value, other) for other in test.values)
    if test.kind is TK.SUBSTRING:
        (needle,) = test.values
        return (
            value.property_type is needle.property_type and needle.value in value.value
        )
    if _nan(value) or value.property_type in (T.NULL, T.CONCEPT_INSTANCE):
        return False
    for bound, lower in ((test.lower, True), (test.upper, False)):
        if bound is None:
            continue
        other = bound.value
        if _nan(other) or _family(value) != _family(other):
            return False
        if lower and (
            value.value < other.value
            or (not bound.inclusive and value.value == other.value)
        ):
            return False
        if not lower and (
            value.value > other.value
            or (not bound.inclusive and value.value == other.value)
        ):
            return False
    return True


def _evaluate(condition, identity, view, tx):
    if condition.kind is CK.ALL:
        return all(_evaluate(c, identity, view, tx) for c in condition.children)
    if condition.kind is CK.ANY:
        return any(_evaluate(c, identity, view, tx) for c in condition.children)
    if condition.kind is CK.NOT:
        return not _evaluate(condition.children[0], identity, view, tx)
    look = condition.look
    if look.kind is LK.ANY_ENTRY:
        return any(
            _matches(v, condition.test)
            for _, v in _entries(view, identity, look.property_name, tx)
        )
    value = _raw(view, _slot(identity, look.property_name, look.key), tx)
    return value is not _ABSENT and _matches(value, condition.test)


_ORDER_FAMILY = {
    T.NUMBER: "numeric",
    T.BIGINT: "numeric",
    T.STRING: "string",
    T.BOOLEAN: "boolean",
    T.BYTES: "bytes",
}


def _condition_leaves(condition):
    if condition.kind is CK.LEAF:
        yield condition
    else:
        for part in condition.children:
            yield from _condition_leaves(part)


def _validate_condition_leaf(condition, definitions):
    definition = definitions.get(condition.look.property_name)
    if definition is None:
        raise NotAcceptable("wrong_value_kind")
    test = condition.test
    if test.kind is TK.SUBSTRING:
        shape = dict(definition.metadata).get("shape")
        shape = "scalar" if shape is None else shape.value
        if condition.look.kind is LK.SINGLE and shape == "scalar":
            kind = definition.property_type
        elif condition.look.kind is LK.ENTRY and shape in ("list", "map"):
            kind = _entry_type(definition)
        else:
            raise NotAcceptable("invalid_condition")
        if kind not in (T.UNKNOWN, test.values[0].property_type):
            raise NotAcceptable("wrong_value_kind")
        return
    bounds = (bound.value for bound in (test.lower, test.upper) if bound is not None)
    if test.kind is TK.RANGE and definition.property_type is T.CONCEPT_INSTANCE:
        raise NotAcceptable("unordered_condition_range")
    if definition.property_type is not T.UNKNOWN and any(
        value.property_type is not definition.property_type for value in (*test.values, *bounds)
    ):
        raise NotAcceptable("wrong_value_kind")


def _order_fields(view, tx, concepts, order):
    types = None
    for concept in concepts:
        definitions = _definitions(view, concept, tx)
        current = []
        for term in order:
            definition = definitions.get(term.property_name)
            if definition is None:
                raise NotAcceptable("invalid_query_order")
            shape = dict(definition.metadata).get("shape")
            if shape is not None and shape.value not in ("scalar", "list"):
                raise NotAcceptable("invalid_query_order")
            is_list = shape is not None and shape.value == "list"
            try:
                kind = _entry_type(definition) if is_list else definition.property_type
                family = _ORDER_FAMILY[kind]
            except (KeyError, ValueError) as error:
                raise NotAcceptable("invalid_query_order") from error
            current.append((family, is_list))
        if types is not None and types != current:
            raise NotAcceptable("invalid_query_order")
        types = current
    return tuple(zip(order, types, strict=True))


def _order_value(value, family):
    if value is _ABSENT or value.property_type is T.NULL or _nan(value):
        return None
    if _family(value) != family:
        raise NotAcceptable("invalid_query_order")
    return value.value


def _order_list(entries, family):
    values = []
    for key, entry in entries:
        if type(key) is not int or key < 0:
            raise NotAcceptable("invalid_query_order")
        value = _order_value(entry, family)
        if value is None:
            return None
        values.append((key, value))
    return tuple(value for _, value in sorted(values)) if values else None


def _order_key(identity, view, tx, fields):
    values = []
    for term, (family, is_list) in fields:
        if is_list:
            value = _order_list(_entries(view, identity, term.property_name, tx), family)
        else:
            value = _order_value(_get(view, identity, term.property_name, tx), family)
        values.append(value)
    return values, UUID(identity).bytes


def _order_comparator(fields):
    def compare(left, right):
        left_values, left_uuid = left
        right_values, right_uuid = right
        for (term, _), a, b in zip(fields, left_values, right_values, strict=True):
            if a is None or b is None:
                if (a is None) != (b is None):
                    return -1 if (a is None) == (term.missing == "first") else 1
            elif a != b:
                return -1 if (a < b) != term.descending else 1
        return (left_uuid > right_uuid) - (left_uuid < right_uuid)

    return cmp_to_key(compare)


def _descriptors(view, concepts):
    result = {}
    queue = list(concepts)
    while queue:
        identity = queue.pop(0)
        if identity in result or _identity(view, identity) is _ABSENT:
            continue
        definitions = tuple(_definitions(view, identity).values())
        parents = _parents(view, identity)
        name = _get(view, identity, "name")
        python_name = _get(view, identity, "python_name")
        result[identity] = ConceptDescriptor(
            identity,
            name.value,
            parents,
            definitions,
            _version(view),
            None if python_name is _ABSENT else python_name.value,
        )
        queue.extend(parents)
        for definition in definitions:
            target = dict(definition.metadata).get("target_concept")
            if target is not None and target.value is not None:
                queue.append(target.value)
    return MappingProxyType(result)


class _Cursor(QueryCursor):
    def __init__(self, handle, rows, metadata):
        self._handle = handle
        self._rows = rows
        self._metadata = metadata

    def __iter__(self):
        self._handle._check()
        return iter(self._rows)

    def metadata(self, instance):
        self._handle._check()
        if not isinstance(instance, _Instance) or instance._handle is not self._handle:
            raise NotAcceptable("foreign_query_result")
        try:
            return self._metadata[instance._identity]
        except KeyError as error:
            raise NotThere("query_result") from error


class _MigrationCursor(_Cursor):
    def __init__(self, handle, capture, candidates, condition, fields):
        super().__init__(handle, (), {})
        self._capture = capture
        self._candidates = candidates
        self._condition = condition
        self._fields = fields
        self._attempted = False
        self._prepared = False

    def __iter__(self):
        self._handle._check()
        from .reading import _describe

        if self._fields:
            if not self._prepared:
                if self._attempted:
                    raise NotAllowed("invalid_cursor")
                self._attempted = True
                matches = []
                for identity, actual in self._candidates:
                    view, tx = self._capture.reader(identity)
                    if _evaluate(self._condition, identity, view, tx):
                        matches.append((_order_key(identity, view, tx, self._fields),
                                        _Instance(self._handle, identity, actual),
                                        _describe(view, self._capture.tx, identity)))
                key = _order_comparator(self._fields)
                matches.sort(key=lambda row: key(row[0]))
                self._rows = tuple(row[1] for row in matches)
                self._metadata = {row[1]._identity: row[2] for row in matches}
                self._prepared = True
            yield from self._rows
            return
        for identity, actual in self._candidates:
            view, tx = self._capture.reader(identity)
            if _evaluate(self._condition, identity, view, tx):
                self._metadata[identity] = _describe(view, self._capture.tx, identity)
                yield _Instance(self._handle, identity, actual)


def _query(handle, concept, condition, order=()):
    _uuid(concept)
    if not isinstance(condition, Condition):
        raise NotAcceptable("invalid_condition")
    order = _query_order(order)
    capture = handle._read_capture() if order else None
    view, tx = (capture.view, capture.tx) if capture is not None else handle._read()
    _require_concept(view, concept, tx)
    leaves_to_validate = tuple(
        leaf
        for leaf in _condition_leaves(condition)
        if order or leaf.test.kind is TK.SUBSTRING
    )
    if leaves_to_validate:
        definitions = _definitions(view, concept, tx)
        for leaf in leaves_to_validate:
            _validate_condition_leaf(leaf, definitions)
    by_concept = {}
    for identity in _instances(view, tx):
        actual = _identity(view, identity, tx)
        by_concept.setdefault(actual, []).append(identity)
    concepts = [concept]
    concepts.extend(
        candidate
        for candidate in by_concept.get(ROOT_CONCEPT_ID, ())
        if candidate != concept
        and (order or candidate in by_concept)
        and _is_a(view, candidate, concept, tx)
    )
    fields = _order_fields(view, tx, concepts, order) if order else ()
    if _identity(view, MIGRATION, tx) is not _ABSENT:
        if capture is None:
            capture = handle._read_capture()
        candidates = tuple(
            (identity, actual)
            for actual in concepts
            for identity in by_concept.get(actual, ())
        )
        return _MigrationCursor(handle, capture, candidates, condition, fields)
    matches = tuple(
        (identity, actual)
        for actual in concepts
        for identity in by_concept.get(actual, ())
        if _evaluate(condition, identity, view, tx)
    )
    if fields:
        key = _order_comparator(fields)
        matches = sorted(matches, key=lambda row: key(_order_key(row[0], view, tx, fields)))
    schema = view
    graph = _descriptors(schema, tuple(dict.fromkeys(actual for _, actual in matches)))
    query_view = QueryView(
        _version(view),
        None if tx is None else tx.identity,
        0 if tx is None else tx.revision,
    )
    rows = tuple(_Instance(handle, identity, actual) for identity, actual in matches)
    metadata = MappingProxyType(
        {
            identity: QueryMetadata(
                identity,
                actual,
                query_view,
                _version(schema),
                graph,
                actual in graph,
                bool(heads(view, actual, tx)),
            )
            for identity, actual in matches
        }
    )
    return _Cursor(handle, rows, metadata)


def _evaluate_graph(handle, selection, params):
    from gyldan_core.graph import _evaluate, _View

    class GraphView(_View):
        def value(self, identity, prop):
            key = (identity, prop)
            self.reads.add(key)
            if key not in self._values:
                try:
                    instance = self.handle.get_instance(identity)
                except NotThere:
                    self._values[key] = None
                else:
                    self._values[key] = instance.get_property_or(prop, None)
            return self._values[key]

    prior = handle._graph_capture
    handle._graph_capture = handle._read_capture()
    try:
        view = GraphView(handle, params)
        result = _evaluate(view, selection)
        # A real schema transition must invalidate the relevant tracked lens
        # even when no application record was physically edited.
        capture = handle._graph_capture
        if _identity(capture.view, MIGRATION, capture.tx) is not _ABSENT:
            for identity in view.scans | set(view._concept_of.values()):
                view.whole.update(_descriptors(capture.view, (identity,)))
        dependencies = tuple(
            frozenset(items)
            for items in (view.reads, view.whole, view.inward, view.scans)
        )
        rows = {
            identity: (
                entry.concept,
                entry.detail.value,
                entry.values,
                tuple((item.handle_uuid, item.change_number) for item in entry.changes),
                entry.rules,
            )
            for identity, entry in result.records.items()
        }
        return result.version, rows, dependencies, None
    finally:
        handle._graph_capture = prior
