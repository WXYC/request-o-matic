"""Per-key rate limit for the moderators-channel quarantine (WXYC/request-o-matic#292).

Each key (the account for a user-level ban, the fingerprint otherwise) gets
``QUARANTINE_POSTS_PER_HOUR`` posts in a rolling window; the rest collapse into one counter line
the caller edits in place. State is in-process: a restart letting a few
more through is an accepted cost, and a rate bucket does not justify a shared cache.

The counter belongs to one post: its count is the messages withheld since that post was
reserved, and only the newest live post of a key ever carries it (#318).
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from services.slack import strip_unban_menu

QUARANTINE_POSTS_PER_HOUR = 3
QUARANTINE_WINDOW_SECONDS = 3600
#: Minimum gap between Slack calls a key may cause beyond its first posts: counter edits, and a
#: retry after a failed post. Caps one key at 120 such calls an hour, well inside
#: ``chat.update``'s Tier 3 limit. A suppression the throttle holds back is rendered by one
#: trailing edit when the gap ends (:meth:`QuarantineBucket.begin_trailing`).
QUARANTINE_SLACK_COOLDOWN_SECONDS = 30
#: Every this many :meth:`QuarantineBucket.admit` calls, keys with nothing left in the window are
#: dropped, so a key that never returns (a rotating fingerprint) does not stay in memory. A key
#: still holding a counter carrier is kept, so its counter line can be restored when a newer post
#: takes over: one small record (a ts and its blocks) per key that ever had a counter rendered.
QUARANTINE_SWEEP_EVERY = 256


@dataclass(eq=False)
class QuarantineSlot:
    """One reserved post. :meth:`QuarantineBucket.admit` hands it out; the caller settles it."""

    at: float
    #: The key's running suppression total when this post was reserved: its counter is the
    #: total now minus this.
    base: int = 0
    ts: str | None = None
    blocks: list[dict[str, Any]] | None = None
    #: Set by :meth:`QuarantineBucket.cool_down` when delivery was uncertain: the slot stays
    #: spent but will never get a ``ts``, so counter edits pass over it.
    abandoned: bool = False
    #: The last counter value claimed for this post's ``ts`` (0: none), so a lower count is
    #: never rendered over a higher one.
    rendered: int = 0


@dataclass(frozen=True)
class QuarantineEdit:
    """A counter edit to make: render ``count`` on the post ``ts``, built from its ``blocks``.

    ``restore`` holds the posts that carried the counter before this one and are restored to
    their stored blocks, so a counter that moves (to an older post, when a newer one fails)
    leaves one line. Each has a ``ts`` and ``blocks``.
    """

    ts: str
    blocks: list[dict[str, Any]]
    count: int
    restore: tuple[QuarantineSlot, ...] = ()


@dataclass
class _State:
    posts: list[QuarantineSlot] = field(default_factory=list)
    suppressed_at: deque[float] = field(default_factory=deque)
    suppressed_total: int = 0
    post_after: float = float("-inf")
    edit_after: float = float("-inf")
    trailing: bool = False
    #: The posts that may be showing a counter: normally one, two while a failed restore waits
    #: for the next post. Kept apart from ``posts`` so the window's expiry and the sweep cannot
    #: lose one before :meth:`QuarantineBucket.take_stale_counter` restores it; dropped once
    #: restored.
    carriers: list[QuarantineSlot] = field(default_factory=list)
    #: Serializes this key's ``chat.update`` calls so edits land in the order they were claimed.
    edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QuarantineBucket:
    """Rolling-window post counter keyed by user id (user-level ban) or fingerprint.

    ``now`` and ``sleep`` are injectable so tests never wait: the trailing counter edit sleeps
    through ``sleep``. :meth:`admit` prunes a key; the other methods act on what it just pruned,
    so a suppressed request prunes once.
    """

    def __init__(
        self,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._now = now
        self.sleep = sleep
        self._state: dict[str, _State] = {}
        self._admits = 0

    def _expire(self, state: _State, now: float) -> None:
        cutoff = now - QUARANTINE_WINDOW_SECONDS
        state.posts = [p for p in state.posts if p.at > cutoff]
        while state.suppressed_at and state.suppressed_at[0] <= cutoff:
            state.suppressed_at.popleft()

    def _prune(self, key: str) -> _State:
        """Drop entries older than the window, forgetting a key once it has none."""
        state = self._state.get(key) or _State()
        now = self._now()
        self._expire(state, now)
        if state.posts or state.suppressed_at or state.post_after > now or state.carriers:
            self._state[key] = state
        else:
            self._state.pop(key, None)
        return state

    def sweep(self) -> None:
        """Forget every key with nothing left in the window."""
        for key in list(self._state):
            self._prune(key)

    def admit(self, key: str) -> QuarantineSlot | None:
        """Reserve a post slot for this message, or return None to suppress it.

        The slot is taken here rather than in :meth:`record` so concurrent requests for one key
        cannot all pass the check before any of them has posted. The caller settles the returned
        handle with :meth:`record` or :meth:`release`, so two in-flight posts never swap slots.
        """
        self._admits += 1
        if self._admits % QUARANTINE_SWEEP_EVERY == 0:
            self.sweep()
        state = self._prune(key)
        self._state[key] = state
        now = self._now()
        if len(state.posts) < QUARANTINE_POSTS_PER_HOUR and now >= state.post_after:
            slot = QuarantineSlot(at=now, base=state.suppressed_total)
            state.posts.append(slot)
            return slot
        state.suppressed_at.append(now)
        state.suppressed_total += 1
        return None

    def _get(self, key: str) -> _State:
        return self._state.setdefault(key, _State())

    def cool_down(self, key: str, slot: QuarantineSlot | None = None) -> None:
        """Hold this key's next post for ``QUARANTINE_SLACK_COOLDOWN_SECONDS``.

        Called with ``slot`` when delivery is uncertain (a timeout, an undecodable response, a
        cancellation): the slot stays spent, since Slack may have posted it, but is marked
        abandoned so :meth:`claim_edit` moves on to the newest post that has a ``ts``. The
        cooldown stops a broken channel turning every banned message into a failing Slack call.
        """
        if slot is not None:
            slot.abandoned = True
        self._get(key).post_after = self._now() + QUARANTINE_SLACK_COOLDOWN_SECONDS

    def release(self, key: str, slot: QuarantineSlot) -> None:
        """Give back a slot Slack definitely did not post, then :meth:`cool_down`.

        For errors that prove nothing was posted: Slack's ``ok:false``, a failed connection, or
        an HTTP error status.
        """
        posts = self._get(key).posts
        if slot in posts:
            posts.remove(slot)
        self.cool_down(key)

    def record(self, slot: QuarantineSlot, *, ts: str, blocks: list[dict[str, Any]]) -> None:
        """Attach the posted message's ``ts`` and blocks to the slot :meth:`admit` reserved."""
        slot.ts, slot.blocks = ts, blocks

    def _owed(self, state: _State) -> tuple[QuarantineSlot, int] | None:
        """The newest live post and the count it should show, if that exceeds what it shows.

        Only the newest admitted post is ever the target, so the counter stays one line on one
        post. While that post has no ``ts`` yet (its Slack call is in flight) there is no target,
        rather than falling back to an older post that would keep a stale counter line once the
        newest is recorded. A post abandoned by :meth:`cool_down` will never get a ``ts``, so it
        is passed over, and so is one that has aged out since :meth:`admit` last pruned.
        """
        cutoff = self._now() - QUARANTINE_WINDOW_SECONDS
        live = [p for p in state.posts if not p.abandoned and p.at > cutoff]
        if not live or live[-1].ts is None or live[-1].blocks is None:
            return None
        count = state.suppressed_total - live[-1].base
        return (live[-1], count) if count > live[-1].rendered else None

    def claim_edit(self, key: str) -> QuarantineEdit | None:
        """The counter edit to make now, or None when nothing is owed or the throttle holds it.

        At most one edit per key per ``QUARANTINE_SLACK_COOLDOWN_SECONDS``; what the throttle
        holds back is picked up by the trailing edit. The count is the suppressions since the
        target post was reserved, and is only handed out when higher than the last one claimed
        for that ``ts``. ``chat.update`` replaces blocks wholesale, so the stored blocks keep the
        edit from destroying the post.
        """
        state = self._state.get(key)
        owed = self._owed(state) if state else None
        if state is None or owed is None or self._now() < state.edit_after:
            return None
        target, count = owed
        assert target.ts is not None and target.blocks is not None
        state.edit_after = self._now() + QUARANTINE_SLACK_COOLDOWN_SECONDS
        target.rendered = count
        restore = tuple(p for p in state.carriers if p is not target)
        for post in restore:
            post.rendered = 0
        state.carriers = [target]
        return QuarantineEdit(ts=target.ts, blocks=target.blocks, count=count, restore=restore)

    def unclaim(self, key: str, edit: QuarantineEdit) -> None:
        """Take back an edit whose ``chat.update`` failed, so its count is owed again.

        A no-op when a later claim has superseded it. The throttle stays started, so a retry
        waits out the cooldown.
        """
        state = self._state.get(key)
        for post in [*state.posts, *state.carriers] if state else []:
            if post.ts == edit.ts and post.rendered == edit.count:
                post.rendered = 0

    def edit_wait(self, key: str) -> float | None:
        """Seconds until the counter edit owed to this key is due (0: now), None if none is owed."""
        state = self._state.get(key)
        if state is None or self._owed(state) is None:
            return None
        return max(0.0, state.edit_after - self._now())

    def begin_trailing(self, key: str) -> bool:
        """Claim the key's single trailing edit; False if one is pending or none is owed.

        A later suppression does not schedule another: the pending edit claims its count when it
        runs, so it renders whatever has been withheld by then.
        """
        state = self._state.get(key)
        if state is None or state.trailing or self._owed(state) is None:
            return False
        state.trailing = True
        return True

    def end_trailing(self, key: str) -> None:
        """Release the claim :meth:`begin_trailing` made, just before the edit is claimed."""
        state = self._state.get(key)
        if state is not None:
            state.trailing = False

    def take_stale_counter(self, key: str, new_target: QuarantineSlot) -> list[QuarantineSlot]:
        """The older posts that may still show a counter, to restore to their stored blocks.

        Called once ``new_target`` is recorded, before any counter is claimed for it, so one
        counter line is left per key. Carriers are found even after they have aged out of the
        window. Empty unless ``new_target`` is the newest live post: an older post recorded
        late must not take the counter off a newer one. Each handed back post has a ``ts`` and
        ``blocks`` (:meth:`claim_edit` only targets such posts); give one back with
        :meth:`keep_carrier` if its restore fails.
        """
        state = self._state.get(key)
        live = [p for p in state.posts if not p.abandoned] if state else []
        if state is None or not live or live[-1] is not new_target:
            return []
        stale = [p for p in state.carriers if p is not new_target]
        state.carriers = [p for p in state.carriers if p is new_target]
        for post in stale:
            post.rendered = 0
        return stale

    def keep_carrier(self, key: str, post: QuarantineSlot) -> None:
        """Hand back a post whose restore failed, so the next new post restores it again."""
        carriers = self._get(key).carriers
        if post not in carriers:
            carriers.append(post)

    def append_footer(self, ts: str, footer: dict[str, Any]) -> bool:
        """Add ``footer`` to the stored blocks of the post ``ts``, so later edits keep it (#310).

        Counter edits and carrier restores rewrite a post from its stored blocks, which would
        erase a footer written straight to Slack (the Unban click's "Unbanned by" line). The
        caller does not know the key (an account id or a fingerprint), so every key is searched.
        Returns False when no tracked post has this ``ts`` (aged out of memory, or a restart):
        nothing later can rewrite such a post either. A counter edit already claimed when this
        runs carries the old blocks and can still overwrite the footer and restore the Unban
        overflow until the next edit; the window is the one
        in-flight ``chat.update``. The Unban overflow comes off the stored blocks with it, so
        a later edit cannot put the control back on a post whose ban is already lifted.
        """
        found = False
        for state in self._state.values():
            # A post can sit in both lists: dedupe by identity so it gets one footer. A second
            # click's footer replaces the first through strip_unban_menu's footer block_id.
            for post in {id(p): p for p in [*state.posts, *state.carriers]}.values():
                if post.ts == ts and post.blocks is not None:
                    post.blocks = [*strip_unban_menu(post.blocks), footer]
                    found = True
        return found

    def edit_lock(self, key: str) -> asyncio.Lock:
        """The lock that orders this key's ``chat.update`` calls."""
        return self._get(key).edit_lock


#: Process-wide instance served by ``core.dependencies.get_quarantine_bucket``.
quarantine_bucket = QuarantineBucket()
