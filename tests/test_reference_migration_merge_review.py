from dataclasses import replace

import pytest
from gyldan_core import HandleEnum, NotAcceptable, NotThere, PropertyKey
from gyldan_core import PropertyType as T
from test_live_migration import _proposal, _split, _world, metadata, number
from test_reference_migration_publication import (
    _assess,
    _captioned_record,
    _ordinary_task,
    _publish_merge_split,
    _stage,
)


def _publish(handle, subject, proposal, inputs, outputs):
    old = {
        prop.name: prop.identity for prop in handle.schema(subject)[subject].properties
    }
    new = {prop.name: prop.identity for prop in proposal.target_graph[0].properties}
    prepared, assessed = _assess(
        handle,
        replace(
            proposal,
            input_definitions=tuple(old[name] for name in inputs),
            output_definitions=tuple(new[name] for name in outputs),
        ),
    )
    assert assessed.eligible
    handle.start_transaction()
    _stage(handle, prepared, assessed)
    head = handle.get_instance(subject).get_property("migration_head").value
    handle.commit()
    return handle.get_instance(head).get_property("target_schema").value


def _overlay_target(root, step, overlay):
    pointer = root.get_instance(step).get_keyed_property("bindings", overlay.get_id())
    return root.get_instance(pointer.value).get_property("target_schema").value


def test_review_selected_in_place_output_takes_precedence_and_is_idempotent():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(181))
    child.commit()
    child_before = child.get_version()

    def transform(old, new):
        updated = old.get("seconds").value + 1
        new.set("seconds", number(updated))
        new.set("counted", number(1))

    runner.converters["Transform"] = transform
    target = _publish(
        root,
        subject,
        _proposal(root, subject, "transform", add=("counted",)),
        ("seconds",),
        ("seconds", "counted"),
    )
    before = root.get_version()
    selection = {PropertyKey(record, "seconds", None)}
    assert child.merge_to_parent(selection) == before.layers[0].change_number + 1
    assert root.get_instance(record).get_property("seconds") == number(182)
    assert root.get_instance(record).get_property("counted") == number(1)
    receipt = root.get_keyed_property("migration_applied", f"{record}/{target}")
    merged = root.get_version()
    assert child.merge_to_parent(selection) == merged.layers[0].change_number
    assert root.get_keyed_property("migration_applied", f"{record}/{target}") == receipt
    assert child.get_version() == child_before and root.get_version() == merged
    assert child.get_instance(record).get_property("seconds") == number(181)


@pytest.mark.parametrize("carry", [False, True])
def test_review_selected_converted_owner_only_carries_actual_reference_dependencies(
    carry,
):
    catalog, root, subject, _, runner = _world()
    root.start_transaction()
    root.get_instance(subject).define_property("related", T.CONCEPT_INSTANCE, False)
    other = _ordinary_task(root)
    root.commit()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    related = _captioned_record(child, other)
    builder = child.get_instance(subject).get_concept_builder("")
    builder.set_property("related", metadata.reference(related))
    builder.set_property("seconds", number(421))
    record = builder.build()
    child.commit()
    runner.converters["Split"] = _split
    step = _publish_merge_split(root, subject)
    target = root.get_instance(step).get_property("target_schema").value
    keys = {PropertyKey(record, "seconds", None)}
    if carry:
        keys.add(PropertyKey(record, "related", None))
    child.merge_to_parent(keys)

    recovered = catalog.open(name="reference").get_handle("root")
    for view in (root, recovered):
        assert view.get_instance(record).get_property("minutes") == number(7)
        assert view.get_instance(record).get_property_or("related") == (
            metadata.reference(related) if carry else None
        )
        if carry:
            assert view.get_instance(related).get_property("caption") == metadata.text(
                "kept"
            )
        else:
            with pytest.raises(NotThere, match="instance"):
                view.get_instance(related)
        pointer = view.get_keyed_property("migration_applied", f"{record}/{target}")
        assert view.get_instance(pointer.value).get_property("kind") == metadata.text(
            "created"
        )
        assert not view.in_transaction()


@pytest.mark.parametrize("all_fields", [False, True])
@pytest.mark.parametrize("mode", [HandleEnum.COW, HandleEnum.OVERLAY])
def test_review_merges_optional_schema_tail_under_existing_head(mode, all_fields):
    catalog, root, subject, (record, _), runner = _world()
    runner.converters["Split"] = _split
    head = _publish_merge_split(root, subject)
    child = root.create_handle(mode)
    child.start_transaction()
    definition = child.get_instance(subject).define_property(
        "team", T.STRING, False, metadata.text("unassigned")
    )
    child.commit()
    before = root.get_version()
    child_state = child.get_version().layers[0]
    fixed = root.snapshot(committed=True)
    if all_fields:
        change = child.merge()
    else:
        change = child.merge_to_parent({PropertyKey(subject, "properties", "team")})
    assert change == before.layers[0].change_number + 1
    assert child.get_version().layers[0] == child_state
    recovered = catalog.open(name="reference").get_handle("root")
    for view in (root, recovered):
        assert view.get_instance(subject).get_property("migration_head").value == head
        assert (
            view.get_instance(subject).get_keyed_property("properties", "team").value
            == definition
        )
    assert "team" not in fixed.get_instance(subject).get_property_definitions()
    assert fixed.get_instance(record).get_property("minutes") == number(2)


def test_review_schema_guard_rejects_overlay_collision_and_non_append_atomically():
    _, root, subject, _, runner = _world()
    legacy = root.create_handle(HandleEnum.COW)
    legacy.start_transaction()
    title = legacy.get_instance(subject).define_property("title", T.STRING, True)
    legacy.commit()
    runner.converters["Split"] = _split
    head = _publish_merge_split(root, subject)
    source = root.create_handle(HandleEnum.COW)
    source.start_transaction()
    source.get_instance(subject).define_property("team", T.STRING, False)
    source.commit()
    overlay = root.create_handle(HandleEnum.OVERLAY)
    overlay.start_transaction()
    local = overlay.get_instance(subject).define_property("team", T.NUMBER, False)
    overlay.commit()
    before, overlay_before = root.get_version(), overlay.get_version()
    for child, selector in (
        (legacy, PropertyKey(title, "required", None)),
        (source, PropertyKey(subject, "properties", "team")),
    ):
        with pytest.raises(NotAcceptable, match="migration_conflict"):
            child.merge_to_parent({selector})
        assert root.get_version() == before and overlay.get_version() == overlay_before
        assert not root.in_transaction() and not child.in_transaction()
    assert "team" not in root.get_instance(subject).get_property_definitions()
    assert root.get_instance(subject).get_property("migration_head").value == head
    assert (
        overlay.get_instance(subject).get_keyed_property("properties", "team").value
        == local
    )


def test_review_schema_guard_accepts_empty_class_inheriting_existing_head():
    _, root, subject, _, runner = _world()
    runner.converters["Split"] = _split
    head = _publish_merge_split(root, subject)
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    actual = _ordinary_task(child, parent=subject)
    child.commit()
    child.merge()
    assert root.concept_is_a(actual, subject)
    assert root.get_instance(subject).get_property("migration_head").value == head


def test_review_mixed_keyed_selection_includes_applicable_scalar_tombstone():
    _, root, subject, (record, other), runner = _world()
    root.start_transaction()
    root.get_instance(subject).define_property("parts", T.NUMBER, False, number(7))
    for identity in (record, other):
        item = root.get_instance(identity)
        item.set_property("parts", number(4))
        item.set_keyed_property("parts", "a", number(10))
    root.commit()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).remove_property("parts")
    child.get_instance(record).set_keyed_property("parts", "a", number(50))
    child.commit()

    def flatten(old, new):
        scalar = old.get("parts")
        new.set(
            "total",
            number(
                (0 if scalar is None else scalar.value) + old.get("parts", "a").value
            ),
        )

    runner.converters["Flatten"] = flatten
    proposal = _proposal(root, subject, "flatten", add=("total",), drop=("parts",))
    _publish(root, subject, proposal, ("parts",), ("total",))
    before = root.get_version()
    key = PropertyKey(record, "parts", "a")
    with pytest.raises(NotAcceptable, match="migration_dependency_missing"):
        child.merge_to_parent({key})
    assert root.get_version() == before
    assert (
        child.merge_to_parent({key, PropertyKey(record, "parts", None)})
        == before.layers[0].change_number + 1
    )
    assert root.get_instance(record).get_property("total") == number(50)


def test_review_named_merge_projects_lazy_child_only_owner_without_false_creation():
    catalog, root, subject, _, runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    builder = child.get_instance(subject).get_concept_builder("")
    builder.set_property("seconds", number(421))
    record = builder.build()
    child.commit()
    runner.converters["Split"] = _split
    step = _publish_merge_split(root, subject)
    target = root.get_instance(step).get_property("target_schema").value
    source = child.snapshot(committed=True)
    own = child.get_version().layers[0]
    before = root.get_version()
    selector = f"{record}/{target}"
    child_selector = f"{record}/{_overlay_target(root, step, child)}"
    assert source.get_instance(record).get_property("minutes") == number(7)
    assert (
        child.merge_to_parent({PropertyKey(record, "title", None)})
        == before.layers[0].change_number
    )
    with pytest.raises(NotThere, match="instance"):
        root.get_instance(record)
    keys = {PropertyKey(record, name, None) for name in ("minutes", "remainder")}
    assert child.merge_to_parent(keys) == before.layers[0].change_number + 1
    assert child.get_version().layers[0] == own
    for view in (source, child):
        with pytest.raises(NotThere, match="store_property"):
            view.get_keyed_property("migration_applied", child_selector)
    calls = len(runner.calls)
    recovered = catalog.open(name="reference").get_handle("root")
    item = recovered.get_instance(record)
    assert item.get_concept_id() == subject and item.get_instance_id() == record
    assert item.get_property("minutes") == number(7) and item.get_property(
        "remainder"
    ) == number(1)
    pointer = recovered.get_keyed_property("migration_applied", selector)
    assert recovered.get_instance(pointer.value).get_property("kind") == metadata.text(
        "created"
    )
    assert len(runner.calls) == calls and not recovered.in_transaction()


@pytest.mark.parametrize("state", ["lazy", "materialized", "tombstone"])
def test_review_merge_all_resolves_exact_approved_owned_overlay_input(state):
    catalog, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    item = child.get_instance(record)
    if state == "tombstone":
        item.remove_property("seconds")
    else:
        item.set_property("seconds", number(421))
    item.set_property("title", metadata.text("owned"))
    child.commit()

    def split(old, new):
        if old.get("seconds") is None:
            new.set("minutes", number(0))
            new.set("remainder", number(0))
        else:
            _split(old, new)

    runner.converters["Split"] = split
    step = _publish_merge_split(root, subject)
    target = root.get_instance(step).get_property("target_schema").value
    expected = number(0 if state == "tombstone" else 7)
    selector = f"{record}/{target}"
    child_selector = f"{record}/{_overlay_target(root, step, child)}"
    child_receipt = None
    if state == "materialized":
        assert child.get_instance(record).get_property("minutes") == expected
        child.commit()
        child_receipt = child.get_keyed_property("migration_applied", child_selector)
    own = child.get_version().layers[0]
    before = root.get_version()
    assert child.merge() == before.layers[0].change_number + 1
    assert child.get_version().layers[0] == own
    if child_receipt is None:
        with pytest.raises(NotThere, match="store_property"):
            child.get_keyed_property("migration_applied", child_selector)
    else:
        assert (
            child.get_keyed_property("migration_applied", child_selector)
            == child_receipt
        )
    calls = len(runner.calls)
    recovered = catalog.open(name="reference").get_handle("root")
    assert recovered.get_instance(record).get_property("minutes") == expected
    assert recovered.get_instance(record).get_property("title") == metadata.text(
        "owned"
    )
    pointer = recovered.get_keyed_property("migration_applied", selector)
    assert recovered.get_instance(pointer.value).get_property("kind") == metadata.text(
        "converted"
    )
    assert len(runner.calls) == calls and not recovered.in_transaction()


def test_review_merge_all_routes_old_output_binding_without_redoing_child_conversion():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    item = child.get_instance(record)
    item.set_property("seconds", number(421))
    item.set_property("title", metadata.text("captured input"))
    child.commit()
    fixed = child.snapshot(committed=True)

    def transform(old, new):
        _split(old, new)
        new.set("title", metadata.text("normalized"))

    runner.converters["Transform"] = transform
    _publish(
        root,
        subject,
        _proposal(
            root, subject, "transform", add=("minutes", "remainder"), drop=("seconds",)
        ),
        ("seconds",),
        ("minutes", "remainder", "title"),
    )
    child_own = child.get_version().layers[0]
    calls = len(runner.calls)
    child.merge()
    merged_calls = runner.calls[calls:]
    assert len(merged_calls) == 2
    assert all(
        call.handle == root.get_version().layers[0].handle_uuid for call in merged_calls
    )
    assert root.get_instance(record).get_property("minutes") == number(7)
    assert root.get_instance(record).get_property("title") == metadata.text(
        "normalized"
    )
    assert fixed.get_instance(record).get_property("title") == metadata.text(
        "captured input"
    )
    assert child.get_version().layers[0] == child_own
