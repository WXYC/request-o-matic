"""A failed Slack post must not echo the upstream error text.

httpx's ``HTTPStatusError`` message embeds the request URL, and on the
incoming-webhook transport that URL *is* the credential. The ``/request``
endpoint is public, so the 502 body must stay generic, and the ERROR log
(which reaches the log pipeline and PostHog) must carry only the exception
type and HTTP status.
"""

import logging
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from core.dependencies import (
    SlackService,
    get_groq_client,
    get_lookup_client,
    get_posthog_client,
    get_slack_service,
)
from core.exceptions import SlackPostError
from routers.request import (
    _describe_slack_error,
    _post_degraded_to_slack,
    post_results_to_slack,
    router,
)
from services.lookup_client import LookupResponse, LookupResult, LookupServiceClient
from tests.conftest import make_parsed_request

WEBHOOK_SECRET = "T0000000/B0000000/s3cr3tWebhookToken"
WEBHOOK_URL = f"https://hooks.slack.com/services/{WEBHOOK_SECRET}"

SAMPLE_PARSED = make_parsed_request(
    song="la paradoja",
    artist="Juana Molina",
    raw_message="play la paradoja by juana molina",
)


def _rejecting_slack_service() -> SlackService:
    """A real webhook-transport SlackService whose post Slack rejects with a 404."""
    transport = httpx.MockTransport(lambda request: httpx.Response(404, text="no_service"))
    return SlackService(httpx.AsyncClient(transport=transport), webhook_url=WEBHOOK_URL)


def _lookup_client(*, fails: bool) -> AsyncMock:
    client = AsyncMock(spec=LookupServiceClient)
    if fails:
        client.lookup.side_effect = httpx.ConnectError("lml down")
    else:
        client.lookup.return_value = LookupResult(response=LookupResponse(), server_timing=None)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "parse_kwargs", "lookup_fails"),
    [
        ("results post", {"return_value": SAMPLE_PARSED}, False),
        ("search-unavailable post", {"return_value": SAMPLE_PARSED}, True),
        ("parsing-unavailable post", {"side_effect": ValueError("groq down")}, False),
    ],
)
async def test_failed_slack_post_does_not_leak_webhook_url(
    scenario, parse_kwargs, lookup_fails, caplog
):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_groq_client] = lambda: Mock()
    app.dependency_overrides[get_slack_service] = _rejecting_slack_service
    app.dependency_overrides[get_posthog_client] = lambda: None
    app.dependency_overrides[get_lookup_client] = lambda: _lookup_client(fails=lookup_fails)

    with (
        caplog.at_level(logging.DEBUG),
        patch("routers.request.parse_request", new_callable=AsyncMock, **parse_kwargs),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/request", json={"message": "play la paradoja"})

    assert response.status_code == 502, scenario
    assert response.json() == {"detail": "Failed to post to Slack"}, scenario
    assert WEBHOOK_SECRET not in response.text, scenario
    # httpx's own INFO request line also carries the URL; that is the
    # logging config's concern, not these handlers', so it is excluded here.
    app_records = [r for r in caplog.records if not r.name.startswith("httpx")]
    assert not [r for r in app_records if WEBHOOK_SECRET in r.getMessage()], scenario
    slack_errors = [
        r for r in caplog.records if r.levelno == logging.ERROR and "Slack" in r.getMessage()
    ]
    assert slack_errors, scenario
    assert all(r.exc_info is None for r in slack_errors), scenario
    assert any(
        "HTTPStatusError" in r.getMessage() and "404" in r.getMessage() for r in slack_errors
    ), scenario


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post",
    [
        lambda slack: post_results_to_slack(slack, "play la paradoja", SAMPLE_PARSED, []),
        lambda slack: _post_degraded_to_slack(slack, "play la paradoja", SAMPLE_PARSED, "note"),
    ],
    ids=["results post", "degraded post"],
)
async def test_failed_slack_post_drops_the_httpx_exception_chain(post):
    """Error capture walks ``__cause__``/``__context__``; the URL-bearing error must not ride along."""
    with pytest.raises(HTTPException) as raised:
        await post(_rejecting_slack_service())

    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


_SLACK_REQUEST = httpx.Request("POST", WEBHOOK_URL)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            httpx.HTTPStatusError(
                f"Client error '404 Not Found' for url '{WEBHOOK_URL}'",
                request=_SLACK_REQUEST,
                response=httpx.Response(404, request=_SLACK_REQUEST),
            ),
            "HTTPStatusError, status 404",
        ),
        (httpx.ConnectError(f"cannot reach {WEBHOOK_URL}"), "ConnectError"),
        (httpx.ReadTimeout(f"timed out on {WEBHOOK_URL}"), "ReadTimeout"),
        (
            SlackPostError("Slack chat.postMessage failed: channel_not_found"),
            "SlackPostError: Slack chat.postMessage failed: channel_not_found",
        ),
        (KeyError("ts"), "KeyError: 'ts'"),
        (TypeError("unhashable type: 'list'"), "TypeError: unhashable type: 'list'"),
    ],
)
def test_describe_slack_error(exc, expected):
    assert _describe_slack_error(exc) == expected
