"""Operator semantics of gyldan_core.graph on the in-memory reference provider.

The lens conformance cases exercise whole lenses; these pin down each
operator on a small chain so a semantic change is caught at its source.
"""

import pytest
from gyldan_core import Condition, NotAcceptable
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core import Test as Predicate
from gyldan_core.graph import (
    Compare,
    Detail,
    Direction,
    Except,
    Exists,
    Follow,
    Ids,
    Intersect,
    Param,
    Rule,
    Scan,
    Selection,
    Step,
    Union,
    Where,
    delta,
    evaluate,
    evaluate_set,
)
from gyldan_testing import MemoryStorage


@pytest.fixture
def chain():
    """Nodes a -> b -> c -> d through `next`, plus a Tag on b and c."""
    handle = MemoryStorage().get_handle("root")
    handle.start_transaction()
    root = handle.get_concept("concept")
    node = root.get_concept_builder("Node").build()
    tag = root.get_concept_builder("Tag").build()
    node_concept = handle.get_instance(node)
    node_concept.define_property("label", T.STRING, False)
    next_definition = node_concept.define_property("next", T.CONCEPT_INSTANCE, False)
    handle.get_instance(next_definition).set_property("target_concept", V(node, T.CONCEPT_INSTANCE))
    tag_concept = handle.get_instance(tag)
    on = tag_concept.define_property("on", T.CONCEPT_INSTANCE, False)
    handle.get_instance(on).set_property("target_concept", V(node, T.CONCEPT_INSTANCE))
    ids = {name: node_concept.create_instance() for name in "abcd"}
    for name, identity in ids.items():
        handle.get_instance(identity).set_property("label", V(name, T.STRING))
    for first, second in ("ab", "bc", "cd"):
        handle.get_instance(ids[first]).set_property("next", V(ids[second], T.CONCEPT_INSTANCE))
    for name in "bc":
        tagged = tag_concept.create_instance()
        handle.get_instance(tagged).set_property("on", V(ids[name], T.CONCEPT_INSTANCE))
    handle.commit()
    names = {identity: name for name, identity in ids.items()}
    return handle, ids, names


NEXT = Step("next")
PREVIOUS = Step("next", Direction.IN, "Node")


def labels(names, identities):
    return {names[identity] for identity in identities}


def test_follow_repeats_between_bounds(chain):
    handle, ids, names = chain
    a = Ids((ids["a"],))
    assert labels(names, evaluate_set(handle, Follow(a, (NEXT,)))) == {"b"}
    assert labels(names, evaluate_set(handle, Follow(a, (NEXT,), max_repeat=2))) == {"b", "c"}
    assert labels(names, evaluate_set(handle, Follow(a, (NEXT,), min_repeat=2, max_repeat=3))) == {"c", "d"}
    closure = Follow(a, (NEXT,), max_repeat=None, include_source=True)
    assert labels(names, evaluate_set(handle, closure)) == {"a", "b", "c", "d"}


def test_inward_steps_and_fanout(chain):
    handle, ids, names = chain
    d = Ids((ids["d"],))
    assert labels(names, evaluate_set(handle, Follow(d, (PREVIOUS,), max_repeat=None))) == {"a", "b", "c"}
    upstream = evaluate_set(handle, Follow(d, (PREVIOUS,), max_repeat=None, fanout=2))
    assert upstream == set(sorted({ids["a"], ids["b"], ids["c"]})[:2])


def test_set_algebra_and_parameters(chain):
    handle, ids, names = chain
    every = Scan("Node")
    start = Ids((Param("start"),))
    after = Follow(start, (NEXT,), max_repeat=None)
    params = {"start": ids["b"]}
    assert labels(names, evaluate_set(handle, Except(every, after), params)) == {"a", "b"}
    assert labels(names, evaluate_set(handle, Intersect((every, after)), params)) == {"c", "d"}
    assert labels(names, evaluate_set(handle, Union((start, after)), params)) == {"b", "c", "d"}


def test_predicates(chain):
    handle, ids, names = chain
    every = Scan("Node")
    tagged = Exists((Step("on", Direction.IN, "Tag"),))
    assert labels(names, evaluate_set(handle, Where(every, tagged))) == {"b", "c"}
    untagged = Exists((Step("on", Direction.IN, "Tag"),), negate=True)
    assert labels(names, evaluate_set(handle, Where(every, untagged))) == {"a", "d"}
    is_c = Condition.leaf("label", Predicate.equals(V("c", T.STRING)))
    assert labels(names, evaluate_set(handle, Where(every, is_c))) == {"c"}
    two_ahead = Compare((NEXT, NEXT), (NEXT, NEXT), equal=True)
    assert labels(names, evaluate_set(handle, Where(every, two_ahead))) == {"a", "b", "c", "d"}
    skips_to_d = Compare((NEXT, NEXT), (Step("next"), Step("next")), equal=False)
    assert evaluate_set(handle, Where(every, skips_to_d)) == set()


def test_step_filters_reached_records(chain):
    handle, ids, names = chain
    is_c = Condition.leaf("label", Predicate.equals(V("c", T.STRING)))
    query = Follow(Scan("Node"), (Step("next", where=is_c),))
    assert labels(names, evaluate_set(handle, query)) == {"c"}


def test_detail_merges_to_highest_and_projects(chain):
    handle, ids, names = chain
    selection = Selection(
        (
            Rule("all", Scan("Node"), Detail.REF),
            Rule("b", Ids((ids["b"],)), Detail.SUMMARY),
            Rule("c", Ids((ids["c"],)), Detail.FULL),
        ),
        {"Node": ("label",)},
    )
    records = evaluate(handle, selection).records
    assert {names[i]: entry[1] for i, entry in records.items()} == {
        "a": Detail.REF, "b": Detail.SUMMARY, "c": Detail.FULL, "d": Detail.REF,
    }
    assert dict(records[ids["a"]][2]) == {}
    assert dict(records[ids["b"]][2]) == {"label": V("b", T.STRING)}
    assert set(records[ids["c"]][2]) == {"label", "next"}


def test_delta_reports_added_removed_and_updated(chain):
    handle, ids, names = chain
    selection = Selection(
        (Rule("after_a", Follow(Ids((ids["a"],)), (NEXT,), max_repeat=None), Detail.SUMMARY),),
        {"Node": ("label",)},
    )
    start = handle.get_version()
    handle.start_transaction()
    handle.get_instance(ids["b"]).set_property("next", V(ids["d"], T.CONCEPT_INSTANCE))
    handle.get_instance(ids["d"]).set_property("label", V("D", T.STRING))
    handle.commit()
    found = delta(handle, selection, start, handle.get_version())
    assert set(found.added) == set()
    assert labels(names, found.removed) == {"c"}
    # d's label changed; b's summary leaves `next` out, but b's latest change moved.
    assert labels(names, found.updated) == {"b", "d"}
    record = found.updated[ids["b"]]
    assert dict(record.values) == {"label": V("b", T.STRING)}
    assert record.changes == (handle.last_change_number(ids["b"]),)


def test_inward_step_requires_a_concept():
    with pytest.raises(NotAcceptable):
        Step("next", Direction.IN)
