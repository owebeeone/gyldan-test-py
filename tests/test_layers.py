from unittest.mock import patch

import pytest
from gyldan_core import HandleEnum, NotAllowed, WriterBusy
from gyldan_core.conformance.cases import _world
from gyldan_core.conformance.layer_cases import LayerCases
from gyldan_testing import MemoryStorage


class TestMemoryLayers(LayerCases):
    pass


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
