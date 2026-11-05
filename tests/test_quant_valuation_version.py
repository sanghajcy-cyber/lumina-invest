"""QUANT_VALUATION_VERSION: 기본은 기존 valuation_metrics, 지정할 때만 새 테이블, 릴리스가 다르면 실패 (DB 없이 검증)."""
from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services import quant_financials as qf

D = datetime.date
VERSION = "policy_d_v3"
SHA = "c" * 64
ENV = qf.ENV_VALUATION_VERSION


def _release(**kw):
    base = dict(valuation_version=VERSION, strategy_version="composite_v2", b5_sha256=SHA, release_id="r1", status="ready",
                as_of_min=D(2023, 1, 31), as_of_max=D(2026, 7, 31))
    return NS(**{**base, **kw})


def _scores(**kw):
    return NS(**{**dict(strategy_version="composite_v2", b5_sha256=SHA), **kw})


def _row(**kw):
    base = dict(stock_code="005930", as_of_date=D(2026, 7, 31), valuation_version=VERSION, market_price_date=D(2026, 7, 31),
                per=10.0, pbr=1.0, pcr=5.0, psr=0.5, psr_status="ok", psr_is_fallback=False, psr_period_lag_months=0,
                psr_source_period_end="2026-03", revenue_ttm=100.0, revenue_status="ok", revenue_source_fiscal_year=2026,
                revenue_source_report_period="1Q", revenue_source_precision="EXACT", revenue_current_rcept_no="20260515000001",
                revenue_current_rcept_dt=D(2026, 5, 15), revenue_prior_annual_rcept_no="20260310000002",
                revenue_prior_annual_rcept_dt=D(2026, 3, 10), revenue_prior_same_period_rcept_no="20250515000003",
                revenue_prior_same_period_rcept_dt=D(2025, 5, 15), policy_state="none")
    return NS(**{**base, **kw})


def _one(value):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=value))


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


@pytest.fixture
def versioned(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", VERSION)


# 설정

def test_env_name_is_stable():
    assert ENV == "QUANT_VALUATION_VERSION"


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_default_is_existing_table(monkeypatch, raw):
    monkeypatch.delenv(ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    assert qf._configured_valuation_version("composite_v2") is None


def test_explicit_version_is_used_and_stripped(monkeypatch):
    monkeypatch.setenv(ENV, f"  {VERSION} ")
    assert qf._configured_valuation_version("composite_v2") == VERSION


def test_unsupported_version_fails_startup(monkeypatch):
    monkeypatch.setenv(ENV, "policy_x")
    with pytest.raises(ValueError, match="지원하지 않는"):
        qf._configured_valuation_version("composite_v2")


def test_version_needs_composite_v2_as_default_strategy(monkeypatch):
    monkeypatch.setenv(ENV, VERSION)
    with pytest.raises(ValueError, match="composite_v2"):
        qf._configured_valuation_version("composite_v1")


def test_composite_v1_never_uses_new_table(versioned):
    assert not qf._uses_versioned_valuation("composite_v1") and qf._uses_versioned_valuation("composite_v2")


def test_unset_version_uses_existing_table_for_v2(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", None)
    assert not qf._uses_versioned_valuation("composite_v2")


# 릴리스 일치

def _check(release, scores, as_of=None):
    return asyncio.run(qf._require_release(_db(_one(release), _one(scores)), as_of))


def test_same_b5_passes(versioned):
    assert _check(_release(), _scores()).b5_sha256 == SHA


@pytest.mark.parametrize("release,scores,message", [
    (None, _scores(), "적재되지 않았다"),                                  # 신규 데이터 미적재
    (_release(status="loading"), _scores(), "적재되지 않았다"),             # 적재 중
    (_release(strategy_version="composite_v1"), _scores(), "점수 버전"),
    (_release(), None, "릴리스 기록"),
    (_release(), _scores(b5_sha256="a" * 64), "B5가 다르다"),               # composite_v2만 갱신
    (_release(b5_sha256="a" * 64), _scores(), "B5가 다르다"),               # valuation만 변경
])
def test_mixed_release_fails(versioned, release, scores, message):
    with pytest.raises(qf.ValuationReleaseError, match=message):
        _check(release, scores)


@pytest.mark.parametrize("as_of", [D(2026, 8, 31), D(2022, 12, 30)])
def test_date_outside_release_fails(versioned, as_of):
    with pytest.raises(qf.ValuationReleaseError, match="밸류에이션이"):
        _check(_release(), _scores(), as_of)


# 조회

def _result_rows(rows):
    return MagicMock(all=MagicMock(return_value=rows))


def _factor():
    return NS(composite_score=70.0, composite_rank=1, peg=1.2)


def _company():
    return NS(stock_code="005930", company_name="삼성전자")


def _screen(valuation, **kw):
    db = _db(_one(_release()), _one(_scores()), _result_rows([(_factor(), _company(), valuation)]))
    args = dict(strategy_version="composite_v2", as_of_date=D(2026, 7, 31), **kw)
    return db, asyncio.run(qf.screen_by_composite_score(db, **args))


def test_screen_versioned_joins_same_date_and_version(versioned):
    db, out = _screen(_row())
    compiled = db.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "valuation_metrics_versioned" in sql and "valuation_metrics.as_of_date" not in sql
    assert VERSION in compiled.params.values()
    assert out["valuation_as_of_date"] == "2026-07-31" and out["valuation_version"] == VERSION


def test_screen_returns_psr_as_stored_without_recalculation(versioned):
    _, out = _screen(_row(psr=0.123456789012345, revenue_ttm=7.0))
    assert out["items"][0]["psr"] == 0.123456789012345


def test_screen_keeps_existing_item_keys(versioned):
    _, out = _screen(_row())
    assert {"stock_code", "company_name", "composite_score", "composite_rank", "peg", "per", "pbr"} <= set(out["items"][0])


def test_fallback_is_marked_with_period_and_price_date(versioned):
    d = _screen(_row(psr_is_fallback=True, psr_period_lag_months=9, psr_source_period_end="2025-06"))[1]["items"][0]["valuation_detail"]
    assert d["psr_is_fallback"] is True and d["psr_period_lag_months"] == 9
    assert d["psr_source_period_end"] == "2025-06" and d["market_price_date"] == "2026-07-31"


def test_missing_psr_stays_missing_with_status(versioned):
    item = _screen(_row(psr=None, psr_status="non_positive_denominator", revenue_ttm=-5.0))[1]["items"][0]
    assert item["psr"] is None and item["valuation_detail"]["psr_status"] == "non_positive_denominator"


def test_annual_row_has_no_prior_filings(versioned):
    filings = _screen(_row(revenue_prior_annual_rcept_no=None, revenue_prior_annual_rcept_dt=None,
                           revenue_prior_same_period_rcept_no=None, revenue_prior_same_period_rcept_dt=None))[1]["items"][0]["valuation_detail"]["filings"]
    assert filings["current"]["rcept_dt"] == "2026-05-15" and filings["prior_annual"] is None


def test_screen_refuses_missing_valuation_row(versioned):
    with pytest.raises(qf.ValuationReleaseError, match="행이 없다"):
        _screen(None)


def test_max_per_filters_new_table(versioned):
    db, _ = _screen(_row(), max_per=20.0)
    assert "valuation_metrics_versioned.per <=" in str(db.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect()))


def test_composite_v1_screen_ignores_version_setting(versioned):
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result_rows([]))
    out = asyncio.run(qf.screen_by_composite_score(db, strategy_version="composite_v1", as_of_date=D(2026, 8, 1)))
    assert db.execute.await_count == 1 and "valuation_version" not in out


def test_unset_version_keeps_response_shape(monkeypatch):
    monkeypatch.setattr(qf, "VALUATION_VERSION", None)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result_rows([(_factor(), _company(), NS(per=10.0, pbr=1.0))]))
    out = asyncio.run(qf.screen_by_composite_score(db, strategy_version="composite_v2", as_of_date=D(2026, 7, 31)))
    assert db.execute.await_count == 1 and set(out) == {"as_of_date", "valuation_as_of_date", "strategy_version", "items"}
    assert out["valuation_as_of_date"] == "2026-08-01" and set(out["items"][0]) == {"stock_code", "company_name", "composite_score", "composite_rank", "peg", "per", "pbr"}


def _scalars(rows):
    return MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=rows))))


def test_stock_series_versioned_keeps_keys_and_adds_detail(versioned, monkeypatch):
    monkeypatch.setattr(qf, "DEFAULT_STRATEGY_VERSION", "composite_v2")
    rows = asyncio.run(qf.list_valuation_metrics(_db(_one(_release()), _one(_scores()), _scalars([_row()])), "005930"))
    assert set(rows[0]) == {"per", "pbr", "pcr", "psr", "as_of_date", "financial_as_of_date", "valuation_detail"}
    assert rows[0]["as_of_date"] == "2026-07-31"


def test_stock_series_refuses_mixed_release(versioned, monkeypatch):
    monkeypatch.setattr(qf, "DEFAULT_STRATEGY_VERSION", "composite_v2")
    with pytest.raises(qf.ValuationReleaseError):
        asyncio.run(qf.list_valuation_metrics(_db(_one(_release()), _one(_scores(b5_sha256="a" * 64))), "005930"))
