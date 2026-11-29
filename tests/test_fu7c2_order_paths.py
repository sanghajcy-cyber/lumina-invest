"""FU-7C2: 잔여 주문 경로 — 직접 브로커(레거시·수동 직접·/broker/order), kill switch·dry-run 재전송, 자료 지문, 손절 창 상대 정책.

브로커 호출은 가짜 클라이언트·MockTransport 로 센다. '오늘'은 게이트웨이 모듈 시계를 고정해 주입한다(시스템 시각 불변).
"""
import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.config import settings
from app.models import BrokerSettings, LiveOrder, StrategyPlan
from app.services import auto_trade
from app.services import kis_credentials as kc
from app.services.atr_strategy import stoploss as sl
from app.services.brokers import stock_coin_trade_gateway as gw

KST = timezone(timedelta(hours=9))
UID = uuid.UUID("0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
TEST_2027 = ["2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-07-19",
             "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31"]
SPECIAL = "2026-12-01=10:00-15:30;2026-12-02=09:00-13:00;2026-12-03=10:00-16:30"


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=KST)


def fixed_now(dt):
    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt if tz is None else dt.astimezone(tz)
    return FixedDT


@pytest.fixture(autouse=True)
def base(monkeypatch):
    for k, v in (("KRX_EXTRA_HOLIDAYS", ""), ("KRX_CALENDAR_VERIFIED", ""), ("KRX_CALENDAR_ALLOW_TEST", ""),
                 ("KRX_SPECIAL_SESSIONS", SPECIAL), ("STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", True)):
        monkeypatch.setattr(settings, k, v, raising=False)
    gw._calendar_cache.clear(); gw._sessions_cache.clear()
    yield
    gw._calendar_cache.clear(); gw._sessions_cache.clear(); gw.set_transport(None)


def now_is(monkeypatch, dt):
    monkeypatch.setattr(gw, "datetime", fixed_now(dt))


# ── 직접 브로커 경로 ─────────────────────────────────────────────
class FakeClient:
    def __init__(self): self.calls = []
    async def place_order(self, *a): self.calls.append(a); return {"order_no": "D1"}


CASES = [  # (이름, 시각, 기대: 허용?)
    ("normal_2026", at(2026, 12, 7, 10, 30), True),
    ("holiday_2026_12_25", at(2026, 12, 25, 10, 30), False),
    ("unknown_2027", at(2027, 1, 4, 10, 30), False),
    ("before_delayed_open", at(2026, 12, 1, 9, 30), False),
    ("after_delayed_open", at(2026, 12, 1, 10, 5), True),
    ("after_early_close", at(2026, 12, 2, 13, 0), False),
    ("before_early_close", at(2026, 12, 2, 12, 59), True),
    ("late_close_16h", at(2026, 12, 3, 16, 0), True),
    ("after_normal_close", at(2026, 12, 7, 15, 30), False),
]


@pytest.mark.parametrize("name,dt,allowed", CASES)
def test_legacy_direct_path(monkeypatch, name, dt, allowed):
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "")    # 게이트웨이 미구성 → 레거시 직접 경로
    now_is(monkeypatch, dt)
    fake = FakeClient()
    row = SimpleNamespace(quant_mode="live", broker="kb", app_key="k", app_secret="s", account_no="a")
    with patch.object(auto_trade, "get_broker_client", return_value=fake), \
         patch.object(auto_trade.notification, "notify_order_placed", AsyncMock()):
        out = asyncio.run(auto_trade._place_live_order(row, "005930.KS", "삼성전자", "buy", 1, 70_000.0, str(UID)))
    assert (len(fake.calls) == 1) == allowed, (name, out)
    if not allowed:
        assert out["status"] == "skipped" and out["reason"].startswith("KRX_")


def test_legacy_direct_bad_session_config_blocks_all(monkeypatch):
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "")
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", "2026-12-01=10:00", raising=False)
    now_is(monkeypatch, at(2026, 12, 7, 10, 30))
    fake = FakeClient()
    row = SimpleNamespace(quant_mode="live", broker="kb", app_key="k", app_secret="s", account_no="a")
    with patch.object(auto_trade, "get_broker_client", return_value=fake):
        out = asyncio.run(auto_trade._place_live_order(row, "005930.KS", "삼성전자", "buy", 1, 70_000.0, str(UID)))
    assert fake.calls == [] and out["reason"] == "KRX_OUTSIDE_SESSION"


class Result:
    def __init__(self, rows): self._rows = rows
    def scalars(self): return self
    def all(self): return list(self._rows)
    def scalar_one_or_none(self): return self._rows[0] if self._rows else None


class RoutingDb:
    """조회 대상 표에 따라 다른 행을 돌려주는 가짜 세션."""
    def __init__(self, live=(), broker=(), plans=()):
        self.live, self.broker, self.plans, self.added = list(live), list(broker), list(plans), []
    def add(self, o): self.added.append(o)
    async def commit(self): pass
    async def rollback(self): pass
    async def execute(self, stmt, *a, **k):
        s = str(stmt)
        if "broker_settings" in s: return Result(self.broker)
        if "strategy_plans" in s: return Result(self.plans)
        return Result(self.live)


def test_manual_direct_kis_path_guard(monkeypatch):
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "")
    from app.services import kis_quickstart

    class Route:
        configured, environment, detail = True, "paper", ""
    fake = FakeClient()
    creds = SimpleNamespace(app_key="k", app_secret="s", account_no="a", paper=True)
    for dt, allowed in ((at(2026, 12, 25, 10, 0), False), (at(2027, 1, 4, 10, 0), False), (at(2026, 12, 7, 10, 0), True)):
        now_is(monkeypatch, dt); gw._calendar_cache.clear()
        with patch.object(kis_quickstart, "resolve_route", AsyncMock(return_value=Route())), \
             patch.object(auto_trade.kis_credentials, "get_credentials", AsyncMock(return_value=creds)), \
             patch.object(auto_trade, "get_broker_client", return_value=fake), \
             patch.object(auto_trade.notification, "notify_order_placed", AsyncMock()):
            try:
                asyncio.run(auto_trade.place_manual_kis_order(RoutingDb(), str(UID), "005930.KS", "삼성전자", "buy", 1, 70_000.0))
                ok = True
            except auto_trade.ManualOrderBlocked as e:
                ok = False
                assert e.reason == "calendar"
            except Exception:
                ok = len(fake.calls) > 0
        assert ok == allowed, dt
    assert len(fake.calls) == 1


def test_broker_order_route_guard_and_kill_switch(monkeypatch):
    from app.routes import stocks
    fake = FakeClient()

    async def client_and_account(user, db):
        return fake, "kis", "a"
    body = SimpleNamespace(side="sell", symbol="005930", quantity=1, price=70_000.0)
    user = {"id": str(UID)}
    monkeypatch.setattr(stocks, "_get_broker_client_and_account", client_and_account)
    with patch.object(stocks.notification, "notify_order_placed", AsyncMock()), patch.object(stocks, "audit", AsyncMock()):
        now_is(monkeypatch, at(2026, 12, 25, 10, 0))
        with pytest.raises(HTTPException) as e:
            asyncio.run(stocks.broker_order(body, user, RoutingDb()))
        assert e.value.status_code == 409 and fake.calls == []
        now_is(monkeypatch, at(2026, 12, 7, 10, 0))
        with pytest.raises(HTTPException) as e:
            asyncio.run(stocks.broker_order(body, user, RoutingDb(broker=[BrokerSettings(user_id=UID, risk_kill_switch=True)])))
        assert e.value.status_code == 409 and fake.calls == []
        try:
            asyncio.run(stocks.broker_order(body, user, RoutingDb(broker=[BrokerSettings(user_id=UID, risk_kill_switch=False)])))
        except HTTPException:
            pass
        assert len(fake.calls) == 1


# ── 재전송: kill switch·dry-run ──────────────────────────────────
def unknown_row(source="ATR_REBAL"):
    return LiveOrder(user_id=UID, client_order_id="u:005930:S:202612071030", environment="paper", symbol="005930.KS", name="삼성전자",
                     side="SELL", order_type="MARKET", quantity=1, price=0.0, order_no=None, status="UNKNOWN", source=source,
                     filled_quantity=0, avg_filled_price=0, created_at=datetime.now(timezone.utc) - timedelta(minutes=1))


def known_row():
    return LiveOrder(user_id=UID, client_order_id="k:1", environment="paper", symbol="005930.KS", name="삼성전자", side="BUY",
                     order_type="LIMIT", quantity=1, price=70_000.0, order_no="0000000777", status="ACCEPTED", source="ATR_REBAL",
                     filled_quantity=0, avg_filled_price=0, created_at=datetime.now(timezone.utc) - timedelta(minutes=1))


def transport():
    calls = []
    def h(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/order-approval"):
            return httpx.Response(200, json={"ok": True, "approvalToken": "t"})
        if req.method == "POST":
            return httpx.Response(200, json={"ok": True, "duplicate": False, "order": {"orderNo": "1", "status": "ACCEPTED"}})
        return httpx.Response(200, json={"ok": True, "order": {"orderNo": "0000000777", "status": "ACCEPTED", "filledQuantity": 0}})
    gw.set_transport(httpx.MockTransport(h))
    return calls


def run_confirm(db):
    def factory():
        class F:
            async def __aenter__(self): return db
            async def __aexit__(self, *a): return False
        return F()
    with patch.object(auto_trade, "get_session_factory", return_value=factory), \
         patch.object(auto_trade.notification, "notify_order_error", AsyncMock()), \
         patch.object(auto_trade.notification, "notify_order_filled", AsyncMock()):
        return asyncio.run(auto_trade.confirm_live_fills())


@pytest.fixture
def gwenv(monkeypatch):
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_BASE_URL", "https://sct.test")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_API_KEY", "k")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_KIS_ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "STOCK_COIN_TRADE_UNKNOWN_RESUBMIT_MIN", 10)
    now_is(monkeypatch, at(2026, 12, 7, 10, 30))


def test_resend_blocked_by_kill_switch_but_status_query_kept(gwenv):
    calls = transport()
    r1, r2 = unknown_row(), known_row()
    db = RoutingDb(live=[r1, r2], broker=[BrokerSettings(user_id=UID, risk_kill_switch=True)],
                   plans=[StrategyPlan(user_id=UID, is_active=True, dry_run=False)])
    s = run_confirm(db)
    assert s.get("kill_switch_blocked") == 1 and r1.status == "UNKNOWN"
    assert not any(m == "POST" for m, _ in calls)                       # 재전송 없음
    assert ("GET", "/openapi/v1/kis/orders/0000000777") in calls        # 기존 주문 체결 조회는 유지


def test_resend_blocked_for_atr_dry_run_or_inactive(gwenv):
    for plan in (StrategyPlan(user_id=UID, is_active=True, dry_run=True), StrategyPlan(user_id=UID, is_active=False, dry_run=False)):
        calls = transport()
        r = unknown_row()
        s = run_confirm(RoutingDb(live=[r], broker=[BrokerSettings(user_id=UID, risk_kill_switch=False)], plans=[plan]))
        assert s.get("dry_run_blocked") == 1 and not any(m == "POST" for m, _ in calls)


def test_resend_non_atr_order_not_tied_to_plan(gwenv):
    calls = transport()
    r = unknown_row(source="QUANT_AUTO")
    s = run_confirm(RoutingDb(live=[r], broker=[BrokerSettings(user_id=UID, risk_kill_switch=False)],
                              plans=[StrategyPlan(user_id=UID, is_active=True, dry_run=True)]))
    assert s.get("resubmitted") == 1 and ("POST", "/openapi/v1/kis/orders") in calls


def test_resend_allowed_normal(gwenv):
    calls = transport()
    r = unknown_row()
    s = run_confirm(RoutingDb(live=[r], broker=[BrokerSettings(user_id=UID, risk_kill_switch=False)],
                              plans=[StrategyPlan(user_id=UID, is_active=True, dry_run=False)]))
    assert s.get("resubmitted") == 1 and [c for c in calls if c[0] == "POST"][-1] == ("POST", "/openapi/v1/kis/orders")


# ── 자료 지문 ─────────────────────────────────────────────────────
def test_fingerprint_tracks_data(monkeypatch):
    f0 = gw.calendar_fingerprint()
    assert f0 == gw.calendar_fingerprint() and len(f0) == 64
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", ",".join(TEST_2027), raising=False)
    monkeypatch.setattr(settings, "KRX_CALENDAR_VERIFIED", "2027:test-" + gw._year_sha(TEST_2027), raising=False)
    monkeypatch.setattr(settings, "KRX_CALENDAR_ALLOW_TEST", "1", raising=False)
    f1 = gw.calendar_fingerprint()
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", SPECIAL + ";2027-01-04=10:00-15:30", raising=False)
    f2 = gw.calendar_fingerprint()
    monkeypatch.setattr(settings, "KRX_CALENDAR_VERIFIED", "2027:test-" + "0" * 64, raising=False)
    f3 = gw.calendar_fingerprint()
    assert len({f0, f1, f2, f3}) == 4
    assert gw.calendar_status(date(2027, 1, 4))["fingerprint"] == f3


# ── 손절 창: 폐장 − 15분 관계 유지 ──────────────────────────────────
def test_watch_window_relative_policy():
    assert sl.in_watch_window(at(2026, 12, 7, 15, 15)) and not sl.in_watch_window(at(2026, 12, 7, 15, 16))   # 정상일 불변
    assert sl.in_watch_window(at(2026, 12, 3, 16, 15)) and not sl.in_watch_window(at(2026, 12, 3, 16, 16))   # 연장 폐장 16:30
    assert sl.in_watch_window(at(2026, 12, 2, 12, 45)) and not sl.in_watch_window(at(2026, 12, 2, 12, 46))   # 조기 폐장 13:00
    assert not sl.in_watch_window(at(2026, 12, 1, 10, 4)) and sl.in_watch_window(at(2026, 12, 1, 10, 5))     # 지연 개장
