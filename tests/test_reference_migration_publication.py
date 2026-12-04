from dataclasses import replace
from json import loads
from uuid import uuid4

import pytest
from gyldan_core import (
    Condition,
    HandleEnum,
    MigrationFailed,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyDescriptor,
    PropertyKey,
    SchemaChanged,
    WriterBusy,
)
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core import Test as Predicate
from gyldan_core.migrations import ValidatorRetention, encode_version
from gyldan_core.validation import value
from gyldan_testing import _migration_metadata as metadata
from test_live_migration import _proposal, _settings, _split, _world, number

from gyldan import ObjectHandle, instance_id


def _assess(handle, proposal):
    prepared = handle.prepare_schema_change(proposal)
    return prepared, handle.check_migrations(prepared, lambda row: True)


def _stage(handle, prepared, assessment):
    handle.stage_schema_change(handle.transaction_info().attempt, prepared, assessment)


def _split_proposal(handle, subject):
    return _proposal(
        handle, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
    )


def test_secondary_overlay_materializes_migration_and_retains_frozen_view():
    catalog, root, subject, (record, _), runner = _world()
    publisher = root.create_handle(HandleEnum.OVERLAY)
    owner = root.create_handle(HandleEnum.OVERLAY)
    live = owner.create_handle(links=((owner, HandleEnum.OVERLAY), (publisher, HandleEnum.OVERLAY)))
    frozen = owner.create_handle(links=((owner, HandleEnum.OVERLAY), (publisher, HandleEnum.COW)))
    earlier = live.snapshot(committed=True)
    runner.converters["Split"] = _split
    prepared, assessed = _assess(publisher, _split_proposal(publisher, subject))
    assert assessed.complete and assessed.eligible
    publisher.start_transaction()
    _stage(publisher, prepared, assessed)
    publisher.commit()

    read_only = catalog.open(name="reference", read_only=True).get_handle("root")
    peer = next(handle for handle in read_only.iterator() if handle.get_id() == live.get_id())
    peer.set_migration_runner(runner)
    with pytest.raises(NotAllowed, match="migration_requires_write"):
        peer.get_instance(record).get_property("minutes")

    assert live.get_instance(record).get_property("minutes") == number(2)
    live.rollback()
    assert not live.in_transaction()
    matches = live.find(subject, Condition.leaf("minutes", Predicate.one_of((number(2),))))
    assert [item.get_instance_id() for item in matches] == [record]
    live.commit()

    assert earlier.get_instance(record).get_property("seconds") == number(125)
    assert frozen.get_instance(record).get_property("seconds") == number(125)
    reopened = catalog.open(name="reference").get_handle("root")
    receiver = next(handle for handle in reopened.iterator() if handle.get_id() == live.get_id())
    assert receiver.get_instance(record).get_property("minutes") == number(2)
    assert not receiver.in_transaction()


def test_split_publication_uses_caller_attempt_and_reopens_stored_authority():
    catalog, root, subject, (identity, other), runner = _world()
    _, settings = _settings(root)
    objects = ObjectHandle(root)
    held = objects.get(identity)
    fixed = root.snapshot(committed=True)
    overlay = root.create_handle(HandleEnum.OVERLAY)
    retained = root.create_handle(HandleEnum.COW)
    cow_version = retained.get_version()
    initial = root.get_version()
    runner.converters["Split"] = _split
    proposal = _split_proposal(root, subject)

    prepared, assessed = _assess(root, proposal)
    assert assessed.eligible and not root.in_transaction()
    root.start_transaction()
    caller = root.transaction_info()
    _stage(root, prepared, assessed)
    assert root.transaction_info().attempt == caller.attempt
    assert root.transaction_info().base == initial == root.get_version()
    calls = len(runner.calls)
    assert root.describe_instance(identity).class_schema_view != initial
    assert (
        root.describe_instance(settings.get_instance_id()).class_schema_view == initial
    )
    unrelated = root.instances_of(settings.get_concept_id())
    assert unrelated.metadata(next(iter(unrelated))).class_schema_view == initial
    assert len(runner.calls) == calls and not root._tx.materialized
    assert held.minutes == 2 and objects.get(identity) is held
    assert root.snapshot(committed=True).get_instance(identity).get_property(
        "seconds"
    ) == number(125)
    assert root.snapshot().get_instance(identity).get_property("minutes") == number(2)
    assert overlay.get_instance(identity).get_property("seconds") == number(125)
    aborted = root.get_instance(subject).get_property("migration_head").value
    root.rollback()
    assert held.seconds == 125 and root.get_version() == initial
    with pytest.raises(NotThere, match="instance"):
        root.get_instance(aborted)

    prepared, assessed = _assess(root, proposal)
    root.start_transaction()
    settings.set_property("notes", metadata.text("caller pending"))
    _stage(root, prepared, assessed)
    held.minutes = 40
    created = objects.create("Run", minutes=10, remainder=11)
    created_id = instance_id(created)
    step = root.get_instance(subject).get_property("migration_head").value
    migration = root.get_instance(step)
    old = migration.get_property("source_schema").value
    target = migration.get_property("target_schema").value
    assert migration.get_property("assessment_digest") == metadata.text(
        assessed._digest.hex()
    )
    assert migration.get_property("python_source") == metadata.text(
        proposal.script.source
    )
    objects.commit()

    reopened = catalog.open(name="reference").get_handle("root")
    assert reopened.get_instance(subject).get_property(
        "migration_head"
    ) == metadata.reference(step)
    physical, _ = reopened._read()
    assert metadata.snapshot(physical, old, subject).anchor == initial
    assert metadata.snapshot(physical, target, subject).anchor == reopened.get_version()
    assert reopened.get_instance(settings.get_instance_id()).get_property(
        "notes"
    ) == metadata.text("caller pending")
    calls = len(runner.calls)
    assert reopened.get_instance(identity).get_property("minutes") == number(40)
    assert reopened.get_instance(created_id).get_property("remainder") == number(11)
    assert len(runner.calls) == calls and not reopened.in_transaction()
    with pytest.raises(NotAllowed, match="migration_runner_unavailable"):
        reopened.get_instance(other)
    assert fixed.get_instance(identity).get_property("seconds") == number(125)
    assert retained.get_version() == cow_version
    assert retained.get_instance(identity).get_property("seconds") == number(125)
    root_version = reopened.get_version()
    assert overlay.get_instance(other).get_property("minutes") == number(3)
    overlay.commit()
    child = next(
        handle for handle in reopened.iterator() if handle.get_id() == overlay.get_id()
    )
    assert child.get_instance(other).get_property("minutes") == number(3)
    assert reopened.get_version() == root_version and not child.in_transaction()


def test_default_only_publication_and_strict_validator_refusal():
    _, root, subject, (identity, _), _ = _world()
    current = root.schema(subject)[subject]
    failing = tuple(
        replace(
            prop,
            metadata=(
                (*prop.metadata, ("validator", metadata.text((value >= 130).to_json())))
            ),
        )
        if prop.name == "seconds"
        else prop
        for prop in current.properties
    )
    proposal = replace(
        _split_proposal(root, subject),
        target_graph=(replace(current, properties=failing),),
        script=None,
        validator_policy=ValidatorRetention.REQUIRE_REPAIR,
    )
    prepared, failed = _assess(root, proposal)
    assert failed.complete and not failed.eligible and failed.blocking_count == 1
    root.start_transaction()
    before = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(root, prepared, failed)
    assert root.transaction_info() == before
    root.rollback()

    prop = PropertyDescriptor(
        str(uuid4()), "group", T.STRING, True, metadata.text("team")
    )
    plan = replace(
        proposal,
        target_graph=(replace(current, properties=(*current.properties, prop)),),
    )
    prepared, allowed = _assess(root, plan)
    assert allowed.eligible and allowed.runtime_digest is None
    root.start_transaction()
    _stage(root, prepared, allowed)
    objects = ObjectHandle(root)
    assert objects.get(identity).group == "team"
    assert root.get_instance(identity).get_property_or("group") is None
    root.commit()
    assert objects.get(identity).group == "team" and not root.in_transaction()


def test_bytes_defaults_reopen_from_canonical_migration_metadata():
    catalog, root, subject, _, _ = _world()
    current = root.schema(subject)[subject]
    defaults = {"empty_payload": V(b"", T.BYTES), "payload": V(b"\x00\xaf\xff", T.BYTES)}
    fields = tuple(
        PropertyDescriptor(str(uuid4()), name, T.BYTES, False, default)
        for name, default in defaults.items()
    )
    proposal = replace(
        _split_proposal(root, subject),
        target_graph=(replace(current, properties=(*current.properties, *fields)),),
        script=None,
    )
    prepared, assessed = _assess(root, proposal)
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()

    reopened = catalog.open(name="reference").get_handle("root")
    step = reopened.get_instance(subject).get_property("migration_head").value
    target = reopened.get_instance(step).get_property("target_schema").value
    graph = loads(reopened.get_instance(target).get_property("graph").value)
    encoded = {
        field["name"]: field["default_value"]
        for concept in graph
        for field in concept["properties"]
        if field["name"] in defaults
    }
    assert encoded == {"empty_payload": ["bytes", ""], "payload": ["bytes", "00afff"]}
    physical, _ = reopened._read()
    restored = metadata.snapshot(physical, target, subject)
    assert {
        field.name: field.default
        for concept in restored.graph
        for field in concept.properties
        if field.name in defaults
    } == defaults


def test_bulk_migration_attaches_once_after_all_selected_records_pass():
    catalog, root, subject, (current, earlier), runner = _world()
    settings_id, settings = _settings(root)
    root.start_transaction()
    builder = root.get_concept("concept").get_concept_builder("DerivedRun")
    builder.set_keyed_property("extends", subject, metadata.reference(subject))
    derived = builder.build()
    waiting = {}
    for seconds in (251, 317):
        record = root.get_instance(derived).create_instance()
        root.get_instance(record).set_property("seconds", number(seconds))
        waiting[record] = seconds
    root.commit()
    prior = root.snapshot(committed=True)
    last = max(waiting)
    fail_last = False

    def convert(old, new):
        if fail_last:
            with pytest.raises(NotAllowed, match="migration_transaction_control"):
                root.run_migrations(subject)
            if old.uuid == last:
                new.set("minutes", metadata.text("invalid"))
        _split(old, new)

    runner.converters["Split"] = convert
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    step = root.get_instance(subject).get_property("migration_head").value
    root.commit()
    target = root.get_instance(step).get_property("target_schema").value

    def selector(record):
        return f"{record}/{target}"

    assert root.get_instance(current).get_property("minutes") == number(2)
    root.commit()
    before = root.get_version()
    calls = len(runner.calls)
    read_only = catalog.open(name="reference", read_only=True).get_handle("root")
    for view, reason in (
        (root, "no_transaction"),
        (root.snapshot(committed=True), "fixed"),
        (read_only, "read_only"),
    ):
        with pytest.raises(NotAllowed, match=reason):
            view.run_migrations(subject)
        assert view.get_version() == before and not view.in_transaction()
    assert len(runner.calls) == calls

    root.start_transaction()
    assert root.get_instance(earlier).get_property("minutes") == number(3)
    settings.set_property("notes", metadata.text("pending"))
    pending = root.transaction_info()
    existing = root.get_keyed_property("migration_applied", selector(earlier))
    calls = len(runner.calls)
    fail_last = True
    with pytest.raises(MigrationFailed) as failed:
        root.run_migrations(subject)
    assert failed.value.record_uuid == last and failed.value.property == "minutes"
    assert [call.record for call in runner.calls[calls:]] == sorted(waiting)
    assert root.transaction_info() == pending and root.get_version() == before
    assert root.get_keyed_property("migration_applied", selector(earlier)) == existing
    assert settings.get_property("notes") == metadata.text("pending")
    for record in waiting:
        with pytest.raises(NotThere, match="store_property"):
            root.get_keyed_property("migration_applied", selector(record))

    fail_last = False
    assert root.run_migrations(subject) == len(waiting)
    calls = len(runner.calls)
    assert root.run_migrations(subject) == 0 and len(runner.calls) == calls
    assert root.transaction_info() == pending
    for record, seconds in waiting.items():
        assert root.get_instance(record).get_property("minutes") == number(
            seconds // 60
        )
        assert prior.get_instance(record).get_property("seconds") == number(seconds)
    assert len(runner.calls) == calls
    root.rollback()
    assert root.get_version() == before and not root.in_transaction()
    assert settings.get_property_or("notes") is None
    for record in (earlier, *waiting):
        with pytest.raises(NotThere, match="store_property"):
            root.get_keyed_property("migration_applied", selector(record))

    root.start_transaction()
    assert root.run_migrations(subject) == len(waiting) + 1
    root.commit()
    reopened = catalog.open(name="reference").get_handle("root")
    for record, seconds in ((current, 125), (earlier, 187), *waiting.items()):
        instance = reopened.get_instance(record)
        assert instance.get_property("minutes") == number(seconds // 60)
        assert instance.get_property("remainder") == number(seconds % 60)
        assert reopened.get_keyed_property("migration_applied", selector(record))
    assert reopened.get_instance(settings_id).get_property_or("notes") is None
    assert (
        not reopened.in_transaction() and len(runner.calls) == calls + len(waiting) + 1
    )

    overlay = reopened.create_handle(HandleEnum.OVERLAY)
    overlay.start_transaction()
    builder = overlay.get_instance(subject).get_concept_builder("")
    builder.set_property("minutes", number(6))
    builder.set_property("remainder", number(7))
    created = builder.build()
    created_receipt = overlay.get_keyed_property("migration_applied", selector(created))
    settings_type = settings.get_concept_id()
    unrelated = overlay.get_instance(settings_type).create_instance()
    pending = overlay.transaction_info()
    assert overlay.run_migrations(subject) == overlay.run_migrations(settings_type) == 0
    assert overlay.transaction_info() == pending
    assert (
        overlay.get_keyed_property("migration_applied", selector(created))
        == created_receipt
    )
    assert overlay.get_instance(created_receipt.value).get_property(
        "kind"
    ) == metadata.text("created")
    for record in (current, earlier, *waiting, unrelated):
        with pytest.raises(NotThere, match="store_property"):
            overlay.get_keyed_property("migration_applied", selector(record))
    overlay.rollback()


def test_stage_requires_original_endpoint_attempt_and_issued_complete_token():
    catalog, root, subject, _, runner = _world()
    runner.converters["Split"] = _split
    proposal = _split_proposal(root, subject)
    prepared, assessed = _assess(root, proposal)
    incomplete = root.check_migrations(prepared, lambda row: False)
    fixed = root.snapshot(committed=True)
    read_only = catalog.open(name="reference", read_only=True).get_handle("root")
    for view, reason in ((fixed, "fixed"), (read_only, "read_only")):
        with pytest.raises(NotAllowed, match=reason):
            view.stage_schema_change(str(uuid4()), prepared, assessed)
    with pytest.raises(NotAllowed, match="no_transaction"):
        root.stage_schema_change(str(uuid4()), prepared, assessed)
    other = catalog.open(name="reference").get_handle("root")
    other.set_migration_runner(runner)
    other.start_transaction()
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(other, prepared, assessed)
    other.rollback()
    root.start_transaction()
    before = root.transaction_info()
    for candidate, token in (
        (replace(prepared), assessed),
        (prepared, replace(assessed)),
    ):
        with pytest.raises(NotAllowed, match="migration_token_stale"):
            _stage(root, candidate, token)
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        root.stage_schema_change(str(uuid4()), prepared, assessed)
    with pytest.raises(NotAllowed, match="migration_scan_incomplete"):
        _stage(root, prepared, incomplete)
    assert root.transaction_info() == before
    root.rollback()


@pytest.mark.parametrize("delta", ["data", "creation", "schema"])
def test_stage_refuses_related_old_pending_delta_and_keeps_caller_work(delta):
    _, root, subject, (record, _), runner = _world()
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    if delta == "data":
        root.get_instance(record).set_property("seconds", number(42))
    elif delta == "creation":
        definition = root.get_instance(subject).get_concept_builder("")
        definition.set_property("seconds", number(30))
        created = definition.build()
    else:
        root.get_instance(subject).define_property("title", T.STRING, True)
    old = root._tx
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(root, prepared, assessed)
    assert root._tx is old
    root.commit()
    if delta == "data":
        assert root.get_instance(record).get_property("seconds") == number(42)
    elif delta == "creation":
        assert root.get_instance(created).get_property("seconds") == number(30)


def test_old_pending_edit_cannot_change_an_inherited_observation_origin():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    runner.converters["Split"] = _split
    prepared, assessed = _assess(child, _split_proposal(child, subject))
    assert assessed.eligible
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(125))
    before = child.transaction_info()
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(child, prepared, assessed)
    assert child.transaction_info() == before
    child.rollback()


def test_identity_publication_checks_prior_assessed_python_and_old_materialization():
    _, root, subject, (record, _), runner = _world()
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()

    current = root.schema(subject)[subject]
    team = PropertyDescriptor(
        str(uuid4()), "team", T.STRING, False, metadata.text("unset")
    )
    plan = replace(
        prepared.proposal,
        name="add_team",
        script=None,
        target_graph=(replace(current, properties=(*current.properties, team)),),
    )
    prepared, assessed = _assess(root, plan)
    assert assessed.eligible and assessed.runtime_digest is not None
    root.start_transaction()
    assert root.get_instance(record).get_property("minutes") == number(2)
    before = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(root, prepared, assessed)
    assert root.transaction_info() == before
    root.rollback()

    root.start_transaction()
    before = root.transaction_info()
    manifest = runner.runtime_manifest
    runner.runtime_manifest = lambda: "{}"
    with pytest.raises(NotAllowed, match="migration_runtime_mismatch"):
        _stage(root, prepared, assessed)
    assert root.transaction_info() == before
    runner.runtime_manifest = manifest
    _stage(root, prepared, assessed)
    assert root.get_instance(record).get_property("team") == metadata.text("unset")
    root.commit()
    assert root.get_instance(record).get_property("minutes") == number(2)


@pytest.mark.parametrize(
    "delta", ["unrelated_write", "close", "new_child", "retained_write"]
)
def test_current_committed_topology_and_versions_invalidate_assessment(delta):
    _, root, subject, _, runner = _world()
    child = root.create_handle(
        HandleEnum.COW if delta == "retained_write" else HandleEnum.OVERLAY
    )
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    if delta == "close":
        child.close()
    elif delta == "new_child":
        child.create_handle(HandleEnum.OVERLAY)
    else:
        child.start_transaction()
        child.set_store_property("status", metadata.text("newer"))
        child.commit()
    root.start_transaction()
    before = root._tx
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(root, prepared, assessed)
    assert root._tx is before
    root.rollback()


def test_contended_reservations_release_extras_and_stage_holds_every_writer():
    _, root, subject, _, runner = _world()
    first, last = sorted(
        (root.create_handle(HandleEnum.OVERLAY) for _ in range(2)),
        key=lambda child: child.get_id(),
    )
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    last.start_transaction()
    root.start_transaction()
    original = root.transaction_info()
    with pytest.raises(WriterBusy, match="writer_busy"):
        _stage(root, prepared, assessed)
    assert root.transaction_info() == original
    first.start_transaction()
    first.rollback()
    last.rollback()
    _stage(root, prepared, assessed)
    for child in (first, last):
        with pytest.raises(WriterBusy, match="writer_busy"):
            child.start_transaction()
        with pytest.raises(WriterBusy, match="writer_busy"):
            child.create_handle(HandleEnum.OVERLAY)
        with pytest.raises(WriterBusy, match="writer_busy"):
            child.close()
    root.rollback()
    for child in (first, last):
        child.start_transaction()
        child.rollback()


@pytest.mark.parametrize("change", ["schema", "runtime"])
def test_final_seal_refuses_changed_authority_and_releases_reservations(change):
    _, root, subject, _, runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    if change == "runtime":
        manifest = runner.runtime_manifest
        original = root.transaction_info()
        runner.runtime_manifest = lambda: "{}"
        with pytest.raises(NotAllowed, match="migration_runtime_mismatch"):
            _stage(root, prepared, assessed)
        assert root.transaction_info() == original
        runner.runtime_manifest = manifest
    _stage(root, prepared, assessed)
    before = root.get_version()
    if change == "schema":
        root.get_instance(subject).define_property("minutes", T.NUMBER, False)
        with pytest.raises(SchemaChanged, match="schema_changed"):
            root.commit()
    else:
        runner.runtime_manifest = lambda: "{}"
        with pytest.raises(NotAllowed, match="migration_runtime_mismatch"):
            root.commit()
    assert not root.in_transaction() and root.get_version() == before
    child.start_transaction()
    child.rollback()


def test_failed_commit_stales_endpoint_and_leaves_reopened_units_unreserved(
    monkeypatch,
):
    catalog, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    _stage(root, prepared, assessed)
    step = root.get_instance(subject).get_property("migration_head").value
    attempt = root.transaction_info().attempt

    def fail(_):
        raise OSError("injected publication failure")

    with monkeypatch.context() as guard:
        guard.setattr(root, "_prepare_publication", fail)
        with pytest.raises(OSError, match="injected publication failure"):
            root.commit()
    with pytest.raises(NotAllowed, match="stale_after_io_failure"):
        root.stage_schema_change(attempt, prepared, assessed)
    reopened = catalog.open(name="reference").get_handle("root")
    assert reopened.get_instance(record).get_property("seconds") == number(125)
    with pytest.raises(NotThere, match="instance"):
        reopened.get_instance(step)
    reopened.start_transaction()
    reopened.rollback()
    fresh_child = next(
        handle for handle in reopened.iterator() if handle.get_id() == child.get_id()
    )
    fresh_child.start_transaction()
    fresh_child.rollback()


def test_direct_schema_tail_keeps_the_head_and_rejects_reinterpretation():
    _, root, subject, (record, _), runner = _world()
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()
    step = root.get_instance(subject).get_property("migration_head")
    instance = root.get_instance(subject)
    root.start_transaction()
    instance.define_property("team", T.STRING, False, metadata.text("unassigned"))
    root.commit()
    assert root.get_instance(subject).get_property("migration_head") == step
    assert root.get_instance(record).get_property("team") == metadata.text("unassigned")
    root.commit()
    # Seconds still exists as uninterpreted raw storage under the split head.
    root.start_transaction()
    instance.define_property("seconds", T.NUMBER, False)
    with pytest.raises(SchemaChanged, match="schema_changed"):
        root.commit()
    assert root.get_instance(subject).get_property("migration_head") == step
    root.start_transaction()
    instance.define_property("title", T.STRING, True)
    with pytest.raises(SchemaChanged, match="schema_changed"):
        root.commit()


def test_direct_tail_checks_structural_fallback_through_unchanged_overlay_graph():
    _, root, subject, _, runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    child.get_instance(subject).define_property("label", T.STRING, False)
    child.commit()
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()
    child_version = child.get_version()
    root.start_transaction()
    root.get_instance(subject).define_property("label", T.NUMBER, False)
    with pytest.raises(NotAcceptable, match="migration_conflict"):
        root.commit()
    assert child.get_version() == child_version


def test_parent_split_refuses_an_overlay_head_and_preserves_its_receipt():
    catalog, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.OVERLAY)
    previous_root = root.snapshot(committed=True)
    previous_child = child.snapshot(committed=True)
    current = child.schema(subject)[subject]
    note = PropertyDescriptor(
        str(uuid4()), "note", T.STRING, False, metadata.text("local")
    )
    local = replace(
        _split_proposal(child, subject),
        name="add_note",
        script=None,
        target_graph=(replace(current, properties=(*current.properties, note)),),
    )
    prepared, assessed = _assess(child, local)
    assert assessed.eligible
    child.start_transaction()
    _stage(child, prepared, assessed)
    assert child.get_instance(record).get_property("note") == metadata.text("local")
    head = child.get_instance(subject).get_property("migration_head")
    target = child.get_instance(head.value).get_property("target_schema").value
    selector = f"{record}/{target}"
    receipt = child.get_keyed_property("migration_applied", selector)
    child.commit()
    root_version, child_version = root.get_version(), child.get_version()
    noted_child = child.snapshot(committed=True)

    runner.converters["Split"] = _split
    prepared = root.prepare_schema_change(_split_proposal(root, subject))
    rows = []

    def record_row(row):
        rows.append(row)
        return True

    assessed = root.check_migrations(prepared, record_row)
    assert assessed.complete and not assessed.eligible
    child_id = child_version.layers[0].handle_uuid
    assert any(
        row.handle == child_id
        and row.actual_concept == subject
        and row.reason == "migration_conflict"
        and row.blocks_publication
        for row in rows
    )
    root.start_transaction()
    original = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        _stage(root, prepared, assessed)
    assert root.transaction_info() == original
    root.rollback()

    reopened = catalog.open(name="reference").get_handle("root")
    overlay = next(
        handle for handle in reopened.iterator() if handle.get_id() == child.get_id()
    )
    assert (
        reopened.get_version() == root_version
        and overlay.get_version() == child_version
    )
    assert reopened.get_instance(subject).get_property_or("migration_head") is None
    assert overlay.get_instance(subject).get_property("migration_head") == head
    assert overlay.get_keyed_property("migration_applied", selector) == receipt
    with pytest.raises(NotThere, match="store_property"):
        reopened.get_keyed_property("migration_applied", selector)
    for view in (previous_root, previous_child, reopened, overlay, noted_child):
        assert view.get_instance(record).get_property("seconds") == number(125)
        with pytest.raises(NotAcceptable, match="undefined_property"):
            view.get_instance(record).get_property("minutes")
    assert overlay.get_instance(record).get_property("note") == metadata.text("local")
    assert noted_child.get_instance(record).get_property("note") == metadata.text(
        "local"
    )
    assert previous_child.get_instance(record).get_property_or("note") is None
    assert not overlay.in_transaction() and not reopened.in_transaction()


def test_publication_reports_incompatible_heads_in_concept_ancestry():
    _, root, subject, _, runner = _world()
    root.start_transaction()
    sibling = root.get_concept("concept").get_concept_builder("Peer").build()
    root.commit()
    previous = root.schema(sibling)[sibling]
    note = PropertyDescriptor(str(uuid4()), "note", T.STRING, False, None)
    identity = replace(
        _split_proposal(root, sibling),
        name="peer_note",
        script=None,
        target_graph=(replace(previous, properties=(*previous.properties, note)),),
    )
    before, token = _assess(root, identity)
    assert token.eligible
    root.start_transaction()
    _stage(root, before, token)
    root.commit()

    root.start_transaction()
    builder = root.get_concept("concept").get_concept_builder("Mixed")
    for parent in (subject, sibling):
        builder.set_keyed_property("extends", parent, metadata.reference(parent))
    mixed = builder.build()
    root.commit()

    runner.converters["Split"] = _split
    prepared = root.prepare_schema_change(_split_proposal(root, subject))
    rows = []

    def report(row):
        rows.append(row)
        return True

    assessed = root.check_migrations(prepared, report)
    assert assessed.complete and not assessed.eligible
    assert any(
        row.actual_concept == mixed
        and row.reason == "migration_conflict"
        and row.blocks_publication
        for row in rows
    )


@pytest.mark.parametrize("protected", [False, True])
def test_ordinary_unrelated_schema_commit_keeps_its_captured_ancestor(protected):
    _, root, subject, _, runner = _world(install=protected)
    identity, settings = _settings(root)
    if protected:
        runner.converters["Split"] = _split
        prepared, assessed = _assess(root, _split_proposal(root, subject))
        root.start_transaction()
        _stage(root, prepared, assessed)
        root.commit()
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    original = child.transaction_info().base
    child.get_instance(settings.get_concept_id()).define_property(
        "caption", T.STRING, False
    )
    child.get_instance(identity).set_property("caption", metadata.text("local"))

    root.start_transaction()
    root.set_store_property("status", metadata.text("independent"))
    root.commit()
    assert root.get_version().layers != original.layers[1:]
    committed = child.commit()
    assert child.get_instance(identity).get_property("caption") == metadata.text(
        "local"
    )
    stored = child.at(committed)
    assert stored.get_version().layers[1:] == original.layers[1:]
    assert stored.get_instance(identity).get_property("caption") == metadata.text(
        "local"
    )


def test_ordinary_compatible_tail_does_not_reserve_retained_cow():
    _, root, subject, _, runner = _world()
    runner.converters["Split"] = _split
    prepared, assessed = _assess(root, _split_proposal(root, subject))
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()
    cow = root.create_handle(HandleEnum.COW)
    retained = cow.get_version()
    cow.start_transaction()
    root.start_transaction()
    root.get_instance(subject).define_property(
        "team", T.STRING, False, metadata.text("unset")
    )
    root.commit()
    assert cow.get_version() == retained
    assert "team" in root.get_instance(subject).get_property_definitions()
    assert "team" not in cow.get_instance(subject).get_property_definitions()
    cow.rollback()


def _note_proposal(root, subject, field="note"):
    current = root.schema(subject)[subject]
    note = PropertyDescriptor(str(uuid4()), field, T.STRING, False, None)
    return replace(
        _split_proposal(root, subject),
        name=field,
        script=None,
        target_graph=(replace(current, properties=(*current.properties, note)),),
    )


def _publish_note(root, subject, field="note"):
    prepared, token = _assess(root, _note_proposal(root, subject, field))
    assert token.eligible
    root.start_transaction()
    _stage(root, prepared, token)
    root.commit()
    return root.get_instance(subject).get_property("migration_head").value


def test_cow_publishes_and_materializes_local_chain_at_its_exact_birth():
    catalog, root, subject, (record, _), runner = _world()
    parent_birth = root.get_version()
    cow = root.create_handle(HandleEnum.COW)
    birth = cow.get_version()
    assert birth.layers[1:] == parent_birth.layers
    cow.start_transaction()
    cow.get_instance(record).set_property("seconds", number(191))
    cow.commit()
    old = cow.get_version()

    root.start_transaction()
    root.get_instance(record).set_property("seconds", number(433))
    root.commit()
    parent_step = _publish_note(root, subject)
    parent_latest = root.get_version()
    assert cow.get_version() == old and parent_latest != parent_birth
    with pytest.raises(NotThere, match="instance"):
        cow.get_instance(parent_step)

    fail_last = False

    def combine(old, new):
        assert old.get("seconds") is None
        new.set(
            "duration",
            number(old.get("minutes").value * 60 + old.get("remainder").value),
        )

    def scale(old, new):
        assert old.get("minutes") is None and old.get("remainder") is None
        if fail_last:
            raise ValueError("late step failed")
        new.set("milliseconds", number(old.get("duration").value * 1_000))

    runner.converters.update(Split=_split, Combine=combine, Scale=scale)
    steps, schemas = [], []
    for name, added, removed in (
        ("split", ("minutes", "remainder"), ("seconds",)),
        ("combine", ("duration",), ("minutes", "remainder")),
        ("scale", ("milliseconds",), ("duration",)),
    ):
        source_version = cow.get_version()
        proposal = _proposal(
            cow, subject, name, add=added, drop=removed, depends_on=tuple(steps[-1:])
        )
        prepared, assessed = _assess(cow, proposal)
        assert assessed.eligible and not cow.in_transaction()
        cow.start_transaction()
        _stage(cow, prepared, assessed)
        step = cow.get_instance(subject).get_property("migration_head").value
        cow.commit()
        steps.append(step)
        migration = cow.get_instance(step)
        source = migration.get_property("source_schema").value
        target = migration.get_property("target_schema").value
        schemas.append((source, target))
        assert cow.get_instance(source).get_property("view") == metadata.text(
            encode_version(source_version)
        )
        assert cow.get_instance(target).get_property("view") == metadata.text(
            encode_version(cow.get_version())
        )
        assert cow.get_version().layers[1:] == parent_birth.layers
        assert root.get_version() == parent_latest
        with pytest.raises(NotThere, match="store_property"):
            cow.get_keyed_property("migration_applied", f"{record}/{target}")

    selectors = [f"{record}/{target}" for _, target in schemas]
    before = cow.get_version()
    cow.start_transaction()
    attempt = cow.transaction_info()
    calls = len(runner.calls)
    fail_last = True
    with pytest.raises(MigrationFailed) as error:
        cow.get_instance(record).get_property("milliseconds")
    assert error.value.migration_uuid == steps[-1] and error.value.record_uuid == record
    assert [call.migration for call in runner.calls[calls:]] == steps
    assert cow.transaction_info() == attempt and cow.get_version() == before
    for selector in selectors:
        with pytest.raises(NotThere, match="store_property"):
            cow.get_keyed_property("migration_applied", selector)

    fail_last = False
    calls = len(runner.calls)
    live = cow.get_instance(record)
    assert live.get_property("milliseconds") == number(191_000)
    assert live.get_instance_id() == record and live.get_concept_id() == subject
    invocations = runner.calls[calls:]
    assert [call.migration for call in invocations] == steps
    assert all(call.transaction == attempt.attempt for call in invocations)
    assert all(call.source_capture.version == old for call in invocations)
    pointer = cow.get_keyed_property("migration_applied", selectors[-1])
    cow.commit()
    calls = len(runner.calls)

    recovered_root = catalog.open(name="reference").get_handle("root")
    recovered = next(
        child for child in recovered_root.iterator() if child.get_id() == cow.get_id()
    )
    assert recovered.get_version() == cow.get_version()
    assert recovered.get_instance(record).get_property("milliseconds") == number(
        191_000
    )
    assert recovered.get_keyed_property("migration_applied", selectors[-1]) == pointer
    receipt = recovered.get_instance(pointer.value)
    assert receipt.get_property("path") == metadata.json_text(steps)
    assert receipt.get_property("source_schema").value == schemas[0][0]
    assert receipt.get_property("target_schema").value == schemas[-1][1]
    assert receipt.get_property("source_version") == metadata.text(
        encode_version(old)
    )
    for selector in selectors[:-1]:
        with pytest.raises(NotThere, match="store_property"):
            recovered.get_keyed_property("migration_applied", selector)
    assert recovered.at(birth).get_instance(record).get_property("seconds") == number(
        125
    )
    assert recovered.at(old).get_instance(record).get_property("seconds") == number(191)
    assert recovered_root.get_version() == parent_latest
    parent = recovered_root.at(parent_latest)
    assert parent.get_instance(record).get_property("seconds") == number(433)
    assert (
        parent.get_instance(subject).get_property("migration_head").value == parent_step
    )
    for step in steps:
        with pytest.raises(NotThere, match="instance"):
            parent.get_instance(step)
    assert len(runner.calls) == calls and not recovered.in_transaction()


def _publish_merge_split(handle, subject, *, inputs=("seconds",)):
    current = handle.schema(subject)[subject]
    proposal = _split_proposal(handle, subject)
    proposal = replace(
        proposal,
        input_definitions=tuple(
            prop.identity for prop in current.properties if prop.name in inputs
        ),
        output_definitions=tuple(
            prop.identity
            for prop in proposal.target_graph[0].properties
            if prop.name in ("minutes", "remainder")
        ),
    )
    prepared, assessed = _assess(handle, proposal)
    assert assessed.eligible
    handle.start_transaction()
    _stage(handle, prepared, assessed)
    step = handle.get_instance(subject).get_property("migration_head").value
    handle.commit()
    return step


@pytest.mark.parametrize("all_fields", [False, True])
def test_merge_old_cow_values_through_the_receiving_parents_approved_edge(all_fields):
    catalog, root, subject, (record, _), runner = _world()
    receiver = root.create_handle(HandleEnum.COW)
    child = receiver.create_handle(HandleEnum.COW)
    child.start_transaction()
    old = child.get_instance(record)
    old.set_property("seconds", number(311))
    old.set_property("title", metadata.text("changed"))
    new = child.get_instance(subject).get_concept_builder("")
    new.set_property("seconds", number(421))
    created = new.build()
    child.commit()
    child_version = child.get_version()
    root_version = root.get_version()
    runner.converters["Split"] = _split
    step = _publish_merge_split(receiver, subject)
    target = receiver.get_instance(step).get_property("target_schema").value
    before = receiver.get_version()
    with pytest.raises(NotThere, match="store_property"):
        receiver.get_keyed_property("migration_applied", f"{record}/{target}")

    if all_fields:
        change = child.merge()
    else:
        change = child.merge_to_parent(
            {PropertyKey(item, "seconds", None) for item in (record, created)}
        )
    assert change == before.layers[0].change_number + 1
    assert child.get_version() == child_version and root.get_version() == root_version
    assert child.get_instance(record).get_property("seconds") == number(311)
    assert root.get_instance(record).get_property("seconds") == number(125)
    assert receiver.get_instance(record).get_property("title") == metadata.text(
        "changed" if all_fields else "original"
    )
    pointers = {}
    for identity, seconds, kind in (
        (record, 311, "converted"),
        (created, 421, "created"),
    ):
        current = receiver.get_instance(identity)
        assert current.get_property("minutes") == number(seconds // 60)
        assert current.get_property("remainder") == number(seconds % 60)
        assert (
            current.get_instance_id() == identity
            and current.get_concept_id() == subject
        )
        pointer = receiver.get_keyed_property(
            "migration_applied", f"{identity}/{target}"
        )
        pointers[identity] = pointer
        assert receiver.get_instance(pointer.value).get_property(
            "kind"
        ) == metadata.text(kind)
    assert not receiver.in_transaction() and not child.in_transaction()
    receiver_version = receiver.get_version()

    with pytest.raises(NotAcceptable, match="migration_dependency_missing"):
        receiver.merge_to_parent({PropertyKey(record, "minutes", None)})
    assert (root.get_version(), receiver.get_version(), child.get_version()) == (
        root_version,
        receiver_version,
        child_version,
    )
    with pytest.raises(NotThere, match="instance"):
        root.get_instance(step)
    reopened_root = catalog.open(name="reference").get_handle("root")
    reopened = next(
        handle
        for handle in reopened_root.iterator()
        if handle.get_id() == receiver.get_id()
    )
    assert reopened.get_version() == receiver_version
    for identity, pointer in pointers.items():
        assert (
            reopened.get_keyed_property("migration_applied", f"{identity}/{target}")
            == pointer
        )
    assert reopened.get_instance(record).get_property("minutes") == number(5)
    assert not reopened.in_transaction()


def test_merge_materializes_only_real_mapped_effects_and_uses_receiving_runner():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.COW)
    child.set_migration_runner(None)
    root.start_transaction()
    root.get_instance(subject).define_property("comment", T.STRING, False)
    root.commit()
    runner.converters["Split"] = _split
    step = _publish_merge_split(root, subject)
    target = root.get_instance(step).get_property("target_schema").value
    selection = {PropertyKey(record, "seconds", None)}
    before = root.get_version()

    assert child.merge_to_parent(selection) == before.layers[0].change_number
    assert root.get_version() == before and not root.in_transaction()
    with pytest.raises(NotThere, match="store_property"):
        root.get_keyed_property("migration_applied", f"{record}/{target}")

    root.start_transaction()
    root.get_instance(record).set_property("minutes", number(9))
    root.commit()
    receipt = root.get_keyed_property("migration_applied", f"{record}/{target}")
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(181))
    child.commit()
    assert child.merge_to_parent(selection) == before.layers[0].change_number + 2
    assert root.get_instance(record).get_property("minutes") == number(3)
    assert root.get_instance(record).get_property("remainder") == number(1)
    assert root.get_keyed_property("migration_applied", f"{record}/{target}") == receipt
    assert child.get_instance(record).get_property("seconds") == number(181)


def test_merge_migrated_keyed_input_requires_all_visible_keys():
    _, root, subject, (record, other), runner = _world()
    root.start_transaction()
    definition = root.get_instance(subject).define_property("parts", T.NUMBER, False)
    for identity in (record, other):
        for key, seconds in (("a", 12), ("b", 30)):
            root.get_instance(identity).set_keyed_property(
                "parts", key, number(seconds)
            )
    root.commit()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_keyed_property("parts", "a", number(21))
    child.commit()

    def combine(old, new):
        new.set(
            "total",
            number(sum(old.get("parts", key).value for key in old.keys("parts"))),
        )

    runner.converters["Combine"] = combine
    proposal = _proposal(root, subject, "combine", add=("total",), drop=("parts",))
    output = next(
        prop.identity
        for prop in proposal.target_graph[0].properties
        if prop.name == "total"
    )
    proposal = replace(
        proposal, input_definitions=(definition,), output_definitions=(output,)
    )
    prepared, assessed = _assess(root, proposal)
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()
    before, child_before = root.get_version(), child.get_version()
    assert not root.in_transaction()

    with pytest.raises(NotAcceptable, match="migration_dependency_missing"):
        child.merge_to_parent({PropertyKey(record, "parts", "a")})
    assert root.get_version() == before and child.get_version() == child_before
    assert not root.in_transaction() and not child.in_transaction()
    assert child.merge_to_parent(
        {PropertyKey(record, "parts", key) for key in ("a", "b")}
    ) == (before.layers[0].change_number + 1)
    assert root.get_instance(record).get_property("total") == number(51)
    assert child.get_instance(record).get_keyed_property("parts", "b") == number(30)


def test_merge_keeps_selected_compatible_input_and_maps_explicit_new_record_absence():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(181))
    new = child.get_instance(subject).get_concept_builder("")
    new.set_property("title", metadata.text("absence"))
    created = new.build()
    child.commit()

    def derive(old, new):
        seconds = old.get("seconds")
        new.set("minutes", number((61 if seconds is None else seconds.value) // 60))

    runner.converters["Derive"] = derive
    proposal = _proposal(root, subject, "derive", add=("minutes",))
    definitions = {
        prop.name: prop.identity for prop in proposal.target_graph[0].properties
    }
    proposal = replace(
        proposal,
        input_definitions=(definitions["seconds"],),
        output_definitions=(definitions["minutes"],),
    )
    prepared, assessed = _assess(root, proposal)
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    root.commit()

    child.merge_to_parent(
        {
            PropertyKey(record, "seconds", None),
            PropertyKey(created, "seconds", None),
            PropertyKey(created, "title", None),
        }
    )
    assert root.get_instance(record).get_property("seconds") == number(181)
    assert root.get_instance(record).get_property("minutes") == number(3)
    assert root.get_instance(created).get_property_or("seconds") is None
    assert root.get_instance(created).get_property("minutes") == number(1)
    assert root.get_instance(created).get_property("title") == metadata.text("absence")
    assert not root.in_transaction() and not child.in_transaction()


def test_merge_does_not_authorize_an_input_reintroduced_after_an_identity_drop():
    _, root, subject, (record, other), runner = _world()
    original = next(
        prop
        for prop in root.schema(subject)[subject].properties
        if prop.name == "seconds"
    )
    root.start_transaction()
    for identity in (record, other):
        root.get_instance(identity).remove_property("seconds")
    root.commit()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(181))
    child.commit()

    def publish(proposal):
        prepared, assessed = _assess(root, proposal)
        assert assessed.eligible
        root.start_transaction()
        _stage(root, prepared, assessed)
        step = root.get_instance(subject).get_property("migration_head").value
        root.commit()
        return step

    drop = publish(
        replace(
            _proposal(root, subject, "drop", add=(), drop=("seconds",)), script=None
        )
    )
    restore = _proposal(root, subject, "restore", add=(), depends_on=(drop,))
    graph = restore.target_graph[0]
    restored = publish(
        replace(
            restore,
            target_graph=(replace(graph, properties=(*graph.properties, original)),),
            script=None,
        )
    )

    def use(old, new):
        seconds = old.get("seconds")
        new.set("score", number(0 if seconds is None else seconds.value))

    runner.converters["Use"] = use
    consume = _proposal(
        root, subject, "use", add=("score",), drop=("seconds",), depends_on=(restored,)
    )
    output = next(
        prop.identity
        for prop in consume.target_graph[0].properties
        if prop.name == "score"
    )
    final = publish(
        replace(
            consume,
            input_definitions=(original.identity,),
            output_definitions=(output,),
        )
    )

    before, child_before = root.get_version(), child.get_version()
    calls = len(runner.calls)
    with pytest.raises(NotAcceptable, match="migration_dependency_missing"):
        child.merge_to_parent({PropertyKey(record, "seconds", None)})
    assert root.get_version() == before and child.get_version() == child_before
    assert child.get_instance(record).get_property("seconds") == number(181)
    assert root.get_instance(subject).get_property("migration_head").value == final
    assert not root.in_transaction() and not child.in_transaction()
    assert len(runner.calls) == calls


def test_merge_carries_declared_outputs_into_the_next_committed_edge():
    _, root, subject, (record, _), runner = _world()
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_property("seconds", number(181))
    child.commit()
    runner.converters["Split"] = _split
    split = _publish_merge_split(root, subject)

    def recombine(old, new):
        minutes, seconds = old.get("minutes").value, old.get("remainder").value
        new.set("milliseconds", number((minutes * 60 + seconds) * 1000))

    runner.converters["Recombine"] = recombine
    proposal = _proposal(
        root,
        subject,
        "recombine",
        add=("milliseconds",),
        drop=("minutes", "remainder"),
        depends_on=(split,),
    )
    current = root.schema(subject)[subject]
    proposal = replace(
        proposal,
        input_definitions=tuple(
            prop.identity
            for prop in current.properties
            if prop.name in ("minutes", "remainder")
        ),
        output_definitions=tuple(
            prop.identity
            for prop in proposal.target_graph[0].properties
            if prop.name == "milliseconds"
        ),
    )
    prepared, assessed = _assess(root, proposal)
    assert assessed.eligible
    root.start_transaction()
    _stage(root, prepared, assessed)
    step = root.get_instance(subject).get_property("migration_head").value
    root.commit()
    target = root.get_instance(step).get_property("target_schema").value

    child.merge_to_parent({PropertyKey(record, "seconds", None)})
    assert root.get_instance(record).get_property("milliseconds") == number(181_000)
    assert child.get_instance(record).get_property("seconds") == number(181)
    pointer = root.get_keyed_property("migration_applied", f"{record}/{target}")
    assert root.get_instance(pointer.value).get_property("path") == metadata.json_text(
        [split, step]
    )
    assert not root.in_transaction() and not child.in_transaction()


def test_merge_refuses_divergent_paths_but_keeps_compatible_selections():
    _, root, subject, (record, _), runner = _world()
    settings, _ = _settings(root)
    child = root.create_handle(HandleEnum.COW)
    child.start_transaction()
    child.get_instance(record).set_property("title", metadata.text("child"))
    config = child.get_instance(settings)
    child.get_instance(config.get_concept_id()).define_property(
        "unrelated", T.STRING, False
    )
    config.set_property("unrelated", metadata.text("ordinary"))
    child.commit()
    runner.converters["Split"] = _split
    receiving_step = _publish_merge_split(root, subject)

    def rescale(old, new):
        new.set("duration", number(old.get("seconds").value * 1000))

    runner.converters["Rescale"] = rescale
    proposal = _proposal(
        child, subject, "rescale", add=("duration",), drop=("seconds",)
    )
    proposal = replace(
        proposal,
        input_definitions=(
            next(
                prop.identity
                for prop in child.schema(subject)[subject].properties
                if prop.name == "seconds"
            ),
        ),
        output_definitions=(
            next(
                prop.identity
                for prop in proposal.target_graph[0].properties
                if prop.name == "duration"
            ),
        ),
    )
    prepared, assessed = _assess(child, proposal)
    assert assessed.eligible
    child.start_transaction()
    _stage(child, prepared, assessed)
    child_step = child.get_instance(subject).get_property("migration_head").value
    child.commit()
    child.set_migration_runner(None)
    before, child_before = root.get_version(), child.get_version()

    with pytest.raises(NotAcceptable, match="migration_conflict"):
        child.merge_to_parent({PropertyKey(record, "duration", None)})
    with pytest.raises(NotAcceptable, match="migration_conflict"):
        child.merge()
    assert root.get_version() == before and child.get_version() == child_before
    with pytest.raises(NotThere, match="instance"):
        root.get_instance(child_step)
    assert not root.in_transaction() and not child.in_transaction()

    child.merge_to_parent(
        {PropertyKey(record, "title", None), PropertyKey(settings, "unrelated", None)}
    )
    assert child.get_version() == child_before
    assert root.get_instance(record).get_property("title") == metadata.text("child")
    assert root.get_instance(record).get_property("minutes") == number(2)
    assert root.get_instance(settings).get_property("unrelated") == metadata.text(
        "ordinary"
    )
    assert (
        root.get_instance(subject).get_property("migration_head").value
        == receiving_step
    )
    assert not root.in_transaction() and not child.in_transaction()


def _ordinary_task(root, name="Task", parent=None):
    builder = root.get_concept("concept").get_concept_builder(name)
    if parent is not None:
        builder.set_keyed_property("extends", parent, metadata.reference(parent))
    actual = builder.build()
    root.get_instance(actual).define_property("caption", T.STRING, False)
    return actual


def _captioned_record(handle, actual):
    builder = handle.get_instance(actual).get_concept_builder("")
    builder.set_property("caption", metadata.text("kept"))
    return builder.build()


@pytest.mark.parametrize("writer", ["frozen_root", "live_parent"])
def test_overlay_detachment_reserves_only_the_live_ancestry(writer):
    catalog, root, subject, _, _ = _world()
    identity, settings = _settings(root)
    _publish_note(root, subject)
    root.start_transaction()
    actual = _ordinary_task(root, parent=subject)
    root.commit()
    root_before = root.get_version()
    cow = root.create_handle(HandleEnum.COW)
    overlay = cow.create_handle(HandleEnum.OVERLAY)
    before = overlay.get_version()
    fixed = overlay.snapshot(committed=True)

    overlay.start_transaction()
    overlay.get_instance(actual).remove_keyed_property("extends", subject)
    if writer == "live_parent":
        cow.start_transaction()
        cow.get_instance(identity).set_property("offset", number(1))
        attempt = cow.transaction_info()
        with pytest.raises(WriterBusy, match="writer_busy"):
            overlay.commit()
        assert cow.transaction_info() == attempt
        assert not overlay.in_transaction() and overlay.get_version() == before
        assert overlay.concept_is_a(actual, subject)
        cow.rollback()
        overlay.start_transaction()
        overlay.get_instance(actual).remove_keyed_property("extends", subject)

    root.start_transaction()
    settings.set_property("offset", number(2))
    attempt = root.transaction_info()
    committed = overlay.commit()
    after = overlay.get_version()
    assert not overlay.in_transaction() and root.transaction_info() == attempt
    assert root.get_version() == root_before
    assert committed == before.layers[0].change_number + 1
    assert after.layers[0].change_number == committed
    assert after.layers[1:] == before.layers[1:]
    assert not overlay.concept_is_a(actual, subject)

    root.commit()
    assert root.get_version().layers[0].change_number == (
        root_before.layers[0].change_number + 1
    )
    assert settings.get_property("offset") == number(2)
    assert overlay.get_version() == after
    assert fixed.concept_is_a(actual, subject)
    assert root.concept_is_a(actual, subject)

    reopened = catalog.open(name="reference").get_handle("root")
    reopened_cow = next(
        child for child in reopened.iterator() if child.get_id() == cow.get_id()
    )
    reopened_overlay = next(
        child for child in reopened_cow.iterator() if child.get_id() == overlay.get_id()
    )
    assert reopened_overlay.get_version() == after
    assert not reopened_overlay.concept_is_a(actual, subject)
    for view in (overlay, fixed, reopened_overlay):
        assert view.get_instance(identity).get_property("offset") == number(0)


def test_guarded_overlay_publication_uses_the_same_frozen_boundary():
    _, root, subject, _, _ = _world()
    identity, settings = _settings(root)
    cow = root.create_handle(HandleEnum.COW)
    overlay = cow.create_handle(HandleEnum.OVERLAY)
    before = overlay.get_version()

    root.start_transaction()
    settings.set_property("offset", number(2))
    attempt = root.transaction_info()
    migration = _publish_note(overlay, subject)
    assert root.transaction_info() == attempt
    assert overlay.get_version().layers[1:] == before.layers[1:]
    assert overlay.get_instance(subject).get_property(
        "migration_head"
    ) == metadata.reference(migration)
    root.commit()
    assert settings.get_property("offset") == number(2)
    assert overlay.get_instance(identity).get_property("offset") == number(0)
    with pytest.raises(NotThere, match="instance"):
        root.get_instance(migration)


@pytest.mark.parametrize("close_at", ["before_birth", "after_prepare", "after_stage"])
def test_guarded_overlay_publication_uses_frozen_ancestor_closure(close_at):
    catalog, root, subject, _, _ = _world()
    parent = root.create_handle(HandleEnum.OVERLAY)
    if close_at == "before_birth":
        root.close()
    cow = parent.create_handle(HandleEnum.COW)
    overlay = cow.create_handle(HandleEnum.OVERLAY)
    before = overlay.get_version()
    fixed = overlay.snapshot(committed=True)

    prepared, assessed = _assess(overlay, _note_proposal(overlay, subject))
    assert assessed.eligible
    root_id = root.get_version().layers[0].handle_uuid
    assert root_id not in dict(prepared.versions)
    assert dict(prepared.versions)[overlay.get_id()].ancestor(root_id) == before.ancestor(root_id)
    if close_at == "after_prepare":
        root.close()
    overlay.start_transaction()
    attempt = overlay.transaction_info().attempt
    _stage(overlay, prepared, assessed)
    if close_at == "after_stage":
        root.close()
    assert overlay.get_version() == before
    assert overlay.transaction_info().attempt == attempt
    step = overlay.get_instance(subject).get_property("migration_head")
    committed = overlay.commit()
    after = overlay.get_version()
    assert committed == before.layers[0].change_number + 1
    assert after.layers[1:] == before.layers[1:]
    assert not overlay.in_transaction()
    assert fixed.get_version() == before
    with pytest.raises(NotThere, match="instance"):
        fixed.get_instance(step.value)

    reopened = catalog.open(name="reference").get_handle("root")
    recovered = next(
        handle for handle in reopened.iterator() if handle.get_id() == overlay.get_id()
    )
    assert recovered.get_version() == after
    assert recovered.get_instance(subject).get_property("migration_head") == step


@pytest.mark.parametrize("receiving", ["direct", "indirect", "overlay"])
def test_ordinary_inheritance_refuses_unproven_migration_for_older_records(receiving):
    catalog, root, subject, _, _ = _world()
    root.start_transaction()
    intermediate = (
        root.get_concept("concept").get_concept_builder("Intermediate").build()
        if receiving == "indirect"
        else None
    )
    actual = _ordinary_task(root, parent=intermediate)
    if receiving != "overlay":
        identity = _captioned_record(root, actual)
    root.commit()
    receiver = root
    if receiving == "overlay":
        receiver = root.create_handle(HandleEnum.OVERLAY)
        receiver.start_transaction()
        identity = _captioned_record(receiver, actual)
        receiver.commit()

    migration = _publish_note(root, subject)
    if intermediate is not None:
        # Keep the child's flattened definitions identical across the proposed edit.
        root.start_transaction()
        middle = root.get_instance(intermediate)
        for definition in (
            root.get_instance(subject).get_property_definitions().values()
        ):
            middle.use_property(definition.get_instance_id())
        root.commit()
    target = receiver.get_instance(migration).get_property("target_schema").value
    if receiver is not root:
        binding = root.get_instance(migration).get_keyed_property(
            "bindings", receiver.get_id()
        )
        target = (
            receiver.get_instance(binding.value).get_property("target_schema").value
        )
    selector = f"{identity}/{target}"
    before = root.get_version()
    receiver_before = receiver.get_version()
    fixed = receiver.snapshot(committed=True)
    edited = intermediate if intermediate is not None else actual
    effective = root.schema(actual)[actual]

    root.start_transaction()
    root.get_instance(edited).set_keyed_property(
        "extends", subject, metadata.reference(subject)
    )
    if intermediate is not None:
        pending = root.get_instance(actual).get_property_definitions()
        assert {
            name: definition.get_instance_id() for name, definition in pending.items()
        } == {
            definition.name: definition.identity for definition in effective.properties
        }
    with pytest.raises(SchemaChanged, match="schema_changed"):
        root.commit()
    assert root.get_version() == before and not root.in_transaction()

    reopened = catalog.open(name="reference").get_handle("root")
    recovered = (
        reopened
        if receiver is root
        else next(
            handle
            for handle in reopened.iterator()
            if handle.get_id() == receiver.get_id()
        )
    )
    for view in (receiver, fixed, recovered, recovered.at(receiver_before)):
        assert view.get_version() == receiver_before
        assert not view.concept_is_a(actual, subject)
        assert view.get_instance(identity).get_property("caption") == metadata.text(
            "kept"
        )
        with pytest.raises(NotThere, match="store_property"):
            view.get_keyed_property("migration_applied", selector)
        assert not view.in_transaction()
    assert reopened.get_version() == before


@pytest.mark.parametrize("create_first", [False, True])
@pytest.mark.parametrize("late_overlay", [False, True])
def test_empty_concept_can_join_migration_and_create_first_target_record(
    create_first, late_overlay
):
    catalog, root, subject, _, runner = _world()
    root.start_transaction()
    actual = _ordinary_task(root)
    unrelated = _ordinary_task(root, "Unrelated")
    old_record = _captioned_record(root, unrelated)
    supertype = root.get_concept("concept").get_concept_builder("Supertype").build()
    root.commit()
    migration = _publish_note(root, subject)
    parent_version = root.get_version()
    receiver = root.create_handle(HandleEnum.OVERLAY) if late_overlay else root
    old = receiver.snapshot(committed=True)

    receiver.start_transaction()
    receiver.get_instance(unrelated).set_keyed_property(
        "extends", supertype, metadata.reference(supertype)
    )
    if create_first:
        new_record = _captioned_record(receiver, actual)
    receiver.get_instance(actual).set_keyed_property(
        "extends", subject, metadata.reference(subject)
    )
    if not create_first:
        new_record = _captioned_record(receiver, actual)
    receiver.commit()

    reopened = catalog.open(name="reference").get_handle("root")
    if late_overlay:
        assert reopened.get_version() == parent_version
        reopened = next(
            handle
            for handle in reopened.iterator()
            if handle.get_id() == receiver.get_id()
        )
    assert not old.concept_is_a(actual, subject)
    with pytest.raises(NotThere, match="instance"):
        old.get_instance(new_record)
    assert reopened.concept_is_a(actual, subject)
    assert reopened.concept_is_a(unrelated, supertype)
    assert reopened.get_instance(old_record).get_property("caption") == metadata.text(
        "kept"
    )
    target = reopened.get_instance(migration).get_property("target_schema").value
    selector = f"{new_record}/{target}"
    for view in (receiver, reopened, reopened.snapshot(committed=True)):
        assert view.get_instance(new_record).get_property("caption") == metadata.text(
            "kept"
        )
        if create_first:
            with pytest.raises(NotThere, match="store_property"):
                view.get_keyed_property("migration_applied", selector)
        else:
            pointer = view.get_keyed_property("migration_applied", selector).value
            assert view.get_instance(pointer).get_property("kind") == metadata.text(
                "created"
            )
        assert not view.in_transaction()
    assert not runner.calls


@pytest.mark.parametrize("new_concept", [False, True])
@pytest.mark.parametrize("create_first", [False, True])
def test_competing_ordinary_heads_refuse_publication(new_concept, create_first):
    catalog, root, first, _, _ = _world()
    root.start_transaction()
    second = root.get_concept("concept").get_concept_builder("OtherSource").build()
    if not new_concept:
        actual = _ordinary_task(root)
    root.commit()
    first_step = _publish_note(root, first)
    second_step = _publish_note(root, second, "detail")
    previous = root.get_version()
    fixed = root.snapshot(committed=True)

    root.start_transaction()
    if new_concept:
        actual = _ordinary_task(root)
    pending = _captioned_record(root, actual) if create_first else None
    for parent in (first, second):
        root.get_instance(actual).set_keyed_property(
            "extends", parent, metadata.reference(parent)
        )
    if not create_first:
        with pytest.raises(NotAcceptable, match="migration_conflict"):
            _captioned_record(root, actual)
        assert root.in_transaction()
    with pytest.raises(NotAcceptable, match="migration_conflict"):
        root.commit()

    reopened = catalog.open(name="reference").get_handle("root")
    for view in (root, fixed, reopened):
        assert view.get_version() == previous and not view.in_transaction()
        assert (
            view.get_instance(first).get_property("migration_head").value == first_step
        )
        assert (
            view.get_instance(second).get_property("migration_head").value
            == second_step
        )
        if new_concept:
            with pytest.raises(NotThere, match="instance"):
                view.get_instance(actual)
        else:
            assert view.get_instance(actual).get_property_keys("extends") == ()
            assert list(view.instances_of(actual)) == []
        if pending is not None:
            with pytest.raises(NotThere, match="instance"):
                view.get_instance(pending)


@pytest.mark.parametrize("mode", [HandleEnum.OVERLAY, HandleEnum.COW])
def test_new_parent_concept_checks_competing_heads_in_live_receivers(mode):
    catalog, root, first, _, _ = _world()
    root.start_transaction()
    second = root.get_concept("concept").get_concept_builder("OtherSource").build()
    root.commit()
    child = root.create_handle(mode)
    first_step = _publish_note(child, first)
    second_step = _publish_note(child, second, "detail")
    root_before = root.get_version()
    child_before = child.get_version()
    fixed = child.snapshot(committed=True)

    root.start_transaction()
    actual = _ordinary_task(root)
    record = _captioned_record(root, actual)
    for subject in (first, second):
        root.get_instance(actual).set_keyed_property(
            "extends", subject, metadata.reference(subject)
        )
    if mode == HandleEnum.OVERLAY:
        with pytest.raises(NotAcceptable, match="migration_conflict"):
            root.commit()
        assert root.get_version() == root_before
    else:
        root.commit()
        assert root.get_version() != root_before

    reopened = catalog.open(name="reference").get_handle("root")
    recovered = next(
        handle for handle in reopened.iterator() if handle.get_id() == child.get_id()
    )
    assert root.get_version() == reopened.get_version() and not root.in_transaction()
    for view in (child, fixed, recovered):
        assert view.get_version() == child_before
        for subject, step in ((first, first_step), (second, second_step)):
            assert view.get_instance(subject).get_property(
                "migration_head"
            ) == metadata.reference(step)
        for identity in (actual, record):
            with pytest.raises(NotThere, match="instance"):
                view.get_instance(identity)
    if mode == HandleEnum.OVERLAY:
        for identity in (actual, record):
            with pytest.raises(NotThere, match="instance"):
                reopened.get_instance(identity)
    else:
        assert all(reopened.concept_is_a(actual, item) for item in (first, second))
        assert reopened.get_instance(record).get_property("caption") == metadata.text(
            "kept"
        )


@pytest.mark.parametrize(
    "earlier", ["empty", "populated", "pending", "pending_net_zero"]
)
def test_detaching_respects_records_and_pending_created_receipts(earlier):
    catalog, root, subject, _, _ = _world()
    root.start_transaction()
    actual = _ordinary_task(root)
    root.commit()
    migration = _publish_note(root, subject)
    target = root.get_instance(migration).get_property("target_schema").value

    if earlier != "pending_net_zero":
        root.start_transaction()
        root.get_instance(actual).set_keyed_property(
            "extends", subject, metadata.reference(subject)
        )
        root.commit()
    if earlier == "populated":
        root.start_transaction()
        record = _captioned_record(root, actual)
        root.commit()

    before = root.get_version()
    fixed = root.snapshot(committed=True)
    root.start_transaction()
    if earlier == "pending_net_zero":
        root.get_instance(actual).set_keyed_property(
            "extends", subject, metadata.reference(subject)
        )
    if earlier in ("pending", "pending_net_zero"):
        record = _captioned_record(root, actual)
    if earlier != "empty":
        selector = f"{record}/{target}"
        existing_receipt = root.get_keyed_property("migration_applied", selector)

    root.get_instance(actual).remove_keyed_property("extends", subject)
    if earlier == "empty":
        record = _captioned_record(root, actual)
        selector = f"{record}/{target}"
        root.commit()
        assert root.get_version() != before
    else:
        with pytest.raises(SchemaChanged, match="schema_changed"):
            root.commit()
        assert root.get_version() == before
    assert fixed.concept_is_a(actual, subject) == (earlier != "pending_net_zero")
    assert not root.in_transaction()

    reopened = catalog.open(name="reference").get_handle("root")
    assert reopened.get_version() == root.get_version()
    assert reopened.concept_is_a(actual, subject) == (
        earlier in ("populated", "pending")
    )
    if earlier in ("pending", "pending_net_zero"):
        with pytest.raises(NotThere, match="instance"):
            reopened.get_instance(record)
        with pytest.raises(NotThere, match="instance"):
            reopened.get_instance(existing_receipt.value)
    else:
        assert reopened.get_instance(record).get_property("caption") == metadata.text(
            "kept"
        )
    if earlier == "populated":
        assert (
            reopened.get_keyed_property("migration_applied", selector)
            == existing_receipt
        )
    else:
        with pytest.raises(NotThere, match="store_property"):
            reopened.get_keyed_property("migration_applied", selector)
    assert not reopened.in_transaction()
