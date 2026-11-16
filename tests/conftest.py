import pytest
from gyldan_testing import MemoryStorage


@pytest.fixture
def storage_factory():
    return MemoryStorage
