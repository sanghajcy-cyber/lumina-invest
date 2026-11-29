"""app.lib.krx_calendar 시험(O1-C). O1-B 설계 11개 + O1-C 추가 7개 사례, 게이트웨이 호환.
배포 정책: 확인된 공식 휴장일·주말만 주간 허용. 판정 실패·자료 누락은 거래일 간주. 시각·시간대를 신뢰할 수 없으면 차단."""
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from app.lib import krx_calendar as cal

KST = timezone(timedelta(hours=9))


def d(s, extra=()):
    return cal.deploy_decision(s, extra)


# ── O1-B 설계 11개 ──────────────────────────────────────────────
def test_01_regular_trading_day_during_hours_blocked():
    r = d("2026-11-26T10:00:00+09:00")
    assert r["basis"] == "regular_trading_day" and r["trading_day_for_deploy"] is True and r["allowed"] is False


def test_02_regular_trading_day_after_hours_allowed():
    r = d("2026-11-26T16:00:00+09:00")
    assert r["trading_day_for_deploy"] is True and r["in_block_window"] is False and r["allowed"] is True


def test_03_boundary_1545():
    assert d("2026-11-26T15:44:59+09:00")["allowed"] is False
    assert d("2026-11-26T15:45:00+09:00")["allowed"] is True
    assert d("2026-11-26T07:59:59+09:00")["allowed"] is True
    assert d("2026-11-26T08:00:00+09:00")["allowed"] is False


def test_04_weekend_daytime_allowed():
    r = d("2026-11-28T10:00:00+09:00")
    assert r["basis"] == "weekend" and r["allowed"] is True


def test_05_official_holiday_daytime_allowed():
    r = d("2026-12-25T10:00:00+09:00")
    assert r["basis"] == "official_holiday" and r["allowed"] is True and r["market_trading_day"] is False


def test_06_temporary_extra_holiday_is_unverified_for_deploy():
    r = d("2026-12-30T10:00:00+09:00", "2026-12-30")
    assert r["basis"] == "unverified_extra_holiday_assumed_trading_day" and r["allowed"] is False
    assert r["market_trading_day"] is False          # 시장 판정(기존 의미)에서는 휴장


def test_07_wrong_timezone_is_converted_to_kst():
    r = d("2026-11-26T01:00:00+00:00")                # = 10:00 KST
    assert r["now_kst"].startswith("2026-11-26T10:00:00") and r["allowed"] is False
    r2 = d("2026-11-26T15:30:00+00:00")               # = 다음날 00:30 KST (금)
    assert r2["date_kst"] == "2026-11-27" and r2["allowed"] is True


def test_08_missing_year_data_assumed_trading_including_weekend():
    r = d("2027-01-02T10:00:00+09:00")                # 토요일이지만 2027 자료 없음 → 보수
    assert r["year_covered"] is False and r["basis"] == "year_not_covered_assumed_trading_day" and r["allowed"] is False


def test_09_year_out_of_range_new_year_blocked():
    r = d("2027-01-01T10:00:00+09:00")
    assert r["trading_day_for_deploy"] is True and r["allowed"] is False


def test_10_module_import_failure_handled_by_caller(tmp_path):
    # 모듈 경로가 깨진 경우: CLI 가 실패(종료≠0)해야 하고, 호출자(ops/deploy_gate.sh)는 거래일·차단으로 처리한다
    p = subprocess.run([sys.executable, "-c", "import app.lib.krx_calendar_missing"], capture_output=True)
    assert p.returncode != 0


def test_11_runtime_mismatch_recorded():
    r = d("2026-11-26T16:00:00+09:00")
    assert r["interpreter"] and r["python_version"] and r["module_version"] == cal.__version__ and r["data_sha256"] == cal.DATA_SHA256


# ── O1-C 추가 ─────────────────────────────────────────────────
def test_12_just_before_and_exact_boundary_microseconds():
    assert d(datetime(2026, 11, 26, 15, 44, 59, 999999, tzinfo=KST))["allowed"] is False
    assert d(datetime(2026, 11, 26, 15, 45, 0, 0, tzinfo=KST))["allowed"] is True


def test_13_current_time_unavailable_blocks():
    for bad in (None, "", "not-a-time", "2026-13-40T10:00:00+09:00"):
        r = d(bad)
        assert r["allowed"] is False and r["trading_day_for_deploy"] is None


def test_14_naive_time_blocks():
    r = d("2026-12-25T10:00:00")                      # 휴장일이라도 시간대 없음 → 차단
    assert r["basis"] == "time_without_timezone" and r["allowed"] is False


def test_15_corrupted_holiday_data_assumed_trading(monkeypatch):
    bad = dict(cal.OFFICIAL_HOLIDAYS); bad[2026] = frozenset(set(bad[2026]) - {"2026-12-25"})
    monkeypatch.setattr(cal, "OFFICIAL_HOLIDAYS", bad)
    r = d("2026-12-25T10:00:00+09:00")
    assert r["data_valid"] is False and "data_sha256_mismatch" in r["data_problems"] and r["allowed"] is False


def test_16_malformed_date_in_data_detected():
    assert cal.data_problems({2026: frozenset({"2026-02-30"})}, cal.data_sha256({2026: frozenset({"2026-02-30"})}))
    assert cal.data_problems({2026: frozenset({"2027-01-01"})}, cal.data_sha256({2026: frozenset({"2027-01-01"})}))


def test_17_malformed_extra_does_not_relax():
    r = d("2026-12-25T10:00:00+09:00", "2026-12-3x")
    assert r["data_valid"] is False and r["allowed"] is False


def test_18_cli_json_and_exit_codes():
    ok = subprocess.run([sys.executable, "-m", "app.lib.krx_calendar", "decide", "--now", "2026-12-25T10:00:00+09:00"], capture_output=True, text=True)
    assert ok.returncode == 0 and json.loads(ok.stdout)["allowed"] is True
    bad = subprocess.run([sys.executable, "-m", "app.lib.krx_calendar", "decide", "--now", "garbage"], capture_output=True, text=True)
    assert bad.returncode == 2 and json.loads(bad.stdout)["allowed"] is False


def test_19_module_has_no_app_settings_dependency():
    # 실제 import 문(AST)과, 새 프로세스에서 import 했을 때 올라온 모듈로 확인한다(문서 문자열의 단어는 보지 않는다)
    import ast
    tree = ast.parse(open(cal.__file__, encoding="utf-8").read())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not [m for m in mods if m.split(".")[0] in ("pydantic", "pydantic_settings", "httpx", "app")]
    out = subprocess.run([sys.executable, "-c", "import sys, app.lib.krx_calendar; print(sorted(m for m in sys.modules if m.split('.')[0] in ('pydantic','pydantic_settings','httpx') or m == 'app.config'))"],
                         capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == "[]"


# ── 기존 게이트웨이 호환 ──────────────────────────────────────────
def test_20_gateway_compat_same_data_and_semantics():
    from app.services.brokers import stock_coin_trade_gateway as gw
    assert gw.KRX_HOLIDAYS_2026 == cal.OFFICIAL_HOLIDAYS[2026] and len(gw.KRX_HOLIDAYS_2026) == 17
    assert gw.KRX_HOLIDAY_DATA_YEARS == frozenset({2026})
    for day in (date(2026, 12, 25), date(2026, 11, 26), date(2026, 11, 28)):
        assert gw.is_krx_trading_day(day) == cal.is_trading_day(day)
    # FU-7C2 변경: 자료 미검증 연도는 게이트웨이(주문 판정)에서 UNKNOWN = 거래일 아님. krx_calendar.is_trading_day(배포 게이트 공용 모듈)는
    # 기존 의미(주말만 거름)를 유지한다. 이전 기대: 둘 다 2027-01-01 을 거래일로 판정.
    assert cal.is_trading_day(date(2027, 1, 1)) and not gw.is_krx_trading_day(date(2027, 1, 1))
    assert gw.market_state(date(2027, 1, 1)) == gw.MARKET_UNKNOWN
    assert gw.krx_holidays_known(2026) and not gw.krx_holidays_known(2027)
