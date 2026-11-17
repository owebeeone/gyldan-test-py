from unittest.mock import patch
from uuid import UUID

import pytest
from gyldan_core import NotAcceptable, NotAllowed, QueryKey
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core.conformance.cases import _world
from gyldan_testing import MemoryStorage


def test_tagged_enumeration_removal_and_snapshot():
    _, root, _, instance = _world(MemoryStorage)
    root.start_transaction()
    obj = root.get_instance(instance)
    keys = [QueryKey(True), QueryKey(1), QueryKey(1.0), QueryKey("1")]
    for index, key in enumerate(keys):
        obj.set_keyed_property("entries", key, V(index, T.NUMBER))
    snapshot = root.snapshot()
    committed = root.snapshot(committed=True)
    obj.remove_keyed_property("entries", 1)
    assert len(snapshot.get_instance(instance).get_property_keys("entries")) == 4
    assert len(obj.get_property_keys("entries")) == 3
    assert committed.get_instance(instance).get_property_keys("entries") == ()
    assert snapshot.is_fixed() and not snapshot.in_transaction()
    with pytest.raises(NotAllowed):
        snapshot.start_transaction()
    root.rollback()
    assert len(snapshot.get_instance(instance).get_property_keys("entries")) == 4


def test_reading_freshness_uses_no_second_value_read():
    _, root, _, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(1, T.NUMBER))
    root.commit()
    first = root.reading(instance, "value")
    with patch(
        "gyldan_testing.reading._raw",
        side_effect=AssertionError("unexpected value read"),
    ):
        assert root.reading(instance, "value", cached=first) is first
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(2, T.NUMBER))
    second = root.reading(instance, "value", cached=first)
    assert second.value == V(2, T.NUMBER)
    assert second.view.transaction_uuid
    assert root.reading(instance, "value", committed=True).value == V(1, T.NUMBER)
    root.rollback()


def test_default_reference_carries_cold_actual_class_metadata():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(concept).define_property(
        "ref", T.CONCEPT_INSTANCE, False, V(instance, T.CONCEPT_INSTANCE)
    )
    root.commit()
    reading = root.reading(instance, "ref")
    assert reading.value is None
    assert reading.definition.default.value == instance
    assert reading.reference.instance_id == instance
    assert concept in reading.reference.descriptors
    assert reading.reference.class_available


def test_runtime_membership_is_not_uuid_equality_and_close_invalidates():
    def new():
        ids = iter(str(UUID(int=i)) for i in range(1, 1000))
        return MemoryStorage(ids=lambda: next(ids))

    a, b = new(), new()
    left, right = a.get_handle("root"), b.get_handle("root")
    assert left.get_version() == right.get_version()
    assert a.database_identity() is left.database_identity()
    assert a.database_identity() is not b.database_identity()
    a.close()
    a.close()
    assert a.is_closed() and left.is_closed()
    with pytest.raises(NotAllowed):
        left.get_version()


def test_cpp_query_validation_matches_python_construction():
    from gyldan_core.query import Condition, Look
    from gyldan_core.query import Test as Predicate

    for factory in (
        lambda: Look(""),
        lambda: Predicate.equals(V(float("nan"), T.NUMBER)),
    ):
        with pytest.raises(NotAcceptable):
            factory()
    tree = Condition.leaf(Look("value"), Predicate.equals(V(2, T.NUMBER)))
    assert tree.property == "value"
    assert Condition.negation(tree).parts == (tree,)
