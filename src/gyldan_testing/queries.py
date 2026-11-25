"""Readable scan evaluator and finite, owning schema descriptor graphs."""

import math
from types import MappingProxyType

from gyldan_core import (
    ROOT_CONCEPT_ID,
    ConceptDescriptor,
    Condition,
    NotAcceptable,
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
from gyldan_core.query import _family
from gyldan_core.values import _uuid

from ._migration_metadata import MIGRATION, heads
from .model import _Instance
from .schema import (
    _definitions,
    _entries,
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
    def __init__(self, handle, capture, candidates, condition):
        super().__init__(handle, (), {})
        self._capture = capture
        self._candidates = candidates
        self._condition = condition

    def __iter__(self):
        self._handle._check()
        from .reading import _describe

        for identity, actual in self._candidates:
            view, tx = self._capture.reader(identity)
            if _evaluate(self._condition, identity, view, tx):
                self._metadata[identity] = _describe(view, self._capture.tx, identity)
                yield _Instance(self._handle, identity, actual)


def _query(handle, concept, condition):
    _uuid(concept)
    if not isinstance(condition, Condition):
        raise NotAcceptable("invalid_condition")
    view, tx = handle._read()
    _require_concept(view, concept, tx)
    by_concept = {}
    for identity in _instances(view, tx):
        actual = _identity(view, identity, tx)
        by_concept.setdefault(actual, []).append(identity)
    concepts = [concept]
    concepts.extend(
        candidate
        for candidate in by_concept.get(ROOT_CONCEPT_ID, ())
        if candidate != concept
        and candidate in by_concept
        and _is_a(view, candidate, concept, tx)
    )
    if _identity(view, MIGRATION, tx) is not _ABSENT:
        capture = handle._read_capture()
        candidates = tuple(
            (identity, actual)
            for actual in concepts
            for identity in by_concept.get(actual, ())
        )
        return _MigrationCursor(handle, capture, candidates, condition)
    matches = tuple(
        (identity, actual)
        for actual in concepts
        for identity in by_concept.get(actual, ())
        if _evaluate(condition, identity, view, tx)
    )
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
