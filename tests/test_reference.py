import os
import struct
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import UUID

import pytest
from gyldan_core import (
    Condition,
    Look,
    LookKind,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyKey,
    TransactionOutcome,
    WriterBusy,
)
from gyldan_core import (
    HandleEnum as Mode,
)
from gyldan_core import (
    PropertyType as T,
)
from gyldan_core import (
    PropertyValue as V,
)
from gyldan_core import (
    Test as Predicate,
)
from gyldan_core import (
    TestKind as TK,
)
from gyldan_core import (
    TransactionStatus as Status,
)
from gyldan_core.conformance.cases import _world
from gyldan_core.validation import field
from gyldan_core.validation import value as subject
from gyldan_testing import MemoryStorage
from gyldan_testing.history import _append, _seek
from gyldan_testing.state import _Session


def _fresh(storage):
    result = MemoryStorage.__new__(MemoryStorage)
    result._session = _Session(storage._session.owner)
    return result


def _ids():
    for number in range(1, 10000):
        yield str(UUID(int=number))


def test_deterministic_ids_and_trace():
    def replay():
        ids = _ids()
        _store, root, concept, instance = _world(
            lambda: MemoryStorage(ids=lambda: next(ids))
        )
        child = root.create_handle(Mode.COW)
        child.start_transaction()
        child.get_instance(instance).set_property("value", V(1 << 600, T.BIGINT))
        child.commit()
        child.merge()
        return concept, instance, root.get_version(), child.get_version()

    assert replay() == replay()


def test_history_bounds_and_root_split_probe_equivalent():
    events = ()
    for number in range(1, 200):
        events = _append(events, number, number * 3)
    assert _seek(events, 50, "eq") == (50, 150)
    assert _seek(events, 50, "lt") == (49, 147)
    assert _seek(events, 50, "le") == (50, 150)
    assert _seek(events, 50, "ge") == (50, 150)
    assert _seek(events, 50, "gt") == (51, 153)
    assert _seek(events, 0, "le") is None
    assert _seek(events, 200, "ge") is None
    assert _seek(events, 0, "eq") is None
    assert [value for _, value in events] == list(range(3, 600, 3))
    with pytest.raises(ValueError):
        _append(events, 199, 0)


def test_writer_guards_multiple_sessions_and_independent_units():
    store, root, _, _ = _world(MemoryStorage)
    other = _fresh(store)
    peer = other.get_handle("root")
    child = root.create_handle(Mode.OVERLAY)
    root.start_transaction()
    with pytest.raises(WriterBusy):
        peer.start_transaction()
    with pytest.raises(WriterBusy):
        peer.close()
    child.start_transaction()
    assert child.commit() == 0
    root.rollback()
    peer.start_transaction()
    peer.rollback()
    assert peer.get_version() == root.get_version()


def test_outcome_attempts_noop_rollback_and_interleaved_units():
    store, root, _, instance = _world(MemoryStorage)
    child = root.create_handle(Mode.OVERLAY)
    root.start_transaction()
    first = root._tx.identity
    owner = root._unit.identity
    assert store.transaction_outcome(owner, first).status is Status.UNKNOWN
    child.start_transaction()
    second = child._tx.identity
    child.get_instance(instance).set_property("value", V(7, T.NUMBER))
    child.commit()
    root.rollback()
    assert store.transaction_outcome(owner, first).status is Status.NOT_COMMITTED
    assert store.transaction_outcome(
        child._unit.identity, second
    ) == TransactionOutcome(Status.COMMITTED, 1)
    root.start_transaction()
    noop = root._tx.identity
    assert noop != first
    root.commit()
    assert store.transaction_outcome(owner, noop).status is Status.NOT_COMMITTED
    root.start_transaction()
    effective = root._tx.identity
    root.get_instance(instance).set_property("value", V(4, T.NUMBER))
    number = root.commit()
    assert _fresh(store).transaction_outcome(owner, effective) == TransactionOutcome(
        Status.COMMITTED, number
    )


def test_store_properties_are_historical_and_unit_local():
    _, root, _, _ = _world(MemoryStorage)
    root.start_transaction()
    root.set_store_property("setting", V(1, T.NUMBER))
    old = root.commit()
    child = root.create_handle(Mode.OVERLAY)
    with pytest.raises(NotThere):
        child.get_store_property("setting")
    root.start_transaction()
    root.set_store_property("setting", V(2, T.NUMBER))
    root.commit()
    assert root.at(old).get_store_property("setting") == V(1, T.NUMBER)


def test_overlay_current_full_version_differs_from_recorded_local_base():
    _, root, _, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(1, T.NUMBER))
    root.commit()
    child = root.create_handle(Mode.OVERLAY)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(2, T.NUMBER))
    root.commit()
    assert child.at(child.get_version()).get_instance(instance).get_property(
        "value"
    ) == V(2, T.NUMBER)
    assert child.at(0).get_instance(instance).get_property("value") == V(1, T.NUMBER)
    fixed = child.at(0)
    with pytest.raises(NotThere):
        fixed.at(child.get_version())


def test_merge_creation_schema_reference_cycles_and_atomic_failure():
    _, root, concept, _ = _world(MemoryStorage)
    child = root.create_handle(Mode.OVERLAY)
    child.start_transaction()
    c = child.get_instance(concept)
    c.define_property("ref", T.CONCEPT_INSTANCE, False)
    a, b = c.create_instance(), c.create_instance()
    child.get_instance(a).set_property("ref", V(b, T.CONCEPT_INSTANCE))
    child.get_instance(b).set_property("ref", V(a, T.CONCEPT_INSTANCE))
    child.commit()
    child.merge_to_parent({PropertyKey(a, "ref", None)})
    assert root.get_instance(a).get_property("ref") == V(b, T.CONCEPT_INSTANCE)
    assert root.get_instance(b).get_property("ref") == V(a, T.CONCEPT_INSTANCE)
    before = root.get_version()
    with (
        patch("gyldan_testing.merge._validate_topology", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        child.merge()
    assert root.get_version() == before
    root.start_transaction()
    root.rollback()


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("wrong-key", "invalid_key"),
        (str(UUID(int=0)), "invalid_key"),
        (17, "wrong_value_kind"),
        (False, "wrong_value_kind"),
        (1.5, "wrong_value_kind"),
        (None, "wrong_value_kind"),
        ("", "empty_property_name"),
    ],
)
def test_schema_inheritance_rejects_wrong_entry_key_atomically(key, reason):
    _, root, parent, _ = _world(MemoryStorage)
    root.start_transaction()
    child = root.get_concept("concept").get_concept_builder("Child").build()
    instance = root.get_instance(child)
    reference = V(parent, T.CONCEPT_INSTANCE)
    before = root._tx

    with pytest.raises(NotAcceptable) as error:
        instance.set_keyed_property("extends", key, reference)

    assert error.value.reason == reason
    assert root._tx is before
    assert instance.get_property_keys("extends") == ()
    assert not root.concept_is_a(child, parent)

    instance.set_keyed_property("extends", parent, reference)
    root.commit()
    assert root.concept_is_a(child, parent)


def test_shared_name_definition_validates_concept_and_property_names():
    _, root, concept, _ = _world(MemoryStorage)
    concept_schema = root.get_concept("concept")
    property_schema = root.get_concept("property")
    name_definition = concept_schema.get_property_definition("name")
    assert (
        property_schema.get_property_definition("name").get_instance_id()
        == name_definition.get_instance_id()
    )
    assert name_definition.get_property("validator").property_type is T.STRING

    root.start_transaction()
    existing = root.get_instance(concept)
    before = root._tx
    with pytest.raises(NotAcceptable, match="validator_failed"):
        concept_schema.get_concept_builder("class").build()
    with pytest.raises(NotAcceptable, match="validator_failed"):
        existing.define_property("bad name", T.STRING, False)
    with pytest.raises(NotAcceptable, match="validator_failed"):
        existing.set_property("name", V("bad\0name", T.STRING))
    assert root._tx is before
    assert existing.get_property("name") == V("Item", T.STRING)


def test_shared_name_validator_and_its_schema_bindings_are_protected():
    _, root, _, _ = _world(MemoryStorage)
    concept_schema = root.get_concept("concept")
    property_schema = root.get_concept("property")
    name = concept_schema.get_property_definition("name")
    validator = property_schema.get_property_definition("validator")
    rule = name.get_property("validator")

    root.start_transaction()
    before = root._tx
    for edit in (
        lambda: name.remove_property("validator"),
        lambda: name.set_property("validator", V((subject != "").to_json(), T.STRING)),
        lambda: name.set_property("property_type", V("unknown", T.STRING)),
        lambda: validator.remove_property("property_type"),
        lambda: concept_schema.remove_keyed_property("properties", "name"),
        lambda: property_schema.remove_keyed_property("properties", "validator"),
    ):
        with pytest.raises(NotAcceptable, match="unsupported_validator"):
            edit()
        assert root._tx is before
    assert name.get_property("validator") == rule
    with pytest.raises(NotAcceptable, match="validator_failed"):
        concept_schema.get_concept_builder("class").build()
    concept_schema.get_concept_builder("ValidName").build()
    root.commit()
    assert root.get_concept("ValidName").get_property("name") == V("ValidName", T.STRING)


def test_property_validator_metadata_and_default_are_checked_atomically():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    item = root.get_instance(concept)
    before = root._tx
    rule = subject >= 0
    with pytest.raises(NotAcceptable, match="validator_failed"):
        item.define_property("count", T.NUMBER, False, V(-1, T.NUMBER), validator=rule)
    with pytest.raises(NotAcceptable, match="unsupported_validator"):
        item.define_property(
            "count", T.NUMBER, False, validator=subject >= field("value")
        )
    assert root._tx is before

    item.define_property("count", T.NUMBER, False, V(1, T.NUMBER), validator=rule)
    definition = item.get_property_definition("count")
    assert definition.get_property("validator") == V(rule.to_json(), T.STRING)
    before = root._tx
    with pytest.raises(NotAcceptable, match="invalid_validator"):
        definition.set_property("validator", V("{}", T.STRING))
    with pytest.raises(NotAcceptable, match="wrong_key_kind"):
        definition.set_keyed_property("validator", "rule", V(rule.to_json(), T.STRING))
    with pytest.raises(NotAcceptable, match="validator_failed"):
        definition.set_property("validator", V((subject > 1).to_json(), T.STRING))
    with pytest.raises(NotAcceptable, match="validator_failed"):
        definition.set_property("default", V(-1, T.NUMBER))
    record = root.get_instance(instance)
    with pytest.raises(NotAcceptable, match="validator_failed"):
        record.set_property("count", V(-1, T.NUMBER))
    assert root._tx is before
    assert record.get_property("count") == V(1, T.NUMBER)

    record.set_property("count", V(2, T.NUMBER))
    root.commit()
    assert record.get_property("count") == V(2, T.NUMBER)


def test_merge_applies_the_destination_property_validator():
    _, root, concept, instance = _world(MemoryStorage)
    child = root.create_handle(Mode.COW)
    child.start_transaction()
    child.get_instance(instance).set_property("value", V(-1, T.NUMBER))
    child.commit()

    root.start_transaction()
    root.get_instance(concept).define_property(
        "value", T.UNKNOWN, False, validator=subject >= 0
    )
    root.commit()
    before = root.get_version()
    with pytest.raises(NotAcceptable, match="validator_failed"):
        child.merge()
    assert root.get_version() == before
    with pytest.raises(NotThere):
        root.get_instance(instance).get_property("value")


def test_property_regex_validator_uses_full_match():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(concept).define_property(
        "code", T.STRING, False, validator=subject.matches_regex(r"[A-Z]{2}")
    )
    record = root.get_instance(instance)
    with pytest.raises(NotAcceptable, match="validator_failed"):
        record.set_property("code", V("AA-1", T.STRING))
    record.set_property("code", V("AA", T.STRING))
    root.commit()
    assert record.get_property("code") == V("AA", T.STRING)


def test_schema_inheritance_diamond_cycles_and_conflicts():
    _, root, concept, _ = _world(MemoryStorage)
    root.start_transaction()
    meta = root.get_concept("concept")
    left = meta.get_concept_builder("Left").build()
    right = meta.get_concept_builder("Right").build()
    leaf = meta.get_concept_builder("Diamond").build()
    root.get_instance(left).set_keyed_property(
        "extends", concept, V(concept, T.CONCEPT_INSTANCE)
    )
    root.get_instance(right).set_keyed_property(
        "extends", concept, V(concept, T.CONCEPT_INSTANCE)
    )
    root.get_instance(leaf).set_keyed_property(
        "extends", left, V(left, T.CONCEPT_INSTANCE)
    )
    root.get_instance(leaf).set_keyed_property(
        "extends", right, V(right, T.CONCEPT_INSTANCE)
    )
    assert set(root.get_instance(leaf).get_property_definitions()) == {
        "value",
        "entries",
    }
    with pytest.raises(NotAcceptable, match="concept_cycle"):
        root.get_instance(concept).set_keyed_property(
            "extends", leaf, V(leaf, T.CONCEPT_INSTANCE)
        )
    with pytest.raises(NotAcceptable, match="definition_conflict"):
        root.get_instance(left).define_property("value", T.STRING, False)
    assert set(root.get_instance(left).get_property_definitions()) == {
        "value",
        "entries",
    }
    root.commit()
    cursor = root.instances_of(concept)
    assert len(list(cursor)) == 1


def test_shared_definition_revision_and_rejected_helper_retains_prior_edits():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    c = root.get_instance(concept)
    definition = c.define_property("shared", T.STRING, False, V("before", T.STRING))
    other = root.get_concept("concept").get_concept_builder("Other").build()
    root.get_instance(other).use_property(definition)
    root.get_instance(instance).set_property("value", V(23, T.NUMBER))
    original = root._tx
    with (
        patch("gyldan_testing.model._validate_topology", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        c.define_property("broken", T.NUMBER, False)
    assert root._tx is original
    assert (
        c.define_property("shared", T.BIGINT, False, V(1 << 200, T.BIGINT))
        == definition
    )
    made = root.get_instance(other).create_instance()
    root.commit()
    assert root.get_instance(made).get_property("shared") == V(1 << 200, T.BIGINT)
    assert root.get_instance(instance).get_property("value") == V(23, T.NUMBER)


def test_commit_preparation_failure_publishes_nothing_releases_writer():
    _, root, _, instance = _world(MemoryStorage)
    before = root.get_version()
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(2, T.NUMBER))
    with (
        patch("gyldan_testing.storage._append", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        root.commit()
    assert root.get_version() == before
    root.start_transaction()
    root.rollback()


def test_reference_target_constraints_and_null_target_metadata():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(concept).define_property("ref", T.CONCEPT_INSTANCE, False)
    definition = root.get_instance(concept).get_property_definition("ref")
    definition.set_property("target_concept", V(concept, T.CONCEPT_INSTANCE))
    root.get_instance(instance).set_property("ref", V(instance, T.CONCEPT_INSTANCE))
    with pytest.raises(NotAcceptable, match="reference_target_mismatch"):
        root.get_instance(instance).set_property("ref", V(concept, T.CONCEPT_INSTANCE))
    with pytest.raises(NotAcceptable, match="reference_target_mismatch"):
        root.get_instance(concept).define_property(
            "ref", T.CONCEPT_INSTANCE, False, V(concept, T.CONCEPT_INSTANCE)
        )
    definition.set_property("target_concept", V(None, T.CONCEPT_INSTANCE))
    root.get_instance(instance).set_property("ref", V(concept, T.CONCEPT_INSTANCE))
    root.commit()


def test_reference_and_explicit_null_query_families_are_distinct():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    obj = root.get_instance(instance)
    obj.set_property("value", V(None, T.CONCEPT_INSTANCE))
    root.commit()

    def query(value):
        return list(
            root.find(
                concept, Condition.leaf(Look("value"), Predicate(TK.EQUAL, (value,)))
            )
        )

    assert query(V(None, T.CONCEPT_INSTANCE))
    assert not query(V(None, T.NULL))


def test_recursive_descriptor_graph_derived_results_and_schema_start_view():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(concept).define_property("ref", T.CONCEPT_INSTANCE, False)
    definition = root.get_instance(concept).get_property_definition("ref")
    definition.set_property("target_concept", V(concept, T.CONCEPT_INSTANCE))
    derived = root.get_concept("concept").get_concept_builder("Derived").build()
    root.get_instance(derived).set_keyed_property(
        "extends", concept, V(concept, T.CONCEPT_INSTANCE)
    )
    actual = root.get_instance(derived).create_instance()
    root.commit()
    root.start_transaction()
    root.get_instance(concept).define_property("extra", T.STRING, False)
    cursor = root.instances_of(concept)
    rows = list(cursor)
    assert [x.get_instance_id() for x in rows] == [instance, actual]
    assert rows[1].get_concept_id() == derived
    meta = cursor.metadata(rows[1])
    assert set(meta.descriptors) == {concept, derived}
    assert "extra" not in {x.name for x in meta.descriptors[derived].properties}
    with pytest.raises(TypeError):
        meta.descriptors[concept] = None
    root.commit()
    assert "extra" not in {x.name for x in meta.descriptors[derived].properties}


def test_selector_any_entry_is_existential_per_leaf_and_excludes_single():
    _, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    obj = root.get_instance(instance)
    obj.set_property("entries", V(100, T.NUMBER))
    obj.set_keyed_property("entries", 1, V(3, T.NUMBER))
    obj.set_keyed_property("entries", True, V(8, T.NUMBER))
    root.commit()

    def equal(value, kind=LookKind.ANY_ENTRY, key=None):
        return Condition.leaf(
            Look("entries", kind, key), Predicate(TK.EQUAL, (V(value, T.NUMBER),))
        )

    assert len(list(root.find(concept, equal(3) & equal(8)))) == 1
    assert not list(root.find(concept, equal(100)))
    assert list(root.find(concept, equal(3, LookKind.ENTRY, 1)))
    assert not list(root.find(concept, equal(3, LookKind.ENTRY, True)))


def test_property_read_does_not_gather_unrelated_values():
    _, root, _, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(42, T.NUMBER))
    root.get_instance(instance).set_property("entries", V("unrelated", T.STRING))
    root.commit()
    from gyldan_testing import model

    original = model._raw

    def watched(view, slot, tx=None):
        assert slot.record_id != instance or slot.property_name == "value"
        return original(view, slot, tx)

    with patch.object(model, "_raw", watched):
        assert root.get_instance(instance).get_property("value") == V(42, T.NUMBER)


def test_storage_close_session_epoch_and_process_guard():
    store, root, _, instance = _world(MemoryStorage)
    fresh = _fresh(store)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(1, T.NUMBER))
    store._close()
    with pytest.raises(NotAllowed, match="storage_closed"):
        root.get_instance(instance)
    peer = fresh.get_handle("root")
    peer.start_transaction()
    peer.rollback()
    fresh._session.pid = -1
    with pytest.raises(NotAllowed, match="forked"):
        peer.get_version()
    fresh._session.pid = os.getpid()


def test_closed_units_keep_reads_and_refuse_merge_both_directions():
    _, root, _, _ = _world(MemoryStorage)
    child = root.create_handle(Mode.OVERLAY)
    child.close()
    assert child.get_version()
    with pytest.raises(NotAllowed):
        child.merge()
    another = root.create_handle(Mode.COW)
    root.close()
    with pytest.raises(NotAllowed):
        another.merge()


def test_concurrent_first_root_and_concurrent_independent_commit_outcomes():
    store = MemoryStorage()
    sessions = [store, _fresh(store)]
    with ThreadPoolExecutor(2) as pool:
        roots = list(pool.map(lambda s: s.get_handle("root"), sessions))
    assert roots[0]._unit is roots[1]._unit
    children = [root.create_handle(Mode.OVERLAY) for root in roots]

    def change(child):
        child.start_transaction()
        attempt = child._tx.identity
        child.set_store_property("x", V(1, T.NUMBER))
        child.commit()
        return child._unit.identity, attempt

    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(change, children))
    assert all(
        store.transaction_outcome(*attempt).status is Status.COMMITTED
        for attempt in attempts
    )


def test_bootstrap_failure_does_not_claim_root_name():
    store = MemoryStorage()
    with (
        patch("gyldan_testing.storage._Handle", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        store.get_handle("failed")
    assert store.get_handle("good").get_id() == "good"


def test_history_defaults_to_current_layer_and_selects_parent_explicitly():
    _, root, _, instance = _world(MemoryStorage)
    child = root.create_handle(Mode.OVERLAY)
    assert child.previous(instance) is None
    assert child.history(instance) == ()
    assert child.history(instance, layer_uuid=root.get_version().layers[0].handle_uuid)


def test_retained_unread_state_after_injected_commit_io_failure():
    store, root, concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V("unread base", T.STRING))
    root.get_instance(instance).set_keyed_property("entries", 1, V(11, T.NUMBER))
    root.commit()
    retained = root.get_instance(instance)
    root.start_transaction()
    root.get_instance(instance).set_keyed_property("entries", 2, V(22, T.NUMBER))
    pending = root.get_instance(concept).create_instance()
    attempt, owner = root._tx.identity, root._unit.identity
    with (
        patch.object(
            type(root),
            "_prepare_publication",
            side_effect=OSError("injected I/O failure"),
        ),
        pytest.raises(OSError),
    ):
        root.commit()
    fresh = _fresh(store)
    peer = fresh.get_handle("root")
    peer.start_transaction()
    peer.get_instance(instance).set_property("value", V("new publication", T.STRING))
    peer.commit()
    assert retained.get_property("value") == V("unread base", T.STRING)
    assert retained.get_keyed_property("entries", 1) == V(11, T.NUMBER)
    assert retained.get_keyed_property("entries", 2) == V(22, T.NUMBER)
    assert root.get_instance(pending).get_concept_id() == concept
    assert fresh.transaction_outcome(owner, attempt).status is Status.UNKNOWN
    for action in (
        root.start_transaction,
        root.commit,
        root.rollback,
        lambda: root.at(0),
        lambda: store.get_handle("root"),
        lambda: retained.set_property("value", V(3, T.NUMBER)),
    ):
        with pytest.raises(NotAllowed, match="stale_after_io_failure"):
            action()


def test_full_merge_removal_and_new_concept_dependency():
    _, root, _concept, instance = _world(MemoryStorage)
    root.start_transaction()
    root.get_instance(instance).set_property("value", V(1, T.NUMBER))
    root.commit()
    child = root.create_handle(Mode.COW)
    child.start_transaction()
    child.get_instance(instance).remove_property("value")
    new_concept = (
        child.get_concept("concept").get_concept_builder("ChildConcept").build()
    )
    child.get_instance(new_concept).define_property("text", T.STRING, False)
    created = child.get_instance(new_concept).create_instance()
    child.get_instance(created).set_property("text", V("hello", T.STRING))
    child.commit()
    number = child.merge()
    with pytest.raises(NotThere):
        root.get_instance(instance).get_property("value")
    assert root.get_instance(created).get_property("text") == V("hello", T.STRING)
    assert child.merge() == number


@pytest.mark.parametrize("key", [None, False, 1, 1.0, "x", 1 << 400])
def test_round_trip_float_payload_bits_at_every_key(key):
    _, root, _, instance = _world(MemoryStorage)
    obj = root.get_instance(instance)
    for pattern in (
        "8000000000000000",
        "7ff8000000000001",
        "fff8000000000002",
        "7ff0000000000000",
    ):
        value = struct.unpack(">d", bytes.fromhex(pattern))[0]
        root.start_transaction()
        obj.set_keyed_property("entries", key, V(value, T.NUMBER))
        number = root.commit()
        actual = (
            root.at(number).get_instance(instance).get_keyed_property("entries", key)
        )
        assert struct.pack(">d", actual.value).hex() == pattern


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is not supported")
def test_real_fork_refuses_inherited_objects_without_changing_parent():
    _store, root, _, _ = _world(MemoryStorage)
    root.start_transaction()
    pid = os.fork()
    if pid == 0:
        try:
            root.get_version()
        except NotAllowed as error:
            os._exit(0 if error.reason == "forked" else 2)
        os._exit(3)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    root.rollback()
