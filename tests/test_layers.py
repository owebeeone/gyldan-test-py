from unittest.mock import patch

import pytest
from gyldan_core import HandleEnum, NotAllowed, PropertyType, PropertyValue, WriterBusy
from gyldan_core.conformance.cases import _world
from gyldan_core.conformance.layer_cases import LayerCases
from gyldan_testing import MemoryStorage


class TestMemoryLayers(LayerCases):
    pass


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
