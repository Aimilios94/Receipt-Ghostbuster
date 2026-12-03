"""Resolve the current owner (user_id) for a request.

Priority:
1. A Supabase JWT in the Authorization header, verified with SUPABASE_JWT_SECRET.
2. If there is no token AND DEV_USER_ID is set AND the environment is clearly local,
   fall back to that id (demo mode).
Otherwise 401.

"Clearly local" (Swarm R1-03, finding H1) means all three of:
  * SUPABASE_JWT_SECRET is NOT set (once real auth is configured, a token is required);
  * the TCP peer of the request is a loopback address (127.0.0.1 / ::1). Client-controlled
    headers (X-Forwarded-For, X-Real-IP, Host) are deliberately ignored;
  * the process is not on a hosting platform (VERCEL is not set).
Each use of the fallback logs a warning, so it can't run silently. This lets the app run end-to-end before the frontend auth is wired,
while still doing real verification the moment a secret + token are present.
"""
from __future__ import annotations

import ipaddress
import logging
import os

from fastapi import Depends, Header, HTTPException, Request

from .config import Settings, get_settings

log = logging.getLogger(__name__)


def _is_loopback(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def dev_fallback_refusal(request: Request, settings: Settings) -> str | None:
    """Why the DEV_USER_ID fallback may not be used for this request, or None if it may."""
    if settings.supabase_jwt_secret:
        return "SUPABASE_JWT_SECRET is set, so a token is required"
    if os.environ.get("VERCEL"):
        return "running on a hosting platform (VERCEL is set)"
    peer = request.client.host if request.client else None
    if not _is_loopback(peer):
        return f"request did not come from this machine (peer {peer!r})"
    return None


def get_current_user_id(
    request: Request,
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> str:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if token and settings.supabase_jwt_secret:
        import jwt  # PyJWT

        try:
            payload = jwt.decode(
                token,
                settings.supabase_jwt_secret,
                algorithms=["HS256"],
                audience="authenticated",
            )
        except jwt.PyJWTError as exc:  # pragma: no cover - exercised via API
            raise HTTPException(status_code=401, detail=f"Invalid token: {exc}") from exc
        sub = payload.get("sub")
        if not sub:
            raise HTTPException(status_code=401, detail="Token missing subject (sub).")
        return sub

    if settings.dev_user_id:
        refusal = dev_fallback_refusal(request, settings)
        if refusal is None:
            log.warning(
                "DEV_USER_ID demo fallback used: tokenless request from %s acts as %s. "
                "Localhost demo only; never set DEV_USER_ID on a reachable server.",
                request.client.host if request.client else None,
                settings.dev_user_id,
            )
            return settings.dev_user_id
        log.warning("DEV_USER_ID fallback refused: %s.", refusal)

    raise HTTPException(
        status_code=401,
        detail=(
            "Not authenticated. Send a Supabase JWT as 'Authorization: Bearer <token>' "
            "(requires SUPABASE_JWT_SECRET), or, on localhost only, set DEV_USER_ID in backend/.env for demo mode "
            "(refused when SUPABASE_JWT_SECRET is set or the caller is not on this machine)."
        ),
    )
