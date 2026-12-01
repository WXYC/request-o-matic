"""Per-key rate limit for the moderators-channel quarantine (WXYC/request-o-matic#292).

Each key (the account for a user-level ban, the fingerprint otherwise) gets
``QUARANTINE_POSTS_PER_HOUR`` posts in a rolling window; the rest collapse into one counter line
the caller edits in place. State is in-process: a restart letting a few
more through is an accepted cost, and a rate bucket does not justify a shared cache.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

QUARANTINE_POSTS_PER_HOUR = 3
QUARANTINE_WINDOW_SECONDS = 3600
#: Minimum gap between Slack calls a key may cause beyond its first posts: counter edits, and a
#: retry after a failed post. Caps one key at 120 such calls an hour, well inside
#: ``chat.update``'s Tier 3 limit. Edits happen only when another banned message arrives, so
#: after a burst ends the counter can understate the withheld count until the next one.
QUARANTINE_SLACK_COOLDOWN_SECONDS = 30


@dataclass(eq=False)
class QuarantineSlot:
    """One reserved post. :meth:`QuarantineBucket.admit` hands it out; the caller settles it."""

    at: float
    ts: str | None = None
    blocks: list[dict[str, Any]] | None = None
    #: Set by :meth:`QuarantineBucket.cool_down` when delivery was uncertain: the slot stays
    #: spent but will never get a ``ts``, so counter edits pass over it.
    abandoned: bool = False


@dataclass
class _State:
    posts: list[QuarantineSlot] = field(default_factory=list)
    suppressed_at: list[float] = field(default_factory=list)
    post_after: float = float("-inf")
    edit_after: float = float("-inf")


class QuarantineBucket:
    """Rolling-window post counter keyed by user id (user-level ban) or fingerprint.

    Counter edits are throttled and driven only by incoming messages, so the rendered count can
    lag the true withheld count after a burst ends. ``now`` is injectable so tests never sleep.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._state: dict[str, _State] = {}

    def _prune(self, key: str) -> _State:
        """Drop entries older than the window, forgetting a key once it has none."""
        state = self._state.pop(key, _State())
        now = self._now()
        cutoff = now - QUARANTINE_WINDOW_SECONDS
        state.posts = [p for p in state.posts if p.at > cutoff]
        state.suppressed_at = [t for t in state.suppressed_at if t > cutoff]
        if state.posts or state.suppressed_at or state.post_after > now:
            self._state[key] = state
        return state

    def admit(self, key: str) -> QuarantineSlot | None:
        """Reserve a post slot for this message, or return None to suppress it.

        The slot is taken here rather than in :meth:`record` so concurrent requests for one key
        cannot all pass the check before any of them has posted. The caller settles the returned
        handle with :meth:`record` or :meth:`release`, so two in-flight posts never swap slots.
        """
        state = self._prune(key)
        self._state[key] = state
        now = self._now()
        if len(state.posts) < QUARANTINE_POSTS_PER_HOUR and now >= state.post_after:
            slot = QuarantineSlot(at=now)
            state.posts.append(slot)
            return slot
        state.suppressed_at.append(now)
        return None

    def cool_down(self, key: str, slot: QuarantineSlot | None = None) -> None:
        """Hold this key's next post for ``QUARANTINE_SLACK_COOLDOWN_SECONDS``.

        Called with ``slot`` when delivery is uncertain (a timeout, an undecodable response, a
        cancellation): the slot stays spent, since
        Slack may have posted it, but is marked abandoned so :meth:`claim_edit` moves on to the
        newest post that has a ``ts``. The cooldown stops a broken channel turning every banned
        message into a failing Slack call.
        """
        if slot is not None:
            slot.abandoned = True
        state = self._prune(key)
        state.post_after = self._now() + QUARANTINE_SLACK_COOLDOWN_SECONDS
        self._state[key] = state

    def release(self, key: str, slot: QuarantineSlot) -> None:
        """Give back a slot Slack definitely did not post, then :meth:`cool_down`.

        For errors that prove nothing was posted: Slack's ``ok:false``, a failed connection, or
        an HTTP error status.
        """
        posts = self._prune(key).posts
        if slot in posts:
            posts.remove(slot)
        self.cool_down(key)

    def record(self, slot: QuarantineSlot, *, ts: str, blocks: list[dict[str, Any]]) -> None:
        """Attach the posted message's ``ts`` and blocks to the slot :meth:`admit` reserved."""
        slot.ts, slot.blocks = ts, blocks

    def suppressed(self, key: str) -> int:
        """Messages withheld for this key inside the current window."""
        return len(self._prune(key).suppressed_at)

    def claim_edit(self, key: str) -> tuple[str, list[dict[str, Any]]] | None:
        """``(ts, blocks)`` of the newest post if a counter edit is due, else None.

        Only the newest admitted post is ever edited, so the counter stays one line on one post.
        While that post has no ``ts`` yet (its Slack call is in flight) this returns None without
        starting the throttle, rather than falling back to an older post that would keep a stale
        counter line once the newest is recorded. A post abandoned by :meth:`cool_down` will
        never get a ``ts``, so it is passed over.

        At most one edit per key per ``QUARANTINE_SLACK_COOLDOWN_SECONDS``, and only when another
        banned message arrives: the count is recomputed at each edit, but a burst that ends inside
        the cooldown leaves the counter understating until the key's next message. ``chat.update``
        replaces blocks wholesale, so the stored blocks keep the edit from destroying the post.
        """
        state = self._prune(key)
        now = self._now()
        live = [p for p in state.posts if not p.abandoned]
        if now < state.edit_after or not live:
            return None
        newest = live[-1]
        if newest.ts is None or newest.blocks is None:
            return None
        state.edit_after = now + QUARANTINE_SLACK_COOLDOWN_SECONDS
        return newest.ts, newest.blocks


#: Process-wide instance served by ``core.dependencies.get_quarantine_bucket``.
quarantine_bucket = QuarantineBucket()
