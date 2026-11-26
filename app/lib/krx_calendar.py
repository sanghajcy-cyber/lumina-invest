"""KRX 거래일·휴장일 판정과 배포 시간 판정(표준 라이브러리만 사용).

앱 설정(pydantic-settings)·httpx 를 import 하지 않는다. 그래서 어느 실행 환경에서도 import 된다.
기존 `app.services.brokers.stock_coin_trade_gateway` 의 휴장일 함수는 이 모듈의 공식 목록을 그대로 쓴다(이름·의미 유지).

두 가지 판정을 구분한다.
  1) 시장 판정(`is_trading_day`): 기존 게이트웨이와 같은 의미. 목록이 없는 해는 주말만 거른다.
  2) 배포 판정(`deploy_decision`): 보수적. 확인된 공식 휴장일과 주말에만 주간 배포를 허용한다.
     - 휴장일 자료가 없는 해, 자료가 손상된 경우 → 거래일로 간주(주말 포함)
     - 공식 확인되지 않은 추가 휴장일(KRX_EXTRA_HOLIDAYS) → 배포에서는 거래일로 간주
     - 시각에 시간대가 없거나 해석할 수 없으면 → 차단(시각을 신뢰할 수 없음)
     - 거래일로 판단(또는 간주)되고 KST 08:00 ≤ t < 15:45 이면 차단. 15:45:00 은 허용

CLI: python -m app.lib.krx_calendar decide --now 2026-11-26T21:41:00+09:00 [--extra 2026-12-30,...]
     → JSON 한 줄. 판정을 못 하면 종료 코드 2(호출자는 거래일·차단으로 처리해야 한다)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable

__version__ = "1.0.0"

KST = timezone(timedelta(hours=9), "KST")
DEPLOY_BLOCK_START = time(8, 0)
DEPLOY_BLOCK_END = time(15, 45)   # 이 시각부터 허용(경계 포함 허용)

# 공식 휴장일(연도별). 2026: 기존 stock_coin_trade_gateway.KRX_HOLIDAYS_2026 과 같은 17일.
# 2026-10-02 웹 공개 일정(jangjeon.kr/events/holidays, glasswallet 2026 휴장일 안내)과 대조함.
# 대조 결과: 제헌절(7/17) 추가, 추석 대체공휴일로 넣었던 9/28 은 출처 목록에 없어 제외. KRX 공식 공시와 다르면 KRX_EXTRA_HOLIDAYS 로 보완한다.
# 2027 이후는 공식 자료 확인 전까지 넣지 않는다(FU-7).
OFFICIAL_HOLIDAYS: dict[int, frozenset[str]] = {
    2026: frozenset({
        "2026-01-01",                                # 신정
        "2026-02-16", "2026-02-17", "2026-02-18",    # 설 연휴
        "2026-03-02",                                # 삼일절 대체공휴일 (3/1 일요일)
        "2026-05-01",                                # 근로자의 날 (KRX 휴장)
        "2026-05-05",                                # 어린이날
        "2026-05-25",                                # 부처님오신날 대체공휴일 (5/24 일요일)
        "2026-06-03",                                # 전국동시지방선거
        "2026-07-17",                                # 제헌절 (2026 공휴일 재지정)
        "2026-08-17",                                # 광복절 대체공휴일 (8/15 토요일)
        "2026-09-24", "2026-09-25",                  # 추석 연휴 (9/26 토요일)
        "2026-10-05",                                # 개천절 대체공휴일 (10/3 토요일)
        "2026-10-09",                                # 한글날
        "2026-12-25",                                # 성탄절
        "2026-12-31",                                # 연말 휴장
    }),
}
OFFICIAL_SOURCES: dict[int, str] = {
    2026: "2026-10-02 웹 공개 일정 대조(jangjeon.kr/events/holidays, glasswallet). KRX 공식 공시와 다르면 KRX_EXTRA_HOLIDAYS 로 보완",
}
# 자료 무결성: OFFICIAL_HOLIDAYS 의 정규화 JSON SHA256. 목록을 고치면 이 값도 함께 고쳐야 한다(시험이 확인).
DATA_SHA256 = "cc747179b78eac73a9bcd0f3d5f8992e554cab6588b6838ce90b0485f750879f"


def _canonical(data: dict[int, Iterable[str]] | None = None) -> bytes:
    data = OFFICIAL_HOLIDAYS if data is None else data
    return json.dumps({str(y): sorted(v) for y, v in sorted(data.items())}, separators=(",", ":")).encode()


def data_sha256(data: dict[int, Iterable[str]] | None = None) -> str:
    return hashlib.sha256(_canonical(data)).hexdigest()


def data_problems(data: dict[int, Iterable[str]] | None = None, expected_sha: str | None = None) -> list[str]:
    """자료 무결성 문제 목록(없으면 []): 해시 불일치, 날짜 형식 오류, 연도 불일치."""
    data = OFFICIAL_HOLIDAYS if data is None else data
    expected_sha = DATA_SHA256 if expected_sha is None else expected_sha
    out = []
    if data_sha256(data) != expected_sha:
        out.append("data_sha256_mismatch")
    for y, days in data.items():
        for d in days:
            try:
                if date.fromisoformat(d).year != y or len(d) != 10:
                    out.append(f"year_mismatch:{d}")
            except (TypeError, ValueError):
                out.append(f"bad_date:{d!r}")
    return out


def parse_extra(text: str | Iterable[str] | None) -> frozenset[str]:
    """추가 휴장일(쉼표 구분 YYYY-MM-DD). 형식이 틀리면 ValueError(조용히 무시하지 않는다)."""
    if text is None:
        return frozenset()
    items = text.split(",") if isinstance(text, str) else list(text)
    out = set()
    for raw in items:
        s = str(raw).strip()
        if not s:
            continue
        if len(s) != 10:
            raise ValueError(f"추가 휴장일 형식 오류: {s!r}")
        date.fromisoformat(s)
        out.add(s)
    return frozenset(out)


def holidays(year: int | None = None, extra: Iterable[str] = ()) -> frozenset[str]:
    """공식 + 추가 휴장일. year 를 주면 그 해만."""
    allv = set().union(*OFFICIAL_HOLIDAYS.values()) | set(extra)
    return frozenset(d for d in allv if year is None or d.startswith(f"{year}-"))


def is_known_year(year: int, extra: Iterable[str] = ()) -> bool:
    """그 해 휴장일 목록이 있는지(공식 목록 연도 또는 추가 휴장일에 그 해 날짜가 하나라도 있음). 기존 krx_holidays_known 과 같은 의미."""
    return year in OFFICIAL_HOLIDAYS or any(d.startswith(f"{year}-") for d in extra)


def is_trading_day(day: date, extra: Iterable[str] = ()) -> bool:
    """시장 판정(기존 의미): 주말·휴장일 제외. 목록이 없는 해는 주말만 거른다."""
    return day.weekday() < 5 and day.isoformat() not in holidays(extra=extra)


def deploy_decision(now: datetime | str | None, extra: Iterable[str] | str | None = ()) -> dict:
    """배포 허용 판정(보수적). 반환 dict 의 allowed 가 False 면 배포하지 않는다."""
    rec: dict = dict(module="app.lib.krx_calendar", module_version=__version__, data_sha256=data_sha256(), interpreter=sys.executable,
                     python_version=platform.python_version(), block_window_kst=f"{DEPLOY_BLOCK_START:%H:%M}~{DEPLOY_BLOCK_END:%H:%M}(종료 시각 허용)")
    # 1) 시각
    try:
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        if not isinstance(now, datetime):
            raise ValueError("시각 없음")
    except (TypeError, ValueError) as e:
        return dict(rec, allowed=False, trading_day_for_deploy=None, basis="time_unparseable", reason=f"시각을 해석할 수 없어 차단: {e}")
    if now.tzinfo is None or now.utcoffset() is None:
        return dict(rec, allowed=False, trading_day_for_deploy=None, basis="time_without_timezone", reason="시간대 없는 시각이라 신뢰할 수 없어 차단")
    kst = now.astimezone(KST)
    d = kst.date()
    rec.update(now_input=now.isoformat(), now_kst=kst.isoformat(), date_kst=d.isoformat(), weekday=d.weekday(), year=d.year,
               year_covered=d.year in OFFICIAL_HOLIDAYS, data_source=OFFICIAL_SOURCES.get(d.year))
    # 2) 자료·추가 휴장일
    problems = data_problems()
    try:
        ext = parse_extra(extra)
        ext_ok = True
    except ValueError as e:
        ext, ext_ok = frozenset(), False
        problems = problems + [f"extra_invalid:{e}"]
    rec.update(data_valid=not problems, data_problems=problems)
    # 3) 거래일 판단(배포용, 보수)
    ds = d.isoformat()
    if problems:
        trading, basis = True, "data_invalid_assumed_trading_day"
    elif d.year not in OFFICIAL_HOLIDAYS:
        trading, basis = True, "year_not_covered_assumed_trading_day"
    elif d.weekday() >= 5:
        trading, basis = False, "weekend"
    elif ds in OFFICIAL_HOLIDAYS[d.year]:
        trading, basis = False, "official_holiday"
    elif ds in ext:
        trading, basis = True, "unverified_extra_holiday_assumed_trading_day"
    else:
        trading, basis = True, "regular_trading_day"
    in_window = DEPLOY_BLOCK_START <= kst.time() < DEPLOY_BLOCK_END
    allowed = not (trading and in_window)
    reason = (f"차단: 거래일({basis}) KST {kst:%H:%M:%S} 가 {rec['block_window_kst']} 안" if not allowed
              else (f"허용: {basis}" if not trading else f"허용: 거래일이지만 KST {kst:%H:%M:%S} 는 차단 시간 밖"))
    rec.update(market_trading_day=is_trading_day(d, ext) if ext_ok else None, trading_day_for_deploy=trading, basis=basis,
               in_block_window=in_window, allowed=allowed, reason=reason)
    return rec


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.lib.krx_calendar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("decide", help="배포 허용 판정 JSON")
    p.add_argument("--now", required=True, help="시간대가 있는 ISO 8601 시각(예: 2026-11-26T21:41:00+09:00)")
    p.add_argument("--extra", default="", help="추가 휴장일(쉼표 구분 YYYY-MM-DD). 배포 판정에서는 미확인 자료로 본다")
    sub.add_parser("info", help="모듈·자료 정보")
    a = ap.parse_args(argv)
    if a.cmd == "info":
        print(json.dumps(dict(module_version=__version__, data_sha256=data_sha256(), data_problems=data_problems(), years=sorted(OFFICIAL_HOLIDAYS),
                              interpreter=sys.executable, python_version=platform.python_version()), ensure_ascii=False))
        return 0
    out = deploy_decision(a.now, a.extra)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("trading_day_for_deploy") is not None else 2


if __name__ == "__main__":
    sys.exit(_main())
