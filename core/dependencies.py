"""FastAPI dependency injection providers."""

from __future__ import annotations

import hmac
import logging
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import Depends, Header, HTTPException, Request
from groq import AsyncGroq
from wxyc_fastapi.http import async_singleton
from wxyc_fastapi.observability import get_posthog_client as _shared_posthog_client

from config.settings import Settings, get_settings
from core.exceptions import ServiceInitializationError, SlackPostError
from services.ban_admin_client import BanAdminClient
from services.ban_check_client import BanCheckClient
from services.lookup_client import LookupServiceClient
from services.moderator_client import ModeratorClient
from services.quarantine_bucket import QuarantineBucket, quarantine_bucket
from services.slack_signature import verify_slack_signature

if TYPE_CHECKING:
    from posthog import Posthog

logger = logging.getLogger(__name__)

_slack_webhook_url: str | None = None

#: Per-call timeout for ``views.open`` (request-o-matic#240).
#:
#: The shared ``httpx.AsyncClient`` is built with ``timeout=30.0``, ten times
#: the ~3 second window a Slack ``trigger_id`` stays valid for. No
#: ``views.open`` response arriving after the ``trigger_id`` expires can be
#: acted on, so the remaining 27 seconds cannot succeed -- they only delay the
#: error the caller is going to get anyway. Bounding the call converts a
#: guaranteed-useless wait into a prompt failure.
#:
#: **Phases are named explicitly because a bare float is not a call deadline.**
#: ``httpx.Timeout(1.0)`` sets connect/read/write/pool to 1.0s *each*, applied
#: independently, so the real ceiling is their sum -- a "1.0s" bound whose
#: worst case is 4s, which is outside the window it exists to fit inside.
#: Naming the phases makes :data:`SLACK_VIEW_OPEN_BUDGET_SECONDS` below the
#: honest ceiling, and it is that sum the tests assert.
#:
#: ``connect`` gets the largest share because it is the normal case rather
#: than the tail: ban clicks are minutes apart and httpx expires keepalive
#: connections after 5s, so essentially every ``views.open`` pays a fresh
#: TCP+TLS handshake.
#:
#: This applies to *every* caller, including the ban modal that shipped before
#: it existed, and that is deliberate rather than an accidental behavior change.
SLACK_VIEW_OPEN_TIMEOUT = httpx.Timeout(connect=0.4, read=0.6, write=0.1, pool=0.1)

#: The worst-case wall clock of :data:`SLACK_VIEW_OPEN_TIMEOUT` -- the sum of
#: its phases, since httpx applies each independently. This is the number that
#: has to fit inside a Slack deadline, so it is the number that gets asserted.
SLACK_VIEW_OPEN_BUDGET_SECONDS = 1.2


async def _make_http_client() -> httpx.AsyncClient:
    """Construct the shared httpx.AsyncClient used across rom services."""
    return httpx.AsyncClient(timeout=30.0)


# Lazy singleton: ``async_singleton`` wraps ``_make_http_client`` with a
# double-check-lock so concurrent first-callers see one factory invocation
# (LML#241 / LML#242 — the FD-leak race the helper exists to prevent).
get_http_client, close_http_client = async_singleton(_make_http_client)


def get_groq_client(settings: Settings = Depends(get_settings)) -> AsyncGroq:
    """Get Groq client instance.

    Args:
        settings: Application settings

    Returns:
        AsyncGroq: Async Groq client instance

    Raises:
        ServiceInitializationError: If Groq API key is not configured
    """
    if not settings.groq_api_key:
        raise ServiceInitializationError("GROQ_API_KEY not configured")
    return AsyncGroq(api_key=settings.groq_api_key, max_retries=4)


async def get_ban_check_client(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> BanCheckClient | None:
    """Get the BS ban-check client if request-line ban enforcement is enabled.

    Returns None when either the feature flag (``ENFORCE_REQUEST_BANS``) is off
    or the BS URL (``BS_CHECK_REQUEST_BAN_URL``) is unset, so the router can
    skip the check entirely without a second branch on every request.
    """
    if not settings.enforce_request_bans or not settings.bs_check_request_ban_url:
        return None
    return BanCheckClient(settings.bs_check_request_ban_url, http_client)


async def get_lookup_client(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> LookupServiceClient | None:
    """Get lookup service client if delegation is enabled.

    Args:
        settings: Application settings
        http_client: Shared HTTP client

    Returns:
        LookupServiceClient if LOOKUP_SERVICE_URL is set, None otherwise
    """
    if not settings.lookup_service_url:
        return None
    return LookupServiceClient(
        settings.lookup_service_url,
        http_client,
        api_key=settings.lml_api_key,
    )


def get_posthog_client(settings: Settings = Depends(get_settings)) -> Posthog | None:
    """Get PostHog client instance, gated on the ``ENABLE_TELEMETRY`` flag.

    The shared ``wxyc_fastapi`` singleton handles the missing-API-key warn-once
    behavior; this wrapper short-circuits when telemetry is disabled entirely.
    """
    if not settings.enable_telemetry:
        logger.debug("Telemetry disabled")
        return None
    return _shared_posthog_client(event_prefix="request")


async def get_slack_webhook_url(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> str | None:
    """Get Slack webhook URL from settings or Railway endpoint.

    Caches the resolved URL in a module-level variable so that
    ``get_cached_slack_webhook_url()`` can return it without re-fetching.

    Args:
        settings: Application settings
        http_client: HTTP client for fetching from Railway

    Returns:
        Optional[str]: Slack webhook URL if configured and enabled

    Raises:
        ServiceInitializationError: If fetching webhook URL fails
    """
    global _slack_webhook_url

    if not settings.enable_slack_integration:
        logger.info("Slack integration disabled")
        return None

    if settings.slack_use_bot_token:
        # Bot-token transport is active (request-o-matic#215): skip webhook
        # resolution entirely so a missing/unreachable SLACK_WEBHOOK_KEY_URL
        # can't fail /request with a 500 while a fully-configured bot
        # transport sits unused.
        return None

    # Return cached value if already resolved
    if _slack_webhook_url is not None:
        return _slack_webhook_url

    # Check for webhook URL in settings
    if settings.slack_webhook_url:
        logger.info("Using Slack webhook URL from environment")
        _slack_webhook_url = settings.slack_webhook_url
        return _slack_webhook_url

    # Fetch from Railway endpoint
    try:
        response = await http_client.get(settings.slack_webhook_key_url)
        response.raise_for_status()
        webhook_key = response.text.strip()
        webhook_url = f"https://hooks.slack.com/services/{webhook_key}"
        logger.info("Slack webhook URL configured from Railway")
        _slack_webhook_url = webhook_url
        return _slack_webhook_url
    except Exception as e:
        logger.error(f"Failed to fetch Slack webhook key: {e}")
        raise ServiceInitializationError(f"Failed to fetch Slack webhook key: {e}") from e


def get_cached_slack_webhook_url() -> str | None:
    """Return the already-resolved Slack webhook URL, or None.

    This avoids re-fetching from Railway on every health check.
    The URL is set the first time ``get_slack_webhook_url()`` resolves it.
    """
    return _slack_webhook_url


async def get_slack_bot_config(
    settings: Settings = Depends(get_settings),
) -> tuple[str, str] | None:
    """Resolve the bot-token Slack transport config (request-o-matic#215).

    Gated on both ``enable_slack_integration`` and ``slack_use_bot_token`` so it
    behaves identically to ``get_slack_webhook_url`` under those flags. Returns
    None (rather than raising) when the flag is on but ``slack_bot_token`` /
    ``slack_channel_id`` aren't both set, so the caller fails closed instead of
    posting with a blank channel.
    """
    if not settings.enable_slack_integration or not settings.slack_use_bot_token:
        return None
    if not settings.slack_bot_token or not settings.slack_channel_id:
        logger.error("SLACK_USE_BOT_TOKEN is set but SLACK_BOT_TOKEN/SLACK_CHANNEL_ID is missing")
        return None
    return settings.slack_bot_token, settings.slack_channel_id


class SlackService:
    """Service for posting messages to Slack.

    Two mutually exclusive transports, selected by which arguments are
    supplied: the legacy incoming webhook (``webhook_url``) or bot-token
    ``chat.postMessage`` (``bot_token`` + ``channel_id``, request-o-matic#215).
    """

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        webhook_url: str | None = None,
        bot_token: str | None = None,
        channel_id: str | None = None,
    ):
        self.http_client = http_client
        self.webhook_url = webhook_url
        self.bot_token = bot_token
        self.channel_id = channel_id

    async def post_blocks(
        self,
        blocks: list[dict],
        metadata: dict[str, Any] | None = None,
        *,
        channel: str | None = None,
        thread_ts: str | None = None,
    ) -> str | None:
        """Post message blocks to Slack.

        Args:
            blocks: Slack message blocks
            metadata: Optional ``chat.postMessage`` metadata envelope
                (request-o-matic#209), e.g. the requester's device fingerprint.
                This is a bot-token-only parameter -- incoming webhooks do not
                support it, so it is silently ignored on that transport rather
                than sent (Slack would ignore it anyway, but skipping it here
                keeps the contract explicit).
            channel: Optional channel override (request-o-matic#290). When
                None, posts to ``self.channel_id`` as before.
            thread_ts: Optional parent message ``ts`` (request-o-matic#290).
                When set, the post lands as a threaded reply under it.

        Both ``channel`` and ``thread_ts`` are bot-token-only, unlike
        ``metadata`` -- dropping a channel override would misdeliver the
        message to the wrong audience, so the webhook transport refuses
        rather than silently ignoring them.

        Returns:
            The posted message's ``ts`` when using the bot-token transport,
            otherwise None (the incoming webhook has no message handle).

        Raises:
            httpx.HTTPError: If the HTTP request itself fails.
            SlackPostError: If the bot-token transport returns
                ``{"ok": false}`` (a 200 that Slack still reports as a
                failure -- ``chat.postMessage`` does not use HTTP status
                codes for API-level errors), or if ``channel``/``thread_ts``
                is passed on the webhook-only transport.
        """
        if self.bot_token is not None:
            return await self._post_via_bot_token(
                blocks, metadata, channel=channel, thread_ts=thread_ts
            )

        if self.webhook_url is None:
            raise SlackPostError("SlackService has neither a webhook_url nor a bot_token")
        if channel is not None:
            raise SlackPostError("SlackService webhook transport does not support channel")
        if thread_ts is not None:
            raise SlackPostError("SlackService webhook transport does not support thread_ts")
        response = await self.http_client.post(self.webhook_url, json={"blocks": blocks})
        response.raise_for_status()
        logger.info("Posted to Slack successfully")
        return None

    async def _post_via_bot_token(
        self,
        blocks: list[dict],
        metadata: dict[str, Any] | None = None,
        *,
        channel: str | None = None,
        thread_ts: str | None = None,
    ) -> str:
        target_channel = channel if channel is not None else self.channel_id
        payload: dict[str, Any] = {
            "channel": target_channel,
            "blocks": blocks,
            # Slack unfurls app-posted links by default (`unfurl_media` is on),
            # and a request post links out to Discogs, WXYC, and a streaming
            # preview -- so going live with this transport grew a stack of
            # preview cards, album art and an embedded player included, under
            # every post. Incoming webhooks never unfurled, so suppressing it
            # here is what keeps the two transports rendering the same thing
            # from the same blocks.
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if metadata is not None:
            payload["metadata"] = metadata
        if thread_ts is not None:
            payload["thread_ts"] = thread_ts
        response = await self.http_client.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise self._api_error("chat.postMessage", data, channel=target_channel)
        logger.info("Posted to Slack successfully")
        ts: str = data["ts"]
        return ts

    def _api_error(
        self, method: str, data: dict[str, Any], *, channel: str | None = None
    ) -> SlackPostError:
        """Build a SlackPostError for a ``{"ok": false}`` API response.

        ``not_in_channel`` gets a distinguishable message naming the channel --
        the bot has ``chat:write`` but not ``chat:write.public``, so any
        channel it hasn't been ``/invite``d into fails every write silently
        indistinguishable from an outage otherwise.
        """
        error = data.get("error", "unknown_error")
        if error == "not_in_channel" and channel is not None:
            return SlackPostError(
                f"Slack {method} failed: not_in_channel "
                f"(bot is not a member of channel {channel}; invite it with /invite)"
            )
        return SlackPostError(f"Slack {method} failed: {error}")

    async def open_view(
        self,
        *,
        trigger_id: str,
        view: dict[str, Any],
        timeout: httpx.Timeout | float = SLACK_VIEW_OPEN_TIMEOUT,
    ) -> None:
        """Open a modal via ``views.open`` (request-o-matic#152).

        Args:
            trigger_id: From the block_actions interaction payload that
                triggered the click. Valid for ~3 seconds; call this
                immediately after receiving it.
            view: The modal's view payload (``type: "modal"`` and friends).
            timeout: Per-call timeout. Defaults to
                :data:`SLACK_VIEW_OPEN_TIMEOUT`, whose phases are named rather
                than collapsed into one float -- see that constant for why a
                bare float would not bound this call at all, and why the bound
                applies to every caller.

        Raises:
            SlackPostError: If ``views.open`` returns ``{"ok": false}``, e.g.
                ``expired_trigger_id``.
        """
        response = await self.http_client.post(
            "https://slack.com/api/views.open",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            json={"trigger_id": trigger_id, "view": view},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise self._api_error("views.open", data)
        logger.info("Opened Slack view successfully")

    async def update_message(self, *, channel: str, ts: str, blocks: list[dict]) -> None:
        """Edit an existing message via ``chat.update`` (request-o-matic#152).

        Used to append the "banned by @dj -- reason" footer to the original
        request post once a ban completes.

        Raises:
            SlackPostError: If ``chat.update`` returns ``{"ok": false}``.
        """
        response = await self.http_client.post(
            "https://slack.com/api/chat.update",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            json={
                "channel": channel,
                "ts": ts,
                "blocks": blocks,
                # The footer edit re-sends the original blocks, links and all;
                # without this the edit could re-add the preview cards
                # _post_via_bot_token just suppressed.
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise self._api_error("chat.update", data, channel=channel)
        logger.info("Updated Slack message successfully")

    async def delete_message(self, *, channel: str, ts: str) -> None:
        """Delete a message via ``chat.delete`` (request-o-matic#290).

        Structurally identical to ``update_message`` minus the unfurl
        suppression, which ``chat.delete`` has no use for. Only needs
        ``chat:write`` for the bot's own posts, which the app already holds.

        Raises:
            SlackPostError: If ``chat.delete`` returns ``{"ok": false}``.
        """
        response = await self.http_client.post(
            "https://slack.com/api/chat.delete",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            json={"channel": channel, "ts": ts},
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise self._api_error("chat.delete", data, channel=channel)
        logger.info("Deleted Slack message successfully")

    async def post_ephemeral(self, *, channel: str, user: str, text: str) -> None:
        """Post an ephemeral confirmation via ``chat.postEphemeral`` (request-o-matic#152).

        Visible only to ``user`` -- used for both the ban-success ack and the
        unauthorized-clicker refusal.

        Raises:
            SlackPostError: If ``chat.postEphemeral`` returns ``{"ok": false}``.
        """
        response = await self.http_client.post(
            "https://slack.com/api/chat.postEphemeral",
            headers={"Authorization": f"Bearer {self.bot_token}"},
            json={"channel": channel, "user": user, "text": text},
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise self._api_error("chat.postEphemeral", data, channel=channel)
        logger.info("Posted ephemeral Slack message successfully")


async def get_slack_service(
    settings: Settings = Depends(get_settings),
    webhook_url: str | None = Depends(get_slack_webhook_url),
    bot_config: tuple[str, str] | None = Depends(get_slack_bot_config),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> SlackService | None:
    """Get Slack service instance.

    Args:
        settings: Application settings (selects the transport)
        webhook_url: Slack webhook URL (legacy transport)
        bot_config: (bot_token, channel_id) pair (request-o-matic#215 transport)
        http_client: HTTP client

    Returns:
        Optional[SlackService]: Slack service if enabled, None otherwise
    """
    if settings.slack_use_bot_token:
        if bot_config is None:
            return None
        bot_token, channel_id = bot_config
        return SlackService(http_client, bot_token=bot_token, channel_id=channel_id)

    if webhook_url is None:
        return None
    return SlackService(http_client, webhook_url=webhook_url)


def require_admin_token(
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(None),
) -> None:
    """Validate ``Authorization: Bearer <ADMIN_TOKEN>`` for admin endpoints.

    Mirrors LML's ``routers/admin.py:_validate_auth`` so operators don't need
    to learn two different bearer-token shapes between services. Status codes:

    * ``ADMIN_TOKEN`` unset on the server -> 403 (fail-closed; the operator
      should hear "disabled", not "you sent the wrong token").
    * No ``Authorization`` header -> 401.
    * Malformed scheme or wrong token -> 403.
    * Correct bearer -> pass.
    """
    if not settings.admin_token:
        raise HTTPException(
            status_code=403,
            detail="Admin endpoint disabled (no ADMIN_TOKEN set)",
        )

    if not authorization:
        raise HTTPException(status_code=401, detail="Missing authorization")

    parts = authorization.strip().split(None, 1)
    # Encode to bytes so non-ASCII bearer values (which CPython's
    # hmac.compare_digest rejects with TypeError on str) compare safely
    # rather than escaping as an unhandled 500.
    if (
        len(parts) != 2
        or parts[0].lower() != "bearer"
        or not hmac.compare_digest(parts[1].encode("utf-8"), settings.admin_token.encode("utf-8"))
    ):
        raise HTTPException(status_code=403, detail="Invalid token")


#: Detail string for an unwired ban-admin upstream. Single-sourced so the
#: raising and optional providers below cannot drift, and so the 503 the
#: interactivity router raises from inside its ban paths is byte-identical to
#: the one the dependency used to raise for it.
BAN_ADMIN_UNCONFIGURED_DETAIL = (
    "Ban admin upstream not configured: set BS_INTERNAL_BANS_URL and BS_INTERNAL_KEY"
)


def _build_ban_admin_client(
    settings: Settings, http_client: httpx.AsyncClient
) -> BanAdminClient | None:
    """Construct a BanAdminClient, or None when either variable is unset."""
    if not settings.bs_internal_bans_url or not settings.bs_internal_key:
        return None
    return BanAdminClient(
        settings.bs_internal_bans_url,
        http_client,
        internal_key=settings.bs_internal_key,
    )


async def get_ban_admin_client(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> BanAdminClient:
    """Build a :class:`BanAdminClient` from settings, or 503 if misconfigured.

    Both ``BS_INTERNAL_BANS_URL`` and ``BS_INTERNAL_KEY`` are required to talk
    to Backend-Service. Surfacing the misconfiguration as 503 (not 500) tells
    operators "the upstream isn't wired" rather than implying a bug in the
    request they sent.

    ``/admin/bans`` wants exactly this: the whole request *is* the upstream
    call, so there is nothing useful to do without a client. Callers that serve
    more than bans want :func:`get_optional_ban_admin_client`.
    """
    client = _build_ban_admin_client(settings, http_client)
    if client is None:
        raise HTTPException(status_code=503, detail=BAN_ADMIN_UNCONFIGURED_DETAIL)
    return client


async def get_optional_ban_admin_client(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> BanAdminClient | None:
    """Same client, but None instead of 503 when unconfigured.

    Exists for ``POST /slack/interactivity``, which is the Slack app's single
    interactivity Request URL and therefore cannot assume every callback
    reaching it is a ban. FastAPI resolves handler-parameter dependencies
    before the handler dispatches on interaction type and ``callback_id``, so
    declaring the raising variant there makes *every* interaction the app ever
    grows fail with a 503 naming two ban-related environment variables it may
    never touch.

    The 503 isn't discarded -- it moves to the ban paths, where the client is
    actually used, so a deploy missing ``BS_INTERNAL_BANS_URL`` still refuses
    bans at exactly the same two moments it did before. Only its blast radius
    changes.
    """
    return _build_ban_admin_client(settings, http_client)


async def get_moderator_client(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> ModeratorClient | None:
    """Build a :class:`ModeratorClient`, or None when the upstream is unwired.

    **Deliberately not its sibling's posture.** ``get_ban_admin_client`` raises
    503 when unconfigured, which is right for ``/admin/bans`` where the whole
    request *is* the upstream call. It is wrong here: this client is resolved
    on the ban-button authorization path (#240), so a 503 would take the ban
    button down along with the roster it was only trying to read.

    Returning None instead matches ``get_slack_interactivity_service``'s
    optional-dependency shape, and leaves each caller to decide what an absent
    roster means for it -- which differs by caller, and is the reason this is
    not a judgement the provider should be making.
    """
    if not settings.bs_internal_moderators_url or not settings.bs_internal_key:
        return None
    return ModeratorClient(
        settings.bs_internal_moderators_url,
        http_client,
        internal_key=settings.bs_internal_key,
    )


async def verify_slack_request(
    request: Request,
    settings: Settings = Depends(get_settings),
    x_slack_request_timestamp: str | None = Header(default=None),
    x_slack_signature: str | None = Header(default=None),
) -> None:
    """Reject anything without a valid Slack signature, before any other
    dependency can observe the request.

    Wired as a route-level ``dependencies=[...]`` entry rather than a handler
    parameter: FastAPI inserts those at the front of the dependency list, so
    this is guaranteed to resolve before any handler-parameter dependency,
    whatever those turn out to be.

    The hazard is not hypothetical, but it *is* currently latent: every
    provider these routes declare returns rather than raises, so no unsigned
    request can presently be answered with anything but a 401. Wiring it here
    is what keeps that true when a future dependency does raise -- which is why
    the regression test injects a deliberately-raising dependency instead of
    relying on today's providers to supply the hazard. Left as a handler
    parameter, such a dependency would hand an unauthenticated caller the
    deployment's configuration state, contradicting the 401 these routes
    document.

    ``Request.body()`` caches the bytes it reads, so the handler's own
    ``await request.body()`` sees the same payload rather than an exhausted
    stream.

    Lives here rather than in ``routers/slack_interactivity.py`` (its original
    home) because a second Slack router needs it too (#240), and a router
    importing a sibling router is the wrong direction of coupling. The
    interactivity router re-exports it -- same object, new home -- because
    ``dependency_overrides`` keys on identity.
    """
    if not verify_slack_signature(
        settings.slack_signing_secret,
        timestamp=x_slack_request_timestamp,
        body=await request.body(),
        signature=x_slack_signature,
    ):
        raise HTTPException(status_code=401, detail="Invalid Slack signature")


async def get_slack_interactivity_service(
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
) -> SlackService | None:
    """Bot-token-only SlackService for Slack callbacks.

    Independent of ``SLACK_USE_BOT_TOKEN`` / ``ENABLE_SLACK_INTEGRATION``:
    ``views.open``, ``chat.update``, and ``chat.postEphemeral`` are Web API
    methods with no incoming-webhook equivalent, so this resolves off
    ``SLACK_BOT_TOKEN`` alone rather than reusing ``get_slack_service``'s
    webhook/bot-token transport selection for ``POST /request``.

    Moved here from ``routers/slack_interactivity.py`` alongside
    :func:`verify_slack_request`, and re-exported there for the same
    identity-keyed ``dependency_overrides`` reason.
    """
    if not settings.slack_bot_token:
        return None
    return SlackService(http_client, bot_token=settings.slack_bot_token)


def get_quarantine_bucket() -> QuarantineBucket:
    """Process-wide quarantine rate limit (request-o-matic#292).

    Keyed by user id for a user-level ban, by fingerprint otherwise.

    A provider rather than a bare import so tests can override it with a fresh bucket.
    """
    return quarantine_bucket
