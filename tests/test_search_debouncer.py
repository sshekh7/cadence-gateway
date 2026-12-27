"""Tests for SearchDebounceCoordinator: 350ms asymmetric debouncing, suggestion bypass, and keystroke cancellation."""

from __future__ import annotations

import asyncio
import time
import pytest

from cadence_gateway.catalog.debouncer import SearchDebounceCoordinator


@pytest.mark.asyncio
async def test_short_query_skips_cloud() -> None:
    debouncer = SearchDebounceCoordinator(debounce_ms=350)
    for short in ("", "a", "in", "  b  "):
        decision = await debouncer.evaluate("client1", short)
        assert decision.should_skip_cloud is True
        assert decision.is_fast_path is True
        assert decision.reason == "short_query_len_under_3"


@pytest.mark.asyncio
async def test_suggestion_fast_path() -> None:
    debouncer = SearchDebounceCoordinator(debounce_ms=350)
    debouncer.record_suggestions(["Justin Timberlake", "Coldplay", "Radiohead"])

    # Matches suggestion: 0ms fast-path!
    t0 = time.monotonic()
    decision = await debouncer.evaluate("client1", "justin timberlake")
    elapsed = time.monotonic() - t0

    assert decision.should_skip_cloud is False
    assert decision.is_fast_path is True
    assert decision.reason == "matched_recent_suggestion"
    assert elapsed < 0.1  # Fast-path, didn't wait 350ms!


@pytest.mark.asyncio
async def test_resubmitted_query_fast_path() -> None:
    debouncer = SearchDebounceCoordinator(debounce_ms=50)
    # First submission: waits debounce window
    d1 = await debouncer.evaluate("client1", "incredi")
    assert d1.should_skip_cloud is False
    assert d1.reason == "debounce_window_elapsed"

    # User presses Enter / re-submits identical query: instant fast-path!
    t0 = time.monotonic()
    d2 = await debouncer.evaluate("client1", "incredi")
    elapsed = time.monotonic() - t0

    assert d2.should_skip_cloud is False
    assert d2.is_fast_path is True
    assert d2.reason == "resubmitted_query_enter_key"
    assert elapsed < 0.05


@pytest.mark.asyncio
async def test_rapid_keystrokes_superseded() -> None:
    debouncer = SearchDebounceCoordinator(debounce_ms=200)

    # Launch task 1: "inc"
    task1 = asyncio.create_task(debouncer.evaluate("client1", "inc"))
    await asyncio.sleep(0.05)  # 50ms in (< 200ms)

    # Launch task 2: "incr"
    task2 = asyncio.create_task(debouncer.evaluate("client1", "incr"))
    await asyncio.sleep(0.05)  # 50ms in (< 200ms)

    # Launch task 3: "incre"
    task3 = asyncio.create_task(debouncer.evaluate("client1", "incre"))
    await asyncio.sleep(0.05)  # 50ms in (< 200ms)

    # Launch task 4: "incredi" (user stops typing here!)
    task4 = asyncio.create_task(debouncer.evaluate("client1", "incredi"))

    res1 = await task1
    res2 = await task2
    res3 = await task3
    res4 = await task4

    # Intermediate keystrokes were superseded!
    assert res1.should_skip_cloud is True
    assert res1.reason == "superseded_by_newer_keystroke"

    assert res2.should_skip_cloud is True
    assert res2.reason == "superseded_by_newer_keystroke"

    assert res3.should_skip_cloud is True
    assert res3.reason == "superseded_by_newer_keystroke"

    # Final query "incredi" allowed cloud search to run!
    assert res4.should_skip_cloud is False
    assert res4.reason == "debounce_window_elapsed"


@pytest.mark.asyncio
async def test_multi_client_isolation() -> None:
    debouncer = SearchDebounceCoordinator(debounce_ms=150)

    # Client A types "inc"
    task_a = asyncio.create_task(debouncer.evaluate("clientA", "inc"))
    await asyncio.sleep(0.05)

    # Client B types "cold"
    task_b = asyncio.create_task(debouncer.evaluate("clientB", "cold"))

    # Both wait their full debounce window and complete independently without cancelling each other
    res_a = await task_a
    res_b = await task_b

    assert res_a.should_skip_cloud is False
    assert res_a.reason == "debounce_window_elapsed"

    assert res_b.should_skip_cloud is False
    assert res_b.reason == "debounce_window_elapsed"
