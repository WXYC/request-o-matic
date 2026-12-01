"""Router tests for quarantining a banned listener's message (WXYC/request-o-matic#292).

A banned caller still gets exactly the shadow-ban 403 (no public Slack post, no Groq, no LML);
the raw message additionally goes to the private moderators channel over the Web API, capped
at three posts per hour per fingerprint with the overflow collapsed into one edited counter.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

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
from routers.request import router
from services.ban_check_client import BanCheckClient, BanCheckResult
from services.quarantine_bucket import QuarantineBucket

FINGERPRINT = "11111111-1111-4111-8111-111111111111"
OTHER_FINGERPRINT = "22222222-2222-4222-8222-222222222222"
MESSAGE = "i know where you live, juana molina"
HEADERS = {"X-Device-Fingerprint": FINGERPRINT}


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
def bucket():
    return QuarantineBucket()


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


async def _send(app: FastAPI, headers: dict[str, str] = HEADERS):
    with patch("routers.request.parse_request", new_callable=AsyncMock) as parse:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.post("/api/v1/request", json={"message": MESSAGE}, headers=headers)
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
    async def test_fifth_message_replaces_the_counter_line(self, make_app, mod_slack):
        app = make_app()
        for _ in range(5):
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
