"""Account onboarding tools. Every account in these tests is invented."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse, ErrorCode, TPClient
from tp_mcp.server import TOOLS
from tp_mcp.tools import accounts

COACH = {"personId": 100, "email": "coach@example.com", "athletes": []}
ENTRY = {
    "athleteId": 501,
    "email": "new@example.com",
    "userName": "newrunner",
    "userType": 6,
    "password": "must-not-leak",
}
FORM = {
    "email": " new@example.com ",
    "first_name": "New",
    "last_name": "Runner",
    "username": "newrunner",
    "gender": "female",
}


def _client(*, taken=False, free=True, post=None, roster=None):
    def answer(endpoint):
        value = taken if "emailinuse" in endpoint else free
        return APIResponse(success=True, data={"value": value})

    client = AsyncMock()
    client.get = AsyncMock(side_effect=answer)
    client.post_once = AsyncMock(return_value=post)
    client.fetch_user_data_fresh = AsyncMock(return_value={**COACH, "athletes": roster or []})
    return client


async def _create(client, **overrides):
    with patch("tp_mcp.tools.accounts.TPClient") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await accounts.tp_create_coached_athlete(**{**FORM, **overrides})
    return result, factory


@pytest.mark.asyncio
async def test_creates_basic_account_with_the_captured_contract():
    client = _client(post=APIResponse(success=True, data=ENTRY))
    result, factory = await _create(client)

    endpoint = client.post_once.await_args.args[0]
    body = client.post_once.await_args.kwargs["json"]
    password = body.pop("password")
    assert endpoint == "/coaches/v1/coaches/100/athletes/primary"
    assert body == {
        "userType": 6,
        "userName": "newrunner",
        "email": "new@example.com",
        "athleteType": "2",
        "firstName": "New",
        "lastName": "Runner",
        "gender": "1",
        "coachId": 100,
    }
    assert len(password) == 24
    assert result == {
        "created": True,
        "athlete_id": 501,
        "email": "new@example.com",
        "username": "newrunner",
        "is_basic": True,
    }
    factory.clear_user_data_cache.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "code"),
    [({"taken": True}, "EMAIL_IN_USE"), ({"free": False}, "USERNAME_TAKEN")],
)
async def test_never_creates_when_email_or_username_is_taken(state, code):
    client = _client(**state)
    result, _ = await _create(client)
    assert result["error_code"] == code
    client.post_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_answer_is_resolved_from_the_roster_without_a_second_create():
    lost = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR, message="timeout")
    client = _client(post=lost, roster=[ENTRY])
    result, _ = await _create(client)
    assert result["athlete_id"] == 501
    assert result["recovered_from_roster"] is True
    assert "must-not-leak" not in str(result)
    client.post_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_answer_without_roster_entry_stays_unknown():
    lost = APIResponse(success=False, error_code=ErrorCode.API_ERROR, message="API error: 500", status_code=500)
    client = _client(post=lost)
    result, _ = await _create(client)
    assert result["error_code"] == "OUTCOME_UNKNOWN"
    client.post_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_plain_refusal_is_not_reported_as_unknown():
    refused = APIResponse(
        success=False, error_code=ErrorCode.API_ERROR, message="API error: 400", status_code=400
    )
    result, _ = await _create(_client(post=refused))
    assert result["error_code"] == "API_ERROR"


@pytest.mark.asyncio
async def test_post_once_never_repeats_after_401():
    client = TPClient()
    client._client = AsyncMock()
    client._client.request = AsyncMock(return_value=MagicMock(status_code=401))
    client._ensure_access_token = AsyncMock(return_value=APIResponse(success=True))
    response = await client.post_once("/x", json={})
    assert response.error_code == ErrorCode.AUTH_EXPIRED
    client._client.request.assert_awaited_once()


def test_request_urls_with_emails_are_not_logged():
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [{"email": "nope"}, {"first_name": " "}, {"gender": "m"}, {"athlete_type": "premium"}]
)
async def test_rejects_bad_input_before_any_request(bad):
    client = _client()
    result, factory = await _create(client, **bad)
    assert result["error_code"] == "VALIDATION_ERROR"
    factory.assert_not_called()


def test_the_account_type_cannot_be_chosen_by_the_caller():
    tool = next(t for t in TOOLS if t.name == "tp_create_coached_athlete")
    assert not {"user_type", "account_type", "premium", "athlete"} & set(tool.input_schema["properties"])
    assert tool.annotations.idempotent_hint is False


@pytest.mark.asyncio
async def test_lookup_encodes_the_value_into_one_path_segment():
    client = _client(taken=True)
    with patch("tp_mcp.tools.accounts.TPClient") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await accounts.tp_check_email_registration_status("a+b/c@example.com")
    client.get.assert_awaited_once_with("/signup/v1/emailinuse/a%2Bb%2Fc%40example.com")
    assert result["registered"] is True


def _reset_http(post_text):
    page = MagicMock(
        status_code=200,
        text='<input name="__RequestVerificationToken" type="hidden" value="tok" />',
    )
    http = AsyncMock()
    http.get = AsyncMock(return_value=page)
    http.post = AsyncMock(return_value=MagicMock(status_code=200, text=post_text))
    return http


@pytest.mark.asyncio
async def test_reset_posts_the_public_form_without_coach_credentials():
    http = _reset_http("we will send you an email to reset your password")
    with patch("tp_mcp.tools.accounts.httpx.AsyncClient") as factory:
        factory.return_value.__aenter__.return_value = http
        result = await accounts.tp_request_password_reset("newrunner")
    sent = http.post.await_args.kwargs
    assert sent["data"] == {
        "__RequestVerificationToken": "tok",
        "SubmitAction": "Index",
        "EmailOrUsername": "newrunner",
    }
    assert set(sent["headers"]) == {"Referer"}
    assert result == {"requested": True, "account_confirmed": False}


@pytest.mark.asyncio
async def test_reset_reports_failure_when_the_form_does_not_confirm():
    http = _reset_http("something else")
    with patch("tp_mcp.tools.accounts.httpx.AsyncClient") as factory:
        factory.return_value.__aenter__.return_value = http
        assert (await accounts.tp_request_password_reset("x"))["error_code"] == "API_ERROR"
        http.get.side_effect = httpx.ConnectError("down")
        assert (await accounts.tp_request_password_reset("x"))["error_code"] == "NETWORK_ERROR"
