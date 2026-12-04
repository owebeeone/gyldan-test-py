from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
from gyldan_core import (
    Condition,
    HandleEnum,
    LayerChange,
    Look,
    MigrationFailed,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyDescriptor,
    SchemaChanged,
    Version,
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
from gyldan_core.graph import (
    Ids,
    Rule,
    Scan,
    Selection,
    Where,
    advance,
    evaluate,
    evaluate_tracked,
)
from gyldan_core.migrations import (
    MigrationMode,
    MigrationProposal,
    PythonMigrationScript,
    TransactionOrigin,
    canonical_json,
    encode_graph,
    encode_version,
)
from gyldan_testing import MemoryCatalog
from gyldan_testing import _migration_metadata as metadata
from gyldan_testing.schema import _slot

_MANIFEST = canonical_json(
    {
        "cache_tag": "reference",
        "environment_digest": "0" * 64,
        "implementation": "fixture",
        "modules": [],
        "python_version": "3",
        "runner": "gyldan.python_migration.v1",
    }
).decode()


class Runner:
    def __init__(self):
        self.calls = []
        self.converters = {}

    def runtime_manifest(self):
        return _MANIFEST

    def invoke(self, invocation, old, new):
        self.calls.append(invocation)
        assert (
            old is not new
            and old.uuid == new.uuid
            and old.concept_uuid == new.concept_uuid
        )
        self.converters[invocation.script.class_name](old, new)


def number(value):
    return V(value, T.NUMBER)


def _world(*, install=True):
    catalog = MemoryCatalog()
    storage = catalog.create("reference")
    root = storage.get_handle("root")
    runner = Runner()
    root.set_migration_runner(runner)
    root.start_transaction()
    if install:
        root.install_migrations()
    subject = root.get_concept("concept").get_concept_builder("Run").build()
    schema = root.get_instance(subject)
    schema.define_property("seconds", T.NUMBER, False)
    schema.define_property("title", T.STRING, False)
    identities = []
    for seconds in (125, 187):
        record = schema.create_instance()
        item = root.get_instance(record)
        item.set_property("seconds", number(seconds))
        item.set_property("title", metadata.text("original"))
        identities.append(record)
    root.commit()
    return catalog, root, subject, identities, runner


def _proposal(handle, subject, name, *, add, drop=(), depends_on=()):
    source = handle.schema(subject)[subject]
    additions = tuple(
        PropertyDescriptor(str(uuid4()), field, T.NUMBER, True, None) for field in add
    )
    graph = (
        replace(
            source,
            properties=(
                *(field for field in source.properties if field.name not in drop),
                *additions,
            ),
        ),
    )
    class_name = name.capitalize()
    body = f"class {class_name}:\n    pass\n"
    script = PythonMigrationScript(
        body, class_name, _MANIFEST, sha256(body.encode()).digest()
    )
    return MigrationProposal(subject, name, graph, script, depends_on)


def _advance(version, owner):
    root = version.layers[0]
    parents = []
    for edge in version.graph.nodes[-1].links:
        parent = version.subview(edge.target)
        mode = HandleEnum.COW if edge.mode else HandleEnum.OVERLAY
        parents.append((mode, parent if edge.mode else _advance(parent, owner)))
    return Version.compose(
        LayerChange(root.handle_uuid, root.change_number + (root.handle_uuid == owner)), parents
    )


def _publish_fixture(handle, proposal):
    """Seed ordinary committed migration records without a public staging API."""
    prepared = handle.prepare_schema_change(proposal)
    publisher = handle._unit.identity
    own = next(
        binding for binding in prepared._bindings if binding.unit is handle._unit
    )
    old, projected = own.source[0][1], own.target[0][1]
    created = {
        identity: kind
        for identity, kind in projected.created.items()
        if identity not in old.created
    }
    edits = {
        slot: events[-1][1]
        for slot, events in projected.slots.items()
        if old.slots.get(slot) != events
    }
    migration = prepared._migration

    def add(identity, kind, fields):
        created[identity] = kind
        edits.update({_slot(identity, name): value for name, value in fields.items()})

    def schema(snapshot, version):
        add(
            snapshot.id,
            metadata.SCHEMA,
            {
                "format": metadata.text("gyldan.migration_schema.v2"),
                "concept": metadata.reference(proposal.subject_concept),
                "view": metadata.text(encode_version(version)),
                "graph": metadata.json_text(encode_graph(snapshot.graph)),
                "digest": metadata.text(snapshot.digest.hex()),
            },
        )

    for binding in prepared._bindings:
        old_snapshot, new_snapshot = binding.source_schema, binding.target_schema
        schema(old_snapshot, old_snapshot.anchor)
        if not binding.retained_cow:
            schema(new_snapshot, _advance(new_snapshot.anchor, publisher))
        owner_id = binding.unit.identity
        bind_id = str(uuid4())
        edits[_slot(migration, "bindings", owner_id)] = metadata.reference(bind_id)
        add(
            bind_id,
            metadata.BINDING,
            {
                "format": metadata.text("gyldan.migration_binding.v2"),
                "migration": metadata.reference(migration),
                "handle_uuid": metadata.text(owner_id),
                "source_schema": metadata.reference(old_snapshot.id),
                "target_schema": metadata.reference(new_snapshot.id),
                "source_version": metadata.text(
                    encode_version(old_snapshot.anchor)
                ),
                "role": metadata.text(
                    "publisher"
                    if owner_id == publisher
                    else "cow_retained"
                    if binding.retained_cow
                    else "overlay"
                ),
                "closed": V(binding.unit.closed, T.BOOLEAN),
                "topology_digest": metadata.text(prepared.topology_digest.hex()),
                "scan_digest": metadata.text("0" * 64),
            },
        )
    script = proposal.script
    add(
        migration,
        metadata.MIGRATION,
        {
            "format": metadata.text("gyldan.migration.v1"),
            "name": metadata.text(proposal.name),
            "concept": metadata.reference(proposal.subject_concept),
            "source_schema": metadata.reference(own.source_schema.id),
            "target_schema": metadata.reference(own.target_schema.id),
            "kind": metadata.text("python"),
            "python_source": metadata.text(script.source),
            "python_class": metadata.text(script.class_name),
            "source_digest": metadata.text(script.source_digest.hex()),
            "runtime_manifest": metadata.text(script.runtime_manifest),
            "input_definitions": metadata.json_text(list(proposal.input_definitions)),
            "output_definitions": metadata.json_text(list(proposal.output_definitions)),
            "validator_policy": metadata.text(proposal.validator_policy.value),
            "assessment_digest": metadata.text(prepared.proposal_digest.hex()),
        },
    )
    for dependency in proposal.depends_on:
        edits[_slot(migration, "depends_on", dependency)] = metadata.reference(
            dependency
        )
    edits[_slot(proposal.subject_concept, "migration_head")] = metadata.reference(
        migration
    )
    handle.start_transaction()
    handle._storage._session.owner.used.update(created)
    handle._tx = handle._stage(created=created, edits=edits)
    handle._commit()
    return migration


def _split(old, new):
    assert old.get("minutes") is None and new.get("seconds") is None
    minutes, remainder = divmod(old.get("seconds").value, 60)
    new.set("minutes", number(minutes))
    new.set("remainder", number(remainder))


def test_implicit_adoption_commit_rollback_and_historical_memo():
    _, root, subject, records, runner = _world()
    first, second = records
    prior = root.snapshot(committed=True)
    alias = root.get_instance(first)
    assert root.transaction_info() is None
    runner.converters["Split"] = _split
    transition = _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    after = root.get_version()
    assert root.describe_instance(first).migration_aware
    assert root.transaction_info() is None
    assert alias.get_property("minutes") == number(2)
    pending = root.transaction_info()
    assert (
        pending.origin is TransactionOrigin.MIGRATION_READ
        and pending.logical_revision == 0
    )
    assert runner.calls[-1].transaction == pending.attempt
    assert root.get_instance(second).get_property("remainder") == number(7)
    assert root.transaction_info() == pending
    root.start_transaction()
    assert root.transaction_info() == replace(
        pending, origin=TransactionOrigin.EXPLICIT_USER
    )
    assert not root.ensure_migrated(first)
    root.rollback()
    assert root.get_version() == after and root.transaction_info() is None
    assert prior.get_instance(first).get_property("seconds") == number(125)
    fixed = root.at(after)
    assert fixed.get_instance(first).get_property("minutes") == number(2)
    size = len(runner.calls)
    assert fixed.get_instance(first).get_property("remainder") == number(5)
    assert (
        len(runner.calls) == size and runner.calls[-1].mode is MigrationMode.HISTORICAL
    )
    assert not fixed.in_transaction()
    assert alias.get_property("minutes") == number(2)
    root.commit()
    runner.calls.clear()
    assert alias.get_property("remainder") == number(5)
    assert not runner.calls and not root.in_transaction()
    applied = root._unit.envelope.current.stores
    assert any(key[0] == "migration_applied" for key in applied)
    assert root.get_instance(subject).get_property(
        "migration_head"
    ) == metadata.reference(transition)


def test_incompatible_schema_tail_is_named_and_does_not_attach():
    _, root, subject, records, runner = _world()
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    root.start_transaction()
    root.get_instance(subject).define_property("title", T.STRING, True)
    pending = root.transaction_info()
    with pytest.raises(SchemaChanged, match="schema_changed"):
        root.ensure_migrated(records[0])
    assert root.transaction_info() == pending
    assert not root._tx.materialized
    root.rollback()


def test_chain_claims_final_writes_and_discards_a_late_failure():
    _, root, subject, records, runner = _world()
    first, second = records
    runner.converters["Split"] = _split
    split = _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    fail = True

    def combine(old, new):
        assert old.get("seconds") is None and old.get("minutes") is not None
        if fail:
            raise ValueError("late failure")
        new.set(
            "duration",
            number(old.get("minutes").value * 60 + old.get("remainder").value),
        )

    runner.converters["Combine"] = combine
    proposal = _proposal(
        root,
        subject,
        "combine",
        add=("duration",),
        drop=("minutes", "remainder"),
        depends_on=(split,),
    )
    fail = False
    staged_base = root.get_version()
    trial = root.check_migrations(
        root.prepare_schema_change(proposal), lambda row: True
    )
    assert (
        trial.eligible
        and root.get_version() == staged_base
        and not root.in_transaction()
    )
    fail = True
    final = _publish_fixture(root, proposal)
    version = root.get_version()
    with pytest.raises(MigrationFailed) as error:
        root.get_instance(first)
    assert error.value.migration_uuid == final
    assert isinstance(error.value.__cause__, ValueError)
    assert not root.in_transaction() and root.get_version() == version
    assert not any(
        key[0] == "migration_applied" for key in root._unit.envelope.current.stores
    )
    fail = False
    assert root.get_instance(second).get_property("duration") == number(187)
    assert [call.migration for call in runner.calls[-2:]] == [split, final]
    assert len({call.transaction for call in runner.calls[-2:]}) == 1
    assert root.get_instance(second).get_property_or("minutes") is None
    root.commit()
    assert root.get_instance(second).get_property("duration") == number(187)


def test_overlay_persists_equal_output_and_keeps_untouched_inheritance():
    catalog, root, subject, records, runner = _world()
    record = records[0]
    overlay = root.create_handle(HandleEnum.OVERLAY)
    retained = root.create_handle(HandleEnum.COW)
    overlay.start_transaction()
    overlay.get_instance(record).set_property("seconds", number(131))
    overlay.commit()
    seen = number(2)
    inputs = []

    def fixed_result(old, new):
        inputs.append(old.get("seconds"))
        new.set("minutes", seen)

    runner.converters["Change"] = fixed_result
    _publish_fixture(
        root, _proposal(root, subject, "change", add=("minutes",), drop=("seconds",))
    )
    assert root.get_instance(record).get_property("minutes") == number(2)
    root.commit()
    assert overlay.get_instance(record).get_property("minutes") == number(2)
    assert runner.calls[-1].handle == overlay.get_version().layers[0].handle_uuid
    assert inputs[-2:] == [number(125), number(131)]
    overlay.commit()
    assert retained.get_instance(record).get_property("seconds") == number(125)
    root.start_transaction()
    parent = root.get_instance(record)
    parent.set_property("minutes", number(9))
    parent.set_property("title", metadata.text("later"))
    root.commit()
    seen = number(20)
    before = len(runner.calls)
    reopened = catalog.open(name="reference").get_handle("root")
    child = next(
        handle for handle in reopened.iterator() if handle.get_id() == overlay.get_id()
    )
    assert child.get_instance(record).get_property("minutes") == number(2)
    assert child.get_instance(record).get_property("title") == metadata.text("later")
    assert not child.in_transaction() and len(runner.calls) == before
    root.start_transaction()
    root.get_instance(record).remove_property("minutes")
    root.commit()
    assert child.get_instance(record).get_property("minutes") == number(2)


@pytest.mark.parametrize(
    "edit",
    [
        "scalar",
        "typed_slot",
        "key_set",
        "schema",
        "existence",
        "different_key",
        "later",
        "born_after",
        "unchanged",
    ],
)
def test_overlay_receipt_checks_causal_reference_evidence_at_its_cutover(edit):
    catalog, root, subject, (record, _), runner = _world()
    settings_id, settings = _settings(root)
    settings_kind = settings.get_concept_id()
    root.start_transaction()
    definition = root.get_instance(settings_kind).define_property(
        "labels", T.STRING, False
    )
    root.get_instance(definition).set_property("shape", metadata.text("map"))
    settings.set_property("notes", metadata.text("root"))
    settings.set_keyed_property("labels", True, metadata.text("flag"))
    settings.set_keyed_property("labels", 1, metadata.text("integer"))
    root.commit()
    child = None if edit == "born_after" else root.create_handle(HandleEnum.OVERLAY)
    differs = edit in {"scalar", "typed_slot", "key_set", "schema", "existence"}
    if differs or edit == "different_key":
        child.start_transaction()
        local = child.get_instance(settings_id)
        if edit == "existence":
            settings_id = child.get_instance(settings_kind).create_instance()
        elif edit == "schema":
            child.get_instance(settings_kind).define_property(
                "notes", T.STRING, False, metadata.text("overlay")
            )
        elif edit in ("typed_slot", "key_set"):
            local.remove_keyed_property("labels", True)
        elif edit == "different_key":
            local.set_keyed_property("labels", 1, metadata.text("different integer"))
        else:
            local.set_property("notes", metadata.text("overlay"))
        child.commit()

    def split(old, new):
        _split(old, new)
        try:
            config = old.reference(settings_id)
        except NotThere:
            assert edit == "existence"
            return
        if edit == "existence":
            changed = True
        elif edit == "schema":
            graph = next(
                item for item in config.schema.graph if item.identity == settings_kind
            )
            changed = (
                next(item for item in graph.properties if item.name == "notes").default
                is not None
            )
        elif edit == "key_set":
            changed = len(config.keys("labels")) == 1
        elif edit in ("typed_slot", "different_key"):
            changed = config.get("labels", True) is None
        else:
            changed = config.get("notes") == metadata.text("overlay")
        if changed:
            new.set("minutes", number(70))

    runner.converters["Split"] = split
    transition = _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    if child is None:
        child = root.create_handle(HandleEnum.OVERLAY)
    if differs:
        assert child.get_instance(record).get_property("minutes") == number(70)
        child.rollback()
    assert root.get_instance(record).get_property("minutes") == number(2)
    root.commit()
    if edit in ("later", "born_after"):
        child.start_transaction()
        child.get_instance(settings_id).set_property("notes", metadata.text("overlay"))
        child.commit()
    calls = len(runner.calls)
    expected = number(70 if differs else 2)
    child_id = child.get_version().layers[0].handle_uuid
    migration = root.get_instance(transition)
    target = (
        migration.get_property("target_schema").value
        if edit == "born_after"
        else root.get_instance(migration.get_keyed_property("bindings", child_id).value)
        .get_property("target_schema")
        .value
    )
    selector = f"{record}/{target}"
    assert child.get_instance(record).get_property("minutes") == expected
    if differs:
        assert child.in_transaction() and len(runner.calls) == calls + 1
        accepted = child.get_keyed_property("migration_applied", selector)
        child.commit()
    else:
        assert not child.in_transaction() and len(runner.calls) == calls
    root_again = catalog.open(name="reference").get_handle("root")
    reopened = next(
        handle for handle in root_again.iterator() if handle.get_id() == child.get_id()
    )
    assert reopened.get_instance(record).get_property("minutes") == expected
    assert not reopened.in_transaction() and len(runner.calls) == calls + differs
    if differs:
        assert reopened.get_keyed_property("migration_applied", selector) == accepted
    else:
        with pytest.raises(NotThere, match="store_property"):
            reopened.get_keyed_property("migration_applied", selector)


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("existing_overlay", [False, True])
def test_overlay_target_epoch_mutation_stays_current_across_reopen(
    remove, existing_overlay
):
    catalog, root, subject, records, runner = _world()
    overlay = root.create_handle(HandleEnum.OVERLAY) if existing_overlay else None
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    for record in records:
        root.get_instance(record).get_property("minutes")
    root.commit()
    first = records[0]
    if overlay is None:
        overlay = root.create_handle(HandleEnum.OVERLAY)
    item = overlay.get_instance(first)
    assert item.get_property("minutes") == number(2)
    attempts = dict(root._storage._session.owner.attempts)
    calls = len(runner.calls)
    overlay.start_transaction()
    if remove:
        item.remove_property("minutes")
    else:
        item.set_property("minutes", number(99))
    expected = None if remove else number(99)
    assert item.get_property_or("minutes") == expected
    overlay.commit()
    assert len(root._storage._session.owner.attempts) == len(attempts) + 1
    local_version = overlay.get_version()

    def read_and_query(child):
        assert child.get_instance(first).get_property_or("minutes") == expected
        found = child.find(subject, Condition.leaf("minutes", Predicate.exists()))
        assert {row.get_instance_id() for row in found} == set(
            records if not remove else records[1:]
        )
        assert child.transaction_info() is None and len(runner.calls) == calls

    read_and_query(overlay)
    root.start_transaction()
    parent = root.get_instance(first)
    parent.set_property("minutes", number(40))
    parent.set_property("title", metadata.text("later"))
    root.commit()
    root_again = catalog.open(name="reference").get_handle("root")
    child = next(
        handle
        for handle in root_again.iterator()
        if handle.get_id() == overlay.get_id()
    )
    read_and_query(child)
    assert child.get_instance(first).get_property("title") == metadata.text("later")
    assert (
        child.at(local_version).get_instance(first).get_property_or("minutes")
        == expected
    )


def test_query_captures_conversion_and_does_not_overwrite_a_later_edit():
    _, root, subject, records, runner = _world()
    first, second = records
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    root.start_transaction()
    cursor = root.find(
        subject, Condition.leaf("minutes", Predicate.one_of((number(2),)))
    )
    rows = iter(cursor)
    first_row = next(rows)
    assert first_row.get_instance_id() == first
    assert cursor.metadata(first_row).migration_aware
    assert len(runner.calls) == 1
    second_item = root.get_instance(second)
    second_item.set_property("minutes", number(2))
    assert list(rows) == []
    assert len(runner.calls) == 2
    assert second_item.get_property("minutes") == number(2)
    root.commit()
    assert root.get_instance(first).get_property("minutes") == number(2)
    assert root.get_instance(second).get_property("minutes") == number(2)
    assert not root.in_transaction()


def _settings(handle):
    handle.start_transaction()
    concept = handle.get_concept("concept").get_concept_builder("Settings").build()
    schema = handle.get_instance(concept)
    schema.define_property("offset", T.NUMBER, False)
    schema.define_property("notes", T.STRING, False)
    identity = schema.create_instance()
    settings = handle.get_instance(identity)
    settings.set_property("offset", number(0))
    handle.commit()
    return identity, settings


@pytest.mark.parametrize("transitive", [False, True])
@pytest.mark.parametrize("changed_input", [False, True])
def test_cursor_compares_accepted_reference_observations(transitive, changed_input):
    _, root, subject, records, runner = _world()
    first, second = records
    identity, settings = _settings(root)

    def convert(old, new):
        if transitive and old.uuid == first:
            value = new.reference(second).get("minutes")
        else:
            value = new.reference(identity).get("offset")
        new.set("minutes", value)

    runner.converters["Change"] = convert
    _publish_fixture(root, _proposal(root, subject, "change", add=("minutes",)))
    root.start_transaction()
    expected = number(9 if changed_input else 0)
    cursor = iter(
        root.find(subject, Condition.leaf("minutes", Predicate.one_of((expected,))))
    )
    if changed_input:
        settings.set_property("offset", expected)
    else:
        settings.set_property("notes", metadata.text("unobserved"))
    item = root.get_instance(first)
    assert item.get_property("minutes") == expected
    accepted = root._tx.materialized
    before = root.transaction_info()
    calls = len(runner.calls)
    if changed_input:
        with pytest.raises(NotAllowed, match="migration_capture_changed"):
            next(cursor)
    else:
        assert next(cursor).get_instance_id() == first
    assert root.transaction_info() == before and root._tx.materialized is accepted
    assert item.get_property("minutes") == expected and len(runner.calls) == calls
    root.rollback()


@pytest.mark.parametrize("install", [False, True])
@pytest.mark.parametrize("reference", [False, True])
def test_lens_advance_sees_schema_only_change_and_live_projection_stages_matches(
    install,
    reference,
):
    _, root, subject, records, runner = _world(install=install)
    first, second = records
    selection = Selection(
        (
            Rule(
                "matching",
                Scan("Run", Condition.leaf("minutes", Predicate.one_of((number(2),)))),
            ),
        )
    )
    tracked = evaluate_tracked(root, selection, reference=reference)
    original = tracked
    assert not tracked.result.records and not root.in_transaction()
    if not install:
        root.start_transaction()
        root.install_migrations()
        root.commit()
        tracked = advance(root, tracked).tracked
        assert not tracked.result.records
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    advanced = advance(root, tracked)
    assert advanced.work is None
    assert set(advanced.delta.added) == {first}
    assert advanced.tracked.result.records[first].values["minutes"] == number(2)
    assert evaluate(root.at(root.get_version()), selection) == advanced.tracked.result
    if not install:
        assert advance(root, original).tracked.result == advanced.tracked.result
    assert all(call.mode is MigrationMode.HISTORICAL for call in runner.calls)
    assert not root.in_transaction()
    live = evaluate(root, selection)
    assert live == advanced.tracked.result
    assert root.transaction_info().origin is TransactionOrigin.MIGRATION_READ
    live_calls = [call for call in runner.calls if call.mode is MigrationMode.LIVE]
    assert {call.record for call in live_calls} == {first, second}
    assert len({call.transaction for call in live_calls}) == 1
    root.rollback()


@pytest.mark.parametrize("scope", ["base_scan", "derived_scan", "record_read"])
def test_tracked_head_follows_actual_concept_ancestry(scope):
    _, root, subject, _, runner = _world()
    root.start_transaction()
    schema = root.get_concept("concept").get_concept_builder("DerivedRun")
    schema.set_keyed_property("extends", subject, metadata.reference(subject))
    derived = schema.build()
    record = root.get_instance(derived).get_concept_builder("")
    record.set_property("seconds", number(180))
    identity = record.build()
    root.commit()
    match = Condition.leaf("minutes", Predicate.one_of((number(3),)))
    if scope == "record_read":
        rule = Where(Ids((identity,)), match)
    else:
        rule = Scan("Run" if scope == "base_scan" else "DerivedRun", match)
    selection = Selection((Rule("matching", rule),))
    tracked = evaluate_tracked(root, selection, reference=True)
    assert not tracked.result.records
    runner.converters["Change"] = lambda old, new: new.set(
        "minutes", number(old.get("seconds").value // 60)
    )
    publisher = derived if scope == "base_scan" else subject
    _publish_fixture(root, _proposal(root, publisher, "change", add=("minutes",)))
    moved = advance(root, tracked)
    assert moved.affected and set(moved.delta.added) == {identity}
    assert moved.tracked.result == evaluate(root.at(root.get_version()), selection)
    assert not root.in_transaction()


def test_stale_idle_cursor_cannot_open_a_writer_at_a_later_overlay_capture():
    _, root, subject, records, runner = _world()
    record = records[0]
    overlay = root.create_handle(HandleEnum.OVERLAY)
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    cursor = overlay.instances_of(subject)
    root.start_transaction()
    root.get_instance(record).set_property("title", metadata.text("newer"))
    root.commit()
    with pytest.raises(NotAllowed, match="migration_capture_changed"):
        next(iter(cursor))
    assert not overlay.in_transaction()


@pytest.mark.parametrize("unrelated_edit", [False, True])
def test_idle_cursor_binds_an_explicit_attempt_at_its_base(unrelated_edit):
    _, root, subject, records, runner = _world()
    _, settings = _settings(root)
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    rows = iter(root.instances_of(subject))
    root.start_transaction()
    if unrelated_edit:
        settings.set_property("notes", metadata.text("preserved"))
    attempt = root.transaction_info()
    assert next(rows).get_instance_id() == records[0]
    assert root.transaction_info() == attempt
    assert runner.calls[-1].transaction == attempt.attempt
    root.rollback()
    root.start_transaction()
    replacement = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_context_ended"):
        next(rows)
    assert root.transaction_info() == replacement and not root._tx.materialized
    root.rollback()


def test_idle_cursor_refuses_an_explicit_attempt_at_a_newer_base():
    _, root, subject, _, runner = _world()
    _, settings = _settings(root)
    runner.converters["Change"] = lambda old, new: new.set("minutes", number(1))
    _publish_fixture(root, _proposal(root, subject, "change", add=("minutes",)))
    rows = iter(root.instances_of(subject))
    root.start_transaction()
    settings.set_property("notes", metadata.text("moves base"))
    root.commit()
    root.start_transaction()
    attempt = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_capture_changed"):
        next(rows)
    assert root.transaction_info() == attempt and not runner.calls
    root.rollback()


def test_idle_cursor_refuses_conflicting_edits_in_a_same_base_attempt():
    _, root, subject, _, runner = _world()
    identity, settings = _settings(root)

    def convert(old, new):
        new.set("minutes", new.reference(identity).get("offset"))

    runner.converters["Change"] = convert
    _publish_fixture(root, _proposal(root, subject, "change", add=("minutes",)))
    rows = iter(root.instances_of(subject))
    root.start_transaction()
    settings.set_property("offset", number(7))
    attempt = root.transaction_info()
    with pytest.raises(NotAllowed, match="migration_capture_changed"):
        next(rows)
    assert root.transaction_info() == attempt and not root._tx.materialized
    assert settings.get_property("offset") == number(7)
    assert [call.transaction for call in runner.calls] == [attempt.attempt]
    root.rollback()


def test_records_created_after_transition_get_a_current_epoch_receipt():
    _, root, subject, _, runner = _world()
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    root.start_transaction()
    specification = root.get_instance(subject).get_concept_builder("")
    specification.set_property("minutes", number(4))
    specification.set_property("remainder", number(9))
    record = specification.build()
    assert root.get_instance(record).get_property("minutes") == number(4)
    assert not root.ensure_migrated(record)
    root.commit()
    assert root.get_instance(record).get_property("remainder") == number(9)
    assert not runner.calls and not root.in_transaction()


@pytest.mark.parametrize("kind", ["converted", "created"])
def test_applied_receipt_uses_the_ordinary_handle_local_store(kind):
    catalog, root, subject, (old, _), runner = _world()
    runner.converters["Split"] = _split
    edge = _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    target = root.get_instance(edge).get_property("target_schema").value
    child = root.create_handle(HandleEnum.OVERLAY)

    def pointer(handle, record):
        return handle.get_keyed_property("migration_applied", f"{record}/{target}")

    def assert_absent(handle, record):
        with pytest.raises(NotThere, match="store_property"):
            pointer(handle, record)

    def stage():
        if kind == "converted":
            assert root.get_instance(old).get_property("minutes") == number(2)
            return old
        root.start_transaction()
        builder = root.get_instance(subject).get_concept_builder("")
        builder.set_property("minutes", number(2))
        builder.set_property("remainder", number(5))
        return builder.build()

    assert_absent(root, old)
    rolled_back_record = stage()
    rolled_back = pointer(root, rolled_back_record)
    assert_absent(child, rolled_back_record)
    receipt = root.get_instance(rolled_back.value)
    assert receipt.get_concept_id() == metadata.APPLIED
    assert receipt.get_property("kind") == metadata.text(kind)
    root.rollback()
    assert_absent(root, rolled_back_record)

    record = stage()
    accepted = pointer(root, record)
    assert accepted != rolled_back
    root.commit()
    assert pointer(root, record) == accepted
    assert_absent(child, record)

    reopened = catalog.open(name="reference").get_handle("root")
    reopened_child = next(
        handle for handle in reopened.iterator() if handle.get_id() == child.get_id()
    )
    assert pointer(reopened, record) == accepted
    assert_absent(reopened_child, record)
    if kind == "created":
        assert_absent(reopened, rolled_back_record)
    assert reopened_child.get_instance(record).get_property("minutes") == number(2)
    assert not reopened.in_transaction() and not reopened_child.in_transaction()
    assert len(runner.calls) == (2 if kind == "converted" else 0)


def test_create_under_a_pending_derived_class_after_parent_migration():
    _, root, subject, _, runner = _world()
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    root.start_transaction()
    schema = root.get_concept("concept").get_concept_builder("DerivedRun")
    schema.set_keyed_property("extends", subject, metadata.reference(subject))
    derived = schema.build()
    record = root.get_instance(derived).get_concept_builder("")
    record.set_property("minutes", number(4))
    record.set_property("remainder", number(2))
    identity = record.build()
    assert root.get_instance(identity).get_property("minutes") == number(4)
    root.commit()
    instance = root.get_instance(identity)
    assert instance.get_concept_id() == derived
    assert instance.get_property("remainder") == number(2)
    assert not root.in_transaction() and not runner.calls


def test_reference_reads_exact_detached_prefix_and_finish_as_one_batch():
    _, root, subject, records, runner = _world()
    first, second = records

    def split(old, new):
        _split(old, new)
        if old.uuid == first:
            peer = new.reference(second)
            assert peer.get("minutes") == number(3)
            assert peer.get("duration") is None

    runner.converters["Split"] = split
    start = _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    fail = True

    def combine(old, new):
        if old.uuid == second:
            assert old.reference(first).get("minutes") == number(2)
            if fail:
                raise ValueError("dependent conversion failed")
        new.set(
            "duration",
            number(old.get("minutes").value * 60 + old.get("remainder").value),
        )

    runner.converters["Combine"] = combine
    end = _publish_fixture(
        root,
        _proposal(
            root,
            subject,
            "combine",
            add=("duration",),
            drop=("minutes", "remainder"),
            depends_on=(start,),
        ),
    )
    with pytest.raises(MigrationFailed) as error:
        root.get_instance(first)
    assert error.value.record_uuid == second
    assert not root.in_transaction()
    assert not any(
        key[0] == "migration_applied" for key in root._unit.envelope.current.stores
    )
    fail = False
    runner.calls.clear()
    assert root.get_instance(first).get_property("duration") == number(125)
    assert [(call.record, call.migration) for call in runner.calls] == [
        (first, start),
        (second, start),
        (first, end),
        (second, end),
    ]
    assert root.get_instance(second).get_property("duration") == number(187)
    assert len(runner.calls) == 4
    root.commit()


def _publish_duration_chain(root, subject, reference_definition=None, *, between=None):
    split = _proposal(
        root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
    )
    if reference_definition is not None:
        (target,) = split.target_graph
        graph = (
            replace(target, properties=(*target.properties, reference_definition)),
        )
        split = replace(split, target_graph=graph)
    first = _publish_fixture(root, split)
    fixed = root.snapshot(committed=True)
    if between is not None:
        between()
    final = _publish_fixture(
        root,
        _proposal(
            root,
            subject,
            "combine",
            add=("duration",),
            drop=("minutes", "remainder"),
            depends_on=(first,),
        ),
    )
    return first, final, fixed


@pytest.mark.parametrize("late_overlay", [False, True])
def test_intermediate_target_ordinary_reference_uses_invoking_epoch(late_overlay):
    _, root, subject, (record, peer), runner = _world()
    config_id, config = _settings(root)
    kind = config.get_concept_id()
    root.start_transaction()
    field = root.get_instance(kind).define_property("labels", T.STRING, False)
    root.get_instance(field).set_property("shape", metadata.text("map"))
    config.set_property("notes", metadata.text("early"))
    config.set_keyed_property("labels", "old", metadata.text("earlier"))
    root.get_instance(peer).set_property("title", metadata.text("peer early"))
    root.commit()
    config_ref = PropertyDescriptor(
        str(uuid4()),
        "config",
        T.CONCEPT_INSTANCE,
        False,
        None,
        (
            ("shape", metadata.text("reference")),
            ("target_concept", metadata.reference(kind)),
        ),
    )
    receiver = root

    def create_receiver():
        nonlocal receiver
        receiver = root.create_handle(HandleEnum.OVERLAY)
        receiver.start_transaction()
        receiver.get_instance(config_id).set_property("offset", number(77))
        receiver.commit()

    _, _, fixed = _publish_duration_chain(
        root,
        subject,
        config_ref,
        between=create_receiver if late_overlay else None,
    )
    root.start_transaction()
    config.set_property("notes", metadata.text("much later"))
    config.remove_keyed_property("labels", "old")
    config.set_keyed_property("labels", "new", metadata.text("current"))
    late = root.get_instance(kind).create_instance()
    root.commit()
    observations = []

    def split(old, new):
        _split(old, new)
        if old.uuid == record:
            causal = old.reference(config_id).get("notes").value
            target = new.reference(config_id)
            observations.append((causal, target.get("notes").value))
            assert tuple(key.value for key in target.keys("labels")) == ("old",)
            assert target.get("offset") == number(0)
            assert new.reference(peer).get("title") == metadata.text("peer early")
            with pytest.raises(NotAcceptable, match="invisible_reference"):
                new.set("config", metadata.reference(late))
            with pytest.raises(NotThere, match="reference"):
                new.reference(late)
            new.set("config", metadata.reference(config_id))
            new.set("minutes", number(len(target.get("notes").value)))
            new.set("remainder", number(0))

    def combine(old, new):
        if old.uuid == record:
            config = new.reference(config_id)
            assert config.get("notes") == metadata.text("much later")
            assert config.get("offset") == number(77 if late_overlay else 0)
            assert tuple(key.value for key in config.keys("labels")) == ("new",)
            assert config.get("labels", "old") is None
            assert new.reference(late).uuid == late
            assert old.get("config") == metadata.reference(config_id)
            new.set("config", metadata.reference(late))
        new.set(
            "duration",
            number(60 * old.get("minutes").value + old.get("remainder").value),
        )

    runner.converters.update(Split=split, Combine=combine)
    receiver.start_transaction()
    attempt = receiver.transaction_info()
    condition = Condition.leaf("duration", Predicate.one_of((number(300),)))
    assert [row.get_instance_id() for row in receiver.find(subject, condition)] == [
        record
    ]
    assert receiver.get_instance(record).get_property("duration") == number(300)
    assert receiver.get_instance(record).get_property("config") == metadata.reference(
        late
    )
    assert receiver.transaction_info() == attempt and observations == [
        ("early", "early")
    ]
    assert fixed.get_instance(config_id).get_property("notes") == metadata.text("early")
    receiver.rollback()


@pytest.mark.parametrize("later_edit", [False, True])
def test_delayed_reference_cursor_reuses_exact_accepted_prefix(later_edit):
    _, root, subject, (record, peer), runner = _world()
    settings_id, settings = _settings(root)
    first, final, _ = _publish_duration_chain(root, subject)
    external = 7

    def split(old, new):
        if old.uuid == peer:
            assert new.reference(settings_id).get("offset") == number(0)
            minutes = external
        else:
            minutes = new.reference(peer).get("minutes").value
        new.set("minutes", number(minutes))
        new.set("remainder", number(1 if old.uuid == record else 0))

    def combine(old, new):
        new.set(
            "duration",
            number(60 * old.get("minutes").value + old.get("remainder").value),
        )

    runner.converters.update(Split=split, Combine=combine)
    root.start_transaction()
    delayed = iter(
        root.find(subject, Condition.leaf("duration", Predicate.one_of((number(421),))))
    )
    if later_edit:
        settings.set_property("offset", number(55))
    attempt = root.transaction_info()
    assert root.get_instance(peer).get_property("duration") == number(420)
    external = 8
    assert [row.get_instance_id() for row in delayed] == [record]
    assert root.get_instance(record).get_property("duration") == number(421)
    assert root.get_instance(peer).get_property("duration") == number(420)
    assert root.transaction_info() == attempt
    assert sorted((call.record, call.migration) for call in runner.calls) == sorted(
        (identity, step) for identity in (record, peer) for step in (first, final)
    )
    assert all(call.transaction == attempt.attempt for call in runner.calls)
    assert len({call.source_capture for call in runner.calls}) == 1
    target = root.get_instance(first).get_property("target_schema").value
    with pytest.raises(NotThere, match="store_property"):
        root.get_keyed_property("migration_applied", f"{peer}/{target}")
    root.rollback()


def test_intermediate_target_ignores_receipt_newer_than_its_exact_view():
    _, root, subject, (record, peer), runner = _world()

    def split(old, new):
        _split(old, new)
        if old.uuid == record:
            earlier_peer = new.reference(peer)
            assert earlier_peer.get("minutes") == number(3)

    def combine(old, new):
        new.set(
            "duration",
            number(60 * old.get("minutes").value + old.get("remainder").value),
        )

    def commit_peer():
        assert root.get_instance(peer).get_property("minutes") == number(3)
        root.commit()

    runner.converters.update(Split=split, Combine=combine)
    _publish_duration_chain(root, subject, between=commit_peer)
    assert root.get_instance(record).get_property("duration") == number(125)
    root.rollback()


@pytest.mark.parametrize("nested", [False, True])
def test_overlay_born_after_publication_derives_the_record_source(nested):
    _, root, subject, records, runner = _world()
    record = records[0]
    runner.converters["Split"] = _split
    parent = root.create_handle(HandleEnum.OVERLAY) if nested else root
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    child = parent.create_handle(HandleEnum.OVERLAY)
    before = child.get_version()
    assert child.get_instance(record).get_property("minutes") == number(2)
    assert runner.calls[-1].source_capture.version.layers[0] == before.layers[0]
    assert not root.in_transaction() and not parent.in_transaction()
    child.commit()
    baseline = len(runner.calls)
    assert child.get_instance(record).get_property("remainder") == number(5)
    assert not child.in_transaction() and len(runner.calls) == baseline


def test_dropped_and_rebound_map_name_masks_obsolete_keys_across_steps():
    _, root, subject, records, runner = _world()
    record = records[0]
    root.start_transaction()
    schema = root.get_instance(subject)
    original = schema.define_property("segments", T.STRING, False)
    root.get_instance(original).set_property("shape", metadata.text("map"))
    root.get_instance(record).set_keyed_property(
        "segments", "old", metadata.text("legacy")
    )
    root.commit()
    earlier = root.snapshot(committed=True)
    runner.converters["Drop"] = lambda old, new: None
    drop = _publish_fixture(
        root, _proposal(root, subject, "drop", add=(), drop=("segments",))
    )
    target = PropertyDescriptor(
        str(uuid4()),
        "segments",
        T.NUMBER,
        False,
        None,
        (("shape", metadata.text("map")),),
    )
    proposal = _proposal(root, subject, "restore", add=(), depends_on=(drop,))
    (descriptor,) = proposal.target_graph
    proposal = replace(
        proposal,
        target_graph=(
            replace(descriptor, properties=(*descriptor.properties, target)),
        ),
    )

    def restore(old, new):
        assert old.get("segments", "old") is None
        assert new.keys("segments") == ()
        new.set("segments", number(7), "new")

    runner.converters["Restore"] = restore
    _publish_fixture(root, proposal)
    matching = Condition.leaf(
        "segments", Look.entry("new"), Predicate.one_of((number(7),))
    )
    obsolete = Condition.leaf("segments", Look.entry("old"), Predicate.exists())
    assert {row.get_instance_id() for row in root.find(subject, matching)} == set(
        records
    )
    assert not list(root.find(subject, obsolete))
    assert [
        key.value for key in root.get_instance(record).get_property_keys("segments")
    ] == ["new"]
    root.rollback()
    assert not root.in_transaction()
    fixed = root.snapshot(committed=True)
    assert not list(fixed.find(subject, obsolete))
    assert [
        key.value for key in fixed.get_instance(record).get_property_keys("segments")
    ] == ["new"]
    assert earlier.get_instance(record).get_keyed_property(
        "segments", "old"
    ) == metadata.text("legacy")
    assert {row.get_instance_id() for row in root.find(subject, matching)} == set(
        records
    )
    root.commit()
    assert not list(root.find(subject, obsolete)) and not root.in_transaction()


def test_implicit_conversion_prechecks_runtime_before_opening_a_writer():
    _, root, subject, records, runner = _world()
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    runner.runtime_manifest = lambda: "{}"
    before = dict(root._storage._session.owner.attempts)
    with pytest.raises(NotAllowed, match="migration_runtime_mismatch"):
        root.get_instance(records[0])
    assert root._storage._session.owner.attempts == before
    assert not root.in_transaction() and not runner.calls


def test_fixed_pending_capture_is_transient_and_live_cancellation_preserves_prior_batch():
    _, root, subject, records, runner = _world()
    first, second = records

    def split(old, new):
        _split(old, new)
        if old.uuid == second:
            raise KeyboardInterrupt

    runner.converters["Split"] = split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    root.start_transaction()
    original = root.transaction_info()
    snapshot = root.snapshot()
    assert snapshot.get_instance(first).get_property("minutes") == number(2)
    assert runner.calls[-1].mode is MigrationMode.HISTORICAL
    assert runner.calls[-1].transaction is None and not root._tx.materialized
    assert root.ensure_migrated(first)
    with pytest.raises(KeyboardInterrupt):
        root.ensure_migrated(second)
    assert root.transaction_info() == original
    assert root.get_instance(first).get_property("remainder") == number(5)
    assert len(root._tx.materialized) == 1
    root.commit()
    assert not root.in_transaction()


def test_read_only_cursor_and_closed_overlay_transient_conversion():
    catalog, root, subject, records, runner = _world()
    record = records[0]
    overlay = root.create_handle(HandleEnum.OVERLAY)
    runner.converters["Split"] = _split
    _publish_fixture(
        root,
        _proposal(
            root, subject, "split", add=("minutes", "remainder"), drop=("seconds",)
        ),
    )
    read_only = catalog.open(name="reference", read_only=True).get_handle("root")
    with pytest.raises(NotAllowed, match="migration_requires_write"):
        read_only.get_instance(record)
    assert not read_only.in_transaction()
    overlay.close()
    assert overlay.get_instance(record).get_property("minutes") == number(2)
    assert runner.calls[-1].mode is MigrationMode.HISTORICAL
    assert not overlay.in_transaction()
