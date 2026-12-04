from dataclasses import replace
from hashlib import sha256
from json import loads
from uuid import uuid4

import pytest
from gyldan_core import (
    HandleEnum,
    LayerChange,
    MigrationFailed,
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
    MigrationReportRow,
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
_NATIVE_MANIFEST = canonical_json(
    {
        "runner": "gyldan.python_migration.v1",
        "implementation": "cpython",
        "python_version": "3.13.5",
        "cache_tag": "native-fixture",
        "environment_digest": "a" * 64,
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


def _native_fixture_root(*, omit_attempts=()):
    ids = iter(
        _fixture_uuid(number, counted=True)
        for number in range(2, 30)  # Native bootstrap draws the first attempt ID.
        if number not in omit_attempts
    )
    storage = MemoryStorage(ids=lambda: next(ids), database_id=_fixture_uuid(500))
    return storage.get_handle("main")


def test_admitted_assessment_evidence_matches_native_fixture():
    uid = _fixture_uuid
    root = _native_fixture_root(omit_attempts=(8,))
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
    assert root.get_version() == Version.compose(LayerChange(uid(500), 2))
    assert cow.get_version() == Version.compose(
        LayerChange(uid(7), 0), ((HandleEnum.COW, root.get_version()),)
    )
    group = PropertyDescriptor(
        uid(100), "group_name", PropertyType.STRING, True, _text("A")
    )
    proposal = replace(
        _proposal(
            root, subject, add=(group,), validator_policy=ValidatorRetention.RETAIN_EXISTING
        ),
        name="assessed_change",
    )
    prepared = root.prepare_schema_change(proposal)
    defaulted, rows = _check(root, prepared)
    assert defaulted.eligible and [row.outcome for row in rows] == [
        MigrationOutcome.PASSES_UNCHANGED
    ]

    def rebind(invocation, old, new):
        assert old.keys("parts") == (QueryKey(False), QueryKey("a"))
        assert new.keys("parts") == ()
        new.set("parts", _number(9), "new")
        assert new.get("parts", "new") == _number(9)

    root.set_migration_runner(_Runner(rebind, _NATIVE_MANIFEST))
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
            validator_policy=ValidatorRetention.RETAIN_EXISTING,
        ),
        name="assessed_change",
        script=PythonMigrationScript(
            source, "Rebind", _NATIVE_MANIFEST, sha256(source.encode()).digest()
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
    retained_scan = "9995c0aaf926e2406bfe28f647f538a8d5ca2511f3f32a9b1e1b3fbdcf286b5d"
    for assessment, step, target_keys, read_hash, scan_hash, assessment_hash in (
        (
            defaulted,
            uid(9),
            (QueryKey(False), QueryKey("a")),
            "2717ed4ad24f55ef1775f2c40d96064cd5fb655dce8583289922f6b8444acca4",
            "29a0b681bd8680ba2d94bed98291fe79668c0d511c5cf2584d630d6228fe13ac",
            "79d9614def8128633f9f7b4ad69f8eaac92dacbf11f4c7cf7f1e486cdd15a62d",
        ),
        (
            converted,
            uid(13, counted=True),
            (QueryKey("new"),),
            "94111a5f42c8861ceda3c17df3c096fd696ff7dadae25a549b0d63b32035b034",
            "3136a1631309975df3e079b340db2a47ca2ee5f3db7958409d52945762222e71",
            "33f14168dee73075b4ecec095c688275cb78197148c242d5841d35eec11ddcb9",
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


def test_reference_acquisition_attests_only_observed_metadata():
    uid = _fixture_uuid
    root = _native_fixture_root()
    root.start_transaction()
    concepts = root.get_concept("concept")
    subject = concepts.get_concept_builder("Subject").build()
    schema = root.get_instance(subject)
    field_id = schema.define_property("value", PropertyType.NUMBER, False)
    record = schema.create_instance()
    root.get_instance(record).set_property("value", _number(7))
    peer_concept = concepts.get_concept_builder("Peer").build()
    peer = root.get_instance(peer_concept).create_instance()
    root.commit()
    assert (subject, field_id, record, peer_concept, peer) == tuple(
        map(uid, range(3, 8))
    )
    assert root.get_version() == Version.compose(LayerChange(uid(500), 2))
    mode = "acquire"

    def follow(invocation, old, new):
        assert invocation.migration == uid(8)
        for owner in (old, new):
            linked = owner.reference(peer)
            if mode == "identity":
                assert linked.uuid == peer
                assert linked.concept_uuid == peer_concept
            elif mode == "schema":
                assert len(linked.schema.digest) == 32

    root.set_migration_runner(_Runner(follow, _NATIVE_MANIFEST))
    source = "class Trial:\n    pass\n"
    group = PropertyDescriptor(
        uid(100), "group_name", PropertyType.STRING, True, _text("A")
    )
    proposal = replace(
        _proposal(
            root, subject, add=(group,), validator_policy=ValidatorRetention.RETAIN_EXISTING
        ),
        name="assessed_change",
        script=PythonMigrationScript(
            source, "Trial", _NATIVE_MANIFEST, sha256(source.encode()).digest()
        ),
    )
    prepared = root.prepare_schema_change(proposal)
    acquisitions, rows = _check(root, prepared)
    assert acquisitions.eligible and [row.record for row in rows] == [record]
    mode = "identity"
    identities, _ = _check(root, prepared)
    assert identities.read_set_digest == acquisitions.read_set_digest
    assert identities._digest == acquisitions._digest
    mode = "schema"
    schemas, rows = _check(root, prepared)
    assert schemas.eligible and [row.record for row in rows] == [record]
    assert {
        row.step for assessment in (acquisitions, schemas) for row in assessment._reads
    } == {uid(8)}

    def canonical_rows(assessment):
        return {canonical_json(encode_read(row)) for row in assessment._reads}

    baseline = canonical_rows(acquisitions)
    observed = canonical_rows(schemas)
    extra = {
        canonical_json(encode_read(row))
        for row in schemas._reads
        if row.kind == "schema" and row.record == peer
    }
    assert len(extra) == 2
    assert {
        (row.kind, row.side) for row in acquisitions._reads if row.record == peer
    } == {("existence", "source"), ("existence", "target")}
    assert observed == baseline | extra
    assert len(baseline) == 14 and len(observed) == 16
    for assessment, read_hash, scan_hash, assessment_hash in (
        (
            acquisitions,
            "6e7b28391ec64ddca201ad1ba722dd59210c444c61f6f5eff98308f74f4d091f",
            "22a673ea9d59b084154d2c017260ac5a8697ebc8b1170a7f833fdc8353d95d70",
            "7bddd84932e8e13b60036c7c51f890d79f3e9a9a5f58b21c9f506edd28e38c0c",
        ),
        (
            schemas,
            "ca4b2115ebf065ed529afe3ab5f8c560d496f7817aca49051f5546f3e7ce1c27",
            "4933e31c3fef510aaaac2e170a7f2847e66b69b2fabf5d9819beef786e7a86b1",
            "a51bc466ffd059d6d55a4bfdd98f7562b63a667343445ef729e0f2e1c59b1287",
        ),
    ):
        assert assessment.read_set_digest.hex() == read_hash
        assert assessment._scans == ((uid(500), bytes.fromhex(scan_hash)),)
        assert assessment._digest.hex() == assessment_hash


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
    opt_in = replace(proposal, validator_policy=ValidatorRetention.RETAIN_EXISTING)
    retained, rows = _check(root, root.prepare_schema_change(opt_in))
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
    assert proposal == strict
    for candidate in (proposal, strict):
        required, rows = _check(root, root.prepare_schema_change(candidate))
        assert required.complete and not required.eligible and required.blocking_count == 1
        (blocked,) = rows
        assert (blocked.record, blocked.definition, blocked.property, blocked.key) == (
            issue.record,
            issue.definition,
            issue.property,
            issue.key,
        )
        assert blocked.outcome is issue.outcome and blocked.reason == issue.reason
        assert blocked.blocks_publication

    def write_same_value(invocation, old, new):
        new.set("duration_seconds", old.get("duration_seconds"))

    root.set_migration_runner(_Runner(write_same_value))
    explicit = _proposal(
        root,
        concept,
        update={"duration_seconds": tightened},
        convert=True,
        validator_policy=ValidatorRetention.RETAIN_EXISTING,
    )
    failed, rows = _check(root, root.prepare_schema_change(explicit))
    assert failed.complete and not failed.eligible
    assert rows[0].outcome is MigrationOutcome.CONVERSION_FAILED
    assert rows[0].reason == "validator_failed"
    assert root.get_instance(record).get_property("duration_seconds") == _number(125)


def test_default_policy_checks_live_secondary_receiver_and_preserves_frozen_receiver():
    catalog, storage, root, concept, record = _setup()
    publisher = root.create_handle(HandleEnum.OVERLAY)
    owner = root.create_handle(HandleEnum.OVERLAY)
    live = owner.create_handle(links=((owner, HandleEnum.OVERLAY), (publisher, HandleEnum.OVERLAY)))
    frozen = owner.create_handle(links=((owner, HandleEnum.OVERLAY), (publisher, HandleEnum.COW)))
    for receiver in (live, frozen):
        receiver.start_transaction()
        receiver.get_instance(record).set_property("duration_seconds", _number(-2))
        receiver.commit()
    live_id, live_version = live.get_id(), live.get_version()
    publisher_id, publisher_version = publisher.get_id(), publisher.get_version()

    reopened = catalog.open(name="trial", read_only=True).get_handle("root")
    publisher = next(handle for handle in reopened.iterator() if handle.get_id() == publisher_id)
    original = next(prop for prop in publisher.schema(concept)[concept].properties
                    if prop.name == "duration_seconds")
    tightened = replace(
        original, metadata=(("validator", _text((value >= 0).to_json())),)
    )
    proposal = _proposal(publisher, concept, update={"duration_seconds": tightened})
    attempts = dict(storage._session.owner.attempts)
    prepared = publisher.prepare_schema_change(proposal)
    result, rows = _check(publisher, prepared)
    assert result.complete and not result.eligible and result.blocking_count == 1
    (issue,) = (row for row in rows if row.blocks_publication)
    assert (issue.handle, issue.version, issue.record, issue.property) == (
        live_id, live_version, record, "duration_seconds",
    )
    assert issue.reason == "validator_failed" and issue.outcome is MigrationOutcome.REPAIR_REQUIRED
    assert tuple(publisher.iterator()) == (publisher,)
    assert storage._session.owner.attempts == attempts
    assert publisher.get_version() == publisher_version
    assert frozen.get_instance(record).get_property("duration_seconds") == _number(-2)


@pytest.mark.parametrize("policy", tuple(ValidatorRetention))
def test_assignment_report_context_belongs_to_the_escaping_error(policy):
    _, storage, root, concept, record = _setup()
    root.start_transaction()
    root.get_instance(record).set_property("duration_seconds", _number(-5))
    root.commit()
    original = next(
        prop
        for prop in root.schema(concept)[concept].properties
        if prop.name == "duration_seconds"
    )
    tightened = replace(
        original, metadata=(("validator", _text((value >= 0).to_json())),)
    )
    proposal = _proposal(
        root,
        concept,
        update={"duration_seconds": tightened},
        convert=True,
        validator_policy=policy,
    )
    case = None

    def convert(invocation, old, new):
        if case == "escape":
            new.set("duration_seconds", _number(-2))
            pytest.fail("invalid assignment reached the target")
        try:
            new.set("duration_seconds", _number(-2))
        except NotAcceptable as error:
            assert error.reason == "validator_failed"
            assert new.get("duration_seconds") == _number(-5)
            if case == "cause":
                raise MigrationFailed(
                    invocation.migration,
                    invocation.handle,
                    invocation.record,
                    phase="execute",
                ) from error
        else:
            pytest.fail("invalid assignment was accepted")
        if case == "fresh":
            raise NotAcceptable(
                "validator_failed", "independent converter validation"
            ) from None
        if case == "different":
            raise NotAcceptable("invalid_migration_result") from None
        new.set("duration_seconds", _number(2))
        assert new.get("duration_seconds") == _number(2)

    root.set_migration_runner(_Runner(convert))
    prepared = root.prepare_schema_change(proposal)
    for case, reason, attributed in (
        ("escape", "validator_failed", True),
        ("cause", "validator_failed", True),
        ("fresh", "validator_failed", False),
        ("different", "invalid_migration_result", False),
        ("corrected", "passes_after_conversion", False),
    ):
        assessment, rows = _check(root, prepared)
        (row,) = rows
        assert assessment.complete and assessment.eligible == (case == "corrected")
        assert row == MigrationReportRow(
            database_uuid=storage.database_id(),
            handle=root.get_version().layers[0].handle_uuid,
            handle_label="root",
            version=root.get_version(),
            record=record,
            actual_concept=concept,
            definition=original.identity if attributed else None,
            property="duration_seconds" if attributed else "",
            key=QueryKey(None) if attributed else None,
            migration=prepared._migration,
            step=prepared._migration,
            outcome=(
                MigrationOutcome.PASSES_AFTER_CONVERSION
                if case == "corrected"
                else MigrationOutcome.CONVERSION_FAILED
            ),
            reason=reason,
            blocks_publication=case != "corrected",
        )
        assert root.get_instance(record).get_property("duration_seconds") == _number(-5)


@pytest.mark.parametrize("policy", tuple(ValidatorRetention))
def test_assignment_selector_covers_early_binding_refusals(policy):
    _, _, root, concept, record = _setup()
    root.start_transaction()
    item = root.get_instance(concept)
    parts = item.define_property("parts", PropertyType.STRING, False)
    root.get_instance(parts).set_property("shape", _text("map"))
    root.get_instance(record).set_keyed_property("parts", False, _text("Existing"))
    root.commit()
    definitions = {
        prop.name: prop.identity for prop in root.schema(concept)[concept].properties
    }

    def fresh(new):
        with pytest.raises(NotAcceptable, match="invalid_migration_result"):
            new.remove("parts", QueryKey(False))
        assert new.get("parts", QueryKey(False)) == _text("Existing")
        raise NotAcceptable(
            "invalid_migration_result", "independent converter validation"
        ) from None

    for action, name, key, definition in (
        (
            lambda new: new.set("duration_seconds", _number(9)),
            "duration_seconds",
            QueryKey(None),
            definitions["duration_seconds"],
        ),
        (
            lambda new: new.remove("parts", QueryKey(False)),
            "parts",
            QueryKey(False),
            parts,
        ),
        (
            lambda new: new.set("unknown_field", _number(9), QueryKey(0)),
            "unknown_field",
            QueryKey(0),
            None,
        ),
        (fresh, "", None, None),
    ):
        root.set_migration_runner(
            _Runner(lambda invocation, old, new, action=action: action(new))
        )
        proposal = _proposal(
            root,
            concept,
            convert=True,
            output_definitions=(definitions["title"],),
            validator_policy=policy,
        )
        assessed, rows = _check(root, root.prepare_schema_change(proposal))
        assert (
            assessed.complete and not assessed.eligible and assessed.blocking_count == 1
        )
        (row,) = rows
        assert row.record == record and row.actual_concept == concept
        assert (row.definition, row.property, row.key) == (definition, name, key)
        assert (row.outcome, row.reason, row.blocks_publication) == (
            MigrationOutcome.CONVERSION_FAILED,
            "invalid_migration_result",
            True,
        )
    assert root.get_instance(record).get_keyed_property("parts", False) == _text(
        "Existing"
    )


def test_returned_runtime_manifest_distinguishes_dependency_and_interpreter_changes():
    _, _, root, concept, _ = _setup()
    calls = []
    runner = _Runner(lambda invocation, old, new: calls.append(invocation))
    root.set_migration_runner(runner)
    proposal = _proposal(root, concept, convert=True)
    prepared = root.prepare_schema_change(proposal)
    unchanged, rows = _check(root, prepared)
    assert unchanged.complete and unchanged.eligible
    assert unchanged.runtime_digest == sha256(_MANIFEST.encode()).digest()
    assert (
        len(calls) == 1 and rows[0].outcome is MigrationOutcome.PASSES_AFTER_CONVERSION
    )

    def manifest(**overrides):
        return canonical_json({**loads(_MANIFEST), **overrides}).decode("utf-8")

    class ManifestString(str):
        pass

    for returned, reason in (
        (manifest(environment_digest="1" * 64), "migration_dependency_changed"),
        (manifest(modules=[["example", "2" * 64]]), "migration_dependency_changed"),
        (manifest(cache_tag="different"), "migration_runtime_mismatch"),
        (manifest(implementation=""), "migration_runtime_mismatch"),
        (_MANIFEST + "\n", "migration_runtime_mismatch"),
        ("{", "migration_runtime_mismatch"),
        (None, "migration_runtime_mismatch"),
        (ManifestString(_MANIFEST), "migration_runtime_mismatch"),
    ):
        runner.manifest = returned
        report, rows = _check(root, prepared)
        assert not report.complete and not report.eligible
        assert report.runtime_digest is None and len(calls) == 1
        assert [(row.outcome, row.reason, row.blocks_publication) for row in rows] == [
            (MigrationOutcome.UNREADABLE, reason, True),
        ]

    malformed = replace(
        proposal,
        script=replace(proposal.script, runtime_manifest=manifest(cache_tag="")),
    )
    with pytest.raises(NotAcceptable, match="invalid_migration"):
        root.prepare_schema_change(malformed)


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
    parent_birth = cow_fixed.get_version().layers[-1]
    assert parent_birth.handle_uuid not in pinned
    assert pinned[cow.get_id()].ancestor(parent_birth.handle_uuid) == root.at(
        parent_birth.change_number
    ).get_version()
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


def test_callback_reentry_cancellation_and_multi_parent_assessment_are_read_only():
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
    joined = root.create_handle(HandleEnum.OVERLAY, parents=(child,))
    attempts = dict(storage._session.owner.attempts)
    prepared = root.prepare_schema_change(_proposal(root, concept))
    assessment, rows = _check(root, prepared)
    assert assessment.complete and assessment.eligible
    assert joined.get_id() in {row.handle for row in rows}
    assert storage._session.owner.attempts == attempts
