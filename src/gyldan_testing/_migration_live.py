"""Conversion through a pinned reference-provider read capture."""

from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256

from gyldan_core import (
    MigrationFailed,
    NotAcceptable,
    NotAllowed,
    NotThere,
    QueryKey,
    QueryView,
    SchemaChanged,
)
from gyldan_core.migrations import (
    MigrationMode,
    canonical_digest,
    canonical_json,
    encode_key,
    encode_read,
    encode_value,
    encode_version,
    migration_callback,
    reject_migration_reentry,
)

from . import _migration_metadata as metadata
from . import map_order
from ._migration_schema import _apply_detached, _field, _graph, _same_binding
from .migrations import (
    _Binding,
    _origin_slot,
    _Result,
    _runtime_identity,
    _Scan,
    _visible_record,
)
from .schema import (
    _definitions,
    _entries,
    _get,
    _is_a,
    _parents,
    _require_concept,
    _slot,
)
from .state import (
    _ABSENT,
    _DELETED,
    _frozen,
    _historical,
    _identity,
    _instances,
    _migration_authority,
    _raw,
    _replace_live,
    _replace_occurrence,
    _subviews,
    _Transaction,
    _version,
    _within,
)


def _graph_binding(snapshot, actual):
    return next(
        (concept for concept in snapshot.graph if concept.identity == actual), None
    )


def _compatible_tail(before, after):
    if (
        before is None
        or after is None
        or (before.identity, before.name, before.parents, before.python_name)
        != (after.identity, after.name, after.parents, after.python_name)
    ):
        return False
    source = {item.name: item for item in before.properties}
    target = {item.name: item for item in after.properties}
    return all(target.get(name) == value for name, value in source.items()) and all(
        not item.required or item.default is not None
        for name, item in target.items()
        if name not in source
    )


def _at_or_before(left, right):
    required, selected = left.graph.nodes, right.graph.nodes
    seen = {}

    def admits(need, have):
        key = need, have
        if key not in seen:
            earlier, later = required[need], selected[have]
            seen[key] = (
                earlier.handle == later.handle and earlier.change <= later.change
                and len(earlier.links) == len(later.links)
                and all(
                    old.mode == new.mode and (
                        left.subview(old.target) == right.subview(new.target) if old.mode
                        else admits(old.target, new.target)
                    )
                    for old, new in zip(earlier.links, later.links, strict=True)
                )
            )
        return seen[key]

    return any(admits(len(required) - 1, index) for index in range(len(selected)))


def _schema_identity(view, actual, tx):
    graph, pending = {}, [actual]
    while pending:
        concept = pending.pop()
        if concept in graph:
            continue
        parents = _parents(view, concept, tx)
        definitions = _definitions(view, concept, tx)
        graph[concept] = (
            _get(view, concept, "name", tx),
            _get(view, concept, "python_name", tx),
            parents,
            definitions,
        )
        pending.extend(parents)
        pending.extend(
            target.value
            for definition in definitions.values()
            if (target := dict(definition.metadata).get("target_concept")) is not None
            and target.value is not None
        )
    return graph


def _observation_tx(tx):
    # Equivalent internal projections are compared through their own accepted
    # baseline. A later caller edit stays visible in the observation check.
    if tx is None or not tx.materialized:
        return tx
    edits = dict(tx.edits)
    for attached in tx.materialized.values():
        for slot, effect in attached.materialized.writes.items():
            value = _DELETED if effect.value is None else effect.value
            if edits.get(slot, _ABSENT) == value and tx.positions.get(slot) == attached.positions.get(slot):
                edits.pop(slot, None)
    return replace(tx, edits=edits)


def _same_observations(view, before, after, result):
    if before is after:
        return True
    before, after = _observation_tx(before), _observation_tx(after)
    records, schemas, slots, keys = {}, {result.actual}, set(result.writes), set()
    ordered = set()
    for row in result.reads:
        if (
            row.record != result.record
            and row.side == "target"
            and row.step != result.terminal_step
        ):
            # Intermediate target references are read at the committed edge
            # target. Pending terminal edits cannot change those observations.
            continue
        if row.record not in records:
            actual = _identity(view, row.record, before)
            if actual != _identity(view, row.record, after):
                return False
            records[row.record] = actual
        else:
            actual = records[row.record]
        if row.kind == "schema" and actual is not _ABSENT:
            schemas.add(actual)
        elif row.kind == "slot":
            slots.add(_slot(row.record, row.property, row.key))
        elif row.kind in ("keys", "ordered_keys"):
            keys.add((row.record, row.property))
            if row.kind == "ordered_keys":
                ordered.add((row.record, row.property))

    if any(
        _schema_identity(view, actual, before) != _schema_identity(view, actual, after)
        for actual in schemas
    ):
        return False

    for record, name in keys:
        old = {QueryKey(key) for key, _ in _entries(view, record, name, before)}
        new = {QueryKey(key) for key, _ in _entries(view, record, name, after)}
        if old != new:
            return False
        slots.update(_slot(record, name, key) for key in old)

    def placements(address, tx):
        if map_order.shape(map_order.definition(view, address, tx)) != "map":
            return None
        return tuple((key, placement) for key, _, placement in map_order.positioned_entries(view, address, tx))

    for address in ordered:
        if placements(address, before) != placements(address, after):
            return False

    def observed(slot, pending):
        if pending is not None and slot in pending.edits:
            value = pending.edits[slot]
            origin = ["layer", view[0][0].identity]
            value = None if value is _DELETED else value
        else:
            value, origin = _origin_slot(view, slot)
        return encode_value(value), origin

    return all(observed(slot, before) == observed(slot, after) for slot in slots) and all(
        map_order.raw_position(view, slot, before) == map_order.raw_position(view, slot, after)
        for slot in result.writes if slot.property_instance_id is not None
        and map_order.shape(map_order.definition(view, map_order.collection(slot), before)) == "map"
    )


@dataclass(frozen=True)
class _Step:
    edge: object
    source: object
    target: object


@dataclass(frozen=True)
class _Invocation:
    proposal: object
    _migration: str
    _runner: object
    _database_uuid: str


@dataclass(frozen=True)
class _Effect:
    definition: str
    value: object
    step: str
    placement: object = None


@dataclass(frozen=True)
class _Materialized:
    record: str
    actual: str
    path: tuple
    source: object
    source_version: object
    target: object
    writes: object
    reads: tuple
    retained: tuple
    runtime: bytes | None
    mode: str = "converted"
    captured: object = None
    dependencies: frozenset = frozenset()
    terminal_step: str | None = None
    map_outputs: frozenset = frozenset()


@dataclass(frozen=True)
class _Attached:
    materialized: _Materialized
    receipt: str
    prefixes: tuple = ()
    positions: object = None


@dataclass(frozen=True)
class _Prefix:
    conversion: _Materialized
    values: object
    physical: tuple


def _resolve_binding(view, edge, receivers=None):
    for unit, _ in view if receivers is None else receivers:
        if result := metadata.binding(view, edge, unit.identity):
            return _Step(edge, *result)
    return _Step(edge, edge.source, edge.target)


def _path(view, actual, *, planned=None):
    enabled, catalog = metadata.visible_transitions(
        view, actual, None if planned is None else planned.edge
    )
    if not enabled:
        return ()
    steps = {
        identity: (
            planned
            if planned is not None and identity == planned.edge.identity
            else _resolve_binding(view, edge)
        )
        for identity, edge in catalog.items()
    }
    visiting, visited = set(), set()

    def requirements(identity):
        if identity in visiting:
            raise NotAcceptable("migration_cycle")
        if identity in visited:
            return
        visiting.add(identity)
        edge = (
            steps[identity].edge
            if identity in steps
            else metadata.transition(view, identity)
        )
        for dependency in edge.proposal.depends_on:
            if _identity(view, dependency) != metadata.MIGRATION:
                raise NotAcceptable("migration_dependency_missing")
            requirements(dependency)
        visiting.remove(identity)
        visited.add(identity)

    def chain(identity):
        path = []
        while identity is not None:
            if any(step.edge.identity == identity for step in path):
                raise NotAcceptable("migration_cycle")
            if len(path) >= 64:
                raise NotAcceptable("invalid_migration")
            requirements(identity)
            step = steps[identity]
            path.append(step)
            candidates = [
                prior
                for key, prior in steps.items()
                if key != identity
                and prior.target.anchor != step.target.anchor
                and _at_or_before(prior.target.anchor, step.source.anchor)
                and _compatible_tail(
                    _graph_binding(prior.target, actual),
                    _graph_binding(step.source, actual),
                )
            ]
            latest = [
                prior
                for prior in candidates
                if not any(
                    prior is not other
                    and _at_or_before(prior.target.anchor, other.target.anchor)
                    and prior.target.anchor != other.target.anchor
                    for other in candidates
                )
            ]
            if len(latest) > 1:
                raise NotAcceptable("migration_conflict")
            identity = latest[0].edge.identity if latest else None
        return tuple(reversed(path))

    paths = [chain(identity) for identity in enabled]
    complete = [
        path
        for path in paths
        if set(enabled).issubset({step.edge.identity for step in path})
    ]
    if len(complete) != 1:
        raise NotAcceptable("migration_conflict")
    return complete[0]


def _step_cutoff(owner, view, layer, step):
    unit, _ = layer[0]
    binding = metadata.binding(view, step.edge, unit.identity)
    if binding is not None:
        source, target = binding
        coordinate = source.anchor.layers[0]
        if coordinate.handle_uuid != unit.identity or not _at_or_before(
            source.anchor, _version(layer)
        ):
            raise NotAcceptable("migration_dependency_missing")
        return source, target, metadata.view_at(owner, source.anchor), True
    if _at_or_before(step.edge.target.anchor, _historical(unit, unit.envelope.history[0]).version):
        return None
    return step.edge.source, step.edge.target, layer, False


def _had_local_input(cutoff, record, actual, step):
    source, target, captured, assessed = cutoff
    _, publication = captured[0]
    names = {
        prop.name
        for captured, selected in (
            (source, step.edge.proposal.input_definitions),
            (target, step.edge.proposal.output_definitions),
        )
        if (descriptor := _graph_binding(captured, actual)) is not None
        for prop in descriptor.properties
        if not selected or prop.identity in selected
    }
    local = record in publication.created or any(
        slot.record_id == record and slot.property_name in names
        for slot in publication.slots
    )
    if local and not assessed:
        raise NotAcceptable("migration_dependency_missing")
    return local


def _source_observation_changed(captured, row):
    ancestor = replace(captured, publication=replace(
        captured.publication, created={}, slots={}, positions={}, binding_links={}
    ))
    actual = _identity(captured, row.record)
    if actual != _identity(ancestor, row.record):
        return True
    if actual is _ABSENT or row.kind == "existence":
        return False
    if row.kind == "schema":
        return _schema_identity(captured, actual, None) != _schema_identity(
            ancestor, actual, None
        )
    definition = _definitions(captured, actual).get(row.property)
    if definition != _definitions(ancestor, actual).get(row.property):
        return True
    if definition is None:
        return False
    if row.kind == "slot":
        slot = _slot(row.record, row.property, row.key)
        return _origin_slot(captured, slot) != _origin_slot(ancestor, slot)

    def key_origins(view):
        return {
            QueryKey(key): _origin_slot(view, _slot(row.record, row.property, key))[1]
            for key, _ in _entries(view, row.record, row.property)
        }

    return key_origins(captured) != key_origins(ancestor)


def _inherited_observations_match(reads, path, layer, record, cutoffs):
    for row in metadata.source_evidence(reads, path, layer[0][0].identity, record):
        for _, _, captured, assessed in cutoffs.get(row.step, ()):
            if _source_observation_changed(captured, row):
                if not assessed:
                    raise NotAcceptable("migration_dependency_missing")
                return False
    return True


def _already_current(owner, view, tx, record, actual, steps):
    step = steps[-1]
    authority = _migration_authority(view, tx)
    cutoffs = {}
    for index, layer in enumerate(_subviews((view,))):
        binding = _resolve_binding(authority, step.edge, layer)
        applied = metadata.receipt(
            layer, record, binding.target.id, tx if not index else None
        )
        if applied is not None:
            _, kind, path, reads = applied
            if kind == "created" or not index:
                if kind == "converted" and path[-1] != step.edge.identity:
                    raise NotAcceptable("invalid_migration")
                return True
            predecessor = len(steps) - len(path)
            if predecessor < 0 or path != tuple(
                item.edge.identity for item in steps[predecessor:]
            ):
                raise NotAcceptable("invalid_migration")
            if predecessor and not _already_current(
                owner, view, tx, record, actual, steps[:predecessor]
            ):
                return False
            return _inherited_observations_match(reads, path, layer, record, cutoffs)
        # Only local data present in the approved source capture can block
        # an inherited receipt. An ordinary target edit stays in its epoch.
        if not layer.links:
            continue
        for prior in steps:
            cutoff = _step_cutoff(owner, authority, layer, prior)
            if cutoff is not None:
                if _had_local_input(cutoff, record, actual, prior):
                    return False
                cutoffs.setdefault(prior.edge.identity, []).append(cutoff)
    return False


def _receiving_source(owner, view, anchor, *, zero_descendants=False):
    if not _at_or_before(anchor, _version(view)):
        raise NotAcceptable("migration_dependency_missing")
    source = metadata.view_at(owner, anchor)

    def choose(node):
        if not _within(source, node):
            raise NotAcceptable("migration_dependency_missing")
        return source if source != node else node

    if any(node.unit is source.unit for node in _subviews((view,), live_only=True)):
        return _replace_live(view, source.unit, choose, zero_descendants=zero_descendants)
    # A receiver born into an already migrated frozen view may still require
    # the approved earlier source to convert its inherited physical records.
    # Change only the detached read, leaving the receiver's birth pin intact.
    admitting = {node.version: node for node in _subviews((view,)) if _within(source, node)}
    if len(admitting) != 1:
        raise NotAcceptable("migration_dependency_missing")
    selected = next(iter(admitting.values()))
    if selected == source:
        return view
    return _replace_occurrence(view, selected, source, zero_descendants=zero_descendants)


def _suffixed(owner, view, tx, record, actual, path):
    latest = next(
        (
            index
            for index in reversed(range(len(path)))
            if _already_current(owner, view, tx, record, actual, path[: index + 1])
        ),
        -1,
    )
    if latest + 1 == len(path):
        return ()
    _, origin = _visible_record(view, record, tx)
    record_owner = next(
        (unit for unit, _ in view if origin is not None and unit.identity == origin[1]),
        None,
    )
    # Earlier steps may predate this record, even when the concept existed.
    # Resolve each exact source before using its absence as evidence of birth.
    for index in range(latest + 1, len(path)):
        step = path[index]
        source = _receiving_source(owner, view, step.source.anchor)
        if record_owner is not None and all(
            layer.handle_uuid != record_owner.identity
            for layer in step.target.anchor.layers
        ):
            # Receiving projections can prepend newer local data. A record in
            # such a layer could not have existed when the edge was applied.
            if not _at_or_before(
                step.target.anchor, _historical(record_owner, record_owner.envelope.history[0]).version
            ):
                raise NotAcceptable("migration_dependency_missing")
            continue
        previous = _identity(source, record)
        if previous is not _ABSENT:
            if previous != actual:
                raise NotAcceptable("migration_dependency_missing")
            return path[index:]
    return ()


def _typed_rows(reads):
    return [
        value
        for _, value in sorted(
            {
                canonical_json(encode_read(row)): encode_read(row) for row in reads
            }.items()
        )
    ]


def _finish_placements(result, path, source, database, record, definitions, role):
    positions = dict(result.positions)
    step = path[-1].edge.identity
    groups = {}
    for slot, intent in positions.items():
        if intent.step == step:
            groups.setdefault(slot.property_name, []).append((slot, intent))
    if not groups:
        return positions
    chain = []
    for edge in path:
        script = edge.edge.proposal.script
        chain.append([
            edge.edge.identity, edge.source.id, edge.target.id,
            edge.source.digest.hex(), edge.target.digest.hex(),
            sha256(script.runtime_manifest.encode()).hexdigest() if script else None,
            script.source_digest.hex() if script else None,
        ])
    for name, members in groups.items():
        members.sort(key=lambda member: member[1].sequence)
        keys = [(encode_key(QueryKey(slot.property_instance_id)), intent.directive) for slot, intent in members]
        group = canonical_digest([
            "gyldan.map.placement_group.v1", "replacement" if name in result.replacements else "edits", keys,
        ])
        for index, (slot, intent) in enumerate(members):
            recipe = canonical_digest([
                "gyldan.map.placement_recipe.v2", database, role, source[0][0].identity,
                record, chain, definitions[name].identity, name, group.hex(), keys[index][0], str(index),
            ])
            positions[slot] = replace(intent, recipe=recipe, member=index + 1)
    return positions


def _durable(position):
    return ["durable", position.token.origin, str(position.token.rank)]


def _receipt_edits(owner_id, attached, tx, *, final=None):
    materialized = attached.materialized
    identity = attached.receipt
    view, pending = (tx.base, tx) if final is None else (final, None)
    writes, witnesses, positioned = [], [], {}
    for definition, name in sorted(materialized.map_outputs):
        address = materialized.record, name
        bound = map_order.definition(view, address, pending)
        traversal = None
        if map_order.shape(bound) == "map" and bound.identity == definition:
            traversal = []
            for key, _, placement in map_order.positioned_entries(view, address, pending):
                slot = _slot(*address, key)
                positioned[slot, definition] = placement
                origin = (["layer", owner_id] if pending is not None and slot in pending.edits
                          else _origin_slot(view, slot)[1])
                traversal.append([encode_key(key), origin, _durable(placement)])
        witnesses.append([materialized.record, definition, name, traversal])
    for slot, effect in sorted(materialized.writes.items(), key=lambda pair: (
        pair[0].record_id, pair[1].definition, pair[0].property_name,
        QueryKey(pair[0].property_instance_id),
    )):
        value = _raw(view, slot, pending)
        placement = positioned.get((slot, effect.definition))
        writes.append([
            slot.record_id, effect.definition, slot.property_name,
            encode_key(QueryKey(slot.property_instance_id)),
            encode_value(None if value is _ABSENT else value), owner_id,
            _durable(placement) if placement else None,
            placement.recipe.hex() if placement and placement.recipe else None,
        ])
    writes = ["gyldan.migration.ordered_patch.v1", writes, witnesses]
    fields = {
        "format": metadata.text("gyldan.migration_applied.v2"),
        "owner_uuid": metadata.text(owner_id),
        "record_uuid": metadata.text(materialized.record),
        "concept": metadata.reference(materialized.actual),
        "kind": metadata.text(materialized.mode),
        "target_schema": metadata.reference(materialized.target.id),
        "path": metadata.json_text(list(materialized.path)),
        "read_set": metadata.json_text(_typed_rows(materialized.reads)),
        "retained": metadata.json_text(_typed_rows(materialized.retained)),
        "writes_digest": metadata.text(canonical_digest(writes).hex()),
    }
    if materialized.source is not None:
        fields["source_schema"] = metadata.reference(materialized.source.id)
        fields["source_version"] = metadata.text(
            encode_version(materialized.source_version)
        )
    if materialized.runtime is not None:
        fields["runtime_digest"] = metadata.text(materialized.runtime.hex())
    return {_slot(identity, name): value for name, value in fields.items()}


def refresh_receipts(tx):
    if not tx.materialized:
        return tx
    edits = dict(tx.edits)
    for attached in tx.materialized.values():
        edits.update(_receipt_edits(tx.base[0][0].identity, attached, tx))
    return replace(tx, edits=_frozen(edits))


def final_receipt_edits(tx, view):
    return {
        slot: value
        for attached in tx.materialized.values()
        for slot, value in _receipt_edits(tx.base[0][0].identity, attached, tx, final=view).items()
    }


def _receipt_batch(handle, tx, materializations, prefixes=None, *, defer_positions=False):
    owner = handle._storage._session.owner
    created, edits, stores = dict(tx.created), dict(tx.edits), dict(tx.stores)
    applied = dict(tx.materialized)
    retained_writes = set(tx.owned_writes)
    writes = {}
    promoted = []
    for result in materializations:
        identity = owner.allocate()
        created[identity] = metadata.APPLIED
        for slot, effect in result.writes.items():
            edits[slot] = _DELETED if effect.value is None else effect.value
            writes[slot] = edits[slot]
            retained_writes.add(slot)
        promoted.extend(_movable(result))
        stores[metadata.receipt_store_key(result.record, result.target.id)] = (
            metadata.reference(identity)
        )
        earlier = (
            tuple(prefixes[result.record, step] for step in result.path[:-1])
            if prefixes is not None
            else ()
        )
        applied[result.record, result.target.id] = _Attached(result, identity, earlier)
    candidate = replace(
            tx,
            created=_frozen(created),
            edits=_frozen(edits),
            stores=_frozen(stores),
            materialized=_frozen(applied),
            owned_writes=frozenset(retained_writes),
        )
    if defer_positions:
        return candidate
    return placed_receipts(map_order.track(tx, candidate, writes, promoted=promoted))


def placed_receipts(tx):
    applied = dict(tx.materialized)
    for key, attached in applied.items():
        if attached.positions is None:
            applied[key] = replace(attached, positions=_frozen({
                slot: tx.positions.get(slot) for slot in attached.materialized.writes
            }))
    return refresh_receipts(replace(tx, materialized=_frozen(applied)))


def _movable(result):
    return [(slot, intent.recipe) for slot, intent in sorted(
        ((slot, effect.placement) for slot, effect in result.writes.items() if effect.placement),
        key=lambda member: member[1].sequence,
    )]


def stage_created(handle, tx, identity, actual):
    enabled = metadata.heads(tx.base, actual, tx)
    if not enabled:
        return tx
    if len(enabled) != 1:
        raise NotAcceptable("migration_conflict")
    authority = _migration_authority(tx.base, tx)
    current = _resolve_binding(authority, metadata.transition(authority, enabled[0]))
    result = _Materialized(
        identity,
        actual,
        (),
        None,
        None,
        current.target,
        _frozen({}),
        (),
        (),
        None,
        "created",
    )
    return _receipt_batch(handle, tx, (result,))


class ReadCapture:
    """One committed ancestry and logical pending revision, shared across a read."""

    def __init__(self, handle, view, tx, *, transient=False, placement_role="local"):
        self.handle, self.view, self.tx = handle, view, tx
        self.authority = _migration_authority(view, tx)
        self.owner = handle._storage._session.owner
        self.runner = handle._migration_runner
        self.placement_role = placement_role
        self.version = _version(view)
        self.attempt = tx.identity if tx is not None else None
        self.mode = (
            MigrationMode.HISTORICAL
            if transient
            or handle._fixed is not None
            or handle._unit.closed
            or handle._storage._session.stale
            else MigrationMode.LIVE
        )
        self.results = {}
        self._paths = {}
        self._active = set()
        self._batch = None
        self._accepted_prefixes = {}

    def _path_for(self, actual):
        if actual not in self._paths:
            path = _path(self.authority, actual)
            earlier = set()
            for step in path:
                source = self._verify_epoch(step.source)
                self._verify_epoch(step.target)
                if _graph_binding(step.source, actual) is not None and (
                    set(metadata.heads(source, actual)) - earlier
                ):
                    raise NotAcceptable("migration_dependency_missing")
                earlier.add(step.edge.identity)
            self._paths[actual] = path
        return self._paths[actual]

    def _verify_epoch(self, schema):
        if self.authority is not self.view and schema.anchor == _version(
            self.authority
        ):
            physical = self.authority
        else:
            if not _at_or_before(schema.anchor, self.version):
                raise NotAcceptable("migration_dependency_missing")
            physical = metadata.view_at(self.owner, schema.anchor)
        if tuple(_graph(physical)) != schema.graph:
            raise NotAcceptable("migration_conflict")
        return physical

    def _logical(self, *, positions=True):
        if not self.results:
            return self.tx
        original = self.tx or _Transaction(self.attempt, self.view)
        writes = {}
        promoted = []
        for result in self.results.values():
            writes.update(
                {
                    slot: _DELETED if effect.value is None else effect.value
                    for slot, effect in result.writes.items()
                }
            )
            promoted.extend(_movable(result))
        candidate = replace(original, edits=_frozen({**original.edits, **writes}))
        return map_order.track(original, candidate, writes, promoted=promoted) if positions else candidate

    def _pending_path(self, record, actual):
        if record in self.results or self.tx is not None and record in self.tx.created:
            return ()
        return _suffixed(
            self.owner, self.view, self.tx, record, actual, self._path_for(actual)
        )

    def access(self, record, *, explicit=False):
        actual = _identity(self.view, record, self.tx)
        if actual is _ABSENT:
            raise NotThere("instance")
        path = self._pending_path(record, actual)
        if not path:
            return False
        implicit = False
        if self.mode is MigrationMode.LIVE:
            reject_migration_reentry()
            if self.handle._storage._session.read_only:
                raise NotAllowed("migration_requires_write")
            scripts = [
                step.edge.proposal.script
                for step in path
                if step.edge.proposal.script is not None
            ]
            if scripts and self.runner is None:
                raise NotAllowed("migration_runner_unavailable")
            if self.attempt is None:
                opened = self.handle._tx
                if opened is not None:
                    if _version(opened.base) != self.version:
                        raise NotAllowed("migration_capture_changed")
                    self.attempt = opened.identity
                else:
                    if explicit:
                        raise NotAllowed("no_transaction")
                    with migration_callback():
                        for expected in dict.fromkeys(
                            script.runtime_manifest for script in scripts
                        ):
                            _runtime_identity(self.runner, expected)
                    self.handle._begin_migration(self.view)
                    self.attempt = self.handle._tx.identity
                    implicit = True
            elif self.handle._tx is None or self.handle._tx.identity != self.attempt:
                raise NotAllowed("migration_context_ended")
        try:
            return bool(self._materialize(((record, actual, path),)))
        except BaseException:
            if (
                implicit
                and self.handle._tx is not None
                and self.handle._tx.identity == self.attempt
            ):
                self.handle.rollback()
                self.attempt = None
            raise

    def run(self, concept):
        _require_concept(self.view, concept, self.tx)
        selected, inheritance = {}, {}
        for record in _instances(self.view, self.tx):
            actual = _identity(self.view, record, self.tx)
            if actual not in inheritance:
                inheritance[actual] = _is_a(self.view, actual, concept, self.tx)
            if inheritance[actual]:
                selected[record] = actual
        candidates = (
            (record, selected[record], self._pending_path(record, selected[record]))
            for record in sorted(selected)
        )
        attached = self._materialize(candidates)
        return len(attached.intersection(selected))

    def _materialize(self, candidates, *, attach=True):
        self._batch = {}
        self._prefixes = dict(self._accepted_prefixes)
        self._dependencies = {}
        try:
            for record, actual, path in candidates:
                if path:
                    self._evaluate(record, actual, path)
            while self._dependencies:
                dependency, (kind, pending) = self._dependencies.popitem()
                self._evaluate(dependency, kind, pending)
            attached = (
                self._attach()
                if attach and self._batch and self.mode is MigrationMode.LIVE
                else set()
            )
            self.results.update(self._batch)
            self._accepted_prefixes = self._prefixes
            return attached
        finally:
            self._batch = None
            self._prefixes = None
            self._dependencies = None

    def reader(self, record):
        self.access(record)
        return self.view, self._logical()

    def inspect(self, record, actual, *, positions=True):
        path = self._pending_path(record, actual)
        if path:
            self._materialize(((record, actual, path),), attach=False)
        return self._logical(positions=positions)

    def attach_inspected(self, tx, records, *, defer_positions=False):
        results = [self.results[record] for record in records if record in self.results]
        if not results:
            return tx
        selected = frozenset(records)
        if any(
            dependency in self.results and dependency not in selected
            for result in results
            for dependency, _ in result.dependencies
        ):
            raise NotAcceptable("migration_dependency_missing")
        return _receipt_batch(self.handle, tx, results, self._accepted_prefixes, defer_positions=defer_positions)

    def merge_trial(self, source, record, actual, path, *, projection=None):
        self._batch, self._prefixes, self._dependencies = {}, {}, {}
        try:
            result = self._run(record, actual, path, merge_source=source, projected_source=projection)
            if any(dependency != record for dependency in self._dependencies):
                raise NotAcceptable("migration_dependency_missing")
            return result
        finally:
            self._batch = self._prefixes = self._dependencies = None

    def _evaluate(self, record, actual, path):
        if record in self._batch:
            return self._batch[record]
        if record in self.results:
            return self.results[record]
        if self.mode is MigrationMode.LIVE:
            applied = self.handle._tx.materialized.get((record, path[-1].target.id))
            if applied is not None:
                saved = applied.materialized
                if saved.path != tuple(step.edge.identity for step in path):
                    raise NotAllowed("migration_capture_changed")
                self._check_accepted(saved)
                self._batch[record] = saved
                return saved
        result = self._run(record, actual, path)
        self._batch[record] = result
        return result

    def _receiving_target(self, anchor):
        return _receiving_source(self.owner, self.view, anchor, zero_descendants=True)

    def _run(self, record, actual, path, *, prefix_only=False, merge_source=None, projected_source=None):
        source = (
            _receiving_source(self.owner, self.view, path[0].source.anchor)
            if merge_source is None
            else merge_source
        )
        source_version = _version(source)
        terminal_step = self._path_for(actual)[-1].edge.identity
        if _identity(source, record) != actual:
            raise NotAcceptable("migration_dependency_missing")
        effects, evidence, retained = {}, [], []
        carried = dict(projected_source or {})
        map_outputs = set()
        dependencies = set()
        runtime = None
        for index, step in enumerate(path):
            selector = record, step.edge.identity
            route = tuple(item.edge.identity for item in path[: index + 1])
            prefix = self._prefixes.get(selector)
            if prefix is None and self.mode is MigrationMode.LIVE:
                prefix = self._accepted_prefix(
                    record, actual, step, route, source_version
                )
                if prefix is not None:
                    self._prefixes[selector] = prefix
            if prefix is not None:
                memo = prefix.conversion
                if memo.path != route or memo.source_version != source_version:
                    raise NotAcceptable("migration_conflict")
                effects = dict(memo.writes)
                evidence, retained = list(memo.reads), list(memo.retained)
                dependencies = set(memo.dependencies)
                runtime = memo.runtime
                map_outputs.update(memo.map_outputs)
                continue
            if selector in self._active:
                raise NotAcceptable("migration_cycle")
            old_defs = _graph_binding(step.source, actual)
            new_defs = _graph_binding(step.target, actual)
            if old_defs is None or new_defs is None:
                raise NotAcceptable("migration_dependency_missing")
            if index:
                self._require_tail(
                    source,
                    record,
                    _graph_binding(path[index - 1].target, actual),
                    old_defs,
                )
            old_defs = {prop.name: prop for prop in old_defs.properties}
            new_defs = {prop.name: prop for prop in new_defs.properties}
            inputs = {**carried, **effects} if carried else effects
            previous = {
                slot: _DELETED if effect.value is None else effect.value
                for slot, effect in inputs.items()
            }
            material = _apply_detached(source, source[0][0], {}, previous)
            # A newly created receiver can derive its binding through an
            # ancestor. Invocation ownership always belongs to the receiver.
            binding = _Binding(material, material, step.source, step.target)
            if merge_source is not None:
                reference_view = material, None
            elif step.edge.identity == terminal_step:
                reference_view = self.view, self.tx
            else:
                reference_view = self._receiving_target(step.target.anchor), None
            scan = _Scan(
                _Invocation(
                    step.edge.proposal,
                    step.edge.identity,
                    self.runner,
                    self.owner.database_uuid,
                ),
                binding,
                mode=self.mode,
                transaction=self.attempt if self.mode is MigrationMode.LIVE else None,
                evidence_version=self.version,
                origins={slot: effect.step for slot, effect in inputs.items()},
                resolve_target=partial(self._reference_at, dependencies=dependencies),
                resolve_source=(
                    partial(
                        self._reference_at,
                        epoch=path[index - 1].edge.identity,
                        dependencies=dependencies,
                        source=True,
                    )
                    if index
                    else None
                ),
                receiving_unit=self.view[0][0],
                reference_view=reference_view,
                source_capture=QueryView(source_version),
                prior_positions={slot: effect.placement for slot, effect in inputs.items() if effect.placement},
            )
            self._active.add(selector)
            try:
                converted = scan.trial(record, actual)
            except NotAllowed:
                raise
            except MigrationFailed:
                raise
            except NotAcceptable as error:
                raise MigrationFailed(
                    step.edge.identity,
                    self.view[0][0].identity,
                    record,
                    phase="validate",
                    reason=error.reason,
                ) from error
            finally:
                self._active.remove(selector)
            for issue in converted.issues:
                if issue.blocks:
                    raise MigrationFailed(
                        step.edge.identity,
                        self.view[0][0].identity,
                        record,
                        phase="validate",
                        reason=issue.reason,
                        property=issue.property or None,
                        key=issue.key,
                    )
            effects = {
                slot: effect
                for slot, effect in effects.items()
                if _same_binding(
                    old_defs.get(slot.property_name), new_defs.get(slot.property_name)
                )
            }
            positions = _finish_placements(
                converted, path[:index + 1], source, self.owner.database_uuid, record, new_defs,
                self.placement_role if merge_source is None else "import",
            )
            effects.update(
                {
                    slot: _Effect(
                        new_defs[slot.property_name].identity, value, step.edge.identity,
                        positions.get(slot),
                    )
                    for slot, value in converted.owned.items()
                }
            )
            carried = {
                slot: effect for slot, effect in carried.items()
                if slot not in effects and _same_binding(
                    old_defs.get(slot.property_name), new_defs.get(slot.property_name)
                )
            }
            proposal = step.edge.proposal
            map_outputs.update((prop.identity, prop.name) for prop in new_defs.values()
                if _field(prop, "shape") == "map" and ((proposal.script and (
                    not proposal.output_definitions or prop.identity in proposal.output_definitions))
                    or any(effect.definition == prop.identity for effect in effects.values())))
            evidence.extend(scan.reads)
            retained = [
                row
                for row in scan.reads
                if row.side == "source"
                and any(
                    issue.reason == "validator_failed"
                    and issue.property == row.property
                    and issue.key == row.key
                    for issue in converted.issues
                )
            ]
            if scan.runtime is not None:
                if runtime is not None and runtime != scan.runtime:
                    raise NotAllowed("migration_dependency_changed")
                runtime = scan.runtime
            memo = _Materialized(
                record,
                actual,
                route,
                path[0].source,
                source_version,
                step.target,
                _frozen(effects),
                tuple(evidence),
                tuple(retained),
                runtime,
                captured=self.tx,
                dependencies=frozenset(dependencies),
                terminal_step=terminal_step,
                map_outputs=frozenset(map_outputs),
            )
            self._prefixes[selector] = _Prefix(
                memo, _frozen(converted.values), material
            )
        result = self._prefixes[record, path[-1].edge.identity].conversion
        if prefix_only:
            return result
        final = _graph_binding(path[-1].target, actual)
        visible = _definitions(self.view, actual, self.tx)
        self._require_tail(
            source, record, final, replace(final, properties=tuple(visible.values()))
        )
        return result

    @staticmethod
    def _require_tail(source, record, before, after):
        if not _compatible_tail(before, after):
            raise SchemaChanged("schema_changed")
        names = {prop.name for prop in before.properties}
        for prop in after.properties:
            if prop.name not in names and (
                _raw(source, _slot(record, prop.name)) is not _ABSENT
                or any(_entries(source, record, prop.name))
            ):
                raise SchemaChanged("schema_changed")

    def _reference_at(
        self, identity, actual, scan, *, dependencies, epoch=None, source=False
    ):
        if epoch is None:
            epoch = scan.prepared._migration
        available = self._path_for(actual)
        schema = scan.binding.source_schema if source else scan.binding.target_schema
        limit = next(
            (i + 1 for i, step in enumerate(available) if step.edge.identity == epoch),
            None,
        )
        if limit is None and available:
            expected = _graph_binding(schema, actual)
            limit = next(
                (
                    i + 1
                    for i in reversed(range(len(available)))
                    if _at_or_before(available[i].target.anchor, schema.anchor)
                    and _compatible_tail(
                        _graph_binding(available[i].target, actual), expected
                    )
                ),
                0,
            )
        prefix_view, prefix_tx = (self.view, self.tx) if source else scan.reference_view
        path = _suffixed(
            self.owner, prefix_view, prefix_tx, identity, actual, available[:limit]
        )
        property_values = {}
        owned = {}
        if path:
            full = _suffixed(
                self.owner, self.view, self.tx, identity, actual, available
            )
            dependencies.add((identity, path[-1].target.id))
            if full:
                self._dependencies[identity] = actual, full
            if path == full:
                converted = self._evaluate(identity, actual, path)
            else:
                converted = self._run(identity, actual, path, prefix_only=True)
                if source:
                    prefix = self._prefixes[identity, path[-1].edge.identity]
                    return _Result(
                        prefix.values,
                        {
                            slot: effect.value
                            for slot, effect in converted.writes.items()
                        },
                        borrowed_view=(prefix.physical, None),
                        borrowed_origins={
                            slot: effect.step
                            for slot, effect in converted.writes.items()
                        },
                        positions={slot: effect.placement for slot, effect in converted.writes.items()
                                   if effect.placement},
                    )
            for slot, effect in converted.writes.items():
                owned[slot] = effect.value
                if effect.value is not None:
                    property_values[slot] = effect.value
        else:
            if available and self.tx is not None:
                key = identity, available[-1].target.id
                if key in self.tx.materialized:
                    dependencies.add(key)
            converted = None
        physical, pending = scan.reference_view
        if source:
            physical, pending = self.view, self.tx
            if limit is not None and limit < len(available):
                physical = _receiving_source(
                    self.owner,
                    self.view,
                    available[limit].source.anchor if limit else schema.anchor,
                )
                pending = None
        for name in scan.properties(schema, physical, actual):
            for key in (
                None,
                *(key for key, _ in _entries(physical, identity, name, pending)),
            ):
                slot = _slot(identity, name, key)
                value = _raw(physical, slot, pending)
                if slot not in owned and value is not _ABSENT:
                    property_values[slot] = value
        return _Result(
            property_values,
            owned,
            borrowed_view=(physical, pending),
            borrowed_origins=None
            if converted is None
            else {slot: effect.step for slot, effect in converted.writes.items()},
            positions={} if converted is None else {
                slot: effect.placement for slot, effect in converted.writes.items() if effect.placement
            },
        )

    def _attach(self):
        current = self.handle._writing()
        if current.identity != self.attempt:
            raise NotAllowed("migration_context_ended")
        batch = [
            result
            for result in self._batch.values()
            if (result.record, result.target.id) not in current.materialized
        ]
        for result in batch:
            if not _same_observations(self.view, self.tx, current, result):
                raise NotAllowed("migration_capture_changed")
        if not batch:
            return set()
        self.handle._tx = _receipt_batch(self.handle, current, batch, self._prefixes)
        return {result.record for result in batch}

    def _accepted_prefix(self, record, actual, step, route, source_version):
        target = self._path_for(actual)[-1].target.id
        attached = self.handle._tx.materialized.get((record, target))
        if attached is None:
            return None
        for prefix in attached.prefixes:
            result = prefix.conversion
            if result.target.id == step.target.id:
                if result.path != route or result.source_version != source_version:
                    raise NotAllowed("migration_capture_changed")
                self._check_accepted(result)
                return prefix
        return None

    def _check_accepted(self, result):
        accepted = {
            (memo.record, memo.target.id): memo
            for attached in self.handle._tx.materialized.values()
            for memo in (
                attached.materialized,
                *(item.conversion for item in attached.prefixes),
            )
        }
        captured = {} if self.tx is None else self.tx.materialized
        pending, checked = [result], set()
        while pending:
            item = pending.pop()
            key = item.record, item.target.id
            if key in checked or key in captured:
                continue
            checked.add(key)
            if not _same_observations(self.view, item.captured, self.tx, item):
                raise NotAllowed("migration_capture_changed")
            pending.extend(
                accepted[key] for key in item.dependencies if key in accepted
            )
