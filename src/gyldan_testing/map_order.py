"""Placement for reference keyed effects and immutable map captures."""

from contextlib import contextmanager
from dataclasses import dataclass, replace

from gyldan_core import (
    ROOT_CONCEPT_ID,
    ROOT_PROPERTY_CONCEPT_ID,
    HandleEnum,
    NotAcceptable,
    NotAllowed,
    PropertyType,
    QueryKey,
    SchemaChanged,
    WriterBusy,
)

from .history import _append
from .schema import _definitions, _entries, _parents, _slot
from .state import (
    _ABSENT,
    _DELETED,
    _frozen,
    _historical,
    _identity,
    _instances,
    _raw,
    _replace_live,
    _slot_winner,
    _slots,
    _subviews,
    _within,
)


@dataclass(frozen=True, order=True)
class Token:
    rank: int
    origin: str


@dataclass(frozen=True)
class Placement:
    token: Token
    recipe: bytes | None = None


@dataclass(frozen=True)
class KeyedPlacement:
    incarnation: Token
    authored: Placement | None = None


@dataclass(frozen=True)
class Activation:
    owner: str
    change: int
    before: object
    binding: tuple
    positions: object


@dataclass(frozen=True, eq=False)
class ContinuedLink:
    source: tuple
    predecessor: tuple


def collection(slot):
    return slot.record_id, slot.property_name


def definition(view, address, tx=None):
    identity, name = address
    actual = _identity(view, identity, tx)
    return None if actual is _ABSENT else _definitions(view, actual, tx).get(name)


def shape(binding):
    value = None if binding is None else dict(binding.metadata).get("shape")
    return None if value is None else value.value


def raw_position(view, slot, tx=None):
    if tx is not None and slot in tx.edits:
        return tx.positions.get(slot)
    winner = _slot_winner(view, slot)
    return None if winner is None else winner[0].publication.positions.get(slot)


def high_water(view, address, staged):
    return max(
        staged.get(address, 0), *(pub.high_water.get(address, 0) for _, pub in view)
    )


def allocate(view, address, staged):
    rank = high_water(view, address, staged) + 1
    if rank >= 1 << 64:
        raise NotAllowed("number_exhausted")
    staged[address] = rank
    return Token(rank, view[0][0].identity)


def track(before, candidate, edits, *, move=None, transferred=None, promoted=()):
    positions = dict(before.positions)
    staged = dict(before.high_water)
    view = before.base
    transferred = transferred or {}
    moving = dict(promoted)
    for slot, copied in transferred.items():
        address = collection(slot)
        staged[address] = max(high_water(view, address, staged), copied.token.rank)
    for slot, value in edits.items():
        if slot.property_instance_id is None:
            continue
        if value is _DELETED:
            positions.pop(slot, None)
            continue
        if slot in moving:
            continue
        address = collection(slot)
        bound = definition(view, address, candidate)
        is_map = shape(bound) == "map"
        previous = raw_position(view, slot, before)
        if move == slot and (not is_map or previous is None):
            raise NotAcceptable("wrong_value_kind")
        if copied := transferred.get(slot):
            receiving = None
            if (
                previous is not None
                and shape(definition(view, address, before)) == "map"
            ):
                receiving = effective_position(view, slot, before)
            if is_map and receiving != copied:
                positions[slot] = KeyedPlacement(
                    allocate(view, address, staged), copied
                )
                continue
        if previous is None and not is_map:
            previous = raw_position(view, slot)
        if previous is None or move == slot:
            token = allocate(view, address, staged)
            previous = KeyedPlacement(token, Placement(token) if is_map else None)
        if (is_map and previous.authored is None
                and previous.incarnation.origin != view[0][0].identity
                and shape(definition(view, address, before)) == "map"):
            effective = effective_position(view, slot, before)
            if effective == Placement(previous.incarnation):
                previous = KeyedPlacement(previous.incarnation, effective)
        if previous.authored is None and shape(bound) == "list":
            original = definition(view, address)
            if shape(original) == "map" and original.identity == bound.identity:
                previous = KeyedPlacement(
                    previous.incarnation, Placement(previous.incarnation)
                )
        positions[slot] = previous
    retained = {}
    initialized = set()
    for slot, recipe in promoted:
        address = collection(slot)
        if address not in initialized:
            initialized.add(address)
            if _binding(view, address, candidate) != _binding(view, address):
                count = sum(
                    _slot(*address, key) not in moving
                    for key, _ in _entries(view, *address, candidate)
                )
                rank = high_water(view, address, staged) + count
                if rank >= 1 << 64:
                    raise NotAllowed("number_exhausted")
                staged[address] = rank
        prior = raw_position(view, slot, before)
        effective = None
        if prior and shape(definition(view, address, before)) == "map":
            effective = effective_position(view, slot, before)
        last = retained.get(address)
        if (
            effective
            and effective.recipe == recipe
            and (address not in retained or last and last < effective.token)
        ):
            positions[slot] = prior
            retained[address] = effective.token
            continue
        retained[address] = None
        token = allocate(view, address, staged)
        positions[slot] = KeyedPlacement(token, Placement(token, recipe))
    return replace(candidate, positions=_frozen(positions), high_water=_frozen(staged))


def track_unplaced(tx, transfers=None):
    missing = {
        slot: value
        for slot, value in tx.edits.items()
        if value is not _DELETED
        and slot.property_instance_id is not None
        and slot not in tx.positions
    }
    if not missing:
        return tx
    before = replace(
        tx,
        edits={slot: value for slot, value in tx.edits.items() if slot not in missing},
    )
    transfers = {slot: pair for slot, pair in (transfers or {}).items() if slot in missing}
    return track(before, tx, missing, transferred=transfers)


def bootstrap(origin, slots):
    positions, counters = {}, {}
    for slot in slots:
        if slot.property_instance_id is not None:
            address = collection(slot)
            rank = counters.get(address, 0) + 1
            counters[address] = rank
            token = Token(rank, origin)
            positions[slot] = KeyedPlacement(token, Placement(token))
    return _frozen(positions), _frozen(counters)


def _link_continuation(view, slot, value):
    if (slot.property_instance_id is not None and slot.property_name in ("properties", "extends")
        and value is not _DELETED and value.property_type is PropertyType.CONCEPT_INSTANCE
        and value.value is not None and _identity(view, slot.record_id) == ROOT_CONCEPT_ID
        and _raw(view, slot) == value
    ):
        _, origin, run = _source(view, slot)
        if origin != view[0][0].identity:
            return ContinuedLink((origin, run), view)
    return None


def binding_links(view, edits):
    pub = view[0][1]
    links = dict(pub.binding_links)
    for slot, value in edits.items():
        history = pub.slots.get(slot, ())
        if history and history[-1][1] == value:
            continue
        links.pop(slot, None)
        if continued := _link_continuation(view, slot, value):
            links[slot] = continued
    return _frozen(links)


def _slot_run(view, slot, tx=None):
    if tx is not None and slot in tx.edits:
        value = tx.edits[slot]
        history = view.publication.slots.get(slot)
        if not history or history[-1][1] != value:
            return (view.unit.identity, view.publication.number + 1,
                    _link_continuation(tx.base, slot, value))
    winner = _slot_winner(view, slot)
    if winner is None:
        raise NotAllowed("inconsistent_state")
    node, (start, value) = winner
    for change, prior in reversed(node.publication.slots[slot][:-1]):
        if prior != value:
            break
        start = change
    return node.unit.identity, start, node.publication.binding_links.get(slot)


def _source(view, slot, tx=None):
    owner, start, continued = _slot_run(view, slot, tx)
    return (slot, *continued.source) if continued else (slot, owner, start)


def _route(view, actual, name, identity, tx):
    slot = _slot(actual, "properties", name)
    own = _raw(view, slot, tx)
    if own is not _ABSENT and own.value == identity:
        return (slot,)
    for parent in sorted(_parents(view, actual, tx)):
        parent_definition = _definitions(view, parent, tx).get(name)
        if parent_definition is not None and parent_definition.identity == identity:
            return (_slot(actual, "extends", parent),) + _route(
                view, parent, name, identity, tx
            )
    raise NotAllowed("inconsistent_state")


def _binding(view, address, tx=None):
    actual = _identity(view, address[0], tx)
    if actual is _ABSENT:
        return None
    return _concept_binding(view, actual, address[1], definition(view, address, tx), tx)


def _concept_binding(view, actual, name, bound, tx=None):
    if shape(bound) != "map":
        return None
    identity = bound.identity
    proof = (*_route(view, actual, name, identity, tx), _slot(identity, "shape"))
    interpretation = (
        bound.property_type,
        dict(bound.metadata).get("value_type"),
        dict(bound.metadata).get("target_concept"),
    )
    return (
        actual,
        identity,
        interpretation,
        tuple(_source(view, slot, tx) for slot in proof),
    )


def _scopes(view):
    return _subviews((view,))


def _covers(new, old):
    before = _highest_changes(new.before)
    return before.get(old.owner, -1) >= old.change and _within(old.before, new.before)


def _highest_changes(view):
    changes = {}
    for unit, publication in view:
        changes[unit.identity] = max(changes.get(unit.identity, 0), publication.number)
    return changes


def _contains_capture(selected, required):
    return _within(required, selected)


def _retained_raw_before_activation(view, lower, slot, raw, binding, activation):
    if binding == activation.binding:
        return None
    fallback = Placement(raw.incarnation)
    if raw.authored is not None and raw.authored != fallback:
        return None
    prefix = []
    current = view
    while current is not lower and len(current.links) == 1:
        prefix.append(current)
        current = current.links[0][1]
    if current is not lower or not prefix:
        return None
    earlier = activation.before
    if not _within(earlier, lower):
        return None
    cut = _highest_changes(earlier)
    address = collection(slot)
    old_raw = raw_position(earlier, slot)
    if (shape(definition(earlier, address)) != "list" or old_raw is None
        or old_raw.incarnation != raw.incarnation or old_raw.authored is not None
    ):
        return None

    def within_cut(capture):
        return all(unit.identity not in cut or pub.number <= cut[unit.identity]
                   for unit, pub in capture)

    if any(not within_cut(node.unit.initial_parent) for node in prefix):
        return None
    higher = {node.unit.identity: (node.unit, node.publication) for node in prefix}
    upper_source = False
    for _, owner, number in binding[3]:
        if owner in higher:
            unit, current = higher[owner]
            if number > current.number:
                return None
            publication = unit.envelope.history.get(number)
            if publication is None:
                raise NotAllowed("inconsistent_state")
            if not within_cut(publication.base):
                return None
            upper_source = True
        elif owner in cut and number > cut[owner]:
            return None
    if not upper_source:
        return None
    before = earlier
    for node in reversed(prefix):
        before = replace(node, links=((node.links[0][0], before),))
    prior = raw_position(before, slot)
    if (_binding(before, address) == binding and prior is not None
        and prior.incarnation == raw.incarnation and effective_position(before, slot) == fallback
    ):
        return fallback
    return None


def _activation_for_capture(unit, publication, scope, address, binding, predecessors):
    identity = scope[0][0].identity
    through = publication.number
    while publication is not None:
        candidate = publication.activations.get((identity, address))
        if candidate is None:
            return None
        if candidate.owner != unit.identity or not 0 < candidate.change <= through:
            raise NotAllowed("inconsistent_state")
        if _within(candidate.before, scope):
            return candidate
        if candidate.binding == binding and unit is not scope[0][0]:
            predecessors.append((unit, candidate.before))
        through = candidate.change - 1
        publication = unit.envelope.history.get(through)
        if publication is None:
            raise NotAllowed("inconsistent_state")
    return None


def _activation_predecessor(view, publisher, before):
    selected = next((node for node in _subviews((view,), live_only=True)
                     if node.unit is publisher), None)
    earlier = next((node for node in _subviews((before,), live_only=True)
                    if node.unit is publisher), None)
    if selected is None or earlier is None or earlier == selected or not _within(earlier, selected):
        return None
    cut = _highest_changes(earlier)

    def fits_cut(coordinates):
        return all(unit.identity not in cut or root.number <= cut[unit.identity]
                   for unit, root in coordinates)

    for unit, root in view:
        if unit.identity not in cut and (not fits_cut(root.base) or not fits_cut(unit.initial_parent)):
            return None
    return _replace_live(view, publisher, lambda _: earlier)


def _recorded_position(view, slot, raw, tx, planned=None):
    address = collection(slot)
    active = _binding(view, address, tx)
    predecessors = []
    for scope in _scopes(view):
        scoped_tx = tx if scope[0][0] is view[0][0] else None
        binding = _binding(scope, address, scoped_tx)
        if active is None or binding is None or active[1:3] != binding[1:3]:
            continue
        position = raw_position(scope, slot, scoped_tx)
        if position is None or position.incarnation != raw.incarnation:
            continue
        latest = None
        for unit, publication in scope:
            candidate = _activation_for_capture(unit, publication, scope, address, binding, predecessors)
            if candidate is None or candidate.binding != binding:
                continue
            if latest is None or _covers(candidate, latest):
                latest = candidate
            elif not _covers(latest, candidate):
                raise NotAllowed("inconsistent_state")
        if latest is not None and slot in latest.positions:
            incarnation, placement = latest.positions[slot]
            if incarnation == raw.incarnation:
                if scope[0][0] is not view[0][0] and planned != (latest.owner, latest.change):
                    retained = _retained_raw_before_activation(view, scope, slot, raw, active, latest)
                    if retained is not None:
                        return retained
                return placement
        takeover = None
        for link, _, _ in binding[3]:
            owner, start, continued = _slot_run(scope, link, scoped_tx)
            if owner == scope[0][0].identity and continued and (not takeover or start > takeover[0]):
                takeover = start, continued
        if takeover:
            lower = next((parent for parent in _scopes(scope) if parent[0][0] is not scope[0][0]), None)
            below = raw_position(lower, slot) if lower else None
            if below and below.incarnation == raw.incarnation and _binding(lower, address) == binding:
                continue
            predecessor = takeover[1].predecessor
            if _contains_capture(scope, predecessor) and _binding(predecessor, address) == binding:
                previous = raw_position(predecessor, slot)
                if previous and previous.incarnation == raw.incarnation:
                    retained = _recorded_position(predecessor, slot, raw, None)
                    if retained:
                        return retained
    for publisher, before in predecessors:
        earlier = _activation_predecessor(view, publisher, before)
        if earlier is not None and _binding(earlier, address) == active:
            previous = raw_position(earlier, slot)
            if previous and previous.incarnation == raw.incarnation:
                retained = _recorded_position(earlier, slot, previous, None)
                if retained:
                    return retained
    return None


def _retained_lower_activation(view, slot, raw):
    address = collection(slot)
    active = _binding(view, address)
    for scope in _scopes(view):
        head, selected = scope[0]
        if head is view[0][0]:
            continue
        lower = _binding(scope, address)
        position = raw_position(scope, slot)
        if ((lower is not None and lower[1:3] == active[1:3])
            or position is None or position.incarnation != raw.incarnation
            or not any((head.identity, address) in root.activations for _, root in scope)
        ):
            continue
        lower_units = {unit for unit, _ in scope}
        floor = max((
            anchored.number
            for unit, root in view if unit not in lower_units
            for ancestor, anchored in (*root.base, *unit.initial_parent)
            if ancestor is head
        ), default=0)
        for number in range(selected.number, floor - 1, -1):
            root = head.envelope.history.get(number)
            if root is None:
                raise NotAllowed("inconsistent_state")
            earlier = _activation_predecessor(view, head, _historical(head, root))
            if earlier is None or _binding(earlier, address) != active:
                continue
            old_position = raw_position(earlier, slot)
            if old_position is None or old_position.incarnation != raw.incarnation:
                continue
            old_lower = next(node for node in _scopes(earlier) if node.unit is head)
            old_binding = _binding(old_lower, address)
            if old_binding is not None and old_binding[1:3] == active[1:3]:
                retained = _recorded_position(earlier, slot, old_position, None)
                if retained is not None:
                    return retained
    return None


def _authored_as_non_map(owner_view, slot, raw):
    owner, publication = owner_view[0]
    birth = None
    while publication is not None:
        position = publication.positions.get(slot)
        if position is None or position.incarnation != raw.incarnation:
            break
        if position.authored is not None:
            return False
        birth = publication
        if publication.number == 0:
            break
        publication = owner.envelope.history.get(publication.number - 1)
        if publication is None:
            raise NotAllowed("inconsistent_state")
    if birth is None:
        return False
    capture = _historical(owner, birth)
    if not _contains_capture(owner_view, capture) or shape(definition(capture, collection(slot))) == "map":
        return False
    if raw.incarnation.origin == owner.identity:
        return True
    if not birth.number:
        return False
    previous = owner.envelope.history.get(birth.number - 1)
    if previous is None:
        raise NotAllowed("inconsistent_state")
    predecessor = replace(capture, publication=previous)
    if raw_position(predecessor, slot) != raw:
        return False
    winner = _slot_winner(predecessor, slot)
    if winner is not None and winner[0].unit is not owner:
        return _authored_as_non_map(winner[0], slot, raw)
    return False


def _resolved_position(view, slot, tx=None, *, pending_activation=None, planned=None):
    raw = raw_position(view, slot, tx)
    if raw is None:
        raise NotAllowed("inconsistent_state")
    if pending_activation is not None and slot in pending_activation:
        incarnation, placement = pending_activation[slot]
        if incarnation == raw.incarnation:
            return placement
    if recorded := _recorded_position(view, slot, raw, tx, planned):
        return recorded
    if tx is None and planned is None and len(view) > 1:
        if retained := _retained_lower_activation(view, slot, raw):
            return retained
    if raw.authored is not None:
        return raw.authored
    # A later raw entry can arrive from a lower non-map binding after activation.
    address = collection(slot)
    active = _binding(view, address, tx)
    if tx is None or slot not in tx.edits:
        winner = _slot_winner(view, slot)
        if winner is not None:
            owner_view = winner[0]
            author = _binding(owner_view, address)
            if author is None or (
                owner_view is not view and active is not None and author[1:3] != active[1:3]
                and _authored_as_non_map(owner_view, slot, raw)
            ):
                return Placement(raw.incarnation)
    return None


def effective_position(view, slot, tx=None, *, pending_activation=None):
    position = _resolved_position(view, slot, tx, pending_activation=pending_activation)
    if position is None:
        raise NotAllowed("inconsistent_state")
    return position


def positioned_entries(view, address, tx=None):
    if shape(definition(view, address, tx)) != "map":
        raise NotAcceptable("wrong_value_kind")
    entries = []
    seen = set()
    pending = None
    if tx is not None and _binding(view, address, tx) != _binding(view, address):
        pending = _activate(view, view, address, view[0][0].identity, {}, tx)
    for key, value in _entries(view, *address, tx):
        position = effective_position(
            view, _slot(*address, key), tx, pending_activation=pending
        )
        if position.token in seen:
            raise NotAllowed("inconsistent_state")
        seen.add(position.token)
        entries.append((position, QueryKey(key), value))
    entries.sort(key=lambda entry: entry[0].token)
    return tuple((key, value, placement) for placement, key, value in entries)


def ordered_entries(view, address, tx=None):
    return tuple(
        (key, value) for key, value, _ in positioned_entries(view, address, tx)
    )


def publish(tx, edits):
    pub = tx.base[0][1]
    positions, counters = dict(pub.positions), dict(pub.high_water)
    for slot, value in edits.items():
        if slot.property_instance_id is None:
            continue
        if value is _DELETED:
            positions.pop(slot, None)
            continue
        placement = tx.positions[slot]
        positions[slot] = placement
        address = collection(slot)
        rank = max(placement.incarnation.rank, counters.get(address, 0))
        if placement.authored is not None:
            rank = max(rank, placement.authored.token.rank)
        counters[address] = rank
    return _frozen(positions), _frozen(counters)


def needs_activation(tx):
    return any(
        _identity(tx.base, slot.record_id, tx)
        in (ROOT_CONCEPT_ID, ROOT_PROPERTY_CONCEPT_ID)
        and slot.property_name
        in (
            "properties",
            "extends",
            "shape",
            "value_type",
            "target_concept",
            "property_type",
        )
        and (value is _DELETED or value != _raw(tx.base, slot))
        for slot, value in tx.edits.items()
    )


def _frontier(handle):
    from .migrations import _capture_views

    _, scopes = _capture_views(handle, include_retained=False)
    return {view.unit: view for view, _ in scopes.values()}


def _can_change_map_binding(before, after):
    for actual in _instances(before):
        if _identity(before, actual) != ROOT_CONCEPT_ID:
            continue
        previous, current = _definitions(before, actual), _definitions(after, actual)
        for name in previous.keys() | current.keys():
            if (_concept_binding(after, actual, name, current.get(name)) !=
                _concept_binding(before, actual, name, previous.get(name))
            ):
                return True
    return False


@contextmanager
def reserve_frontier(handle, tx, held):
    if not needs_activation(tx):
        yield ()
        return
    owner = handle._storage._session.owner
    with owner.lock:
        initial = _frontier(handle)
        pub = tx.base[0][1]
        number = pub.number + 1
        slots = dict(pub.slots)
        for slot, value in tx.edits.items():
            if value is _DELETED or _raw(tx.base, slot) != value:
                slots[slot] = _append(slots.get(slot, ()), number, value)
        proposed = replace(
            pub, number=number, slots=slots, created={**pub.created, **tx.created}
        )
        existing_map_shape = any(
            slot.property_name == "shape" and slot.property_instance_id is None
            and value is not _DELETED and value.value == "map"
            and _identity(tx.base, slot.record_id) == ROOT_PROPERTY_CONCEPT_ID
            and _raw(tx.base, slot) != value
            for slot, value in tx.edits.items()
        )
        changed = existing_map_shape or any(
            _can_change_map_binding(before, _replace_publisher(before, handle._unit, proposed))
            for before in initial.values()
        )
        ancestors = set()
        to_visit = list(initial)
        while to_visit:
            unit = to_visit.pop()
            if unit in ancestors:
                continue
            ancestors.add(unit)
            to_visit.extend(link.birth.unit for link in unit.links if link.mode is HandleEnum.OVERLAY)
    if not changed:
        yield ()
        return
    locked = []
    try:
        for unit in sorted(
            ancestors - set(held) - {handle._unit}, key=lambda item: item.identity
        ):
            if not unit.writer.acquire(blocking=False):
                raise WriterBusy("writer_busy", unit.identity)
            locked.append(unit)
        with owner.lock:
            observed = _frontier(handle)
            if observed != initial or observed[handle._unit] != tx.base:
                raise SchemaChanged("schema_changed")
        yield tuple(observed.values())
    finally:
        for unit in reversed(locked):
            unit.writer.release()


def _activate(before, after, address, origin, staged, tx=None):
    previous = {
        _slot(*address, key): raw_position(before, _slot(*address, key))
        for key, _ in _entries(before, *address)
    }
    current = {
        _slot(*address, key): raw_position(after, _slot(*address, key), tx)
        for key, _ in _entries(after, *address, tx)
    }
    retained, added = [], []
    for slot in sorted(current, key=lambda slot: QueryKey(slot.property_instance_id)):
        raw = current[slot]
        if raw is None:
            raise NotAllowed("inconsistent_state")
        if raw.authored is not None and (
            slot not in previous or raw.incarnation != previous[slot].incarnation
        ):
            added.append(slot)
            continue
        retained.append(slot)
    if _binding(before, address) is not None:
        original = {slot: effective_position(before, slot).token for slot in previous}
        retained.sort(key=lambda slot: (slot not in original, original.get(slot)))
    added.sort(key=lambda slot: current[slot].authored.token)
    positions = {}
    rank = high_water(before, address, staged)
    last_rank = high_water(before, address, {})
    movable = {slot for slot in added if current[slot].authored.recipe}
    for slot, raw in current.items():
        if slot not in movable:
            rank = max(
                rank,
                raw.incarnation.rank,
                raw.authored.token.rank if raw.authored else 0,
            )
    for slot in (*retained, *added):
        authored = current[slot].authored
        if (
            slot in movable
            and authored.token.origin == origin
            and authored.token.rank > last_rank
        ):
            rank = max(rank, authored.token.rank)
            placement = authored
        else:
            rank += 1
            if rank >= 1 << 64:
                raise NotAllowed("number_exhausted")
            placement = Placement(
                Token(rank, origin), authored.recipe if slot in movable else None
            )
        staged[address] = rank
        last_rank = placement.token.rank
        positions[slot] = current[slot].incarnation, placement
    return _frozen(positions)


def _replace_publisher(view, publisher, publication):
    return _replace_live(view, publisher, lambda node: replace(node, publication=publication))


def _candidate_addresses(before, after):
    scope = before[0][0].identity
    addresses = {
        collection(slot)
        for slot in _slots(after)
        if slot.property_instance_id is not None
    }
    for _, root in before:
        addresses.update(
            address for owner, address in root.activations if owner == scope
        )
    return sorted(addresses)


def _needs_activation_rows(before, after, address):
    scope = before[0][0].identity
    if any(_entries(before, *address)) or any(
        (scope, address) in root.activations for _, root in before
    ):
        return True
    for key, _ in _entries(after, *address):
        position = raw_position(after, _slot(*address, key))
        if position is None or position.authored is None:
            return True
    return False


def _preserved_positions(before, after, address, publisher, number):
    preserve = False
    positions = {}
    tokens = set()
    for key, _ in _entries(after, *address):
        slot = _slot(*address, key)
        raw = raw_position(after, slot)
        if raw is None:
            raise NotAllowed("inconsistent_state")
        previous = raw_position(before, slot)
        prospective = _resolved_position(after, slot, planned=(publisher.identity, number))
        if previous is not None and previous.incarnation == raw.incarnation:
            position = effective_position(before, slot)
            preserve |= prospective != position
        elif prospective is not None:
            position = prospective
        else:
            supplier = _slot_winner(after, slot)[0].unit
            if supplier is not publisher or raw.incarnation.origin != publisher.identity or raw.authored:
                raise NotAllowed("inconsistent_state")
            position = Placement(raw.incarnation)
            preserve = True
        if position.token in tokens:
            raise NotAllowed("inconsistent_state")
        tokens.add(position.token)
        positions[slot] = raw.incarnation, position
    return _frozen(positions) if preserve else None


def activate_publication(tx, publication, scopes):
    publisher = tx.base[0][0]
    counters = dict(publication.high_water)
    activations = dict(publication.activations)
    changed = set()

    def record(before, address, binding, positions):
        scope = before[0][0].identity
        activations[scope, address] = Activation(
            publisher.identity,
            publication.number,
            before,
            binding,
            positions,
        )

    for before in scopes:
        after = _replace_publisher(before, publisher, publication)
        for address in _candidate_addresses(before, after):
            binding = _binding(after, address)
            if binding == _binding(before, address):
                continue
            changed.add(address)
            if binding is not None and _needs_activation_rows(before, after, address):
                record(before, address, binding,
                       _activate(before, after, address, publisher.identity, counters))

    for before in sorted(scopes, key=len):
        if before[0][0] is publisher:
            continue
        after = _replace_publisher(before, publisher, replace(publication, activations=activations))
        for address in sorted(changed):
            binding = _binding(after, address)
            if binding is None or binding != _binding(before, address):
                continue
            positions = _preserved_positions(before, after, address, publisher, publication.number)
            if positions is not None:
                record(before, address, binding, positions)
                for raw, position in positions.values():
                    counters[address] = max(counters.get(address, 0), raw.rank, position.token.rank)
    return replace(
        publication, activations=_frozen(activations), high_water=_frozen(counters)
    )
