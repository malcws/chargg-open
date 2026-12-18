"""
FastAPI middleware and dependencies for client authentication.
"""

import os
import time
from threading import Lock
from fastapi import Header, HTTPException, Request
from typing import Dict, Optional, Tuple
from client_manager import ClientManager, ClientConfig


# Global client manager instance
client_manager = ClientManager()


async def get_current_client(
    x_api_key: Optional[str] = Header(None, description="API key for client authentication")
) -> ClientConfig:
    """
    FastAPI dependency to extract and validate client from API key.
    In production (ENV=production), a valid API key is always required.
    """
    if not x_api_key and os.getenv("ENV") == "production":
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"}
        )

    client = client_manager.authenticate(x_api_key)
    if not client:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"}
        )
    return client


async def get_current_client_optional(
    x_api_key: Optional[str] = Header(None)
) -> ClientConfig:
    """
    Optional client authentication - returns default client if no API key provided.
    In production (ENV=production), a valid API key is always required.
    """
    if not x_api_key and os.getenv("ENV") == "production":
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"}
        )

    client = client_manager.authenticate(x_api_key)
    if not client:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"}
        )
    return client


def verify_utility_access(client: ClientConfig, utility: str) -> None:
    """
    Verify that a client has access to a specific utility.
    Raises HTTPException if access is denied.
    
    Usage in endpoints:
        verify_utility_access(client, facility_request.utility)
    """
    if not client_manager.authorize_utility(client, utility):
        raise HTTPException(
            status_code=403,
            detail=f"Access denied: Your account does not have access to utility '{utility}'. "
                   f"Allowed utilities: {', '.join(client.allowed_utilities) if client.allowed_utilities else 'None configured'}"
        )


def verify_segment_access(client: ClientConfig, segment: Optional[str]) -> None:
    """
    Verify that a client's access_scope (residential | business | both)
    permits analysis/pricing of a given rate-class segment. Mirrors
    verify_utility_access's fail-closed intent, applied to the
    residential/business split instead of the utility allowlist.

    This is the server-side half of auth-core.js's hasScopeAccess, which
    only gates page loads in the browser and is trivially bypassed by any
    direct API call — verify_utility_access alone never checked this.
    """
    if not client.is_segment_allowed(segment):
        raise HTTPException(
            status_code=403,
            detail=f"Access denied: Your account's access scope ('{client.access_scope}') "
                   f"does not include '{segment}' rate classes."
        )


def filter_utilities_by_access(client: ClientConfig, utilities: list) -> list:
    """
    Filter a list of utilities to only include those the client can access.
    
    Usage:
        all_utilities = get_all_utilities()
        allowed = filter_utilities_by_access(client, all_utilities)
    """
    # Blanket access only via the explicit all_utilities flag (superadmin,
    # or a client entry marked all_utilities: true) — never from an empty list.
    if client.all_utilities:
        return utilities

    return [u for u in utilities if client.is_utility_allowed(u)]


# ── Rate limiting for internal (non-partner) compute endpoints ──────────────
#
# Mirrors partner_auth.py's check_rate_limit for the /v1/* Partner API: a
# simple in-memory fixed-window limiter, per authenticated account
# (client.user_id), not per-IP. This isn't about throttling heavy legitimate
# use - admin tiers are exempt entirely - it exists so that systematically
# varying inputs to a non-admin-visible formula (annual_kwh, peak_kw,
# utility) and reading the outputs back, in order to reverse-engineer the
# formula's shape, is slow and conspicuous rather than free and instant.
# Same tradeoff already accepted for the partner limiter: resets on a
# process restart, and would under-count across multiple instances of this
# service - a non-issue today since it runs as a single instance.

INTERNAL_RATE_LIMIT_WINDOW_SECONDS = 60
INTERNAL_RATE_LIMIT_PER_MINUTE = 20
INTERNAL_RATE_LIMIT_EXEMPT_TIERS = {"superadmin", "partner_admin", "client_admin"}

_internal_rate_limit_lock = Lock()
_internal_rate_limit_state: Dict[str, Tuple[int, float]] = {}  # user_id -> (count, window_start)


def check_internal_rate_limit(client: ClientConfig) -> Dict[str, str]:
    """
    Call after resolving the client via get_current_client/
    get_current_client_optional, before doing any real work. Raises 429 with
    Retry-After + X-RateLimit-* headers once this account's per-minute limit
    is exceeded; otherwise returns those headers for the caller to attach to
    a normal response (same contract as partner_auth.py's check_rate_limit).

    superadmin/partner_admin/client_admin are exempt entirely and get back
    an empty dict - they aren't the threat model here and need to be able to
    do real bulk/testing work without hitting an artificial ceiling.
    """
    if client.tier in INTERNAL_RATE_LIMIT_EXEMPT_TIERS:
        return {}

    bucket_key = client.user_id
    now = time.time()

    with _internal_rate_limit_lock:
        count, window_start = _internal_rate_limit_state.get(bucket_key, (0, now))
        if now - window_start >= INTERNAL_RATE_LIMIT_WINDOW_SECONDS:
            count, window_start = 0, now
        count += 1
        _internal_rate_limit_state[bucket_key] = (count, window_start)

    reset_at = int(window_start + INTERNAL_RATE_LIMIT_WINDOW_SECONDS)
    remaining = max(0, INTERNAL_RATE_LIMIT_PER_MINUTE - count)
    headers = {
        "X-RateLimit-Limit": str(INTERNAL_RATE_LIMIT_PER_MINUTE),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_at),
    }

    if count > INTERNAL_RATE_LIMIT_PER_MINUTE:
        retry_after = max(1, reset_at - int(now))
        headers["Retry-After"] = str(retry_after)
        headers["X-RateLimit-Remaining"] = "0"
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({INTERNAL_RATE_LIMIT_PER_MINUTE}/min). Retry after {retry_after}s.",
            headers=headers,
        )

    return headers


# Admin-only dependency
async def get_admin_client(
    client: ClientConfig = Header(alias="get_current_client")
) -> ClientConfig:
    """
    Dependency that requires admin tier access.
    Use this for admin endpoints.
    """
    if client.tier not in ["admin", "development"]:
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )
    return client
