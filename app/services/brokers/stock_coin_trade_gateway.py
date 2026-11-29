"""stock-coin-trade KIS 자동매매 Open API 클라이언트 (서버 간 호출).

계약: docs/contracts/kis-autotrade-api.md (세 저장소 공통). 주문은 2단계다.
  ① POST /openapi/v1/kis/order-approval  → 60초 1회용 승인 토큰 (주문 의도 해시에 묶임)
  ② POST /openapi/v1/kis/orders          → 승인 토큰 + 동일 본문 + clientOrderId(멱등키)

규칙
  - 주문(②)은 재시도하지 않는다. 연결 오류면 GatewayError(code="GATEWAY_UNREACHABLE")를 올리고 호출자가
    체결 조회로 확인한다. 승인 토큰 발급·조회·잔고는 1회 재시도한다.
  - ①과 ② 사이에 수량·가격을 바꾸지 않는다 (바꾸면 403 APPROVAL_INVALID).
  - 이 모듈은 DB·Celery에 의존하지 않는다. 테스트는 ``set_transport()``로 httpx MockTransport를 꽂는다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime, time, timezone, timedelta
from typing import Any

import httpx

from app.config import settings
from app.lib import krx_calendar as _krx_calendar

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
_transport: httpx.AsyncBaseTransport | None = None  # 테스트용 주입 지점


class GatewayError(Exception):
    def __init__(self, message: str, code: str = "GATEWAY_ERROR", status_code: int = 502, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    global _transport
    _transport = transport


def is_configured() -> bool:
    return bool(settings.STOCK_COIN_TRADE_BASE_URL and settings.STOCK_COIN_TRADE_API_KEY)


def environment() -> str:
    env = (settings.STOCK_COIN_TRADE_KIS_ENVIRONMENT or "paper").strip().lower()
    return env if env in ("paper", "real") else "paper"


def default_order_type() -> str:
    ot = (settings.STOCK_COIN_TRADE_ORDER_TYPE or "LIMIT").strip().upper()
    return ot if ot in ("LIMIT", "MARKET") else "LIMIT"


KRX_OPEN = (9, 0)     # 정규장 시작 09:00 KST
KRX_CLOSE = (15, 30)  # 정규장 종료 15:30 KST (15:20~15:30 종가 단일가 포함)


# KRX 휴장일 공식 목록은 app/lib/krx_calendar.py(표준 라이브러리 전용, 배포 게이트와 공용)에 있다. 이름·의미는 그대로 둔다(O1-C).
KRX_HOLIDAYS_2026: frozenset[str] = _krx_calendar.OFFICIAL_HOLIDAYS[2026]


KRX_HOLIDAY_DATA_YEARS: frozenset[int] = frozenset(_krx_calendar.OFFICIAL_HOLIDAYS)   # 휴장일 목록을 코드에 갖고 있는 연도

# ── FU-7 E2: 거래일 3상태(OPEN / CLOSED / UNKNOWN) ────────────────────────────────────────────
# UNKNOWN(그 해 휴장일 자료가 검증되지 않음)을 OPEN 으로 처리하지 않는다. 자동 주문은 OPEN 인 날에만 나간다.
# 추가 연도는 KRX_EXTRA_HOLIDAYS(그 해 평일 휴장일 전체, 엄격 형식) + KRX_CALENDAR_VERIFIED('YYYY:<sha256>')가
# 함께 있고, sha256(정렬된 그 해 날짜를 쉼표로 이은 문자열)이 일치할 때만 "검증된 연도"가 된다.
# 날짜 하나만 있는 목록은 SHA 가 맞지 않아 검증된 연도가 되지 않는다(외부 검증기 tools/krx_calendar 가 값을 만든다).
# 'test-' 접두 표지(시험 자료)는 KRX_CALENDAR_ALLOW_TEST=1(격리 시험 전용)일 때만 받는다.
MARKET_OPEN, MARKET_CLOSED, MARKET_UNKNOWN = "OPEN", "CLOSED", "UNKNOWN"
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_VERIFIED_RE = re.compile(r"(\d{4}):(test-)?([0-9a-f]{64})")
_calendar_cache: dict[tuple, dict] = {}
_warned: set[tuple] = set()


def _year_sha(dates) -> str:
    return hashlib.sha256(",".join(sorted(dates)).encode()).hexdigest()


def calendar_config() -> dict:
    """설정을 엄격하게 해석한다(값이 같으면 캐시). 형식 오류는 조용히 무시하지 않고 errors 에 남긴다.

    오류가 있으면 추가 연도는 하나도 검증되지 않는다(내장 2026 은 그대로 동작한다).
    """
    raw_extra = str(getattr(settings, "KRX_EXTRA_HOLIDAYS", "") or "")
    raw_ver = str(getattr(settings, "KRX_CALENDAR_VERIFIED", "") or "")
    allow_test = str(getattr(settings, "KRX_CALENDAR_ALLOW_TEST", "") or "").strip().lower() in ("1", "true", "yes")
    key = (raw_extra, raw_ver, allow_test)
    if key in _calendar_cache:
        return _calendar_cache[key]
    errors: list[str] = []
    extra: set[str] = set()
    if raw_extra:
        for i, item in enumerate(raw_extra.split(",")):
            if item == "" or item != item.strip() or not _DATE_RE.fullmatch(item):
                errors.append(f"KRX_EXTRA_HOLIDAYS[{i}] 형식 오류: {item!r}")
                continue
            try:
                if date.fromisoformat(item).isoformat() != item:
                    raise ValueError
            except ValueError:
                errors.append(f"KRX_EXTRA_HOLIDAYS[{i}] 존재하지 않는 날짜: {item!r}")
                continue
            if item in extra:
                errors.append(f"KRX_EXTRA_HOLIDAYS 중복: {item}")
            extra.add(item)
    verified: dict[int, tuple[str, bool]] = {}
    if raw_ver:
        for part in raw_ver.split(","):
            m = _VERIFIED_RE.fullmatch(part)
            if not m:
                errors.append(f"KRX_CALENDAR_VERIFIED 형식 오류: {part!r}")
                continue
            y, is_test, sha = int(m.group(1)), bool(m.group(2)), m.group(3)
            if is_test and not allow_test:
                errors.append(f"KRX_CALENDAR_VERIFIED {y}: 시험 자료(test-) — 운영에서는 받지 않는다")
                continue
            verified[y] = (sha, is_test)
    years_in_extra = {int(d[:4]) for d in extra}
    verified_years: set[int] = set()
    for y in sorted(years_in_extra | set(verified)):
        if y in KRX_HOLIDAY_DATA_YEARS:
            continue   # 내장 연도의 추가 휴장일(임시공휴일 등)은 휴장을 늘리기만 하므로 표지 없이 받는다(기존 의미 유지)
        if y not in verified:
            errors.append(f"{y}: KRX_CALENDAR_VERIFIED 표지 없음 — 미검증 연도(UNKNOWN)")
            continue
        got = _year_sha(d for d in extra if d.startswith(f"{y}-"))
        if got != verified[y][0]:
            errors.append(f"{y}: 휴장일 목록 SHA 불일치(누락·추가 또는 다른 자료) — 미검증 연도(UNKNOWN)")
            continue
        verified_years.add(y)
    if errors:
        verified_years = set()   # 설정 오류가 하나라도 있으면 추가 연도는 모두 UNKNOWN(부분 신뢰 금지)
    out = {"extra": frozenset(extra), "verified_years": frozenset(verified_years), "errors": errors,
           "test_years": sorted(y for y, (_, t) in verified.items() if t and y in verified_years)}
    _calendar_cache.clear()
    _calendar_cache[key] = out
    return out


def _extra_holidays() -> set[str]:
    return set(calendar_config()["extra"])


def krx_holidays() -> set[str]:
    return set(KRX_HOLIDAYS_2026) | _extra_holidays()


def krx_holidays_known(year: int) -> bool:
    """그 해 휴장일 자료가 검증되었는지(내장 연도 또는 SHA 가 맞는 검증 연도). 날짜 하나의 존재로 판단하지 않는다(E2)."""
    return year in KRX_HOLIDAY_DATA_YEARS or year in calendar_config()["verified_years"]


def _warn_once(tag: str, day: date, msg: str) -> None:
    k = (tag, day.isoformat(), msg)
    if k not in _warned:
        _warned.add(k)
        logger.critical("KRX_CALENDAR %s %s: %s", tag, day.isoformat(), msg)


def market_state(day: date) -> str:
    """OPEN / CLOSED / UNKNOWN. 주말은 자료와 무관하게 CLOSED."""
    if day.weekday() >= 5:
        return MARKET_CLOSED
    if not krx_holidays_known(day.year):
        cfg = calendar_config()
        _warn_once("UNKNOWN", day, f"{day.year}년 KRX 휴장일 자료가 검증되지 않아 자동 주문을 막는다. 오류: {cfg['errors'][:3]}")
        return MARKET_UNKNOWN
    return MARKET_CLOSED if day.strftime("%Y-%m-%d") in krx_holidays() else MARKET_OPEN


def calendar_status(day: date | None = None) -> dict:
    """운영 상태 표시용(읽기 전용): 오늘 상태, 검증 연도, 설정 오류."""
    day = day or datetime.now(KST).date()
    cfg = calendar_config()
    return {"date": day.isoformat(), "state": market_state(day), "builtin_years": sorted(KRX_HOLIDAY_DATA_YEARS),
            "verified_years": sorted(cfg["verified_years"]), "test_years": cfg["test_years"], "config_errors": cfg["errors"],
            "fingerprint": calendar_fingerprint()}


def is_krx_trading_day(day: date) -> bool:
    """KRX 거래일 여부 = market_state == OPEN. UNKNOWN(자료 미검증 연도)은 거래일이 아니다(E2)."""
    return market_state(day) == MARKET_OPEN


def first_trading_day_of_month(year: int, month: int) -> date | None:
    """그 달 첫 거래일. 그 해 자료가 UNKNOWN 이면 None(무한 반복·오판 방지, E2)."""
    if not krx_holidays_known(year):
        return None
    day = date(year, month, 1)
    while day.month == month:
        if is_krx_trading_day(day):
            return day
        day += timedelta(days=1)
    return None


def is_first_trading_day_of_month(day: date) -> bool:
    first = first_trading_day_of_month(day.year, day.month)
    return first is not None and day == first


def calendar_unknown_now(now: datetime | None = None) -> bool:
    """오늘(KST)이 자료 미검증 연도인지. 기존 장 운영 검사 바로 앞에 두는 E2 guard."""
    return market_state((now or datetime.now(KST)).astimezone(KST).date()) == MARKET_UNKNOWN


def order_submission_block_reason(now: datetime | None = None) -> str | None:
    """신규 주문·재전송 공통 guard(E2). 막아야 하면 사유 코드, 아니면 None. 조회·체결 확인·취소는 이 guard 를 쓰지 않는다.

    - UNKNOWN(자료 미검증 연도): 항상 막는다(장 운영시간 강제 설정과 무관).
    - CLOSED(주말·휴장일): STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS=true(기본·운영값)일 때 막는다 — 기존 의미 유지.
    """
    kst = (now or datetime.now(KST)).astimezone(KST)
    st = market_state(kst.date())
    if st == MARKET_UNKNOWN:
        return "KRX_CALENDAR_UNKNOWN"
    if st == MARKET_CLOSED and enforce_market_hours():
        return "KRX_MARKET_CLOSED_DAY"
    if enforce_market_hours() and not is_krx_market_open(kst):
        # FU-7C2: 세션 밖(장 시작 전·종료 후, 지연 개장 전, 조기 폐장 후, 세션 미확정·설정 오류)
        return "KRX_OUTSIDE_SESSION"
    return None


def calendar_fingerprint() -> str:
    """FU-7C2: 이 프로세스가 실제로 쓰는 거래일·거래시간 자료의 지문. app 과 worker 가 같은 자료를 쓰는지 비교한다."""
    cfg = calendar_config()
    sess = special_sessions_config()
    canon = {"v": 1, "builtin": {str(y): sorted(KRX_HOLIDAYS_2026) for y in sorted(KRX_HOLIDAY_DATA_YEARS)},
             "extra": sorted(cfg["extra"]), "verified_years": sorted(cfg["verified_years"]), "test_years": cfg["test_years"],
             "calendar_errors": len(cfg["errors"]),
             "sessions": {d: (None if v is None else [v[0].isoformat("minutes"), v[1].isoformat("minutes")]) for d, v in sorted(sess["sessions"].items())},
             "session_errors": len(sess["errors"])}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ── FU-7 특별 거래시간(지연 개장·조기 폐장) ──────────────────────────────────────────────────
# KRX_SPECIAL_SESSIONS = 'YYYY-MM-DD=HH:MM-HH:MM;YYYY-MM-DD=UNCONFIRMED;…' (외부 검증기 tools/krx_calendar 가 만든다)
#   HH:MM-HH:MM : 그날 정규장 시작·종료(KST). 기본은 09:00-15:30.
#   UNCONFIRMED : 그날 거래시간이 확정되지 않음 → 자동 주문을 내지 않는다(세션 없음).
# 형식 오류가 하나라도 있으면 어느 날이 특별한지 알 수 없으므로 모든 날 세션 없음(fail-closed) + CRITICAL 로그.
_SESSION_RE = re.compile(r"(\d{4}-\d{2}-\d{2})=(?:(\d{2}):(\d{2})-(\d{2}):(\d{2})|(UNCONFIRMED))")
_sessions_cache: dict[str, dict] = {}


def special_sessions_config() -> dict:
    raw = str(getattr(settings, "KRX_SPECIAL_SESSIONS", "") or "")
    if raw in _sessions_cache:
        return _sessions_cache[raw]
    errors: list[str] = []
    sessions: dict[str, tuple[time, time] | None] = {}
    for part in (raw.split(";") if raw else []):
        m = _SESSION_RE.fullmatch(part)
        if not m:
            errors.append(f"KRX_SPECIAL_SESSIONS 형식 오류: {part!r}")
            continue
        d = m.group(1)
        try:
            if date.fromisoformat(d).isoformat() != d:
                raise ValueError
        except ValueError:
            errors.append(f"KRX_SPECIAL_SESSIONS 존재하지 않는 날짜: {d!r}")
            continue
        if d in sessions:
            errors.append(f"KRX_SPECIAL_SESSIONS 중복: {d}")
            continue
        if m.group(6):
            sessions[d] = None
            continue
        try:
            o, c = time(int(m.group(2)), int(m.group(3))), time(int(m.group(4)), int(m.group(5)))
        except ValueError:
            errors.append(f"KRX_SPECIAL_SESSIONS 존재하지 않는 시각: {part!r}")
            continue
        if not (time(7, 0) <= o < c <= time(18, 0)):
            errors.append(f"KRX_SPECIAL_SESSIONS 시각 범위 오류(07:00 ≤ 시작 < 종료 ≤ 18:00): {part!r}")
            continue
        sessions[d] = (o, c)
    out = {"sessions": sessions, "errors": errors}
    if errors:
        logger.critical("KRX_SPECIAL_SESSIONS 설정 오류 — 모든 날 자동 주문 세션 없음(fail-closed): %s", errors[:3])
    _sessions_cache.clear()
    _sessions_cache[raw] = out
    return out


def session_for(day: date) -> tuple[time, time] | None:
    """그날 정규장 (시작, 종료). 휴장·주말·세션 미확정·설정 오류면 None. 거래일 판정은 별도(is_krx_trading_day)."""
    cfg = special_sessions_config()
    if cfg["errors"]:
        return None
    iso = day.isoformat()
    if iso in cfg["sessions"]:
        return cfg["sessions"][iso]
    return time(*KRX_OPEN), time(*KRX_CLOSE)


def is_krx_market_open(now: datetime | None = None) -> bool:
    """KRX 정규장 시간(기본 평일 09:00~15:30 KST, 특별 거래시간 반영, 휴장일 제외) 여부."""
    kst = (now or datetime.now(KST)).astimezone(KST)
    if not is_krx_trading_day(kst.date()):
        return False
    sess = session_for(kst.date())
    if sess is None:
        return False
    t = kst.time().replace(second=0, microsecond=0)
    return sess[0] <= t < sess[1]


def enforce_market_hours() -> bool:
    return bool(getattr(settings, "STOCK_COIN_TRADE_ENFORCE_MARKET_HOURS", True))


def normalize_symbol(symbol: str) -> str:
    """lumina 내부 표기(005930.KS / 005930.KQ)를 KRX 6자리 코드로."""
    code = str(symbol or "").strip().upper()
    for suffix in (".KS", ".KQ"):
        if code.endswith(suffix):
            code = code[: -len(suffix)]
    if len(code) != 6 or not code.isdigit():
        raise GatewayError(f"KRX 6자리 종목코드가 아닙니다: {symbol}", "INVALID_SYMBOL", 400)
    return code


def normalize_side(side: str) -> str:
    s = str(side or "").strip().upper()
    if s not in ("BUY", "SELL"):
        raise GatewayError(f"side는 buy/sell 이어야 합니다: {side}", "INVALID_SIDE", 400)
    return s


def tick_size(price: int) -> int:
    """KRX 호가 단위 (2023-01-25 개편, 전 시장 공통). stock-coin-trade kis._kis_tick_size 와 동일."""
    if price < 2_000:
        return 1
    if price < 5_000:
        return 5
    if price < 20_000:
        return 10
    if price < 50_000:
        return 50
    if price < 200_000:
        return 100
    if price < 500_000:
        return 500
    return 1_000


def align_price_to_tick(price: float, side: str) -> int:
    """지정가를 호가 단위에 맞춘다. 매수는 올림(체결 확률↑), 매도는 내림."""
    base = int(price)
    tick = tick_size(base)
    down = (base // tick) * tick
    if normalize_side(side) == "BUY" and down < price:
        return down + tick
    return down


_ORDER_TAG_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def make_client_order_id(user_id: str, symbol: str, side: str, now: datetime | None = None,
                         tag: str = "", seq: int | None = None) -> str:
    """멱등키. 최대 64자.

    기본(tag 없음)은 (사용자, 종목, 방향, 분) — 사이클(기본 3분) 1회 + 쿨다운 전제의 자동매매용이다.
    같은 분에 같은 종목·방향으로 여러 주문을 낼 수 있는 호출자(시분할 회차·손절)는 tag(대문자·숫자·_-, 16자 이내)와
    seq(회차·시도 번호)를 붙여 서로 다른 주문이 같은 키로 묶여 duplicate 처리되지 않게 한다.
    """
    stamp = (now or datetime.now(KST)).astimezone(KST).strftime("%Y%m%d%H%M")
    uid = str(user_id).replace("-", "")[:12]
    base = f"{uid}:{normalize_symbol(symbol)}:{normalize_side(side)[0]}:{stamp}"
    tag = str(tag or "").strip().upper()
    if tag:
        if len(tag) > 16 or not set(tag) <= _ORDER_TAG_CHARS:
            raise GatewayError(f"주문 태그 형식이 올바르지 않습니다: {tag!r}", "INVALID_REQUEST", 400)
        base += f":{tag}"
    if seq is not None:
        if int(seq) < 0:
            raise GatewayError("주문 순번은 0 이상이어야 합니다.", "INVALID_REQUEST", 400)
        base += f":{int(seq)}"
    if len(base) > 64:
        raise GatewayError("clientOrderId가 64자를 넘습니다.", "INVALID_REQUEST", 400)
    return base


def _client(timeout: float | None = None) -> httpx.AsyncClient:
    if not is_configured():
        raise GatewayError("STOCK_COIN_TRADE_BASE_URL / STOCK_COIN_TRADE_API_KEY 가 설정되지 않았습니다.", "GATEWAY_NOT_CONFIGURED", 503)
    return httpx.AsyncClient(
        base_url=settings.STOCK_COIN_TRADE_BASE_URL.rstrip("/"),
        headers={"Authorization": f"Bearer {settings.STOCK_COIN_TRADE_API_KEY}", "Accept": "application/json"},
        timeout=timeout or settings.STOCK_COIN_TRADE_TIMEOUT,
        transport=_transport,
    )


def _raise_for_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise GatewayError(f"게이트웨이가 JSON을 반환하지 않았습니다 (HTTP {response.status_code})", "GATEWAY_INVALID_RESPONSE", 502) from exc
    if response.status_code >= 400 or body.get("ok") is False:
        code = str(body.get("error") or f"HTTP_{response.status_code}")
        details = {k: v for k, v in body.items() if k not in ("ok", "error", "message")}
        raise GatewayError(str(body.get("message") or code), code, response.status_code, details)
    return body


async def _call(method: str, path: str, *, json: dict | None = None, params: dict | None = None, retry: bool,
                timeout: float | None = None) -> dict[str, Any]:
    attempts = 2 if retry else 1
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            async with _client(timeout) as cli:
                response = await cli.request(method, path, json=json, params=params)
            return _raise_for_body(response)
        except httpx.HTTPError as exc:
            last_exc = exc
            logger.warning("stock-coin-trade 게이트웨이 연결 실패 (%s %s, 시도 %d): %s", method, path, attempt + 1, exc)
    raise GatewayError(f"게이트웨이에 연결할 수 없습니다: {last_exc}", "GATEWAY_UNREACHABLE", 503)


def build_intent(symbol: str, side: str, quantity: int, price: float, *, client_order_id: str,
                 order_type: str | None = None, env: str | None = None) -> dict[str, Any]:
    ot = (order_type or default_order_type()).upper()
    side_u = normalize_side(side)
    if int(quantity) < 1:
        raise GatewayError("quantity는 1 이상이어야 합니다.", "INVALID_QUANTITY", 400)
    return {
        "environment": env or environment(),
        "symbol": normalize_symbol(symbol),
        "side": side_u,
        "orderType": ot,
        "quantity": int(quantity),
        "price": align_price_to_tick(price, side_u) if ot == "LIMIT" else 0,
        "clientOrderId": client_order_id,
    }


async def place_order(symbol: str, side: str, quantity: int, price: float, *, client_order_id: str,
                      order_type: str | None = None, env: str | None = None) -> dict[str, Any]:
    """승인 토큰 → 주문. 반환: {"order": {...계약서 order...}, "duplicate": bool, "intent": {...}}"""
    if market_state(datetime.now(KST).date()) == MARKET_UNKNOWN:
        # E2: 모든 게이트웨이 주문(신규·재전송)의 마지막 관문 — 자료 미검증 연도는 장 운영시간 강제 설정과 무관하게 막는다.
        # 주말·휴장일·장 시간 판정은 호출자의 기존 검사(enforce_market_hours + is_krx_market_open)가 한다.
        raise GatewayError("KRX 휴장일 자료가 검증되지 않은 연도라 주문을 보내지 않았다(KRX_CALENDAR_UNKNOWN).", "KRX_CALENDAR_UNKNOWN", 409)
    intent = build_intent(symbol, side, quantity, price, client_order_id=client_order_id, order_type=order_type, env=env)
    order_timeout = float(getattr(settings, "STOCK_COIN_TRADE_ORDER_TIMEOUT", 0) or 0) or None
    approval = await _call("POST", "/openapi/v1/kis/order-approval", json=intent, retry=True, timeout=order_timeout)
    token = approval.get("approvalToken")
    if not token:
        raise GatewayError("승인 토큰을 받지 못했습니다.", "APPROVAL_MISSING", 502)
    body = await _call("POST", "/openapi/v1/kis/orders", json={**intent, "approvalToken": token}, retry=False, timeout=order_timeout)
    return {"order": body.get("order") or {}, "duplicate": bool(body.get("duplicate")), "intent": intent}


async def get_order_status(order_no: str, env: str | None = None) -> dict[str, Any]:
    body = await _call("GET", f"/openapi/v1/kis/orders/{order_no}", params={"environment": env or environment()}, retry=True)
    return body.get("order") or {}


async def list_today_orders(env: str | None = None, open_only: bool = False) -> list[dict[str, Any]]:
    body = await _call("GET", "/openapi/v1/kis/orders", params={"environment": env or environment(), "status": "OPEN" if open_only else "ALL"}, retry=True)
    return list(body.get("orders") or [])


async def cancel_order(order_no: str, env: str | None = None) -> dict[str, Any]:
    body = await _call("DELETE", f"/openapi/v1/kis/orders/{order_no}", params={"environment": env or environment()}, retry=False)
    return body.get("order") or {}


async def get_balance(env: str | None = None) -> dict[str, Any]:
    body = await _call("GET", "/openapi/v1/kis/balance", params={"environment": env or environment()}, retry=True)
    return body.get("balance") or {}
