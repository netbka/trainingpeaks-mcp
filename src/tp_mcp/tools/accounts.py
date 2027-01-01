"""Coached-athlete account tools: availability, Basic creation, password reset.

Contracts captured live in a signed-in coach session on 2027-01-01:

  GET  /signup/v1/validusernames/{username}            {"value": true}  -> free
  GET  /signup/v1/emailinuse/{email}                   {"value": true}  -> taken
  POST /coaches/v1/coaches/{coachId}/athletes/primary  -> the new roster entry

Create body: userType, userName, email, athleteType, firstName, lastName,
gender, coachId, password. TrainingPeaks expects gender ("0" male, "1" female)
and athleteType as strings. userType 6 is Basic. TP's own form defaults to
userType 1, Premium billed to the coach, so Basic is fixed here and is not a
parameter.

Password reset is the public web form on home.trainingpeaks.com: a GET for the
antiforgery token, then a form POST. It never carries the coach's session.

Creation is NOT idempotent. When the outcome is unknown the coach roster is
read again, and the request is never repeated. The temporary password exists
only inside the request and is never returned or logged.
"""

import html
import re
import secrets
import string
from typing import Any
from urllib.parse import quote

import httpx

from tp_mcp.client import TPClient
from tp_mcp.client.http import APIResponse, ErrorCode

ATHLETE_TYPES: dict[str, int] = {
    "swimmer": 1,
    "runner": 2,
    "duathlete": 3,
    "triathlete": 4,
    "other": 5,
    "cyclist": 6,
    "mountain_biker": 7,
    "adventure_racer": 8,
    "climber": 9,
}
GENDERS: dict[str, int] = {"male": 0, "female": 1}

_BASIC_USER_TYPE = 6
_RESET_URL = "https://home.trainingpeaks.com/forgotpassword"
_RESET_TIMEOUT = 30.0
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_REFUSED = {
    ErrorCode.AUTH_EXPIRED,
    ErrorCode.AUTH_INVALID,
    ErrorCode.NOT_FOUND,
    ErrorCode.RATE_LIMITED,
    ErrorCode.FORBIDDEN_ENDPOINT,
}


def _was_refused(response: APIResponse) -> bool:
    """TrainingPeaks answered no, so nothing was created."""
    if response.error_code in _REFUSED:
        return True
    return response.status_code is not None and 400 <= response.status_code < 500


def _error(code: str, message: str) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message}


def _temporary_password() -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(24))
        if (
            any(c.islower() for c in value)
            and any(c.isupper() for c in value)
            and any(c.isdigit() for c in value)
        ):
            return value


async def _flag(client: TPClient, endpoint: str) -> bool | dict[str, Any]:
    """Read one ``{"value": bool}`` answer, or return an error dict."""
    response = await client.get(endpoint)
    if response.is_error:
        code = response.error_code.value if response.error_code else "API_ERROR"
        return _error(code, response.message)
    value = response.data.get("value") if isinstance(response.data, dict) else None
    if not isinstance(value, bool):
        return _error("API_ERROR", "TrainingPeaks returned an unexpected answer.")
    return value


async def _username_free(client: TPClient, username: str) -> bool | dict[str, Any]:
    return await _flag(client, f"/signup/v1/validusernames/{quote(username, safe='')}")


async def _email_taken(client: TPClient, email: str) -> bool | dict[str, Any]:
    return await _flag(client, f"/signup/v1/emailinuse/{quote(email, safe='')}")


async def tp_check_username_availability(username: str) -> dict[str, Any]:
    """Advisory: another signup can still take the name before creation."""
    name = (username or "").strip()
    if not name:
        return _error("VALIDATION_ERROR", "username must not be empty.")
    async with TPClient() as client:
        free = await _username_free(client, name)
    if isinstance(free, dict):
        return free
    return {"username": name, "available": free}


async def tp_check_email_registration_status(email: str) -> dict[str, Any]:
    """Whether an email already belongs to any TrainingPeaks account."""
    address = (email or "").strip()
    if not _EMAIL.fullmatch(address):
        return _error("VALIDATION_ERROR", "email is not a valid address.")
    async with TPClient() as client:
        taken = await _email_taken(client, address)
    if isinstance(taken, dict):
        return taken
    return {"email": address, "registered": taken}


def _created(entry: dict[str, Any], email: str, username: str, recovered: bool) -> dict[str, Any]:
    """Allow-listed result. The raw entry is never passed through."""
    result: dict[str, Any] = {
        "created": True,
        "athlete_id": entry.get("athleteId"),
        "email": email,
        "username": username,
        "is_basic": entry.get("userType") == _BASIC_USER_TYPE,
    }
    if recovered:
        result["recovered_from_roster"] = True
    return result


async def _roster_entry(client: TPClient, email: str, username: str) -> dict[str, Any] | None:
    user_data = await client.fetch_user_data_fresh()
    athletes = (user_data or {}).get("athletes") or []
    matches = [
        a
        for a in athletes
        if isinstance(a, dict)
        and (a.get("email") or "").strip().lower() == email.lower()
        and (a.get("userName") or "").strip().lower() == username.lower()
    ]
    return matches[0] if len(matches) == 1 else None


async def tp_create_coached_athlete(
    email: str,
    first_name: str,
    last_name: str,
    username: str,
    gender: str,
    athlete_type: str = "runner",
) -> dict[str, Any]:
    """Create one free Basic athlete account attached to the current coach."""
    address = (email or "").strip()
    name = (username or "").strip()
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    if not _EMAIL.fullmatch(address):
        return _error("VALIDATION_ERROR", "email is not a valid address.")
    if not name or not first or not last:
        return _error("VALIDATION_ERROR", "username, first_name and last_name are required.")
    if gender not in GENDERS:
        return _error("VALIDATION_ERROR", f"gender must be one of: {', '.join(GENDERS)}.")
    if athlete_type not in ATHLETE_TYPES:
        return _error("VALIDATION_ERROR", f"athlete_type must be one of: {', '.join(ATHLETE_TYPES)}.")

    async with TPClient() as client:
        user_data = await client.fetch_user_data_fresh()
        coach_id = (user_data or {}).get("personId")
        if not coach_id:
            return _error("AUTH_INVALID", "Could not resolve the coach account. Re-authenticate.")

        taken = await _email_taken(client, address)
        if isinstance(taken, dict):
            return taken
        if taken:
            return _error(
                "EMAIL_IN_USE",
                "This email already has a TrainingPeaks account. Use the coach invite link.",
            )
        free = await _username_free(client, name)
        if isinstance(free, dict):
            return free
        if not free:
            return _error("USERNAME_TAKEN", "This username is already in use.")

        response = await client.post_once(
            f"/coaches/v1/coaches/{coach_id}/athletes/primary",
            json={
                "userType": _BASIC_USER_TYPE,
                "userName": name,
                "email": address,
                "athleteType": str(ATHLETE_TYPES[athlete_type]),
                "firstName": first,
                "lastName": last,
                "gender": str(GENDERS[gender]),
                "coachId": coach_id,
                "password": _temporary_password(),
            },
        )
        TPClient.clear_user_data_cache()

        if response.success and isinstance(response.data, dict) and response.data.get("athleteId"):
            return _created(response.data, address, name, recovered=False)
        if response.is_error and _was_refused(response):
            code = response.error_code.value if response.error_code else "API_ERROR"
            return _error(code, response.message)

        entry = await _roster_entry(client, address, name)
        if entry is not None:
            return _created(entry, address, name, recovered=True)
        return _error(
            "OUTCOME_UNKNOWN",
            "TrainingPeaks did not confirm the account and it is not in the roster yet. "
            "Do not repeat the creation. Check tp_get_athlete_by_email first.",
        )


async def tp_request_password_reset(email_or_username: str) -> dict[str, Any]:
    """Ask TrainingPeaks to email its own password reset link."""
    login = (email_or_username or "").strip()
    if not login or len(login) > 100:
        return _error("VALIDATION_ERROR", "email_or_username must be 1 to 100 characters.")
    try:
        async with httpx.AsyncClient(timeout=_RESET_TIMEOUT) as http:
            page = await http.get(_RESET_URL)
            field = re.search(r'<input[^>]*name="__RequestVerificationToken"[^>]*>', page.text)
            token = re.search(r'value="([^"]+)"', field.group(0)) if field else None
            if page.status_code != 200 or token is None:
                return _error("API_ERROR", "The TrainingPeaks reset form is not available.")
            answer = await http.post(
                _RESET_URL,
                data={
                    "__RequestVerificationToken": html.unescape(token.group(1)),
                    "SubmitAction": "Index",
                    "EmailOrUsername": login,
                },
                headers={"Referer": _RESET_URL},
            )
    except httpx.HTTPError:
        return _error("NETWORK_ERROR", "Could not reach the TrainingPeaks reset form.")
    if answer.status_code != 200 or "will send you an email" not in answer.text:
        return _error("API_ERROR", "TrainingPeaks did not accept the reset request.")
    # TrainingPeaks gives the same answer for unknown accounts.
    return {"requested": True, "account_confirmed": False}
