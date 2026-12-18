"""
FastAPI dependency for partner authentication on /v1/* routes.

Separate from auth_middleware.py's get_current_client: that dependency reads
X-API-Key and resolves an internal user/client_scope record for chargg.org's
own product, with no partner concept at all. This one reads a standard
Authorization: Bearer header and resolves a PartnerCredential — an external
organization's API credential. Credentials now live inside
clients_config.json (see partner_manager.py), but this remains a wholly
separate auth mechanism from X-API-Key/users_config.json: no bearer token
ever maps to a tier, a user, or a login session.
"""

import time
from threading import Lock
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from typing import Optional, Dict, Tuple

from partner_manager import PartnerManager, PartnerCredential


partner_manager = PartnerManager()

# auto_error=False: we raise our own HTTPException below with our own
# message, rather than FastAPI's generic one, and never distinguish "missing
# header" from "wrong scheme" from "unknown token" in what we tell the
# caller (see docstring). Declaring this as a proper HTTPBearer dependency
# — rather than reading a raw "authorization" string header — is also what
# makes /docs render a real bearer-auth "Authorize" button: a plain Header()
# param shows up as a free-text field per endpoint instead, which Swagger UI
# has historically been unreliable about actually sending.
_bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_partner(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme)
) -> PartnerCredential:
    """
    Resolve the calling partner's credential from the Authorization header.
    Expects "Authorization: Bearer <token>". Raises 401 on anything invalid —
    missing header, wrong scheme, unknown token, or a deactivated
    credential/partner — without distinguishing which, so as not to help an
    attacker enumerate valid tokens.
    """
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail={
                "category": "authentication",
                "message": "Missing or malformed Authorization header. Expected: Bearer <token>",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials.strip()
    credential = partner_manager.authenticate(token)

    if not credential:
        raise HTTPException(
            status_code=401,
            detail={"category": "authentication", "message": "Invalid or inactive API credential"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    return credential


def require_batch_enabled(credential: PartnerCredential) -> None:
    """Call from a /v1/batches route after resolving the credential via
    get_current_partner. Raises 403 if this credential isn't batch-enabled."""
    if not credential.batch_enabled:
        raise HTTPException(
            status_code=403,
            detail={
                "category": "authorization",
                "message": "This credential is not enabled for batch submission. "
                            "Contact Sustaine to request batch access.",
            },
        )


# ── §11 rate limiting / §10 sandbox ──────────────────────────────────────────
#
# A simple in-memory fixed-window limiter — resets on a process restart,
# which is fine for what this exists to do: contain a runaway loop while the
# service is live, not enforce a durable quota (that's §8's persisted
# analysis records — a separate concern, already built). Bucketed per
# (partner_id, sandbox), not per-credential: a partner's sandbox and
# production traffic never share a ceiling, since §10 deliberately gives
# them different ones, but two production credentials under the same
# partner DO share one bucket — the limit is per-partner per §11, not a way
# to get more headroom by minting more credentials.

RATE_LIMIT_WINDOW_SECONDS = 60
SANDBOX_DEFAULT_LIMIT_PER_MINUTE = 20
PRODUCTION_DEFAULT_LIMIT_PER_MINUTE = 300

_rate_limit_lock = Lock()
_rate_limit_state: Dict[str, Tuple[int, float]] = {}  # bucket_key -> (count, window_start)


def _rate_limit_for(credential: PartnerCredential) -> int:
    """A credential's effective requests-per-minute ceiling. credential.
    rate_limit_per_minute is a Sustaine-only override (nothing partner-facing
    reads or writes it); otherwise sandbox gets a much lower default than
    production, per §10's resolved decision."""
    if credential.rate_limit_per_minute:
        return credential.rate_limit_per_minute
    return SANDBOX_DEFAULT_LIMIT_PER_MINUTE if credential.sandbox else PRODUCTION_DEFAULT_LIMIT_PER_MINUTE


def check_rate_limit(credential: PartnerCredential) -> Dict[str, str]:
    """
    Call after resolving the credential via get_current_partner, before
    doing any real work. Raises 429 with Retry-After + the same X-RateLimit-*
    headers when the bucket's limit is exceeded for this window; otherwise
    returns those headers for the caller to attach to a normal response, per
    §11 ("returned in response headers (limit, remaining, reset)" on every
    call, not just a rejected one).
    """
    limit = _rate_limit_for(credential)
    bucket_key = f"{credential.partner_id}:{'sandbox' if credential.sandbox else 'prod'}"
    now = time.time()

    with _rate_limit_lock:
        count, window_start = _rate_limit_state.get(bucket_key, (0, now))
        if now - window_start >= RATE_LIMIT_WINDOW_SECONDS:
            count, window_start = 0, now
        count += 1
        _rate_limit_state[bucket_key] = (count, window_start)

    reset_at = int(window_start + RATE_LIMIT_WINDOW_SECONDS)
    remaining = max(0, limit - count)
    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_at),
    }

    if count > limit:
        retry_after = max(1, reset_at - int(now))
        headers["Retry-After"] = str(retry_after)
        headers["X-RateLimit-Remaining"] = "0"
        raise HTTPException(
            status_code=429,
            detail={
                "category": "rate_limited",
                "message": f"Rate limit exceeded ({limit}/min for this credential). Retry after {retry_after}s.",
            },
            headers=headers,
        )

    return headers


# ── Bill-parse rate limiting ─────────────────────────────────────────────────
#
# Deliberately separate from check_rate_limit above, and much tighter.
# /v1/analyses is deterministic compute — cheap at any volume. Bill parsing
# calls the Anthropic API on every single request, so every call is real,
# uncapped dollar cost on Sustaine's account until this function exists. A
# per-minute window alone doesn't bound that — sustained low-and-slow use
# all day still adds up — so this enforces a daily ceiling too, on top of
# the per-minute burst limit. Both are checked per request; a partner must
# clear both. No per-credential override exists yet (unlike check_rate_
# limit's rate_limit_per_minute) — these are fixed defaults for the current
# small number of eval partners, not meant to scale unexamined.

BILL_PARSE_WINDOW_SECONDS = 60
BILL_PARSE_DAY_SECONDS = 24 * 60 * 60
BILL_PARSE_SANDBOX_PER_MINUTE = 3
BILL_PARSE_PRODUCTION_PER_MINUTE = 10
BILL_PARSE_SANDBOX_PER_DAY = 20
BILL_PARSE_PRODUCTION_PER_DAY = 200

_bill_parse_rate_limit_lock = Lock()
_bill_parse_minute_state: Dict[str, Tuple[int, float]] = {}
_bill_parse_day_state: Dict[str, Tuple[int, float]] = {}


def check_bill_parse_rate_limit(credential: PartnerCredential) -> Dict[str, str]:
    """
    Call after resolving the credential via get_current_partner, before
    touching the Anthropic API. Raises 429 (daily cap checked first, since
    it's the one that actually bounds cost) when either window is
    exceeded; otherwise returns rate-limit headers for the caller to
    attach to a normal response. Bucketed per (partner_id, sandbox), same
    reasoning as check_rate_limit.
    """
    sandbox = credential.sandbox
    minute_limit = BILL_PARSE_SANDBOX_PER_MINUTE if sandbox else BILL_PARSE_PRODUCTION_PER_MINUTE
    day_limit = BILL_PARSE_SANDBOX_PER_DAY if sandbox else BILL_PARSE_PRODUCTION_PER_DAY
    bucket_key = f"{credential.partner_id}:{'sandbox' if sandbox else 'prod'}"
    now = time.time()

    with _bill_parse_rate_limit_lock:
        m_count, m_start = _bill_parse_minute_state.get(bucket_key, (0, now))
        if now - m_start >= BILL_PARSE_WINDOW_SECONDS:
            m_count, m_start = 0, now
        m_count += 1
        _bill_parse_minute_state[bucket_key] = (m_count, m_start)

        d_count, d_start = _bill_parse_day_state.get(bucket_key, (0, now))
        if now - d_start >= BILL_PARSE_DAY_SECONDS:
            d_count, d_start = 0, now
        d_count += 1
        _bill_parse_day_state[bucket_key] = (d_count, d_start)

    headers = {
        "X-RateLimit-Limit": str(minute_limit),
        "X-RateLimit-Remaining": str(max(0, minute_limit - m_count)),
        "X-RateLimit-Reset": str(int(m_start + BILL_PARSE_WINDOW_SECONDS)),
        "X-RateLimit-Daily-Limit": str(day_limit),
        "X-RateLimit-Daily-Remaining": str(max(0, day_limit - d_count)),
    }

    if d_count > day_limit:
        retry_after = max(1, int(d_start + BILL_PARSE_DAY_SECONDS - now))
        headers["Retry-After"] = str(retry_after)
        raise HTTPException(
            status_code=429,
            detail={
                "category": "rate_limited",
                "message": f"Daily bill-parse limit exceeded ({day_limit}/day for this credential). Retry after {retry_after}s.",
            },
            headers=headers,
        )

    if m_count > minute_limit:
        retry_after = max(1, int(m_start + BILL_PARSE_WINDOW_SECONDS - now))
        headers["Retry-After"] = str(retry_after)
        raise HTTPException(
            status_code=429,
            detail={
                "category": "rate_limited",
                "message": f"Rate limit exceeded ({minute_limit}/min for this credential). Retry after {retry_after}s.",
            },
            headers=headers,
        )

    return headers
