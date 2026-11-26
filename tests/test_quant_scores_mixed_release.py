"""/scores 혼합 상태 차단(DB 없이 검증). composite_v2 에 밸류에이션 버전을 지정했으면 점수도 밸류에이션과 같은 B5 세대일 때만 낸다.
불일치면 점수 조회 자체를 하지 않고 503. composite_v1 과 정상 상태의 응답 스키마는 그대로다. (P1-5an 에서 발견한 결함의 독립 수정)
"""
from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database.postgres import get_pg_session
from app.lib.session import get_current_user
from app.routes import financials
from app.services import quant_financials as qf

D = datetime.date
SHA = "c" * 64


def _release(**kw):
    return NS(**{**dict(valuation_version="policy_d_v3", strategy_version="composite_v2", b5_sha256=SHA, release_id="r1", status="ready",
                        as_of_min=D(2023, 1, 31), as_of_max=D(2026, 7, 31), loaded_at=None), **kw})


def _one(v):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=v))


def _scalars(rows):
    return MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=rows))))


def _db(*results):
    db = MagicMock(); db.execute = AsyncMock(side_effect=list(results)); return db


# ── /scores 혼합 상태 차단 ─────────────────────────────────────────────

def test_scores_v2_blocked_when_scores_release_differs(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", "policy_d_v3")
    db = _db(_one(_release()), _one(NS(strategy_version="composite_v2", b5_sha256="d" * 64)))
    with pytest.raises(qf.ValuationReleaseError):
        asyncio.run(qf.list_factor_scores(db, "005930", strategy_version="composite_v2"))
    assert db.execute.await_count == 2          # 점수 조회 자체를 하지 않는다


def test_scores_v2_normal_restricted_to_release_range(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", "policy_d_v3")
    row = NS(strategy_version="composite_v2", eps_growth_annual_pct=1.0, peg=1.0, value_score=1.0, growth_score=1.0, composite_score=1.0,
             composite_rank=1, composite_top_pct=1.0, as_of_date=D(2026, 7, 31))
    db = _db(_one(_release()), _one(NS(strategy_version="composite_v2", b5_sha256=SHA)), _scalars([row]))
    out = asyncio.run(qf.list_factor_scores(db, "005930", strategy_version="composite_v2"))
    assert out[0]["as_of_date"] == "2026-07-31" and set(out[0]) == set(qf._FACTOR_COLUMNS) | {"as_of_date"}   # 응답 스키마 그대로
    sql = str(db.execute.await_args_list[2].args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "2023-01-31" in sql and "2026-07-31" in sql


def test_scores_v1_never_checks_release(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", "policy_d_v3")
    db = _db(_scalars([]))
    assert asyncio.run(qf.list_factor_scores(db, "005930", strategy_version="composite_v1")) == []
    assert db.execute.await_count == 1



def test_scores_route_503_on_mismatch(monkeypatch):
    app = FastAPI(); app.include_router(financials.router)
    app.dependency_overrides[get_pg_session] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: {"id": "t"}
    c = TestClient(app)

    async def mismatch(*a, **k):
        raise qf.ValuationReleaseError("점수와 밸류에이션의 B5가 다르다")
    monkeypatch.setattr(qf, "list_factor_scores", mismatch)
    r = c.get("/api/quant/financials/005930/scores")
    assert r.status_code == 503 and "B5" in r.json()["detail"]
