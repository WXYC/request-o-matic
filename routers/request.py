"""Request handling router that delegates search to library-metadata-lookup service.

Flow:
1. (Optional) Consult BS /auth/check-request-ban to enforce request-line bans.
2. Parse the message using Groq AI to extract artist/song/album
3. Early return for non-requests (feedback, DJ messages, etc.), emitting a
   ``request_non_request`` PostHog event (WXYC/request-o-matic#228) -- the only
   telemetry this branch produces, and the only way an operator can obtain a
   fingerprint for abusive free text that never parses as a song request.
4. Delegate search to library-metadata-lookup service via HTTP
5. Post enriched results to Slack

Degraded modes:
- "parsing_unavailable": Groq parsing failed. Slack receives the raw listener
  message with a "_Parsing unavailable_" note. No classification, no search.
- "search_unavailable": LML is down or unconfigured. Slack receives the parsed
  metadata with a "_Search unavailable_" note. No library results.
- "ban_check_unavailable": BS /auth/check-request-ban was unreachable. The
  request still proceeds (fail-open) but the telemetry property is set so
  operators can see the outage in PostHog.

Slack remains the only hard dependency: if it fails, the endpoint returns 502.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Coroutine, Iterable
from typing import TYPE_CHECKING, Any

import httpx
import sentry_sdk
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from groq import (
    APIConnectionError,
    APITimeoutError,
    AsyncGroq,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel
from wxyc_fastapi.observability import (
    RequestTelemetry,
    add_breadcrumb,
    get_cache_stats,
    init_cache_stats,
)

from config.settings import Settings, get_settings
from core.dependencies import (
    SlackService,
    get_ban_check_client,
    get_groq_client,
    get_lookup_client,
    get_posthog_client,
    get_quarantine_bucket,
    get_slack_interactivity_service,
    get_slack_service,
)
from core.exceptions import SlackPostError
from core.server_timing import parse_server_timing

if TYPE_CHECKING:
    from posthog import Posthog
from models import LibraryItem, ReleaseMetadata
from services.ban_check_client import BanCheckClient, BanCheckResult, BanCheckUnavailableError
from services.fingerprint import normalize_fingerprint
from services.lookup_client import LookupRequest, LookupServiceClient
from services.parser import GROQ_MODEL, MessageType, ParsedRequest, parse_request
from services.quarantine_bucket import QuarantineBucket, QuarantineEdit, QuarantineSlot
from services.slack import (
    build_quarantine_blocks,
    build_simple_slack_blocks,
    build_slack_blocks,
    build_slack_metadata,
    maybe_append_unban_menu,
    with_suppressed_counter,
)
from services.ua_gate import (
    UA_GATE_BAN_REASON,
    UA_GATE_BAN_SOURCE,
    UA_GATE_MALFORMED_BAN_REASON,
    is_known_strict_client,
)

logger = logging.getLogger(__name__)


# Friendly labels for message types in Slack
MESSAGE_TYPE_LABELS = {
    MessageType.REQUEST: "Song Request",
    MessageType.DJ_MESSAGE: "Message to DJ",
    MessageType.FEEDBACK: "Feedback",
    MessageType.OTHER: "Other",
}

DEGRADED_PARSING = "parsing_unavailable"
DEGRADED_SEARCH = "search_unavailable"
DEGRADED_BAN_CHECK = "ban_check_unavailable"

_LML_TRANSIENT_ERRORS = (
    httpx.HTTPStatusError,
    httpx.ConnectError,
    httpx.TimeoutException,
)

# Groq failures that resolve themselves. Rate limits are routine on the free
# tier's 8000 TPM / 200k TPD buckets, and timeouts, connection errors, and 5xx
# are Groq-side weather. These stay at WARNING, which Sentry's
# LoggingIntegration keeps as a breadcrumb.
#
# Everything *not* in this tuple is treated as permanent and escalated to a
# Sentry event. The allowlist runs this way round on purpose: on 2026-08-17 a
# decommissioned model pin 404'd every parse for hours while the failure logged
# at the same WARNING as a 429, and the exception type nobody had thought to
# enumerate is precisely the one that needs to be loud. Listing the transient
# errors fails loud on the next unknown; listing the permanent ones would have
# failed silent exactly as that incident did.
_GROQ_TRANSIENT_ERRORS = (
    RateLimitError,
    APITimeoutError,
    APIConnectionError,
    InternalServerError,
)


#: Ceiling on the recorded ``User-Agent``. Generous next to every real product
#: token we emit (``WXYC-iOS/3.2.1 (iPhone; iOS 18.5)`` is under 40), and the
#: point is the ceiling rather than the number: the header is unauthenticated,
#: unbounded, and now rides on EVERY request event rather than only rejections,
#: so without a bound one caller can inflate every payload and mint unbounded
#: property-value cardinality. Same reasoning as the 8-char
#: ``fingerprint_prefix`` bound below; only the width differs, because a UA has
#: to stay human-readable to be worth recording at all.
USER_AGENT_MAX_LENGTH = 128


def _bounded_user_agent(user_agent: str | None) -> str | None:
    """Truncate a client-declared ``User-Agent`` to ``USER_AGENT_MAX_LENGTH``.

    A ceiling, not a reformatting: anything shorter is carried verbatim.
    """
    if user_agent is None:
        return None
    return user_agent[:USER_AGENT_MAX_LENGTH]


def _fingerprint_disposition(raw: str | None, normalized: str | None) -> str:
    """Classify what the caller sent in ``X-Device-Fingerprint``.

    ``normalize_fingerprint`` already folds "absent", "empty", and "not a UUID"
    into a single ``None`` so that downstream code cannot accidentally treat a
    junk value as bannable. That collapse is right for enforcement and wrong for
    diagnosis: it is why production could show 80 requests with no usable
    fingerprint and no way to tell a pre-3.2 client from a broken one
    (WXYC/request-o-matic#278).

    ``absent`` means the header was not sent at all -- ``raw is None``. A
    present-but-empty or whitespace-only header is ``malformed``, because a
    client that sent the header containing nothing is a broken client, and
    separating broken clients from clients that never had the feature is the
    whole point of #278.

    This deliberately does NOT follow ``normalize_fingerprint``, which folds
    empty in with absent -- correct for "can we ban this?", wrong for "what is
    this caller?". It follows ``request_blocked`` instead, whose UA gate has
    keyed the missing case on ``x_device_fingerprint is None`` since #226. The
    two must agree: an operator unioning `request_blocked` with
    `request_completed` while the strict-fingerprint flag flips would otherwise
    get opposite answers about the same header for reasons having nothing to do
    with the caller.
    """
    if normalized is not None:
        return "present"
    if raw is not None:
        return "malformed"
    return "absent"


def _caller_properties(
    user_agent: str | None,
    raw_fingerprint: str | None,
    normalized_fingerprint: str | None,
) -> dict[str, object]:
    """Caller-identity properties shared by every request-telemetry emit.

    Properties on the *existing* events, never a new event name: the PostHog org
    is on the free tier at its six-project limit and came off a quota exhaustion
    on 2026-08-04, so a new per-request event is a billing decision where an
    added property is not.

    ``user_agent`` is client-declared and unauthenticated -- a diagnostic, never
    an authorization input; ``services/ua_gate.py`` treats it the same way. The
    two booleans are independent rather than one tri-state string because
    ``request_blocked`` has drawn the same line since WXYC/request-o-matic#226.

    The malformed value itself is deliberately not recorded. That a junk value
    arrived is diagnostic; keeping it in a long-retention sink is not
    (WXYC/request-o-matic#209).
    """
    disposition = _fingerprint_disposition(raw_fingerprint, normalized_fingerprint)
    return {
        "user_agent": _bounded_user_agent(user_agent),
        "has_fingerprint": disposition == "present",
        "fingerprint_malformed": disposition == "malformed",
    }


router = APIRouter(tags=["request"])


SLACK_POST_FAILED_DETAIL = "Failed to post to Slack"
"""The 502 ``detail`` for a failed Slack post. Fixed text: ``/request`` is public."""


def _describe_slack_error(exc: BaseException) -> str:
    """Describe a Slack post failure in a form that is safe to log.

    httpx error messages embed the request URL, and on the incoming-webhook
    transport that URL is the credential, so an ``httpx.HTTPError`` is
    reduced to its type and (for an error status) the HTTP status code.
    Every other exception keeps its message: ``SlackPostError`` text is built
    by this service from Slack's error code (``not_in_channel`` naming the
    channel is the diagnosable failure: the bot was never ``/invite``d), and
    a programming error such as ``KeyError`` is undiagnosable without it.
    """
    name = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{name}, status {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return name
    return f"{name}: {exc}"


#: Strong references to the in-flight quarantine tasks. The event loop keeps only weak ones, so a
#: task nothing else holds can be collected before it finishes.
_quarantine_tasks: set[asyncio.Task[None]] = set()


#: How long shutdown lets in-flight quarantine tasks finish before cancelling the rest.
QUARANTINE_DRAIN_SECONDS = 3.0


def _spawn_quarantine_task(coro: Coroutine[Any, Any, None]) -> None:
    """Run ``coro`` off the response path, holding a reference until it is done."""
    task = asyncio.create_task(coro)
    _quarantine_tasks.add(task)
    task.add_done_callback(_quarantine_tasks.discard)


async def drain_quarantine_tasks(timeout: float = QUARANTINE_DRAIN_SECONDS) -> None:
    """Give in-flight quarantine tasks ``timeout`` seconds to finish, then cancel the rest.

    The app lifespan calls this before closing the shared HTTP client, so a Slack call does not
    find the client closed under it, and a trailing edit asleep in its cooldown (included in the
    cancellation) does not outlive the app. Tasks spawned while waiting are waited for too.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _quarantine_tasks and (remaining := deadline - loop.time()) > 0:
        await asyncio.wait(set(_quarantine_tasks), timeout=remaining)
    pending = list(_quarantine_tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _edit_quarantine_post(
    key: str,
    ts: str,
    blocks: list[dict[str, Any]],
    *,
    slack: SlackService,
    bucket: QuarantineBucket,
    channel: str,
    on_failure: Callable[[], None] | None = None,
) -> None:
    """``chat.update`` a quarantine post, in the order this key's edits were claimed.

    Logs a failure at WARNING (via :func:`_describe_slack_error`, never the raw httpx message)
    and calls ``on_failure`` rather than raising: nobody awaits a background task.
    """
    try:
        async with bucket.edit_lock(key):
            await slack.update_message(channel=channel, ts=ts, blocks=blocks)
    except Exception as exc:
        logger.warning("Quarantine edit failed (%s)", _describe_slack_error(exc))
        if on_failure is not None:
            on_failure()


async def _render_counter(
    key: str,
    edit: QuarantineEdit,
    *,
    slack: SlackService,
    bucket: QuarantineBucket,
    channel: str,
    retry: bool = True,
) -> None:
    """Make a claimed counter edit. If it fails, the count is owed again, and with ``retry``
    a trailing edit tries once more after the cooldown (a failed retry waits for the next
    suppression, so a broken channel costs at most two calls per claim)."""

    def failed() -> None:
        bucket.unclaim(key, edit)
        if retry and bucket.begin_trailing(key):
            _spawn_quarantine_task(
                _trailing_quarantine_edit(
                    key, slack=slack, bucket=bucket, channel=channel, retry=False
                )
            )

    await _edit_quarantine_post(
        key,
        edit.ts,
        with_suppressed_counter(edit.blocks, edit.count),
        slack=slack,
        bucket=bucket,
        channel=channel,
        on_failure=failed,
    )
    await _restore_quarantine_posts(key, edit.restore, slack=slack, bucket=bucket, channel=channel)


async def _restore_quarantine_posts(
    key: str,
    posts: Iterable[QuarantineSlot],
    *,
    slack: SlackService,
    bucket: QuarantineBucket,
    channel: str,
) -> None:
    """Edit posts that no longer carry the counter back to their stored blocks.

    A post whose restore fails goes back to the bucket, which hands it out again with the next
    claim or new post.
    """
    for post in posts:
        assert post.ts is not None and post.blocks is not None  # only carriers come here
        await _edit_quarantine_post(
            key,
            post.ts,
            post.blocks,
            slack=slack,
            bucket=bucket,
            channel=channel,
            on_failure=functools.partial(bucket.keep_carrier, key, post),
        )


async def _trailing_quarantine_edit(
    key: str,
    *,
    slack: SlackService,
    bucket: QuarantineBucket,
    channel: str,
    retry: bool = True,
) -> None:
    """Wait out the key's edit cooldown, then render whatever has been withheld since.

    Logs a failure at WARNING (via :func:`_describe_slack_error`) rather than raising: nobody
    awaits a background task.
    """
    try:
        try:
            while wait := bucket.edit_wait(key):
                await bucket.sleep(wait)
        finally:
            bucket.end_trailing(key)
        edit = bucket.claim_edit(key)
        if edit is not None:
            await _render_counter(
                key, edit, slack=slack, bucket=bucket, channel=channel, retry=retry
            )
    except Exception as exc:
        logger.warning("Quarantine edit failed (%s)", _describe_slack_error(exc))


def _converge_quarantine_counter(
    key: str, *, slack: SlackService, bucket: QuarantineBucket, channel: str
) -> None:
    """Edit the counter now if the throttle allows, else leave one trailing edit for later."""
    edit = bucket.claim_edit(key)
    if edit is not None:
        _spawn_quarantine_task(
            _render_counter(key, edit, slack=slack, bucket=bucket, channel=channel)
        )
    elif bucket.begin_trailing(key):
        _spawn_quarantine_task(
            _trailing_quarantine_edit(key, slack=slack, bucket=bucket, channel=channel)
        )


async def _post_quarantine(
    key: str,
    slot: QuarantineSlot,
    message: str,
    ban_result: BanCheckResult,
    fingerprint: str | None,
    *,
    slack: SlackService,
    bucket: QuarantineBucket,
    channel: str,
) -> None:
    """Post to the moderators channel and settle the slot :meth:`QuarantineBucket.admit` took."""
    try:
        try:
            # The overflow is part of the stored blocks, so a counter edit or a carrier restore
            # rewrites the post with it still in place.
            blocks = maybe_append_unban_menu(
                build_quarantine_blocks(message, ban_result.ban_reason, ban_result.ban_source),
                fingerprint,
                ban_result.ban_source,
            )
            posted_ts = await slack.post_blocks(
                blocks, metadata=build_slack_metadata(fingerprint), channel=channel
            )
        except (SlackPostError, httpx.ConnectError, httpx.HTTPStatusError):
            # Proof nothing was posted: Slack said ok:false, the connection never opened, or
            # Slack answered with an HTTP error status. Give the slot back, and render what was
            # withheld while it was in flight on the newest post that survives.
            bucket.release(key, slot)
            _converge_quarantine_counter(key, slack=slack, bucket=bucket, channel=channel)
            raise
        except Exception:
            # A timeout may follow delivery: keep the slot spent, but never leave it looking in
            # flight, and converge the counter onto the newest recorded post as above.
            bucket.cool_down(key, slot)
            _converge_quarantine_counter(key, slack=slack, bucket=bucket, channel=channel)
            raise
        except BaseException:
            # A cancellation (shutdown) leaves delivery unknown too; spawn nothing new.
            bucket.cool_down(key, slot)
            raise
        if not posted_ts:
            # Posted but not editable: pass over it, as for an uncertain delivery, so it does not
            # look in flight and hold back the counter on the newest post that has a ts.
            slot.abandoned = True
            _converge_quarantine_counter(key, slack=slack, bucket=bucket, channel=channel)
            return
        bucket.record(slot, ts=posted_ts, blocks=blocks)
        # Take the old counter line before this post can claim one and become the carrier.
        stale = bucket.take_stale_counter(key, slot)
        # Messages withheld while this post was in flight are owed a counter on it now.
        _converge_quarantine_counter(key, slack=slack, bucket=bucket, channel=channel)
        await _restore_quarantine_posts(key, stale, slack=slack, bucket=bucket, channel=channel)
    except Exception as exc:
        logger.warning("Quarantine post failed (%s)", _describe_slack_error(exc))


def _quarantine_banned_message(
    message: str,
    ban_result: BanCheckResult,
    fingerprint: str | None,
    *,
    slack: SlackService | None,
    bucket: QuarantineBucket,
    channel: str | None,
) -> bool:
    """Quarantine a banned caller's raw message to the moderators channel (#292).

    Returns True when the message was admitted for quarantine: the bucket reserved a post for it.
    The Slack post (or, past the cap, the counter edit) runs in a background task, so the 403
    never waits on Slack and the result says what was decided, not whether Slack accepted it.
    Never raises: an exception escaping the ban branch would turn the shadow-ban 403 into a 500
    and tell the listener the backend is doing extra work. Raw text only -- no parse, no LML --
    so quarantined traffic costs no Groq quota. ``fingerprint`` is the caller's normalized
    header and always rides in the metadata; the rate-limit key is the user id for a user-level
    ban, so rotating the device header cannot buy a fresh bucket, and the fingerprint otherwise.
    Failures log at WARNING: ERROR would become a PostHog ``$exception`` against a small daily
    cap.
    """
    try:
        user_ban = ban_result.ban_source == "user" and ban_result.user_id
        key = (ban_result.user_id if user_ban else fingerprint) or ban_result.user_id
        if not channel or slack is None or not key:
            return False
        slot = bucket.admit(key)
        if slot is None:
            _converge_quarantine_counter(key, slack=slack, bucket=bucket, channel=channel)
            return False
        _spawn_quarantine_task(
            _post_quarantine(
                key,
                slot,
                message,
                ban_result,
                fingerprint,
                slack=slack,
                bucket=bucket,
                channel=channel,
            )
        )
        return True
    except Exception as exc:
        logger.warning("Quarantine post failed (%s)", _describe_slack_error(exc))
        return False


class RequestBody(BaseModel):
    """Request body for song request parsing."""

    message: str
    skip_slack: bool = False
    skip_cache: bool = False


class UnifiedResponse(BaseModel):
    """Combined response from parsing, artwork lookup, and library search."""

    parsed: ParsedRequest | None = None
    artwork: ReleaseMetadata | None = None
    library_results: list[LibraryItem] = []
    result_artworks: list[ReleaseMetadata | None] = []
    # Search metadata
    search_type: str = "none"
    song_not_found: bool = False
    found_on_compilation: bool = False
    context_message: str | None = None
    cache_stats: dict | None = None
    degraded_mode: str | None = None


def _parsed_context_parts(parsed: ParsedRequest) -> list[str]:
    parts: list[str] = []
    if parsed.artist:
        parts.append(f"Artist: {parsed.artist}")
    if parsed.album:
        parts.append(f"Album: {parsed.album}")
    if parsed.song:
        parts.append(f"Song: {parsed.song}")
    return parts


def _not_in_library_context(parsed: ParsedRequest, artist: str | None) -> str | None:
    """Context line for "nothing shelved matched", once filtering empties the list (#256).

    Deliberately a local re-composition rather than a call into LML: this repo does not
    import lookup-orchestrator internals, and the alternative — asking LML to recompute
    a message for a list *this* service just filtered — would put the sentence's
    authorship on the wrong side of the hop. It matches LML's own wording for the same
    state (``build_context_message``'s ``song_not_found and not has_results`` branch) so
    the two services don't drift into describing one outcome two ways.

    ``artist`` is passed separately, and must be the name the listener **typed**, not
    ``parsed.artist``: the caller overwrites that with ``corrected_artist`` for Slack
    display, while LML composes the sibling message from the typed name (its fuzzy
    correction rides a separate field, LML#626). Reading ``parsed.artist`` here would
    make the same listener text produce two different sentences depending on which
    service phrased it — precisely the drift this shared wording exists to prevent.

    Returns ``None`` when there is no song and artist to name. Dropping a false header
    beats inventing a message about a request we can't phrase.
    """
    if parsed.song and artist:
        return f'"{parsed.song}" by {artist} not found in library.'
    return None


async def post_results_to_slack(
    slack_service: SlackService | None,
    message: str,
    parsed: ParsedRequest,
    items_with_artwork: list[tuple[LibraryItem, ReleaseMetadata | None]],
    context: str | None = None,
    fingerprint: str | None = None,
) -> None:
    """Post formatted results to Slack.

    Args:
        slack_service: Slack service instance
        message: Original request message
        parsed: Parsed request
        items_with_artwork: Library items with their artwork
        context: Optional context message
        fingerprint: Requester's ``X-Device-Fingerprint``, if any. Carried as
            private ``chat.postMessage`` metadata (request-o-matic#209) --
            never rendered into the blocks themselves.

    Raises:
        HTTPException: If posting to Slack fails
    """
    if not slack_service:
        logger.info("Slack integration disabled, skipping post")
        return

    if items_with_artwork:
        blocks = build_slack_blocks(message, items_with_artwork, context)
    elif not parsed.is_request:
        label = MESSAGE_TYPE_LABELS.get(parsed.message_type, "Other")
        blocks = build_simple_slack_blocks(message, f"_{label}_")
    else:
        # Request but no results found
        ctx = " | ".join(_parsed_context_parts(parsed)) or None
        blocks = build_simple_slack_blocks(message, f"_No results found_ {ctx or ''}")

    try:
        await slack_service.post_blocks(blocks, metadata=build_slack_metadata(fingerprint))
    except Exception as e:
        logger.error("Failed to post to Slack (%s)", _describe_slack_error(e))
        raise HTTPException(status_code=502, detail=SLACK_POST_FAILED_DETAIL) from None


async def _post_degraded_to_slack(
    slack_service: SlackService | None,
    message: str,
    parsed: ParsedRequest | None,
    note: str,
    fingerprint: str | None = None,
) -> None:
    if not slack_service:
        logger.info("Slack integration disabled, skipping degraded post")
        return

    context_segments = [f"_{note}_"]
    if parsed is not None:
        context_segments.extend(_parsed_context_parts(parsed))
    context = " | ".join(context_segments)
    blocks = build_simple_slack_blocks(message, context)

    try:
        await slack_service.post_blocks(blocks, metadata=build_slack_metadata(fingerprint))
    except Exception as e:
        logger.error("Failed to post degraded message to Slack (%s)", _describe_slack_error(e))
        raise HTTPException(status_code=502, detail=SLACK_POST_FAILED_DETAIL) from None


def _emit_server_timing_header(
    http_response: Response,
    telemetry: RequestTelemetry,
    *,
    enabled: bool,
    lml_server_timing: str | None = None,
) -> None:
    """Attach a Server-Timing header from rom's telemetry + forwarded LML stages.

    Merges the sub-stages LML returned in its own ``Server-Timing`` header into
    rom's per-stage timings, so a caller (e.g. the ``lookup`` CLI) can attribute
    a slow ``/request`` round-trip to a named server stage (Backend-Service#881).
    LML's own self-measured ``total`` is forwarded too, renamed to
    ``lml_total`` — comparing it against rom's ``lookup_service`` leg isolates
    the rom<->LML transport + LML framework overhead that neither side's own
    timing otherwise explains.

    Flag-gated and fully defensive: a disabled flag skips it, and any failure to
    build the header is logged and swallowed so this observability path can never
    break the request.
    """
    if not enabled:
        return
    try:
        # Forwarded LML legs become ``extra`` legs in ``as_server_timing`` —
        # appended after rom's own steps and before rom's canonical ``total``.
        # Rename LML's ``total`` to ``lml_total`` (rather than dropping it) so
        # both totals survive. Drop any leg whose *emitted* key collides with a
        # rom step (rom's own measurement wins) so the header stays single-total
        # and strict-parser-safe. Guarding the post-rename key — not the raw
        # forwarded name — is what actually future-proofs against a future rom
        # step named ``lml_total`` (rom/LML stage names are otherwise disjoint).
        extra: dict[str, float] = {}
        for name, dur in parse_server_timing(lml_server_timing):
            key = "lml_total" if name == "total" else name
            if key in telemetry.steps:
                continue
            extra[key] = dur
        http_response.headers["Server-Timing"] = telemetry.as_server_timing(extra=extra or None)
    except Exception:
        logger.warning("Failed to build Server-Timing header", exc_info=True)


@router.post(
    "/request",
    response_model=UnifiedResponse,
    summary="Process song request",
    description="""
    Complete workflow: parse song request, search library, find artwork, and post to Slack.

    This endpoint:
    1. Parses the message using AI to extract song/album/artist
    2. Searches the library catalog for matches
    3. Fetches album artwork from external providers
    4. Posts enriched results to Slack
    5. Returns combined results

    Example request:
    ```json
    {
        "message": "Play Bohemian Rhapsody by Queen"
    }
    ```

    The response includes:
    - Parsed metadata (song, artist, album, request type)
    - Library search results with catalog info
    - Album artwork URLs where available
    - degraded_mode field when an upstream dependency was unavailable
      ("parsing_unavailable" if Groq failed; "search_unavailable" if LML failed)
    """,
    responses={
        200: {"description": "Request processed (possibly via a degraded fallback)"},
        400: {"description": "Invalid request (empty message)"},
        403: {"description": "Caller is banned from the request line"},
        502: {"description": "Slack unavailable"},
    },
)
async def handle_request(
    request: RequestBody,
    http_response: Response,
    groq_client: AsyncGroq = Depends(get_groq_client),
    slack_service: SlackService | None = Depends(get_slack_service),
    quarantine_slack: SlackService | None = Depends(get_slack_interactivity_service),
    quarantine_bucket: QuarantineBucket = Depends(get_quarantine_bucket),
    posthog_client: Posthog | None = Depends(get_posthog_client),
    lookup_client: LookupServiceClient | None = Depends(get_lookup_client),
    ban_check_client: BanCheckClient | None = Depends(get_ban_check_client),
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(default=None),
    x_device_fingerprint: str | None = Header(default=None),
    user_agent: str | None = Header(default=None),
):
    """Parse a request, search the library, and post to Slack.

    On Groq or LML failure, fall back to posting the raw / parsed message with
    a degraded-mode note rather than returning an error.
    """
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    init_cache_stats(extra_keys=["memory_misses"])
    telemetry = RequestTelemetry(
        api_call_keys=["groq", "discogs", "slack"],
        distinct_id="request-o-matic-service",
        event_prefix="request",
    )

    # Normalize up front so both structural gates below agree on what counts as
    # a fingerprint. A malformed value must be indistinguishable from an absent
    # one — if the UA gate accepted mere presence while the ban check only
    # accepted a valid UUID, a caller could thread between them and clear both
    # (see the gate comment below). The Slack call sites deliberately keep
    # passing the raw header: build_slack_metadata runs this same normalizer
    # internally, so they get the identical answer without the router having to
    # remember to hand them the normalized one. The request_completed telemetry
    # emits are the third consumer and read this variable directly (#216) --
    # unlike the Slack path they have no internal normalizer to fall back on.
    normalized_fingerprint = normalize_fingerprint(x_device_fingerprint)
    # Logged unconditionally, and deliberately not behind the PostHog client:
    # the 2026-08-04 analytics outage left the documented PostHog fallback
    # returning zero rows indistinguishably from "no client ever sent one",
    # while the logs kept answering. Never the fingerprint value itself.
    logger.info(
        "Request received (user_agent=%s, fingerprint=%s)",
        user_agent,
        _fingerprint_disposition(x_device_fingerprint, normalized_fingerprint),
    )

    # User-Agent gate (WXYC/request-o-matic#155). Runs BEFORE the BS ban check
    # so a known-client request missing a usable fingerprint is rejected without
    # an extra BS round-trip. Unknown UAs (v3.1 iOS, browsers, curl, anything not
    # in the registry) keep the existing lenient behavior — see services/ua_gate.py.
    # The gate is independent of ENFORCE_REQUEST_BANS: it's a structural check
    # on the request shape from known clients, not a ban decision.
    #
    # Gate on the normalized value, not the raw header: a spoofed
    # `WXYC-iOS/3.2.0` sending `X-Device-Fingerprint: not-a-uuid` and no
    # Authorization would otherwise clear this gate on presence, then normalize
    # to no-signal and skip the BS round-trip below — passing both defenses.
    # A real iOS 3.2+ client always sends its Keychain UUID, so "present but
    # not a UUID" is evasion, which is exactly what this gate exists to reject.
    if (
        settings.strict_fingerprint_for_known_clients
        and not normalized_fingerprint
        and is_known_strict_client(user_agent)
    ):
        # Distinguish "header omitted" (a broken client release) from "header
        # present but not a UUID" (evasion) -- see WXYC/request-o-matic#226.
        # Resolved once, above the PostHog guard, and then used for both the
        # emitted property and the log line below, so the two can never drift
        # into contradicting each other. Decide on the raw header, not
        # normalized_fingerprint: both cases normalize to None, so that value
        # alone cannot tell them apart.
        ua_gate_ban_reason = (
            UA_GATE_BAN_REASON if x_device_fingerprint is None else UA_GATE_MALFORMED_BAN_REASON
        )
        if posthog_client is not None:
            # ``fingerprint`` stays None in both cases so existing queries
            # against it keep working; the new properties carry the signal.
            blocked_properties: dict[str, object] = {
                "user_id": None,
                "fingerprint": None,
                "ban_reason": ua_gate_ban_reason,
                "ban_source": UA_GATE_BAN_SOURCE,
                "user_agent": _bounded_user_agent(user_agent),
            }
            if x_device_fingerprint is not None:
                # Bounded to 8 chars, the same truncation width
                # _redact_fingerprint in routers/admin.py uses -- the raw,
                # attacker-controlled value is unbounded and must never reach
                # PostHog in full. The bound is a ceiling, not a guarantee of
                # truncation: a header of 8 chars or fewer is carried verbatim,
                # which is harmless only because a value that short cannot be
                # the 36-char UUID a real client sends. Set only here, so a
                # legitimately-absent header does not get a permanent null
                # column on every rejection.
                blocked_properties["fingerprint_prefix"] = x_device_fingerprint[:8]
                blocked_properties["fingerprint_length"] = len(x_device_fingerprint)
            # Wrap PostHog capture in the same try/except as the BS-ban path
            # below — a PostHog outage must not flip the response away from 403.
            try:
                posthog_client.capture(
                    distinct_id="request-o-matic-service",
                    event="request_blocked",
                    properties=blocked_properties,
                )
            except Exception:
                logger.exception("PostHog request_blocked capture failed (ua_gate)")
        logger.info(
            "Blocked known-client request with %s X-Device-Fingerprint (user_agent=%s)",
            "missing" if ua_gate_ban_reason == UA_GATE_BAN_REASON else "malformed",
            user_agent,
        )
        raise HTTPException(status_code=403, detail="Request blocked")

    # Request-line ban enforcement (WXYC/request-o-matic#150 + BS#1261).
    # Runs BEFORE parse so an abusive listener does not consume Groq TPM or
    # LML cache budget. The check is fully skipped when:
    #   - the feature flag is off (ban_check_client is None), OR
    #   - the caller supplies neither Authorization nor X-Device-Fingerprint
    #     (matches v3.1 iOS clients in production — BS would 400 no_signal).
    # The BS endpoint is public; we do NOT forward X-Internal-Key here.
    # Gate on the normalized fingerprint for the same reason as the UA gate:
    # check() drops a malformed value and then raises ValueError when no signal
    # survives, which nothing here catches — so a caller whose only header was
    # `X-Device-Fingerprint: not-a-uuid` used to get a 500 rather than the
    # intended no-signal skip (#224).
    #
    # That skip deliberately leaves ban_check_degraded False: an unusable
    # fingerprint is a normal no-signal request, not a BS outage. Flagging it
    # degraded would put a permanent false signal on the telemetry of every
    # browser and curl caller.
    ban_check_degraded = False
    if ban_check_client is not None and (authorization or normalized_fingerprint):
        try:
            ban_result = await ban_check_client.check(
                authorization=authorization,
                fingerprint=normalized_fingerprint,
            )
        except BanCheckUnavailableError as exc:
            # Fail open: log a Sentry breadcrumb so the outage is visible in
            # the distributed trace, and let the request proceed. The
            # degraded_mode flag rides on the final telemetry event.
            logger.warning("Ban check unavailable (%s); proceeding with request", exc)
            sentry_sdk.add_breadcrumb(
                category="ban_check",
                level="warning",
                message="BS /auth/check-request-ban unavailable; failing open",
                data={"error": str(exc)},
            )
            add_breadcrumb(
                category="ban_check",
                message="BS /auth/check-request-ban unavailable; failing open",
            )
            ban_check_degraded = True
        else:
            if ban_result.banned:
                # Shadow-ban semantics: nothing to the public channel, no Groq, no
                # LML. iOS v3.2 silently swallows 403 so the listener sees nothing.
                # The raw message is quarantined to the private moderators channel
                # (#292); the capture below reports whether it was admitted.
                # Gated here, not in get_slack_interactivity_service: that provider also
                # serves /slack/interactivity and /slack/commands, which moderators need
                # whatever ENABLE_SLACK_INTEGRATION says (#318). skip_slack is deliberately
                # ignored: the caller sets it, so honoring it would let a banned listener
                # hide their messages from moderators.
                quarantine_channel = (
                    settings.slack_mod_channel_id if settings.enable_slack_integration else None
                )
                quarantined = _quarantine_banned_message(
                    request.message,
                    ban_result,
                    normalized_fingerprint,
                    slack=quarantine_slack,
                    bucket=quarantine_bucket,
                    channel=quarantine_channel,
                )
                # PostHog capture is wrapped because a Posthog ingest outage
                # raising here would otherwise prevent the 403 and 500 the
                # caller instead — breaking shadow-ban (the banned listener
                # would see that the backend is doing extra work).
                if posthog_client is not None:
                    try:
                        posthog_client.capture(
                            distinct_id="request-o-matic-service",
                            event="request_blocked",
                            properties={
                                "user_id": ban_result.user_id,
                                "fingerprint": ban_result.fingerprint,
                                "ban_reason": ban_result.ban_reason,
                                "ban_source": ban_result.ban_source,
                                "quarantined": quarantined,
                            },
                        )
                    except Exception:
                        logger.exception("PostHog request_blocked capture failed")
                logger.info(
                    "Blocked request from banned caller (source=%s, user_id=%s)",
                    ban_result.ban_source,
                    ban_result.user_id,
                )
                raise HTTPException(status_code=403, detail="Request blocked")

    try:
        with telemetry.track_step("parse"):
            telemetry.record_api_call("groq")
            parsed = await parse_request(request.message, groq_client)
            logger.info(
                f"Parsed request: is_request={parsed.is_request}, type={parsed.message_type}"
            )
    except HTTPException:
        raise
    except Exception as e:
        if isinstance(e, _GROQ_TRANSIENT_ERRORS):
            logger.warning(
                "Parsing unavailable (%s: %s); posting raw message to Slack",
                type(e).__name__,
                e,
            )
        else:
            # ERROR is the entire alerting mechanism here: Sentry's
            # LoggingIntegration is auto-enabled with event_level=ERROR, so this
            # level -- and only this level -- becomes an event rather than a
            # breadcrumb. `exc_info` attaches the stack trace, which also makes
            # Sentry group on the exception type instead of the formatted
            # message; the 404 embeds the rejected model name, so message-based
            # grouping would split one outage across an issue per pin.
            logger.error(
                "Parsing is permanently unavailable (%s: %s). Every request will "
                "degrade until this is fixed -- check that GROQ_MODEL=%s is still "
                "listed by https://api.groq.com/openai/v1/models and that "
                "GROQ_API_KEY is valid for it.",
                type(e).__name__,
                e,
                GROQ_MODEL,
                exc_info=e,
            )
        if not request.skip_slack:
            telemetry.record_api_call("slack")
            await _post_degraded_to_slack(
                slack_service,
                request.message,
                parsed=None,
                note="Parsing unavailable",
                fingerprint=x_device_fingerprint,
            )
        if posthog_client:
            parse_props: dict = {
                "results_count": 0,
                "search_type": "none",
                "had_artist": False,
                "had_album": False,
                "had_song": False,
                "is_request": None,
                "message_type": None,
                "degraded_mode": DEGRADED_PARSING,
                "degraded_reason": type(e).__name__,
            }
            parse_props.update(
                _caller_properties(user_agent, x_device_fingerprint, normalized_fingerprint)
            )
            # Record the *normalized* fingerprint, never the raw header
            # (WXYC/request-o-matic#216). The runbook in docs/admin-bans.md has
            # the operator paste this value straight into POST /admin/bans,
            # which types the field as UUID and 422s on anything else; and a
            # caller rotating garbage values would otherwise fragment into
            # count-1 rows that never surface in that runbook's
            # "ORDER BY requests DESC" leaderboard, leaving only well-behaved
            # clients (stable Keychain UUIDs) discoverable.
            #
            # Full value, not the 8-char prefix routers/admin.py and
            # services/ban_service.py truncate to in logs. That truncation
            # exists because a stable per-device UUID in a long-retention sink
            # is a deanonymization vector, so the divergence here is a
            # deliberate tradeoff rather than an oversight: an 8-char prefix
            # cannot be passed to POST /admin/bans, and PostHog is the only
            # place an operator can read a bannable value until #152 ships.
            # PostHog already holds full fingerprints for *banned* devices via
            # the request_blocked capture above; this widens that to every
            # device that sends the header. Accepted -- do not "fix" it by
            # truncating, which would break the flow docs/admin-bans.md
            # documents.
            if normalized_fingerprint:
                parse_props["fingerprint"] = normalized_fingerprint
            if ban_check_degraded:
                parse_props["ban_check_degraded"] = True
            telemetry.send_to_posthog(
                posthog_client,
                parse_props,
            )
        _emit_server_timing_header(http_response, telemetry, enabled=settings.enable_server_timing)
        return UnifiedResponse(
            parsed=None,
            cache_stats=get_cache_stats(),
            degraded_mode=DEGRADED_PARSING,
        )

    if not parsed.is_request:
        if not request.skip_slack:
            await post_results_to_slack(
                slack_service,
                request.message,
                parsed,
                [],
                context=None,
                fingerprint=x_device_fingerprint,
            )
        if posthog_client:
            # A distinct event, not `request_completed` with `is_request=False`
            # (WXYC/request-o-matic#228): that series went silent on
            # 2026-02-18, and resuming it here would silently change the
            # meaning of every `request_completed` query written since. This
            # is the only telemetry this branch emits -- track_step("slack_post")
            # sits after the early return above, so it never covers this path.
            non_request_props: dict = {
                "message_type": parsed.message_type.value if parsed.message_type else None,
            }
            non_request_props.update(
                _caller_properties(user_agent, x_device_fingerprint, normalized_fingerprint)
            )
            # Normalized, and full-length on purpose -- see the fingerprint
            # comment on the parsing-degraded emit above for both rationales.
            if normalized_fingerprint:
                non_request_props["fingerprint"] = normalized_fingerprint
            if ban_check_degraded:
                # Set BOTH, matching the main emit below. There is no lookup on
                # this branch, so a ban-check failure is the only degradation
                # reachable here and it always owns degraded_mode -- emitting
                # the boolean alone would make any operator dashboard keyed on
                # degraded_mode='ban_check_unavailable' undercount a BS outage
                # by the entire non-request share of traffic.
                non_request_props["degraded_mode"] = DEGRADED_BAN_CHECK
                non_request_props["ban_check_degraded"] = True
            posthog_client.capture(
                distinct_id="request-o-matic-service",
                event="request_non_request",
                properties=non_request_props,
            )
        _emit_server_timing_header(http_response, telemetry, enabled=settings.enable_server_timing)
        return UnifiedResponse(
            parsed=parsed,
            cache_stats=get_cache_stats(),
        )

    library_results: list[LibraryItem] = []
    items_with_artwork: list[tuple[LibraryItem, ReleaseMetadata | None]] = []
    song_not_found = False
    found_on_compilation = False
    context: str | None = None
    cache_stats_override: dict | None = None
    search_type = "none"
    lookup_response = None
    lookup_failure: Exception | None = None
    # Sentinel: the LML-outage path below (lookup_client is None, or the call
    # raises) skips the assignment inside the try, so this must be bound before
    # the merged-header emit at the final return — else an UnboundLocalError 500s
    # the degraded path instead of returning the graceful search-unavailable 200.
    lml_server_timing: str | None = None

    if lookup_client is None:
        # Treat missing LOOKUP_SERVICE_URL as a permanent LML outage rather than
        # a hard 503. Operators see the degraded_mode signal in telemetry.
        logger.warning("LOOKUP_SERVICE_URL not configured; entering search-degraded mode")
        lookup_failure = RuntimeError("LOOKUP_SERVICE_URL not configured")
    else:
        with telemetry.track_step("lookup_service"):
            lookup_request = LookupRequest(
                artist=parsed.artist,
                song=parsed.song,
                album=parsed.album,
                raw_message=request.message,
            )
            try:
                lookup_result = await lookup_client.lookup(
                    lookup_request, skip_cache=request.skip_cache
                )
                lookup_response = lookup_result.response
                lml_server_timing = lookup_result.server_timing
            except _LML_TRANSIENT_ERRORS as e:
                logger.warning(
                    "Search unavailable (%s: %s); posting parsed message to Slack",
                    type(e).__name__,
                    e,
                )
                lookup_failure = e

    if lookup_response is not None:
        # The artist as the listener typed it. Captured before the correction below
        # overwrites it, because LML composes its own context messages from the typed
        # name — the LML#626 two-channel seam threads the fuzzy correction onto a
        # separate field rather than replacing `parsed.artist` — and the #256
        # recomposition has to name the artist the same way LML would for the same
        # state, or the identical listener text gets described two ways depending on
        # which service happened to phrase it.
        typed_artist = parsed.artist

        # Apply corrected artist for Slack display
        if lookup_response.corrected_artist:
            parsed.artist = lookup_response.corrected_artist

        # Extract results for Slack posting. Generated LookupResponse fields
        # are nullable in the schema; coerce to non-null defaults for callers.
        results = lookup_response.results or []
        received_count = len(results)
        # Exclude non-library results from the request channel. LML surfaces
        # albums not in the WXYC catalog as row-less items (LML#631: id=0, empty
        # library_url, call_number="(external)"). A DJ can't pull a non-shelved
        # album, so these don't belong in the request feed. When this empties the
        # list, the Slack post falls through to the existing "No results found"
        # branch in post_results_to_slack.
        results = [item for item in results if item.library_item.id > 0]
        library_results = [item.library_item for item in results]
        items_with_artwork = [(item.library_item, item.artwork) for item in results]
        search_type = str(lookup_response.search_type or "none")
        song_not_found = bool(lookup_response.song_not_found)
        found_on_compilation = bool(lookup_response.found_on_compilation)
        context = lookup_response.context_message

        # #256: the filter above mutates what the caller receives; the four signals
        # just read off describe what LML sent. When filtering empties the list they
        # contradict each other — a DJ reads `Found "<song>" by <artist> on:` with
        # nothing underneath, which parses as a broken client rather than "we don't
        # shelve this". Reconcile against what is actually being delivered.
        #
        # Gated on *this filter* having emptied the list, not merely on the list being
        # empty. LML already reconciles its own signals, and an empty response it
        # produced on its own is not ours to reinterpret: a genuine artist-not-in-
        # library miss deliberately carries no context message, and a shed response
        # (`degraded=true`) means "we couldn't finish the search", which must never be
        # laundered into the definitive "WXYC doesn't have it" this branch asserts.
        # Both arrive with nothing to strip, so requiring a strip excludes them.
        #
        # Only when the list *empties*, too. A surviving shelved row means LML's
        # verdict still describes something the caller is receiving. Once
        # WXYC/library-metadata-lookup#1184 lands that is sound rather than merely
        # conservative — LML will return found_on_compilation=False whenever the only
        # row carrying the track is row-less, so a True arriving alongside shelved rows
        # means a shelved row carries it. Until then it is the conservative read, and
        # correct either way.
        #
        # `search_type` is deliberately untouched — it is provenance ("which strategy
        # ran"), not a claim about the rows, and the CLI's `Strategy:` line should
        # keep reporting the real one.
        stripped_rowless = received_count > len(results)
        if stripped_rowless and not library_results:
            found_on_compilation = False
            song_not_found = True
            context = _not_in_library_context(parsed, typed_artist)

        # Prefer the lookup service's cache stats over local counters,
        # which stay at 0 since all Discogs/cache work is delegated.
        # wxyc-shared tightened LookupResponse.cache_stats from a free-form
        # object to the structured CacheStats model, so a parsed response
        # carries a CacheStats here; flatten it back to a plain dict for the
        # UnifiedResponse wire shape (and tolerate a raw dict defensively).
        stats = lookup_response.cache_stats
        if stats:
            cache_stats_override = stats if isinstance(stats, dict) else stats.model_dump()

    with telemetry.track_step("slack_post"):
        if not request.skip_slack:
            telemetry.record_api_call("slack")
            if lookup_failure is not None:
                await _post_degraded_to_slack(
                    slack_service,
                    request.message,
                    parsed=parsed,
                    note="Search unavailable",
                    fingerprint=x_device_fingerprint,
                )
            else:
                await post_results_to_slack(
                    slack_service,
                    request.message,
                    parsed,
                    items_with_artwork,
                    context,
                    fingerprint=x_device_fingerprint,
                )

    # Extract main artwork from first result
    artwork = (
        next((art for _, art in items_with_artwork if art), None) if items_with_artwork else None
    )

    # Send telemetry. degraded_mode priority: search > ban_check. Search is
    # more user-visible (no library results) so it wins on the single field;
    # ban_check_degraded rides on its own dedicated property so operators can
    # see both signals in PostHog.
    degraded_mode = DEGRADED_SEARCH if lookup_failure is not None else None
    if degraded_mode is None and ban_check_degraded:
        degraded_mode = DEGRADED_BAN_CHECK
    if posthog_client:
        properties: dict = {
            "results_count": len(library_results),
            "search_type": search_type,
            "had_artist": bool(parsed.artist),
            "had_album": bool(parsed.album),
            "had_song": bool(parsed.song),
            "is_request": parsed.is_request,
            "message_type": parsed.message_type.value if parsed.message_type else None,
        }
        properties.update(
            _caller_properties(user_agent, x_device_fingerprint, normalized_fingerprint)
        )
        # Normalized, and full-length on purpose -- see the fingerprint comment
        # on the parsing-degraded emit above for both rationales.
        if normalized_fingerprint:
            properties["fingerprint"] = normalized_fingerprint
        if degraded_mode:
            properties["degraded_mode"] = degraded_mode
            if lookup_failure is not None:
                properties["degraded_reason"] = type(lookup_failure).__name__
        if ban_check_degraded:
            # Always emit the ban_check signal independently so it surfaces
            # even when a more severe degraded_mode (search) is also set.
            properties["ban_check_degraded"] = True
        telemetry.send_to_posthog(posthog_client, properties)

    _emit_server_timing_header(
        http_response,
        telemetry,
        enabled=settings.enable_server_timing,
        lml_server_timing=lml_server_timing,
    )
    return UnifiedResponse(
        parsed=parsed,
        artwork=artwork,
        library_results=library_results,
        result_artworks=[art for _, art in items_with_artwork],
        search_type=search_type,
        song_not_found=song_not_found,
        found_on_compilation=found_on_compilation,
        context_message=context,
        cache_stats=cache_stats_override or get_cache_stats(),
        degraded_mode=degraded_mode,
    )
