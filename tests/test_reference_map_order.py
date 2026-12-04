from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

import pytest
from gyldan_core import (
    HandleEnum,
    NotAllowed,
    NotThere,
    PropertyKey,
    PropertyType,
    PropertyValue,
    QueryKey,
    Version,
    WriterBusy,
)
from gyldan_testing import MemoryStorage, map_order


def value(payload, kind=PropertyType.NUMBER):
    return PropertyValue(payload, kind)


@contextmanager
def transaction(handle):
    handle.start_transaction()
    try:
        yield
    except BaseException:
        handle.rollback()
        raise
    else:
        handle.commit()


@contextmanager
def legacy_schema_transaction(handle):
    # Seed bindings written before the ordinary schema guard was introduced.
    with patch("gyldan_testing._migration_publication._check_ordinary_fallback", return_value=False):
        with transaction(handle):
            yield


def _collection(root, name, *, shape="list", keys=(), install=False):
    with transaction(root):
        if install:
            root.install_migrations()
        subject = root.get_concept("concept").get_concept_builder(name).build()
        schema = root.get_instance(subject)
        definition = schema.define_property("items", PropertyType.NUMBER, False)
        _shape(root, definition, shape)
        record = schema.create_instance()
        for key in keys:
            root.get_instance(record).set_keyed_property("items", key, value(2))
    return record, definition


def _shape(handle, definition, shape):
    handle.get_instance(definition).set_property("shape", value(shape, PropertyType.STRING))


def _order(handle, record):
    read = handle.reading(record, "items", entries=True, entry_order="insertion")
    assert handle.reading(record, "items", QueryKey(None), entries=True,
                          entry_order="insertion", cached=read) is read
    return tuple(key.value for key, _ in read.entries)


def test_first_list_entries_are_placed_by_their_same_commit_map_conversion():
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "FirstListEntries")
    item = root.get_instance(record)
    with transaction(root):
        item.set_keyed_property("items", 8, value(81))
        item.set_keyed_property("items", 0, value(17))
        _shape(root, definition, "map")
    assert _order(root, record) == (0, 8)
    assert item.get_keyed_property("items", 0) == value(17)
    assert item.get_keyed_property("items", 8) == value(81)


@pytest.mark.parametrize("activation", ("overlay", "root", "chained"))
def test_inherited_attachment_moves_keep_the_activation_and_its_proof(activation):
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "ContinuedBinding", keys=(8, 0, 3))
    subject = root.get_concept("ContinuedBinding").get_instance_id()
    if activation != "overlay":
        with transaction(root):
            _shape(root, definition, "map")
    over = root.create_handle(HandleEnum.OVERLAY)
    if activation == "overlay":
        with legacy_schema_transaction(over):
            _shape(over, definition, "map")
    fixed = over.snapshot(committed=True)
    address = (record, "items")
    slots = tuple(PropertyKey(record, "items", key) for key in (0, 3, 8))

    def positions(handle):
        capture, pending = handle._read()
        return map_order._binding(capture, address, pending), tuple(
            map_order.effective_position(capture, slot, pending) for slot in slots
        )

    def move(handle):
        with transaction(handle):
            handle.get_instance(subject).move_map_entry_to_end(
                "properties", "items", value(definition, PropertyType.CONCEPT_INSTANCE)
            )
            assert positions(handle) == expected

    expected = positions(over)
    move(over)
    move(over)
    if activation == "chained":
        over = over.create_handle(HandleEnum.OVERLAY)
        move(over)
    _, another = _collection(root, "ReplacementOwner", shape="map")
    with legacy_schema_transaction(root):
        root.get_instance(subject).set_keyed_property(
            "properties", "items", value(another, PropertyType.CONCEPT_INSTANCE)
        )
    assert positions(over) == positions(fixed) == expected
    assert _order(over, record) == _order(fixed, record) == (0, 3, 8)


def test_committed_mask_ends_the_inherited_attachment_occurrence():
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "RestartedBinding", shape="map", keys=("z", "a"))
    subject = root.get_concept("RestartedBinding").get_instance_id()
    child = root.create_handle(HandleEnum.OVERLAY)
    fixed = child.snapshot(committed=True)
    before, _ = child._read()
    with transaction(child):
        child.get_instance(subject).remove_keyed_property("properties", "items")
    with transaction(child):
        child.get_instance(subject).set_keyed_property(
            "properties", "items", value(definition, PropertyType.CONCEPT_INSTANCE)
        )
    now, _ = child._read()
    assert map_order._binding(now, (record, "items")) != map_order._binding(before, (record, "items"))
    assert _order(child, record) == ("a", "z")
    assert _order(fixed, record) == _order(root, record) == ("z", "a")


def test_schema_link_move_respects_an_explicitly_older_ancestor():
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "OlderAncestor", shape="map", keys=("z", "a"))
    subject = root.get_concept("OlderAncestor").get_instance_id()
    earlier = root.get_version()
    over = root.create_handle(HandleEnum.OVERLAY)
    reference = value(definition, PropertyType.CONCEPT_INSTANCE)
    with transaction(root):
        root.get_instance(subject).remove_keyed_property("properties", "items")
    with transaction(root):
        root.get_instance(subject).set_keyed_property("properties", "items", reference)
    with transaction(over):
        over.get_instance(subject).move_map_entry_to_end("properties", "items", reference)
    selected = Version.compose(over.get_version().layers[0], ((HandleEnum.OVERLAY, earlier),))
    assert _order(over, record) == ("a", "z")
    with pytest.raises(NotThere, match="version"):
        over.at(selected)
    assert _order(over.at(0), record) == ("z", "a")


@pytest.mark.parametrize("scenario", (
    "rebind", "copy-rebind", "same-commit-copy", "recorded-rebind", "convert", "empty-convert",
))
def test_late_list_entry_keeps_position_until_its_incarnation_ends(scenario):
    root = MemoryStorage().get_handle("main")
    initial = () if scenario == "empty-convert" else (8, 0, 3)
    record, definition = _collection(root, "LateContinuedEntry", keys=initial)
    _, replacement = _collection(root, "ReplacementDefinition", shape="map")
    subject = root.get_concept("LateContinuedEntry").get_instance_id()
    copy = scenario in ("copy-rebind", "same-commit-copy")
    publisher = root.create_handle(HandleEnum.OVERLAY) if copy else root
    over = publisher.create_handle(HandleEnum.OVERLAY)
    with legacy_schema_transaction(over):
        _shape(over, definition, "map")
    with transaction(over):
        over.get_instance(subject).move_map_entry_to_end(
            "properties", "items", value(definition, PropertyType.CONCEPT_INSTANCE)
        )
    with transaction(root):
        if scenario == "empty-convert":
            for key in (8, 0, 3):
                root.get_instance(record).set_keyed_property("items", key, value(key))
        root.get_instance(record).set_keyed_property("items", 1, value(10))
        if scenario == "recorded-rebind":
            _shape(root, definition, "map")
    slot = PropertyKey(record, "items", 1)

    def position(view):
        capture, pending = view._read()
        return map_order.effective_position(capture, slot, pending)

    original = position(over)
    expected = _order(over, record)
    if scenario != "same-commit-copy":
        with transaction(publisher):
            publisher.get_instance(record).set_keyed_property("items", 1, value(11))
    pre_rebind = over.snapshot(committed=True)
    with legacy_schema_transaction(publisher):
        if scenario == "same-commit-copy":
            publisher.get_instance(record).set_keyed_property("items", 1, value(11))
        if scenario in ("convert", "empty-convert"):
            _shape(publisher, definition, "map")
        else:
            publisher.get_instance(subject).set_keyed_property(
                "properties", "items", value(replacement, PropertyType.CONCEPT_INSTANCE)
            )
    assert _order(publisher, record) == (0, 1, 3, 8)
    with transaction(publisher):
        publisher.get_instance(record).set_keyed_property("items", 1, value(12))
    assert _order(over, record) == _order(pre_rebind, record) == expected
    if scenario in ("convert", "empty-convert"):
        late_child = over.create_handle(HandleEnum.OVERLAY)
        assert _order(late_child, record) == expected
        assert position(late_child) == original
    assert position(over) == position(pre_rebind) == original
    assert over.get_instance(record).get_keyed_property("items", 1) == value(12)

    with transaction(publisher):
        publisher.get_instance(record).remove_keyed_property("items", 1)
    with transaction(publisher):
        publisher.get_instance(record).set_keyed_property("items", 1, value(12))
    assert position(over) != original
    assert _order(over, record) == (*tuple(key for key in expected if key != 1), 1)
    assert _order(pre_rebind, record) == expected


def test_join_owns_its_map_across_a_shared_ancestor_conversion():
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "JoinedOwnBinding")
    subject = root.get_concept("JoinedOwnBinding").get_instance_id()
    left = root.create_handle(HandleEnum.OVERLAY)
    right = root.create_handle(HandleEnum.OVERLAY)
    joined = left.create_handle(HandleEnum.OVERLAY, parents=(right,))
    with legacy_schema_transaction(joined):
        _shape(joined, definition, "map")
    with transaction(joined):
        joined.get_instance(subject).move_map_entry_to_end(
            "properties", "items", value(definition, PropertyType.CONCEPT_INSTANCE)
        )
    with transaction(right):
        right.get_instance(record).set_keyed_property("items", 7, value(7))
    with transaction(root):
        for key in (8, 0, 3, 1):
            root.get_instance(record).set_keyed_property("items", key, value(key))

    def placements(handle):
        capture, _ = handle._read()
        return tuple((key.value, placement) for key, _, placement in
                     map_order.positioned_entries(capture, (record, "items")))

    fixed = joined.snapshot(committed=True)
    expected = placements(joined)
    assert tuple(key for key, _ in expected if key != 7) == (8, 0, 3, 1)
    with transaction(root):
        _shape(root, definition, "map")
    assert placements(joined) == placements(fixed) == expected
    assert placements(joined.create_handle(HandleEnum.OVERLAY)) == expected


@pytest.mark.parametrize("tombstone", (False, True))
@pytest.mark.parametrize("replacement_shape", ("map", "list"))
def test_historical_overlay_can_use_earlier_lower_activation_after_rebind(tombstone, replacement_shape):
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "MixedLateActivation", keys=(8, 0, 3))
    _, replacement = _collection(root, "MixedMapReplacement", shape=replacement_shape)
    subject = root.get_concept("MixedLateActivation").get_instance_id()
    over = root.create_handle(HandleEnum.OVERLAY)
    with legacy_schema_transaction(over):
        _shape(over, definition, "map")
    reference = value(definition, PropertyType.CONCEPT_INSTANCE)
    with transaction(over):
        over.get_instance(subject).move_map_entry_to_end("properties", "items", reference)
    with transaction(root):
        root.get_instance(record).set_keyed_property("items", 1, value(41))
        _shape(root, definition, "map")

    def placements(handle):
        capture, _ = handle._read()
        rows = map_order.positioned_entries(capture, (record, "items"))
        return tuple(
            (key.value, saved, map_order.raw_position(capture, PropertyKey(record, "items", key.value)).incarnation,
             placement)
            for key, saved, placement in rows
        )

    older = over.get_version()
    expected = placements(over)
    late, = [row for row in expected if row[0] == 1]
    capture, _ = root._read()
    root_layer, root_publication = capture[0]
    source = root_publication.activations[(root_layer.identity, (record, "items"))]
    assert source.positions[PropertyKey(record, "items", 1)] == late[2:]
    with transaction(over):
        if tombstone:
            over.get_instance(record).remove_keyed_property("items", 1)
        else:
            over.get_instance(subject).move_map_entry_to_end("properties", "items", reference)
    with legacy_schema_transaction(root):
        root.get_instance(subject).set_keyed_property(
            "properties", "items", value(replacement, PropertyType.CONCEPT_INSTANCE)
        )
    assert older.layers[0].change_number < over.get_version().layers[0].change_number
    newer = Version.compose(older.layers[0], ((HandleEnum.OVERLAY, root.get_version()),))
    survivor = tuple(row for row in expected if not tombstone or row[0] != 1)
    assert placements(over) == survivor
    assert placements(over.at(older)) == placements(over.at(newer)) == expected
    if tombstone:
        with transaction(root):
            item = root.get_instance(record)
            item.remove_keyed_property("items", 1)
        with transaction(root):
            item.set_keyed_property("items", 1, value(41))
        replaced = Version.compose(older.layers[0], ((HandleEnum.OVERLAY, root.get_version()),))
        current = placements(over.at(replaced))
        changed, = [row for row in current if row[0] == 1]
        assert changed[:2] == late[:2] and changed[2] != late[2] and changed[3] != late[3]
        assert changed[3] == map_order.Placement(changed[2])
        assert tuple(row for row in current if row[0] != 1) == survivor


@pytest.mark.parametrize("write", ("direct", "selected", "full"))
def test_overlay_adopts_a_late_list_entry_without_changing_its_effective_position(write):
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "LateList", keys=(0,))
    child = root.create_handle(HandleEnum.OVERLAY)
    with legacy_schema_transaction(child):
        _shape(child, definition, "map")
    with transaction(root):
        root.get_instance(record).set_keyed_property("items", 1, value(2))
    fixed = child.snapshot(committed=True)
    slot = PropertyKey(record, "items", 1)
    current, _ = child._read()
    expected = map_order.effective_position(current, slot)
    assert expected == map_order.Placement(map_order.raw_position(current, slot).incarnation)
    version = child.get_version()
    with transaction(child):
        child.get_instance(record).set_keyed_property("items", 1, value(2))
    assert child.get_version() == version
    writer = child if write == "direct" else child.create_handle(HandleEnum.COW)
    with transaction(writer):
        writer.get_instance(record).set_keyed_property("items", 1, value(17))
        pending, tx = writer._read()
        assert map_order.effective_position(pending, slot, tx) == expected
    if write != "direct":
        merge = writer.merge if write == "full" else lambda: writer.merge_to_parent({slot})
        merged = merge()
        assert merge() == merged
    committed, _ = child._read()
    assert map_order.effective_position(committed, slot) == expected
    assert _order(child, record) == _order(fixed, record)
    assert fixed.get_instance(record).get_keyed_property("items", 1) == value(2)
    assert child.get_instance(record).get_keyed_property("items", 1) == value(17)

    malformed_slot = PropertyKey(record, "items", 99)
    with transaction(child):
        child.get_instance(record).set_keyed_property("items", 99, value(5))
    committed, _ = child._read()
    publication = committed.publication
    positions = dict(publication.positions)
    positions[malformed_slot] = replace(positions[malformed_slot], authored=None)
    damaged = replace(committed, publication=replace(publication, positions=positions))
    with pytest.raises(NotAllowed, match="inconsistent_state"):
        map_order.effective_position(damaged, malformed_slot)


@pytest.mark.parametrize("detached", (False, True), ids=("attached", "detached"))
def test_empty_activation_requires_the_live_overlay_writer_to_finish(detached):
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "EmptyActivation")
    child = root.create_handle(HandleEnum.OVERLAY)
    fixed = root.create_handle(HandleEnum.COW)
    changed_definition = definition
    if detached:
        _, changed_definition = _collection(root, "TemporaryDefinitionOwner")
        subject = root.get_concept("TemporaryDefinitionOwner").get_instance_id()
        with transaction(root):
            root.get_instance(subject).remove_keyed_property("properties", "items")
            root.get_concept("EmptyActivation").remove_keyed_property("properties", "items")
    child.start_transaction()
    if detached:
        subject = child.get_concept("EmptyActivation").get_instance_id()
        child.get_instance(subject).set_keyed_property(
            "properties", "items", value(changed_definition, PropertyType.CONCEPT_INSTANCE)
        )
    for key in (8, 0):
        child.get_instance(record).set_keyed_property("items", key, value(2))
    root.start_transaction()
    _shape(root, changed_definition, "map")
    with pytest.raises(WriterBusy):
        root.commit()
    if root.in_transaction():
        root.rollback()
    child.commit()
    with transaction(root):
        _shape(root, changed_definition, "map")
    assert _order(child, record) == (0, 8)
    assert fixed.get_instance(definition).get_property("shape").value == "list"


def test_overlay_activation_ranks_follow_even_a_shadowed_final_slot():
    root = MemoryStorage().get_handle("main")
    record, definition = _collection(root, "ShadowedList")
    _, alternate = _collection(root, "AlternateList")
    subject = root.get_concept("ShadowedList").get_instance_id()
    child = root.create_handle(HandleEnum.OVERLAY)
    with legacy_schema_transaction(child):
        child.get_instance(subject).set_keyed_property(
            "properties", "items", value(alternate, PropertyType.CONCEPT_INSTANCE)
        )
        for key in (0, 1):
            child.get_instance(record).set_keyed_property("items", key, value(key))
    for key in (20, 21, 22):
        with transaction(root):
            root.get_instance(record).set_keyed_property("items", key, value(key))
        with transaction(root):
            root.get_instance(record).remove_keyed_property("items", key)
    with legacy_schema_transaction(root):
        root.get_instance(record).set_keyed_property("items", 1, value(100))
        _shape(root, alternate, "map")
    parent, _ = root._read()
    overlay, _ = child._read()
    root_token = map_order.raw_position(parent, PropertyKey(record, "items", 1)).incarnation
    placements = [map_order.effective_position(overlay, PropertyKey(record, "items", key)).token
                  for key in (0, 1)]
    assert root_token.rank < placements[0].rank < placements[1].rank
    assert _order(child, record) == (0, 1)
    assert root.get_instance(definition).get_property("shape").value == "list"
    assert root.get_instance(record).get_keyed_property("items", 1) == value(100)


@pytest.mark.parametrize("full", [False, True])
def test_vocabulary_keeps_ordinary_same_value_map_moves(full):
    root = MemoryStorage().get_handle("main")
    record, _ = _collection(root, "OrdinaryMap", shape="map", keys=("a", "b"), install=True)
    fixed = root.snapshot(committed=True)
    child = root.create_handle(HandleEnum.COW)
    with transaction(child):
        child.get_instance(record).move_map_entry_to_end("items", "a", value(2))
    selected = {PropertyKey(record, "items", "a")}
    merge = child.merge if full else lambda: child.merge_to_parent(selected)
    version = root.get_version().layers[0].change_number
    assert merge() == version + 1
    assert _order(root, record) == ("b", "a")
    assert _order(fixed, record) == ("a", "b")
    assert merge() == version + 1


def test_joined_activation_keeps_lower_scope_placement_and_captures():
    storage = MemoryStorage()
    root = storage.get_handle("main")
    with transaction(root):
        subject = root.get_concept("concept").get_concept_builder("JoinMap").build()
        schema = root.get_instance(subject)
        definition = schema.define_property("items", PropertyType.NUMBER, False)
        root.get_instance(definition).set_property(
            "shape", value("list", PropertyType.STRING)
        )
        record = schema.create_instance()
        for key in (8, 0, 3):
            root.get_instance(record).set_keyed_property("items", key, value(key))

    left = root.create_handle(HandleEnum.OVERLAY)
    right = root.create_handle(HandleEnum.OVERLAY)
    joined = left.create_handle(HandleEnum.OVERLAY, parents=(right,))
    before = joined.snapshot(committed=True)
    with transaction(right):
        right.get_instance(record).set_keyed_property("items", 7, value(7))

    def activate(handle):
        with legacy_schema_transaction(handle):
            handle.get_instance(definition).set_property(
                "shape", value("map", PropertyType.STRING)
            )

    activate(left)
    activate(right)

    def order(handle):
        read = handle.reading(record, "items", entries=True, entry_order="insertion")
        return tuple(key.value for key, _ in read.entries)

    cow = left.create_handle(HandleEnum.COW, parents=(right,))
    assert set(order(joined)) == {0, 3, 7, 8}
    previous_cow = order(cow)
    with transaction(left):
        item = left.get_instance(record)
        item.remove_keyed_property("items", 8)
        item.move_map_entry_to_end("items", 0, value(0))
    assert set(order(joined)) == {0, 3, 7}
    assert tuple(key for key in order(joined) if key != 7) == (3, 0)
    assert order(cow) == previous_cow
    assert before.get_instance(definition).get_property("shape").value == "list"
    assert joined.get_instance(record).get_property_keys("items") == tuple(
        map(QueryKey, (0, 3, 7))
    )
    retained = order(joined)
    with transaction(joined):
        joined.get_instance(record).set_keyed_property("items", 1, value(1))
        assert order(joined) == (*retained, 1)
    assert order(joined) == (*retained, 1)
