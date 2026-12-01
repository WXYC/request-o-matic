"""Unit tests for the per-fingerprint quarantine rate limit (WXYC/request-o-matic#292).

The clock is injected, so nothing here sleeps.
"""

from __future__ import annotations

import pytest

from services.quarantine_bucket import (
    QUARANTINE_POSTS_PER_HOUR,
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
    decision = bucket.admit(fp)
    if decision == "post":
        bucket.record(fp, ts=ts, blocks=BLOCKS)
    return decision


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
        assert bucket.admit(FP_A) == "suppress"
    assert bucket.suppressed(FP_A) == 4


def test_window_rolls_forward(bucket, clock):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert bucket.admit(FP_A) == "suppress"
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert bucket.admit(FP_A) == "post"
    assert bucket.suppressed(FP_A) == 0


def test_window_is_rolling_not_fixed(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += 1800
    _post(bucket, FP_A, "ts1")
    _post(bucket, FP_A, "ts2")
    assert bucket.admit(FP_A) == "suppress"
    clock.t += 1801  # only the first post has aged out
    assert bucket.admit(FP_A) == "post"
    assert bucket.admit(FP_A) == "suppress"


def test_fingerprints_are_independent(bucket):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert bucket.admit(FP_A) == "suppress"
    assert bucket.admit(FP_B) == "post"
    assert bucket.suppressed(FP_B) == 0


def test_edit_target_is_most_recent_recorded_post(bucket):
    assert bucket.edit_target(FP_A) is None
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert bucket.edit_target(FP_A) == ("ts2", BLOCKS)


def test_edit_target_skips_a_post_that_never_got_a_ts(bucket):
    _post(bucket, FP_A, "ts0")
    bucket.admit(FP_A)  # slot reserved, the Slack call then failed: never recorded
    assert bucket.edit_target(FP_A) == ("ts0", BLOCKS)


def test_idle_fingerprint_state_is_dropped(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert bucket.edit_target(FP_A) is None
    assert FP_A not in bucket._state
