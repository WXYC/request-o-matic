"""Per-fingerprint rate limit for the moderators-channel quarantine (WXYC/request-o-matic#292).

Each fingerprint gets ``QUARANTINE_POSTS_PER_HOUR`` posts in a rolling window; the rest collapse
into one counter line the caller edits in place. State is in-process: a restart letting a few
more through is an accepted cost, and a rate bucket does not justify a shared cache.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

QUARANTINE_POSTS_PER_HOUR = 3
QUARANTINE_WINDOW_SECONDS = 3600
#: Minimum gap between Slack calls a key may cause beyond its first post: counter edits, and a
#: retry after a failed post. Caps one spammer at 120 such calls an hour, well inside
#: ``chat.update``'s Tier 3 limit, while a moderator's counter is never more than 30 s stale.
QUARANTINE_SLACK_COOLDOWN_SECONDS = 30


@dataclass
class _Post:
    at: float
    ts: str | None = None
    blocks: list[dict[str, Any]] | None = None


@dataclass
class _State:
    posts: list[_Post] = field(default_factory=list)
    suppressed_at: list[float] = field(default_factory=list)
    post_after: float = float("-inf")
    edit_after: float = float("-inf")


class QuarantineBucket:
    """Rolling-window post counter keyed by normalized fingerprint.

    ``now`` is injectable so tests advance time without sleeping.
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

    def admit(self, key: str) -> Literal["post", "suppress"]:
        """Decide whether this message may be posted, reserving the slot if so.

        The slot is taken here rather than in :meth:`record` so concurrent requests for one
        fingerprint cannot all pass the check before any of them has posted.
        """
        state = self._prune(key)
        self._state[key] = state
        now = self._now()
        if len(state.posts) < QUARANTINE_POSTS_PER_HOUR and now >= state.post_after:
            state.posts.append(_Post(at=now))
            return "post"
        state.suppressed_at.append(now)
        return "suppress"

    def release(self, key: str) -> None:
        """Give back the slot of a post that failed, and hold further posts for a cooldown.

        A failed post is not a post, so it must not count toward the cap; the cooldown is what
        stops a broken channel turning every banned message into a failing Slack call.
        """
        state = self._prune(key)
        unrecorded = [p for p in state.posts if p.ts is None]
        if unrecorded:
            state.posts.remove(unrecorded[-1])
        state.post_after = self._now() + QUARANTINE_SLACK_COOLDOWN_SECONDS
        self._state[key] = state

    def record(self, key: str, *, ts: str, blocks: list[dict[str, Any]]) -> None:
        """Attach the posted message's ``ts`` and blocks to the slot :meth:`admit` reserved."""
        unrecorded = [p for p in self._prune(key).posts if p.ts is None]
        if unrecorded:
            unrecorded[-1].ts, unrecorded[-1].blocks = ts, blocks

    def suppressed(self, key: str) -> int:
        """Messages withheld for this key inside the current window."""
        return len(self._prune(key).suppressed_at)

    def claim_edit(self, key: str) -> tuple[str, list[dict[str, Any]]] | None:
        """``(ts, blocks)`` of the newest recorded post if a counter edit is due, else None.

        At most one edit per key per ``QUARANTINE_SLACK_COOLDOWN_SECONDS``; the counter is
        recomputed at each edit, so a skipped one loses nothing. ``chat.update`` replaces blocks
        wholesale, so the stored blocks keep the edit from destroying the quarantined message.
        """
        state = self._prune(key)
        now = self._now()
        if now < state.edit_after:
            return None
        for post in reversed(state.posts):
            if post.ts is not None and post.blocks is not None:
                state.edit_after = now + QUARANTINE_SLACK_COOLDOWN_SECONDS
                return post.ts, post.blocks
        return None


#: Process-wide instance served by ``core.dependencies.get_quarantine_bucket``.
quarantine_bucket = QuarantineBucket()
