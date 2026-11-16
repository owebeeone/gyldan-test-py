"""Append-ordered immutable histories; no alternate indexing backend."""

from bisect import bisect_left, bisect_right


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
