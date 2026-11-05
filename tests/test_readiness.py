"""/api/ready: 실제 DB 조회로 준비 상태를 판정한다 (DB 없이 검증)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from app.routes import health
from app.services import quant_financials as qf


class _Session:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


def _db(fail=None):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=fail, return_value=MagicMock(scalar_one=MagicMock(return_value="0022")))
    return db


def _call(monkeypatch, factory):
    monkeypatch.setattr(health, "get_session_factory", factory)
    out = asyncio.run(health.ready())
    return (out.status_code, json.loads(out.body)) if hasattr(out, "status_code") else (200, out)


def test_ready_reports_schema_when_db_answers(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", None)
    code, body = _call(monkeypatch, lambda: lambda: _Session(_db()))
    assert code == 200 and body["status"] == "ready" and body["alembic"] == "0022"


def test_ready_fails_when_postgres_was_never_connected(monkeypatch):
    def factory():
        raise RuntimeError("PostgreSQL not connected")
    code, body = _call(monkeypatch, factory)
    assert code == 503 and body["status"] == "not_ready" and body["reason"] == "RuntimeError"


def test_ready_fails_on_query_error(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", None)
    code, body = _call(monkeypatch, lambda: lambda: _Session(_db(ValueError("x"))))
    assert code == 503 and body["reason"] == "ValueError"


def test_ready_checks_release_when_version_is_set(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", "policy_d_v3")
    monkeypatch.setattr(qf, "_require_release", AsyncMock(return_value=NS(b5_sha256="c" * 64)))
    code, body = _call(monkeypatch, lambda: lambda: _Session(_db()))
    assert code == 200 and body["b5_sha256"] == "c" * 64


def test_ready_reports_release_mismatch(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", "policy_d_v3")
    monkeypatch.setattr(qf, "_require_release", AsyncMock(side_effect=qf.ValuationReleaseError("B5가 다르다")))
    code, body = _call(monkeypatch, lambda: lambda: _Session(_db()))
    assert code == 503 and "B5가 다르다" in body["reason"]
