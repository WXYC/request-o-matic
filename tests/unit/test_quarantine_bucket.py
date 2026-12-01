"""Unit tests for the per-account-or-fingerprint quarantine rate limit (WXYC/request-o-matic#292).

The clock is injected, so nothing here sleeps.
"""

from __future__ import annotations

from collections import deque
from typing import Any

import pytest

from services.quarantine_bucket import (
    QUARANTINE_POSTS_PER_HOUR,
    QUARANTINE_SLACK_COOLDOWN_SECONDS,
    QUARANTINE_SWEEP_EVERY,
    QUARANTINE_WINDOW_SECONDS,
    QuarantineBucket,
    QuarantineEdit,
    QuarantineSlot,
)
from services.slack import UNBAN_ACTION_ID, UNBAN_FOOTER_BLOCK_ID, maybe_append_unban_menu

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


def _withheld(bucket: QuarantineBucket, fp: str) -> int:
    """Messages withheld for ``fp`` inside the current window, read from the internal store."""
    return len(bucket._prune(fp).suppressed_at)


def _stale(bucket: QuarantineBucket, fp: str, slot: QuarantineSlot) -> list[tuple[Any, Any]]:
    """``(ts, blocks)`` of each older post :meth:`take_stale_counter` hands back to restore."""
    return [(p.ts, p.blocks) for p in bucket.take_stale_counter(fp, slot)]


def _decision(bucket: QuarantineBucket, fp: str) -> str:
    return "suppress" if bucket.admit(fp) is None else "post"


def _fill(bucket: QuarantineBucket, fp: str, suppressions: int) -> None:
    """Three recorded posts (ts0..ts2), then ``suppressions`` withheld messages."""
    for i in range(3):
        _post(bucket, fp, f"ts{i}")
    for _ in range(suppressions):
        assert bucket.admit(fp) is None


def test_limits_are_three_per_hour():
    assert QUARANTINE_POSTS_PER_HOUR == 3
    assert QUARANTINE_WINDOW_SECONDS == 3600


def test_first_three_post_then_fourth_is_suppressed(bucket):
    assert [_post(bucket, FP_A, f"ts{i}") for i in range(3)] == ["post"] * 3
    assert _withheld(bucket, FP_A) == 0
    assert _post(bucket, FP_A, "ts3") == "suppress"
    assert _withheld(bucket, FP_A) == 1


def test_suppressed_counter_accumulates(bucket):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    for _ in range(4):
        assert _decision(bucket, FP_A) == "suppress"
    assert _withheld(bucket, FP_A) == 4


def test_window_rolls_forward(bucket, clock):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
    assert _decision(bucket, FP_A) == "suppress"
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert _decision(bucket, FP_A) == "post"
    assert _withheld(bucket, FP_A) == 0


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
    assert _withheld(bucket, FP_B) == 0


def test_claim_edit_has_nothing_to_render_until_something_is_suppressed(bucket):
    assert bucket.claim_edit(FP_A) is None
    _fill(bucket, FP_A, 0)
    assert bucket.claim_edit(FP_A) is None


def test_claim_edit_targets_most_recent_recorded_post(bucket):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) == QuarantineEdit(ts="ts2", blocks=BLOCKS, count=1)


def test_claim_edit_waits_for_an_in_flight_newest_post(bucket, clock):
    """A burst keeps one counter line: never edit an older post while the newest is in flight."""
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)  # third slot reserved; the Slack call is still in flight
    assert slot is not None
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) is None
    clock.t += 1
    bucket.record(slot, ts="ts2", blocks=BLOCKS)
    # No throttle was started above; the suppression came after ts2 was reserved.
    assert bucket.claim_edit(FP_A) == QuarantineEdit(ts="ts2", blocks=BLOCKS, count=1)


def test_claim_edit_is_throttled_per_key(bucket, clock):
    _fill(bucket, FP_A, 1)
    _fill(bucket, FP_B, 1)
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 1)
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) is None
    assert bucket.claim_edit(FP_B) == QuarantineEdit("ts2", BLOCKS, 1)
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 2)


def test_claim_edit_without_a_target_does_not_start_the_throttle(bucket):
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)  # the newest slot: reserved but not yet recorded
    assert slot is not None
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) is None
    assert bucket._state[FP_A].edit_after == float("-inf")


def test_an_older_post_recorded_late_leaves_the_newest_counter_alone(bucket):
    """Slots A then B; B's post returns first and takes the counter, then A's returns."""
    _post(bucket, FP_A, "ts0")
    older = bucket.admit(FP_A)
    newer = bucket.admit(FP_A)
    assert older is not None and newer is not None
    bucket.record(newer, ts="newer", blocks=BLOCKS)
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) == QuarantineEdit("newer", BLOCKS, 1)

    bucket.record(older, ts="older", blocks=BLOCKS)

    assert _stale(bucket, FP_A, older) == []
    assert newer.rendered == 1


def test_an_unclaimed_failed_edit_is_owed_again(bucket, clock):
    _fill(bucket, FP_A, 1)
    edit = bucket.claim_edit(FP_A)
    assert edit is not None
    bucket.unclaim(FP_A, edit)  # chat.update failed
    assert bucket.edit_wait(FP_A) == QUARANTINE_SLACK_COOLDOWN_SECONDS
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.claim_edit(FP_A) == edit


def test_unclaiming_a_superseded_edit_keeps_the_newer_count(bucket, clock):
    _fill(bucket, FP_A, 1)
    first = bucket.claim_edit(FP_A)
    assert first is not None
    assert bucket.admit(FP_A) is None
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 2)

    bucket.unclaim(FP_A, first)

    assert bucket.edit_wait(FP_A) is None


def test_a_carrier_whose_restore_failed_is_handed_back_again(bucket, clock):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    first = bucket.admit(FP_A)
    assert first is not None
    bucket.record(first, ts="ts3", blocks=BLOCKS)
    (carrier,) = bucket.take_stale_counter(FP_A, first)
    bucket.keep_carrier(FP_A, carrier)  # the restore edit failed

    second = bucket.admit(FP_A)
    assert second is not None
    bucket.record(second, ts="ts4", blocks=BLOCKS)

    assert _stale(bucket, FP_A, second) == [("ts2", BLOCKS)]


def test_no_counter_is_owed_to_a_post_that_has_aged_out(bucket, clock):
    """A trailing edit can run after the window rolls past the newest post with no admit."""
    _fill(bucket, FP_A, 1)
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert bucket.edit_wait(FP_A) is None
    assert bucket.claim_edit(FP_A) is None


def test_a_claim_that_moves_the_counter_hands_back_the_old_carrier(bucket, clock):
    """A carries the counter; B is recorded while a newer C is in flight, then C fails."""
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    b, c = bucket.admit(FP_A), bucket.admit(FP_A)
    assert b is not None and c is not None
    bucket.record(b, ts="tsB", blocks=BLOCKS)
    assert _stale(bucket, FP_A, b) == []  # C is newer and still in flight
    bucket.release(FP_A, c)
    assert bucket.admit(FP_A) is None  # inside the cooldown

    edit = bucket.claim_edit(FP_A)

    assert edit is not None and (edit.ts, edit.count) == ("tsB", 1)
    assert [(p.ts, p.blocks) for p in edit.restore] == [("ts2", BLOCKS)]
    assert bucket._state[FP_A].carriers == [b]


def test_a_count_is_only_rendered_when_higher_than_the_last_one_for_that_ts(bucket, clock):
    """Edits can never lower a rendered count, even when claims arrive back to back."""
    _fill(bucket, FP_A, 2)
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 2)
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.claim_edit(FP_A) is None  # nothing new to say
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 3)


def test_counter_counts_suppressions_since_the_post_it_is_attached_to(bucket, clock):
    """3 posts, 2 suppressions, the window rolls and a 4th post is admitted, then 1 suppression."""
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
        clock.t += 10
    for _ in range(2):
        assert bucket.admit(FP_A) is None
    clock.t += QUARANTINE_WINDOW_SECONDS - 25  # the first post has aged out; the rest have not
    assert _post(bucket, FP_A, "ts3") == "post"
    assert bucket.admit(FP_A) is None

    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts3", BLOCKS, 1)


def test_trailing_edit_is_owed_after_a_throttled_suppression(bucket, clock):
    _fill(bucket, FP_A, 1)
    assert bucket.edit_wait(FP_A) == 0
    assert bucket.claim_edit(FP_A) is not None
    assert bucket.edit_wait(FP_A) is None  # everything is rendered
    clock.t += 5
    assert bucket.admit(FP_A) is None
    assert bucket.edit_wait(FP_A) == QUARANTINE_SLACK_COOLDOWN_SECONDS - 5
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert bucket.edit_wait(FP_A) == 0


def test_only_one_trailing_edit_is_pending_per_key(bucket):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None
    assert bucket.admit(FP_A) is None
    assert bucket.begin_trailing(FP_A) is True
    assert bucket.admit(FP_A) is None
    assert bucket.begin_trailing(FP_A) is False  # the pending one will render the newer count
    bucket.end_trailing(FP_A)
    assert bucket.begin_trailing(FP_A) is True


def test_no_trailing_edit_when_nothing_is_owed(bucket):
    _fill(bucket, FP_A, 0)
    assert bucket.begin_trailing(FP_A) is False
    assert bucket.edit_wait("never-seen") is None
    assert bucket.begin_trailing("never-seen") is False


def test_a_new_target_hands_back_the_old_counter_line_to_restore_once(bucket, clock):
    """Only one post per key carries a counter: the previous one's stored blocks come back."""
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
        clock.t += 100
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 1)
    clock.t += QUARANTINE_WINDOW_SECONDS - 300  # ts0 has aged out; ts1 and ts2 have not
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.record(slot, ts="ts3", blocks=BLOCKS)

    assert _stale(bucket, FP_A, slot) == [("ts2", BLOCKS)]
    assert _stale(bucket, FP_A, slot) == []


@pytest.mark.parametrize("sweep", [False, True], ids=["expired", "expired-and-swept"])
def test_a_counter_carrier_that_aged_out_is_still_restored(bucket, clock, sweep):
    """The window rolls past the post showing the counter before a new post takes over."""
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts2", BLOCKS, 1)
    clock.t += QUARANTINE_WINDOW_SECONDS + 1  # every post and suppression has aged out
    if sweep:
        bucket.sweep()
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.record(slot, ts="ts3", blocks=BLOCKS)

    assert _stale(bucket, FP_A, slot) == [("ts2", BLOCKS)]
    assert _stale(bucket, FP_A, slot) == []


def test_a_restored_carrier_no_longer_holds_its_key_in_memory(bucket, clock):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.record(slot, ts="ts3", blocks=BLOCKS)
    assert _stale(bucket, FP_A, slot) != []
    clock.t += QUARANTINE_WINDOW_SECONDS + 1

    bucket.sweep()

    assert FP_A not in bucket._state


def test_no_restore_when_the_previous_post_never_carried_a_counter(bucket, clock):
    for i in range(3):
        _post(bucket, FP_A, f"ts{i}")
        clock.t += 100
    clock.t += QUARANTINE_WINDOW_SECONDS - 300
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.record(slot, ts="ts3", blocks=BLOCKS)
    assert _stale(bucket, FP_A, slot) == []


def test_failure_cooldown_suppression_then_new_post_leaves_one_counter_line(bucket, clock):
    """post 1 ok, post 2 times out, message 3 suppressed, post 4 made, overflow suppressed."""
    _post(bucket, FP_A, "ts1")
    clock.t += 1
    uncertain = bucket.admit(FP_A)
    assert uncertain is not None
    bucket.cool_down(FP_A, uncertain)
    clock.t += 10
    assert bucket.admit(FP_A) is None
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts1", BLOCKS, 1)

    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.record(slot, ts="ts4", blocks=BLOCKS)
    assert _stale(bucket, FP_A, slot) == [("ts1", BLOCKS)]

    assert bucket.admit(FP_A) is None  # three slots spent: the cap
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts4", BLOCKS, 1)  # not 2: scoped to ts4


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
    assert _withheld(bucket, FP_A) == 1
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert _decision(bucket, FP_A) == "post"


def test_release_keeps_recorded_posts(bucket):
    _post(bucket, FP_A, "ts0")
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.release(FP_A, slot)
    assert bucket.admit(FP_A) is None  # inside the cooldown
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts0", BLOCKS, 1)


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
    assert _withheld(bucket, FP_A) == 2


def test_uncertain_newest_post_does_not_block_counter_edits(bucket, clock):
    """A slot left without a ts by an uncertain delivery stays spent but is never edited."""
    for i in range(2):
        _post(bucket, FP_A, f"ts{i}")
    slot = bucket.admit(FP_A)
    assert slot is not None
    bucket.cool_down(FP_A, slot)  # timeout: Slack may or may not have posted it
    assert _decision(bucket, FP_A) == "suppress"
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts1", BLOCKS, 1)
    clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
    assert _decision(bucket, FP_A) == "suppress"  # still three slots spent
    assert bucket.claim_edit(FP_A) == QuarantineEdit("ts1", BLOCKS, 2)


def test_interleaved_slots_are_settled_by_handle(bucket, clock):
    """An older success and a newer failure each settle their own slot, not the newest one."""
    older = bucket.admit(FP_A)
    clock.t += 5
    newer = bucket.admit(FP_A)
    assert older is not None and newer is not None

    bucket.record(older, ts="ts-old", blocks=BLOCKS)
    bucket.release(FP_A, newer)

    assert older.ts == "ts-old" and older.at == 1000.0
    assert newer not in bucket._state[FP_A].posts
    assert bucket._state[FP_A].posts == [older]


def test_idle_fingerprint_state_is_dropped(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += QUARANTINE_WINDOW_SECONDS + 1
    assert _withheld(bucket, FP_A) == 0
    assert FP_A not in bucket._state


def test_sweep_drops_expired_one_shot_keys_without_re_accessing_them(bucket, clock):
    """A key that sends once and never returns must not stay in memory for the process life."""
    for i in range(50):
        _post(bucket, f"one-shot-{i}", f"ts{i}")
    assert len(bucket._state) == 50
    clock.t += QUARANTINE_WINDOW_SECONDS + 1

    bucket.sweep()

    assert bucket._state == {}


def test_sweep_keeps_keys_with_live_entries(bucket, clock):
    _post(bucket, FP_A, "ts0")
    clock.t += QUARANTINE_WINDOW_SECONDS - 1
    _post(bucket, FP_B, "tsB")
    clock.t += 2  # FP_A has expired, FP_B has not
    bucket.sweep()
    assert list(bucket._state) == [FP_B]


def test_admit_sweeps_every_so_many_calls(bucket, clock):
    for i in range(QUARANTINE_SWEEP_EVERY - 1):
        _post(bucket, f"one-shot-{i}", f"ts{i}")
    clock.t += QUARANTINE_WINDOW_SECONDS + 1

    assert bucket.admit(FP_A) is not None  # the QUARANTINE_SWEEP_EVERY-th admit

    assert list(bucket._state) == [FP_A]


def test_suppressed_history_is_a_deque_pruned_from_the_left(bucket, clock):
    """10,000 suppressions, then all but the last 100 age out."""
    _fill(bucket, FP_A, 0)
    for i in range(10_000):
        clock.t = 1000.0 if i < 9_900 else 2000.0
        assert bucket.admit(FP_A) is None
    clock.t = 1000.0 + QUARANTINE_WINDOW_SECONDS + 0.5  # cutoff 1000.5: only t=2000 survives

    assert _withheld(bucket, FP_A) == 100
    history = bucket._state[FP_A].suppressed_at
    assert isinstance(history, deque)
    assert len(history) == 100


def test_a_suppressed_request_prunes_once(bucket, monkeypatch):
    """Each request is amortized O(1): ``admit`` prunes, and the follow-ups do not."""
    _fill(bucket, FP_A, 0)
    calls = 0
    original = bucket._expire

    def counting(state, now):
        nonlocal calls
        calls += 1
        original(state, now)

    monkeypatch.setattr(bucket, "_expire", counting)

    assert bucket.admit(FP_A) is None
    bucket.claim_edit(FP_A)
    bucket.begin_trailing(FP_A)
    bucket.edit_wait(FP_A)

    assert calls == 1


FOOTER = {"type": "context", "elements": [{"type": "mrkdwn", "text": "unbanned"}]}


def test_a_footer_is_part_of_the_blocks_the_next_counter_edit_rewrites(bucket):
    _fill(bucket, FP_A, 1)

    assert bucket.append_footer("ts2", FOOTER) is True

    edit = bucket.claim_edit(FP_A)
    assert edit is not None and edit.ts == "ts2"
    assert edit.blocks == [*BLOCKS, FOOTER]


def test_a_footer_is_part_of_the_blocks_a_carrier_restore_writes(bucket, clock):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None  # ts2 now carries the counter
    clock.t += QUARANTINE_WINDOW_SECONDS + 1  # ts2 ages out of the window but stays a carrier
    bucket.sweep()
    assert bucket._state[FP_A].posts == []
    assert bucket.append_footer("ts2", FOOTER) is True
    new = bucket.admit(FP_A)
    assert new is not None
    bucket.record(new, ts="tsNew", blocks=BLOCKS)

    assert _stale(bucket, FP_A, new) == [("ts2", [*BLOCKS, FOOTER])]


def test_a_footer_is_found_under_any_key(bucket):
    _post(bucket, FP_A, "tsA")
    _post(bucket, FP_B, "tsB")

    assert bucket.append_footer("tsB", FOOTER) is True

    assert bucket._state[FP_A].posts[0].blocks == BLOCKS
    assert bucket._state[FP_B].posts[0].blocks == [*BLOCKS, FOOTER]


def test_a_footer_for_an_untracked_post_changes_nothing(bucket):
    _post(bucket, FP_A, "tsA")

    assert bucket.append_footer("tsUnknown", FOOTER) is False

    assert bucket._state[FP_A].posts[0].blocks == BLOCKS


def test_a_footer_does_not_alias_the_original_blocks(bucket):
    _post(bucket, FP_A, "tsA")

    bucket.append_footer("tsA", FOOTER)

    assert BLOCKS == [{"type": "section", "text": {"type": "mrkdwn", "text": "*hi*"}}]


def test_a_post_that_is_both_live_and_a_carrier_gets_one_footer(bucket):
    _fill(bucket, FP_A, 1)
    assert bucket.claim_edit(FP_A) is not None  # ts2 is in posts and carriers

    bucket.append_footer("ts2", FOOTER)

    assert bucket._state[FP_A].posts[-1].blocks == [*BLOCKS, FOOTER]


def test_a_footer_takes_the_unban_menu_off_the_stored_blocks(bucket):
    """A lifted post must not offer Unban again, including after a later counter edit."""
    with_menu = maybe_append_unban_menu(BLOCKS, FP_A, "fingerprint")
    for i in range(3):
        slot = bucket.admit(FP_A)
        assert slot is not None
        bucket.record(slot, ts=f"ts{i}", blocks=with_menu)
    assert bucket.admit(FP_A) is None

    bucket.append_footer("ts2", FOOTER)

    edit = bucket.claim_edit(FP_A)
    assert edit is not None and edit.ts == "ts2"
    assert edit.blocks == [*BLOCKS, FOOTER]
    assert UNBAN_ACTION_ID not in repr(edit.blocks)


def test_two_clicks_on_one_post_leave_one_footer_the_latest(bucket):
    """Concurrent clicks build separate footer dicts; the shared block_id keeps one."""

    def footer(user: str) -> dict[str, Any]:
        return {
            "type": "context",
            "block_id": UNBAN_FOOTER_BLOCK_ID,
            "elements": [{"type": "mrkdwn", "text": f"unbanned by {user}"}],
        }

    _post(bucket, FP_A, "tsA")

    bucket.append_footer("tsA", footer("U1"))
    bucket.append_footer("tsA", footer("U2"))

    assert bucket._state[FP_A].posts[0].blocks == [*BLOCKS, footer("U2")]
