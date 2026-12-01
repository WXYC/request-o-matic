"""Unit tests for the per-account-or-fingerprint quarantine rate limit (WXYC/request-o-matic#292).

The clock is injected, so nothing here sleeps.
"""

from __future__ import annotations

import pytest

from services.quarantine_bucket import (
    QUARANTINE_POSTS_PER_HOUR,
    QUARANTINE_SLACK_COOLDOWN_SECONDS,
    QUARANTINE_WINDOW_SECONDS,
    QuarantineBucket,
)

FP_A = "11111111-1111-4111-8111-111111111111"
FP_B = "22222222-2222-4222-8222-222222222222"
BLOCKS = [{"type": "section", "text": {"type": "mrkdwn", "text": "*hi*"}}]


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def bucket(clock: _Clock) -> QuarantineBucket:
    return QuarantineBucket(now=clock)


def _post(bucket: QuarantineBucket, fp: str, ts: str) -> str:
    """Admit and, when a slot is granted, record it; returns "post" or "suppress"."""
    slot = bucket.admit(fp)
    if slot is None:
        return "suppress"
    bucket.record(slot, ts=ts, blocks=BLOCKS)
    return "post"


def _decision(bucket: QuarantineBucket, fp: str) -> str:
    return "suppress" if bucket.admit(fp) is None else "post"


def test_limits_are_three_per_hour():
    assert QUARANTINE_POSTS_PER_HOUR == 3
    assert QUARANTINE_WINDOW_SECONDS == 3600


def test_first_three_post_then_fourth_is_suppressed(bucket):
    assert [_post(bucket, FP_A, f"ts{i}") for i in range(3)] == ["post"] * 3
    assert bucket.suppressed(FP_A) == 0
    assert _post(bucket, FP_A, "ts3") == "suppress"
    assert bucket.suppressed(FP_A) == 1


def test_suppressed_counter_accumulates(bucket):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    for _ in range(4):
        assert _decision(bucket, FP_A) == "suppress"
    assert bucket.suppressed(FP_A) == 4


def test_window_rolls_forward(bucket, clock):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert _decision(bucket, FP_A) == "suppress"
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert _decision(bucket, FP_A) == "post"
    assert bucket.suppressed(FP_A) == 0


def test_window_is_rolling_not_fixed(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += 1800
    _post(bucket, FP_A, "ts1")
    _post(bucket, FP_A, "ts2")
    assert _decision(bucket, FP_A) == "suppress"
    clock.t += 1801  # only the first post has aged out
    assert _decision(bucket, FP_A) == "post"
    assert _decision(bucket, FP_A) == "suppress"


def test_fingerprints_are_independent(bucket):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert _decision(bucket, FP_A) == "suppress"
    assert _decision(bucket, FP_B) == "post"
    assert bucket.suppressed(FP_B) == 0


def test_claim_edit_targets_most_recent_recorded_post(bucket):
    assert bucket.claim_edit(FP_A) is None
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert bucket.claim_edit(FP_A) == ("ts2", BLOCKS)


def test_claim_edit_waits_for_an_in_flight_newest_post(bucket, clock):
    """A burst keeps one counter line: never edit an older post while the newest is in flight."""
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)  # third slot reserved; the Slack call is still in flight
    assert slot is not None
    assert bucket.claim_edit(FP_A) is None
    clock.t += 1
    bucket.record(slot, ts="ts2", blocks=BLOCKS)
    assert bucket.claim_edit(FP_A) == ("ts2", BLOCKS)  # no throttle was started above


def test_claim_edit_is_throttled_per_key(bucket, clock):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    _post(bucket, FP_B, "tsB")
    assert bucket.claim_edit(FP_A) == ("ts2", BLOCKS)
    assert bucket.claim_edit(FP_A) is None
    assert bucket.claim_edit(FP_B) == ("tsB", BLOCKS)
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.claim_edit(FP_A) == ("ts2", BLOCKS)


def test_claim_edit_without_a_target_does_not_start_the_throttle(bucket):
    slot = bucket.admit(FP_A)  # reserved but not yet recorded
    assert slot is not None
    assert bucket.claim_edit(FP_A) is None
    bucket.record(slot, ts="ts0", blocks=BLOCKS)
    assert bucket.claim_edit(FP_A) == ("ts0", BLOCKS)


def test_release_gives_the_slot_back(bucket, clock):
    for _ in range(3):
        slot = bucket.admit(FP_A)
        assert slot is not None
        bucket.release(FP_A, slot)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert [_post(bucket, FP_A, f"ts{i}") for i in range(3)] == ["post"] * 3
    assert _decision(bucket, FP_A) == "suppress"


def test_release_starts_a_cooldown_before_the_next_post(bucket, clock):
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.release(FP_A, slot)
    assert _decision(bucket, FP_A) == "suppress"
    assert bucket.suppressed(FP_A) == 1
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert _decision(bucket, FP_A) == "post"


def test_release_keeps_recorded_posts(bucket):
    _post(bucket, FP_A, "ts0")
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.release(FP_A, slot)
    assert bucket.claim_edit(FP_A) == ("ts0", BLOCKS)


def test_cool_down_keeps_the_slot_but_holds_the_next_post(bucket, clock):
    """Uncertain delivery (a timeout): the slot stays spent and the next post waits."""
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.cool_down(FP_A, slot)
    assert _decision(bucket, FP_A) == "suppress"
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert _decision(bucket, FP_A) == "suppress"  # three slots spent: the cap, not the cooldown
    assert bucket.suppressed(FP_A) == 2


def test_uncertain_newest_post_does_not_block_counter_edits(bucket, clock):
    """A slot left without a ts by an uncertain delivery stays spent but is never edited."""
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.cool_down(FP_A, slot)  # timeout: Slack may or may not have posted it
    assert _decision(bucket, FP_A) == "suppress"
    assert bucket.claim_edit(FP_A) == ("ts1", BLOCKS)
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert _decision(bucket, FP_A) == "suppress"  # still three slots spent
    assert bucket.claim_edit(FP_A) == ("ts1", BLOCKS)


def test_interleaved_slots_are_settled_by_handle(bucket, clock):
    """An older success and a newer failure each settle their own slot, not the newest one."""
    older = bucket.admit(FP_A)
    clock.t += 5
    newer = bucket.admit(FP_A)
    assert older is not None and newer is not None

    bucket.record(older, ts="ts-old", blocks=BLOCKS)
    bucket.release(FP_A, newer)

    assert older.ts == "ts-old" and older.at == 1000.0
    assert bucket.claim_edit(FP_A) == ("ts-old", BLOCKS)
    assert newer not in bucket._state[FP_A].posts
    assert bucket._state[FP_A].posts == [older]


def test_idle_fingerprint_state_is_dropped(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert bucket.claim_edit(FP_A) is None
    assert FP_A not in bucket._state
