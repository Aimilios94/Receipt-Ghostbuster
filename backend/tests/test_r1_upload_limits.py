"""R1-01 (Swarm Attacker, PROVE) — M3: uploads have no size or pixel limit.

Every upload route reads the whole body into memory (`await file.read()`) with no cap,
and the image path only gets Pillow's default bomb check (an error above ~179M pixels,
a mere warning between ~89M and ~179M).

The fix contract these tests assume:
  * a byte cap in Settings, env MAX_UPLOAD_BYTES (`max_upload_bytes`), checked on
    /extract, /expenses/{id}/rescan and /bank/import (CSV and PDF) -> 413 when exceeded;
  * an image pixel cap below Pillow's warning zone, so a tiny file that decodes to a
    huge image is refused (a clean 4xx, or /extract's usual `readable: false`).

The tests patch the limit DOWN (1 KiB) and send ~2 KiB: they prove the rule, not the RAM.
Mock AI provider, repo stubbed with canary rows, no Supabase, no network, no keys.
Tests marked "guard" pass today; tests marked "M3" FAIL today and must PASS once fixed.
"""
from __future__ import annotations

import io
import struct
import warnings
import zlib

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import main
from app.auth import get_current_user_id
from app.config import get_settings
from app.routers import bank, extract
from app.services.extraction import is_readable_image

USER = "00000000-0000-4000-8000-0000000upl01"   # canary
LIMIT = 1024
EXPENSE_ID = "00000000-0000-4000-8000-00000000e001"


# ---------------------------------------------------------------- fake inputs

def _png(width: int, height: int, *, noise: bool = False) -> bytes:
    if noise:  # incompressible pixels -> a real ~2+ KiB image
        import random
        rnd = random.Random(1)
        img = Image.frombytes("RGB", (width, height), bytes(rnd.randrange(256) for _ in range(width * height * 3)))
    else:
        img = Image.new("RGB", (width, height), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _bomb_png(width: int, height: int) -> bytes:
    """A few dozen bytes whose header claims width x height pixels (1-bit grey)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + _chunk(b"IEND", b""))


SMALL_PNG = _png(8, 8)                       # ~70 bytes: a normal (tiny) photo
BIG_PNG = _png(32, 32, noise=True)           # ~3 KiB: over the patched 1 KiB limit
BOMB_150MP = _bomb_png(15_000, 10_000)       # 150M px: inside Pillow's "warning only" zone
BOMB_400MP = _bomb_png(20_000, 20_000)       # 400M px: Pillow already refuses this
SMALL_CSV = b"date,description,amount\n2026-11-01,CANARY SHOP,-12.50\n"
BIG_CSV = SMALL_CSV + b"".join(b"2026-11-02,CANARY ROW %04d,-1.00\n" % i for i in range(80))
BIG_PDF = b"%PDF-1.4\n%" + b"A" * 2048 + b"\n%%EOF\n"

assert len(SMALL_PNG) < LIMIT < len(BIG_PNG)
assert len(SMALL_CSV) < LIMIT < len(BIG_CSV) and len(BIG_PDF) > LIMIT


# ---------------------------------------------------------------- app under test

@pytest.fixture
def client(monkeypatch):
    for key in ("DEV_USER_ID", "SUPABASE_JWT_SECRET", "DEMO_READ_ONLY", "VERCEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("MAX_UPLOAD_BYTES", str(LIMIT))
    get_settings.cache_clear()

    # Repo stubs: nothing leaves the process. Return canary rows.
    r = extract.repo
    monkeypatch.setattr(r, "list_categories", lambda user_id: [{"name": "Groceries"}])
    monkeypatch.setattr(r, "find_duplicates", lambda *a, **k: [])
    monkeypatch.setattr(r, "upload_receipt", lambda *a, **k: "https://canary.invalid/r.jpg")
    monkeypatch.setattr(r, "insert_expense", lambda user_id, row: {"id": "exp-canary", **row})
    monkeypatch.setattr(r, "insert_line_items", lambda user_id, eid, rows: rows)
    monkeypatch.setattr(r, "insert_llm_trace", lambda *a, **k: None)
    monkeypatch.setattr(r, "update_expense", lambda user_id, eid, patch: {"id": eid, **patch})
    monkeypatch.setattr(r, "replace_line_items", lambda *a, **k: None)
    b = bank.repo
    monkeypatch.setattr(b, "list_bank_transactions", lambda user_id: [])
    monkeypatch.setattr(b, "update_bank_transaction", lambda *a, **k: None)
    monkeypatch.setattr(b, "insert_bank_statement", lambda user_id, row: {"id": "stmt-canary", **row})
    monkeypatch.setattr(b, "insert_bank_transactions", lambda user_id, rows: rows)
    monkeypatch.setattr(b, "delete_bank_statement", lambda *a, **k: None)

    # Auth is H1's business, not this file's: pin the user.
    main.app.dependency_overrides[get_current_user_id] = lambda: USER
    yield TestClient(main.app, raise_server_exceptions=False)
    main.app.dependency_overrides.pop(get_current_user_id, None)
    get_settings.cache_clear()


def _extract(c, data, name="receipt.png"):
    return c.post("/extract", files={"file": (name, data, "image/png")})


def _rescan(c, data, name="receipt.png"):
    return c.post(f"/expenses/{EXPENSE_ID}/rescan", files={"file": (name, data, "image/png")})


def _bank(c, data, name, ctype):
    return c.post("/bank/import", files={"file": (name, data, ctype)})


def _refused(r) -> bool:
    """A clean refusal: any 4xx, or /extract's existing `readable: false` answer."""
    if 400 <= r.status_code < 500:
        return True
    return r.status_code == 200 and r.json().get("readable") is False


# ---------------------------------------------------------------- guards (pass today)

def test_guard_small_receipt_still_extracts(client):
    r = _extract(client, SMALL_PNG)
    assert r.status_code == 200 and r.json()["readable"] is True


def test_guard_small_receipt_still_rescans(client):
    r = _rescan(client, SMALL_PNG)
    assert r.status_code == 200


def test_guard_small_csv_still_imports(client):
    r = _bank(client, SMALL_CSV, "statement.csv", "text/csv")
    assert r.status_code == 200 and r.json()["imported"] == 1


def test_guard_pillow_already_refuses_a_400mp_bomb():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert is_readable_image(BOMB_400MP) is False


# ---------------------------------------------------------------- M3 (fail today)

def test_m3_extract_rejects_oversized_upload_with_413(client):
    r = _extract(client, BIG_PNG)
    assert r.status_code == 413, f"{len(BIG_PNG)} bytes over a {LIMIT}-byte limit got {r.status_code}"


def test_m3_rescan_rejects_oversized_upload_with_413(client):
    r = _rescan(client, BIG_PNG)
    assert r.status_code == 413, f"{len(BIG_PNG)} bytes over a {LIMIT}-byte limit got {r.status_code}"


def test_m3_bank_import_csv_rejects_oversized_upload_with_413(client):
    r = _bank(client, BIG_CSV, "statement.csv", "text/csv")
    assert r.status_code == 413, f"{len(BIG_CSV)} bytes over a {LIMIT}-byte limit got {r.status_code}"


def test_m3_bank_import_pdf_rejects_oversized_upload_with_413(client):
    r = _bank(client, BIG_PDF, "statement.pdf", "application/pdf")
    assert r.status_code == 413, f"{len(BIG_PDF)} bytes over a {LIMIT}-byte limit got {r.status_code}"


def test_m3_image_guard_rejects_a_150mp_bomb():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert is_readable_image(BOMB_150MP) is False, (
            f"{len(BOMB_150MP)}-byte file claiming 15000x10000 px passes the image guard")


def test_m3_extract_refuses_a_150mp_bomb(client):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r = _extract(client, BOMB_150MP, "bomb.png")
    assert _refused(r), f"150MP bomb got {r.status_code} readable={r.json().get('readable')}"


def test_m3_rescan_refuses_a_150mp_bomb(client):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r = _rescan(client, BOMB_150MP, "bomb.png")
    assert 400 <= r.status_code < 500, f"150MP bomb on /rescan got {r.status_code}"
