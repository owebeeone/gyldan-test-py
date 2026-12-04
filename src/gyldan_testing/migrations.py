"""Pinned, detached schema migration trials for the reference provider."""

import json
from dataclasses import dataclass, field, replace
from hashlib import sha256

from gyldan_core import (
    HandleEnum,
    MigrationFailed,
    NotAcceptable,
    NotAllowed,
    NotThere,
    QueryKey,
    QueryView,
)
from gyldan_core import (
    PropertyType as T,
)
from gyldan_core import (
    PropertyValue as V,
)
from gyldan_core.builtins import NAME_VALIDATOR_JSON
from gyldan_core.migrations import (
    MigrationAssessment,
    MigrationInvocation,
    MigrationMode,
    MigrationProposal,
    MigrationReadEvidence,
    MigrationReportRow,
    MigrationSchemaSnapshot,
    PreparedMigration,
    PythonMigrationScript,
    ValidatorRetention,
    assessment_digest,
    canonical_digest,
    canonical_json,
    encode_definition,
    encode_graph,
    encode_key,
    encode_topology,
    encode_value,
    migration_callback,
    proposal_digest,
    read_digest,
    read_set_digest,
    scan_digest,
)
from gyldan_core.migrations import (
    MigrationOutcome as Outcome,
)
from gyldan_core.values import _text, _uuid

from . import map_order
from ._migration_schema import (
    _affected_concepts,
    _apply_detached,
    _entry_type,
    _fallback_conflicts,
    _field,
    _graph,
    _normalize_graph,
    _project_publisher,
    _same_binding,
    _target_version,
    _unrelated_bindings,
    _validate_changed_definitions,
)
from .queries import _descriptors
from .schema import _definitions, _entries, _is_a, _slot, _validate_rule
from .state import (
    _ABSENT,
    _DELETED,
    _capture,
    _captured_closed,
    _identity,
    _instances,
    _raw,
    _replace_live,
    _slot_winner,
    _subviews,
    _Transaction,
    _version,
)

_MIGRATION_CONCEPT = "a9f61e0a-8b79-5df8-b068-10a06b9f4aac"
_UNKEYED = QueryKey(None)


@dataclass(frozen=True)
class _Binding:
    source: tuple
    target: tuple
    source_schema: MigrationSchemaSnapshot
    target_schema: MigrationSchemaSnapshot
    conflicts: tuple = ()
    unreadable: str | None = None
    retained_cow: bool = False

    @property
    def unit(self):
        return self.source[0][0]


@dataclass(frozen=True, eq=False)
class _Prepared(PreparedMigration):
    _issuer: object = field(repr=False)
    _runtime_database: object = field(repr=False)
    _database_uuid: str = field(repr=False)
    _migration: str = field(repr=False)
    _runner: object = field(repr=False)
    _bindings: tuple = field(repr=False)
    _topology: tuple = field(repr=False)


@dataclass(frozen=True, eq=False)
class _Assessment(MigrationAssessment):
    _prepared: _Prepared = field(repr=False)
    _digest: bytes = field(repr=False)
    _reads: tuple = field(repr=False)
    _scans: tuple = field(repr=False)


def _normal_proposal(proposal, version):
    if not isinstance(proposal, MigrationProposal):
        raise NotAcceptable("invalid_migration")
    _uuid(proposal.subject_concept)
    _validate_rule(
        V(NAME_VALIDATOR_JSON, T.STRING), T.STRING, V(proposal.name, T.STRING)
    )
    if not isinstance(proposal.validator_policy, ValidatorRetention):
        raise NotAcceptable("invalid_migration")
    script = proposal.script
    if script is not None:
        if not isinstance(script, PythonMigrationScript):
            raise NotAcceptable("invalid_migration")
        source = _text(script.source, nonempty=True).encode("utf-8")
        if len(source) > 1024 * 1024:
            raise NotAcceptable("value_too_large")
        if not _text(script.class_name, nonempty=True).isidentifier():
            raise NotAcceptable("invalid_migration")
        if sha256(source).digest() != script.source_digest:
            raise NotAcceptable("invalid_migration")
        _manifest_digest(script.runtime_manifest)

    def ordered_ids(values):
        result = tuple(sorted(_uuid(identity) for identity in values))
        if len(result) != len(set(result)):
            raise NotAcceptable("invalid_migration")
        return result

    return replace(
        proposal,
        target_graph=_normalize_graph(proposal.target_graph, version),
        depends_on=ordered_ids(proposal.depends_on),
        input_definitions=ordered_ids(proposal.input_definitions),
        output_definitions=ordered_ids(proposal.output_definitions),
    )


def _manifest_digest(text):
    try:
        text = _text(text, nonempty=True)
    except NotAcceptable as error:
        raise NotAcceptable("invalid_migration") from error
    encoded = text.encode("utf-8")
    if len(encoded) > 4 * 1024 * 1024:
        raise NotAcceptable("value_too_large")
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError("manifest is not a JSON object")
        if (
            set(data)
            != {
                "runner",
                "implementation",
                "python_version",
                "cache_tag",
                "environment_digest",
                "modules",
            }
            or data["runner"] != "gyldan.python_migration.v1"
        ):
            raise ValueError("invalid manifest fields")
        if any(
            not isinstance(data[key], str) or not data[key]
            for key in (
                "implementation",
                "python_version",
                "cache_tag",
            )
        ):
            raise ValueError("invalid runtime identity")
        if not _is_sha256(data["environment_digest"]):
            raise ValueError("invalid environment digest")
        modules = data["modules"]
        if not isinstance(modules, list):
            raise TypeError("invalid manifest modules")
        if len(modules) > 256:
            raise NotAcceptable("value_too_large")
        previous = None
        for module in modules:
            if (
                not isinstance(module, list)
                or len(module) != 2
                or not isinstance(module[0], str)
                or not module[0]
                or not _is_sha256(module[1])
            ):
                raise ValueError("invalid module identity")
            name = module[0].encode("utf-8")
            if previous is not None and name <= previous:
                raise ValueError("unordered or repeated module")
            previous = name
        if canonical_json(data) != encoded:
            raise ValueError("manifest is not canonical JSON")
    except NotAcceptable:
        raise
    except (TypeError, ValueError, RecursionError) as error:
        raise NotAcceptable("invalid_migration") from error
    return sha256(encoded).digest()


def _is_sha256(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _runtime_identity(runner, expected_manifest):
    manifest = runner.runtime_manifest()
    try:
        digest = _manifest_digest(manifest)
    except NotAcceptable as error:
        raise NotAllowed("migration_runtime_mismatch") from error
    if manifest != expected_manifest:
        expected, supplied = json.loads(expected_manifest), json.loads(manifest)
        names = ("runner", "implementation", "python_version", "cache_tag")
        same_runtime = all(expected[name] == supplied[name] for name in names)
        raise NotAllowed(
            "migration_dependency_changed"
            if same_runtime
            else "migration_runtime_mismatch"
        )
    return digest


def _capture_views(handle, *, include_retained=True):
    resolved = {}
    if handle._fixed is not None:
        base = handle._fixed
    elif handle._storage._session.stale and handle._tx is not None:
        base = handle._tx.base
    else:
        base = _capture(handle._unit, resolved)
    scans = {handle._unit.identity: (base, False)}
    if (
        handle._fixed is None
        and not handle._storage._session.stale
        and not handle._unit.closed
    ):
        units = handle._storage._session.owner.units.values()
        followers = {}
        for unit in units:
            for link in unit.links:
                followers.setdefault(link.birth.unit, []).append((unit, link.mode))
        pending = [(handle._unit, True)]
        reachability = {}
        while pending:
            unit, live = pending.pop()
            if unit in reachability and (reachability[unit] or not live):
                continue
            reachability[unit] = live
            for receiver, mode in followers.get(unit, ()):
                propagates = live and mode is HandleEnum.OVERLAY
                if propagates or include_retained:
                    pending.append((receiver, propagates))
        for receiver, live in reachability.items():
            if receiver is not handle._unit:
                scans[receiver.identity] = (_capture(receiver, resolved), not live)
    return base, scans


def _capture_topology(handle, *, include_retained=True):
    """Capture topology and immutable committed publications under the owner lock."""
    base, scans = _capture_views(handle, include_retained=include_retained)
    topology = {}
    captured_closed = _captured_closed(base)

    def remember(view, closed):
        identity = view.unit.identity
        topology.setdefault(identity, (identity, closed, _version(view)))

    for view in _subviews((base,), live_only=True):
        remember(view, view.unit.identity in captured_closed)
    for view, retained in scans.values():
        if view is not base:
            remember(view, view.unit.closed)
        if not retained:
            for ancestor in _subviews((view,), live_only=True):
                remember(ancestor, ancestor.unit.closed)
    return base, scans, tuple(topology[key] for key in sorted(topology))


def _pin(handle):
    owner = handle._storage._session.owner
    with owner.lock:
        if handle.in_transaction():
            raise NotAllowed("transaction_open")
        base, scans, topology = _capture_topology(handle)
        # Preparation obtains private candidate IDs without reserving or
        # consuming a model identity or creating a transaction attempt.
        count = 1 + sum(1 if retained_cow else 2 for _, retained_cow in scans.values())
        private_ids = tuple(_uuid(owner.ids()) for _ in range(count))
        if len(set(private_ids)) != len(private_ids) or any(
            value in owner.used or value in owner.reserved for value in private_ids
        ):
            raise NotAcceptable("duplicate_id")
        return base, scans, topology, private_ids


def _snapshot(identity, subject, view, graph):
    encoded = canonical_json(encode_graph(graph))
    if len(encoded) > 4 * 1024 * 1024:
        raise NotAcceptable("value_too_large")
    return MigrationSchemaSnapshot(
        identity, subject, _version(view), graph, sha256(encoded).digest()
    )


def _publication_head_conflicts(view, subject, migration, *, planned=None):
    from ._migration_live import _path

    if _identity(view, _MIGRATION_CONCEPT) is _ABSENT:
        return ()
    conflicts = []
    head = _raw(view, _slot(subject, "migration_head"))
    for actual in _affected_concepts(view, subject):
        if head != V(migration, T.CONCEPT_INSTANCE):
            conflicts.append((actual, None))
            continue
        try:
            path = _path(view, actual, planned=planned)
        except NotAcceptable as error:
            if error.reason != "migration_conflict":
                raise
            path = ()
        if not path or path[-1].edge.identity != migration:
            conflicts.append((actual, None))
    return tuple(conflicts)


def _prepared_head_conflicts(binding, publisher, proposal, migration):
    from ._migration_live import _Step
    from ._migration_metadata import Transition

    source = binding.source_schema
    target = replace(
        binding.target_schema,
        anchor=_target_version(binding.target_schema.anchor, publisher.identity),
    )
    subject = proposal.subject_concept
    head = {_slot(subject, "migration_head"): V(migration, T.CONCEPT_INSTANCE)}
    projected = _apply_detached(binding.target, publisher, {}, head)
    edge = Transition(migration, proposal, source, target, publisher.identity)
    return _publication_head_conflicts(
        projected, subject, migration, planned=_Step(edge, source, target)
    )


def _prepare(handle, proposal):
    handle._check()
    owner = handle._storage._session.owner
    base, views, topology, private_ids = _pin(handle)
    proposal = _normal_proposal(proposal, _version(base))
    subject = proposal.subject_concept
    if any(
        _identity(base, ident) != _MIGRATION_CONCEPT for ident in proposal.depends_on
    ):
        raise NotAcceptable("migration_dependency_missing")
    projected_publisher, publisher_graph = _project_publisher(base, proposal)
    source_graph = _graph(base)
    _validate_changed_definitions(source_graph, publisher_graph)
    publication = projected_publisher[0][1]
    for declarations, graph in (
        (proposal.input_definitions, source_graph),
        (proposal.output_definitions, publisher_graph),
    ):
        if set(declarations) - {
            prop.identity for concept in graph for prop in concept.properties
        }:
            raise NotAcceptable("invalid_migration")
    migration, *snapshot_ids = private_ids
    ids = iter(snapshot_ids)
    bindings = []
    for identity, (source, retained_cow) in sorted(views.items()):
        if retained_cow:
            snapshot = _snapshot(next(ids), subject, source, _graph(source))
            bindings.append(
                _Binding(source, source, snapshot, snapshot, retained_cow=True)
            )
            continue
        target = _replace_live(
            source, handle._unit, lambda node: replace(node, publication=publication)
        )
        conflicts, unreadable = (), None
        if identity == handle._unit.identity:
            source_graph_for_view, target_graph_for_view = source_graph, publisher_graph
            conflicts = tuple(_fallback_conflicts(source, target, subject))
        else:
            source_graph_for_view = target_graph_for_view = ()
            try:
                source_graph_for_view = _graph(source)
                conflicts = tuple(_fallback_conflicts(source, target, subject))
                if not conflicts:
                    target_graph_for_view = _graph(target)
                    conflicts = tuple(
                        _unrelated_bindings(
                            source_graph_for_view,
                            target_graph_for_view,
                            subject,
                            source,
                        )
                    )
                    _validate_changed_definitions(
                        source_graph_for_view, target_graph_for_view
                    )
            except (NotAcceptable, NotThere) as error:
                unreadable = error.reason
        binding = _Binding(
            source,
            target,
            _snapshot(next(ids), subject, source, source_graph_for_view),
            _snapshot(next(ids), subject, target, target_graph_for_view),
            conflicts,
            unreadable,
        )
        if not conflicts and unreadable is None:
            try:
                binding = replace(
                    binding,
                    conflicts=_prepared_head_conflicts(
                        binding, handle._unit, proposal, migration
                    ),
                )
            except (NotAcceptable, NotThere) as error:
                binding = replace(binding, unreadable=error.reason)
        bindings.append(binding)
    prepared = _Prepared(
        proposal,
        proposal_digest(proposal),
        canonical_digest(encode_topology(topology)),
        tuple((identity, version) for identity, _, version in topology),
        handle._migration_issuer,
        owner.identity,
        owner.database_uuid,
        migration,
        handle._migration_runner,
        tuple(bindings),
        topology,
    )
    handle._migration_prepared[id(prepared)] = prepared
    return prepared


def _origin_slot(view, slot):
    winner = _slot_winner(view, slot)
    if winner is None:
        return None, None
    node, (_, value) = winner
    return None if value is _DELETED else value, ["layer", node.unit.identity]


def _visible_record(view, identity, tx=None):
    if tx is not None and identity in tx.created:
        return tx.created[identity], ["layer", view[0][0].identity]
    for unit, publication in view:
        if identity in publication.created:
            return publication.created[identity], ["layer", unit.identity]
    return None, None


def _slot_shape(definition, key):
    shape = _field(definition, "shape")
    if shape in ("list", "map"):
        if (
            key.kind == "none"
            or shape == "list"
            and (key.kind != "integer" or key.value < 0)
        ):
            raise NotAcceptable("wrong_key_kind")
        try:
            return _entry_type(definition)
        except ValueError as error:
            raise NotAcceptable("invalid_definition") from error
    elif shape in ("scalar", "reference") and key.kind != "none":
        raise NotAcceptable("wrong_key_kind")
    return definition.property_type


@dataclass(frozen=True)
class _Issue:
    outcome: Outcome
    reason: str
    blocks: bool
    definition: str | None = None
    property: str = ""
    key: QueryKey | None = None
    step: str | None = None


class _AssignmentError(NotAcceptable):
    def __init__(self, reason, property_name, key, definition):
        super().__init__(reason)
        self.property_name = property_name
        self.definition = definition
        self.key = key

    def row(self):
        return _Issue(
            Outcome.CONVERSION_FAILED,
            self.reason,
            True,
            self.definition,
            self.property_name,
            self.key,
        )


@dataclass
class _Result:
    values: dict
    owned: dict
    issues: tuple = ()
    borrowed_view: tuple | None = None
    borrowed_origins: object = None
    positions: dict = field(default_factory=dict)
    replacements: set = field(default_factory=set)


@dataclass(frozen=True)
class _MapIntent:
    step: str
    directive: str
    ordinal: int
    sequence: int
    recipe: bytes | None = None
    member: int = 0


class _Record:
    """Read-only record with a single lifetime and evidence sink."""

    def __init__(self, scan, lifetime, side, identity, actual, result=None):
        self._scan = scan
        self._lifetime = lifetime
        self._side = side
        self._id = identity
        self._actual = actual
        self._result = result
        binding = scan.binding
        if side == "source":
            self._view, self._schema = binding.source, binding.source_schema
        else:
            self._view, self._schema = binding.target, binding.target_schema
        self._properties = scan.properties(self._schema, self._view, actual)
        self._source_properties = scan.properties(
            binding.source_schema, binding.source, actual
        )
        if all(concept.identity != actual for concept in self._schema.graph):
            graph = _normalize_graph(
                _descriptors(self._view, (actual,)).values(), _version(self._view)
            )
            self._schema = replace(
                self._schema, graph=graph, digest=canonical_digest(encode_graph(graph))
            )

    def _check(self):
        if not self._lifetime.active:
            raise NotAllowed("migration_context_ended")

    def _evidence(
        self, kind, payload, name="", key=_UNKEYED, definition=None, *, record=None,
        private_ordered_keys=frozenset(), detached_ordered_binding=False,
    ):
        self._scan.reads.append(
            MigrationReadEvidence(
                self._scan.receiving_unit.identity,
                self._scan.evidence_version,
                self._id if record is None else record,
                None if definition is None else definition.identity,
                name,
                key,
                kind,
                self._scan.prepared._migration,
                self._side,
                read_digest(kind, payload),
                private_ordered_keys,
                detached_ordered_binding,
            )
        )

    def _existence(self):
        view, tx = (self._view, None)
        if self._result is not None and self._result.borrowed_view is not None:
            view, tx = self._result.borrowed_view
        actual, origin = _visible_record(view, self._id, tx)
        self._evidence("existence", [actual, origin])

    @property
    def uuid(self):
        self._check()
        self._existence()
        return self._id

    @property
    def concept_uuid(self):
        self._check()
        self._existence()
        return self._actual

    @property
    def schema(self):
        self._check()
        self._record_schema()
        return self._schema

    def _record_schema(self):
        self._evidence("schema", [self._actual, self._schema.digest.hex()])

    def _slot(self, name, key):
        selector = _slot(self._id, name, key)
        if self._result is not None and selector in self._result.owned:
            origins = self._result.borrowed_origins or {}
            return self._result.owned[selector], [
                "step",
                origins.get(selector, self._scan.prepared._migration),
            ]
        if self._result is not None and self._result.borrowed_view is not None:
            borrowed, tx = self._result.borrowed_view
            _, origin = _origin_slot(borrowed, selector)
            if tx is not None and selector in tx.edits:
                origin = ["layer", borrowed[0][0].identity]
            return self._result.values.get(selector), origin
        value, origin = _origin_slot(self._view, selector)
        if self._side == "target" and not self._copied(name) and value is not None:
            return None, None
        if selector in self._scan.origins:
            origin = ["step", self._scan.origins[selector]]
        return value, origin

    def _copied(self, name):
        return _same_binding(
            self._source_properties.get(name), self._properties.get(name)
        )

    def get(self, property, key=None):
        self._check()
        name = _text(property, nonempty=True)
        key = QueryKey(key)
        self._check_input(name, key)
        return self._read_slot(name, key)

    def _check_input(self, name, key=None):
        inputs = self._scan.prepared.proposal.input_definitions
        if not inputs:
            return
        definition = self._properties.get(name)
        if self._side == "target":
            if not self._copied(name):
                return
            # Full-key reads also inspect the copied source key set.
            if (
                key is not None
                and self._result is not None
                and (_slot(self._id, name, key) in self._result.owned)
            ):
                return
            definition = self._source_properties[name]
        if definition is not None and definition.identity not in inputs:
            raise NotAcceptable("migration_dependency_missing")

    def _read_slot(self, name, key, *, raw=False):
        definition = self._properties.get(name)
        value, origin = (
            self._slot(name, key) if raw or definition is not None else (None, None)
        )
        self._evidence(
            "slot",
            [
                None if definition is None else encode_definition(definition),
                None if value is None else encode_value(value),
                origin,
            ],
            name,
            key,
            definition,
        )
        return value

    def keys(self, property):
        self._check()
        name = _text(property, nonempty=True)
        self._check_input(name)
        return self._read_keys(name)

    def _placement_intent(self, slot):
        if self._result is not None and slot in self._result.owned:
            return self._result.positions.get(slot)
        if self._side == "target" and not self._copied(slot.property_name):
            return None
        return self._scan.prior_positions.get(slot)

    def ordered_map_keys(self, property):
        self._check()
        name = _text(property, nonempty=True)
        self._check_input(name)
        definition = self._properties.get(name)
        if definition is None or _field(definition, "shape") != "map":
            raise NotAcceptable("wrong_value_kind")
        if self._result is None:
            keys = [QueryKey(key) for key, _ in _entries(self._view, self._id, name)]
        else:
            keys = [QueryKey(slot.property_instance_id) for slot in self._result.values
                    if slot.property_name == name and slot.property_instance_id is not None]
        view, pending = self._view, None
        if self._result is not None and self._result.borrowed_view is not None:
            view, pending = self._result.borrowed_view
        entries = []
        for key in keys:
            slot = _slot(self._id, name, key)
            intent = self._placement_intent(slot)
            durable = None if intent else map_order.effective_position(view, slot, pending).token
            entries.append((key, intent, durable))
        entries.sort(key=lambda row: (True, row[1].sequence) if row[1] else (False, row[2]))
        prefix = canonical_digest([
            "gyldan.map.placement_trace_prefix.v1", self._scan.prepared._migration,
            self._side, self._scan.source_capture.version.layers[0].handle_uuid,
            self._id, definition.identity, name,
            [[encode_key(key), intent.directive if intent and intent.recipe is None else "retain",
              str(intent.ordinal) if intent and intent.recipe is None else None] for key, intent, _ in entries],
        ])
        self._evidence(
            "ordered_keys",
            [encode_definition(definition), [
                [encode_key(key), self._slot(name, key)[1],
                 ["durable", durable.origin, str(durable.rank)] if durable else
                 ["provisional", (intent.recipe or prefix).hex(),
                  str(intent.member if intent.recipe else index)]]
                for index, (key, intent, durable) in enumerate(entries, 1)
            ]],
            name, definition=definition,
            private_ordered_keys=frozenset(
                QueryKey(slot.property_instance_id)
                for slot in (*self._scan.prior_positions, *(self._result.owned if self._result else ()))
                if slot.record_id == self._id and slot.property_name == name
                and slot.property_instance_id is not None and (
                    self._placement_intent(slot) or self._result is not None
                    and slot in self._result.owned and self._result.owned[slot] is None
                )
            ),
            detached_ordered_binding=self._side == "target" and self._result is not None
            and self._result.borrowed_view is None and not self._copied(name),
        )
        return tuple(key for key, _, _ in entries)

    def _read_keys(self, name, *, raw=False):
        definition = self._properties.get(name)
        if definition is None and not raw:
            keys = ()
        elif self._result is None:
            keys = tuple(
                sorted(QueryKey(k) for k, _ in _entries(self._view, self._id, name))
            )
        else:
            keys = tuple(
                sorted(
                    QueryKey(slot.property_instance_id)
                    for slot in self._result.values
                    if slot.property_name == name
                    and slot.property_instance_id is not None
                )
            )
        self._evidence(
            "keys",
            [
                None if definition is None else encode_definition(definition),
                [[encode_key(key), self._slot(name, key)[1]] for key in keys],
            ],
            name,
            definition=definition,
        )
        return keys

    def reference(self, target_uuid):
        self._check()
        identity = _uuid(target_uuid)
        view, tx = (
            self._scan.reference_view if self._side == "target" else (self._view, None)
        )
        actual, origin = _visible_record(view, identity, tx)
        self._evidence("existence", [actual, origin], record=identity)
        if actual is None:
            raise NotThere("reference")
        result = None
        if self._side == "target" and self._scan.resolve_target is not None:
            result = self._scan.resolve_target(identity, actual, self._scan)
        elif (
            self._side == "source"
            and self._scan.resolve_source is not None
            and actual in self._scan.affected
        ):
            result = self._scan.resolve_source(identity, actual, self._scan)
        elif self._side == "target" and actual in self._scan.affected:
            result = self._scan.trial(identity, actual)
            if issue := next((row for row in result.issues if row.blocks), None):
                raise NotAcceptable(issue.reason)
        return _Record(self._scan, self._lifetime, self._side, identity, actual, result)


class _Target(_Record):
    def _assignment(self, name, key, value, *, replacement=False):
        self._check()
        selector = _slot(self._id, name, key)
        key = QueryKey(selector.property_instance_id)
        definition = self._properties.get(name)
        definition_id = None if definition is None else definition.identity
        outputs = self._scan.prepared.proposal.output_definitions
        try:
            if definition_id is None or outputs and definition_id not in outputs:
                raise NotAcceptable("invalid_migration_result")
            if replacement and _field(definition, "shape") != "map":
                raise NotAcceptable("invalid_migration_result")
            if value is None:
                _slot_shape(definition, key)
            else:
                self._scan.validate_value(self, definition, key, value)
        except NotAcceptable as error:
            raise _AssignmentError(error.reason, name, key, definition_id) from error
        intent = self._placement_intent(selector) if value is not None else None
        if value is not None and _field(definition, "shape") == "map" and (
            replacement or selector not in self._result.values
        ):
            if replacement:
                self._result.replacements.add(name)
            old = self._result.owned
            directive = "member" if replacement else "move" if selector in old and old[selector] is None else "insert"
            self._scan.ordinal += 1
            intent = _MapIntent(self._scan.prepared._migration, directive, self._scan.ordinal,
                                self._scan.sequence + self._scan.ordinal)
        if intent is None:
            self._result.positions.pop(selector, None)
        else:
            self._result.positions[selector] = intent
        self._result.owned[selector] = value
        if value is None:
            self._result.values.pop(selector, None)
        else:
            self._result.values[selector] = value

    def set(self, property, value, key=None):
        self._check()
        if not isinstance(value, V):
            raise NotAcceptable("invalid_migration_result")
        self._assignment(property, key, value)

    def remove(self, property, key=None):
        self._assignment(property, key, None)

    def set_map_replacement_member(self, property, value, key):
        self._check()
        if not isinstance(value, V):
            raise NotAcceptable("invalid_migration_result")
        self._assignment(property, key, value, replacement=True)


@dataclass
class _Lifetime:
    active: bool = True


class _Scan:
    def __init__(
        self,
        prepared,
        binding,
        *,
        mode=MigrationMode.ASSESSMENT,
        transaction=None,
        evidence_version=None,
        origins=None,
        resolve_target=None,
        resolve_source=None,
        receiving_unit=None,
        reference_view=None,
        baseline=None,
        source_capture=None,
        prior_positions=None,
    ):
        self.prepared = prepared
        self.binding = binding
        self._base_binding = binding
        self.mode = mode
        self.transaction = transaction
        self.evidence_version = evidence_version or binding.source_schema.anchor
        self.origins = origins or {}
        self.resolve_target = resolve_target
        self.resolve_source = resolve_source
        self.receiving_unit = receiving_unit or binding.unit
        self.reference_view = reference_view or (binding.target, None)
        self.source_capture = source_capture or QueryView(binding.source_schema.anchor)
        self.baseline = baseline
        self.prior_positions = prior_positions or {}
        self.ordinal = 0
        self.sequence = max((intent.sequence for intent in self.prior_positions.values()), default=0)
        self._baseline_observed = set()
        self.affected = (
            frozenset()
            if binding.retained_cow
            or binding.unreadable is not None
            or binding.conflicts
            else frozenset(
                _affected_concepts(binding.source, prepared.proposal.subject_concept)
            )
        )
        self.reads = []
        self.runtime = None
        self._done = {}
        self._active = set()

    def properties(self, snapshot, view, actual):
        if self.mode is MigrationMode.ASSESSMENT:
            return _definitions(view, actual)
        descriptor = next(
            (item for item in snapshot.graph if item.identity == actual), None
        )
        if descriptor is None:
            raise NotAcceptable("migration_dependency_missing")
        return {item.name: item for item in descriptor.properties}

    def trial(self, identity, actual):
        if identity in self._active:
            raise NotAcceptable("migration_cycle")
        if identity not in self._done:
            self._active.add(identity)
            try:
                self._done[identity] = self._trial_with_baseline(identity, actual)
            finally:
                self._active.remove(identity)
        return self._done[identity]

    def _trial_with_baseline(self, identity, actual):
        if self.baseline is None:
            return self._trial(identity, actual)
        view, logical = self.baseline.reader(identity)
        if logical is None:
            return self._trial(identity, actual)
        before, origins, references = self.binding, self.origins, self.reference_view
        prior_positions, sequence = self.prior_positions, self.sequence
        base = self._base_binding
        try:
            self.binding = replace(
                base,
                source=_apply_detached(view, view[0][0], {}, logical.edits),
                target=_apply_detached(
                    base.target, base.target[0][0], {}, logical.edits
                ),
            )
            self.origins = {
                slot: effect.step
                for result in self.baseline.results.values()
                for slot, effect in result.writes.items()
            }
            self.prior_positions = {
                slot: effect.placement for result in self.baseline.results.values()
                for slot, effect in result.writes.items() if effect.placement
            }
            self.sequence = max((intent.sequence for intent in self.prior_positions.values()), default=0)
            self.reference_view = self.binding.target, None
            for key, result in self.baseline.results.items():
                if key not in self._baseline_observed:
                    self.reads.extend(result.reads)
                    self._baseline_observed.add(key)
            if self.runtime is None:
                self.runtime = next(
                    (
                        result.runtime
                        for result in self.baseline.results.values()
                        if result.runtime is not None
                    ),
                    None,
                )
            return self._trial(identity, actual)
        finally:
            self.binding, self.origins, self.reference_view = (
                before,
                origins,
                references,
            )
            self.prior_positions, self.sequence = prior_positions, sequence

    def _trial(self, identity, actual):
        result = _Result({}, {})
        lifetime = _Lifetime()
        old = _Record(self, lifetime, "source", identity, actual)
        new = _Target(self, lifetime, "target", identity, actual, result)
        issues = []
        masks = []
        try:
            old._existence()
            new._existence()
            old._record_schema()
            new._record_schema()
            for name, definition in sorted(new._properties.items()):
                stored = self._copy(old, new, definition)
                if stored:
                    proposal = self.prepared.proposal
                    if proposal.script is None:
                        issues.extend(
                            _Issue(
                                Outcome.REPAIR_REQUIRED,
                                "migration_conversion_required",
                                True,
                                definition.identity,
                                name,
                                key,
                            )
                            for key in stored
                        )
                    elif (
                        proposal.output_definitions
                        and definition.identity not in proposal.output_definitions
                    ):
                        issues.extend(
                            _Issue(
                                Outcome.CONVERSION_FAILED,
                                "invalid_migration_result",
                                True,
                                definition.identity,
                                name,
                                key,
                            )
                            for key in stored
                        )
                    else:
                        masks.extend(_slot(identity, name, key) for key in stored)
            if self.prepared.proposal.script is not None and (
                issue := self._invoke(old, new)
            ):
                result.issues = (issue,)
                return result
            for slot in masks:
                result.owned.setdefault(slot, None)
            issues.extend(self._validate(new))
            if not any(issue.blocks for issue in issues):
                self._project(new)
        finally:
            lifetime.active = False
        result.issues = tuple(issues)
        return result

    @staticmethod
    def _copy(old, new, definition):
        name = definition.name
        if not _same_binding(old._properties.get(name), definition):
            # The storage name is visible independently of its binding. Detect
            # and bind obsolete raw slots even when the old schema did not bind the name.
            return tuple(
                key
                for key in (_UNKEYED, *old._read_keys(name, raw=True))
                if old._read_slot(name, key, raw=True) is not None
            )
        for key in (_UNKEYED, *old._read_keys(name)):
            if (value := old._read_slot(name, key)) is not None:
                new._result.values[_slot(new._id, name, key)] = value
        return ()

    def _invoke(self, old, new):
        prepared, binding = self.prepared, self.binding
        script = prepared.proposal.script
        if prepared._runner is None:
            if self.mode is not MigrationMode.ASSESSMENT:
                raise NotAllowed("migration_runner_unavailable")
            return _Issue(Outcome.UNREADABLE, "migration_runner_unavailable", True)
        try:
            with migration_callback():
                self.runtime = _runtime_identity(
                    prepared._runner, script.runtime_manifest
                )
                invocation = MigrationInvocation(
                    prepared._migration,
                    prepared._database_uuid,
                    self.receiving_unit.identity,
                    old._id,
                    old._actual,
                    self.source_capture,
                    binding.source_schema,
                    binding.target_schema,
                    script,
                    self.mode,
                    self.transaction,
                )
                returned = prepared._runner.invoke(invocation, old, new)
                if returned is not None:
                    raise NotAcceptable("invalid_migration_result")
        except _AssignmentError as error:
            if self.mode is not MigrationMode.ASSESSMENT:
                raise MigrationFailed(
                    prepared._migration,
                    self.receiving_unit.identity,
                    old._id,
                    property=error.property_name,
                    key=error.key,
                    phase="execute",
                    reason=error.reason,
                ) from error
            return error.row()
        except MigrationFailed as error:
            if self.mode is not MigrationMode.ASSESSMENT:
                raise
            if isinstance(error.__cause__, _AssignmentError):
                return error.__cause__.row()
            reason = error.reason
        except (NotAcceptable, NotAllowed, NotThere) as error:
            if self.mode is not MigrationMode.ASSESSMENT:
                if isinstance(error, NotAllowed):
                    raise
                raise MigrationFailed(
                    prepared._migration,
                    self.receiving_unit.identity,
                    old._id,
                    phase="execute",
                    reason=error.reason,
                ) from error
            reason = error.reason
        except Exception as error:
            if self.mode is not MigrationMode.ASSESSMENT:
                raise MigrationFailed(
                    prepared._migration,
                    self.receiving_unit.identity,
                    old._id,
                    phase="execute",
                ) from error
            reason = "migration_failed"
        else:
            return None
        outcome = (
            Outcome.UNREADABLE
            if reason in {"migration_runtime_mismatch", "migration_dependency_changed"}
            else Outcome.CONVERSION_FAILED
        )
        return _Issue(outcome, reason, True)

    def _validate(self, new):
        proposal = self.prepared.proposal
        for definition in sorted(new._properties.values(), key=lambda prop: prop.name):
            keys = (_UNKEYED, *new._read_keys(definition.name))
            for key in keys:
                selector = _slot(new._id, definition.name, key)
                value = new._read_slot(definition.name, key)
                stored = value is not None
                outcome, blocking = Outcome.REPAIR_REQUIRED, True
                try:
                    if value is None:
                        if _field(definition, "shape") in ("list", "map"):
                            continue
                        value = definition.default
                        if value is None:
                            if definition.required:
                                raise NotAcceptable("required_property_missing")
                            continue
                    self.validate_value(new, definition, key, value)
                except NotAcceptable as error:
                    if selector in new._result.owned and (
                        value is not None or error.reason == "required_property_missing"
                    ):
                        outcome = Outcome.CONVERSION_FAILED
                    elif error.reason == "validator_failed" and stored:
                        blocking = (
                            proposal.validator_policy
                            is ValidatorRetention.REQUIRE_REPAIR
                        )
                    yield _Issue(
                        outcome,
                        error.reason,
                        blocking,
                        definition.identity,
                        definition.name,
                        key,
                    )

    @staticmethod
    def validate_value(new, definition, key, value):
        declared = _slot_shape(definition, key)
        if declared is not T.UNKNOWN and value.property_type is not declared:
            raise NotAcceptable("property_type_mismatch")
        if value.property_type is T.CONCEPT_INSTANCE and value.value is not None:
            view, tx = new._scan.reference_view
            actual, origin = _visible_record(view, value.value, tx)
            new._evidence("existence", [actual, origin], record=value.value)
            if actual is None:
                raise NotAcceptable("invisible_reference")
            target = _field(definition, "target_concept")
            if target is not None:
                new._evidence(
                    "schema", [actual, new._schema.digest.hex()], record=value.value
                )
                if not _is_a(view, actual, target, tx):
                    raise NotAcceptable("reference_target_mismatch")
        validator = dict(definition.metadata).get("validator")
        if validator is not None:
            _validate_rule(validator, definition.property_type, value)

    @staticmethod
    def _project(new):
        result = new._result
        edits = {
            slot: _DELETED if value is None else value
            for slot, value in result.owned.items()
        }
        patch = _Transaction(new._scan.prepared._migration, new._view, edits=edits)
        for name in new._properties:
            keys = tuple(
                sorted(
                    QueryKey(key)
                    for key, _ in _entries(new._view, new._id, name, patch)
                )
            )
            if keys != new._read_keys(name):
                raise NotAcceptable("invalid_migration_result")
            for key in (_UNKEYED, *keys):
                value = _raw(new._view, _slot(new._id, name, key), patch)
                if (None if value is _ABSENT else value) != new._read_slot(name, key):
                    raise NotAcceptable("invalid_migration_result")


def _report_rows(prepared, binding, scan):
    if binding.retained_cow:
        return
    if binding.unreadable is not None:
        yield None, None, _Issue(Outcome.UNREADABLE, binding.unreadable, True)
        return
    if binding.conflicts:
        for actual, definition in binding.conflicts:
            yield (
                None,
                actual,
                _Issue(
                    Outcome.REPAIR_REQUIRED,
                    "migration_conflict",
                    True,
                    None if definition is None else definition.identity,
                    "migration_head" if definition is None else definition.name,
                ),
            )
        return
    for identity in sorted(_instances(binding.source)):
        actual = _identity(binding.source, identity)
        if actual not in scan.affected:
            continue
        try:
            result = scan.trial(identity, actual)
        except MigrationFailed as error:
            yield (
                identity,
                actual,
                _Issue(
                    Outcome.CONVERSION_FAILED,
                    error.reason,
                    True,
                    property=error.property or "",
                    key=error.key,
                    step=error.migration_uuid,
                ),
            )
            continue
        except NotAllowed as error:
            yield identity, actual, _Issue(Outcome.UNREADABLE, error.reason, True)
            continue
        except (NotAcceptable, NotThere) as error:
            if error.reason in {"invalid_migration_result", "migration_cycle"}:
                yield (
                    identity,
                    actual,
                    _Issue(Outcome.CONVERSION_FAILED, error.reason, True),
                )
            else:
                yield identity, actual, _Issue(Outcome.UNREADABLE, error.reason, True)
            continue
        if result.issues:
            for issue in result.issues:
                yield identity, actual, issue
        else:
            outcome = (
                Outcome.PASSES_UNCHANGED
                if prepared.proposal.script is None
                else Outcome.PASSES_AFTER_CONVERSION
            )
            yield identity, actual, _Issue(outcome, outcome.value, False)


def _check_migrations(handle, prepared, report):
    from ._migration_live import ReadCapture

    handle._check()
    owner = handle._storage._session.owner
    if (
        not isinstance(prepared, _Prepared)
        or handle._migration_prepared.get(id(prepared)) is not prepared
        or prepared._issuer is not handle._migration_issuer
        or prepared._runtime_database is not owner.identity
    ):
        raise NotAllowed("migration_token_stale")
    if handle.in_transaction():
        raise NotAllowed("transaction_open")
    if not callable(report):
        raise NotAcceptable("invalid_migration")
    counts = dict.fromkeys(Outcome, 0)
    all_reads, scans = [], []
    complete, stop = True, False
    blocking, runtime = 0, None
    for binding in prepared._bindings:
        baseline = None
        if (
            not binding.retained_cow
            and _identity(binding.source, _MIGRATION_CONCEPT) is not _ABSENT
        ):
            baseline = ReadCapture(handle, binding.source, None, transient=True)
            baseline.runner = prepared._runner
        scan = _Scan(prepared, binding, baseline=baseline)
        counts_for_handle = dict.fromkeys(Outcome, 0)
        blocking_for_handle = 0
        for identity, actual, issue in _report_rows(prepared, binding, scan):
            counts_for_handle[issue.outcome] += 1
            blocking_for_handle += issue.blocks
            complete = complete and issue.outcome is not Outcome.UNREADABLE
            row = MigrationReportRow(
                prepared._database_uuid,
                binding.unit.identity,
                binding.unit.label,
                binding.source_schema.anchor,
                identity,
                actual,
                issue.definition,
                issue.property,
                issue.key,
                prepared._migration,
                issue.step or prepared._migration,
                issue.outcome,
                issue.reason,
                issue.blocks,
            )
            with migration_callback():
                keep_going = bool(report(row))
            if not keep_going:
                complete = False
                stop = True
                break
        counts_for_handle = tuple(counts_for_handle.items())
        for outcome, count in counts_for_handle:
            counts[outcome] += count
        blocking += blocking_for_handle
        runtime = scan.runtime if scan.runtime is not None else runtime
        all_reads.extend(scan.reads)
        scans.append(
            (
                binding.unit.identity,
                scan_digest(
                    binding.unit.identity,
                    binding.source_schema.anchor,
                    binding.source_schema.digest,
                    binding.target_schema.digest,
                    read_set_digest(scan.reads),
                    counts_for_handle,
                    blocking_for_handle,
                ),
            )
        )
        if stop:
            break
    counts = tuple(counts.items())
    eligible = complete and not blocking
    reads_digest = read_set_digest(all_reads)
    scans = tuple(scans)
    digest = assessment_digest(
        prepared.proposal_digest,
        prepared.topology_digest,
        runtime,
        reads_digest,
        scans,
        counts,
        blocking,
        complete,
        eligible,
    )
    result = _Assessment(
        prepared.proposal_digest,
        prepared.topology_digest,
        runtime,
        reads_digest,
        prepared.versions,
        complete,
        eligible,
        counts,
        blocking,
        prepared,
        digest,
        tuple(all_reads),
        scans,
    )
    handle._migration_assessments[id(result)] = result
    return result
