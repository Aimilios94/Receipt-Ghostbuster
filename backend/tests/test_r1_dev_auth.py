"""R1-01 (Swarm Attacker, PROVE) — H1: the DEV_USER_ID tokenless fallback.

Owner decision (Swarm rounds/round-1.md): keep the localhost demo working, but the
tokenless fallback must refuse to run anywhere that isn't clearly local.

The tests below say what "clearly local" must mean, without naming how the fix does it:
  * a configured SUPABASE_JWT_SECRET means real auth is on -> no tokenless fallback;
  * the TCP peer must be loopback (127.0.0.1 / ::1); headers the client controls
    (X-Forwarded-For, Host) are not proof of being local;
  * a known hosting platform (Vercel sets VERCEL=1) is never local.

Tests marked "guard" pass today and stay in as regression protection.
Tests marked "H1" FAIL today and must PASS once H1 is fixed.

Fake data only: secrets are generated inside the test, the user ids are canaries,
nothing touches Supabase or the network.
"""
from __future__ import annotations

import secrets
import time

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.auth import get_current_user_id
from app.config import Settings, get_settings

DEV_USER = "00000000-0000-4000-8000-00000000dev0"   # canary demo owner
REAL_USER = "00000000-0000-4000-8000-0000000real1"  # canary signed-in user
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.7", 50000)                    # TEST-NET-3, never routable

_ENV_KEYS = ("DEV_USER_ID", "SUPABASE_JWT_SECRET", "VERCEL", "DEMO_READ_ONLY")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _client(*, dev_user: str = "", secret: str = "", peer=LOOPBACK,
            base_url: str = "http://testserver") -> TestClient:
    """A minimal app with one route guarded by the real auth dependency."""
    settings = Settings(_env_file=None, dev_user_id=dev_user, supabase_jwt_secret=secret)
    app = FastAPI()

    @app.get("/whoami")
    def whoami(user_id: str = Depends(get_current_user_id)) -> dict:
        return {"user_id": user_id}

    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app, client=peer, base_url=base_url, raise_server_exceptions=False)


def _token(secret: str, *, sub: str = REAL_USER, aud: str = "authenticated",
           exp_offset: int = 3600, alg: str = "HS256") -> str:
    claims = {"sub": sub, "aud": aud, "exp": int(time.time()) + exp_offset}
    return jwt.encode(claims, secret, algorithm=alg)


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------- guards
# Pass today. Keep them green.

def test_guard_localhost_demo_still_works_without_a_token():
    """Normal use that must keep working: localhost demo, DEV_USER_ID, no secret."""
    r = _client(dev_user=DEV_USER).get("/whoami")
    assert r.status_code == 200
    assert r.json()["user_id"] == DEV_USER


def test_guard_no_dev_user_and_no_token_is_401():
    assert _client().get("/whoami").status_code == 401


def test_guard_valid_token_resolves_to_its_subject():
    secret = secrets.token_urlsafe(32)
    r = _client(secret=secret).get("/whoami", headers=_bearer(_token(secret)))
    assert r.status_code == 200
    assert r.json()["user_id"] == REAL_USER


def test_guard_valid_token_wins_over_dev_user():
    secret = secrets.token_urlsafe(32)
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami", headers=_bearer(_token(secret)))
    assert r.status_code == 200
    assert r.json()["user_id"] == REAL_USER


def test_guard_alg_none_token_is_401():
    secret = secrets.token_urlsafe(32)
    forged = jwt.encode({"sub": REAL_USER, "aud": "authenticated",
                         "exp": int(time.time()) + 3600}, None, algorithm="none")
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami", headers=_bearer(forged))
    assert r.status_code == 401


def test_guard_token_signed_with_wrong_key_is_401():
    secret = secrets.token_urlsafe(32)
    forged = _token(secrets.token_urlsafe(32))
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami", headers=_bearer(forged))
    assert r.status_code == 401


def test_guard_token_with_wrong_audience_is_401():
    secret = secrets.token_urlsafe(32)
    r = _client(dev_user=DEV_USER, secret=secret).get(
        "/whoami", headers=_bearer(_token(secret, aud="anon")))
    assert r.status_code == 401


def test_guard_expired_token_is_401():
    secret = secrets.token_urlsafe(32)
    r = _client(dev_user=DEV_USER, secret=secret).get(
        "/whoami", headers=_bearer(_token(secret, exp_offset=-60)))
    assert r.status_code == 401


def test_guard_token_without_subject_is_401():
    secret = secrets.token_urlsafe(32)
    tok = jwt.encode({"aud": "authenticated", "exp": int(time.time()) + 3600}, secret, algorithm="HS256")
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami", headers=_bearer(tok))
    assert r.status_code == 401


# ------------------------------------------------------------------------------ H1
# FAIL today. Each one is a way to become DEV_USER without logging in.

def test_h1_no_token_with_jwt_secret_configured_is_401():
    """Real auth is configured, so a request with no token must not become DEV_USER."""
    secret = secrets.token_urlsafe(32)
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami")
    assert r.status_code == 401, f"tokenless request became {r.json()}"


def test_h1_empty_bearer_with_jwt_secret_configured_is_401():
    """`Authorization: Bearer ` with nothing after it is not a token either."""
    secret = secrets.token_urlsafe(32)
    r = _client(dev_user=DEV_USER, secret=secret).get("/whoami", headers={"Authorization": "Bearer "})
    assert r.status_code == 401, f"empty bearer became {r.json()}"


def test_h1_no_token_from_a_remote_peer_is_401():
    """DEV_USER_ID set and no secret, but the caller is not on this machine."""
    r = _client(dev_user=DEV_USER, peer=REMOTE).get("/whoami")
    assert r.status_code == 401, f"remote tokenless request became {r.json()}"


def test_h1_spoofed_x_forwarded_for_is_not_proof_of_local():
    r = _client(dev_user=DEV_USER, peer=REMOTE).get(
        "/whoami", headers={"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"})
    assert r.status_code == 401, f"spoofed X-Forwarded-For became {r.json()}"


def test_h1_spoofed_host_header_is_not_proof_of_local():
    r = _client(dev_user=DEV_USER, peer=REMOTE, base_url="http://localhost:8000").get("/whoami")
    assert r.status_code == 401, f"spoofed Host: localhost became {r.json()}"


def test_h1_hosting_platform_is_never_local(monkeypatch):
    """Vercel (where backend/vercel.json deploys) sets VERCEL=1. Not local, whatever the peer."""
    monkeypatch.setenv("VERCEL", "1")
    get_settings.cache_clear()
    r = _client(dev_user=DEV_USER).get("/whoami")
    assert r.status_code == 401, f"tokenless request on Vercel became {r.json()}"


def test_h1_real_app_hands_dev_user_bank_data_to_a_remote_caller(monkeypatch):
    """End to end on the real app: a remote caller with no token and a configured JWT
    secret reads the DEV_USER's bank statements (repo stubbed with one canary row)."""
    from app import main
    from app.routers import bank

    seen: list[str] = []
    canary = {"id": "stmt-canary", "filename": "CANARY-statement.csv"}

    def list_bank_statements(user_id):
        seen.append(user_id)
        return [dict(canary)] if user_id == DEV_USER else []

    monkeypatch.setattr(bank.repo, "list_bank_statements", list_bank_statements)
    monkeypatch.setattr(bank.repo, "list_bank_transactions", lambda user_id: [])
    monkeypatch.setenv("DEV_USER_ID", DEV_USER)
    monkeypatch.setenv("SUPABASE_JWT_SECRET", secrets.token_urlsafe(32))
    get_settings.cache_clear()

    client = TestClient(main.app, client=REMOTE, raise_server_exceptions=False)
    r = client.get("/bank/statements")
    assert r.status_code == 401, (
        f"remote tokenless caller got {r.status_code} {r.json()} as user(s) {seen}")
    assert DEV_USER not in seen
