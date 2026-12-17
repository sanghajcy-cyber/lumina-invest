"""F1 재무·Composite 종목 선정(DB 없이 검증): /scores 혼합 상태 차단, 선정 파라미터 거부, 저장 순위 그대로 선정, 모집단 정합성, 0건 사유, 라우트 상태 코드.

선정 규칙(기존 전략): WICS 업종 내 composite_top_pct ≤ 20/30(경계 포함), 저장된 순위 그대로, 시장·업종은 표시 필터.
실제 DB·운영 B5 와의 대조는 격리 검증(F1-DEV 보고서)에서 한다.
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


def _row(code, wics, rank, pct, market="KOSPI", score=50.0, total=None):
    return dict(stock_code=code, company_name=code, market=market, wics_code=wics, wics_name=wics, composite_rank_total=total,
                value_score=1.0, growth_score=None if pct is None else 2.0, composite_score=None if pct is None else score, composite_rank=rank,
                composite_top_pct=pct, peg=None, eps_growth_annual_pct=None, per=None, pbr=None, pcr=None, psr=None)


# ── 파라미터 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("args,msg", [
    (("composite_v9", None, "20", None, None), "strategy_version"),
    (("composite_v2", None, "25", None, None), "top_pct"),
    (("composite_v2", None, "20", "KONEX", None), "market"),
    (("composite_v1", None, "20", "KOSPI", None), "시장 필터"),
    (("composite_v2", None, "20", None, "IT"), "sector_wics_code"),
    (("composite_v2", "2026/07/31", "20", None, None), "YYYY-MM-DD"),
])
def test_parse_selection_rejects(args, msg):
    with pytest.raises(qf.SelectionParamError, match=msg):
        qf._parse_selection(*args)


# ── 선정 규칙(저장값 그대로) ────────────────────────────────────────────

def _rows():
    # G45 모집단 5: 순위 1..5 → 20,40,60,80,100. G10 모집단 4 → 25,50,75,100. G20 모집단 1 → 100. 결측 1행(업종 있음, composite 없음)
    g45 = [_row(f"45000{i}", "G45", i, i * 20.0, "KOSPI" if i % 2 else "KOSDAQ", total=5) for i in range(1, 6)]
    g10 = [_row(f"10000{i}", "G10", i, i * 25.0, "KOSDAQ", total=4) for i in range(1, 5)]
    return g45 + g10 + [_row("200001", "G20", 1, 100.0, total=1), _row("999999", "G45", None, None)]


def _patch_universe(monkeypatch, rows, strategy="composite_v2"):
    st = dict(vv=_release(loaded_at=None), fsr=NS(refreshed_at=None), ctx=NS(manifest_sha256="m" * 64, release_id="r1"))

    async def fake(db, s, d):
        return D(2026, 7, 31), (st if s == "composite_v2" else None), [dict(r) for r in rows]
    monkeypatch.setattr(qf, "_load_universe", fake)


def test_top20_inclusive_boundary_and_small_sector(monkeypatch):
    _patch_universe(monkeypatch, _rows())
    r = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "20"))
    assert [i["stock_code"] for i in r["items"]] == ["450001"]          # 20.0 포함, G10(모집단 4)·G20(1) 은 없음
    assert r["counts"]["selected_total"] == 1 and r["items"][0]["composite_rank_total"] == 5


def test_top30_and_all(monkeypatch):
    _patch_universe(monkeypatch, _rows())
    r30 = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "30"))
    assert {i["stock_code"] for i in r30["items"]} == {"450001", "100001"}
    ra = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "all"))
    assert ra["counts"]["selected_total"] == 10 and "999999" not in {i["stock_code"] for i in ra["items"]}   # 결측은 적격 아님


def test_filters_do_not_rerank(monkeypatch):
    _patch_universe(monkeypatch, _rows())
    full = {i["stock_code"]: i for i in asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "all"))["items"]}
    k = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "all", market="KOSDAQ", sector_wics_code="G45"))
    assert k["counts"]["selected_total"] == 10 and k["counts"]["selected_filtered"] == 2
    for i in k["items"]:
        assert (i["composite_rank"], i["composite_top_pct"], i["composite_rank_total"]) == \
               (full[i["stock_code"]]["composite_rank"], full[i["stock_code"]]["composite_top_pct"], full[i["stock_code"]]["composite_rank_total"])


def test_missing_values_stay_none(monkeypatch):
    _patch_universe(monkeypatch, _rows())
    it = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "20"))["items"][0]
    assert it["per"] is None and it["psr"] is None and it["peg"] is None


def test_pcr_and_ratio_status_passed_through(monkeypatch):
    rows = _rows(); rows[0].update(pcr=None, pcr_status="non_positive_denominator", per=7.5, per_status="ok", pbr_status="ok", psr_status="ok")
    _patch_universe(monkeypatch, rows)
    it = asyncio.run(qf.get_selection(MagicMock(), "composite_v2", "2026-07-31", "20"))["items"][0]
    assert it["pcr"] is None and it["pcr_status"] == "non_positive_denominator" and it["per"] == 7.5 and it["per_status"] == "ok"
    assert "pcr" in it and it["composite_score"] == rows[0]["composite_score"]   # 점수는 그대로, PCR 은 표시용


def test_population_mismatch_blocks():
    rows = _rows(); rows[0]["composite_rank_total"] = 6
    with pytest.raises(qf.ValuationReleaseError):
        qf._population(rows, "composite_v2")


def test_zero_kinds():
    none = [_row("1", "G45", None, None)]
    assert qf._diagnostics(none, {}, [], 20.0)["zero_kind"] == "NO_ELIGIBLE"
    small = [_row("1", "G45", 1, 100.0, total=1)]
    d = qf._diagnostics(small, {"G45": 1}, [], 20.0)
    assert d["zero_kind"] == "THRESHOLD_NOT_MET" and d["best_top_pct"] == 100.0


# ── 라우트 상태 코드 ──────────────────────────────────────────────────

def _client(monkeypatch, enabled="1"):
    monkeypatch.setenv(financials.SELECTION_FLAG_ENV, enabled)
    app = FastAPI(); app.include_router(financials.router)
    app.dependency_overrides[get_pg_session] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: {"id": "t"}
    return TestClient(app)


def test_flag_off_returns_404(monkeypatch):
    c = _client(monkeypatch, "")
    for p in ("/api/quant/financials/release", "/api/quant/financials/selection", "/api/quant/financials/sectors"):
        assert c.get(p).status_code == 404


def test_route_maps_errors(monkeypatch):
    c = _client(monkeypatch)

    async def mismatch(*a, **k):
        raise qf.ValuationReleaseError("참조 자료와 점수의 릴리스가 다르다")
    monkeypatch.setattr(qf, "get_selection", mismatch)
    assert c.get("/api/quant/financials/selection").status_code == 503
    assert c.get("/api/quant/financials/selection?top_pct=25").status_code == 422
    assert c.get("/api/quant/financials/selection?market=KONEX").status_code == 422


# ── 점수 구성 요소(F1 최종 보완): 규칙 판정만, 점수 재계산 없음 ─────────────

def _comp_row(**kw):
    base = dict(wics_code="G45", per=10.0, pbr=1.0, pcr=5.0, psr=0.5, per_status="ok", pbr_status="ok", pcr_status="ok", psr_status="ok",
                value_score_component_count=4, eps_growth_annual_pct=30.0, peg=0.5, peg_status="ok", peg_warning_flag=False, growth_score=50.0)
    return {**base, **kw}


def test_components_general_four_valid():
    c = qf._components(_comp_row(), "composite_v2")
    assert all(c[f"{m}_in_value_score"] for m in ("per", "pbr", "pcr", "psr")) and c["value_valid_count_rule"] == 4 and c["value_component_check"]
    assert c["eps_cap_applied"] is False and c["eps_growth_score_input"] == 30.0 and c["peg_in_growth_score"] is True and c["metric_percentile_scores"] is None


def test_components_general_three_valid_pcr_non_positive():
    c = qf._components(_comp_row(pcr=None, pcr_status="non_positive_denominator", value_score_component_count=3), "composite_v2")
    assert c["pcr_valid"] is False and c["pcr_in_value_score"] is False and c["per_in_value_score"] and c["value_weight"] == "포함 지표 단순 평균(각 1/3)"


def test_components_financial_uses_pbr_per_only():
    c = qf._components(_comp_row(wics_code="G40", value_score_component_count=2), "composite_v2")
    assert c["per_in_value_score"] and c["pbr_in_value_score"] and not c["pcr_in_value_score"] and not c["psr_in_value_score"]
    assert c["value_valid_count_rule"] == 2 and c["value_component_check"] and c["value_weight"] == "PBR 0.5 + PER 0.5"
    c1 = qf._components(_comp_row(wics_code="G40", per=None, per_status="non_positive_denominator", value_score_component_count=1), "composite_v2")
    assert c1["value_weight"] == "PBR 단독" and c1["value_valid_count_rule"] == 1


def test_components_eps_cap_and_peg_missing():
    c = qf._components(_comp_row(eps_growth_annual_pct=812.5, peg=None, peg_status="missing", peg_warning_flag=None), "composite_v2")
    assert c["eps_cap_applied"] is True and c["eps_growth_score_input"] == 500.0 and c["peg_in_growth_score"] is False and c["eps_in_growth_score"] is True


def test_components_count_mismatch_flagged():
    assert qf._components(_comp_row(value_score_component_count=3), "composite_v2")["value_component_check"] is False


def test_components_v1_info_absent():
    c = qf._components(_comp_row(), "composite_v1")
    assert set(c) == {"component_info"} and "정보 없음" in c["component_info"]
