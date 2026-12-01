"""Router tests for quarantining a banned listener's message (WXYC/request-o-matic#292).

A banned caller still gets exactly the shadow-ban 403 (no public Slack post, no Groq, no LML);
the raw message additionally goes to the private moderators channel over the Web API, capped
at three posts per hour per account (user-level ban) or fingerprint, with the overflow collapsed into one edited counter.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config.settings import Settings, get_settings
from core.dependencies import (
    get_ban_check_client,
    get_groq_client,
    get_lookup_client,
    get_posthog_client,
    get_quarantine_bucket,
    get_slack_interactivity_service,
    get_slack_service,
)
from core.exceptions import SlackPostError
from routers.request import _quarantine_banned_message, router
from services.ban_check_client import BanCheckClient, BanCheckResult
from services.quarantine_bucket import QUARANTINE_SLACK_COOLDOWN_SECONDS, QuarantineBucket

FINGERPRINT = "11111111-1111-4111-8111-111111111111"
OTHER_FINGERPRINT = "22222222-2222-4222-8222-222222222222"
MESSAGE = "i know where you live, juana molina"
HEADERS = {"X-Device-Fingerprint": FINGERPRINT}
SLACK_SECTION_LIMIT = 3000
_SLACK_REQUEST = httpx.Request("POST", "https://slack.com/api/chat.postMessage")


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _user_banned() -> BanCheckResult:
    return BanCheckResult(
        banned=True, user_id="u-1", fingerprint=None, ban_reason="Spam", ban_source="user"
    )


def _banned(fingerprint: str = FINGERPRINT) -> BanCheckResult:
    return BanCheckResult(
        banned=True,
        user_id=None,
        fingerprint=fingerprint,
        ban_reason="Repeated abuse",
        ban_source="fingerprint",
    )


@pytest.fixture
def public_slack():
    svc = AsyncMock()
    svc.post_blocks = AsyncMock()
    return svc


@pytest.fixture
def mod_slack():
    svc = AsyncMock()
    svc.post_blocks = AsyncMock(side_effect=[f"170000.00{i}" for i in range(1, 10)])
    return svc


@pytest.fixture
def lookup_client():
    return AsyncMock()


@pytest.fixture
def posthog():
    return Mock()


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def bucket(clock):
    return QuarantineBucket(now=clock)


@pytest.fixture
def make_app(public_slack, mod_slack, lookup_client, posthog, bucket):
    def _make(
        *,
        mod_channel: str | None = "C_MODS",
        interactivity_slack=mod_slack,
        ban_result: BanCheckResult | None = None,
    ) -> FastAPI:
        ban_client = AsyncMock(spec=BanCheckClient)
        ban_client.check.return_value = ban_result or _banned()
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_groq_client] = lambda: Mock()
        app.dependency_overrides[get_slack_service] = lambda: public_slack
        app.dependency_overrides[get_slack_interactivity_service] = lambda: interactivity_slack
        app.dependency_overrides[get_posthog_client] = lambda: posthog
        app.dependency_overrides[get_lookup_client] = lambda: lookup_client
        app.dependency_overrides[get_ban_check_client] = lambda: ban_client
        app.dependency_overrides[get_quarantine_bucket] = lambda: bucket
        app.dependency_overrides[get_settings] = lambda: Settings(
            groq_api_key="k", slack_mod_channel_id=mod_channel
        )
        return app

    return _make


async def _send(app: FastAPI, headers: dict[str, str] = HEADERS, message: str = MESSAGE):
    with patch("routers.request.parse_request", new_callable=AsyncMock) as parse:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.post("/api/v1/request", json={"message": message}, headers=headers)
    return response, parse


def _blocked_properties(posthog: Mock) -> dict[str, Any]:
    calls = [c for c in posthog.capture.call_args_list if c.kwargs["event"] == "request_blocked"]
    assert len(calls) == 1
    properties: dict[str, Any] = calls[0].kwargs["properties"]
    return properties


class TestQuarantinePost:
    @pytest.mark.asyncio
    async def test_posts_raw_message_to_mod_channel_with_fingerprint_in_metadata(
        self, make_app, mod_slack
    ):
        response, _ = await _send(make_app())

        assert response.status_code == 403
        assert response.json() == {"detail": "Request blocked"}
        mod_slack.post_blocks.assert_awaited_once()
        args, kwargs = mod_slack.post_blocks.call_args
        blocks = args[0]
        assert kwargs["channel"] == "C_MODS"
        assert kwargs["metadata"]["event_payload"]["fingerprint"] == FINGERPRINT
        assert MESSAGE in blocks[0]["text"]["text"]

    @pytest.mark.asyncio
    async def test_shadow_ban_preserved(self, make_app, public_slack, lookup_client):
        response, parse = await _send(make_app())

        assert response.status_code == 403
        public_slack.post_blocks.assert_not_awaited()
        parse.assert_not_awaited()
        lookup_client.lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fingerprint_is_never_rendered(self, make_app, mod_slack):
        await _send(make_app())

        blocks = mod_slack.post_blocks.call_args.args[0]
        assert FINGERPRINT not in json.dumps(blocks)

    @pytest.mark.asyncio
    async def test_context_line_shows_reason_and_source_but_no_date(self, make_app, mod_slack):
        await _send(make_app())

        context = mod_slack.post_blocks.call_args.args[0][-1]["elements"][0]["text"]
        assert "Quarantined" in context
        assert "reason: Repeated abuse" in context
        assert "source: fingerprint" in context
        assert "banned " not in context

    @pytest.mark.asyncio
    async def test_context_line_omits_absent_reason_and_source(self, make_app, mod_slack):
        ban = BanCheckResult(
            banned=True, user_id=None, fingerprint=FINGERPRINT, ban_reason=None, ban_source=None
        )
        await _send(make_app(ban_result=ban))

        context = mod_slack.post_blocks.call_args.args[0][-1]["elements"][0]["text"]
        assert "None" not in context
        assert "reason" not in context

    @pytest.mark.asyncio
    async def test_metadata_carries_request_fingerprint_when_ban_echo_has_none(
        self, make_app, mod_slack
    ):
        """A user-level ban echoes no fingerprint; the caller's own header still rides along."""
        ban = BanCheckResult(
            banned=True, user_id="u-1", fingerprint=None, ban_reason="Spam", ban_source="user"
        )
        response, _ = await _send(make_app(ban_result=ban))

        assert response.status_code == 403
        kwargs = mod_slack.post_blocks.call_args.kwargs
        assert kwargs["metadata"]["event_payload"]["fingerprint"] == FINGERPRINT

    @pytest.mark.asyncio
    async def test_unset_channel_no_ops(self, make_app, public_slack, mod_slack):
        response, _ = await _send(make_app(mod_channel=None))

        assert response.status_code == 403
        mod_slack.post_blocks.assert_not_awaited()
        public_slack.post_blocks.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_bot_token_no_ops(self, make_app, public_slack):
        response, _ = await _send(make_app(interactivity_slack=None))

        assert response.status_code == 403
        public_slack.post_blocks.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_slack_failure_still_returns_403(self, make_app, mod_slack):
        mod_slack.post_blocks.side_effect = SlackPostError("not_in_channel")

        response, _ = await _send(make_app())

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_unexpected_exception_still_returns_403(self, make_app, mod_slack):
        mod_slack.post_blocks.side_effect = RuntimeError("boom")

        response, _ = await _send(make_app())

        assert response.status_code == 403


class TestQuarantineRateLimit:
    @pytest.mark.asyncio
    async def test_fourth_message_edits_counter_instead_of_posting(self, make_app, mod_slack):
        app = make_app()
        for _ in range(4):
            response, _ = await _send(app)
            assert response.status_code == 403

        assert mod_slack.post_blocks.await_count == 3
        mod_slack.update_message.assert_awaited_once()
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["channel"] == "C_MODS"
        assert kwargs["ts"] == "170000.003"
        blocks = kwargs["blocks"]
        assert blocks[-1]["elements"][-1]["text"].endswith("and 1 more this hour")
        assert MESSAGE in blocks[0]["text"]["text"]

    @pytest.mark.asyncio
    async def test_fifth_message_replaces_the_counter_line(self, make_app, mod_slack, clock):
        app = make_app()
        for _ in range(4):
            await _send(app)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)

        assert mod_slack.post_blocks.await_count == 3
        assert mod_slack.update_message.await_count == 2
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.003"
        blocks = kwargs["blocks"]
        assert blocks[-1]["elements"][-1]["text"].endswith("and 2 more this hour")
        assert sum("more this hour" in json.dumps(b) for b in blocks) == 1

    @pytest.mark.asyncio
    async def test_other_fingerprint_unaffected(self, make_app, mod_slack):
        app = make_app()
        for _ in range(4):
            await _send(app)
        mod_slack.post_blocks.reset_mock()
        mod_slack.post_blocks.side_effect = ["1.0"]

        app.dependency_overrides[get_ban_check_client] = lambda: Mock(
            check=AsyncMock(return_value=_banned(OTHER_FINGERPRINT))
        )
        await _send(app, headers={"X-Device-Fingerprint": OTHER_FINGERPRINT})

        mod_slack.post_blocks.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_counter_edit_failure_still_returns_403(self, make_app, mod_slack):
        mod_slack.update_message.side_effect = SlackPostError("message_not_found")
        app = make_app()
        for _ in range(3):
            await _send(app)

        response, _ = await _send(app)

        assert response.status_code == 403


class TestQuarantineTelemetry:
    @pytest.mark.asyncio
    async def test_quarantined_true_when_posted(self, make_app, posthog):
        await _send(make_app())

        props = _blocked_properties(posthog)
        assert props["quarantined"] is True
        assert props["ban_reason"] == "Repeated abuse"

    @pytest.mark.asyncio
    async def test_quarantined_false_when_channel_unset(self, make_app, posthog):
        await _send(make_app(mod_channel=None))

        assert _blocked_properties(posthog)["quarantined"] is False

    @pytest.mark.asyncio
    async def test_quarantined_false_when_slack_raises(self, make_app, mod_slack, posthog):
        mod_slack.post_blocks.side_effect = SlackPostError("not_in_channel")

        await _send(make_app())

        assert _blocked_properties(posthog)["quarantined"] is False

    @pytest.mark.asyncio
    async def test_quarantined_false_when_suppressed(self, make_app, posthog):
        app = make_app()
        for _ in range(3):
            await _send(app)
        posthog.reset_mock()

        await _send(app)

        assert _blocked_properties(posthog)["quarantined"] is False

    @pytest.mark.asyncio
    async def test_only_request_blocked_event_is_captured(self, make_app, posthog):
        await _send(make_app())

        assert [c.kwargs["event"] for c in posthog.capture.call_args_list] == ["request_blocked"]


class TestQuarantineHardening:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            "<!channel> play stereolab",
            "<!here> now",
            "<!everyone>",
            "hey <@U012ABCDEF>",
            "<#C012ABCDEF>",
            "<https://evil.example|wxyc.org>",
            "<!subteam^S012ABCDEF>",
        ],
    )
    async def test_slack_control_sequences_render_inert(self, make_app, mod_slack, payload):
        await _send(make_app(), message=payload)

        text = mod_slack.post_blocks.call_args.args[0][0]["text"]["text"]
        assert "<" not in text and ">" not in text
        assert "&lt;" in text and "&gt;" in text

    @pytest.mark.asyncio
    async def test_ampersand_is_escaped_so_entities_stay_literal(self, make_app, mod_slack):
        """``&`` goes first, so a listener's literal ``&lt;`` cannot decode into ``<``."""
        await _send(make_app(), message="Duke Ellington &amp; John Coltrane &lt;3")

        text = mod_slack.post_blocks.call_args.args[0][0]["text"]["text"]
        assert "Duke Ellington &amp;amp; John Coltrane &amp;lt;3" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message",
        ["x" * 5000, "<" * 5000, "a&" * 2500],
        ids=["plain_5000", "angle_5000_escapes_to_20000", "amp_pairs_5000"],
    )
    async def test_long_message_is_truncated_under_the_section_limit(
        self, make_app, mod_slack, message
    ):
        response, _ = await _send(make_app(), message=message)

        assert response.status_code == 403
        text = mod_slack.post_blocks.call_args.args[0][0]["text"]["text"]
        assert len(text) <= SLACK_SECTION_LIMIT
        body = text.strip("*")
        assert body.endswith("…")
        # Truncation never splits an escape entity into a dangling "&l" / "&am".
        assert re.search(r"&[a-z]*$", body[:-1]) is None

    @pytest.mark.asyncio
    async def test_user_ban_is_bucketed_by_user_across_rotated_fingerprints(
        self, make_app, mod_slack
    ):
        app = make_app(ban_result=_user_banned())
        for i in range(4):
            fp = f"3333333{i}-3333-4333-8333-333333333333"
            response, _ = await _send(app, headers={"X-Device-Fingerprint": fp})
            assert response.status_code == 403

        assert mod_slack.post_blocks.await_count == 3
        mod_slack.update_message.assert_awaited_once()
        last_meta = mod_slack.post_blocks.call_args.kwargs["metadata"]
        assert last_meta["event_payload"]["fingerprint"] == "33333332-3333-4333-8333-333333333333"

    @pytest.mark.asyncio
    async def test_failed_posts_give_their_slots_back(self, make_app, mod_slack, clock):
        mod_slack.post_blocks.side_effect = [SlackPostError("not_in_channel")] * 3 + [
            "1.1",
            "1.2",
            "1.3",
        ]
        app = make_app()
        for _ in range(3):
            await _send(app)
            clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS

        for _ in range(3):
            response, _ = await _send(app)
            assert response.status_code == 403
        assert mod_slack.post_blocks.await_count == 6

        await _send(app)
        assert mod_slack.post_blocks.await_count == 6
        mod_slack.update_message.assert_awaited_once()
        assert mod_slack.update_message.call_args.kwargs["ts"] == "1.3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "uncertain",
        [httpx.ReadTimeout("read timed out"), ValueError("Expecting value")],
        ids=["read_timeout", "json_decode"],
    )
    async def test_uncertain_delivery_keeps_the_slot_and_cools_down(
        self, make_app, mod_slack, clock, uncertain
    ):
        """Slack may have delivered before the client gave up, so the slot stays spent."""
        mod_slack.post_blocks.side_effect = [uncertain, "1.2", "1.3", "1.4"]
        app = make_app()
        response, _ = await _send(app)
        assert response.status_code == 403

        await _send(app)
        assert mod_slack.post_blocks.await_count == 1  # cooldown holds the retry

        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        for _ in range(3):
            response, _ = await _send(app)
            assert response.status_code == 403
        assert mod_slack.post_blocks.await_count == 3  # the uncertain post still counted
        mod_slack.update_message.assert_awaited_once()
        assert mod_slack.update_message.call_args.kwargs["ts"] == "1.3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "released"),
        [
            (SlackPostError("not_in_channel"), True),
            (httpx.ConnectError("connection refused"), True),
            (
                httpx.HTTPStatusError(
                    "429 Too Many Requests",
                    request=_SLACK_REQUEST,
                    response=httpx.Response(429, request=_SLACK_REQUEST),
                ),
                True,
            ),
            (httpx.ReadTimeout("read timed out"), False),
            (ValueError("Expecting value"), False),
            (asyncio.CancelledError(), False),
        ],
        ids=[
            "slack_refused",
            "connect_error",
            "http_429",
            "read_timeout",
            "json_decode",
            "cancelled",
        ],
    )
    async def test_failed_post_frees_its_slot_only_when_nothing_was_posted(
        self, mod_slack, bucket, error, released
    ):
        """Errors that prove nothing was posted free the slot; uncertain ones keep it spent.

        Either way the slot never looks in flight afterwards, and the key cools down.
        """
        mod_slack.post_blocks.side_effect = error
        call = _quarantine_banned_message(
            MESSAGE, _banned(), FINGERPRINT, slack=mod_slack, bucket=bucket, channel="C1"
        )
        if isinstance(error, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            assert await call is False

        posts = bucket._state[FINGERPRINT].posts
        if released:
            assert posts == []
        else:
            [slot] = posts
            assert slot.abandoned and slot.ts is None
        assert bucket.admit(FINGERPRINT) is None  # the cooldown holds the next post

    @pytest.mark.asyncio
    async def test_failed_post_holds_retries_for_the_cooldown(self, make_app, mod_slack, clock):
        mod_slack.post_blocks.side_effect = [SlackPostError("not_in_channel"), "1.1"]
        app = make_app()
        await _send(app)
        response, _ = await _send(app)

        assert response.status_code == 403
        assert mod_slack.post_blocks.await_count == 1
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)
        assert mod_slack.post_blocks.await_count == 2

    @pytest.mark.asyncio
    async def test_counter_edits_are_throttled_and_catch_up(self, make_app, mod_slack, clock):
        app = make_app()
        for _ in range(5):
            await _send(app)
        mod_slack.update_message.assert_awaited_once()

        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)

        assert mod_slack.update_message.await_count == 2
        blocks = mod_slack.update_message.call_args.kwargs["blocks"]
        assert blocks[-1]["elements"][-1]["text"].endswith("and 3 more this hour")

    @pytest.mark.asyncio
    async def test_slack_failure_logs_warning_with_slack_error(self, make_app, mod_slack, caplog):
        mod_slack.post_blocks.side_effect = SlackPostError("not_in_channel (channel=C_MODS)")

        with caplog.at_level(logging.WARNING, logger="routers.request"):
            await _send(make_app())

        records = [r for r in caplog.records if "Quarantine" in r.getMessage()]
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "not_in_channel" in records[0].getMessage()
        assert FINGERPRINT not in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_ban_reason_is_escaped_in_the_context_line(self, make_app, mod_slack):
        ban = BanCheckResult(
            banned=True,
            user_id=None,
            fingerprint=FINGERPRINT,
            ban_reason="said <!here> twice",
            ban_source="fingerprint",
        )
        await _send(make_app(ban_result=ban))

        context = mod_slack.post_blocks.call_args.args[0][-1]["elements"][0]["text"]
        assert "reason: said &lt;!here&gt; twice" in context

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["r" * 5000, "<" * 5000], ids=["plain", "escapes_4x"])
    async def test_long_ban_reason_is_truncated_under_the_context_limit(
        self, make_app, mod_slack, reason
    ):
        ban = BanCheckResult(
            banned=True,
            user_id=None,
            fingerprint=FINGERPRINT,
            ban_reason=reason,
            ban_source="fingerprint",
        )
        await _send(make_app(ban_result=ban))

        context = mod_slack.post_blocks.call_args.args[0][-1]["elements"][0]["text"]
        assert len(context) <= SLACK_SECTION_LIMIT
        assert "… · source: fingerprint" in context
        assert re.search(r"&[a-z]*…", context) is None
