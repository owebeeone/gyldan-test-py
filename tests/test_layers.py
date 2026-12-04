from unittest.mock import patch

import pytest
from gyldan_core import (
    HandleEnum,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyKey,
    PropertyType,
    PropertyValue,
    WriterBusy,
)
from gyldan_core.conformance.cases import _world
from gyldan_core.conformance.layer_cases import LayerCases
from gyldan_testing import MemoryStorage
from gyldan_testing import state as reference_state


class TestMemoryLayers(LayerCases):
    pass


def test_secondary_live_binding_is_checked_at_publication_and_birth():
    _, root, concept, _ = _world(MemoryStorage)
    text = root.create_handle(HandleEnum.OVERLAY)
    numeric = root.create_handle(HandleEnum.OVERLAY)
    receiver = text.create_handle(links=((text, HandleEnum.OVERLAY), (numeric, HandleEnum.OVERLAY)))
    text.start_transaction()
    text_definition = text.get_instance(concept).define_property("sample", PropertyType.STRING, False)
    text.commit()
    before = numeric.get_version(), receiver.get_version()
    numeric.start_transaction()
    number_definition = numeric.get_instance(concept).define_property("sample", PropertyType.NUMBER, False)
    with pytest.raises(NotAcceptable, match="migration_conflict") as refused:
        numeric.commit()
    assert text_definition in str(refused.value) and number_definition in str(refused.value)
    assert (numeric.get_version(), receiver.get_version()) == before
    assert tuple(numeric.iterator()) == (numeric,)

    # A separate pair of committed definitions can refuse a prospective birth
    # without affecting either parent's publications or child order.
    other = root.create_handle(HandleEnum.OVERLAY)
    other.start_transaction()
    independent = other.get_instance(concept).define_property("sample", PropertyType.NUMBER, False)
    other.commit()
    before_children = tuple(text.iterator())
    with pytest.raises(NotAcceptable, match="migration_conflict") as birth:
        text.create_handle(links=((text, HandleEnum.OVERLAY), (other, HandleEnum.OVERLAY)))
    assert text_definition in str(birth.value) and independent in str(birth.value)
    assert all(part in str(birth.value) for part in ("type=string", "type=number", other.get_id()))
    assert tuple(text.iterator()) == before_children
    frozen = text.create_handle(links=((text, HandleEnum.OVERLAY), (other, HandleEnum.COW)))
    assert tuple(other.iterator()) == (other,)
    assert frozen.get_parent_ids() == (text.get_id(), other.get_id())


def test_one_publication_can_have_different_captured_ancestry():
    _, root, _, record = _world(MemoryStorage)
    old_value, current_value = (PropertyValue(n, PropertyType.NUMBER) for n in (10, 20))
    root.start_transaction()
    root.get_instance(record).set_property("value", old_value)
    root.commit()
    overlay = root.create_handle(HandleEnum.OVERLAY)
    frozen = overlay.create_handle(HandleEnum.COW)
    root.start_transaction()
    root.get_instance(record).set_property("value", current_value)
    root.commit()
    receiver = frozen.create_handle(links=((frozen, HandleEnum.OVERLAY), (overlay, HandleEnum.OVERLAY)))
    with pytest.raises(NotThere, match="ambiguous_branch") as error:
        receiver.ancestor(overlay.get_id())
    assert len({branch.layer for branch in error.value.candidates}) == 1
    exact = receiver.at(receiver.get_version())
    frozen_path = frozen.get_id(), overlay.get_id()
    live_path = (overlay.get_id(),)
    assert exact.ancestor(path=frozen_path).get_instance(record).get_property("value") == old_value
    assert exact.ancestor(path=live_path).get_instance(record).get_property("value") == current_value


def test_effective_history_entry_keeps_receiver_overrides_after_advances():
    _, root, _, record = _world(MemoryStorage)
    one, two, three = (PropertyValue(n, PropertyType.NUMBER) for n in (1, 2, 3))
    root.start_transaction()
    root.get_instance(record).set_keyed_property("entries", "masked", one)
    root.commit()
    frozen = root.create_handle(HandleEnum.COW)
    frozen.start_transaction()
    frozen.get_instance(record).remove_keyed_property("entries", "masked")
    frozen.commit()
    receiver = frozen.create_handle(links=((frozen, HandleEnum.COW), (root, HandleEnum.OVERLAY)))
    receiver.start_transaction()
    receiver.get_instance(record).set_keyed_property("entries", "local", two)
    receiver.commit()
    root.start_transaction()
    root.get_instance(record).set_keyed_property("entries", "masked", three)
    root.get_instance(record).set_keyed_property("entries", "introduced", three)
    root.commit()
    cursor = receiver.property_history(PropertyKey(record, "entries", "introduced"))
    entry = cursor.current()
    assert entry.source == root.get_version().layers[0]
    root.start_transaction()
    root.get_instance(record).set_keyed_property("entries", "introduced", one)
    root.commit()
    item = entry.state.get_instance(record)
    assert item.get_keyed_property("entries", "local") == two
    assert item.get_keyed_property("entries", "introduced") == three
    assert {key.value for key in item.get_property_keys("entries")} == {"local", "introduced"}
    assert not cursor.previous() and not cursor.next()
    assert cursor.current() is entry


def test_repeated_diamond_has_one_subview_per_handle_at_stable_heads():
    _, root, _, _ = _world(MemoryStorage)
    previous = (root,)
    for _ in range(30):
        links = tuple((parent, HandleEnum.OVERLAY) for parent in previous)
        previous = tuple(previous[0].create_handle(links=links) for _ in range(2))
    receiver = previous[0].create_handle(
        links=tuple((parent, HandleEnum.OVERLAY) for parent in previous)
    )
    view, _ = receiver._read()
    assert len(view.subviews) == 62
    assert sum(len(node.links) for node in view.subviews) == 120
    expansions, link_visits = [], []

    def observe_links(node, name):
        value = object.__getattribute__(node, name)
        if name == "links":
            expansions.append(id(node))
            link_visits.extend(value)
        return value

    with (
        patch.object(reference_state._View, "__getattribute__", observe_links),
        patch.object(reference_state, "CaptureNode", wraps=reference_state.CaptureNode) as nodes,
        patch.object(reference_state, "CaptureLink", wraps=reference_state.CaptureLink) as links,
        patch.object(reference_state.Version, "compose", side_effect=AssertionError("intermediate Version")),
    ):
        version = receiver.get_version()
    assert len(version.graph.nodes) == 62
    assert len(expansions) == len(set(expansions)) == 62
    assert len(link_visits) == 120
    assert nodes.call_count == 62
    assert links.call_count == 120
    assert view.version is view.version


@pytest.mark.parametrize("first_mode", tuple(HandleEnum))
@pytest.mark.parametrize("second_mode", tuple(HandleEnum))
def test_multi_parent_birth_checks_combined_concept_ancestry_before_install(first_mode, second_mode):
    store, root, first_concept, _ = _world(MemoryStorage)
    root.start_transaction()
    second_concept = root.get_concept("concept").get_concept_builder("Other").build()
    third_concept = root.get_concept("concept").get_concept_builder("Third").build()
    root.commit()
    first = root.create_handle(HandleEnum.OVERLAY)
    second = root.create_handle(HandleEnum.OVERLAY)

    def extend(handle, child, parent):
        handle.start_transaction()
        handle.get_instance(child).set_keyed_property(
            "extends", parent, PropertyValue(parent, PropertyType.CONCEPT_INSTANCE)
        )
        handle.commit()

    extend(first, first_concept, second_concept)
    extend(second, second_concept, first_concept)
    before = first.get_version(), second.get_version()
    registry = dict(store._session.owner.units)
    handles = dict(store._session.handles)
    children = tuple(first.iterator()), tuple(second.iterator())
    with pytest.raises(NotAcceptable) as refused:
        first.create_handle(links=((first, first_mode), (second, second_mode)))
    assert refused.value.reason == "concept_cycle"
    assert (first.get_version(), second.get_version()) == before
    assert store._session.owner.units == registry
    assert store._session.handles == handles
    assert (tuple(first.iterator()), tuple(second.iterator())) == children

    # The same modes admit a combined acyclic graph, and failure released all
    # direct-parent writer guards.
    second.start_transaction()
    second.get_instance(second_concept).remove_keyed_property("extends", first_concept)
    second.get_instance(second_concept).set_keyed_property(
        "extends", third_concept, PropertyValue(third_concept, PropertyType.CONCEPT_INSTANCE)
    )
    second.commit()
    admitted = first.create_handle(links=((first, first_mode), (second, second_mode)))
    assert admitted.get_parent_ids() == (first.get_id(), second.get_id())
    assert admitted.schema(first_concept)


def test_single_parent_birth_keeps_existing_validation_scope():
    _, root, _, _ = _world(MemoryStorage)
    with patch("gyldan_testing.schema._check_birth_acyclic", side_effect=AssertionError("multi-parent only")):
        assert root.create_handle(HandleEnum.OVERLAY)
        assert root.create_handle(HandleEnum.COW)


@pytest.mark.parametrize("mode", tuple(HandleEnum))
def test_prebirth_history_state_cannot_reopen_a_newer_birth(mode):
    _, root, _, record = _world(MemoryStorage)
    one, two, three = (PropertyValue(n, PropertyType.NUMBER) for n in (1, 2, 3))
    root.start_transaction()
    root.get_instance(record).set_property("value", one)
    root.commit()
    root.start_transaction()
    root.get_instance(record).set_property("value", two)
    root.commit()
    receiver = root.create_handle(mode)
    cursor = receiver.property_history(PropertyKey(record, "value", None))
    assert cursor.previous()
    entry = cursor.current()
    assert entry.state.get_instance(record).get_property("value") == one
    ancestor = entry.state.ancestor(entry.source.handle_uuid)
    assert ancestor.get_version().layers[0] == entry.source
    with pytest.raises(NotThere, match="change"):
        entry.state.at(0)
    assert receiver.at(0).get_instance(record).get_property("value") == two
    with pytest.raises(NotThere, match="version"):
        entry.state.at(receiver.get_version())
    with pytest.raises(NotThere, match="change"):
        ancestor.at(root.get_version().layers[0].change_number)
    root.start_transaction()
    root.get_instance(record).set_property("value", three)
    root.commit()
    assert entry.state.get_instance(record).get_property("value") == one
    history = entry.state.property_history(PropertyKey(record, "value", None))
    assert history.current().source == entry.source


def test_secondary_schema_publication_refuses_cross_handle_concept_cycle():
    _, root, item, _ = _world(MemoryStorage)
    root.start_transaction()
    other = root.get_concept("concept").get_concept_builder("Other").build()
    root.commit()
    publisher = root.create_handle(HandleEnum.OVERLAY)
    owner = root.create_handle(HandleEnum.OVERLAY)
    receiver = owner.create_handle(links=((owner, HandleEnum.OVERLAY), (publisher, HandleEnum.OVERLAY)))
    receiver.start_transaction()
    receiver.get_instance(item).set_keyed_property(
        "extends", other, PropertyValue(other, PropertyType.CONCEPT_INSTANCE)
    )
    receiver.commit()
    before = publisher.get_version(), receiver.get_version()
    publisher.start_transaction()
    publisher.get_instance(other).set_keyed_property(
        "extends", item, PropertyValue(item, PropertyType.CONCEPT_INSTANCE)
    )
    with pytest.raises(NotAcceptable, match="inheritance cycle") as refused:
        publisher.commit()
    assert refused.value.reason == "migration_conflict"
    assert receiver.get_id() in str(refused.value)
    assert (publisher.get_version(), receiver.get_version()) == before


def test_derived_binding_conflict_reports_both_definitions_and_path():
    _, root, base, _ = _world(MemoryStorage)
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    derived = child.get_concept("concept").get_concept_builder("Derived").build()
    schema = child.get_instance(derived)
    schema.set_keyed_property("extends", base, PropertyValue(base, PropertyType.CONCEPT_INSTANCE))
    old = schema.define_property("sample", PropertyType.STRING, False)
    child.commit()
    before = root.get_version(), child.get_version()
    root.start_transaction()
    new = root.get_instance(base).define_property("sample", PropertyType.NUMBER, False)
    with pytest.raises(NotAcceptable, match="migration_conflict") as refused:
        root.commit()
    message = str(refused.value)
    assert all(part in message for part in (derived, "sample", old, new, child.get_id()))
    assert (root.get_version(), child.get_version()) == before


def test_revising_one_side_of_legacy_conflict_checks_the_new_binding():
    _, root, concept, _ = _world(MemoryStorage)
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    local = child.get_instance(concept).define_property("sample", PropertyType.STRING, False)
    child.commit()
    with patch("gyldan_testing._migration_publication._check_ordinary_fallback", return_value=False):
        root.start_transaction()
        ancestor = root.get_instance(concept).define_property("sample", PropertyType.NUMBER, False)
        root.commit()

    before = root.get_version(), child.get_version()
    root.start_transaction()
    root.get_instance(ancestor).set_property("property_type", PropertyValue("boolean", PropertyType.STRING))
    with pytest.raises(NotAcceptable, match="migration_conflict") as revised:
        root.commit()
    assert all(part in str(revised.value) for part in (local, ancestor, "type=boolean"))
    assert (root.get_version(), child.get_version()) == before


def test_publication_rechecks_a_receiver_born_after_the_initial_scan(monkeypatch):
    _, publisher, concept, _ = _world(MemoryStorage)
    bridge = publisher.create_handle(HandleEnum.OVERLAY)
    owner = publisher.create_handle(HandleEnum.COW)
    owner.start_transaction()
    owner.get_instance(concept).define_property("sample", PropertyType.STRING, False)
    owner.commit()
    born = []

    def admit_before_swap(envelope):
        born.append(owner.create_handle(links=((owner, HandleEnum.OVERLAY), (bridge, HandleEnum.OVERLAY))))
        return envelope

    monkeypatch.setattr(publisher, "_prepare_publication", admit_before_swap)
    before = publisher.get_version()
    publisher.start_transaction()
    publisher.get_instance(concept).define_property("sample", PropertyType.NUMBER, False)
    with pytest.raises(NotAcceptable, match="migration_conflict"):
        publisher.commit()
    (receiver,) = born
    assert publisher.get_version() == before
    properties = {prop.name: prop for prop in receiver.schema(concept)[concept].properties}
    assert properties["sample"].property_type is PropertyType.STRING


def _listed_ids(handle, concept):
    return [row.get_instance_id() for row in handle.instances_of(concept)]


def test_instance_listing_orders_child_ancestors_and_pending_creations():
    _, root, concept, oldest = _world(MemoryStorage)
    parent = root.create_handle(HandleEnum.OVERLAY)
    child = parent.create_handle(HandleEnum.OVERLAY)

    def create_pair(handle):
        handle.start_transaction()
        item = handle.get_instance(concept)
        return [item.create_instance(), item.create_instance()]

    local = create_pair(child)
    child.commit()
    nearest = create_pair(parent)
    parent.commit()
    ancestor = create_pair(root)
    root.commit()

    committed = local + nearest + [oldest] + ancestor
    assert _listed_ids(child, concept) == committed
    pending = create_pair(child)
    child.get_instance(oldest).set_property("value", PropertyValue(5, PropertyType.NUMBER))
    assert _listed_ids(child, concept) == committed + pending
    child.rollback()
    assert _listed_ids(child, concept) == committed

    child.merge()
    assert _listed_ids(parent, concept) == nearest + local + [oldest] + ancestor
    assert _listed_ids(child, concept) == committed


def test_instance_listing_groups_exact_concept_before_derived_concepts():
    _, root, concept, root_item = _world(MemoryStorage)
    root.start_transaction()
    derived = root.get_concept("concept").get_concept_builder("Derived").build()
    root.get_instance(derived).set_keyed_property(
        "extends", concept, PropertyValue(concept, PropertyType.CONCEPT_INSTANCE)
    )
    root_derived = root.get_instance(derived).create_instance()
    root.commit()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    child_derived = child.get_instance(derived).create_instance()
    child_item = child.get_instance(concept).create_instance()
    child.commit()

    child.start_transaction()
    pending_item = child.get_instance(concept).create_instance()
    assert _listed_ids(child, concept) == [
        child_item,
        root_item,
        pending_item,
        child_derived,
        root_derived,
    ]
    child.rollback()


def test_multi_parent_creation_is_atomic_and_releases_all_writer_guards():
    store, root, _, _ = _world(MemoryStorage)
    peer = root.create_handle(HandleEnum.OVERLAY)
    before = tuple(root.iterator())
    with (
        patch.object(store._session.owner, "allocate", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        root.create_handle(HandleEnum.OVERLAY, parents=(peer,))
    assert tuple(root.iterator()) == before
    peer.start_transaction()
    with pytest.raises(NotAllowed, match="transaction_open"):
        root.create_handle(HandleEnum.OVERLAY, parents=(peer,))
    peer.rollback()
    assert peer._unit.writer.acquire(blocking=False)
    try:
        with pytest.raises(WriterBusy):
            root.create_handle(HandleEnum.OVERLAY, parents=(peer,))
    finally:
        peer._unit.writer.release()
    root.start_transaction()
    root.rollback()
    assert root.create_handle(HandleEnum.OVERLAY, parents=(peer,)).get_parent_ids()
