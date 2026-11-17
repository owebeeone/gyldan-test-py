from unittest.mock import patch
from uuid import UUID

import pytest
from gyldan_core import (
    DatabaseInfo,
    DatabaseProblem,
    DatabaseRefused,
    HandleEnum,
    WriterBusy,
    select_database,
)
from gyldan_core.conformance.catalog_cases import CatalogCases
from gyldan_testing import MemoryCatalog


@pytest.fixture
def catalog_factory():
    return MemoryCatalog


class TestMemoryCatalog(CatalogCases):
    pass


def test_explicit_selection_still_reads_complete_inventory():
    catalog = MemoryCatalog()
    a, b = catalog.create("alpha"), catalog.create("beta")
    inventory = catalog.databases
    seen = []

    def scan():
        rows = inventory()
        seen.extend(row.database_id for row in rows)
        return rows

    with patch.object(catalog, "databases", scan):
        assert catalog.open(name="alpha").database_id() == a.database_id()
    assert set(seen) == {a.database_id(), b.database_id()}


def test_inventory_preserves_refusals_without_hiding_database():
    catalog = MemoryCatalog()
    store = catalog.create("alpha")
    catalog.refuse(store.database_id(), "rebuilding")
    assert catalog.databases()[0].problems[0].reason == "rebuilding"
    with pytest.raises(DatabaseRefused, match="rebuilding"):
        catalog.open(name="alpha")


def test_duplicate_root_journals_are_one_conflicted_database():
    identity = str(UUID(int=1))
    records = [
        DatabaseInfo("alpha", "alpha.jrnl", identity),
        DatabaseInfo("beta", "beta.jrnl", identity),
    ]
    for selector in ({}, {"name": "alpha"}, {"database_id": identity}):
        with pytest.raises(DatabaseRefused, match="duplicate_root_journal"):
            select_database(records, **selector)
    damaged = DatabaseInfo(None, None, str(UUID(int=2)), (DatabaseProblem("damaged"),))
    with pytest.raises(DatabaseRefused, match="damaged"):
        select_database([damaged], database_id=damaged.database_id)


def test_writer_fixture_reserves_one_unit_and_releases_after_error():
    catalog = MemoryCatalog()
    store = catalog.create("alpha")
    root = store.get_handle("main")
    child = root.create_handle(HandleEnum.OVERLAY)
    with (
        pytest.raises(RuntimeError, match="body"),
        catalog.hold_writer(store.database_id(), root.get_id()),
    ):
        with pytest.raises(WriterBusy):
            catalog.open(name="alpha").get_handle("main").start_transaction()
        child.start_transaction()
        child.rollback()
        raise RuntimeError("body")
    root.start_transaction()
    root.rollback()


def test_create_failure_installs_no_inventory_entry_and_uuid_namespace_is_separate():
    catalog = MemoryCatalog()
    with (
        patch("gyldan_testing.catalog.DatabaseInfo", side_effect=MemoryError),
        pytest.raises(MemoryError),
    ):
        catalog.create("alpha")
    assert catalog.databases() == []
    identity = str(UUID(int=100))
    a = catalog.create("alpha", database_id=identity)
    b = MemoryCatalog().create("alpha", database_id=identity)
    assert a.database_id() == b.database_id() == identity
    assert a.database_identity() is not b.database_identity()
    assert a.get_handle("root").get_version().layers[0].handle_uuid == identity
    with pytest.raises(DatabaseRefused, match="duplicate_database_id"):
        catalog.create("beta", database_id=identity)
    assert len(catalog.databases()) == 1
