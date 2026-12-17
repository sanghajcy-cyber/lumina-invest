"""FU-7 E2 + 특별 거래시간 결합: 시험용 2027 자료(TEST_ONLY, 공식 아님)로 연도 경계·첫 거래일 지연 개장 시나리오."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.config import settings
from app.services.atr_strategy import executor as ex
from app.services.atr_strategy import stoploss as sl
from app.services.brokers import stock_coin_trade_gateway as gw

KST = timezone(timedelta(hours=9))
TEST_2027 = ["2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-07-19",
             "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31"]


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=KST)


@pytest.fixture(autouse=True)
def base(monkeypatch):
    monkeypatch.setattr(settings, "KRX_EXTRA_HOLIDAYS", ",".join(TEST_2027), raising=False)
    monkeypatch.setattr(settings, "KRX_CALENDAR_VERIFIED", "2027:test-" + gw._year_sha(TEST_2027), raising=False)
    monkeypatch.setattr(settings, "KRX_CALENDAR_ALLOW_TEST", "1", raising=False)
    monkeypatch.setattr(settings, "KRX_SPECIAL_SESSIONS", "2027-01-04=10:00-15:30", raising=False)
    gw._calendar_cache.clear(); gw._sessions_cache.clear()
    yield
    gw._calendar_cache.clear(); gw._sessions_cache.clear()


def test_year_boundary():
    assert gw.market_state(date(2026, 12, 30)) == "OPEN"
    assert gw.market_state(date(2026, 12, 31)) == "CLOSED"
    assert gw.market_state(date(2027, 1, 1)) == "CLOSED"
    assert gw.market_state(date(2027, 1, 4)) == "OPEN"
    assert gw.first_trading_day_of_month(2027, 1) == date(2027, 1, 4)
    assert gw.market_state(date(2028, 1, 3)) == "UNKNOWN"


def test_first_trading_day_delayed_open_rebalance_and_stops():
    assert not gw.is_krx_market_open(at(2027, 1, 4, 9, 30))
    assert gw.is_krx_market_open(at(2027, 1, 4, 10, 0))
    assert ex.current_round(at(2027, 1, 4, 9, 10), "BUY") is None
    assert ex.current_round(at(2027, 1, 4, 10, 10), "BUY")[0] == 0
    assert not sl.in_watch_window(at(2027, 1, 4, 9, 30)) and sl.in_watch_window(at(2027, 1, 4, 10, 5))


def test_all_2027_days_and_first_days():
    d, opens = date(2027, 1, 1), 0
    while d.year == 2027:
        st = gw.market_state(d)
        expect = "CLOSED" if d.weekday() >= 5 or d.isoformat() in TEST_2027 else "OPEN"
        assert st == expect, d
        opens += st == "OPEN"
        d += timedelta(days=1)
    assert opens == 261 - len(TEST_2027)
    firsts = {m: gw.first_trading_day_of_month(2027, m) for m in range(1, 13)}
    assert firsts[1] == date(2027, 1, 4) and firsts[3] == date(2027, 3, 2) and firsts[5] == date(2027, 5, 4)


def test_test_marker_rejected_without_allow(monkeypatch):
    monkeypatch.setattr(settings, "KRX_CALENDAR_ALLOW_TEST", "", raising=False)
    assert gw.market_state(date(2027, 1, 4)) == "UNKNOWN"
