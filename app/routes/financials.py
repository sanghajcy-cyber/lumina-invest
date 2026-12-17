"""AI_Quant 정량 데이터 조회 API: PostgreSQL 7개 테이블(companies ~ factor_scores) 기반.

질문분류(FastAPI) → 정량 질문 → 이 라우터의 엔드포인트를 거쳐 조회된 결과가
Ollama 자연어 답변 생성 단계의 입력으로 쓰인다.
"""
from __future__ import annotations

import datetime
import os
from typing import AsyncIterator, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.postgres import get_pg_session
from app.lib.session import get_current_user
from app.services import quant_financials as svc

router = APIRouter(prefix="/api/quant/financials")

# F1: 재무·Composite 종목 선정 API 는 기능 플래그로 켠다(기본 꺼짐 → 404). 롤백 = 환경변수 제거 후 재시작.
SELECTION_FLAG_ENV = "QUANT_SELECTION_UI_ENABLED"


def _selection_enabled() -> None:
    if (os.environ.get(SELECTION_FLAG_ENV) or "").strip() != "1":
        raise HTTPException(404, "Not Found")


async def get_snapshot_session(db: AsyncSession = Depends(get_pg_session)) -> AsyncIterator[AsyncSession]:
    """F1: 릴리스 검사와 데이터 조회가 같은 DB 상태를 보도록 요청 트랜잭션을 REPEATABLE READ, READ ONLY 로 시작한다.
    (READ COMMITTED 에서는 검사와 조회 사이에 다른 릴리스가 커밋될 수 있다.) 시험의 mock 세션에는 아무것도 보내지 않는다."""
    if isinstance(db, AsyncSession):
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    yield db


def _parse_date(value: str | None, field: str) -> datetime.date | None:
    if value is None:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, f"{field}는 YYYY-MM-DD 형식이어야 합니다: {value}")


@router.get("/{stock_code}/snapshot")
async def stock_snapshot(
    stock_code: str,
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """종목 1건의 최신 정량 데이터 종합 스냅샷(기업정보/섹터/재무지표/밸류에이션/팩터스코어/시세)."""
    try:
        result = await svc.get_stock_snapshot(db, stock_code)
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))
    if result is None:
        raise HTTPException(404, f"companies에 없는 종목코드: {stock_code}")
    return result


@router.get("/{stock_code}/metrics")
async def stock_financial_metrics(
    stock_code: str,
    start: str | None = Query(None, description="YYYY-MM-DD"),
    end: str | None = Query(None, description="YYYY-MM-DD"),
    limit: int = Query(50, ge=1, le=500),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_pg_session),
):
    """재무지표(financial_metrics) 시계열. as_of_date 내림차순."""
    rows = await svc.list_financial_metrics(
        db, stock_code, start=_parse_date(start, "start"), end=_parse_date(end, "end"), limit=limit,
    )
    return {"stock_code": stock_code, "items": rows}


@router.get("/{stock_code}/valuation")
async def stock_valuation_metrics(
    stock_code: str,
    start: str | None = Query(None, description="YYYY-MM-DD"),
    end: str | None = Query(None, description="YYYY-MM-DD"),
    limit: int = Query(50, ge=1, le=500),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """밸류에이션(valuation_metrics: PER/PBR/PCR/PSR) 시계열."""
    try:
        rows = await svc.list_valuation_metrics(
            db, stock_code, start=_parse_date(start, "start"), end=_parse_date(end, "end"), limit=limit,
        )
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))
    return {"stock_code": stock_code, "items": rows}


@router.get("/{stock_code}/prices")
async def stock_market_prices(
    stock_code: str,
    start: str | None = Query(None, description="YYYY-MM-DD"),
    end: str | None = Query(None, description="YYYY-MM-DD"),
    limit: int = Query(252, ge=1, le=3000),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_pg_session),
):
    """KRX 일별 시세(market_prices) 시계열."""
    rows = await svc.list_market_prices(
        db, stock_code, start=_parse_date(start, "start"), end=_parse_date(end, "end"), limit=limit,
    )
    return {"stock_code": stock_code, "items": rows}


@router.get("/{stock_code}/scores")
async def stock_factor_scores(
    stock_code: str,
    strategy_version: str = Query(svc.DEFAULT_STRATEGY_VERSION),
    start: str | None = Query(None, description="YYYY-MM-DD"),
    end: str | None = Query(None, description="YYYY-MM-DD"),
    limit: int = Query(50, ge=1, le=500),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """Value/Growth/PEG/Composite 팩터 스코어(factor_scores) 시계열. composite_v2 는 밸류에이션과 같은 B5 세대일 때만(아니면 503)."""
    try:
        rows = await svc.list_factor_scores(
            db, stock_code, strategy_version=strategy_version,
            start=_parse_date(start, "start"), end=_parse_date(end, "end"), limit=limit,
        )
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))
    return {"stock_code": stock_code, "items": rows}


@router.get("/screen")
async def screen_stocks(
    strategy_version: str = Query(svc.DEFAULT_STRATEGY_VERSION),
    as_of_date: str | None = Query(None, description="YYYY-MM-DD, 미지정 시 최신"),
    sector_wics_code: str | None = Query(None),
    max_per: float | None = Query(None, ge=0),
    max_peg: float | None = Query(None, ge=0),
    top_n: int = Query(20, ge=1, le=200),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """composite_score 기준 상위 종목 스크리닝 (선택적 섹터/PER/PEG 필터)."""
    try:
        return await svc.screen_by_composite_score(
            db,
            strategy_version=strategy_version,
            as_of_date=_parse_date(as_of_date, "as_of_date"),
            sector_wics_code=sector_wics_code,
            max_per=max_per,
            max_peg=max_peg,
            top_n=top_n,
        )
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))


# ── F1 재무·Composite 종목 선정 ─────────────────────────────────────────────

Strategy = Literal["composite_v2", "composite_v1"]


@router.get("/release", dependencies=[Depends(_selection_enabled)])
async def selection_release(
    strategy_version: Strategy = Query("composite_v2"),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """종목 선정 화면의 릴리스·기준일 정보. 일치 여부(consistent)와 사유를 항상 200 으로 알려 준다."""
    try:
        return await svc.get_selection_release(db, strategy_version)
    except svc.SelectionParamError as e:
        raise HTTPException(422, str(e))


@router.get("/selection", dependencies=[Depends(_selection_enabled)])
async def selection(
    strategy_version: Strategy = Query("composite_v2"),
    asof_date: Optional[str] = Query(None, description="YYYY-MM-DD. 생략하면 최신 기준일(응답에 명시). 목록에 없는 날짜는 422"),
    top_pct: Literal["20", "30", "all"] = Query("20"),
    market: Optional[Literal["KOSPI", "KOSDAQ"]] = Query(None),
    sector_wics_code: Optional[str] = Query(None, description="예: G45"),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """기존 전략 규칙(업종 내 composite_top_pct ≤ 20/30)의 선정 결과. 저장된 순위 그대로, 시장·업종은 표시 필터. 전체 결과를 한 번에 돌려준다(페이지 없음)."""
    try:
        return await svc.get_selection(db, strategy_version, asof_date, top_pct, market, sector_wics_code)
    except svc.SelectionParamError as e:
        raise HTTPException(422, str(e))
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))


@router.get("/sectors", dependencies=[Depends(_selection_enabled)])
async def selection_sectors(
    strategy_version: Strategy = Query("composite_v2"),
    asof_date: Optional[str] = Query(None),
    _user=Depends(get_current_user),
    db: AsyncSession = Depends(get_snapshot_session),
):
    """기준일 업종별 적격 모집단·Top20·Top30 수와 선정 가능 여부."""
    try:
        return await svc.get_selection_sectors(db, strategy_version, asof_date)
    except svc.SelectionParamError as e:
        raise HTTPException(422, str(e))
    except svc.ValuationReleaseError as e:
        raise HTTPException(503, str(e))
