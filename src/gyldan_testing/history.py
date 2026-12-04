"""Append-ordered immutable histories; no alternate indexing backend."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace

from gyldan_core import LayerChange, NotAllowed

from .state import _View, _observes, _subviews, _within


def _append(events, number, value):
    if events and number <= events[-1][0]:
        raise ValueError("history changes must be strictly increasing")
    return events + ((number, value),)


def _seek(events, number, relation):
    index = (
        bisect_left(events, number, key=lambda event: event[0])
        if relation in ("lt", "ge", "eq")
        else bisect_right(events, number, key=lambda event: event[0])
    )
    if relation in ("lt", "le"):
        index -= 1
    if not 0 <= index < len(events):
        return None
    event = events[index]
    return event if relation != "eq" or event[0] == number else None


@dataclass(frozen=True)
class _HistoryEntry:
    source: LayerChange
    state: object


class _HistoryCursor:
    def __init__(self, entries):
        self._entries = tuple(entries)
        self._index = len(self._entries) - 1

    def current(self):
        return self._entries[self._index] if self._index >= 0 else None

    def previous(self):
        if self._index <= 0:
            return False
        self._index -= 1
        return True

    def next(self):
        if self._index + 1 >= len(self._entries):
            return False
        self._index += 1
        return True


def _beginnings(endpoint):
    reduced = {}

    def visit(node):
        key = id(node)
        if key not in reduced:
            reduced[key] = _View(node.unit, node.unit.envelope.history[0], tuple(
                (mode, visit(parent)) for mode, parent in node.links
            ))
        return reduced[key]

    return visit(endpoint)


def _available(current, endpoint):
    """Describe next local publications along the receiver's active frontiers."""
    positions = {}
    candidates = {}

    def visit(view, limit):
        key = id(view), id(limit)
        if key in positions:
            return
        if view == limit:
            positions[key] = None, ()
            return
        unit = view.unit
        revision = view.publication.number
        event = unit.envelope.history[revision + 1] if revision < limit.publication.number else None
        anchors = event.links if event is not None else limit.links
        if revision == 0:
            birth = view.publication.links
            if any(not _within(first, selected)
                   for (_, first), (_, selected) in zip(birth, view.links, strict=True)):
                anchors = birth
                event = None
        blocked = tuple(
            ((mode, branch), bound) for (mode, branch), (_, bound) in
            zip(view.links, anchors, strict=True) if not _within(bound, branch)
        )
        local = event if not blocked else None
        positions[key] = local, blocked
        if local is not None:
            candidates.setdefault((unit, local.number), view)
        for (_, branch), bound in blocked:
            visit(branch, bound)

    visit(current, endpoint)
    return positions, candidates


def _advance(current, endpoint, positions, source):
    updated = {}

    def visit(view, limit):
        key = id(view), id(limit)
        if key not in updated:
            event, blocked = positions[key]
            if event is not None and (view.unit, event.number) == source:
                advanced = replace(view, publication=event)
            elif blocked:
                bounds = {id(parent): bound for (_, parent), bound in blocked}
                advanced = replace(view, links=tuple(
                    (mode, visit(parent, bounds[id(parent)]) if id(parent) in bounds else parent)
                    for mode, parent in view.links
                ))
            else:
                advanced = view
            updated[key] = advanced
        return updated[key]

    return visit(current, endpoint)


def _history_steps(endpoint):
    """Run the branch-local anchors with one causal stream per source handle."""
    bounds = {}
    for node in _subviews((endpoint,)):
        bounds[node.unit] = max(bounds.get(node.unit, 0), node.publication.number)
    consumed = dict.fromkeys(bounds, 0)
    current = _beginnings(endpoint)
    while current != endpoint:
        positions, candidates = _available(current, endpoint)
        for (unit, change), occurrence in candidates.items():
            if change <= consumed[unit]:
                break
            if change == consumed[unit] + 1 and not any(
                other is not unit and consumed[other] < limit
                and _observes(occurrence, change, other, consumed[other] + 1)
                for other, limit in bounds.items()
            ):
                break
        else:
            raise NotAllowed("inconsistent_state")
        current = _advance(current, endpoint, positions, (unit, change))
        consumed[unit] = max(consumed[unit], change)
        yield LayerChange(unit.identity, change), current
