"""Immutable publications and captured ancestry; mutable ownership stays in units."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import cached_property
from threading import Lock, RLock
from types import MappingProxyType
from uuid import UUID

from gyldan_core import (
    CaptureGraph,
    CaptureLink,
    CaptureNode,
    DatabaseIdentity,
    HandleEnum,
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
    links: tuple[tuple[HandleEnum, _View], ...]
    created: object
    slots: object
    stores: object
    touches: object
    positions: object = field(default_factory=dict)
    high_water: object = field(default_factory=dict)
    activations: object = field(default_factory=dict)
    binding_links: object = field(default_factory=dict)
    merge_source: _View | None = None

    @property
    def base(self):
        return tuple((node.unit, node.publication) for node in _subviews(
            parent for _, parent in self.links
        ))


@dataclass(frozen=True)
class _Envelope:
    current: _Publication
    history: object


@dataclass(eq=False)
class _Unit:
    identity: str
    label: str
    links: tuple[_Parent, ...]
    envelope: _Envelope
    children: tuple = ()
    closed: bool = False
    writer: object = field(default_factory=Lock)

    @property
    def parents(self):
        return tuple(link.birth.unit for link in self.links)

    @property
    def initial_parent(self):
        return tuple((node.unit, node.publication) for node in _subviews(
            link.birth for link in self.links
        ))


@dataclass(frozen=True)
class _Parent:
    mode: HandleEnum
    birth: _View
    closed: frozenset[str]


@dataclass(frozen=True, eq=False)
class _View:
    unit: _Unit
    publication: _Publication
    links: tuple[tuple[HandleEnum, _View], ...]

    @cached_property
    def version(self):
        # Build the whole DAG once. Composing every intermediate Version copies
        # each shared ancestor graph again at every level of a diamond chain.
        resolved, canonical, nodes = {}, {}, []

        def visit(view):
            address = id(view)
            if address not in resolved:
                links = tuple((int(mode is HandleEnum.COW), visit(parent))
                              for mode, parent in view.links)
                key = UUID(view.unit.identity).bytes, view.publication.number, links
                if key not in canonical:
                    canonical[key] = len(nodes)
                    nodes.append(CaptureNode(key[0], key[1], [CaptureLink(*edge) for edge in links]))
                resolved[address] = canonical[key]
            return resolved[address]

        visit(self)
        return Version(CaptureGraph(nodes))

    @cached_property
    def subviews(self):
        return tuple(_subviews((self,)))

    @cached_property
    def layers(self):
        return tuple((node.unit, node.publication) for node in self.subviews)

    def __iter__(self):
        return iter(self.layers)

    def __reversed__(self):
        return reversed(self.layers)

    def __getitem__(self, index):
        if index == 0:
            return self.unit, self.publication
        return self.layers[index]

    def __len__(self):
        return len(self.layers)

    def __eq__(self, other):
        return isinstance(other, _View) and self.version == other.version


def _subviews(roots, *, live_only=False):
    """Visit equivalent captures once, in first-encounter precedence order."""
    stack = list(reversed(tuple(roots)))
    signatures = {}
    canonical = {}
    seen = set()

    def signature(view):
        address = id(view)
        if address not in signatures:
            key = (view.unit, id(view.publication), tuple(
                (mode, signature(parent)) for mode, parent in view.links
            ))
            signatures[address] = canonical.setdefault(key, len(canonical))
        return signatures[address]

    while stack:
        view = stack.pop()
        key = signature(view)
        if key not in seen:
            seen.add(key)
            yield view
            stack.extend(
                parent for mode, parent in reversed(view.links)
                if not live_only or mode is HandleEnum.OVERLAY
            )


def _historical(unit, publication):
    return _View(unit, publication, publication.links)


def _replace_live(view, unit, replace_node, *, zero_descendants=False):
    """Transform the named live subviews while retaining every frozen edge."""
    return _replace_capture(
        view, lambda node: node.unit is unit, replace_node,
        live_only=True, zero_descendants=zero_descendants,
    )


def _replace_occurrence(view, selected, replacement, *, zero_descendants=False):
    """Project one equivalent occurrence set in a detached read."""
    return _replace_capture(
        view, lambda node: node == selected, lambda node: replacement,
        live_only=False, zero_descendants=zero_descendants,
    )


def _replace_capture(view, matches, replace_node, *, live_only, zero_descendants):
    resolved = {}

    def visit(node):
        key = id(node)
        if key not in resolved:
            if matches(node):
                result = replace_node(node)
            else:
                links = tuple((mode, visit(parent) if not live_only or mode is HandleEnum.OVERLAY else parent)
                              for mode, parent in node.links)
                if all(before is after for (_, before), (_, after) in zip(node.links, links, strict=True)):
                    result = node
                else:
                    publication = (node.unit.envelope.history[0] if zero_descendants
                                   else node.publication)
                    result = _View(node.unit, publication, links)
            resolved[key] = result
        return resolved[key]

    return visit(view)


@dataclass(frozen=True)
class _Transaction:
    identity: str
    base: _View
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
    merge_source: _View | None = None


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
    return view.version


def _capture(unit, resolved=None):
    # Caller holds the owner's short registry/publication lock. No transaction
    # holds that lock while application code runs.
    if resolved is None:
        resolved = {}

    def capture(current):
        if current not in resolved:
            resolved[current] = _View(
                current,
                current.envelope.current,
                tuple(
                    (link.mode, link.birth if link.mode is HandleEnum.COW
                     else capture(link.birth.unit))
                    for link in current.links
                ),
            )
        return resolved[current]

    return capture(unit)


def _captured_closed(view):
    """Read closure from live branches and frozen birth snapshots."""
    closed = set()
    for node in _subviews((view,), live_only=True):
        if node.unit.closed:
            closed.add(node.unit.identity)
        for link in node.unit.links:
            if link.mode is HandleEnum.COW:
                closed.update(link.closed)
    return frozenset(closed)


def _within(lower, upper):
    """Compare occurrence bounds by corresponding links in the two graphs."""
    stack = [(lower, upper)]
    checked = set()
    while stack:
        first, last = stack.pop()
        key = id(first), id(last)
        if key in checked:
            continue
        checked.add(key)
        if first.unit is not last.unit or first.publication.number > last.publication.number:
            return False
        for (mode, first_parent), (_, last_parent) in zip(first.links, last.links, strict=True):
            if mode is HandleEnum.COW and first_parent != last_parent:
                return False
            stack.append((first_parent, last_parent))
    return True


def _open_version(owner, version):
    nodes = []
    for node in version.graph.nodes:
        unit = owner.units.get(str(UUID(bytes=node.handle)))
        if unit is None or node.change not in unit.envelope.history:
            raise NotThere("version")
        publication = unit.envelope.history[node.change]
        links = tuple((HandleEnum.COW if edge.mode else HandleEnum.OVERLAY, nodes[edge.target])
                      for edge in node.links)
        if len(links) != len(unit.links):
            raise NotThere("version")
        for (mode, parent), definition, (_, recorded) in zip(
            links, unit.links, publication.links, strict=True
        ):
            if mode is not definition.mode or parent.unit is not definition.birth.unit:
                raise NotThere("version")
            if mode is HandleEnum.COW:
                if parent != definition.birth:
                    raise NotThere("version")
            elif not _within(recorded, parent):
                raise NotThere("version")
        nodes.append(_View(unit, publication, links))
    return nodes[-1]


def _branch(view, identity=None, *, path=None):
    selected = view.version.ancestor(identity, path=path)
    return next(
        node for node in _subviews((view,)) if node.version == selected
    )


def _identity(view, identity, tx=None):
    if tx is not None and identity in tx.created:
        return tx.created[identity]
    for _, pub in view:
        if identity in pub.created:
            return pub.created[identity]
    return _ABSENT


def _observes(node, change, source, number):
    """Prove causal order from recorded observations and local history."""
    pending = [(node.unit, change, node)]
    examined = {}
    while pending:
        unit, bound, occurrence = pending.pop()
        if unit is source and bound >= number:
            return True
        previous = examined.get(unit, -1)
        if bound <= previous:
            continue
        examined[unit] = bound
        for current in range(bound, previous, -1):
            publication = unit.envelope.history.get(current)
            if publication is None:
                publication = occurrence.publication
            predecessors = tuple(parent for _, parent in publication.links)
            if publication.merge_source is not None:
                predecessors += (publication.merge_source,)
            pending.extend(
                (ancestor.unit, ancestor.publication.number, ancestor)
                for ancestor in _subviews(predecessors)
            )
    return False


def _slot_winner(view, slot):
    """Return a winning occurrence and its latest writing event, if present."""
    if not view:
        return None
    local = view.publication.slots.get(slot)
    if local:
        return view, local[-1]
    candidates = {}
    scanned = set()
    for precedence, node in enumerate(view.subviews[1:]):
        publication = node.publication
        if id(publication) in scanned:
            continue
        scanned.add(id(publication))
        events = publication.slots.get(slot)
        if events:
            writing = events[-1]
            found = candidates.get(node.unit)
            if found is None or found[2][0] < writing[0]:
                candidates[node.unit] = (precedence, node, writing)
    for _, node, writing in sorted(candidates.values(), key=lambda candidate: candidate[0]):
        if not any(
            other.unit is not node.unit
            and _observes(other, event[0], node.unit, writing[0])
            for _, other, event in candidates.values()
        ):
            return node, writing
    return None


def _raw(view, slot, tx=None):
    if tx is not None and slot in tx.edits:
        value = tx.edits[slot]
        return _ABSENT if value is _DELETED else value
    winner = _slot_winner(view, slot)
    value = _ABSENT if winner is None else winner[1][1]
    return _ABSENT if value is _DELETED else value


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
