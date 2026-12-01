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
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import routers.request as request_module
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
from services.quarantine_bucket import (
    QUARANTINE_SLACK_COOLDOWN_SECONDS,
    QUARANTINE_WINDOW_SECONDS,
    QuarantineBucket,
)
from services.slack import UNBAN_ACTION_ID, UNBAN_MENU_OPTION_VALUE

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


class _Sleeper:
    """The bucket's ``sleep``: every trailing-edit wait parks here until a test wakes it."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._waiting: list[asyncio.Future[None]] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiting.append(future)
        await future

    def wake(self) -> None:
        for future in self._waiting:
            if not future.done():
                future.set_result(None)
        self._waiting.clear()


async def _settle() -> None:
    """Let the background quarantine tasks run until they finish or block on a gate."""
    for _ in range(25):
        await asyncio.sleep(0)


@pytest_asyncio.fixture(autouse=True)
async def _no_leftover_quarantine_tasks():
    yield
    leftovers = list(request_module._quarantine_tasks)
    for task in leftovers:
        task.cancel()
    await asyncio.gather(*leftovers, return_exceptions=True)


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
def sleeper():
    return _Sleeper()


@pytest.fixture
def bucket(clock, sleeper):
    return QuarantineBucket(now=clock, sleep=sleeper)


@pytest.fixture
def make_app(public_slack, mod_slack, lookup_client, posthog, bucket):
    def _make(
        *,
        mod_channel: str | None = "C_MODS",
        interactivity_slack=mod_slack,
        ban_result: BanCheckResult | None = None,
        enable_slack_integration: bool = True,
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
            groq_api_key="k",
            slack_mod_channel_id=mod_channel,
            enable_slack_integration=enable_slack_integration,
        )
        return app

    return _make


async def _send(
    app: FastAPI,
    headers: dict[str, str] = HEADERS,
    message: str = MESSAGE,
    *,
    skip_slack: bool = False,
):
    """POST one request, then let the quarantine's background Slack work run."""
    body = {"message": message, "skip_slack": skip_slack}
    with patch("routers.request.parse_request", new_callable=AsyncMock) as parse:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.post("/api/v1/request", json=body, headers=headers)
    await _settle()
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

        context = mod_slack.post_blocks.call_args.args[0][1]["elements"][0]["text"]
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

        context = mod_slack.post_blocks.call_args.args[0][1]["elements"][0]["text"]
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
    async def test_quarantined_means_admitted_even_when_slack_later_fails(
        self, make_app, mod_slack, posthog
    ):
        """The post runs off the response path, so the event is captured before Slack answers."""
        mod_slack.post_blocks.side_effect = SlackPostError("not_in_channel")

        await _send(make_app())

        assert _blocked_properties(posthog)["quarantined"] is True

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
        admitted = _quarantine_banned_message(
            MESSAGE, _banned(), FINGERPRINT, slack=mod_slack, bucket=bucket, channel="C1"
        )
        assert admitted is True
        await _settle()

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

        context = mod_slack.post_blocks.call_args.args[0][1]["elements"][0]["text"]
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

        context = mod_slack.post_blocks.call_args.args[0][1]["elements"][0]["text"]
        assert len(context) <= SLACK_SECTION_LIMIT
        assert "… · source: fingerprint" in context
        assert re.search(r"&[a-z]*…", context) is None


class TestQuarantineGates:
    """The quarantine honors the kill switches the public post honors (#318 item 2)."""

    @pytest.mark.asyncio
    async def test_disabled_slack_integration_no_ops(self, make_app, mod_slack, posthog):
        response, _ = await _send(make_app(enable_slack_integration=False))

        assert response.status_code == 403
        mod_slack.post_blocks.assert_not_awaited()
        mod_slack.update_message.assert_not_awaited()
        assert _blocked_properties(posthog)["quarantined"] is False

    @pytest.mark.asyncio
    async def test_banned_caller_cannot_opt_out_with_skip_slack(self, make_app, mod_slack, posthog):
        """skip_slack is caller-controlled on a public endpoint, so a banned caller sending it
        would hide their messages from moderators. The ban branch ignores it."""
        response, _ = await _send(make_app(), skip_slack=True)

        assert response.status_code == 403
        mod_slack.post_blocks.assert_awaited_once()
        assert mod_slack.post_blocks.call_args.kwargs["channel"] == "C_MODS"
        assert _blocked_properties(posthog)["quarantined"] is True


class TestQuarantineOffTheResponsePath:
    """The listener's 403 never waits on Slack (#318 item 5)."""

    @pytest.mark.asyncio
    async def test_hung_post_does_not_delay_the_403(self, make_app, mod_slack, bucket):
        gate = asyncio.Event()

        async def hang(*_args, **_kwargs):
            await gate.wait()
            return "1.1"

        mod_slack.post_blocks.side_effect = hang
        app = make_app()
        with patch("routers.request.parse_request", new_callable=AsyncMock):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                response = await asyncio.wait_for(
                    c.post("/api/v1/request", json={"message": MESSAGE}, headers=HEADERS),
                    timeout=1.0,
                )
        assert response.status_code == 403

        await _settle()
        mod_slack.post_blocks.assert_awaited_once()
        assert bucket._state[FINGERPRINT].posts[0].ts is None  # still in flight
        gate.set()
        await _settle()
        assert bucket._state[FINGERPRINT].posts[0].ts == "1.1"

    @pytest.mark.asyncio
    async def test_background_timeout_is_logged_at_warning_without_the_url(
        self, make_app, mod_slack, caplog
    ):
        mod_slack.post_blocks.side_effect = httpx.ReadTimeout(
            "timed out: https://hooks.slack.com/services/T0/B0/SECRET"
        )

        with caplog.at_level(logging.WARNING, logger="routers.request"):
            response, _ = await _send(make_app())

        assert response.status_code == 403
        records = [r for r in caplog.records if "Quarantine" in r.getMessage()]
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "ReadTimeout" in records[0].getMessage()
        assert "SECRET" not in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_tasks_are_held_until_done(self, make_app, mod_slack):
        gate = asyncio.Event()

        async def hang(*_args, **_kwargs):
            await gate.wait()
            return "1.1"

        mod_slack.post_blocks.side_effect = hang
        await _send(make_app())
        assert len(request_module._quarantine_tasks) == 1

        gate.set()
        await _settle()
        assert request_module._quarantine_tasks == set()


def _rendered_blocks(mod_slack) -> dict[str, list[dict[str, Any]]]:
    """Each post's latest blocks as Slack would show them: the post, then every edit."""
    shown: dict[str, list[dict[str, Any]]] = {}
    posts = mod_slack.post_blocks.call_args_list
    for i, call in enumerate(posts, start=1):
        shown[f"170000.00{i}"] = call.args[0]
    for call in mod_slack.update_message.call_args_list:
        shown[call.kwargs["ts"]] = call.kwargs["blocks"]
    return shown


def _counter_lines(blocks: list[dict[str, Any]]) -> int:
    return sum("more this hour" in json.dumps(b) for b in blocks)


class TestTrailingCounterEdit:
    """A burst that ends inside the cooldown still converges (#318 item 4)."""

    @pytest.mark.asyncio
    async def test_one_trailing_edit_renders_the_final_count(
        self, make_app, mod_slack, clock, sleeper
    ):
        app = make_app()
        for _ in range(6):  # 3 posts, then 3 suppressions inside one cooldown
            await _send(app)
        assert mod_slack.update_message.await_count == 1
        assert sleeper.delays == [QUARANTINE_SLACK_COOLDOWN_SECONDS]  # one pending, not two

        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        sleeper.wake()
        await _settle()

        assert mod_slack.update_message.await_count == 2
        blocks = mod_slack.update_message.call_args.kwargs["blocks"]
        assert blocks[-1]["elements"][-1]["text"].endswith("and 3 more this hour")

    @pytest.mark.asyncio
    async def test_trailing_edit_that_wakes_early_sleeps_the_rest(
        self, make_app, mod_slack, clock, sleeper
    ):
        """``asyncio.sleep`` can return a hair before the clock the bucket reads has caught up."""
        app = make_app()
        for _ in range(6):
            await _send(app)

        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS - 0.001
        sleeper.wake()
        await _settle()
        assert mod_slack.update_message.await_count == 1
        assert sleeper.delays[-1] == pytest.approx(0.001)

        clock.t += 0.001
        sleeper.wake()
        await _settle()
        assert mod_slack.update_message.await_count == 2

    @pytest.mark.asyncio
    async def test_a_later_burst_gets_its_own_trailing_edit(
        self, make_app, mod_slack, clock, sleeper
    ):
        app = make_app()
        for _ in range(6):
            await _send(app)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        sleeper.wake()
        await _settle()  # the first trailing edit renders 3
        await _send(app)  # a fourth suppression, inside the new cooldown

        assert len(sleeper.delays) == 2
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        sleeper.wake()
        await _settle()
        blocks = mod_slack.update_message.call_args.kwargs["blocks"]
        assert blocks[-1]["elements"][-1]["text"].endswith("and 4 more this hour")

    @pytest.mark.asyncio
    async def test_trailing_edit_waits_only_the_remaining_cooldown(self, make_app, clock, sleeper):
        app = make_app()
        for _ in range(4):
            await _send(app)
        clock.t += 12
        await _send(app)

        assert sleeper.delays == [QUARANTINE_SLACK_COOLDOWN_SECONDS - 12]

    @pytest.mark.asyncio
    async def test_a_message_that_beats_the_trailing_edit_leaves_nothing_for_it_to_do(
        self, make_app, mod_slack, clock, sleeper
    ):
        app = make_app()
        for _ in range(5):
            await _send(app)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)  # edits inline with count 3
        assert mod_slack.update_message.await_count == 2

        sleeper.wake()
        await _settle()

        assert mod_slack.update_message.await_count == 2

    @pytest.mark.asyncio
    async def test_trailing_edit_failure_is_logged_not_raised(
        self, make_app, mod_slack, clock, sleeper, caplog
    ):
        app = make_app()
        for _ in range(5):
            await _send(app)
        mod_slack.update_message.side_effect = SlackPostError("message_not_found")
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS

        with caplog.at_level(logging.WARNING, logger="routers.request"):
            sleeper.wake()
            await _settle()
            assert len(request_module._quarantine_tasks) == 1  # the one retry
            clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
            sleeper.wake()
            await _settle()

        assert any("message_not_found" in r.getMessage() for r in caplog.records)
        assert request_module._quarantine_tasks == set()

    @pytest.mark.asyncio
    async def test_edit_failure_never_logs_the_raw_httpx_message(self, make_app, mod_slack, caplog):
        """An httpx message embeds the request URL, which on the webhook transport is the secret."""
        mod_slack.update_message.side_effect = httpx.ReadTimeout(
            "timed out: https://hooks.slack.com/services/T0/B0/SECRET"
        )
        app = make_app()

        with caplog.at_level(logging.WARNING, logger="routers.request"):
            for _ in range(4):
                await _send(app)

        records = [r for r in caplog.records if "Quarantine edit failed" in r.getMessage()]
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "ReadTimeout" in records[0].getMessage()
        assert "SECRET" not in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_suppression_during_an_in_flight_post_is_rendered_once_recorded(
        self, make_app, mod_slack
    ):
        """No edit goes to an older post meanwhile; the count lands on the newest once recorded."""
        gate = asyncio.Event()
        ready = ["170000.001", "170000.002"]

        async def third_is_slow(*_args, **_kwargs):
            if ready:
                return ready.pop(0)
            await gate.wait()
            return "170000.003"

        mod_slack.post_blocks.side_effect = third_is_slow
        app = make_app()
        for _ in range(4):  # post, post, post (in flight), then the 4th is suppressed
            await _send(app)
        mod_slack.update_message.assert_not_awaited()

        gate.set()
        await _settle()

        mod_slack.update_message.assert_awaited_once()
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.003"
        assert kwargs["blocks"][-1]["elements"][-1]["text"].endswith("and 1 more this hour")


class TestCounterBelongsToOnePost:
    """One counter line per key, scoped to its post, never lowered (#318 items 3 and 7)."""

    @pytest.mark.asyncio
    async def test_failure_cooldown_then_new_post_leaves_one_counter_line(
        self, make_app, mod_slack, clock
    ):
        mod_slack.post_blocks.side_effect = [
            "170000.001",
            httpx.ReadTimeout("read timed out"),
            "170000.003",
        ]
        app = make_app()
        await _send(app)  # post 1
        await _send(app)  # post 2 times out: slot spent, cooldown
        clock.t += 10
        await _send(app)  # message 3: suppressed inside the cooldown, counter lands on post 1
        assert mod_slack.update_message.call_args.kwargs["ts"] == "170000.001"
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)  # message 4: cooldown over, a new post
        await _send(app)  # message 5: the cap, counter lands on the new post

        shown = _rendered_blocks(mod_slack)
        assert _counter_lines(shown["170000.001"]) == 0
        assert _counter_lines(shown["170000.003"]) == 1
        assert shown["170000.003"][-1]["elements"][-1]["text"].endswith("and 1 more this hour")

    @pytest.mark.asyncio
    async def test_counter_counts_from_the_new_post_after_the_window_rolls(
        self, make_app, mod_slack, clock
    ):
        app = make_app()
        for _ in range(3):
            await _send(app)
            clock.t += 10
        for _ in range(2):
            await _send(app)  # two suppressions, both rendered on the third post
            clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        clock.t = 1000.0 + QUARANTINE_WINDOW_SECONDS + 5  # only the first post has aged out
        await _send(app)  # a fourth post
        clock.t += 1
        await _send(app)  # one suppression since it

        assert mod_slack.post_blocks.await_count == 4
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.004"
        assert kwargs["blocks"][-1]["elements"][-1]["text"].endswith("and 1 more this hour")
        shown = _rendered_blocks(mod_slack)
        assert sum(_counter_lines(b) for b in shown.values()) == 1

    @pytest.mark.asyncio
    async def test_edits_land_in_the_order_they_were_claimed(self, make_app, mod_slack, clock):
        """A slow first edit must not finish after the second and leave the lower count."""
        gate = asyncio.Event()
        landed: list[str] = []
        calls = 0

        async def update(*, channel, ts, blocks):
            nonlocal calls
            calls += 1
            if calls == 1:
                await gate.wait()
            landed.append(blocks[-1]["elements"][-1]["text"])

        mod_slack.update_message.side_effect = update
        app = make_app()
        for _ in range(4):
            await _send(app)  # the "1 more" edit is claimed and stuck at Slack
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)  # the "2 more" edit is claimed while the first is in flight
        assert landed == []

        gate.set()
        await _settle()

        assert landed == ["…and 1 more this hour", "…and 2 more this hour"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [SlackPostError("not_in_channel"), httpx.ReadTimeout("read timed out")],
        ids=["release", "cool_down"],
    )
    async def test_withheld_count_lands_on_the_previous_post_when_the_newest_fails(
        self, make_app, mod_slack, failure
    ):
        """Messages withheld while the newest post was in flight are not lost when it fails."""
        gate = asyncio.Event()
        ready = ["170000.001", "170000.002"]

        async def third_fails(*_args, **_kwargs):
            if ready:
                return ready.pop(0)
            await gate.wait()
            raise failure

        mod_slack.post_blocks.side_effect = third_fails
        app = make_app()
        for _ in range(5):  # post, post, post (in flight), then two suppressions
            await _send(app)
        mod_slack.update_message.assert_not_awaited()

        gate.set()
        await _settle()

        mod_slack.update_message.assert_awaited_once()
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.002"
        assert kwargs["blocks"][-1]["elements"][-1]["text"].endswith("and 2 more this hour")

    @pytest.mark.asyncio
    async def test_a_carrier_that_aged_out_is_restored_when_a_new_post_takes_over(
        self, make_app, mod_slack, clock
    ):
        app = make_app()
        for _ in range(4):  # three posts, then one suppression rendered on the third
            await _send(app)
        assert mod_slack.update_message.call_args.kwargs["ts"] == "170000.003"
        clock.t += QUARANTINE_WINDOW_SECONDS + 1  # the window rolls past every post
        await _send(app)  # a fourth post takes over

        shown = _rendered_blocks(mod_slack)
        assert _counter_lines(shown["170000.003"]) == 0
        assert sum(_counter_lines(b) for b in shown.values()) == 0

    @pytest.mark.asyncio
    async def test_old_carrier_is_restored_when_the_new_post_is_owed_a_counter_at_once(
        self, make_app, mod_slack, clock
    ):
        """The restore is taken before the new post claims a counter and becomes the carrier."""
        gate = asyncio.Event()
        calls = 0

        async def post(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            n = calls
            if n == 4:
                await gate.wait()
            if n == 5:
                raise httpx.ConnectError("refused", request=_SLACK_REQUEST)
            return f"170000.00{n}"

        mod_slack.post_blocks.side_effect = post
        app = make_app()
        for _ in range(4):  # three posts, then one suppression rendered on the third
            await _send(app)
        clock.t += QUARANTINE_WINDOW_SECONDS + 1
        await _send(app)  # post 4: in flight
        await _send(app)  # post 5: refused, which starts the cooldown
        await _send(app)  # suppressed inside the cooldown, owed to post 4
        gate.set()
        await _settle()

        shown = _rendered_blocks(mod_slack)
        assert _counter_lines(shown["170000.003"]) == 0
        assert _counter_lines(shown["170000.004"]) == 1


class TestTrailingEditErrors:
    """The trailing edit's own bookkeeping never escapes its unawaited task."""

    @pytest.mark.asyncio
    async def test_an_error_claiming_the_trailing_edit_is_logged_at_warning(
        self, make_app, bucket, clock, sleeper, caplog, monkeypatch
    ):
        app = make_app()
        for _ in range(5):  # the fifth suppression is throttled: a trailing edit sleeps
            await _send(app)
        tasks = list(request_module._quarantine_tasks)
        assert len(tasks) == 1

        def boom(_key):
            raise RuntimeError("boom")

        monkeypatch.setattr(bucket, "claim_edit", boom)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        with caplog.at_level(logging.WARNING, logger="routers.request"):
            sleeper.wake()
            await _settle()

        assert tasks[0].done() and tasks[0].exception() is None
        records = [r for r in caplog.records if "Quarantine edit failed" in r.getMessage()]
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "RuntimeError: boom" in records[0].getMessage()


class TestDrainQuarantineTasks:
    """Shutdown lets in-flight Slack work finish briefly, then cancels what is left."""

    @pytest.mark.asyncio
    async def test_a_task_that_finishes_inside_the_wait_is_not_cancelled(self):
        finished = []

        async def quick():
            for _ in range(3):
                await asyncio.sleep(0)
            finished.append(True)

        request_module._spawn_quarantine_task(quick())

        await request_module.drain_quarantine_tasks(timeout=5.0)

        assert finished == [True]
        assert request_module._quarantine_tasks == set()

    @pytest.mark.asyncio
    async def test_a_task_spawned_during_the_wait_is_waited_for_too(self):
        finished = []

        async def child():
            for _ in range(3):
                await asyncio.sleep(0)
            finished.append("child")

        async def parent():
            await asyncio.sleep(0)
            request_module._spawn_quarantine_task(child())
            finished.append("parent")

        request_module._spawn_quarantine_task(parent())

        await request_module.drain_quarantine_tasks(timeout=5.0)

        assert finished == ["parent", "child"]
        assert request_module._quarantine_tasks == set()

    @pytest.mark.asyncio
    async def test_a_sleeping_trailing_edit_is_cancelled_when_the_wait_ends(
        self, make_app, mod_slack, sleeper
    ):
        app = make_app()
        for _ in range(5):
            await _send(app)
        tasks = list(request_module._quarantine_tasks)
        assert len(tasks) == 1 and sleeper.delays  # asleep in its cooldown

        await request_module.drain_quarantine_tasks(timeout=0)

        assert tasks[0].cancelled()
        assert request_module._quarantine_tasks == set()
        assert mod_slack.update_message.await_count == 1  # the trailing edit never ran


class TestFailedEditsAreRetried:
    """A failed ``chat.update`` is not taken as rendered."""

    @pytest.mark.asyncio
    async def test_a_failed_counter_edit_is_retried_once_the_cooldown_ends(
        self, make_app, mod_slack, clock, sleeper
    ):
        mod_slack.update_message.side_effect = [httpx.ReadTimeout("read timed out"), None]
        app = make_app()
        for _ in range(4):  # three posts, then a suppression whose edit fails
            await _send(app)
        assert sleeper.delays == [QUARANTINE_SLACK_COOLDOWN_SECONDS]

        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        sleeper.wake()
        await _settle()

        assert mod_slack.update_message.await_count == 2
        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.003"
        assert kwargs["blocks"][-1]["elements"][-1]["text"].endswith("and 1 more this hour")

    @pytest.mark.asyncio
    async def test_a_failed_retry_is_not_retried_again(self, make_app, mod_slack, clock, sleeper):
        mod_slack.update_message.side_effect = SlackPostError("message_not_found")
        app = make_app()
        for _ in range(4):
            await _send(app)
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        sleeper.wake()
        await _settle()

        assert mod_slack.update_message.await_count == 2
        assert len(sleeper.delays) == 1
        assert request_module._quarantine_tasks == set()

    @pytest.mark.asyncio
    async def test_a_failed_restore_is_retried_when_the_next_post_is_recorded(
        self, make_app, mod_slack, clock
    ):
        updates = 0
        landed: dict[str, list[dict[str, Any]]] = {}

        async def update(*, channel, ts, blocks):
            nonlocal updates
            updates += 1
            if updates == 2:  # the first restore of the old carrier
                raise httpx.ReadTimeout("read timed out")
            landed[ts] = blocks

        mod_slack.update_message.side_effect = update
        app = make_app()
        for _ in range(4):  # three posts, then one suppression rendered on the third
            await _send(app)
        clock.t += QUARANTINE_WINDOW_SECONDS + 1
        await _send(app)  # post 4: restoring post 3 fails
        assert _counter_lines(landed["170000.003"]) == 1
        clock.t += QUARANTINE_SLACK_COOLDOWN_SECONDS
        await _send(app)  # post 5: post 3 is handed back and restored

        assert _counter_lines(landed["170000.003"]) == 0


class TestCounterMovesToAnOlderPost:
    """When the newest post fails, the counter falls back without leaving a second line."""

    @pytest.mark.asyncio
    async def test_the_old_carrier_is_restored_when_a_failure_moves_the_counter(
        self, make_app, mod_slack, clock
    ):
        gate_b, gate_c = asyncio.Event(), asyncio.Event()
        calls = 0

        async def post(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            n = calls
            if n == 4:  # B
                await gate_b.wait()
            if n == 5:  # C
                await gate_c.wait()
                raise SlackPostError("not_in_channel")
            if n == 6:  # refused at once, which starts the cooldown
                raise httpx.ConnectError("refused", request=_SLACK_REQUEST)
            return f"170000.00{n}"

        mod_slack.post_blocks.side_effect = post
        app = make_app()
        for _ in range(4):  # three posts, then one suppression rendered on the third (A)
            await _send(app)
        clock.t += QUARANTINE_WINDOW_SECONDS + 1
        for _ in range(3):  # B and C in flight, then a refused post
            await _send(app)
        await _send(app)  # suppressed inside the cooldown
        gate_b.set()
        await _settle()  # B is recorded while C, newer, is still in flight
        gate_c.set()
        await _settle()  # C fails: the counter moves to B

        shown = _rendered_blocks(mod_slack)
        assert _counter_lines(shown["170000.003"]) == 0
        assert _counter_lines(shown["170000.004"]) == 1

    @pytest.mark.asyncio
    async def test_a_post_without_a_ts_does_not_block_the_counter(self, make_app, mod_slack):
        mod_slack.post_blocks.side_effect = ["170000.001", "170000.002", None]
        app = make_app()
        for _ in range(4):  # the third post returns no ts, then a suppression
            await _send(app)

        kwargs = mod_slack.update_message.call_args.kwargs
        assert kwargs["ts"] == "170000.002"
        assert kwargs["blocks"][-1]["elements"][-1]["text"].endswith("and 1 more this hour")


def _unban_elements(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        el
        for b in blocks
        if b.get("type") == "actions"
        for el in b["elements"]
        if el.get("action_id") == UNBAN_ACTION_ID
    ]


class TestUnbanOverflow:
    """The Unban overflow rides on a fingerprint-ban post only (#310): an account ban cannot
    be lifted through ``/internal/banned-fingerprints``, so its post must not offer it."""

    @pytest.mark.asyncio
    async def test_fingerprint_ban_post_has_exactly_one_inert_unban_overflow(
        self, make_app, mod_slack
    ):
        await _send(make_app())

        blocks = mod_slack.post_blocks.call_args.args[0]
        elements = _unban_elements(blocks)
        assert len(elements) == 1
        assert elements[0]["type"] == "overflow"
        assert [o["value"] for o in elements[0]["options"]] == [UNBAN_MENU_OPTION_VALUE]
        assert elements[0]["options"][0]["text"]["text"] == "Unban requester"
        assert FINGERPRINT not in json.dumps(blocks)

    @pytest.mark.asyncio
    async def test_user_level_ban_post_has_no_unban_overflow_posted_or_stored(
        self, make_app, mod_slack
    ):
        app = make_app(ban_result=_user_banned())
        for _ in range(4):  # three posts, then a counter edit rewritten from the stored blocks
            await _send(app)

        shown = _rendered_blocks(mod_slack)
        assert len(shown) == 3
        assert all(_unban_elements(blocks) == [] for blocks in shown.values())
        assert mod_slack.update_message.await_count == 1

    @pytest.mark.asyncio
    async def test_a_ban_with_no_source_gets_no_unban_overflow(self, make_app, mod_slack):
        """Only a known fingerprint ban gets the menu; an unknown source could be an account."""
        ban = BanCheckResult(
            banned=True, user_id=None, fingerprint=FINGERPRINT, ban_reason=None, ban_source=None
        )
        await _send(make_app(ban_result=ban))

        assert _unban_elements(mod_slack.post_blocks.call_args.args[0]) == []

    @pytest.mark.asyncio
    async def test_overflow_survives_the_counter_edit(self, make_app, mod_slack):
        app = make_app()
        for _ in range(4):
            await _send(app)

        blocks = mod_slack.update_message.call_args.kwargs["blocks"]
        assert _counter_lines(blocks) == 1
        assert len(_unban_elements(blocks)) == 1

    @pytest.mark.asyncio
    async def test_overflow_survives_a_carrier_restore(self, make_app, mod_slack, clock):
        app = make_app()
        for _ in range(4):  # the counter lands on the third post
            await _send(app)
        clock.t += QUARANTINE_WINDOW_SECONDS + 1
        await _send(app)  # a fourth post takes over and the third is restored

        restore = [
            c for c in mod_slack.update_message.call_args_list if c.kwargs["ts"] == "170000.003"
        ][-1]
        assert _counter_lines(restore.kwargs["blocks"]) == 0
        assert len(_unban_elements(restore.kwargs["blocks"])) == 1
