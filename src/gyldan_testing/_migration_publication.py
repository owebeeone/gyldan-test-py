"""Guarded publication through the existing reference-provider writer."""

from contextlib import contextmanager
from dataclasses import dataclass, replace

from gyldan_core import (
    ROOT_CONCEPT_ID,
    ROOT_PROPERTY_CONCEPT_ID,
    NotAcceptable,
    NotAllowed,
    NotThere,
    QueryKey,
    SchemaChanged,
    WriterBusy,
)
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core.migrations import (
    assessment_digest,
    encode_graph,
    encode_version,
    migration_callback,
    proposal_digest,
    read_set_digest,
)
from gyldan_core.values import _uuid

from . import _migration_metadata as metadata
from . import map_order
from ._migration_schema import (
    _apply_detached,
    _binding_candidates,
    _describe_fallback_binding,
    _fallback_conflicts,
    _field,
    _graph,
    _live_ancestors,
    _nearest_definitions,
    _same_binding,
    _target_version,
    _validate_changed_definitions,
    _visible_ancestors,
)
from .migrations import (
    _Assessment,
    _capture_topology,
    _capture_views,
    _manifest_digest,
    _origin_slot,
    _Prepared,
    _publication_head_conflicts,
    _runtime_identity,
)
from .queries import _descriptors
from .schema import _is_a, _slot, _validate_assignment, _validate_topology
from .state import _DELETED, _frozen, _identity, _instances, _replace_live, _slots, _subviews, _version


@dataclass(frozen=True)
class _Seal:
    prepared: _Prepared
    assessment: _Assessment
    authority: tuple
    reserved: tuple
    created: object
    edits: object
    old_inputs: object


def _stale():
    return NotAllowed("migration_token_stale")


def _check_token(handle, tx, expected_attempt, prepared, assessment):
    owner = handle._storage._session.owner
    if (
        _uuid(expected_attempt) != tx.identity
        or tx.migration is not None
        or not isinstance(prepared, _Prepared)
        or handle._migration_prepared.get(id(prepared)) is not prepared
        or prepared._issuer is not handle._migration_issuer
        or prepared._runtime_database is not owner.identity
        or not isinstance(assessment, _Assessment)
        or handle._migration_assessments.get(id(assessment)) is not assessment
        or assessment._prepared is not prepared
        or prepared._runner is not handle._migration_runner
    ):
        raise _stale()
    if not assessment.complete:
        raise NotAllowed("migration_scan_incomplete")
    if (
        not assessment.eligible
        or assessment.blocking_count
        or assessment.proposal_digest != prepared.proposal_digest
        or proposal_digest(prepared.proposal) != prepared.proposal_digest
        or assessment.topology_digest != prepared.topology_digest
        or assessment.versions != prepared.versions
        or read_set_digest(assessment._reads) != assessment.read_set_digest
        or _assessment_digest(assessment) != assessment._digest
    ):
        raise _stale()


def _assessment_digest(assessment):
    return assessment_digest(
        assessment.proposal_digest,
        assessment.topology_digest,
        assessment.runtime_digest,
        assessment.read_set_digest,
        assessment._scans,
        assessment.counts,
        assessment.blocking_count,
        assessment.complete,
        assessment.eligible,
    )


def _expected_manifest(prepared, assessment):
    script = prepared.proposal.script
    if script is not None:
        return script.runtime_manifest
    if assessment.runtime_digest is None:
        return None
    # Even an identity assessment can run an earlier lazy converter.
    sources = {binding.unit.identity: binding.source for binding in prepared._bindings}
    checked = {prepared._migration}
    for row in assessment._reads:
        if row.step in checked:
            continue
        checked.add(row.step)
        script = metadata.transition(sources[row.handle], row.step).proposal.script
        if (
            script is not None
            and _manifest_digest(script.runtime_manifest) == assessment.runtime_digest
        ):
            return script.runtime_manifest
    raise _stale()


def _check_runtime(prepared, assessment):
    manifest = _expected_manifest(prepared, assessment)
    if manifest is None:
        return
    if prepared._runner is None:
        raise NotAllowed("migration_runner_unavailable")
    with migration_callback():
        digest = _runtime_identity(prepared._runner, manifest)
    if assessment.runtime_digest is not None and digest != assessment.runtime_digest:
        raise NotAllowed("migration_runtime_mismatch")


def _capture_publication(handle, *, include_retained=True):
    try:
        return _capture_topology(handle, include_retained=include_retained)
    except NotAcceptable as error:
        raise _stale() from error


def _reservation_ids(scans):
    return tuple(sorted({
        node.unit.identity
        for view, retained in scans.values() if not retained
        for node in _subviews((view,), live_only=True)
    }))


@contextmanager
def _reserve(handle, *, transfer=True, include_retained=True, held_units=()):
    owner = handle._storage._session.owner
    while True:
        with owner.lock:
            _, scans, topology = _capture_publication(
                handle, include_retained=include_retained
            )
            selected = _reservation_ids(scans)
            units = tuple(owner.units[identity] for identity in selected)
        reserved = []
        try:
            for unit in units:
                if unit is handle._unit or unit in held_units:
                    continue
                if not unit.writer.acquire(blocking=False):
                    raise WriterBusy("writer_busy", unit.identity)
                reserved.append(unit)
            with owner.lock:
                _, scans, topology = _capture_publication(
                    handle, include_retained=include_retained
                )
                if _reservation_ids(scans) != selected:
                    continue
            yield tuple(reserved), topology
            if transfer:
                reserved.clear()  # Ownership moved to the successful caller attempt.
            return
        finally:
            for unit in reversed(reserved):
                unit.writer.release()


def _shadowed(view, origin, publishing):
    if origin is None:
        return False
    for unit, _ in view:
        if unit is publishing:
            return False
        if unit.identity == origin[1]:
            return True
    return False


def _observed_change(view, row, publishing, tx, keyed):
    if row.kind in ("existence", "schema"):
        return row.record in tx.created
    if row.kind == "slot":
        slot = _slot(row.record, row.property, row.key)
        if slot not in tx.edits:
            return False
        before, origin = _origin_slot(view, slot)
        after = None if tx.edits[slot] is _DELETED else tx.edits[slot]
        return not _shadowed(view, origin, publishing) and (
            before != after or origin != ["layer", publishing.identity]
        )
    if row.kind in ("keys", "ordered_keys"):
        if row._detached_ordered_binding:
            return False
        for slot, value in keyed.get((row.record, row.property), ()):
            if QueryKey(slot.property_instance_id) in row._private_ordered_keys:
                continue
            before, origin = _origin_slot(view, slot)
            if not _shadowed(view, origin, publishing) and (
                (before is None) != (value is _DELETED)
                or before is not None
                and (origin != ["layer", publishing.identity] or (
                    row.kind == "ordered_keys" and map_order.raw_position(view, slot) != tx.positions.get(slot)
                ))
            ):
                return True
        return False
    raise _stale()


def _check_pending(tx, prepared, assessment, publishing):
    affected = {
        binding.unit.identity: binding
        for binding in prepared._bindings
        if not binding.retained_cow
    }
    owner = affected[publishing.identity]
    new_definitions = (
        owner.target[0][1].created.keys() - owner.source[0][1].created.keys()
    )
    if (
        new_definitions & tx.created.keys()
        or any(
            _is_a(tx.base, actual, prepared.proposal.subject_concept, tx)
            for actual in tx.created.values()
        )
        or any(
            _is_a(
                tx.base,
                attached.materialized.actual,
                prepared.proposal.subject_concept,
                tx,
            )
            for attached in tx.materialized.values()
        )
    ):
        raise _stale()

    try:
        pending = _apply_detached(tx.base, publishing, tx.created, tx.edits)[0][1]
        for binding in affected.values():
            target = _replace_live(
                binding.source, publishing, lambda node: replace(node, publication=pending)
            )
            if encode_graph(_graph(target)) != encode_graph(
                binding.source_schema.graph
            ):
                raise _stale()
    except (NotAcceptable, NotThere) as error:
        raise _stale() from error

    keyed = {}
    for slot, value in tx.edits.items():
        if slot.property_instance_id is not None:
            keyed.setdefault((slot.record_id, slot.property_name), []).append(
                (slot, value)
            )
    for row in assessment._reads:
        binding = affected.get(row.handle)
        if (
            binding is None
            or binding.source_schema.anchor != row.version
            or _observed_change(binding.source, row, publishing, tx, keyed)
        ):
            raise _stale()


def _batch(handle, prepared, assessment, binding_ids):
    subject = prepared.proposal.subject_concept
    publisher = handle._unit.identity
    migration = prepared._migration
    own = next(
        binding for binding in prepared._bindings if binding.unit is handle._unit
    )
    old, projected = own.source[0][1], own.target[0][1]
    created = {
        identity: actual
        for identity, actual in projected.created.items()
        if identity not in old.created
    }
    edits = {
        slot: events[-1][1]
        for slot, events in projected.slots.items()
        if old.slots.get(slot) != events
    }

    def add(identity, actual, fields):
        if identity in created:
            raise NotAcceptable("duplicate_id")
        created[identity] = actual
        edits.update({_slot(identity, name): value for name, value in fields.items()})

    def snapshot(schema, version):
        add(
            schema.id,
            metadata.SCHEMA,
            {
                "format": metadata.text("gyldan.migration_schema.v2"),
                "concept": metadata.reference(subject),
                "view": metadata.text(encode_version(version)),
                "graph": metadata.json_text(encode_graph(schema.graph)),
                "digest": metadata.text(schema.digest.hex()),
            },
        )

    scans = dict(assessment._scans)
    for binding, identity in zip(prepared._bindings, binding_ids, strict=True):
        source, target = binding.source_schema, binding.target_schema
        snapshot(source, source.anchor)
        if not binding.retained_cow:
            snapshot(target, _target_version(target.anchor, publisher))
        receiver = binding.unit.identity
        edits[_slot(migration, "bindings", receiver)] = metadata.reference(identity)
        add(
            identity,
            metadata.BINDING,
            {
                "format": metadata.text("gyldan.migration_binding.v2"),
                "migration": metadata.reference(migration),
                "handle_uuid": metadata.text(receiver),
                "source_schema": metadata.reference(source.id),
                "target_schema": metadata.reference(target.id),
                "source_version": metadata.text(encode_version(source.anchor)),
                "role": metadata.text(
                    "publisher"
                    if receiver == publisher
                    else "cow_retained"
                    if binding.retained_cow
                    else "overlay"
                ),
                "closed": V(binding.unit.closed, T.BOOLEAN),
                "topology_digest": metadata.text(prepared.topology_digest.hex()),
                "scan_digest": metadata.text(scans[receiver].hex()),
            },
        )

    proposal = prepared.proposal
    fields = {
        "format": metadata.text("gyldan.migration.v1"),
        "name": metadata.text(proposal.name),
        "concept": metadata.reference(subject),
        "source_schema": metadata.reference(own.source_schema.id),
        "target_schema": metadata.reference(own.target_schema.id),
        "kind": metadata.text("identity" if proposal.script is None else "python"),
        "input_definitions": metadata.json_text(list(proposal.input_definitions)),
        "output_definitions": metadata.json_text(list(proposal.output_definitions)),
        "validator_policy": metadata.text(proposal.validator_policy.value),
        "assessment_digest": metadata.text(assessment._digest.hex()),
    }
    if (script := proposal.script) is not None:
        fields.update(
            {
                "python_source": metadata.text(script.source),
                "python_class": metadata.text(script.class_name),
                "source_digest": metadata.text(script.source_digest.hex()),
                "runtime_manifest": metadata.text(script.runtime_manifest),
            }
        )
    add(migration, metadata.MIGRATION, fields)
    for dependency in proposal.depends_on:
        edits[_slot(migration, "depends_on", dependency)] = metadata.reference(
            dependency
        )
    edits[_slot(subject, "migration_head")] = metadata.reference(migration)
    return created, edits


def _project(tx, prepared):
    publishing = tx.base[0][0]
    projected = _apply_detached(tx.base, publishing, tx.created, tx.edits)
    publication = projected[0][1]
    for binding in prepared._bindings:
        if binding.retained_cow:
            continue
        target = _replace_live(
            binding.source, publishing, lambda node: replace(node, publication=publication)
        )
        if tuple(
            _fallback_conflicts(
                binding.source, target, prepared.proposal.subject_concept
            )
        ) or encode_graph(_graph(target)) != encode_graph(binding.target_schema.graph):
            raise SchemaChanged("schema_changed")
        if _publication_head_conflicts(
            target, prepared.proposal.subject_concept, prepared._migration
        ):
            raise NotAcceptable("migration_conflict")
    return replace(projected, publication=replace(publication, number=publication.number + 1))


def stage(handle, expected_attempt, prepared, assessment):
    tx = handle._writing()
    _check_token(handle, tx, expected_attempt, prepared, assessment)
    _check_runtime(prepared, assessment)
    if handle._tx is not tx:
        raise _stale()
    owner = handle._storage._session.owner
    with _reserve(handle) as (reserved, topology):
        if topology != prepared._topology or dict(prepared.versions).get(
            handle._unit.identity
        ) != _version(tx.base):
            raise _stale()
        _check_pending(tx, prepared, assessment, handle._unit)
        with owner.lock:
            binding_ids = tuple(_uuid(owner.ids()) for _ in prepared._bindings)
        created, edits = _batch(handle, prepared, assessment, binding_ids)
        if handle._tx is not tx:
            raise _stale()
        candidate = handle._stage(created=created, edits=edits)
        _validate_topology(tx.base, candidate)
        for slot, value in edits.items():
            if value is not _DELETED:
                _validate_assignment(tx.base, slot, value, candidate)
        authority = _project(replace(candidate, created=created, edits=edits), prepared)
        seal = _Seal(
            prepared, assessment, authority, reserved, _frozen(created), _frozen(edits), tx
        )
        staged = replace(candidate, migration=seal)
        with owner.lock:
            if handle._tx is not tx:
                raise _stale()
            if any(
                identity in owner.used or identity in owner.reserved
                for identity in created
            ):
                raise NotAcceptable("duplicate_id")
            owner.reserved.update(created)
            handle._tx = staged


def verify(handle, tx):
    seal = tx.migration
    _check_runtime(seal.prepared, seal.assessment)
    owner = handle._storage._session.owner
    with owner.lock:
        recheck_publication(handle, tx)
    if any(
        tx.created.get(identity) != actual for identity, actual in seal.created.items()
    ) or any(tx.edits.get(slot) != value for slot, value in seal.edits.items()):
        raise SchemaChanged("schema_changed")
    try:
        if tx.old_epoch_writes:
            edits, positions = dict(seal.old_inputs.edits), dict(seal.old_inputs.positions)
            for slot, (value, placement) in tx.old_epoch_writes.items():
                edits[slot] = value
                if placement is None:
                    positions.pop(slot, None)
                else:
                    positions[slot] = placement
            old = replace(seal.old_inputs, edits=_frozen(edits), positions=_frozen(positions))
            _check_pending(old, seal.prepared, seal.assessment, handle._unit)
        _project(tx, seal.prepared)
    except (NotAcceptable, NotThere, NotAllowed) as error:
        raise SchemaChanged("schema_changed") from error


def note_old_epoch(tx, slot):
    if tx.migration is None:
        return tx
    subject = tx.migration.prepared.proposal.subject_concept
    if _is_a(tx.base, _identity(tx.base, slot.record_id, tx), subject, tx):
        return tx
    edits = {**tx.old_epoch_writes, slot: (tx.edits[slot], tx.positions.get(slot))}
    return replace(tx, old_epoch_writes=_frozen(edits))


def _projected_direct_views(tx, views):
    from .storage import _publication_effects

    publisher = tx.base[0][0]
    edits, _ = _publication_effects(map_order.track_unplaced(tx))
    publication = _apply_detached(tx.base, publisher, tx.created, edits)[0][1]
    for source, retained in views.values():
        if not retained:
            yield source, _replace_live(
                source, publisher, lambda node: replace(node, publication=publication)
            )


def _protected_changes(tx, views):
    for source, target in _projected_direct_views(tx, views):
        for actual in _instances(target):
            if _identity(target, actual) != ROOT_CONCEPT_ID:
                continue
            after_heads = frozenset(metadata.heads(target, actual))
            if _identity(source, actual) != ROOT_CONCEPT_ID:
                if len(after_heads) > 1:
                    yield source, target, actual, True
                continue
            before_heads = frozenset(metadata.heads(source, actual))
            if not before_heads and not after_heads:
                continue
            if before_heads != after_heads:
                yield source, target, actual, True
                continue
            before = _descriptors(source, (actual,))[actual]
            after = _descriptors(target, (actual,)).get(actual)
            if before != after or any(_fallback_conflicts(source, target, actual)):
                yield source, target, actual, False


def _edits_fallback_binding(tx):
    definition_fields = {
        "name", "property_type", "shape", "element_type", "value_type", "target_concept"
    }
    for slot in tx.edits:
        kind = tx.created.get(slot.record_id, _identity(tx.base, slot.record_id))
        name = slot.property_name
        if (
            kind == ROOT_CONCEPT_ID and name in ("properties", "extends")
            or kind == ROOT_PROPERTY_CONCEPT_ID and name in definition_fields
        ):
            return True
    return False


def _check_ordinary_fallback(tx, views):
    needs_authority = False
    for source, target in _projected_direct_views(tx, views):
        ancestors = tuple(_live_ancestors(source, target))
        if not ancestors:
            continue
        for concept in sorted(_instances(target)):
            if _identity(target, concept) != ROOT_CONCEPT_ID:
                continue
            try:
                after = _binding_candidates(target, concept)
            except NotAcceptable as error:
                if error.reason != "concept_cycle":
                    raise
                raise NotAcceptable(
                    "migration_conflict",
                    f"migration_conflict: inheritance cycle for concept {concept} "
                    f"in prospective receiver {target.unit.identity}",
                ) from error
            before = (
                _binding_candidates(source, concept)
                if _identity(source, concept) == ROOT_CONCEPT_ID else {}
            )
            for source_parent, target_parent, path in ancestors:
                for actual in _visible_ancestors(target, target_parent, concept):
                    new_parent = _nearest_definitions(target_parent, actual)
                    old_parent = (
                        _nearest_definitions(source_parent, actual)
                        if _identity(source_parent, actual) == ROOT_CONCEPT_ID else {}
                    )
                    for name, receivers in sorted(after.items()):
                        ancestor, previous = new_parent.get(name), old_parent.get(name)
                        ancestor_unchanged = _same_binding(ancestor, previous)
                        prior_receivers = before.get(name, ())
                        if previous is not None and not ancestor_unchanged:
                            needs_authority = True
                        for receiver in receivers:
                            receiver_unchanged = any(_same_binding(receiver, old) for old in prior_receivers)
                            if _same_binding(receiver, ancestor):
                                continue
                            if ancestor is not None and (not ancestor_unchanged or not receiver_unchanged):
                                raise NotAcceptable(
                                    "migration_conflict",
                                    f"migration_conflict: live path {' -> '.join(path)} for concept "
                                    f"{concept} property {name}. Receiver definition "
                                    f"{_describe_fallback_binding(receiver)} differs from ancestor "
                                    f"definition {_describe_fallback_binding(ancestor)}",
                                )
                            if not receiver_unchanged:
                                needs_authority = True
    return needs_authority


def _verify_compatible_tails(tx, views):
    from ._migration_live import _compatible_tail

    for source, target, actual, changed_participation in _protected_changes(tx, views):
        if len(metadata.heads(target, actual)) > 1:
            raise NotAcceptable("migration_conflict")
        if changed_participation and any(
            _identity(source, record) == actual for record in _instances(source)
        ):
            raise SchemaChanged("schema_changed")
        if any(_fallback_conflicts(source, target, actual)):
            raise NotAcceptable("migration_conflict")
        if changed_participation:
            continue
        before = _descriptors(source, (actual,))[actual]
        after = _descriptors(target, (actual,)).get(actual)
        if not _compatible_tail(before, after):
            raise SchemaChanged("schema_changed")
        _validate_changed_definitions((before,), (after,))
        added = {item.name for item in after.properties} - {
            item.name for item in before.properties
        }
        if any(
            slot.property_name in added and _identity(source, slot.record_id) == actual
            for slot in _slots(source)
        ):
            raise SchemaChanged("schema_changed")


def _keeps_created_receipts(tx):
    from ._migration_live import _resolve_binding

    created = [
        attached.materialized
        for attached in tx.materialized.values()
        if attached.materialized.mode == "created"
    ]
    if not created:
        return True
    target = _apply_detached(tx.base, tx.base[0][0], tx.created, tx.edits)
    for receipt in created:
        heads = metadata.heads(target, receipt.actual)
        if len(heads) != 1:
            return False
        step = metadata.transition(target, heads[0])
        if _resolve_binding(target, step).target.id != receipt.target.id:
            return False
    return True


def recheck_publication(handle, tx):
    """Recheck committed definitions while holding the publication lock."""
    if tx.migration is not None:
        _, _, topology = _capture_publication(handle)
        if topology != tx.migration.prepared._topology:
            raise _stale()
    elif _edits_fallback_binding(tx):
        _, views = _capture_views(handle, include_retained=False)
        _check_ordinary_fallback(tx, views)


@contextmanager
def guard_direct_schema(handle, tx, *, held_units=()):
    if tx.migration is not None or (
        ROOT_CONCEPT_ID not in tx.created.values()
        and not any(
            _identity(tx.base, slot.record_id)
            in (ROOT_CONCEPT_ID, ROOT_PROPERTY_CONCEPT_ID)
            for slot in tx.edits
        )
    ):
        yield ()
        return

    owner = handle._storage._session.owner
    with owner.lock:
        _, views = _capture_views(handle, include_retained=False)
    check_fallback = _edits_fallback_binding(tx)
    try:
        structural_guard = check_fallback and _check_ordinary_fallback(tx, views)
    except (NotAcceptable, NotThere):
        structural_guard = True
    try:
        migration_guard = (
            next(_protected_changes(tx, views), None) is not None
            or not _keeps_created_receipts(tx)
        )
    except (NotAcceptable, NotThere):
        migration_guard = True
    if not structural_guard and not migration_guard:
        yield ()
        return

    with _reserve(
        handle, transfer=False, include_retained=False, held_units=held_units
    ) as (reserved, _):
        with owner.lock:
            base, views = _capture_views(handle, include_retained=False)
        try:
            if check_fallback:
                _check_ordinary_fallback(tx, views)
            if migration_guard and _version(base) != _version(tx.base):
                raise SchemaChanged("schema_changed")
            _verify_compatible_tails(tx, views)
            if not _keeps_created_receipts(tx):
                raise SchemaChanged("schema_changed")
        except (NotAcceptable, NotThere) as error:
            if error.reason in {"migration_conflict", "concept_cycle"}:
                raise
            raise SchemaChanged("schema_changed") from error
        yield reserved
