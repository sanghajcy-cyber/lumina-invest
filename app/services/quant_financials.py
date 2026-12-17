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

from sqlalchemy import desc, func, nullslast, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Company,
    CompanySectorSnapshot,
    FactorScore,
    FactorScoreContextRelease,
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


# ── F1 재무·Composite 종목 선정 (release / selection / sectors) ─────────────
# 기존 전략 규칙(api-test1 app/repositories/score_repository.py _compute_composite_rank, run_pit_score_portfolio_backtest.select_holdings):
#   기준일별 WICS 대분류 안에서 wics_code·composite_score 가 모두 있는 종목(KOSPI+KOSDAQ)만 순위(min, 공동 순위),
#   composite_top_pct = rank / 업종 적격 모집단 수 × 100, Top20 = ≤ 20, Top30 = ≤ 30(경계 포함).
# 여기서는 DB 에 저장된 rank·top_pct 를 그대로 쓰고 다시 계산하지 않는다. 시장·업종은 표시 필터일 뿐 순위를 바꾸지 않는다.

SELECTION_STRATEGIES = ("composite_v2", "composite_v1")
TOP_PCT_MODES = {"20": 20.0, "30": 30.0, "all": None}
MARKETS = ("KOSPI", "KOSDAQ")
WICS_RE = __import__("re").compile(r"^G[0-9]{2}$")
V1_NOTE = ("composite_v1 은 비 PIT 기존 점수(참고·비교용)다. 업종은 같은 기준일 company_sector_snapshots 에서 가져오며, 저장된 순위·상위 비율과 "
           "모집단 수가 일치함을 검증했다(F1-DEV). 기준일별 시장 정보가 없어 시장 필터는 제공하지 않는다.")


class SelectionParamError(ValueError):
    """지원하지 않는 파라미터·기준일. 422 로 거부한다(조용히 대체하지 않는다)."""


def _iso(v):
    return v.isoformat() if v is not None else None


async def _score_dates(db: AsyncSession, strategy_version: str, lo=None, hi=None) -> list[datetime.date]:
    stmt = select(FactorScore.as_of_date).where(FactorScore.strategy_version == strategy_version).distinct()
    if lo is not None:
        stmt = stmt.where(FactorScore.as_of_date >= lo, FactorScore.as_of_date <= hi)
    return sorted((await db.execute(stmt)).scalars().all())


async def _v2_release_state(db: AsyncSession) -> dict:
    """composite_v2 릴리스 일치 판정. 원장 3개(valuation_versions·factor_score_releases·factor_score_context_releases)가 같은 B5·릴리스여야 한다."""
    reasons = []
    if VALUATION_VERSION is None:
        return dict(consistent=False, reasons=["QUANT_VALUATION_VERSION 이 지정되지 않아 composite_v2 릴리스 검사를 할 수 없다"], vv=None, fsr=None, ctx=None)
    vv = (await db.execute(select(ValuationVersion).where(ValuationVersion.valuation_version == VALUATION_VERSION))).scalar_one_or_none()
    fsr = (await db.execute(select(FactorScoreRelease).where(FactorScoreRelease.strategy_version == VERSIONED_STRATEGY))).scalar_one_or_none()
    ctx = (await db.execute(select(FactorScoreContextRelease).where(FactorScoreContextRelease.strategy_version == VERSIONED_STRATEGY))).scalar_one_or_none()
    if vv is None or vv.status != "ready":
        reasons.append(f"밸류에이션 버전 {VALUATION_VERSION} 이 적재되지 않았다")
    elif vv.strategy_version != VERSIONED_STRATEGY:
        reasons.append(f"밸류에이션 버전의 점수 버전이 {vv.strategy_version} 이다")
    if fsr is None:
        reasons.append("composite_v2 점수 릴리스 기록이 없다")
    if ctx is None:
        reasons.append("종목 선정 참조 자료(factor_score_context)가 적재되지 않았다")
    elif ctx.status != "ready":
        reasons.append(f"종목 선정 참조 자료 상태가 {ctx.status} 이다")
    if vv is not None and fsr is not None and vv.b5_sha256 != fsr.b5_sha256:
        reasons.append(f"점수와 밸류에이션의 B5가 다르다: {fsr.b5_sha256[:12]} != {vv.b5_sha256[:12]}")
    if fsr is not None and vv is not None and fsr.release_id != vv.release_id:
        reasons.append(f"점수와 밸류에이션의 릴리스가 다르다: {fsr.release_id} != {vv.release_id}")
    if ctx is not None and fsr is not None and (ctx.b5_sha256 != fsr.b5_sha256 or ctx.release_id != fsr.release_id):
        reasons.append(f"참조 자료와 점수의 릴리스가 다르다: {ctx.release_id}/{ctx.b5_sha256[:12]} != {fsr.release_id}/{fsr.b5_sha256[:12]}")
    return dict(consistent=not reasons, reasons=reasons, vv=vv, fsr=fsr, ctx=ctx)


async def get_selection_release(db: AsyncSession, strategy_version: str) -> dict:
    """화면 상단 배지·기준일 목록. 항상 200 으로 상태를 알려 주고, 선정·업종 API 는 consistent=false 면 503 을 낸다."""
    if strategy_version not in SELECTION_STRATEGIES:
        raise SelectionParamError(f"지원하지 않는 strategy_version: {strategy_version!r} (지원: {list(SELECTION_STRATEGIES)})")
    if strategy_version == "composite_v1":
        dates = await _score_dates(db, "composite_v1")
        return dict(strategy_version="composite_v1", official=False, consistent=True, reasons=[], release_id=None, b5_sha256=None, valuation_version=None,
                    score_dates=[_iso(d) for d in dates], latest_score_date=_iso(dates[-1]) if dates else None, db_loaded_at=None, db_refreshed_at=None,
                    context=None, filters=dict(market=False, sector=True, top_pct=True), filter_notes=dict(market="composite_v1 은 기준일별 시장 정보가 검증되지 않았다"),
                    note=V1_NOTE)
    st = await _v2_release_state(db)
    vv, fsr, ctx = st["vv"], st["fsr"], st["ctx"]
    dates = await _score_dates(db, VERSIONED_STRATEGY, vv.as_of_min, vv.as_of_max) if (st["consistent"] and vv is not None) else []
    return dict(strategy_version=VERSIONED_STRATEGY, official=True, consistent=st["consistent"], reasons=st["reasons"],
                release_id=vv.release_id if vv else None, b5_sha256=vv.b5_sha256 if vv else None, valuation_version=VALUATION_VERSION,
                score_dates=[_iso(d) for d in dates], latest_score_date=_iso(dates[-1]) if dates else None,
                db_loaded_at=_iso(vv.loaded_at) if vv else None, db_refreshed_at=_iso(fsr.refreshed_at) if fsr else None,
                context=dict(release_id=ctx.release_id, b5_sha256=ctx.b5_sha256, row_count=ctx.row_count, manifest_sha256=ctx.manifest_sha256,
                             loaded_at=_iso(ctx.loaded_at), status=ctx.status) if ctx else None,
                filters=dict(market=True, sector=True, top_pct=True), filter_notes={},
                note="점수는 검토 완료 기준일까지의 공시만 반영한다. 운영 반영일 이후의 새 공시는 신규 검증 릴리스가 필요하다.")


_V2_SQL = text("""
select fs.stock_code, c.company_name, ctx.market, ctx.wics_code, ctx.wics_name, ctx.composite_rank_total,
       ctx.value_score_status, ctx.growth_score_status, ctx.composite_score_status, ctx.release_id as ctx_release_id,
       ctx.value_score_component_count, ctx.peg_status, ctx.peg_warning_flag,
       v.per_period_lag_months, v.pbr_period_lag_months, v.pcr_period_lag_months, v.psr_period_lag_months,
       v.per_source_period_end, v.pbr_source_period_end, v.pcr_source_period_end, v.psr_source_period_end,
       fs.value_score, fs.growth_score, fs.composite_score, fs.composite_rank, fs.composite_top_pct, fs.peg, fs.eps_growth_annual_pct,
       v.per, v.pbr, v.pcr, v.psr, v.per_status, v.pbr_status, v.pcr_status, v.psr_status, v.psr_is_fallback, v.market_price_date, (ctx.stock_code is not null) as has_ctx
from factor_scores fs
join companies c on c.stock_code = fs.stock_code
left join factor_score_context ctx on ctx.strategy_version = fs.strategy_version and ctx.stock_code = fs.stock_code and ctx.as_of_date = fs.as_of_date
left join valuation_metrics_versioned v on v.stock_code = fs.stock_code and v.as_of_date = fs.as_of_date and v.valuation_version = :vv
where fs.strategy_version = 'composite_v2' and fs.as_of_date = :d
""")
_V1_SQL = text("""
select fs.stock_code, c.company_name, null::varchar as market, ss.wics_code, ss.wics_name,
       fs.value_score, fs.growth_score, fs.composite_score, fs.composite_rank, fs.composite_top_pct, fs.peg, fs.eps_growth_annual_pct,
       v.per, v.pbr, v.pcr, v.psr
from factor_scores fs
join companies c on c.stock_code = fs.stock_code
left join company_sector_snapshots ss on ss.stock_code = fs.stock_code and ss.as_of_date = fs.as_of_date
left join valuation_metrics v on v.stock_code = fs.stock_code and v.as_of_date = fs.as_of_date
where fs.strategy_version = 'composite_v1' and fs.as_of_date = :d
""")


def _parse_selection(strategy_version, asof_date, top_pct, market, sector_wics_code):
    if strategy_version not in SELECTION_STRATEGIES:
        raise SelectionParamError(f"지원하지 않는 strategy_version: {strategy_version!r} (지원: {list(SELECTION_STRATEGIES)})")
    if top_pct not in TOP_PCT_MODES:
        raise SelectionParamError(f"top_pct 는 20, 30, all 중 하나다: {top_pct!r}")
    if market is not None and market not in MARKETS:
        raise SelectionParamError(f"market 은 KOSPI 또는 KOSDAQ 이다: {market!r}")
    if market is not None and strategy_version == "composite_v1":
        raise SelectionParamError("composite_v1 은 기준일별 시장 정보가 검증되지 않아 시장 필터를 지원하지 않는다")
    if sector_wics_code is not None and not WICS_RE.match(sector_wics_code):
        raise SelectionParamError(f"sector_wics_code 형식은 G 와 숫자 두 자리다(예: G45): {sector_wics_code!r}")
    if asof_date is not None:
        try:
            asof_date = datetime.date.fromisoformat(asof_date)
        except ValueError:
            raise SelectionParamError(f"asof_date 는 YYYY-MM-DD 형식이어야 한다: {asof_date!r}") from None
    return asof_date


async def _load_universe(db: AsyncSession, strategy_version: str, asof_date):
    """기준일 확정(지정값은 기준일 목록에 있어야 한다), 릴리스 검사, 그 기준일 전체 행. 반환 (date, release, rows)."""
    release = None
    if strategy_version == VERSIONED_STRATEGY:
        st = await _v2_release_state(db)
        if not st["consistent"]:
            raise ValuationReleaseError("; ".join(st["reasons"]))
        release = st
        dates = await _score_dates(db, VERSIONED_STRATEGY, st["vv"].as_of_min, st["vv"].as_of_max)
    else:
        dates = await _score_dates(db, "composite_v1")
    if not dates:
        raise ValuationReleaseError(f"{strategy_version} 점수 기준일이 없다")
    if asof_date is None:
        asof_date = dates[-1]
    elif asof_date not in dates:
        raise SelectionParamError(f"{strategy_version} 에 없는 기준일: {asof_date.isoformat()} (가능: {dates[0].isoformat()} ~ {dates[-1].isoformat()}, {len(dates)}개)")
    if strategy_version == VERSIONED_STRATEGY:
        rows = (await db.execute(_V2_SQL, {"d": asof_date, "vv": VALUATION_VERSION})).mappings().all()
        missing_ctx = sum(1 for r in rows if not r["has_ctx"])
        bad_rel = sum(1 for r in rows if r["has_ctx"] and r["ctx_release_id"] != release["ctx"].release_id)
        if missing_ctx or bad_rel:
            raise ValuationReleaseError(f"{asof_date} 참조 자료가 점수와 맞지 않는다: 참조 없음 {missing_ctx}행, 다른 릴리스 {bad_rel}행")
    else:
        rows = (await db.execute(_V1_SQL, {"d": asof_date})).mappings().all()
    return asof_date, release, [dict(r) for r in rows]


def _population(rows: list[dict], strategy_version: str) -> dict:
    """업종별 적격 모집단(저장된 top_pct 가 있는 행) 수. v2 는 참조 자료의 composite_rank_total 과 같아야 하고, 둘 다 rank·top_pct 와 맞아야 한다."""
    pop: dict = {}
    for r in rows:
        if r["composite_top_pct"] is not None:
            pop[r["wics_code"]] = pop.get(r["wics_code"], 0) + 1
    bad = 0
    for r in rows:
        if r["composite_top_pct"] is None:
            continue
        n = pop.get(r["wics_code"])
        if r["wics_code"] is None or n is None or r["composite_rank"] is None or r["composite_rank"] > n \
                or abs(float(r["composite_rank"]) * 100 / n - float(r["composite_top_pct"])) > 5.01e-5:
            bad += 1
        if strategy_version == VERSIONED_STRATEGY and r.get("composite_rank_total") != n:
            bad += 1
    if bad:
        raise ValuationReleaseError(f"저장된 순위·상위 비율이 업종 모집단과 맞지 않는 행 {bad}개 (자료를 표시하지 않는다)")
    return pop


# 점수 구성 요소(F1 최종 보완). 규칙은 api-test1 app/repositories/score_repository.py 그대로(여기서 점수를 다시 계산하지 않는다):
#  가치: 지표 유효 = 상태 ok & 값 > 0. 일반 업종은 유효 3개 이상이면 유효 지표 백분위의 단순 평균. 금융(G40)은 PBR 기준, PER 있으면 0.5/0.5, PCR·PSR 미사용.
#  성장: EPS 성장률(점수 산정 시 500% 상한)과 PEG(상태 ok & 값 > 0 & 경고 아님)의 백분위 평균, PEG 무효면 EPS 단독.
#  지표별 백분위 점수는 B5·DB 에 저장돼 있지 않아 내지 않는다(역산하지 않음).
VALUE_METRICS = ("per", "pbr", "pcr", "psr")
EPS_SCORE_CAP_PCT = 500.0
FINANCIAL_WICS = "G40"


def _components(r: dict, strategy_version: str) -> dict:
    if strategy_version != VERSIONED_STRATEGY:            # v1: 상태·경과 기간·유효 개수·PEG 상태가 원천에 없다 → 정보 없음(v2 값을 가져오지 않음)
        return dict(component_info="composite_v1: 지표 상태·유효 개수·PEG 상태·경과 기간 정보 없음")
    fin = r.get("wics_code") == FINANCIAL_WICS
    valid = {m: (r.get(f"{m}_status") == "ok" and r.get(m) is not None and float(r[m]) > 0) for m in VALUE_METRICS}
    n = sum(valid.values())
    if fin:
        inc = {m: valid[m] and m in ("per", "pbr") and valid["pbr"] for m in VALUE_METRICS}
        derived = (2 if valid["pbr"] and valid["per"] else 1 if valid["pbr"] else 0)
        weight = "PBR 0.5 + PER 0.5" if inc["per"] else ("PBR 단독" if inc["pbr"] else "성립 안 함(PBR 없음)")
        rule = "금융(G40): PBR 기준, PER 이 있으면 0.5/0.5. PCR·PSR 은 조회용(가치점수 미반영)"
    else:
        ok = n >= 3
        inc = {m: valid[m] and ok for m in VALUE_METRICS}
        derived = n
        weight = f"포함 지표 단순 평균(각 1/{n})" if ok else "성립 안 함(유효 3개 미만)"
        rule = "일반 업종: PER·PBR·PCR·PSR 중 유효(상태 ok·값>0) 3개 이상일 때 유효 지표 업종 내 백분위의 단순 평균"
    out = {f"{m}_valid": valid[m] for m in VALUE_METRICS}
    out.update({f"{m}_in_value_score": inc[m] for m in VALUE_METRICS})
    out.update(value_valid_count_rule=derived, value_component_check=(derived == r.get("value_score_component_count")), value_rule=rule, value_weight=weight)
    eps = _num(r.get("eps_growth_annual_pct"))
    peg = _num(r.get("peg"))
    peg_ok = r.get("peg_status") == "ok" and peg is not None and peg > 0 and not bool(r.get("peg_warning_flag"))
    out.update(eps_growth_score_input=(min(eps, EPS_SCORE_CAP_PCT) if eps is not None else None), eps_cap_applied=(eps is not None and eps > EPS_SCORE_CAP_PCT),
               eps_in_growth_score=(r.get("growth_score") is not None), peg_in_growth_score=(r.get("growth_score") is not None and peg_ok),
               growth_rule="EPS 성장률(산정용 500% 상한) 백분위와 PEG 백분위의 평균, PEG 무효·결측이면 EPS 단독, PEG 경고면 성장점수 없음",
               metric_percentile_scores=None)
    return out


def _item(r: dict, pop: dict, strategy_version: str = VERSIONED_STRATEGY) -> dict:
    out = {k: _num(r.get(k)) for k in ("stock_code", "company_name", "market", "wics_code", "wics_name", "value_score", "growth_score", "composite_score",
                                        "composite_rank", "composite_top_pct", "peg", "eps_growth_annual_pct", "per", "pbr", "pcr", "psr")}
    out["composite_rank_total"] = pop.get(r["wics_code"]) if r["composite_top_pct"] is not None else None
    for k in ("per_status", "pbr_status", "pcr_status", "psr_status", "psr_is_fallback", "value_score_status", "growth_score_status", "composite_score_status",
              "value_score_component_count", "peg_status", "peg_warning_flag",
              *[f"{m}_period_lag_months" for m in VALUE_METRICS], *[f"{m}_source_period_end" for m in VALUE_METRICS]):
        if k in r:
            out[k] = r[k]
    if r.get("market_price_date") is not None:
        out["market_price_date"] = r["market_price_date"].isoformat()
    for m in VALUE_METRICS:
        if out.get(f"{m}_period_lag_months") is not None:
            out[f"{m}_period_lag_months"] = int(out[f"{m}_period_lag_months"])
    out.update(_components(r, strategy_version))
    return out


def _diagnostics(rows: list[dict], pop: dict, selected: list[dict], threshold) -> dict:
    """선정 0건의 원인을 구분한다: 적격 종목 자체가 없음(자료 부족) / 적격 종목은 있으나 조건을 충족하는 업종 없음(정상 0건)."""
    eligible = sum(pop.values())
    no_comp = sum(1 for r in rows if r["composite_score"] is None)
    no_wics = sum(1 for r in rows if r["wics_code"] is None)
    no_growth = sum(1 for r in rows if r["growth_score"] is None)
    no_value = sum(1 for r in rows if r["value_score"] is None)
    if eligible == 0:
        kind = "NO_ELIGIBLE"
    elif not selected and threshold is not None:
        kind = "THRESHOLD_NOT_MET"
    else:
        kind = None
    best = min((float(r["composite_top_pct"]) for r in rows if r["composite_top_pct"] is not None), default=None)
    return dict(rows=len(rows), eligible=eligible, composite_missing=no_comp, growth_missing=no_growth, value_missing=no_value, wics_missing=no_wics,
                max_sector_population=max(pop.values()) if pop else 0, best_top_pct=best, zero_kind=kind)


async def get_selection(db: AsyncSession, strategy_version: str = VERSIONED_STRATEGY, asof_date: Optional[str] = None, top_pct: str = "20",
                        market: Optional[str] = None, sector_wics_code: Optional[str] = None) -> dict:
    d = _parse_selection(strategy_version, asof_date, top_pct, market, sector_wics_code)
    d, release, rows = await _load_universe(db, strategy_version, d)
    pop = _population(rows, strategy_version)
    th = TOP_PCT_MODES[top_pct]
    picked = [r for r in rows if r["composite_top_pct"] is not None and (th is None or float(r["composite_top_pct"]) <= th)]
    shown = [r for r in picked if (market is None or r["market"] == market) and (sector_wics_code is None or r["wics_code"] == sector_wics_code)]
    shown.sort(key=lambda r: (r["wics_code"] or "", r["composite_rank"] or 0, r["stock_code"]))
    by_market: dict = {}
    for r in picked:
        by_market[r["market"] or "UNKNOWN"] = by_market.get(r["market"] or "UNKNOWN", 0) + 1
    names = {r["wics_code"]: r["wics_name"] for r in rows if r["wics_code"]}
    by_sector = [dict(wics_code=w, wics_name=names.get(w), eligible_population=n, selected=sum(1 for r in picked if r["wics_code"] == w))
                 for w, n in sorted(pop.items())]
    rel = release["vv"] if release else None
    return dict(strategy_version=strategy_version, official=strategy_version == VERSIONED_STRATEGY, asof_date=d.isoformat(), top_pct=top_pct,
                filters=dict(market=market, sector_wics_code=sector_wics_code),
                rule=("WICS 대분류 내 composite_score 공동 순위(min) / 업종 적격 모집단 × 100 ≤ top_pct(경계 포함). 저장된 순위 그대로, 시장·업종은 표시 필터"
                      if th is not None else "업종 적격 모집단 전체(저장된 순위·상위 비율 표시)"),
                release=dict(release_id=rel.release_id, b5_sha256=rel.b5_sha256, valuation_version=VALUATION_VERSION, db_loaded_at=_iso(rel.loaded_at),
                             db_refreshed_at=_iso(release["fsr"].refreshed_at), context_manifest_sha256=release["ctx"].manifest_sha256) if rel else None,
                note=None if rel else V1_NOTE,
                counts=dict(selected_total=len(picked), selected_filtered=len(shown), by_market=by_market, by_sector=by_sector),
                diagnostics=_diagnostics(rows, pop, picked, th),
                items=[_item(r, pop, strategy_version) for r in shown])


async def get_selection_sectors(db: AsyncSession, strategy_version: str = VERSIONED_STRATEGY, asof_date: Optional[str] = None) -> dict:
    d = _parse_selection(strategy_version, asof_date, "all", None, None)
    d, release, rows = await _load_universe(db, strategy_version, d)
    pop = _population(rows, strategy_version)
    names = {r["wics_code"]: r["wics_name"] for r in rows if r["wics_code"]}
    out = []
    for w in sorted(set(names) | set(pop)):
        g = [r for r in rows if r["wics_code"] == w]
        el = [r for r in g if r["composite_top_pct"] is not None]
        out.append(dict(wics_code=w, wics_name=names.get(w), rows=len(g), eligible_population=pop.get(w, 0),
                        top20=sum(1 for r in el if float(r["composite_top_pct"]) <= 20), top30=sum(1 for r in el if float(r["composite_top_pct"]) <= 30),
                        top20_possible=pop.get(w, 0) >= 5, top30_possible=pop.get(w, 0) >= 4))
    unknown = [r for r in rows if r["wics_code"] is None]
    return dict(strategy_version=strategy_version, asof_date=d.isoformat(), release_id=release["vv"].release_id if release else None,
                sectors=out, unclassified_rows=len(unknown), diagnostics=_diagnostics(rows, pop, [r for r in rows if r["composite_top_pct"] is not None and float(r["composite_top_pct"]) <= 20], 20.0))
