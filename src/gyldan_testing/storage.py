"""Reference storage: private slot edits and one immutable publication per commit."""

import os
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4
from weakref import WeakValueDictionary

from gyldan_core import (
    ROOT_CONCEPT_ID,
    AllKeysEnum,
    Condition,
    Handle,
    HandleEnum,
    LayerChange,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyKey,
    PropertyValue,
    StorageIf,
    TransactionOutcome,
    Version,
    WriterBusy,
)
from gyldan_core import (
    TransactionStatus as Status,
)
from gyldan_core.migrations import (
    TransactionInfo,
    TransactionOrigin,
    reject_migration_reentry,
)
from gyldan_core.values import _key, _text, _uuid, _validate_tree_layout

from . import _migration_metadata as migration_metadata
from . import map_order
from .history import _append, _HistoryCursor, _HistoryEntry, _history_steps
from .schema import (
    _bootstrap,
    _changes_write_validation,
    _get,
    _slot,
    _validate_assignment,
    _validate_topology,
)
from .state import (
    _ABSENT,
    _DELETED,
    _branch,
    _capture,
    _captured_closed,
    _Envelope,
    _frozen,
    _historical,
    _identity,
    _instances,
    _open_version,
    _Owner,
    _Parent,
    _Publication,
    _raw,
    _Session,
    _slots,
    _Transaction,
    _Unit,
    _View,
    _version,
    _within,
)


def _publication_effects(tx):
    """Resolve the exact pending edits and store effects a commit would publish."""
    pub = tx.base.publication

    def changes_value(slot, value):
        if slot in tx.owned_writes:
            return True
        before = _raw(tx.base, slot)
        if value is _DELETED:
            return before is not _ABSENT
        if before != value:
            return True
        address = map_order.collection(slot)
        if slot.property_instance_id is None or map_order.shape(
            map_order.definition(tx.base, address, tx)
        ) != "map":
            return False
        old = map_order.raw_position(tx.base, slot)
        new = tx.positions.get(slot)
        if (old is not None and new is not None and old.authored is None
            and new.incarnation == old.incarnation
            and new.authored == map_order.Placement(old.incarnation)
            and old.incarnation.origin != tx.base.unit.identity
            and map_order.shape(map_order.definition(tx.base, address)) == "map"
        ):
            return map_order.effective_position(tx.base, slot) != new.authored
        return old != new

    edits = {slot: value for slot, value in tx.edits.items() if changes_value(slot, value)}
    stores = {
        key: value for key, value in tx.stores.items()
        if key not in pub.stores or pub.stores[key][-1][1] != value
    }
    if edits or stores or tx.created:
        # Equal local writes still establish causal evidence when another effect
        # commits. An attempt with no effects remains unnumbered.
        for slot, value in tx.edits.items():
            previous = pub.slots.get(slot)
            if value is not _DELETED and previous and previous[-1][1] == value:
                edits[slot] = value
    return edits, stores


class MemoryStorage(StorageIf):
    def __init__(self, *, ids=None, database_id=None):
        reject_migration_reentry()
        self._session = _Session(_Owner(ids or (lambda: str(uuid4()))))
        created, _ = _bootstrap()
        self._session.owner.reserved.update(created)
        self._session.owner.reserved.update(migration_metadata.RESERVED_IDS)
        owner = self._session.owner
        if database_id is None:
            owner.database_uuid = owner.allocate()
        else:
            identity = _uuid(database_id)
            if identity in owner.reserved:
                raise NotAcceptable("duplicate_id")
            owner.used.add(identity)
            owner.database_uuid = identity

    def _close(self):
        session = self._session
        if session.pid != os.getpid() or session.closed:
            return
        if not session.stale:
            for handle in tuple(session.handles.values()):
                if handle._tx is not None:
                    handle._finish(handle._tx, TransactionOutcome(Status.NOT_COMMITTED))
        session.closed = True

    def database_identity(self):
        self._check()
        return self._session.owner.identity

    def database_id(self):
        self._check()
        return self._session.owner.database_uuid

    def is_read_only(self):
        if self._session.pid != os.getpid():
            raise NotAllowed("forked")
        return self._session.read_only

    def close(self):
        reject_migration_reentry()
        if self._session.pid != os.getpid():
            raise NotAllowed("forked")
        self._close()

    def is_closed(self):
        if self._session.pid != os.getpid():
            raise NotAllowed("forked")
        return self._session.closed

    def __del__(self):
        if hasattr(self, "_session"):
            self._close()

    def _check(self, *, mutable=False, opening=False):
        session = self._session
        if session.pid != os.getpid():
            raise NotAllowed("forked")
        if session.closed:
            raise NotAllowed("storage_closed")
        if (mutable or opening) and session.stale:
            raise NotAllowed("stale_after_io_failure")
        if mutable and session.read_only:
            raise NotAllowed("read_only")

    def _handle(self, unit):
        if unit.identity not in self._session.handles:
            self._session.handles[unit.identity] = _Handle(self, unit)
        return self._session.handles[unit.identity]

    def get_handle(self, key):
        self._check(opening=True)
        _text(key, nonempty=True)
        owner = self._session.owner
        with owner.lock:
            if owner.root is None:
                reject_migration_reentry()
                if self._session.read_only:
                    raise NotAllowed("read_only")
                created, slots = _bootstrap()
                identity = owner.database_uuid
                positions, high_water = map_order.bootstrap(identity, slots)
                empty = _frozen({})
                unnumbered = _Publication(0, (), empty, empty, empty, empty)
                pub = _Publication(
                    1,
                    (),
                    _frozen(created),
                    _frozen(slots),
                    empty,
                    empty,
                    positions,
                    high_water,
                )
                unit = _Unit(
                    identity, key, (), _Envelope(pub, _frozen({0: unnumbered, 1: pub}))
                )
                handle = _Handle(self, unit)
                units = dict(owner.units)
                units[identity] = unit
                handles = dict(self._session.handles)
                handles[identity] = handle
                # Install the complete root only after every candidate allocation.
                owner.units = units
                self._session.handles = handles
                owner.root = unit
            if owner.root.label != key:
                raise NotThere("root_name")
            return self._handle(owner.root)

    def transaction_outcome(self, handle_uuid, transaction_uuid):
        self._check()
        _uuid(handle_uuid)
        _uuid(transaction_uuid)
        owner = self._session.owner
        with owner.lock:
            if handle_uuid not in owner.units:
                raise NotThere("handle")
            return owner.attempts.get(
                (handle_uuid, transaction_uuid),
                TransactionOutcome(Status.NOT_COMMITTED),
            )


class _Handle(Handle):
    def __init__(self, storage, unit, fixed=None, *, migration_runner=None):
        self._storage = storage
        self._unit = unit
        self._fixed = fixed
        self._tx = None
        self._snapshot_tx = None
        self._migration_runner = migration_runner
        self._migration_issuer = object()
        self._migration_prepared = WeakValueDictionary()
        self._migration_assessments = WeakValueDictionary()
        self._transient_capture = None
        self._graph_capture = None

    def _check(self, *, mutable=False):
        if mutable:
            reject_migration_reentry()
        self._storage._check(mutable=mutable)
        if mutable and (self._fixed is not None or self._unit.closed):
            raise NotAllowed("fixed" if self._fixed is not None else "handle_closed")

    def _read(self):
        self._check()
        if self._graph_capture is not None:
            return self._graph_capture.view, self._graph_capture.tx
        with self._storage._session.owner.lock:
            if self._tx is not None:
                return self._tx.base, self._tx
            if self._snapshot_tx is not None:
                return self._fixed, self._snapshot_tx
            return self._fixed if self._fixed is not None else _capture(
                self._unit
            ), None

    def _writing(self):
        self._check(mutable=True)
        if self._tx is None:
            raise NotAllowed("no_transaction")
        return self._tx

    def _read_capture(self):
        from ._migration_live import ReadCapture

        if self._graph_capture is not None:
            return self._graph_capture
        view, tx = self._read()
        if (
            self._fixed is None
            and not self._unit.closed
            and not self._storage._session.stale
        ):
            return ReadCapture(self, view, tx)
        capture = self._transient_capture
        if capture is None or capture.version != _version(view) or capture.tx is not tx:
            capture = ReadCapture(self, view, tx)
            self._transient_capture = capture
        return capture

    def _read_record(self, identity):
        return self._read_capture().reader(identity)

    def _stage(self, *, created=None, edits=None, stores=None, move=None, track_positions=True):
        tx = self._writing()
        new_created = dict(tx.created)
        new_edits = dict(tx.edits)
        new_stores = dict(tx.stores)
        new_created.update(created or {})
        new_edits.update(edits or {})
        new_stores.update(stores or {})
        candidate = replace(
            tx,
            created=_frozen(new_created),
            edits=_frozen(new_edits),
            stores=_frozen(new_stores),
            revision=tx.revision + 1,
        )
        return (
            map_order.track(tx, candidate, edits, move=move)
            if edits and track_positions else candidate
        )

    @contextmanager
    def _atomic(self):
        before = self._writing()
        try:
            yield
        except BaseException:
            self._tx = before
            raise

    def _assign(self, identity, name, key, value, *, move=False):
        from ._migration_publication import note_old_epoch

        tx = self._writing()
        slot = _slot(identity, name, key)
        migration_metadata.guard_slot(tx.base, tx, slot)
        self.ensure_migrated(identity)
        tx = self._writing()
        _validate_assignment(tx.base, slot, value, tx)
        if move and slot.property_instance_id is None:
            raise NotAcceptable("no_entry_key")
        candidate = self._stage(edits={slot: value}, move=slot if move else None)
        if name in (
            "extends",
            "properties",
            "name",
            "property_type",
            "required",
            "default",
            "target_concept",
            "validator",
        ):
            _validate_topology(tx.base, candidate)
        self._tx = note_old_epoch(candidate, slot)

    def _remove(self, identity, name, key=None):
        from ._migration_publication import note_old_epoch

        tx = self._writing()
        slot = _slot(identity, name, key)
        migration_metadata.guard_slot(tx.base, tx, slot)
        self.ensure_migrated(identity)
        tx = self._writing()
        if _raw(tx.base, slot, tx) is _ABSENT:
            return
        candidate = self._stage(edits={slot: _DELETED})
        _validate_topology(tx.base, candidate)
        self._tx = note_old_epoch(candidate, slot)

    def get_id(self):
        self._check()
        return self._unit.label

    def get_version(self):
        view, _ = self._read()
        return _version(view)

    def database_identity(self):
        self._check()
        return self._storage.database_identity()

    def in_transaction(self):
        self._check()
        return self._tx is not None and not self._storage._session.stale

    def transaction_info(self):
        if not self.in_transaction():
            return None
        tx = self._tx
        return TransactionInfo(
            tx.identity, tx.origin, _version(tx.base), tx.revision, False
        )

    def set_migration_runner(self, runner):
        reject_migration_reentry()
        self._check()
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        if self._fixed is not None:
            raise NotAllowed("fixed")
        self._migration_runner = runner

    def install_migrations(self):
        migration_metadata.install(self)

    def ensure_migrated(self, instance_id):
        self._writing()
        _uuid(instance_id)
        return self._read_capture().access(instance_id, explicit=True)

    def run_migrations(self, concept_id):
        self._writing()
        _uuid(concept_id)
        return self._read_capture().run(concept_id)

    def prepare_schema_change(self, proposal):
        from .migrations import _prepare

        return _prepare(self, proposal)

    def check_migrations(self, prepared, report):
        from .migrations import _check_migrations

        return _check_migrations(self, prepared, report)

    def stage_schema_change(self, expected_attempt, prepared, assessment):
        from ._migration_publication import stage

        return stage(self, expected_attempt, prepared, assessment)

    def is_fixed(self):
        self._check()
        return self._fixed is not None

    def is_closed(self):
        return self._storage.is_closed() or self._unit.closed

    def concept_is_a(self, concept_id, ancestor_id):
        from .schema import _is_a, _require_concept

        view, tx = self._read()
        _require_concept(view, concept_id, tx)
        _require_concept(view, ancestor_id, tx)
        return _is_a(view, concept_id, ancestor_id, tx)

    def snapshot(self, *, committed=False):
        self._storage._check(opening=True)
        view, tx = self._read()
        result = _Handle(
            self._storage, self._unit, view, migration_runner=self._migration_runner
        )
        result._snapshot_tx = None if committed else tx
        return result

    def describe_instance(self, instance_id):
        from .reading import _describe

        view, tx = self._read()
        return _describe(view, tx, instance_id)

    def schema(self, concept_id):
        from .queries import _descriptors
        from .reading import _schema_view
        from .schema import _require_concept

        view, tx = self._read()
        view = _schema_view(view, tx, concept_id)
        _require_concept(view, concept_id)
        return _descriptors(view, (concept_id,))

    def reading(
        self,
        instance_id,
        property_name,
        key=None,
        *,
        cached=None,
        entries=False,
        entry_order="canonical",
        committed=False,
    ):
        from .reading import _reading

        return _reading(
            self,
            instance_id,
            property_name,
            key,
            cached=cached,
            entries=entries,
            entry_order=entry_order,
            committed=committed,
        )

    def get_instance(self, instance_id):
        from .model import _Instance

        _uuid(instance_id)
        self._read_record(instance_id)
        return _Instance(self, instance_id)

    def get_concept(self, concept_name):
        _text(concept_name)
        view, tx = self._read()
        for identity in _instances(view, tx):
            if _identity(view, identity, tx) == ROOT_CONCEPT_ID:
                name = _get(view, identity, "name", tx)
                if name is not _ABSENT and name.value == concept_name:
                    from .model import _Instance

                    return _Instance(self, identity)
        raise NotThere("concept")

    def get_concept_instance(self, concept_name, instance_id, *, include_derived=False):
        from .schema import _is_a

        if type(include_derived) is not bool:
            raise NotAcceptable("invalid_lookup_options")
        _text(concept_name)
        _uuid(instance_id)
        view, tx = self._read()
        concept = next(
            (
                i
                for i in _instances(view, tx)
                if _identity(view, i, tx) == ROOT_CONCEPT_ID
                and (name := _get(view, i, "name", tx)) is not _ABSENT
                and name.value == concept_name
            ),
            _ABSENT,
        )
        actual = _identity(view, instance_id, tx)
        if (
            concept is _ABSENT
            or actual is _ABSENT
            or not (
                actual == concept
                or include_derived
                and _is_a(view, actual, concept, tx)
            )
        ):
            raise NotThere("concept_instance")
        from .model import _Instance

        self._read_record(instance_id)
        return _Instance(self, instance_id)

    def get_store_property(self, property_name):
        return self.get_keyed_property(property_name, None)

    def get_keyed_property(self, property_name, property_instance_id):
        _text(property_name)
        key = (property_name, _key(property_instance_id))
        view, tx = self._read()
        if tx is not None and key in tx.stores:
            return tx.stores[key]
        # Store properties belong to this unit, never fall through to a parent.
        events = view[0][1].stores.get(key)
        if events is None:
            raise NotThere("store_property")
        return events[-1][1]

    def set_store_property(self, property_name, value):
        self.set_keyed_store_property(property_name, None, value)

    def set_keyed_store_property(self, property_name, key, value):
        _text(property_name)
        if property_name == "migration_applied":
            raise NotAllowed("immutable_migration_metadata")
        if not isinstance(value, PropertyValue):
            raise NotAcceptable("invalid_value")
        tx = self._writing()
        if (
            value.property_type.value == "concept_instance"
            and value.value is not None
            and _identity(tx.base, value.value, tx) is _ABSENT
        ):
            raise NotAcceptable("invisible_reference")
        self._tx = self._stage(stores={(property_name, _key(key)): value})

    def start_transaction(self):
        self._check(mutable=True)
        if self._tx is not None:
            if self._tx.origin is TransactionOrigin.MIGRATION_READ:
                self._tx = replace(self._tx, origin=TransactionOrigin.EXPLICIT_USER)
                return self
            raise NotAllowed("transaction_open")
        unit = self._unit
        if not unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy", unit.identity)
        try:
            self._begin_locked()
        except BaseException:
            unit.writer.release()
            raise
        return self

    def _begin_migration(self, view):
        self._check(mutable=True)
        if self._tx is not None:
            raise NotAllowed("migration_capture_changed")
        unit = self._unit
        if not unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy", unit.identity)
        try:
            self._begin_locked(origin=TransactionOrigin.MIGRATION_READ, expected=view)
        except BaseException:
            unit.writer.release()
            raise

    def _begin_locked(self, *, origin=TransactionOrigin.EXPLICIT_USER, expected=None):
        self._check(mutable=True)
        owner = self._storage._session.owner
        with owner.lock:
            base = _capture(self._unit)
            if expected is not None and _version(base) != _version(expected):
                raise NotAllowed("migration_capture_changed")
            identity = owner.allocate()
            tx = _Transaction(identity, base, origin=origin)
            attempts = dict(owner.attempts)
            attempts[(self._unit.identity, identity)] = TransactionOutcome(
                Status.UNKNOWN
            )
            owner.attempts = attempts
            self._tx = tx

    def _finish(self, tx, outcome, envelope=None):
        owner = self._storage._session.owner
        with owner.lock:
            attempts = dict(owner.attempts)
            attempts[(self._unit.identity, tx.identity)] = outcome
            if tx.migration is not None:
                owner.reserved.difference_update(tx.migration.created)
                if envelope is not None:
                    owner.used.update(tx.migration.created)
            if envelope is not None:
                self._unit.envelope = envelope
            owner.attempts = attempts
            self._tx = None
        self._release_migration_reservations(tx)
        self._unit.writer.release()

    @staticmethod
    def _release_migration_reservations(tx):
        if tx.migration is not None:
            for unit in reversed(tx.migration.reserved):
                unit.writer.release()

    def commit(self):
        return self._commit_guarded()

    def _commit_guarded(self, *, held_units=()):
        from ._migration_publication import guard_direct_schema

        tx = self._writing()
        try:
            with guard_direct_schema(self, tx, held_units=held_units) as schema_units:
                staged_units = tx.migration.reserved if tx.migration is not None else ()
                with map_order.reserve_frontier(
                    self, tx, (*held_units, *schema_units, *staged_units)
                ) as activation_scopes:
                    return self._commit(activation_scopes)
        except OSError:
            # The memory backend has no natural I/O. A private fault fixture can
            # nevertheless exercise the shared failed-session contract here.
            session = self._storage._session
            with session.owner.lock:
                for handle in session.handles.values():
                    if handle._tx is None and handle._fixed is None:
                        handle._fixed = _capture(handle._unit)
                session.stale = True
                if tx.migration is not None:
                    session.owner.reserved.difference_update(tx.migration.created)
            self._release_migration_reservations(tx)
            self._unit.writer.release()
            raise
        except BaseException:
            if self._tx is tx:
                self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))
            raise

    def _commit(self, activation_scopes=()):
        from ._migration_live import final_receipt_edits, refresh_receipts
        from ._migration_publication import recheck_publication, verify

        active = self._writing()
        tx = refresh_receipts(map_order.track_unplaced(active))
        if tx.migration is not None:
            verify(self, tx)
            if self._tx is not active:
                raise NotAllowed("migration_token_stale")
        pub = tx.base[0][1]
        edits, stores = _publication_effects(tx)
        if not edits and not stores and not tx.created:
            self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))
            return pub.number
        _validate_topology(tx.base, tx)
        # A restored schema slot can still have governed a surviving value.
        if edits and any(
            _changes_write_validation(tx.base, slot, tx) for slot in tx.edits
        ):
            for slot, value in edits.items():
                if value is not _DELETED:
                    _validate_assignment(tx.base, slot, value, tx)
        number = pub.number + 1
        slots, store_history, touches, created = (
            dict(pub.slots),
            dict(pub.stores),
            dict(pub.touches),
            dict(pub.created),
        )
        created.update(tx.created)
        for slot, value in edits.items():
            slots[slot] = _append(slots.get(slot, ()), number, value)
        for key, value in stores.items():
            store_history[key] = _append(store_history.get(key, ()), number, value)
        for identity in dict.fromkeys(
            (*tx.created, *(slot.record_id for slot in edits))
        ):
            touches[identity] = touches.get(identity, ()) + (number,)
        positions, high_water = map_order.publish(tx, edits)
        candidate = _Publication(
            number,
            tx.base.links,
            _frozen(created),
            _frozen(slots),
            _frozen(store_history),
            _frozen(touches),
            positions,
            high_water,
            pub.activations,
            map_order.binding_links(tx.base, edits),
            tx.merge_source,
        )
        if activation_scopes:
            candidate = map_order.activate_publication(tx, candidate, activation_scopes)
        if tx.materialized:
            finalized = final_receipt_edits(tx, _historical(self._unit, candidate))
            for slot, value in finalized.items():
                if slot in edits:
                    slots[slot] = _append(pub.slots.get(slot, ()), number, value)
            candidate = replace(candidate, slots=_frozen(slots))
        history = dict(self._unit.envelope.history)
        history[number] = candidate
        envelope = _Envelope(candidate, _frozen(history))
        self._prepare_publication(envelope)
        with self._storage._session.owner.lock:
            recheck_publication(self, replace(tx, edits=edits))
            self._finish(tx, TransactionOutcome(Status.COMMITTED, number), envelope)
        return number

    def _prepare_publication(self, envelope):
        """Private fault-fixture seam; memory publication performs no I/O."""
        return envelope

    def rollback(self):
        tx = self._writing()
        self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))

    def close(self):
        reject_migration_reentry()
        self._check()
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        if self._fixed is not None:
            raise NotAllowed("fixed")
        self._storage._check(mutable=True)
        if not self._unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy", self._unit.identity)
        try:
            with self._storage._session.owner.lock:
                self._unit.closed = True
        finally:
            self._unit.writer.release()

    def at(self, version):
        self._storage._check(opening=True)
        captured = self._fixed if self._fixed is not None else self._tx.base if self._tx is not None else None
        if self._fixed is not None:
            limit = self._fixed[0][1].number
        elif self._tx is not None:
            limit = self._tx.base[0][1].number
        else:
            limit = self._unit.envelope.current.number
        if type(version) is int:
            if not 0 <= version <= limit:
                raise NotThere("change")
            pub = self._unit.envelope.history[version]
            fixed = _historical(self._unit, pub)
            if captured is not None and not _within(fixed, captured):
                raise NotThere("change")
        elif isinstance(version, Version):
            owner = self._storage._session.owner
            with owner.lock:
                fixed = _open_version(owner, version)
                if (fixed.unit is not self._unit or fixed.publication.number > limit
                    or (captured is not None and not _within(fixed, captured))):
                    raise NotThere("version")
        else:
            raise NotAcceptable("invalid_version")
        return _Handle(
            self._storage, self._unit, fixed, migration_runner=self._migration_runner
        )

    def record_at(self, instance_id, version):
        return self.at(version).get_instance(instance_id)

    def get_parent_ids(self):
        self._check()
        return tuple(parent.identity for parent in self._unit.parents)

    def ancestor(self, id=None, *, path=None):
        view, _ = self._read()
        branch = _branch(view, id, path=path)
        return _Handle(
            self._storage, branch.unit, branch, migration_runner=self._migration_runner
        )

    def branches(self):
        view, _ = self._read()
        return _version(view).branches()

    def _layer(self, layer_uuid, *, path=None):
        view, _ = self._read()
        if layer_uuid is None and path is None:
            return view.unit, view.publication, view
        selected = _branch(view, layer_uuid, path=path)
        return selected.unit, selected.publication, selected

    def _history_cursor(self, identity, slot, *, layer_uuid, path):
        unit, publication, view = self._layer(layer_uuid, path=path)
        if _identity(view, identity) is _ABSENT:
            raise NotThere("instance")

        def entry(source, capture):
            state = _Handle(
                self._storage, capture.unit, capture, migration_runner=self._migration_runner
            )
            return _HistoryEntry(source, state)

        if layer_uuid is not None or path is not None:
            changes = (publication.touches.get(identity, ()) if slot is None else
                       (number for number, _ in publication.slots.get(slot, ())))
            return _HistoryCursor(
                entry(LayerChange(unit.identity, number), _historical(unit, unit.envelope.history[number]))
                for number in changes
            )

        def state(capture):
            if slot is not None:
                return _raw(capture, slot)
            if _identity(capture, identity) is _ABSENT:
                return _ABSENT
            values = {}
            for property_key in _slots(capture):
                if property_key.record_id == identity:
                    value = _raw(capture, property_key)
                    if value is not _ABSENT:
                        values[property_key] = value
            return values

        entries = []
        emitted = set()
        previous = _ABSENT
        for source, capture in _history_steps(view):
            current = state(capture)
            if current != previous and source not in emitted:
                entries.append(entry(source, capture))
                emitted.add(source)
            previous = current
        return _HistoryCursor(entries)

    def instance_history(self, instance_id, *, layer_uuid=None, path=None):
        return self._history_cursor(_uuid(instance_id), None, layer_uuid=layer_uuid, path=path)

    def property_history(self, property, *, layer_uuid=None, path=None):
        if not isinstance(property, PropertyKey):
            raise NotAcceptable("invalid_selection")
        return self._history_cursor(property.record_id, property, layer_uuid=layer_uuid, path=path)

    def history(self, instance_id, *, layer_uuid=None, path=None):
        _uuid(instance_id)
        unit, pub, view = self._layer(layer_uuid, path=path)
        if _identity(view, instance_id) is _ABSENT:
            raise NotThere("instance")
        return tuple(
            LayerChange(unit.identity, n) for n in pub.touches.get(instance_id, ())
        )

    def last_change_number(self, instance_id, *, layer_uuid=None, path=None):
        changes = self.history(instance_id, layer_uuid=layer_uuid, path=path)
        if not changes:
            raise NotThere("change")
        return changes[-1]

    def previous(self, instance_id, *, layer_uuid=None, path=None):
        _uuid(instance_id)
        unit, captured, view = self._layer(layer_uuid, path=path)
        if _identity(view, instance_id) is _ABSENT:
            raise NotThere("instance")
        changes = captured.touches.get(instance_id, ())
        if len(changes) < 2:
            return None
        pub = unit.envelope.history[changes[-2]]
        return _Handle(
            self._storage,
            unit,
            _historical(unit, pub),
            migration_runner=self._migration_runner,
        ).get_instance(instance_id)

    def _observed_publication(self, change):
        if not isinstance(change, LayerChange):
            raise NotAcceptable("invalid_change")
        view, _ = self._read()
        matches = [node for node in view.subviews if node.unit.identity == change.handle_uuid]
        if not matches:
            raise NotThere("unknown_branch")
        if not any(node.publication.number >= change.change_number for node in matches):
            raise NotThere("change")
        return matches[0].unit.envelope.history[change.change_number]

    def created_instances(self, change):
        pub = self._observed_publication(change)
        # `created` is cumulative for the layer; an instance's first touch is
        # the change that created it.
        return tuple(
            sorted(
                identity
                for identity in pub.created
                if pub.touches.get(identity, (None,))[0] == change.change_number
            )
        )

    def changed_properties(self, change):
        pub = self._observed_publication(change)
        from gyldan_core import QueryKey

        return tuple(
            sorted(
                (
                    slot
                    for slot, events in pub.slots.items()
                    if any(n == change.change_number for n, _ in events)
                ),
                key=lambda s: (
                    s.record_id,
                    s.property_name,
                    QueryKey(s.property_instance_id),
                ),
            )
        )

    def last_property_change(self, property, *, layer_uuid=None, path=None):
        if not isinstance(property, PropertyKey):
            raise NotAcceptable("invalid_selection")
        unit, pub, view = self._layer(layer_uuid, path=path)
        if _identity(view, property.record_id) is _ABSENT:
            raise NotThere("instance")
        events = pub.slots.get(property, ())
        return None if not events else LayerChange(unit.identity, events[-1][0])

    def iterator(self):
        self._check()
        result = []
        seen = set()

        def visit(unit):
            if unit.identity in seen:
                return
            seen.add(unit.identity)
            result.append(self if unit is self._unit else self._storage._handle(unit))
            for child in unit.children:
                visit(child)

        with self._storage._session.owner.lock:
            visit(self._unit)
        return iter(result)

    def iterator_for(self, properties, *, layer_uuid=None, path=None):
        if not isinstance(properties, (set, frozenset)) or any(
            not isinstance(x, PropertyKey) for x in properties
        ):
            raise NotAcceptable("invalid_selection")
        unit, pub, _ = self._layer(layer_uuid, path=path)
        numbers = sorted({n for slot in properties for n, _ in pub.slots.get(slot, ())})
        return iter(
            tuple(
                _Handle(
                    self._storage,
                    unit,
                    _historical(unit, event),
                    migration_runner=self._migration_runner,
                )
                for n in numbers
                for event in (unit.envelope.history[n],)
            )
        )

    def create_handle(
        self, mode=None, *, links=None, parents=(), bplus_node_size=14, radix_node_size=32
    ):
        self._check(mutable=True)
        _validate_tree_layout(bplus_node_size, radix_node_size)
        if (bplus_node_size, radix_node_size) != (14, 32):
            raise NotAllowed("storage_layout_unsupported")
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        if not isinstance(parents, (tuple, list)):
            raise NotAcceptable("invalid_parents")
        if links is None:
            if not isinstance(mode, HandleEnum):
                raise NotAcceptable("invalid_mode")
            links = tuple((parent, mode) for parent in (self, *parents))
        elif mode is not None or parents or not isinstance(links, (tuple, list)) or not links:
            raise NotAcceptable("invalid_parents")
        if any(not isinstance(link, (tuple, list)) or len(link) != 2
               or not isinstance(link[0], _Handle) for link in links):
            raise NotAcceptable("invalid_parents")
        handles = tuple(parent for parent, _ in links)
        if handles[0]._unit is not self._unit:
            raise NotAcceptable("invalid_parent_owner")
        if any(not isinstance(link_mode, HandleEnum) for _, link_mode in links):
            raise NotAcceptable("invalid_mode")
        owner = self._storage._session.owner
        if any(p._storage._session.owner is not owner for p in handles):
            raise NotAcceptable("foreign_parent")
        units = tuple(p._unit for p in handles)
        if len({u.identity for u in units}) != len(units):
            raise NotAcceptable("duplicate_parent")
        for handle in handles:
            handle._check(mutable=True)
            if handle._tx is not None:
                raise NotAllowed("transaction_open")
        acquired = []
        try:
            for unit in sorted(units, key=lambda u: u.identity):
                if not unit.writer.acquire(blocking=False):
                    raise WriterBusy("writer_busy", unit.identity)
                acquired.append(unit)
            with owner.lock:
                for handle in handles:
                    handle._check(mutable=True)
                captured = {}
                base = tuple((link_mode, _capture(parent._unit, captured))
                             for parent, link_mode in links)
                identity = owner.allocate()
                empty = _frozen({})
                pub = _Publication(0, base, empty, empty, empty, empty)
                unit = _Unit(
                    identity,
                    identity,
                    tuple(_Parent(link_mode, view, _captured_closed(view) if link_mode is HandleEnum.COW
                                  else frozenset())
                          for link_mode, view in base),
                    _Envelope(pub, _frozen({0: pub})),
                )
                from ._migration_schema import _check_birth_bindings
                from .schema import _check_birth_acyclic

                candidate = _View(unit, pub, base)
                if len(base) > 1:
                    _check_birth_acyclic(candidate)
                _check_birth_bindings(candidate)
                registry = dict(owner.units)
                registry[identity] = unit
                children = self._unit.children + (unit,)
                handle = _Handle(
                    self._storage, unit, migration_runner=self._migration_runner
                )
                local = dict(self._storage._session.handles)
                local[identity] = handle
                owner.units = registry
                self._storage._session.handles = local
                self._unit.children = children
                return handle
        finally:
            for unit in reversed(acquired):
                unit.writer.release()

    def merge(self, *, parent=None):
        return self.merge_to_parent(AllKeysEnum.ALL, parent=parent)

    def merge_to_parent(self, keys, *, parent=None):
        from .merge import _merge

        return _merge(self, keys, parent=parent)

    def instances_of(self, concept_id):
        return self.find(concept_id, Condition.all_of())

    def find(self, concept_id, condition, *, order=()):
        from .queries import _query

        return _query(self, concept_id, condition, order)

    def _evaluate_graph(self, selection, params):
        from .queries import _evaluate_graph

        return _evaluate_graph(self, selection, params)
