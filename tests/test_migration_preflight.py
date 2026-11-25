from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
from gyldan_core import (
    HandleEnum,
    LayerChange,
    NotAcceptable,
    NotAllowed,
    NotThere,
    PropertyDescriptor,
    PropertyType,
    PropertyValue,
    QueryKey,
    Version,
)
from gyldan_core.migrations import (
    MigrationMode,
    MigrationOutcome,
    MigrationProposal,
    PythonMigrationScript,
    ValidatorRetention,
    canonical_json,
    encode_read,
)
from gyldan_core.validation import value
from gyldan_testing import MemoryCatalog, MemoryStorage

_MANIFEST = canonical_json(
    {
        "runner": "gyldan.python_migration.v1",
        "implementation": "test",
        "python_version": "3.13.5",
        "cache_tag": "test",
        "environment_digest": "0" * 64,
        "modules": [],
    }
).decode("utf-8")
_SOURCE = "class Converter:\n    def migrator(self, old, new):\n        pass\n"


class _Runner:
    def __init__(self, convert, manifest=_MANIFEST):
        self.convert = convert
        self.manifest = manifest

    def runtime_manifest(self):
        return self.manifest

    def invoke(self, invocation, old, new):
        return self.convert(invocation, old, new)


def _number(number):
    return PropertyValue(number, PropertyType.NUMBER)


def _text(value):
    return PropertyValue(value, PropertyType.STRING)


def _reference(identity):
    return PropertyValue(identity, PropertyType.CONCEPT_INSTANCE)


def _setup():
    catalog = MemoryCatalog()
    storage = catalog.create("trial")
    root = storage.get_handle("root")
    root.start_transaction()
    concept = root.get_concept("concept").get_concept_builder("Run").build()
    run = root.get_instance(concept)
    run.define_property("duration_seconds", PropertyType.NUMBER, False)
    run.define_property("title", PropertyType.STRING, False)
    record = run.create_instance()
    root.get_instance(record).set_property("duration_seconds", _number(125))
    root.get_instance(record).set_property("title", _text("Original"))
    root.commit()
    return catalog, storage, root, concept, record


def _record(handle, concept, seconds):
    record = handle.get_instance(concept).create_instance()
    handle.get_instance(record).set_property("duration_seconds", _number(seconds))
    return record


def _definition(name, property_type, *, required=False, default=None, shape=None):
    fields = () if shape is None else (("shape", _text(shape)),)
    return PropertyDescriptor(
        str(uuid4()), name, property_type, required, default, fields
    )


def _proposal(
    root, concept, *, add=(), remove=(), update=None, convert=False, **kwargs
):
    descriptor = root.schema(concept)[concept]
    properties = (
        tuple(
            (update or {}).get(prop.name, prop)
            for prop in descriptor.properties
            if prop.name not in remove
        )
        + add
    )
    script = None
    if convert:
        script = PythonMigrationScript(
            _SOURCE, "Converter", _MANIFEST, sha256(_SOURCE.encode()).digest()
        )
    return MigrationProposal(
        concept,
        "trial",
        (replace(descriptor, properties=properties),),
        script,
        **kwargs,
    )


def _check(handle, prepared):
    rows = []
    summary = handle.check_migrations(prepared, lambda row: rows.append(row) or True)
    return summary, rows


def _fixture_uuid(number, *, counted=False):
    if counted:
        return f"00000000-0000-4000-8000-{number:012x}"
    return f"00000000-0000-4000-8000-{number:012}"


def test_admitted_assessment_evidence_matches_native_fixture():
    uid = _fixture_uuid
    ids = iter(uid(number, counted=True) for number in range(1, 30) if number != 8)
    storage = MemoryStorage(ids=lambda: next(ids), database_id=uid(500))
    root = storage.get_handle("main")
    # Match the native fixture's bootstrap coordinate without adding model data.
    root.start_transaction()
    root.set_store_property("fixture_seed", _number(1))
    root.commit()
    root.start_transaction()
    subject = root.get_concept("concept").get_concept_builder("Sample").build()
    schema = root.get_instance(subject)
    value_id = schema.define_property("value", PropertyType.NUMBER, False)
    parts_id = schema.define_property("parts", PropertyType.STRING, False)
    root.get_instance(parts_id).set_property("shape", _text("map"))
    record = schema.create_instance()
    item = root.get_instance(record)
    item.set_property("value", _number(7))
    item.set_keyed_property("parts", False, _text("false"))
    item.set_keyed_property("parts", "a", _text("entry"))
    root.commit()
    cow = root.create_handle(HandleEnum.COW)
    assert (subject, value_id, parts_id, record) == tuple(map(uid, (3, 4, 5, 6)))
    assert root.get_version() == Version((LayerChange(uid(500), 2),))
    assert cow.get_version() == Version(
        (LayerChange(uid(7), 0), LayerChange(uid(500), 2))
    )
    group = PropertyDescriptor(
        uid(100), "group_name", PropertyType.STRING, True, _text("A")
    )
    proposal = replace(_proposal(root, subject, add=(group,)), name="assessed_change")
    prepared = root.prepare_schema_change(proposal)
    defaulted, rows = _check(root, prepared)
    assert defaulted.eligible and [row.outcome for row in rows] == [
        MigrationOutcome.PASSES_UNCHANGED
    ]

    runtime = canonical_json(
        {
            "runner": "gyldan.python_migration.v1",
            "implementation": "cpython",
            "python_version": "3.13.5",
            "cache_tag": "native-fixture",
            "environment_digest": "a" * 64,
            "modules": [],
        }
    ).decode("utf-8")

    def rebind(invocation, old, new):
        assert old.keys("parts") == (QueryKey(False), QueryKey("a"))
        assert new.keys("parts") == ()
        new.set("parts", _number(9), "new")
        assert new.get("parts", "new") == _number(9)

    root.set_migration_runner(_Runner(rebind, runtime))
    source = "class Rebind:\n    pass\n"
    original = next(
        prop
        for prop in root.schema(subject)[subject].properties
        if prop.name == "value"
    )
    tightened = replace(
        original, metadata=(("validator", _text((value > 7).to_json())),)
    )
    parts = PropertyDescriptor(
        uid(101), "parts", PropertyType.NUMBER, False, None, (("shape", _text("map")),)
    )
    proposal = replace(
        _proposal(
            root,
            subject,
            remove=("parts",),
            add=(group, parts),
            update={"value": tightened},
        ),
        name="assessed_change",
        script=PythonMigrationScript(
            source, "Rebind", runtime, sha256(source.encode()).digest()
        ),
    )
    converted, rows = _check(root, root.prepare_schema_change(proposal))
    assert converted.eligible and [
        (row.reason, row.blocks_publication) for row in rows
    ] == [
        ("validator_failed", False),
    ]
    # The corresponding Engine test asserts the same canonical read-set,
    # per-binding scan and assessment digests from its own admitted trials.
    retained_scan = "cc54a2d9ca725e8d462b770b0b42b58b2f6face73b259c6d10bbd10406bb9352"
    for assessment, step, target_keys, read_hash, scan_hash, assessment_hash in (
        (
            defaulted,
            uid(9),
            (QueryKey(False), QueryKey("a")),
            "b7ac3a5d696fdc9075b5e9168630d8959881c89646dc4cb9fe8f7cabe7b7392d",
            "adf14a3c3ec2707c6c18b732f87809d0e266b1e51850f3b6794b0b04e36742c1",
            "310f60907993eb01e5cd3203f86cef734e79fdc84467d566ba0ca7156f465488",
        ),
        (
            converted,
            uid(13, counted=True),
            (QueryKey("new"),),
            "5bb9b58bfbd9a6c24d7c632a35e0edd075f6c9471b388497ab5f24f4eb99afe9",
            "5426a417617f864733f7daa0e613c97efd89015ce1432db8d64e8d45ff60619d",
            "283fd69d73d7d8343ea13ba50e35d2416d72bd34ba6062007d1443daaaa19dc0",
        ),
    ):
        assert assessment.read_set_digest.hex() == read_hash
        assert [(handle, digest.hex()) for handle, digest in assessment._scans] == [
            (uid(7), retained_scan),
            (uid(500), scan_hash),
        ]
        assert assessment._digest.hex() == assessment_hash
        assert {row.handle for row in assessment._reads} == {uid(500)}
        assert {row.step for row in assessment._reads} == {step}
        observed = {
            (row.side, row.kind, row.property, row.key) for row in assessment._reads
        }
        expected = {
            (side, kind, "", QueryKey(None))
            for side in ("source", "target")
            for kind in ("existence", "schema")
        }
        expected.update(
            (side, kind, name, QueryKey(None))
            for side in ("source", "target")
            for kind in ("keys", "slot")
            for name in ("group_name", "parts", "value")
        )
        expected.update(
            ("source", "slot", "parts", key) for key in (QueryKey(False), QueryKey("a"))
        )
        expected.update(("target", "slot", "parts", key) for key in target_keys)
        assert observed == expected
        canonical_rows = {canonical_json(encode_read(row)) for row in assessment._reads}
        assert len(canonical_rows) == 20


def test_split_scans_pinned_overlay_and_child_subclass_without_an_attempt():
    _, storage, root, concept, record = _setup()
    overlay = root.create_handle(HandleEnum.OVERLAY)
    cow = root.create_handle(HandleEnum.COW)
    overlay.start_transaction()
    overlay.get_instance(record).set_property("duration_seconds", _number(179))
    derived = overlay.get_concept("concept").get_concept_builder("ExtendedRun").build()
    overlay.get_instance(derived).set_keyed_property(
        "extends", concept, _reference(concept)
    )
    local = _record(overlay, derived, 242)
    overlay.commit()
    fixed = root.snapshot(committed=True)
    seen = {}

    def convert(invocation, old, new):
        assert invocation.mode is MigrationMode.ASSESSMENT
        assert invocation.transaction is None
        assert old is not new and not hasattr(old, "set")
        assert old.uuid == new.uuid and old.concept_uuid == new.concept_uuid
        assert old.get("whole_minutes") is None
        assert new.get("duration_seconds") is None
        if old.uuid == record:
            assert new.get("title") == _text("Original")
        seconds = old.get("duration_seconds").value
        minutes, remaining = divmod(seconds, 60)
        new.set("whole_minutes", _number(minutes))
        new.set("remaining_seconds", _number(remaining))
        seen[invocation.handle, old.uuid] = seconds, new

    root.set_migration_runner(_Runner(convert))
    proposal = _proposal(
        root,
        concept,
        remove=("duration_seconds",),
        convert=True,
        add=(
            _definition("whole_minutes", PropertyType.NUMBER, required=True),
            _definition("remaining_seconds", PropertyType.NUMBER, required=True),
        ),
    )
    owner = storage._session.owner
    before_prepare = {**owner.attempts}, {*owner.used}
    prepared = root.prepare_schema_change(proposal)
    assert ({**owner.attempts}, {*owner.used}) == before_prepare
    assert (
        dict(prepared.versions)[cow.get_version().layers[0].handle_uuid]
        == cow.get_version()
    )
    root.set_migration_runner(None)
    root.start_transaction()
    root.get_instance(record).set_property("duration_seconds", _number(301))
    root.commit()
    versions = tuple(handle.get_version() for handle in (root, overlay, cow))
    envelopes = tuple(handle._unit.envelope for handle in (root, overlay, cow))
    before_check = {**owner.attempts}, {*owner.used}
    result, rows = _check(root, prepared)
    assert result.complete and result.eligible
    assert [row.outcome for row in rows] == [
        MigrationOutcome.PASSES_AFTER_CONVERSION
    ] * 3
    root_id, overlay_id = (version.layers[0].handle_uuid for version in versions[:2])
    assert {key: entry[0] for key, entry in seen.items()} == {
        (root_id, record): 125,
        (overlay_id, record): 179,
        (overlay_id, local): 242,
    }
    assert next(row for row in rows if row.record == local).actual_concept == derived
    assert ({**owner.attempts}, {*owner.used}) == before_check
    assert tuple(handle.get_version() for handle in (root, overlay, cow)) == versions
    assert all(
        handle._unit.envelope is original
        for handle, original in zip((root, overlay, cow), envelopes)
    )
    assert not any(handle.in_transaction() for handle in (root, overlay, cow))
    assert "whole_minutes" not in root.get_instance(concept).get_property_definitions()
    assert fixed.get_instance(record).get_property("duration_seconds") == _number(125)
    with pytest.raises(NotAllowed, match="migration_context_ended"):
        seen[root_id, record][1].set("whole_minutes", _number(500))
    repeated, _ = _check(root, prepared)
    assert result.read_set_digest == repeated.read_set_digest
    unavailable, rows = _check(root, root.prepare_schema_change(proposal))
    assert not unavailable.complete and not unavailable.eligible
    assert {row.reason for row in rows} == {"migration_runner_unavailable"}


def test_default_only_preflight_runs_on_read_only_endpoint_behind_a_writer():
    catalog, storage, root, concept, record = _setup()
    readonly = catalog.open(name="trial", read_only=True).get_handle("root")
    proposal = _proposal(
        readonly,
        concept,
        add=(
            _definition(
                "group_name", PropertyType.STRING, required=True, default=_text("B")
            ),
        ),
    )
    root.start_transaction()
    pending = _record(root, concept, 299)
    prepared = readonly.prepare_schema_change(proposal)
    before = dict(storage._session.owner.attempts)
    result, rows = _check(readonly, prepared)
    assert result.eligible and result.runtime_digest is None
    assert [(row.record, row.outcome) for row in rows] == [
        (record, MigrationOutcome.PASSES_UNCHANGED),
    ]
    assert dict(storage._session.owner.attempts) == before
    assert root.in_transaction() and not readonly.in_transaction()
    assert root.get_instance(pending).get_property("duration_seconds") == _number(299)
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        root.check_migrations(prepared, lambda row: True)
    with pytest.raises(NotAllowed, match="migration_token_stale"):
        readonly.check_migrations(replace(prepared), lambda row: True)
    root.rollback()


def test_active_publishing_overlay_refuses_prepare_and_check_after_parent_advance():
    _, _, root, concept, record = _setup()
    overlay = root.create_handle(HandleEnum.OVERLAY)
    observed = []
    overlay.set_migration_runner(
        _Runner(
            lambda invocation, old, new: observed.append(old.get("duration_seconds"))
        )
    )
    proposal = _proposal(overlay, concept, convert=True)
    prepared = overlay.prepare_schema_change(proposal)
    before = overlay.get_version()
    overlay.start_transaction()
    root.start_transaction()
    root.get_instance(record).set_property("duration_seconds", _number(180))
    root.commit()
    assert overlay.get_version() == before
    with pytest.raises(NotAllowed, match="transaction_open"):
        overlay.prepare_schema_change(proposal)
    with pytest.raises(NotAllowed, match="transaction_open"):
        _check(overlay, prepared)
    assert not observed
    fixed = overlay.snapshot(committed=True)
    fixed_report, fixed_rows = _check(fixed, fixed.prepare_schema_change(proposal))
    assert fixed_report.eligible and {row.version for row in fixed_rows} == {before}
    assert observed == [_number(125)]
    overlay.rollback()
    assert overlay.get_version() != before
    report, rows = _check(overlay, prepared)
    assert report.eligible and {row.version for row in rows} == {before}
    assert observed == [_number(125), _number(125)]
    assert overlay.get_instance(record).get_property("duration_seconds") == _number(180)


def test_report_truthiness_guards_an_independent_active_writer():
    catalog, _, root, concept, record = _setup()
    peer = catalog.open(name="trial").get_handle("root")
    prepared = root.prepare_schema_change(_proposal(root, concept))
    peer.start_transaction()
    item = peer.get_instance(record)
    item.set_property("title", _text("Accepted"))
    before = root.get_version()

    class Decision:
        def __bool__(self):
            with pytest.raises(NotAllowed, match="migration_transaction_control"):
                item.set_property("title", _text("Reentered"))
            with pytest.raises(NotAllowed, match="migration_transaction_control"):
                peer.commit()
            return False

    result = root.check_migrations(prepared, lambda row: Decision())
    assert not result.complete and not result.eligible
    assert sum(count for _, count in result.counts) == 1
    assert root.get_version() == before and peer.in_transaction()
    assert root.get_instance(record).get_property("title") == _text("Original")
    peer.commit()
    assert root.get_instance(record).get_property("title") == _text("Accepted")


def test_retained_validator_issues_block_only_under_repair_policy_or_assignment():
    _, _, root, concept, record = _setup()
    original = next(
        p
        for p in root.schema(concept)[concept].properties
        if p.name == "duration_seconds"
    )
    tightened = replace(
        original, metadata=(("validator", _text((value > 125).to_json())),)
    )
    proposal = _proposal(root, concept, update={"duration_seconds": tightened})
    retained, rows = _check(root, root.prepare_schema_change(proposal))
    assert retained.eligible and retained.blocking_count == 0
    (issue,) = rows
    assert (issue.record, issue.definition, issue.property, issue.key) == (
        record,
        original.identity,
        "duration_seconds",
        QueryKey(None),
    )
    assert not issue.blocks_publication and issue.reason == "validator_failed"
    assert issue.outcome is MigrationOutcome.REPAIR_REQUIRED
    strict = replace(proposal, validator_policy=ValidatorRetention.REQUIRE_REPAIR)
    required, rows = _check(root, root.prepare_schema_change(strict))
    assert required.complete and not required.eligible and rows[0].blocks_publication

    def write_same_value(invocation, old, new):
        new.set("duration_seconds", old.get("duration_seconds"))

    root.set_migration_runner(_Runner(write_same_value))
    explicit = _proposal(
        root, concept, update={"duration_seconds": tightened}, convert=True
    )
    failed, rows = _check(root, root.prepare_schema_change(explicit))
    assert failed.complete and not failed.eligible
    assert rows[0].outcome is MigrationOutcome.CONVERSION_FAILED
    assert rows[0].reason == "validator_failed"
    assert root.get_instance(record).get_property("duration_seconds") == _number(125)


def test_copied_target_requires_declared_source_but_step_owned_output_is_readable():
    _, _, root, concept, record = _setup()
    root.start_transaction()
    schema = root.get_instance(concept)
    schema.define_property("parts", PropertyType.STRING, False)
    schema.get_property_definition("parts").set_property("shape", _text("map"))
    root.get_instance(record).set_keyed_property("parts", "old", _text("Original"))
    root.commit()
    allowed = next(
        prop.identity
        for prop in root.schema(concept)[concept].properties
        if prop.name == "duration_seconds"
    )
    proposal = _proposal(root, concept, convert=True, input_definitions=(allowed,))

    def copied_scalar(invocation, old, new):
        new.get("title")

    def copied_key_set(invocation, old, new):
        new.keys("parts")

    for converter in (copied_scalar, copied_key_set):
        root.set_migration_runner(_Runner(converter))
        result, rows = _check(root, root.prepare_schema_change(proposal))
        assert result.complete and not result.eligible
        assert rows[0].reason == "migration_dependency_missing"

    def output(invocation, old, new):
        assert old.get("duration_seconds") == _number(125)
        new.set("title", _text("Changed"))
        new.set("parts", _text("Written"), "old")
        assert new.get("title") == _text("Changed")
        assert new.get("parts", "old") == _text("Written")
        with pytest.raises(NotAcceptable, match="migration_dependency_missing"):
            new.keys("parts")

    root.set_migration_runner(_Runner(output))
    result, rows = _check(root, root.prepare_schema_change(proposal))
    assert (
        result.eligible and rows[0].outcome is MigrationOutcome.PASSES_AFTER_CONVERSION
    )
    assert root.get_instance(record).get_property("title") == _text("Original")


def test_empty_overlay_binding_conflicts_and_cow_birth_view_is_retained():
    _, _, root, concept, record = _setup()
    overlay = root.create_handle(HandleEnum.OVERLAY)
    cow = root.create_handle(HandleEnum.COW)
    overlay.start_transaction()
    overlay_schema = overlay.get_instance(concept)
    overlay_schema.define_property("label", PropertyType.STRING, False)
    overlay_schema.define_property("segments", PropertyType.STRING, False)
    overlay_schema.get_property_definition("segments").set_property(
        "shape", _text("map")
    )
    overlay.commit()
    cow_fixed = cow.snapshot(committed=True)
    root.start_transaction()
    root.get_instance(record).set_property("title", _text("Later"))
    root.commit()
    proposal = _proposal(
        root,
        concept,
        add=(
            _definition("label", PropertyType.NUMBER),
            _definition("segments", PropertyType.NUMBER, shape="map"),
        ),
    )
    assessment, rows = _check(root, root.prepare_schema_change(proposal))
    assert assessment.complete and not assessment.eligible
    assert [
        (row.property, row.record, row.reason) for row in rows if row.blocks_publication
    ] == [
        ("label", None, "migration_conflict"),
        ("segments", None, "migration_conflict"),
    ]
    assert not overlay.get_instance(record).get_property_keys("segments")
    assert cow.get_instance(record).get_property("title") == _text("Original")
    prepared = cow.prepare_schema_change(
        _proposal(
            cow,
            concept,
            add=(_definition("memo", PropertyType.STRING, default=_text("A")),),
        )
    )
    pinned = dict(prepared.versions)
    assert pinned[root.get_version().layers[0].handle_uuid] == root.at(1).get_version()
    result, rows = _check(cow, prepared)
    assert result.eligible
    assert rows[0].version == cow_fixed.get_version()


def test_publishing_overlay_checks_its_live_ancestry_for_empty_fallback():
    _, _, root, concept, _ = _setup()
    root.start_transaction()
    root.get_instance(concept).define_property("label", PropertyType.STRING, False)
    root.commit()
    middle = root.create_handle(HandleEnum.OVERLAY)
    overlay = middle.create_handle(HandleEnum.OVERLAY)
    cow = middle.create_handle(HandleEnum.COW)
    cow_overlay = cow.create_handle(HandleEnum.OVERLAY)

    def rebind(publisher):
        return publisher.prepare_schema_change(
            _proposal(
                publisher,
                concept,
                remove=("label",),
                add=(_definition("label", PropertyType.NUMBER),),
            )
        )

    for publisher in (middle, overlay):
        assessment, rows = _check(publisher, rebind(publisher))
        assert assessment.complete and not assessment.eligible
        own_issues = [
            row
            for row in rows
            if row.handle == publisher.get_version().layers[0].handle_uuid
            and row.blocks_publication
        ]
        assert [(row.property, row.record, row.reason) for row in own_issues] == [
            ("label", None, "migration_conflict"),
        ]
    assessment, rows = _check(cow, rebind(cow))
    assert assessment.complete and assessment.eligible
    assert len(rows) == 2
    assert rows[0].version in (cow.get_version(), cow_overlay.get_version())


def test_overlay_cannot_extend_a_migration_to_an_unrelated_concept():
    _, _, root, concept, _ = _setup()
    original = next(
        prop
        for prop in root.schema(concept)[concept].properties
        if prop.name == "duration_seconds"
    )
    overlay = root.create_handle(HandleEnum.OVERLAY)
    overlay.start_transaction()
    local = overlay.get_concept("concept").get_concept_builder("Unrelated").build()
    overlay.get_instance(local).use_property(original.identity)
    record = _record(overlay, local, -5)
    overlay.commit()
    tightened = replace(
        original, metadata=(("validator", _text((value >= 0).to_json())),)
    )
    proposal = _proposal(root, concept, update={"duration_seconds": tightened})
    result, rows = _check(root, root.prepare_schema_change(proposal))
    assert result.complete and not result.eligible
    (conflict,) = (row for row in rows if row.blocks_publication)
    assert (conflict.actual_concept, conflict.property, conflict.reason) == (
        local,
        "duration_seconds",
        "migration_conflict",
    )
    assert overlay.get_instance(record).get_property("duration_seconds") == _number(-5)


def test_rebound_map_masks_all_old_keys_in_detached_projection():
    _, _, root, concept, record = _setup()
    root.start_transaction()
    schema = root.get_instance(concept)
    schema.define_property("segments", PropertyType.STRING, False)
    schema.get_property_definition("segments").set_property("shape", _text("map"))
    item = root.get_instance(record)
    for key in (True, 1, 1.0, "old"):
        item.set_keyed_property("segments", key, _text("old"))
    root.commit()
    old_keys = (QueryKey(True), QueryKey(1), QueryKey(1.0), QueryKey("old"))

    def convert(invocation, old, new):
        assert old.keys("segments") == old_keys
        assert new.keys("segments") == ()
        assert new.get("segments", "old") is None
        assert new.get("title") == _text("Original")
        new.set("segments", _number(3), "new")
        assert new.keys("segments") == (QueryKey("new"),)

    root.set_migration_runner(_Runner(convert))
    proposal = _proposal(
        root,
        concept,
        remove=("segments",),
        convert=True,
        add=(_definition("segments", PropertyType.NUMBER, shape="map"),),
    )
    result, rows = _check(root, root.prepare_schema_change(proposal))
    assert result.eligible
    assert rows[0].outcome is MigrationOutcome.PASSES_AFTER_CONVERSION
    assert item.get_property_keys("segments") == old_keys
    with pytest.raises(NotThere):
        item.get_keyed_property("segments", "new")
    refused, rows = _check(
        root, root.prepare_schema_change(replace(proposal, script=None))
    )
    assert not refused.eligible
    assert [(row.key, row.reason) for row in rows] == [
        (key, "migration_conversion_required") for key in old_keys
    ]


def test_source_reference_stays_old_and_target_reference_uses_one_detached_trial():
    _, _, root, concept, first = _setup()
    root.start_transaction()
    root.get_instance(concept).define_property(
        "related", PropertyType.CONCEPT_INSTANCE, False
    )
    second = _record(root, concept, 321)
    root.get_instance(first).set_property("related", _reference(second))
    root.commit()
    invoked = []

    def convert(invocation, old, new):
        invoked.append(old.uuid)
        if (other := old.get("related")) is None:
            new.set("minutes", _number(old.get("duration_seconds").value // 60))
            return
        source = old.reference(other.value)
        target = new.reference(other.value)
        assert source.get("duration_seconds") == _number(321)
        assert source.get("minutes") is None
        assert not hasattr(target, "set")
        new.set("minutes", target.get("minutes"))

    root.set_migration_runner(_Runner(convert))
    result, rows = _check(
        root,
        root.prepare_schema_change(
            _proposal(
                root,
                concept,
                convert=True,
                add=(_definition("minutes", PropertyType.NUMBER, required=True),),
            )
        ),
    )
    assert result.eligible and len(rows) == 2
    assert sorted(invoked) == sorted((first, second))


def test_callback_reentry_cancellation_and_unsupported_multi_parent_are_read_only():
    catalog, storage, root, concept, record = _setup()
    peer = catalog.open(name="trial").get_handle("root")
    child = root.create_handle(HandleEnum.OVERLAY)
    child.start_transaction()
    buffered = child.get_instance(concept).get_concept_builder("")
    buffered.set_property("title", _text("Before"))
    child.get_instance(record).set_property("title", _text("Legitimate pending"))

    def mutate(invocation, old, new):
        for action in (
            peer.start_transaction,
            child.commit,
            child.rollback,
            peer.close,
            lambda: child.get_instance(record).set_property("title", _text("Blocked")),
            lambda: buffered.set_property("title", _text("Blocked")),
        ):
            with pytest.raises(NotAllowed, match="migration_transaction_control"):
                action()
        raise KeyboardInterrupt()

    root.set_migration_runner(_Runner(mutate))
    prepared = root.prepare_schema_change(_proposal(root, concept, convert=True))
    attempts = dict(storage._session.owner.attempts)
    with pytest.raises(KeyboardInterrupt):
        _check(root, prepared)
    assert storage._session.owner.attempts == attempts
    assert child.get_instance(record).get_property("title") == _text(
        "Legitimate pending"
    )
    built = buffered.build()
    child.commit()
    assert child.get_instance(built).get_property("title") == _text("Before")

    def stop(row):
        with pytest.raises(NotAllowed, match="migration_transaction_control"):
            peer.start_transaction()
        return False

    prepared = root.prepare_schema_change(_proposal(root, concept))
    cancelled = root.check_migrations(prepared, stop)
    assert not cancelled.complete and not cancelled.eligible
    assert sum(count for _, count in cancelled.counts) == 1
    assert not root.in_transaction() and not peer.in_transaction()
    root.create_handle(HandleEnum.OVERLAY, parents=(child,))
    with pytest.raises(NotAcceptable, match="single parent"):
        root.prepare_schema_change(_proposal(root, concept))
