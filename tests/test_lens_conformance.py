import pytest

from gyldan_core.conformance.lens_cases import LensCases
from gyldan_core.conformance.lens_scale import measure_lens_scale, scaled_lens_data


class TestMemoryLens(LensCases):
    pass


def test_scaled_data_repeats_each_copy_with_its_own_references():
    one = scaled_lens_data(1)
    three = scaled_lens_data(3)
    assert len(three["records"]) == 3 * len(one["records"])
    by_id = {record["id"]: record for record in three["records"]}
    assert by_id["paginate~2"]["values"]["parent"] == {"ref": "release1~2"}
    assert by_id["paginate"]["values"]["parent"] == {"ref": "release1"}


@pytest.mark.parametrize("copies", [1, 3])
def test_scaled_measurement_checks_lenses_and_advances(storage_factory, copies):
    metrics = measure_lens_scale(storage_factory().get_handle("root"), copies)
    lenses = metrics["lenses"]
    # The director's selection grows with the copies; anchored lenses do not.
    assert lenses["director"]["selected"] == 9 * copies
    assert lenses["manager"]["selected"] == 20
    assert lenses["reviewer"]["selected"] == 10
    commits = {entry["commit"]: entry["lenses"] for entry in metrics["commits"]}
    assert commits["focus_move"]["manager"]["added"] == 1
    assert commits["new_project"]["director"]["added"] == 1
    if copies > 1:
        assert not commits["far_issue_retitle"]["manager"]["affected"]
        assert commits["far_blocking_retitle"]["director"]["updated"] == 1
