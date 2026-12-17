"""FU-5 최신 기업분석 API(조회 전용). 최신 기준(LATEST_ETL) 스냅샷만 읽으며 PIT 공식 점수(composite_v2·B5)와 섞지 않는다.

모든 응답에 basis·기준일(시세·재무·WICS 기준/수집·갱신)과 원천을 넣는다. ready 스냅샷이 없으면 404.
?snapshot_id= 로 특정 스냅샷(staged·retired 포함)을 조회할 수 있다(검토용)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.postgres import get_pg_session
from app.lib.session import get_current_user

router = APIRouter(prefix="/api/latest", tags=["latest"])
BASIS_NOTE = "최신 기준 분석용 데이터입니다. 공시 시점(PIT) 공식 점수(composite_v2)가 아니며 투자 판단의 유일한 근거로 쓰지 마십시오."


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


async def _snapshot(db: AsyncSession, snapshot_id: Optional[str]) -> dict:
    q = "SELECT * FROM latest_fin_snapshots WHERE " + ("snapshot_id = :sid" if snapshot_id else "status = 'ready'")
    row = (await db.execute(text(q), {"sid": snapshot_id})).mappings().first()
    if row is None:
        raise HTTPException(404, "활성(ready) 최신 기업분석 스냅샷이 없습니다." if not snapshot_id else f"스냅샷 없음: {snapshot_id}")
    return {k: _iso(v) for k, v in dict(row).items()}


def _meta(s: dict) -> dict:
    return {"basis": s["basis"], "basis_note": BASIS_NOTE, "snapshot_id": s["snapshot_id"], "status": s["status"], "price_date": s["price_date"],
            "financial_cutoff": s["financial_cutoff"], "wics_base_date": s["wics_base_date"], "wics_collected_at": s["wics_collected_at"],
            "built_at": s["built_at"], "loaded_at": s["loaded_at"], "activated_at": s["activated_at"], "code_commit": s["code_commit"]}


_JOIN = """
FROM latest_fin_metrics m
LEFT JOIN latest_valuation v ON v.snapshot_id = m.snapshot_id AND v.stock_code = m.stock_code
LEFT JOIN latest_analysis_scores s ON s.snapshot_id = m.snapshot_id AND s.stock_code = m.stock_code
WHERE m.snapshot_id = :sid"""
_COLS = """m.stock_code, m.company_name, m.market, m.wics_code, m.wics_name, m.scope, m.period_end, m.report_period,
 m.revenue_ttm, m.net_income_ttm, m.equity_latest, m.operating_cash_flow_ttm, m.revenue_period_end, m.net_income_period_end,
 m.operating_cash_flow_period_end, m.equity_period_end, m.ttm_source, m.filing_rcept_no, m.filing_rcept_dt, m.info_available_date,
 m.data_source, m.stale_flag, m.stale_reasons, v.close_price, v.market_cap, v.per, v.pbr, v.pcr, v.psr, v.per_status, v.pbr_status,
 v.pcr_status, v.psr_status, v.eps_growth_annual_pct, v.annual_growth_status, v.peg, v.peg_status, s.value_score, s.growth_score,
 s.composite_score, s.composite_status, s.composite_rank, s.composite_rank_total, s.composite_top_pct, s.in_composite20"""


def _row(r) -> dict:
    d = {k: _iso(v) for k, v in dict(r).items()}
    for k in ("revenue_ttm", "net_income_ttm", "equity_latest", "operating_cash_flow_ttm", "close_price", "market_cap"):
        if d.get(k) is not None:
            d[k] = float(d[k])
    return d


@router.get("/snapshot")
async def latest_snapshot(snapshot_id: Optional[str] = None, _user=Depends(get_current_user), db: AsyncSession = Depends(get_pg_session)):
    s = await _snapshot(db, snapshot_id)
    hist = (await db.execute(text("SELECT snapshot_id, status, price_date, built_at, activated_at, retired_at FROM latest_fin_snapshots ORDER BY built_at DESC LIMIT 20"))).mappings().all()
    sectors = (await db.execute(text("SELECT DISTINCT wics_code, wics_name FROM latest_fin_metrics WHERE snapshot_id = :sid AND wics_code IS NOT NULL ORDER BY wics_code"), {"sid": s["snapshot_id"]})).mappings().all()
    return {**_meta(s), "source_manifest": s["source_manifest"], "row_counts": s["row_counts"], "note": s["note"],
            "sectors": [dict(x) for x in sectors], "history": [{k: _iso(v) for k, v in dict(h).items()} for h in hist]}


@router.get("/stocks/{stock_code}")
async def latest_stock(stock_code: str, snapshot_id: Optional[str] = None, _user=Depends(get_current_user), db: AsyncSession = Depends(get_pg_session)):
    s = await _snapshot(db, snapshot_id)
    r = (await db.execute(text(f"SELECT {_COLS} {_JOIN} AND m.stock_code = :code"), {"sid": s["snapshot_id"], "code": stock_code.strip().upper()})).mappings().first()
    if r is None:
        raise HTTPException(404, f"이 스냅샷에 없는 종목코드: {stock_code}")
    return {**_meta(s), "item": _row(r)}


@router.get("/screen")
async def latest_screen(snapshot_id: Optional[str] = None, top_pct: Optional[float] = Query(20.0, ge=0, le=100), sector: Optional[str] = None,
                        market: Optional[str] = None, q: Optional[str] = None, include_unscored: bool = False, limit: int = Query(3000, ge=1, le=5000),
                        _user=Depends(get_current_user), db: AsyncSession = Depends(get_pg_session)):
    """업종 내 composite_top_pct ≤ top_pct(기본 20 = Composite20). top_pct 를 비우면 전체. 순위·백분위는 저장값 그대로(다시 계산 안 함)."""
    s = await _snapshot(db, snapshot_id)
    where, p = [], {"sid": s["snapshot_id"], "lim": limit}
    if top_pct is not None and not include_unscored:
        where.append("s.composite_top_pct <= :tp"); p["tp"] = top_pct
    if sector:
        where.append("m.wics_code = :sec"); p["sec"] = sector
    if market:
        where.append("m.market = :mk"); p["mk"] = market
    if q:
        where.append("(m.stock_code ILIKE :q OR m.company_name ILIKE :q)"); p["q"] = f"%{q}%"
    sql = f"SELECT {_COLS} {_JOIN}" + "".join(f" AND {w}" for w in where) + " ORDER BY s.composite_score DESC NULLS LAST, m.stock_code LIMIT :lim"
    rows = (await db.execute(text(sql), p)).mappings().all()
    return {**_meta(s), "criteria": {"top_pct": top_pct, "sector": sector, "market": market, "q": q}, "count": len(rows), "items": [_row(r) for r in rows]}
