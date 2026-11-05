from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import settings
from app.database.postgres import get_session_factory
from app.services import quant_financials as quant

router = APIRouter(prefix="/api")


@router.get("/ready")
async def ready():
    """실제 DB 조회로 준비 상태를 판정한다. /health는 PostgreSQL이 끊겨도 ok라서 배포 판정에 쓰지 않는다.

    버전을 지정한 경우 점수와 밸류에이션이 같은 B5인지도 본다. 실패 사유는 종류만 내보낸다.
    """
    body = {"status": "not_ready", "alembic": None, "valuation_version": quant.VALUATION_VERSION}
    try:
        async with get_session_factory()() as db:
            body["alembic"] = (await db.execute(text("select version_num from alembic_version"))).scalar_one()
            await db.execute(text("select 1 from factor_scores limit 1"))
            if quant.VALUATION_VERSION is not None:
                body["b5_sha256"] = (await quant._require_release(db)).b5_sha256
    except quant.ValuationReleaseError as e:
        return JSONResponse(status_code=503, content={**body, "reason": str(e)})
    except Exception as e:  # noqa: BLE001 - 어떤 실패든 준비 안 됨으로 답한다
        return JSONResponse(status_code=503, content={**body, "reason": type(e).__name__})
    return {**body, "status": "ready"}


@router.get("/health")
async def health():
    """공개 헬스. quant 블록은 운영 확인용 비민감 플래그만 노출한다(키·계좌 없음)."""
    return {
        "status": "ok",
        "service": "금융 AI Agent",
        "quant": {
            "cycle_sec": int(settings.QUANT_CYCLE_SEC),
            "aggressive_mode": bool(settings.QUANT_AGGRESSIVE_MODE),
            "aggressive_interval": settings.QUANT_AGGRESSIVE_CANDLE_INTERVAL if settings.QUANT_AGGRESSIVE_MODE else None,
            "kis_paper_batch": bool(settings.KIS_PAPER_BATCH_ENABLED),
            "kis_environment": (settings.STOCK_COIN_TRADE_KIS_ENVIRONMENT or "paper"),
        },
    }
