"""Reference storage: private slot edits and one immutable publication per commit."""

import os
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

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
from gyldan_core.values import _key, _text, _uuid

from .history import _append
from .schema import _bootstrap, _get, _slot, _validate_assignment, _validate_topology
from .state import (
    _ABSENT,
    _DELETED,
    _capture,
    _Envelope,
    _frozen,
    _identity,
    _instances,
    _Owner,
    _Publication,
    _raw,
    _Session,
    _Transaction,
    _Unit,
    _version,
)


class MemoryStorage(StorageIf):
    def __init__(self, *, ids=None):
        self._session = _Session(_Owner(ids or (lambda: str(uuid4()))))
        created, _ = _bootstrap()
        self._session.owner.reserved.update(created)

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

    def close(self):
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

    def _check(self, *, mutable=False):
        session = self._session
        if session.pid != os.getpid():
            raise NotAllowed("forked")
        if session.closed:
            raise NotAllowed("storage_closed")
        if mutable and session.stale:
            raise NotAllowed("stale_after_io_failure")

    def _handle(self, unit):
        if unit.identity not in self._session.handles:
            self._session.handles[unit.identity] = _Handle(self, unit)
        return self._session.handles[unit.identity]

    def get_handle(self, key):
        self._check(mutable=True)
        _text(key, nonempty=True)
        owner = self._session.owner
        with owner.lock:
            if owner.root is None:
                created, slots = _bootstrap()
                identity = owner.allocate()
                pub = _Publication(
                    0,
                    (),
                    _frozen(created),
                    _frozen(slots),
                    _frozen({}),
                    _frozen({i: (0,) for i in created}),
                )
                unit = _Unit(
                    identity, key, None, None, (), _Envelope(pub, _frozen({0: pub}))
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
    def __init__(self, storage, unit, fixed=None):
        self._storage = storage
        self._unit = unit
        self._fixed = fixed
        self._tx = None
        self._snapshot_tx = None

    def _check(self, *, mutable=False):
        self._storage._check(mutable=mutable)
        if mutable and (self._fixed is not None or self._unit.closed):
            raise NotAllowed("fixed" if self._fixed is not None else "handle_closed")

    def _read(self):
        self._check()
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

    def _stage(self, *, created=None, edits=None, stores=None):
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
        return candidate

    @contextmanager
    def _atomic(self):
        before = self._writing()
        try:
            yield
        except BaseException:
            self._tx = before
            raise

    def _assign(self, identity, name, key, value):
        tx = self._writing()
        slot = _slot(identity, name, key)
        _validate_assignment(tx.base, slot, value, tx)
        candidate = self._stage(edits={slot: value})
        if name in (
            "extends",
            "properties",
            "name",
            "property_type",
            "required",
            "default",
            "target_concept",
        ):
            _validate_topology(tx.base, candidate)
        self._tx = candidate

    def _remove(self, identity, name, key=None):
        tx = self._writing()
        slot = _slot(identity, name, key)
        if _identity(tx.base, identity, tx) is _ABSENT:
            raise NotThere("instance")
        if _raw(tx.base, slot, tx) is _ABSENT:
            return
        candidate = self._stage(edits={slot: _DELETED})
        _validate_topology(tx.base, candidate)
        self._tx = candidate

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
        self._storage._check(mutable=True)
        view, tx = self._read()
        result = _Handle(self._storage, self._unit, view)
        result._snapshot_tx = None if committed else tx
        return result

    def describe_instance(self, instance_id):
        from .reading import _describe

        view, tx = self._read()
        return _describe(view, tx, instance_id)

    def schema(self, concept_id):
        from .queries import _descriptors
        from .schema import _require_concept

        view, _ = self._read()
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
            committed=committed,
        )

    def get_instance(self, instance_id):
        from .model import _Instance

        _uuid(instance_id)
        view, tx = self._read()
        if _identity(view, instance_id, tx) is _ABSENT:
            raise NotThere("instance")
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

    def get_concept_instance(self, concept_name, instance_id):
        # Exact-concept baseline: derived lookup remains an explicit open decision.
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
        if _identity(view, instance_id, tx) != concept:
            raise NotThere("concept_instance")
        from .model import _Instance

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
        _text(property_name)
        if not isinstance(value, PropertyValue):
            raise NotAcceptable("invalid_value")
        tx = self._writing()
        if (
            value.property_type.value == "concept_instance"
            and value.value is not None
            and _identity(tx.base, value.value, tx) is _ABSENT
        ):
            raise NotAcceptable("invisible_reference")
        self._tx = self._stage(stores={(property_name, _key(None)): value})

    def start_transaction(self):
        self._check(mutable=True)
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        unit = self._unit
        if not unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy")
        try:
            self._begin_locked()
        except BaseException:
            unit.writer.release()
            raise
        return self

    def _begin_locked(self):
        self._check(mutable=True)
        owner = self._storage._session.owner
        with owner.lock:
            identity = owner.allocate()
            tx = _Transaction(identity, _capture(self._unit))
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
            if envelope is not None:
                self._unit.envelope = envelope
            owner.attempts = attempts
            self._tx = None
        self._unit.writer.release()

    def commit(self):
        tx = self._writing()
        try:
            return self._commit()
        except OSError:
            # The memory backend has no natural I/O. A private fault fixture can
            # nevertheless exercise the shared failed-session contract here.
            session = self._storage._session
            with session.owner.lock:
                for handle in session.handles.values():
                    if handle._tx is None and handle._fixed is None:
                        handle._fixed = _capture(handle._unit)
                session.stale = True
            self._unit.writer.release()
            raise
        except BaseException:
            if self._tx is tx:
                self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))
            raise

    def _commit(self):
        tx = self._writing()
        pub = tx.base[0][1]
        edits = {
            k: v
            for k, v in tx.edits.items()
            if (
                _raw(tx.base, k) is not _ABSENT
                if v is _DELETED
                else _raw(tx.base, k) != v
            )
        }
        stores = {
            k: v
            for k, v in tx.stores.items()
            if k not in pub.stores or pub.stores[k][-1][1] != v
        }
        if not edits and not stores and not tx.created:
            self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))
            return pub.number
        _validate_topology(tx.base, tx)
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
        candidate = _Publication(
            number,
            tx.base[1:],
            _frozen(created),
            _frozen(slots),
            _frozen(store_history),
            _frozen(touches),
        )
        history = dict(self._unit.envelope.history)
        history[number] = candidate
        envelope = _Envelope(candidate, _frozen(history))
        self._prepare_publication(envelope)
        self._finish(tx, TransactionOutcome(Status.COMMITTED, number), envelope)
        return number

    def _prepare_publication(self, envelope):
        """Private fault-fixture seam; memory publication performs no I/O."""
        return envelope

    def rollback(self):
        tx = self._writing()
        self._finish(tx, TransactionOutcome(Status.NOT_COMMITTED))

    def close(self):
        self._check()
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        if self._fixed is not None:
            raise NotAllowed("fixed")
        self._storage._check(mutable=True)
        if not self._unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy")
        try:
            with self._storage._session.owner.lock:
                self._unit.closed = True
        finally:
            self._unit.writer.release()

    def at(self, version):
        self._storage._check(mutable=True)
        view, _ = self._read()
        if type(version) is int:
            if not 0 <= version <= view[0][1].number:
                raise NotThere("change")
            pub = self._unit.envelope.history[version]
            fixed = ((self._unit, pub),) + pub.base
        elif isinstance(version, Version):
            if tuple(x.handle_uuid for x in version.layers) != tuple(
                unit.identity for unit, _ in view
            ):
                raise NotThere("version")
            fixed = []
            for pos, (coordinate, (unit, cutoff)) in enumerate(
                zip(version.layers, view)
            ):
                if coordinate.change_number > cutoff.number:
                    raise NotThere("version")
                fixed.append((unit, unit.envelope.history[coordinate.change_number]))
            fixed = tuple(fixed)
            # COW ancestry is fixed at creation, never accepts another parent view.
            for index, (unit, _) in enumerate(fixed):
                if unit.mode is HandleEnum.COW and _version(
                    fixed[index + 1 :]
                ) != _version(unit.initial_parent):
                    raise NotThere("version")
        else:
            raise NotAcceptable("invalid_version")
        return _Handle(self._storage, self._unit, fixed)

    def record_at(self, instance_id, version):
        return self.at(version).get_instance(instance_id)

    def last_change_number(self, instance_id):
        view, tx = self._read()
        if _identity(view, instance_id, tx) is _ABSENT:
            raise NotThere("instance")
        for unit, pub in view:
            if instance_id in pub.touches:
                return LayerChange(unit.identity, pub.touches[instance_id][-1])
        raise NotThere("change")

    def previous(self, instance_id):
        view, _ = self._read()
        self.get_instance(instance_id)
        touches = view[0][1].touches.get(instance_id, ())
        if len(touches) >= 2:
            return self.record_at(instance_id, touches[-2])
        if any(instance_id in pub.touches for _, pub in view[1:]):
            raise NotAllowed("unsettled_cross_layer_history")
        return None

    def iterator(self):
        self._check()
        result = []

        def visit(unit):
            result.append(self if unit is self._unit else self._storage._handle(unit))
            for child in unit.children:
                visit(child)

        with self._storage._session.owner.lock:
            visit(self._unit)
        return iter(result)

    def iterator_for(self, properties):
        if not isinstance(properties, (set, frozenset)) or any(
            not isinstance(x, PropertyKey) for x in properties
        ):
            raise NotAcceptable("invalid_selection")
        view, _ = self._read()
        if any(slot in pub.slots for _, pub in view[1:] for slot in properties):
            raise NotAllowed("unsettled_cross_layer_history")
        numbers = sorted(
            {n for slot in properties for n, _ in view[0][1].slots.get(slot, ())}
        )
        return iter(tuple(self.at(n) for n in numbers))

    def create_handle(self, mode):
        self._check(mutable=True)
        if self._tx is not None:
            raise NotAllowed("transaction_open")
        if not isinstance(mode, HandleEnum):
            raise NotAcceptable("invalid_mode")
        owner = self._storage._session.owner
        if not self._unit.writer.acquire(blocking=False):
            raise WriterBusy("writer_busy")
        try:
            with owner.lock:
                base = _capture(self._unit)
                identity = owner.allocate()
                empty = _frozen({})
                pub = _Publication(0, base, empty, empty, empty, empty)
                unit = _Unit(
                    identity,
                    identity,
                    self._unit,
                    mode,
                    base,
                    _Envelope(pub, _frozen({0: pub})),
                )
                units = dict(owner.units)
                units[identity] = unit
                children = self._unit.children + (unit,)
                handle = _Handle(self._storage, unit)
                handles = dict(self._storage._session.handles)
                handles[identity] = handle
                owner.units = units
                self._storage._session.handles = handles
                self._unit.children = children
                return handle
        finally:
            self._unit.writer.release()

    def merge(self):
        return self.merge_to_parent(AllKeysEnum.ALL)

    def merge_to_parent(self, keys):
        from .merge import _merge

        return _merge(self, keys)

    def instances_of(self, concept_id):
        return self.find(concept_id, Condition.all_of())

    def find(self, concept_id, condition):
        from .queries import _query

        return _query(self, concept_id, condition)
