"""TOOL-02: tp_get_profile / tp_list_athletes - Profile and coach tools."""

import logging
from datetime import datetime, timezone
from typing import Any

from tp_mcp.client import TPClient
from tp_mcp.client.context import athlete_override

logger = logging.getLogger("tp-mcp")


def _derive_tier(*, expired: bool | None, user_type: int | None,
                 trial_days: int | None) -> str | None:
    """Map raw account fields → TP-UI label («Account Type»). Verified against
    the live UI on a real coach roster spanning all four states (coach-paid,
    basic, self-paid and trial athletes). Order matters — trial first, then
    active subscription, then lapsed-but-tier-1 = coach-paid, default basic.

    Returns one of: ``premium_trial`` / ``premium_self`` / ``premium_coach`` /
    ``basic`` / ``None`` (when ``expired`` couldn't be parsed).
    """
    if isinstance(trial_days, int) and trial_days > 0:
        return "premium_trial"
    if expired is False:
        return "premium_self"            # active personal subscription
    if expired is True and user_type == 1:
        return "premium_coach"           # lapsed personal premium, coach pays
    if expired is True:
        return "basic"                   # no premium tier
    return None                          # expireOn unparseable / missing


def _account_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """Premium / account fields from a coach-roster ``athletes[]`` entry, plus
    a derived ``tier`` («Account Type» in the TP UI).

    /users/v3/user does NOT expose a clean ``isPremium`` for a coached athlete
    — that belongs to the logged-in user. The roster entry, though, carries
    several account-related fields whose exact semantics aren't documented by
    TP. We surface them raw AND derive a four-state tier label that matches the
    TP UI (verified live on athletes from each state; see ``_derive_tier``).

    Known fields per entry (live-verified on a coach account):
      • ``expireOn`` — ISO timestamp; expiration of the athlete's PERSONAL
        subscription. A past date does NOT mean «no premium»: on a coach-paid
        athlete the coach's plan grants premium externally, the personal date
        stays frozen on whenever the athlete last paid (observed live: an
        expireOn years in the past on an athlete with coach-granted premium).
      • ``athleteType`` (int) — varies (0/2/4/5), not used by the derivation.
      • ``userType`` (int) — 1 = was-ever-premium (paid tier code, persists
        even after personal expiry); 4 = active personal premium; 6 = basic.
        The derivation uses this to separate «coach-paid» from «basic».
      • ``premiumTrial`` (bool) / ``premiumTrialDaysRemaining`` (int) — when
        days>0 the athlete is on the free trial (premium-equivalent access).
      • ``downgradeAllowed`` / ``downgradeAllowedOn`` / ``lastUpgradeOn`` —
        billing-action hints, not part of the derivation.
    """
    exp_raw = entry.get("expireOn")
    expired: bool | None = None
    if isinstance(exp_raw, str) and exp_raw:
        try:
            dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            expired = dt < datetime.now(timezone.utc)
        except ValueError:
            expired = None
    user_type = entry.get("userType")
    trial_days = entry.get("premiumTrialDaysRemaining")
    return {
        "tier": _derive_tier(expired=expired, user_type=user_type,
                             trial_days=trial_days),
        "expire_on": exp_raw,
        "expired": expired,
        "athlete_type": entry.get("athleteType"),
        "user_type": user_type,
        "premium_trial": entry.get("premiumTrial"),
        "premium_trial_days_remaining": trial_days,
        "downgrade_allowed": entry.get("downgradeAllowed"),
        "downgrade_allowed_on": entry.get("downgradeAllowedOn"),
        "last_upgrade_on": entry.get("lastUpgradeOn"),
    }


async def _targeted_athlete_profile(client: TPClient) -> dict[str, Any]:
    """Build a profile for a coach's targeted roster athlete.

    /users/v3/user only ever describes the logged-in user, so a targeted
    athlete's profile is assembled from their entry in the coach's roster.
    """
    athlete_id = await client.ensure_athlete_id()
    if not athlete_id:
        return {
            "isError": True,
            "error_code": "NOT_FOUND",
            "message": "Could not resolve that athlete. Check the name or ID against tp_list_athletes.",
        }

    user_data = await client._get_user_data()
    athletes = user_data.get("athletes", []) if user_data else []
    entry = next((a for a in athletes if a.get("athleteId") == athlete_id), None)
    if entry is None:
        return {
            "isError": True,
            "error_code": "NOT_FOUND",
            "message": "That athlete is not in your roster.",
        }

    first = entry.get("firstName", "")
    last = entry.get("lastName", "")
    return {
        "athlete_id": athlete_id,
        "name": f"{first} {last}".strip(),
        "email": entry.get("email"),
        # A clean «premium / basic» label isn't exposed for a coached athlete by
        # /users/v3/user. Raw account-related fields ARE present on the roster
        # entry, surfaced under `account` for caller-side analysis (see
        # _account_fields docstring for the known shape and caveats).
        "account_type": None,
        "account": _account_fields(entry),
    }


async def tp_get_profile() -> dict[str, Any]:
    """Get TrainingPeaks athlete profile.

    On a coach account, pass `athlete` to get a roster athlete's profile
    instead of your own.

    Returns:
        Dict with athlete_id, name, email, and account_type. account_type
        is null when targeting a coached athlete.
    """
    async with TPClient() as client:
        # Coach targeting a specific athlete: resolve via the roster (#68).
        if athlete_override.get() is not None:
            return await _targeted_athlete_profile(client)

        response = await client.get("/users/v3/user")

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        if not response.data:
            return {
                "isError": True,
                "error_code": "API_ERROR",
                "message": "Empty response from API",
            }

        try:
            # API returns nested structure: { user: { ... } }
            user_data = response.data.get("user", response.data)

            # Get athlete ID from athletes array or personId
            athlete_id = user_data.get("personId")
            if not athlete_id:
                athletes = user_data.get("athletes", [])
                if athletes:
                    athlete_id = athletes[0].get("athleteId")

            # Check if premium
            is_premium = user_data.get("settings", {}).get("account", {}).get("isPremium", False)
            account_type = "premium" if is_premium else "basic"

            first = user_data.get("firstName", "")
            last = user_data.get("lastName", "")
            name = user_data.get("fullName") or f"{first} {last}".strip()

            return {
                "athlete_id": athlete_id,
                "name": name,
                "email": user_data.get("email"),
                "account_type": account_type,
            }
        except Exception:
            logger.exception("Failed to parse profile")
            return {
                "isError": True,
                "error_code": "API_ERROR",
                "message": "Failed to parse profile.",
            }


async def tp_list_athletes() -> dict[str, Any]:
    """List athletes available to this account (coach accounts).

    Each entry carries ``athlete_id``, ``name``, ``email``, ``username``, ``is_self``
    plus an ``account`` sub-dict. The most useful key there is ``tier`` — one of
    ``premium_self`` / ``premium_coach`` / ``premium_trial`` / ``basic`` —
    matching the «Account Type» label in the TP UI (derivation verified live
    against athletes from each state). Raw underlying fields are kept alongside
    (``expire_on``, ``expired``, ``athlete_type``, ``user_type``,
    ``premium_trial[_days_remaining]``, ``downgrade_allowed[_on]``,
    ``last_upgrade_on``). See ``_account_fields`` / ``_derive_tier``.
    """
    async with TPClient() as client:
        # A long-running server must see athletes who joined after it started.
        user_data = await client.fetch_user_data_fresh()

        if not user_data:
            return {
                "isError": True,
                "error_code": "API_ERROR",
                "message": "Could not retrieve user data.",
            }

        person_id = user_data.get("personId")
        coach_email = (user_data.get("email") or "").lower()
        athletes = user_data.get("athletes", [])

        if not athletes:
            return {
                "athletes": [],
                "message": "No athletes found. This may not be a coach account.",
            }

        result = []
        for a in athletes:
            first = a.get("firstName", "")
            last = a.get("lastName", "")
            athlete_email = (a.get("email") or "").lower()
            is_self = (
                a.get("coachedBy") == person_id
                and athlete_email == coach_email
            )
            result.append({
                "athlete_id": a.get("athleteId"),
                "name": f"{first} {last}".strip(),
                "email": a.get("email"),
                "username": a.get("userName"),
                "is_self": is_self,
                "account": _account_fields(a),
            })

        return {"athletes": result}


async def tp_get_athlete_by_email(email: str) -> dict[str, Any]:
    """Find one athlete in the current coach roster by exact email.

    This is intentionally a roster reconciliation read, not an account lookup
    against TrainingPeaks' global user database. It is useful after a coached
    athlete has been created or invited: once the athlete appears in the
    caller's roster, this returns the stable TrainingPeaks athlete id without
    guessing from display name.

    Email comparison is case-insensitive and trims surrounding whitespace.
    Zero matches is an ordinary ``found=false`` result. Multiple matches are
    reported as AMBIGUOUS and are never resolved by picking one.
    """
    target = (email or "").strip().lower()
    if not target:
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": "email must not be empty.",
        }

    async with TPClient() as client:
        # The athlete may have joined seconds ago, so the cached roster is not enough.
        user_data = await client.fetch_user_data_fresh()
        if not user_data:
            return {
                "isError": True,
                "error_code": "API_ERROR",
                "message": "Could not retrieve user data.",
            }

        person_id = user_data.get("personId")
        coach_email = (user_data.get("email") or "").strip().lower()
        athletes = user_data.get("athletes", []) or []
        matches = [
            a for a in athletes
            if isinstance(a, dict)
            and (a.get("email") or "").strip().lower() == target
        ]

        if not matches:
            return {"found": False, "email": email.strip()}

        if len(matches) > 1:
            return {
                "isError": True,
                "error_code": "AMBIGUOUS",
                "message": "More than one roster athlete has this email.",
                "match_count": len(matches),
            }

        entry = matches[0]
        first = entry.get("firstName", "")
        last = entry.get("lastName", "")
        athlete_email = (entry.get("email") or "").strip()
        is_self = (
            entry.get("coachedBy") == person_id
            and athlete_email.lower() == coach_email
        )
        return {
            "found": True,
            "athlete_id": entry.get("athleteId"),
            "name": f"{first} {last}".strip(),
            "email": entry.get("email"),
            "is_self": is_self,
            "account": _account_fields(entry),
        }
