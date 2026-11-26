"""AI_Quant 정량 데이터 조회 서비스 레이어.

7개 PostgreSQL 테이블(companies, company_sector_snapshots, financial_facts,
financial_metrics, market_prices, valuation_metrics, factor_scores)에 대한
읽기 전용 조회를 담당한다. 질문분류(FastAPI) → 정량 질문 → 이 서비스를 거쳐
구조화된 dict를 반환하고, 최종 자연어 답변은 Ollama 레이어에서 생성한다.

financial_facts(원본 XBRL, 184만 행)는 여기서 직접 노출하지 않는다 — 서비스용
확정 지표는 financial_metrics/valuation_metrics이고, financial_facts는 필요
시(예: lineage 상세 조회) 별도 엔드포인트로 추가한다.
"""
from __future__ import annotations

import datetime
import os
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import desc, func, nullslast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Company,
    CompanySectorSnapshot,
    FactorScore,
    FactorScoreRelease,
    FinancialMetric,
    MarketPrice,
    ValuationMetric,
    ValuationMetricVersioned,
    ValuationVersion,
)

ENV_DEFAULT_STRATEGY_VERSION = "QUANT_DEFAULT_STRATEGY_VERSION"


def _default_strategy_version() -> str:
    """서비스 기본 strategy_version. 환경변수가 비어 있으면 composite_v1 (롤백 = 환경변수 제거 후 재시작).

    import 시점에 한 번 읽는다. 값을 바꾸려면 프로세스 재시작이 필요하다.
    """
    v = (os.environ.get(ENV_DEFAULT_STRATEGY_VERSION) or "").strip()
    return v or "composite_v1"


DEFAULT_STRATEGY_VERSION = _default_strategy_version()

ENV_VALUATION_VERSION = "QUANT_VALUATION_VERSION"
SUPPORTED_VALUATION_VERSIONS = frozenset({"policy_d_v3"})
VERSIONED_STRATEGY = "composite_v2"


class ValuationReleaseError(RuntimeError):
    """점수와 밸류에이션이 같은 릴리스가 아니다. 섞어 내보내지 않고 요청을 실패시킨다."""


def _configured_valuation_version(default_strategy: str) -> Optional[str]:
    """비어 있으면 None(기존 valuation_metrics). 롤백 = 환경변수 제거 후 재시작.

    import 시점에 한 번 읽는다. 지원하지 않는 버전이나 composite_v2가 아닌 기본 전략이면 기동을 실패시킨다.
    """
    v = (os.environ.get(ENV_VALUATION_VERSION) or "").strip()
    if not v:
        return None
    if v not in SUPPORTED_VALUATION_VERSIONS:
        raise ValueError(f"지원하지 않는 {ENV_VALUATION_VERSION}: {v!r} (지원: {sorted(SUPPORTED_VALUATION_VERSIONS)})")
    if default_strategy != VERSIONED_STRATEGY:
        raise ValueError(f"{ENV_VALUATION_VERSION}는 {ENV_DEFAULT_STRATEGY_VERSION}={VERSIONED_STRATEGY}에서만 쓸 수 있다")
    return v


VALUATION_VERSION = _configured_valuation_version(DEFAULT_STRATEGY_VERSION)


def _uses_versioned_valuation(strategy_version: str) -> bool:
    """버전을 지정했고 composite_v2일 때만 새 테이블을 쓴다. composite_v1은 언제나 valuation_metrics와 짝이다."""
    return VALUATION_VERSION is not None and strategy_version == VERSIONED_STRATEGY


async def _require_release(db: AsyncSession, as_of_date: Optional[datetime.date] = None) -> ValuationVersion:
    """밸류에이션과 composite_v2가 같은 B5에서 나왔는지 확인한다."""
    release = (await db.execute(
        select(ValuationVersion).where(ValuationVersion.valuation_version == VALUATION_VERSION)
    )).scalar_one_or_none()
    if release is None or release.status != "ready":
        raise ValuationReleaseError(f"밸류에이션 버전 {VALUATION_VERSION}이 적재되지 않았다")
    if release.strategy_version != VERSIONED_STRATEGY:
        raise ValuationReleaseError(f"밸류에이션 버전 {VALUATION_VERSION}의 점수 버전이 {release.strategy_version}이다")
    scores = (await db.execute(
        select(FactorScoreRelease).where(FactorScoreRelease.strategy_version == VERSIONED_STRATEGY)
    )).scalar_one_or_none()
    if scores is None:
        raise ValuationReleaseError(f"{VERSIONED_STRATEGY}의 릴리스 기록이 없다")
    if scores.b5_sha256 != release.b5_sha256:
        raise ValuationReleaseError(
            f"점수와 밸류에이션의 B5가 다르다: {scores.b5_sha256[:12]} != {release.b5_sha256[:12]}")
    if as_of_date is not None and not release.as_of_min <= as_of_date <= release.as_of_max:
        raise ValuationReleaseError(f"{as_of_date}의 밸류에이션이 {VALUATION_VERSION}에 없다")
    return release


def _valuation_detail(row: ValuationMetricVersioned, release: ValuationVersion) -> dict:
    """PSR의 출처. 값은 적재된 그대로이며 여기서 다시 계산하지 않는다."""
    return {
        "valuation_version": row.valuation_version,
        "release_id": release.release_id,
        "b5_sha256": release.b5_sha256,
        "market_price_date": row.market_price_date.isoformat(),
        "psr_status": row.psr_status,
        "psr_is_fallback": row.psr_is_fallback,
        "psr_period_lag_months": row.psr_period_lag_months,
        "psr_source_period_end": row.psr_source_period_end,
        "revenue_ttm": row.revenue_ttm,
        "revenue_status": row.revenue_status,
        "revenue_source_fiscal_year": row.revenue_source_fiscal_year,
        "revenue_source_report_period": row.revenue_source_report_period,
        "revenue_source_precision": row.revenue_source_precision,
        "filings": {
            "current": _filing(row.revenue_current_rcept_no, row.revenue_current_rcept_dt),
            "prior_annual": _filing(row.revenue_prior_annual_rcept_no, row.revenue_prior_annual_rcept_dt),
            "prior_same_period": _filing(row.revenue_prior_same_period_rcept_no, row.revenue_prior_same_period_rcept_dt),
        },
        "policy_state": row.policy_state,
    }


def _filing(rcept_no: Optional[str], rcept_dt: Optional[datetime.date]) -> Optional[dict]:
    return {"rcept_no": rcept_no, "rcept_dt": rcept_dt.isoformat() if rcept_dt else None} if rcept_no else None


def valuation_as_of_for(factor_as_of: datetime.date) -> datetime.date:
    """factor_scores.as_of_date 에 짝이 되는 valuation_metrics.as_of_date.

    valuation_metrics 는 월초(1일) 일자 체계다. composite_v1 은 같은 월초 일자를 쓰므로 그대로,
    composite_v2 는 선택일(월말)을 쓰므로 다음 달 1일의 valuation 과 짝지운다 (예: 2026-07-31 -> 2026-08-01).
    """
    if factor_as_of.day == 1:
        return factor_as_of
    if factor_as_of.month == 12:
        return datetime.date(factor_as_of.year + 1, 1, 1)
    return datetime.date(factor_as_of.year, factor_as_of.month + 1, 1)


def _num(v: Any) -> Any:
    """Decimal -> float (JSON 직렬화 용이하게). None은 그대로 통과."""
    if isinstance(v, Decimal):
        return float(v)
    return v


def _row_to_dict(row: Any, columns: list[str]) -> dict:
    return {c: _num(getattr(row, c)) for c in columns}


# ── companies / sector ──────────────────────────────────────────────

async def get_company(db: AsyncSession, stock_code: str) -> Optional[dict]:
    row = (await db.execute(
        select(Company).where(Company.stock_code == stock_code)
    )).scalar_one_or_none()
    if row is None:
        return None
    return {
        "stock_code": row.stock_code,
        "corp_code": row.corp_code,
        "company_name": row.company_name,
        "market": row.market,
        "listed_shares_latest": row.listed_shares_latest,
    }


async def get_latest_sector(db: AsyncSession, stock_code: str) -> Optional[dict]:
    row = (await db.execute(
        select(CompanySectorSnapshot)
        .where(CompanySectorSnapshot.stock_code == stock_code)
        .order_by(desc(CompanySectorSnapshot.as_of_date))
        .limit(1)
    )).scalar_one_or_none()
    if row is None:
        return None
    return {
        "as_of_date": row.as_of_date.isoformat(),
        "wics_code": row.wics_code,
        "wics_name": row.wics_name,
    }


async def _stock_codes_in_sector(db: AsyncSession, wics_code: str) -> set[str]:
    """각 종목의 '가장 최근' 섹터 스냅샷 기준으로 해당 WICS 섹터에 속하는
    종목코드 집합을 반환한다. (과거 특정 시점의 섹터 소속은 반영하지 않는
    단순화된 버전 — 필요 시 as_of_date 기준 as-of 조회로 확장 가능)"""
    subq = (
        select(
            CompanySectorSnapshot.stock_code,
            func.max(CompanySectorSnapshot.as_of_date).label("max_date"),
        )
        .group_by(CompanySectorSnapshot.stock_code)
        .subquery()
    )
    stmt = (
        select(CompanySectorSnapshot.stock_code)
        .join(
            subq,
            (CompanySectorSnapshot.stock_code == subq.c.stock_code)
            & (CompanySectorSnapshot.as_of_date == subq.c.max_date),
        )
        .where(CompanySectorSnapshot.wics_code == wics_code)
    )
    return set((await db.execute(stmt)).scalars().all())


# ── financial_metrics ───────────────────────────────────────────────

_METRICS_COLUMNS = [
    "fiscal_year", "report_period",
    "revenue_ttm", "net_income_ttm", "equity_latest", "operating_cash_flow_ttm",
]


async def list_financial_metrics(
    db: AsyncSession, stock_code: str,
    start: Optional[datetime.date] = None, end: Optional[datetime.date] = None,
    limit: int = 50,
) -> list[dict]:
    stmt = select(FinancialMetric).where(FinancialMetric.stock_code == stock_code)
    if start:
        stmt = stmt.where(FinancialMetric.as_of_date >= start)
    if end:
        stmt = stmt.where(FinancialMetric.as_of_date <= end)
    stmt = stmt.order_by(desc(FinancialMetric.as_of_date)).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    out = []
    for r in rows:
        d = _row_to_dict(r, _METRICS_COLUMNS)
        d["as_of_date"] = r.as_of_date.isoformat()
        d["period_end_date"] = r.period_end_date.isoformat() if r.period_end_date else None
        out.append(d)
    return out


async def get_latest_financial_metric(db: AsyncSession, stock_code: str) -> Optional[dict]:
    rows = await list_financial_metrics(db, stock_code, limit=1)
    return rows[0] if rows else None


# ── valuation_metrics ───────────────────────────────────────────────

_VALUATION_COLUMNS = ["per", "pbr", "pcr", "psr"]


async def list_valuation_metrics(
    db: AsyncSession, stock_code: str,
    start: Optional[datetime.date] = None, end: Optional[datetime.date] = None,
    limit: int = 50,
) -> list[dict]:
    if _uses_versioned_valuation(DEFAULT_STRATEGY_VERSION):
        return await _list_versioned_valuation(db, stock_code, start, end, limit)
    stmt = select(ValuationMetric).where(ValuationMetric.stock_code == stock_code)
    if start:
        stmt = stmt.where(ValuationMetric.as_of_date >= start)
    if end:
        stmt = stmt.where(ValuationMetric.as_of_date <= end)
    stmt = stmt.order_by(desc(ValuationMetric.as_of_date)).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    out = []
    for r in rows:
        d = _row_to_dict(r, _VALUATION_COLUMNS)
        d["as_of_date"] = r.as_of_date.isoformat()
        d["financial_as_of_date"] = r.financial_as_of_date.isoformat() if r.financial_as_of_date else None
        out.append(d)
    return out


async def _list_versioned_valuation(
    db: AsyncSession, stock_code: str,
    start: Optional[datetime.date], end: Optional[datetime.date], limit: int,
) -> list[dict]:
    release = await _require_release(db)
    v = ValuationMetricVersioned
    stmt = select(v).where(v.stock_code == stock_code, v.valuation_version == VALUATION_VERSION)
    if start:
        stmt = stmt.where(v.as_of_date >= start)
    if end:
        stmt = stmt.where(v.as_of_date <= end)
    rows = (await db.execute(stmt.order_by(desc(v.as_of_date)).limit(limit))).scalars().all()
    out = []
    for r in rows:
        d = _row_to_dict(r, _VALUATION_COLUMNS)
        d["as_of_date"] = r.as_of_date.isoformat()
        d["financial_as_of_date"] = r.as_of_date.isoformat()
        d["valuation_detail"] = _valuation_detail(r, release)
        out.append(d)
    return out


async def get_latest_valuation_metric(db: AsyncSession, stock_code: str) -> Optional[dict]:
    rows = await list_valuation_metrics(db, stock_code, limit=1)
    return rows[0] if rows else None


# ── market_prices ───────────────────────────────────────────────────

_PRICE_COLUMNS = ["open_price", "high_price", "low_price", "close_price",
                  "volume", "trade_value", "market_cap", "listed_shares"]


async def list_market_prices(
    db: AsyncSession, stock_code: str,
    start: Optional[datetime.date] = None, end: Optional[datetime.date] = None,
    limit: int = 252,
) -> list[dict]:
    stmt = select(MarketPrice).where(MarketPrice.stock_code == stock_code)
    if start:
        stmt = stmt.where(MarketPrice.trade_date >= start)
    if end:
        stmt = stmt.where(MarketPrice.trade_date <= end)
    stmt = stmt.order_by(desc(MarketPrice.trade_date)).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    out = []
    for r in rows:
        d = _row_to_dict(r, _PRICE_COLUMNS)
        d["trade_date"] = r.trade_date.isoformat()
        out.append(d)
    return out


async def get_latest_market_price(db: AsyncSession, stock_code: str) -> Optional[dict]:
    rows = await list_market_prices(db, stock_code, limit=1)
    return rows[0] if rows else None


# ── factor_scores ───────────────────────────────────────────────────

_FACTOR_COLUMNS = ["strategy_version", "eps_growth_annual_pct", "peg",
                   "value_score", "growth_score", "composite_score", "composite_rank",
                   "composite_top_pct"]


async def list_factor_scores(
    db: AsyncSession, stock_code: str,
    strategy_version: str = DEFAULT_STRATEGY_VERSION,
    start: Optional[datetime.date] = None, end: Optional[datetime.date] = None,
    limit: int = 50,
) -> list[dict]:
    """F1: composite_v2 에 밸류에이션 버전을 지정했으면 점수도 밸류에이션과 같은 B5 세대일 때만 낸다(불일치면 ValuationReleaseError → 503).
    기준일은 릴리스 범위(as_of_min~as_of_max)로 제한한다. composite_v1·버전 미지정 동작은 그대로다.
    검사와 조회의 경합은 라우트가 거는 REPEATABLE READ 스냅샷(routes/financials.py get_snapshot_session)으로 막는다."""
    stmt = select(FactorScore).where(
        FactorScore.stock_code == stock_code,
        FactorScore.strategy_version == strategy_version,
    )
    if _uses_versioned_valuation(strategy_version):
        release = await _require_release(db)
        stmt = stmt.where(FactorScore.as_of_date >= release.as_of_min, FactorScore.as_of_date <= release.as_of_max)
    if start:
        stmt = stmt.where(FactorScore.as_of_date >= start)
    if end:
        stmt = stmt.where(FactorScore.as_of_date <= end)
    stmt = stmt.order_by(desc(FactorScore.as_of_date)).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    out = []
    for r in rows:
        d = _row_to_dict(r, _FACTOR_COLUMNS)
        d["as_of_date"] = r.as_of_date.isoformat()
        out.append(d)
    return out


async def get_latest_factor_score(
    db: AsyncSession, stock_code: str, strategy_version: str = DEFAULT_STRATEGY_VERSION,
) -> Optional[dict]:
    rows = await list_factor_scores(db, stock_code, strategy_version=strategy_version, limit=1)
    return rows[0] if rows else None


# ── 종합 스냅샷 (질문분류 -> 정량 질문 라우팅의 기본 응답 단위) ────────

async def get_stock_snapshot(db: AsyncSession, stock_code: str) -> Optional[dict]:
    """한 종목의 최신 상태(기업정보+섹터+재무지표+밸류에이션+팩터스코어+시세)를
    한 번에 조회한다. '삼성전자 재무 어때?' 같은 단일 종목 정량 질문에 대응."""
    company = await get_company(db, stock_code)
    if company is None:
        return None
    return {
        "company": company,
        "sector": await get_latest_sector(db, stock_code),
        "financial_metrics": await get_latest_financial_metric(db, stock_code),
        "valuation_metrics": await get_latest_valuation_metric(db, stock_code),
        "factor_score": await get_latest_factor_score(db, stock_code),
        "latest_price": await get_latest_market_price(db, stock_code),
    }


# ── 스크리닝 (복합 조건 랭킹 질문) ───────────────────────────────────

async def screen_by_composite_score(
    db: AsyncSession,
    strategy_version: str = DEFAULT_STRATEGY_VERSION,
    as_of_date: Optional[datetime.date] = None,
    sector_wics_code: Optional[str] = None,
    max_per: Optional[float] = None,
    max_peg: Optional[float] = None,
    top_n: int = 20,
) -> dict:
    """composite_score 기준 상위 종목 스크리닝.
    as_of_date 미지정 시 factor_scores의 가장 최근 as_of_date를 자동 사용."""
    if as_of_date is None:
        as_of_date = (await db.execute(
            select(FactorScore.as_of_date)
            .where(FactorScore.strategy_version == strategy_version)
            .order_by(desc(FactorScore.as_of_date))
            .limit(1)
        )).scalar_one_or_none()
        if as_of_date is None:
            return {"as_of_date": None, "strategy_version": strategy_version, "items": []}

    versioned = _uses_versioned_valuation(strategy_version)
    release = await _require_release(db, as_of_date) if versioned else None
    valuation_model = ValuationMetricVersioned if versioned else ValuationMetric
    valuation_as_of = as_of_date if versioned else valuation_as_of_for(as_of_date)
    valuation_join = (valuation_model.stock_code == FactorScore.stock_code) & (valuation_model.as_of_date == valuation_as_of)
    if versioned:
        valuation_join = valuation_join & (ValuationMetricVersioned.valuation_version == VALUATION_VERSION)
    stmt = (
        select(FactorScore, Company, valuation_model)
        .join(Company, Company.stock_code == FactorScore.stock_code)
        .outerjoin(valuation_model, valuation_join)
        .where(
            FactorScore.strategy_version == strategy_version,
            FactorScore.as_of_date == as_of_date,
        )
    )
    if sector_wics_code:
        codes = await _stock_codes_in_sector(db, sector_wics_code)
        if not codes:
            return {"as_of_date": as_of_date.isoformat(), "strategy_version": strategy_version, "items": []}
        stmt = stmt.where(FactorScore.stock_code.in_(codes))
    if max_peg is not None:
        stmt = stmt.where(FactorScore.peg.isnot(None), FactorScore.peg <= max_peg)
    if max_per is not None:
        stmt = stmt.where(valuation_model.per.isnot(None), valuation_model.per <= max_per)

    # composite_score가 NULL인 종목(계산 불가)은 랭킹에서 제외.
    # PostgreSQL은 DESC 정렬 시 기본적으로 NULL을 맨 앞에 두므로 nullslast로 명시.
    stmt = stmt.where(FactorScore.composite_score.isnot(None))
    stmt = stmt.order_by(nullslast(desc(FactorScore.composite_score))).limit(top_n)
    rows = (await db.execute(stmt)).all()

    items = []
    for factor, company, valuation in rows:
        item = {
            "stock_code": company.stock_code,
            "company_name": company.company_name,
            "composite_score": _num(factor.composite_score),
            "composite_rank": factor.composite_rank,
            "peg": _num(factor.peg),
            "per": _num(valuation.per) if valuation else None,
            "pbr": _num(valuation.pbr) if valuation else None,
        }
        if versioned:
            if valuation is None:
                raise ValuationReleaseError(f"{company.stock_code} {as_of_date}의 밸류에이션 행이 없다")
            item["psr"] = valuation.psr
            item["valuation_detail"] = _valuation_detail(valuation, release)
        items.append(item)
    out = {"as_of_date": as_of_date.isoformat(), "valuation_as_of_date": valuation_as_of.isoformat(),
           "strategy_version": strategy_version, "items": items}
    if versioned:
        out["valuation_version"] = VALUATION_VERSION
    return out
