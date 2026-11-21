"""Timer-based change handles and lens watches on the in-memory provider."""

import asyncio
import threading

import pytest
from gyldan_core import NotAcceptable, NotThere
from gyldan_core import PropertyType as T
from gyldan_core import PropertyValue as V
from gyldan_core.changes import ChangeHandle, ChangeMonitor
from gyldan_core.conformance import lens_cases as lens
from gyldan_core.conformance.lens_fixture import build_lens_fixture
from gyldan_core.graph import watch_selection
from gyldan_testing import MemoryStorage

INTERVAL = 0.01


@pytest.fixture
def store():
    handle = MemoryStorage().get_handle("root")
    monitor = ChangeMonitor(handle.get_version, INTERVAL)
    return handle, monitor


def commit(handle, value):
    handle.start_transaction()
    handle.set_store_property("probe", V(value, T.STRING))
    handle.commit()


def open_changes(handle, monitor, **options):
    return ChangeHandle(monitor, "db", handle.get_id(), **options)


def test_baseline_then_one_change(store):
    handle, monitor = store
    with open_changes(handle, monitor) as changes:
        assert changes.poll() is None
        commit(handle, "a")
        change = changes.read_sync(timeout=2)
        assert change.version == handle.get_version()
        assert not change.initial
        assert changes.poll() is None


def test_include_initial_reports_the_current_view(store):
    handle, monitor = store
    with open_changes(handle, monitor, include_initial=True) as changes:
        change = changes.read_sync(timeout=2)
        assert change.initial and change.version == handle.get_version()


def test_commits_coalesce_and_handles_are_independent(store):
    handle, monitor = store
    with open_changes(handle, monitor) as first, open_changes(handle, monitor) as second:
        commit(handle, "a")
        commit(handle, "b")
        latest = handle.get_version()
        assert first.read_sync(timeout=2).version == latest
        assert first.poll() is None
        assert second.read_sync(timeout=2).version == latest


def test_timeout_returns_none(store):
    handle, monitor = store
    with open_changes(handle, monitor) as changes:
        assert changes.read_sync(timeout=0.05) is None


def test_one_pending_read_at_a_time(store):
    handle, monitor = store
    changes = open_changes(handle, monitor)
    started = threading.Event()

    def wait():
        started.set()
        with pytest.raises(NotThere):
            changes.read_sync()

    waiter = threading.Thread(target=wait)
    waiter.start()
    started.wait()
    for _ in range(100):
        try:
            changes.poll()
        except NotAcceptable:
            break
        threading.Event().wait(0.01)
    else:
        pytest.fail("a second read was not refused")
    changes.close()
    waiter.join(5)
    assert not waiter.is_alive()


def test_close_ends_iteration_and_stops_the_monitor(store):
    handle, monitor = store
    changes = open_changes(handle, monitor)
    seen = []

    def consume():
        seen.extend(changes)

    consumer = threading.Thread(target=consume)
    consumer.start()
    commit(handle, "a")
    for _ in range(200):
        if seen:
            break
        threading.Event().wait(0.01)
    changes.close()
    consumer.join(5)
    assert len(seen) == 1 and changes.closed
    assert monitor._thread is None
    with pytest.raises(NotThere):
        changes.poll()


def test_async_read_and_cancellation_keep_the_position(store):
    handle, monitor = store

    async def scenario():
        async with open_changes(handle, monitor) as changes:
            assert await changes.read(timeout=0.05) is None
            reader = asyncio.ensure_future(changes.read())
            await asyncio.sleep(0.02)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
            await asyncio.to_thread(commit, handle, "a")
            change = await changes.read(timeout=2)
            assert change.version == handle.get_version()
            waiter = asyncio.ensure_future(changes.read())
            await asyncio.sleep(0.02)
            await asyncio.to_thread(commit, handle, "b")
            assert (await asyncio.wait_for(waiter, 2)).version == handle.get_version()

    asyncio.run(scenario())


def test_lens_watch_delivers_only_relevant_changes():
    handle = MemoryStorage().get_handle("root")
    fixture = build_lens_fixture(handle)
    monitor = ChangeMonitor(handle.get_version, INTERVAL)
    stream_q = lens.descendants_q(lens.param("stream"))
    focus_q = lens.changed_components_q(stream_q)
    selection = lens.lens_rules(
        (lens.FULL, stream_q),
        (lens.SUMMARY, lens.issues_on_q(lens.Union((focus_q, lens.dependents_q(focus_q))))),
    )
    params = {"stream": fixture.id("release1")}

    def retitle(name, title):
        handle.start_transaction()
        handle.get_instance(fixture.id(name)).set_property("title", V(title, T.STRING))
        handle.commit()

    async def scenario():
        async with open_changes(handle, monitor) as changes:
            deliveries = watch_selection(changes, handle, selection, params)
            first = await asyncio.wait_for(deliveries.__anext__(), 10)
            assert len(first.added) == 11
            await asyncio.to_thread(retitle, "iss_b_core", "Unrelated")
            await asyncio.to_thread(retitle, "iss_ui_flicker", "Related")
            second = await asyncio.wait_for(deliveries.__anext__(), 10)
            assert {fixture.name_of(i) for i in second.updated} == {"iss_ui_flicker"}
            assert not second.added and not second.removed
            await deliveries.aclose()

    asyncio.run(scenario())


def test_lens_watch_resumes_from_a_stored_version():
    handle = MemoryStorage().get_handle("root")
    fixture = build_lens_fixture(handle)
    monitor = ChangeMonitor(handle.get_version, INTERVAL)
    selection = lens.lens_rules(
        (lens.SUMMARY, lens.issues_on_q(lens.Ids((fixture.id("store"),)))),
    )
    acknowledged = handle.get_version()
    handle.start_transaction()
    handle.get_instance(fixture.id("iss_store_3")).set_property("status", V("completed", T.STRING))
    handle.commit()

    async def scenario():
        async with open_changes(handle, monitor) as changes:
            deliveries = watch_selection(changes, handle, selection, since=acknowledged)
            resumed = await asyncio.wait_for(deliveries.__anext__(), 10)
            assert {fixture.name_of(i) for i in resumed.updated} == {"iss_store_3"}
            await deliveries.aclose()

    asyncio.run(scenario())
