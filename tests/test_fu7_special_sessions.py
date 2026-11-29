"""FU-7 특별 거래시간: KRX_SPECIAL_SESSIONS(지연 개장·조기 폐장·미확정)와 장 운영 판정, 리밸런싱 시간표, 손절 감시 창, 재전송.

시험 날짜·시각은 시험값이다(실제 KRX 거래시간이 아니다). 실제 시각은 바꾸지 않고 '오늘'을 주입한다.
"""
import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import settings
from app.models import LiveOrder
from app.services import auto_trade
from app.services.atr_strategy import executor as ex
from app.services.atr_strategy import planner
from app.services.atr_strategy import stoploss as sl
from app.services.brokers import stock_coin_trade_gateway as gw

KST = timezone(timedelta(hours=9))
UID = uuid.UUID("0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
DELAYED, EARLY, LATE, UNCONF, NORMAL = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)
SPECIAL = "2026-12-01=10:00-15:30;2026-12-02=09:00-13:00;2026-12-03=10:00-16:30;2026-12-04=UNCONFIRMED"


def at(d, h, m=0):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=KST)


def fixed_now(dt):
    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt if tz is None else dt.astimezone(tz)
    return FixedDT


@pytest.fixture(autouse=True)
def base(monkeypatch):
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", "", raising=False)
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", SPECIAL, raising=False)
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "https://sct.test")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_API_KEY", "key")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_KIS_ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", True)
    gw._sessions_cache.clear()
    yield
    gw._sessions_cache.clear()
    gw.set_transport(None)


def test_normal_boundaries_unchanged():
    assert not gw.is_krx_market_open(at(NORMAL, 8, 59))
    assert gw.is_krx_market_open(at(NORMAL, 9, 0))
    assert gw.is_krx_market_open(at(NORMAL, 15, 29))
    assert not gw.is_krx_market_open(at(NORMAL, 15, 30))
    assert gw.is_krx_market_open(datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc))       # UTC 01:00 = KST 10:00
    assert not gw.is_krx_market_open(datetime(2026, 12, 6, 23, 59, tzinfo=timezone.utc)) # KST 12-07 08:59


def test_delayed_open():
    assert not gw.is_krx_market_open(at(DELAYED, 9, 0))
    assert not gw.is_krx_market_open(at(DELAYED, 9, 59))
    assert gw.is_krx_market_open(at(DELAYED, 10, 0))
    assert not gw.is_krx_market_open(datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc))  # KST 09:30


def test_early_close():
    assert gw.is_krx_market_open(at(EARLY, 12, 59))
    assert not gw.is_krx_market_open(at(EARLY, 13, 0))


def test_unconfirmed_session_has_no_orders():
    assert gw.session_for(UNCONF) is None
    assert not gw.is_krx_market_open(at(UNCONF, 10, 0))
    assert ex.effective_schedule(UNCONF) is None and ex.current_round(at(UNCONF, 10, 0), "BUY") is None
    assert not sl.in_watch_window(at(UNCONF, 10, 0))


@pytest.mark.parametrize("bad", ["2026-12-01=10:00", "2026-12-01=16:00-15:30", "2026-12-1=10:00-15:30", "2026-12-01=25:00-26:00",
                                 "2026-12-01=10:00-15:30,2026-12-02=09:00-13:00", "2026-12-01=10:00-15:30;2026-12-01=10:00-15:30",
                                 "2026-12-01=06:00-15:30", "2026-02-30=10:00-15:30"])
def test_bad_config_fail_closed_all_days(monkeypatch, bad):
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", bad, raising=False)
    assert gw.special_sessions_config()["errors"]
    assert gw.session_for(NORMAL) is None and not gw.is_krx_market_open(at(NORMAL, 10, 0))
    assert not sl.in_watch_window(at(NORMAL, 10, 0)) and ex.current_round(at(NORMAL, 10, 0), "BUY") is None


def test_empty_config_is_default(monkeypatch):
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", "", raising=False)
    assert gw.session_for(DELAYED) == (time(9, 0), time(15, 30))


def test_schedule_shifts():
    d = ex.effective_schedule(DELAYED)
    assert (d["start"], d["buy_last"], d["cancel_all"], d["finalize"]) == (time(10, 10), time(14, 55), time(15, 0), time(15, 20))
    e = ex.effective_schedule(EARLY)
    assert (e["start"], e["sell_last"], e["buy_last"], e["cancel_all"], e["finalize"]) == (time(9, 10), time(12, 0), time(12, 25), time(12, 30), time(12, 50))
    l = ex.effective_schedule(LATE)
    assert (l["start"], l["buy_last"], l["cancel_all"], l["finalize"]) == (time(10, 10), time(14, 55), time(15, 0), time(15, 20))
    n = ex.effective_schedule(NORMAL)
    assert (n["start"], n["sell_last"], n["buy_last"], n["cancel_all"], n["finalize"]) == (planner.SLICE_START, planner.SELL_LAST_SLICE, planner.BUY_LAST_SLICE, planner.CANCEL_ALL_AT, ex.FINALIZE_AT)


def test_rounds_on_delayed_day_start_after_open_without_burst():
    assert ex.current_round(at(DELAYED, 9, 10), "BUY") is None
    assert ex.current_round(at(DELAYED, 10, 5), "BUY") is None
    seq, left = ex.current_round(at(DELAYED, 10, 10), "BUY")
    normal_seq, normal_left = ex.current_round(at(NORMAL, 9, 10), "BUY")
    assert seq == 0 and left == normal_left - 12          # 1시간 늦게 시작 → 회차 12개 적음
    slots = ex.plan_slots(seq, left, 100)
    assert slots and min(slots) >= seq and len(set(slots)) == len(slots)   # 지난 회차 몰아치기 없음


def test_rounds_on_early_close():
    assert ex.current_round(at(EARLY, 12, 25), "BUY") is not None
    assert ex.current_round(at(EARLY, 12, 30), "BUY") is None
    assert ex.current_round(at(EARLY, 12, 0), "SELL") is not None
    assert ex.current_round(at(EARLY, 12, 1), "SELL") is None


def test_watch_window():
    assert not sl.in_watch_window(at(DELAYED, 10, 4)) and sl.in_watch_window(at(DELAYED, 10, 5))
    assert sl.in_watch_window(at(EARLY, 12, 45)) and not sl.in_watch_window(at(EARLY, 12, 46))
    # FU-7C2 변경: 늦은 폐장(16:30)도 '폐장 − 15분' 관계를 유지한다(이전 기대: 15:15 상한 → 지금: 16:15). beat 일정은 15:59 까지만 부른다.
    assert sl.in_watch_window(at(LATE, 15, 16)) and sl.in_watch_window(at(LATE, 16, 15)) and not sl.in_watch_window(at(LATE, 16, 16))
    assert sl.in_watch_window(at(NORMAL, 9, 5)) and not sl.in_watch_window(at(NORMAL, 9, 4))


class FakeRepo:
    def __init__(self): self.db = None
    async def broker_row(self, uid): return None
    async def today_run(self, plan, today): return None


class FakePlan:
    user_id = UID; environment = "paper"


def test_tick_plan_session_unknown():
    r = asyncio.run(ex.tick_plan(FakeRepo(), FakePlan(), at(UNCONF, 10, 0)))
    assert r == {"skipped": "session_unknown"}


def test_tick_plan_before_delayed_open_does_not_start():
    r = asyncio.run(ex.tick_plan(FakeRepo(), FakePlan(), at(DELAYED, 9, 30)))
    assert r == {"skipped": "no_run"}


class FakeResult:
    def __init__(self, rows): self._rows = rows
    def scalars(self): return self
    def all(self): return list(self._rows)


class FakeDb:
    def __init__(self, rows): self.rows, self.added = rows, []
    def add(self, o): self.added.append(o)
    async def commit(self): pass
    async def execute(self, *_a, **_k): return FakeResult(self.rows)


def _factory(db):
    class F:
        def __call__(self): return self
        async def __aenter__(self): return db
        async def __aexit__(self, *a): return False
    return F()


def test_resend_waits_until_delayed_open(monkeypatch):
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_UNKNOWN_RESUBMIT_MIN", 120)
    calls = []
    def handler(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"ok": True, "approvalToken": "t", "order": {"orderNo": "1", "status": "ACCEPTED"}})
    gw.set_transport(httpx.MockTransport(handler))
    row = LiveOrder(user_id=UID, client_order_id="u:005930:B:202612010930", environment="paper", symbol="005930.KS", name="삼성전자",
                    side="BUY", order_type="MARKET", quantity=1, price=70000.0, order_no=None, status="UNKNOWN",
                    filled_quantity=0, avg_filled_price=0, created_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    monkeypatch.setattr(gw, "datetime", fixed_now(at(DELAYED, 9, 30)))
    with patch.object(auto_trade, "get_session_factory", return_value=_factory(FakeDb([row]))), \
         patch.object(auto_trade.notification, "notify_order_error", AsyncMock()), \
         patch.object(auto_trade.notification, "notify_order_filled", AsyncMock()):
        s = asyncio.run(auto_trade.confirm_live_fills())
    assert s["skipped"] == 1 and not any(c[0] == "POST" for c in calls)
