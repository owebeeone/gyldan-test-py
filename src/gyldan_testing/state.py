"""Immutable publications and captured ancestry; mutable ownership stays in units."""

import os
from dataclasses import dataclass, field
from threading import Lock, RLock
from types import MappingProxyType

from gyldan_core import (
    DatabaseIdentity,
    HandleEnum,
    LayerChange,
    NotAcceptable,
    NotThere,
    Version,
)
from gyldan_core.migrations import TransactionOrigin
from gyldan_core.values import _uuid

_DELETED = object()
_ABSENT = object()


def _frozen(mapping):
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class _Publication:
    number: int
    base: tuple
    created: object
    slots: object
    stores: object
    touches: object
    positions: object = field(default_factory=dict)
    high_water: object = field(default_factory=dict)
    activations: object = field(default_factory=dict)
    binding_links: object = field(default_factory=dict)


@dataclass(frozen=True)
class _Envelope:
    current: _Publication
    history: object


@dataclass(eq=False)
class _Unit:
    identity: str
    label: str
    parents: tuple
    mode: object
    initial_parent: tuple
    envelope: _Envelope
    initial_parent_closed: frozenset[str] = frozenset()
    children: tuple = ()
    closed: bool = False
    writer: object = field(default_factory=Lock)


@dataclass(frozen=True)
class _Transaction:
    identity: str
    base: tuple
    created: object = field(default_factory=dict)
    edits: object = field(default_factory=dict)
    stores: object = field(default_factory=dict)
    revision: int = 0
    origin: TransactionOrigin = TransactionOrigin.EXPLICIT_USER
    materialized: object = field(default_factory=dict)
    owned_writes: frozenset = frozenset()
    migration: object = None
    positions: object = field(default_factory=dict)
    high_water: object = field(default_factory=dict)
    old_epoch_writes: object = field(default_factory=dict)


def _migration_authority(view, tx):
    return view if tx is None or tx.migration is None else tx.migration.authority


class _Owner:
    def __init__(self, ids):
        self.identity = DatabaseIdentity()
        self.ids = ids
        self.units = {}
        self.used = set()
        self.root = None
        self.lock = RLock()
        self.attempts = {}
        self.reserved = set()
        self.database_uuid = None

    def allocate(self):
        with self.lock:
            identity = _uuid(self.ids())
            if identity in self.used or identity in self.reserved:
                raise NotAcceptable("duplicate_id")
            self.used.add(identity)
            return identity


class _Session:
    def __init__(self, owner, *, read_only=False):
        self.owner = owner
        self.pid = os.getpid()
        self.closed = False
        self.stale = False
        self.handles = {}
        self.read_only = read_only


def _version(view):
    return Version(tuple(LayerChange(unit.identity, pub.number) for unit, pub in view))


def _merge_views(views):
    result = []
    seen = {}
    for view in views:
        for unit, pub in view:
            if unit.identity in seen:
                if seen[unit.identity] is not pub:
                    raise NotAcceptable("inconsistent_parent_versions")
                continue
            seen[unit.identity] = pub
            result.append((unit, pub))
    return tuple(result)


def _capture(unit, path=()):
    # Caller holds the owner's short registry/publication lock. No transaction
    # holds that lock while application code runs.
    pub = unit.envelope.current
    if unit.identity in path:
        raise NotAcceptable("handle_cycle")
    if not unit.parents:
        return ((unit, pub),)
    parents = (
        unit.initial_parent
        if unit.mode.value == "cow"
        else _merge_views(
            _capture(parent, path + (unit.identity,)) for parent in unit.parents
        )
    )
    return ((unit, pub),) + parents


def _captured_closed(view):
    """Read closure from the live frontier and the first COW birth snapshot."""
    closed = set()
    for unit, _ in view:
        if unit.closed:
            closed.add(unit.identity)
        if unit.mode is HandleEnum.COW:
            closed.update(unit.initial_parent_closed)
            break
    return frozenset(closed)


def _project(unit, publications, path=()):
    if unit.identity in path:
        raise NotAcceptable("handle_cycle")
    if unit.identity not in publications:
        raise NotThere("version")
    return ((unit, publications[unit.identity]),) + _merge_views(
        _project(parent, publications, path + (unit.identity,))
        for parent in unit.parents
    )


def _identity(view, identity, tx=None):
    if tx is not None and identity in tx.created:
        return tx.created[identity]
    for _, pub in view:
        if identity in pub.created:
            return pub.created[identity]
    return _ABSENT


def _raw(view, slot, tx=None):
    if tx is not None and slot in tx.edits:
        value = tx.edits[slot]
        return _ABSENT if value is _DELETED else value
    for _, pub in view:
        if slot in pub.slots:
            value = pub.slots[slot][-1][1]
            return _ABSENT if value is _DELETED else value
    return _ABSENT


def _slots(view, tx=None):
    seen = set()
    for _, pub in reversed(view):
        for slot in pub.slots:
            if slot not in seen:
                seen.add(slot)
                yield slot
    if tx is not None:
        for slot in tx.edits:
            if slot not in seen:
                yield slot


def _instances(view, tx=None):
    seen = set()
    for _, pub in view:
        for identity in pub.created:
            if identity not in seen:
                seen.add(identity)
                yield identity
    if tx is not None:
        for identity in tx.created:
            if identity not in seen:
                yield identity
