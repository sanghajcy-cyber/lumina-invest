"""FU-7 E2: 거래일 3상태(OPEN/CLOSED/UNKNOWN), 연도 완전성 표지, 모든 자동 주문 경로의 UNKNOWN 차단.

실제 시각은 바꾸지 않는다 — 게이트웨이 모듈의 datetime 을 고정 시각 클래스로 바꿔 '오늘'을 주입한다.
"""
import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import settings
from app.models import LiveOrder
from app.services import auto_trade
from app.services.atr_strategy import executor as ex
from app.services.atr_strategy import stoploss as sl
from app.services.brokers import stock_coin_trade_gateway as gw

KST = timezone(timedelta(hours=9))
UID = uuid.UUID("0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
TEST_2027 = ["2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-07-19",
             "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31"]


def fixed_now(dt):
    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt if tz is None else dt.astimezone(tz)
    return FixedDT


@pytest.fixture(autouse=True)
def base(monkeypatch):
    for k in ("KRX_EXTRA_HOLIDAYS", "KRX_CALENDAR_VERIFIED", "KRX_CALENDAR_ALLOW_TEST"):
        monkeypatch.setattr(settings, k, "", raising=False)
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "https://sct.test")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_API_KEY", "key")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_KIS_ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", True)
    gw._calendar_cache.clear()
    yield
    gw.set_transport(None)
    gw._calendar_cache.clear()


def set_2027(monkeypatch, dates=TEST_2027, verified="auto", allow_test=""):
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", ",".join(dates), raising=False)
    if verified == "auto":
        verified = "2027:" + gw._year_sha(dates)
    monkeypatch.setattr(settings, "KRX_CALENDAR_VERIFIED", verified, raising=False)
    monkeypatch.setattr(settings, "KRX_CALENDAR_ALLOW_TEST", allow_test, raising=False)


def counting_transport():
    calls = []
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/order-approval"):
            return httpx.Response(200, json={"ok": True, "approvalToken": "t", "expiresIn": 60})
        if req.url.path.endswith("/kis/orders") and req.method == "POST":
            return httpx.Response(200, json={"ok": True, "order": {"orderNo": "1", "status": "ACCEPTED"}})
        return httpx.Response(200, json={"ok": True, "orders": [], "order": {}})
    gw.set_transport(httpx.MockTransport(handler))
    return calls


# ── 3상태 ──
def test_states_2026_unchanged():
    assert gw.market_state(date(2026, 12, 30)) == gw.MARKET_OPEN
    assert gw.market_state(date(2026, 12, 31)) == gw.MARKET_CLOSED
    assert gw.market_state(date(2026, 12, 26)) == gw.MARKET_CLOSED     # 토요일
    assert gw.first_trading_day_of_month(2026, 12) == date(2026, 12, 1)


def test_unset_2027_is_unknown_not_open():
    assert gw.market_state(date(2027, 1, 1)) == gw.MARKET_UNKNOWN
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_UNKNOWN
    assert not gw.is_krx_trading_day(date(2027, 1, 4))
    assert not gw.is_krx_market_open(datetime(2027, 1, 4, 10, 0, tzinfo=KST))
    assert gw.first_trading_day_of_month(2027, 1) is None
    assert gw.market_state(date(2027, 1, 2)) == gw.MARKET_CLOSED          # 주말은 자료와 무관


def test_verified_2027_open_closed(monkeypatch):
    set_2027(monkeypatch)
    assert gw.market_state(date(2027, 1, 1)) == gw.MARKET_CLOSED
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_OPEN
    assert gw.first_trading_day_of_month(2027, 1) == date(2027, 1, 4)
    assert gw.first_trading_day_of_month(2027, 3) == date(2027, 3, 2)
    assert gw.market_state(date(2028, 1, 3)) == gw.MARKET_UNKNOWN         # 2028 미지원


def test_partial_list_stays_unknown(monkeypatch):
    set_2027(monkeypatch, verified="2027:" + gw._year_sha(TEST_2027))
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", "2027-01-01", raising=False)
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_UNKNOWN
    assert any("SHA 불일치" in e for e in gw.calendar_config()["errors"])


def test_single_date_without_marker_is_unknown(monkeypatch):
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", "2027-01-01", raising=False)
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_UNKNOWN


@pytest.mark.parametrize("bad", ["2027-1-1", "2027-02-30", "2027-01-01,,2027-02-08", "2027-01-01 ", "2027-01-01;2027-02-08",
                                 "2027-01-01,2027-01-01"])
def test_malformed_extra_makes_unknown(monkeypatch, bad):
    set_2027(monkeypatch)
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", ",".join(TEST_2027) + "," + bad, raising=False)
    assert gw.calendar_config()["errors"]
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_UNKNOWN
    assert gw.market_state(date(2026, 12, 30)) == gw.MARKET_OPEN          # 내장 2026 은 계속 동작


def test_test_marker_requires_allow(monkeypatch):
    set_2027(monkeypatch, verified="2027:test-" + gw._year_sha(TEST_2027))
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_UNKNOWN
    assert any("시험 자료" in e for e in gw.calendar_config()["errors"])
    set_2027(monkeypatch, verified="2027:test-" + gw._year_sha(TEST_2027), allow_test="1")
    assert gw.market_state(date(2027, 1, 4)) == gw.MARKET_OPEN
    assert gw.calendar_status(date(2027, 1, 4))["test_years"] == [2027]


def test_extra_2026_holiday_still_allowed(monkeypatch):
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", "2026-12-30", raising=False)
    assert gw.market_state(date(2026, 12, 30)) == gw.MARKET_CLOSED and not gw.calendar_config()["errors"]


def test_calendar_status_reports(monkeypatch):
    st = gw.calendar_status(date(2027, 1, 4))
    assert st["state"] == "UNKNOWN" and st["verified_years"] == [] and st["builtin_years"] == [2026]


# ── 주문 경로 ──
def test_place_order_backstop_unknown(monkeypatch):
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    with pytest.raises(gw.GatewayError) as e:
        asyncio.run(gw.place_order("005930.KS", "buy", 1, 70000, client_order_id="x"))
    assert e.value.code == "KRX_CALENDAR_UNKNOWN" and calls == []


def test_place_order_unaffected_2026(monkeypatch):
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2026, 12, 1, 10, 0, tzinfo=KST)))
    asyncio.run(gw.place_order("005930.KS", "buy", 1, 70000, client_order_id="x"))
    assert [c[1] for c in calls] == ["/openapi/v1/kis/order-approval", "/openapi/v1/kis/orders"]


class FakeBroker:
    quant_mode = "live"; broker = "kis"; app_key = app_secret = account_no = ""


class FakeResult:
    def __init__(self, rows): self._rows = rows
    def scalars(self): return self
    def all(self): return list(self._rows)
    def scalar_one_or_none(self): return self._rows[0] if self._rows else None


class FakeDb:
    def __init__(self, rows=None): self.added, self.commits, self.rows = [], 0, rows or []
    def add(self, o): self.added.append(o)
    async def commit(self): self.commits += 1
    async def flush(self): pass
    async def rollback(self): pass
    async def execute(self, *_a, **_k): return FakeResult(self.rows)


def _factory(db):
    class F:
        def __call__(self): return self
        async def __aenter__(self): return db
        async def __aexit__(self, *a): return False
    return F()


def test_live_order_skipped_unknown_even_without_enforce(monkeypatch):
    calls = counting_transport()
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", False)
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    db = FakeDb()
    with patch.object(auto_trade.notification, "notify_order_error", AsyncMock()) as err:
        out = asyncio.run(auto_trade._place_live_order_via_gateway(db, FakeBroker(), "005930.KS", "삼성전자", "buy", 1, 70000.0, str(UID)))
    assert out["status"] == "skipped" and out["reason"] == "KRX_CALENDAR_UNKNOWN"
    assert calls == [] and db.added == [] and not err.await_count


def test_live_order_holiday_verified_2027_market_closed(monkeypatch):
    set_2027(monkeypatch)
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 1, 10, 0, tzinfo=KST)))
    out = asyncio.run(auto_trade._place_live_order_via_gateway(FakeDb(), FakeBroker(), "005930.KS", "삼성전자", "buy", 1, 70000.0, str(UID)))
    assert out["status"] == "skipped" and out["reason"] == "market_closed" and calls == []


def test_live_order_normal_day_2027_submits(monkeypatch):
    set_2027(monkeypatch)
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    with patch.object(auto_trade.notification, "notify_order_placed", AsyncMock()):
        out = asyncio.run(auto_trade._place_live_order_via_gateway(FakeDb(), FakeBroker(), "005930.KS", "삼성전자", "buy", 1, 70000.0, str(UID)))
    assert out["status"] == "submitted" and ("POST", "/openapi/v1/kis/orders") in calls


def _unknown_row():
    return LiveOrder(user_id=UID, client_order_id="u:005930:B:202701041000", environment="paper", symbol="005930.KS", name="삼성전자",
                     side="BUY", order_type="MARKET", quantity=1, price=70000.0, order_no=None, status="UNKNOWN",
                     filled_quantity=0, avg_filled_price=0, created_at=datetime.now(timezone.utc) - timedelta(minutes=2))


@pytest.mark.parametrize("enforce", [True, False])
def test_unknown_resend_blocked_in_unknown_year(monkeypatch, enforce):
    """kill switch·dry-run 과 무관하게(confirm_live_fills 는 둘 다 보지 않는다) 미검증 연도에는 재전송하지 않는다."""
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", enforce)
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_UNKNOWN_RESUBMIT_MIN", 10)
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    row = _unknown_row(); db = FakeDb(rows=[row])
    with patch.object(auto_trade, "get_session_factory", return_value=_factory(db)), \
         patch.object(auto_trade.notification, "notify_order_error", AsyncMock()), \
         patch.object(auto_trade.notification, "notify_order_filled", AsyncMock()):
        summary = asyncio.run(auto_trade.confirm_live_fills())
    assert summary.get("calendar_blocked") == 1 and row.status == "UNKNOWN"
    assert not any(c[0] == "POST" for c in calls)


def test_unknown_resend_allowed_on_verified_open_day(monkeypatch):
    set_2027(monkeypatch)
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_UNKNOWN_RESUBMIT_MIN", 10)
    calls = counting_transport()
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    row = _unknown_row(); db = FakeDb(rows=[row])
    with patch.object(auto_trade, "get_session_factory", return_value=_factory(db)), \
         patch.object(auto_trade.notification, "notify_order_error", AsyncMock()), \
         patch.object(auto_trade.notification, "notify_order_filled", AsyncMock()):
        summary = asyncio.run(auto_trade.confirm_live_fills())
    assert summary.get("resubmitted") == 1 and ("POST", "/openapi/v1/kis/orders") in calls


def test_beat_entries_report_calendar_unknown(monkeypatch):
    at = datetime(2027, 1, 4, 10, 0, tzinfo=KST)
    r = asyncio.run(ex.rebalance_tick(now=at, session_factory=_factory(FakeDb())))
    assert r["skipped"] == "calendar_unknown" and r["calendar"]["state"] == "UNKNOWN"
    s = asyncio.run(sl.stop_loss_watch(now=at, session_factory=_factory(FakeDb())))
    assert s["skipped"] == "calendar_unknown" and "수동 손절" in s["warning"]


def test_beat_entries_holiday_and_open(monkeypatch):
    set_2027(monkeypatch)
    r = asyncio.run(ex.rebalance_tick(now=datetime(2027, 1, 1, 10, 0, tzinfo=KST), session_factory=_factory(FakeDb())))
    assert r == {"skipped": "not_trading_day"}
    s = asyncio.run(sl.stop_loss_watch(now=datetime(2027, 1, 1, 10, 0, tzinfo=KST), session_factory=_factory(FakeDb())))
    assert s == {"skipped": "not_trading_day"}


def test_manual_order_blocked_unknown(monkeypatch):
    from app.services import kis_quickstart
    monkeypatch.setattr(gw, "datetime", fixed_now(datetime(2027, 1, 4, 10, 0, tzinfo=KST)))
    class Route:
        configured = True; environment = "paper"; detail = ""
    calls = counting_transport()
    db = FakeDb(rows=[])
    with patch.object(kis_quickstart, "resolve_route", AsyncMock(return_value=Route())):
        with pytest.raises(auto_trade.ManualOrderBlocked) as e:
            asyncio.run(auto_trade.place_manual_kis_order(db, str(UID), "005930.KS", "삼성전자", "buy", 1, 70000.0))
    assert e.value.reason == "calendar" and calls == []
