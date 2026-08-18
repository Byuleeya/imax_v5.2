#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CGV Yongsan IMAX Authorized Auto-Hold v4

Scope:
- Sequentially monitor one date at a time starting at START_DATE.
- Detect TARGET_MOVIE + IMAX at CGV Yongsan.
- When open, choose a screening and open the official booking page.
- In DRY_RUN mode: stop before clicking seats, send screenshot/diagnostics.
- In armed mode: choose the best contiguous seat group, click it, and
  advance only through a clearly-labelled seat-confirm/next step.
- NEVER clicks a final payment button.
- Leaves the browser open for the user through the remote desktop.

This package intentionally does NOT bypass CAPTCHA, access controls,
or anti-bot challenges. If a login/security challenge appears, the user
takes over via the remote desktop.

Designed for an account/IP that has explicit authorization from CGV.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import os
import random
import re
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright, Page, BrowserContext, TimeoutError as PlaywrightTimeoutError

KST = ZoneInfo("Asia/Seoul")

# ============================================================================
# Configuration
# ============================================================================

START_DATE = os.getenv("START_DATE", "20260826").strip()
TARGET_MOVIE = os.getenv("TARGET_MOVIE", "오디세이").strip()
THEATER_ID = os.getenv("THEATER_ID", "0013").strip()
THEATER_NAME = os.getenv("THEATER_NAME", "용산아이파크몰").strip()
TARGET_FORMAT = os.getenv("TARGET_FORMAT", "IMAX").strip()

CGV_CO_CD = os.getenv("CGV_CO_CD", "A420").strip()
CGV_RTCTL_SCOP_CD = os.getenv("CGV_RTCTL_SCOP_CD", "08").strip()

SOURCE_INTERVAL = max(float(os.getenv("SOURCE_INTERVAL_SECONDS", "3.0")), 2.0)
STAGGER_SECONDS = max(
    0.2,
    min(float(os.getenv("STAGGER_SECONDS", str(SOURCE_INTERVAL / 2))), SOURCE_INTERVAL - 0.2),
)
REQUEST_TIMEOUT = max(float(os.getenv("REQUEST_TIMEOUT_SECONDS", "3.5")), 1.5)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

CGV_OFFICIAL_URL = os.getenv(
    "CGV_OFFICIAL_URL",
    "https://cgv.co.kr/cnm/atkt/searchMovScnInfo",
).strip()
RELAY_URL = os.getenv(
    "RELAY_URL",
    "https://mcp.aka.page/api/cgv/timetable",
).strip()
LOGIN_URL = os.getenv("CGV_LOGIN_URL", "https://cgv.co.kr/mem/login?nmbrAtktFlag=N").strip()

# Optional ordinary credential login. Put real values ONLY in Railway Variables.
CGV_ID = os.getenv("CGV_ID", "").strip()
CGV_PASSWORD = os.getenv("CGV_PASSWORD", "").strip()

# Critical v5 policy: monitoring does not begin until the persistent browser
# is already authenticated.
REQUIRE_LOGIN_BEFORE_MONITOR = (
    os.getenv("REQUIRE_LOGIN_BEFORE_MONITOR", "true").lower()
    not in ("0", "false", "no")
)

# Periodic checks happen before a ticket-open event, not after it.
LOGIN_HEALTHCHECK_SECONDS = max(float(os.getenv("LOGIN_HEALTHCHECK_SECONDS", "120")), 60.0)
SESSION_KEEPALIVE_SECONDS = max(float(os.getenv("SESSION_KEEPALIVE_SECONDS", "90")), 60.0)
LOGIN_RETRY_SECONDS = max(float(os.getenv("LOGIN_RETRY_SECONDS", "10")), 5.0)

# Remote browser
REMOTE_DESKTOP_URL = os.getenv("REMOTE_DESKTOP_URL", "").strip()
PROFILE_DIR = os.getenv("PROFILE_DIR", "/data/cgv-profile").strip()
SCREENSHOT_DIR = os.getenv("SCREENSHOT_DIR", "/data/screenshots").strip()

# Auto-hold arming.
# First deployment should use DRY_RUN=true. It will navigate to the seat flow
# and capture diagnostics but will NOT click a seat.
DRY_RUN = os.getenv("DRY_RUN", "true").lower() not in ("0", "false", "no")
AUTO_HOLD = os.getenv("AUTO_HOLD", "false").lower() in ("1", "true", "yes")

# Seat policy
PARTY_SIZE = max(int(os.getenv("PARTY_SIZE", "2")), 1)
TICKET_TYPE = os.getenv("TICKET_TYPE", "일반").strip()
PREFERRED_ROWS = [
    x.strip().upper()
    for x in os.getenv(
        "PREFERRED_ROWS",
        "J,I,K,H,L,G,M,F,N,E,O,D,P,C,Q,B,R,A"
    ).split(",")
    if x.strip()
]
ALLOW_ANY_ROW_FALLBACK = os.getenv("ALLOW_ANY_ROW_FALLBACK", "true").lower() not in ("0", "false", "no")

# Yongsan IMAX 2026 seat-quality model.
#
# Recent 2026 guides:
# - H/I center 14~31 = top tier
# - G/J/K center = strong recommendation
# - another current guide recommends G~J, seats 16~29
# We therefore use a *pair-quality tier map* instead of "center block always wins".
#
# Physical blocks:
#   LEFT   : <= 13
#   CENTER : 14~31
#   RIGHT  : >= 32
#
# "Core center" is 16~29, reflecting the narrower current recommendation.
CENTRAL_BLOCK_MIN = int(os.getenv("CENTRAL_BLOCK_MIN", "14"))
CENTRAL_BLOCK_MAX = int(os.getenv("CENTRAL_BLOCK_MAX", "31"))
CORE_CENTER_MIN = int(os.getenv("CORE_CENTER_MIN", "16"))
CORE_CENTER_MAX = int(os.getenv("CORE_CENTER_MAX", "29"))

# Visual horizontal center reference used only inside the center block.
# For a 2-seat pair, 22-23 and 23-24 are both effectively central.
THEATER_CENTER_SEAT = float(os.getenv("THEATER_CENTER_SEAT", "23"))

# 1.43:1-oriented vertical preference inside equivalent quality bands.
# H/I are the current top-guide rows; J/G follow; K is slightly behind those.
ROW_TIE_ORDER = [
    x.strip().upper()
    for x in os.getenv(
        "ROW_TIE_ORDER",
        "I,H,J,G,K,F,L,M,N,O,P,E,D,C,B,A"
    ).split(",")
    if x.strip()
]

# Showtime policy: MAX_SEATS_THEN_EARLIEST | EARLIEST | LATEST
SHOWTIME_POLICY = os.getenv("SHOWTIME_POLICY", "MAX_SEATS_THEN_EARLIEST").strip().upper()

# Monitoring / retry
MAX_BOOTSTRAP_DAYS = max(int(os.getenv("MAX_BOOTSTRAP_DAYS", "60")), 7)
MAX_BOOKING_ATTEMPTS_PER_DATE = max(int(os.getenv("MAX_BOOKING_ATTEMPTS_PER_DATE", "4")), 1)
BOOKING_RETRY_SECONDS = max(float(os.getenv("BOOKING_RETRY_SECONDS", "5")), 2.0)

# ============================================================================
# Sessions
# ============================================================================

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/151.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Connection": "keep-alive",
    })
    return s

official_session = make_session()
relay_session = make_session()
telegram_session = requests.Session()

running = True

# ============================================================================
# Models / utilities
# ============================================================================

@dataclass
class Screening:
    movie: str
    start: str
    end: str
    hall: str
    grade: str
    seats_left: Optional[int]
    seats_total: Optional[int]
    mov_no: Optional[str]
    scn_sseq: Optional[str]
    scns_no: Optional[str]
    scn_ymd: str
    source: str

    @property
    def booking_ready(self) -> bool:
        return bool(self.mov_no and self.scn_sseq and self.scns_no and self.scn_ymd)

@dataclass
class FetchResult:
    ok: bool
    rows: List[Screening]
    duration: float
    status: Optional[int] = None
    error: Optional[str] = None
    retry_after: Optional[float] = None

@dataclass
class SourceState:
    name: str
    fetcher: Any
    next_due: float
    errors: int = 0
    degraded_notified: bool = False

@dataclass
class Seat:
    row: str
    num: int
    ai_id: str
    label: str

def now_kst() -> datetime:
    return datetime.now(KST)

def log(msg: str) -> None:
    print(f"[{now_kst().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} KST] {msg}", flush=True)

def parse_date(s: str) -> datetime:
    return datetime.strptime(s, "%Y%m%d")

def next_date(s: str) -> str:
    return (parse_date(s) + timedelta(days=1)).strftime("%Y%m%d")

def pretty_date(s: str) -> str:
    d = parse_date(s)
    wd = "월화수목금토일"[d.weekday()]
    return f"{d.strftime('%Y-%m-%d')} ({wd})"

def normalize(v: Any) -> str:
    return re.sub(r"\s+", "", str(v or "")).upper()

def parse_hhmm(v: Any) -> str:
    s = str(v or "").strip()
    m = re.fullmatch(r"(\d{2})(\d{2})", s)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    m = re.search(r"(\d{1,2}):([0-5]\d)", s)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return s or "?"

def to_int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except Exception:
        return None

def parse_retry_after(v: Optional[str], default: float = 15.0) -> float:
    if not v:
        return default
    try:
        return max(0.0, float(v))
    except Exception:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return default

# ============================================================================
# Telegram
# ============================================================================

def tg_url(method: str) -> str:
    return f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"

def validate_telegram() -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Telegram token/chat id missing")
    r = telegram_session.get(tg_url("getMe"), timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    if not r.json().get("ok"):
        raise RuntimeError("Telegram getMe failed")

def send_message(text: str, silent: bool = False) -> bool:
    try:
        r = telegram_session.post(
            tg_url("sendMessage"),
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "disable_notification": silent,
                "disable_web_page_preview": False,
            },
            timeout=REQUEST_TIMEOUT,
        )
        return r.ok
    except Exception as e:
        log(f"Telegram message error: {type(e).__name__}: {e}")
        return False

def send_photo(path: str, caption: str = "") -> bool:
    try:
        with open(path, "rb") as f:
            r = telegram_session.post(
                tg_url("sendPhoto"),
                data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]},
                files={"photo": f},
                timeout=max(REQUEST_TIMEOUT, 10.0),
            )
        return r.ok
    except Exception as e:
        log(f"Telegram photo error: {type(e).__name__}: {e}")
        return False

# ============================================================================
# Source A: official CGV schedule
# ============================================================================

def official_fetch(play_date: str) -> FetchResult:
    started = time.monotonic()
    params = {
        "coCd": CGV_CO_CD,
        "siteNo": THEATER_ID,
        "scnYmd": play_date,
        "rtctlScopCd": CGV_RTCTL_SCOP_CD,
    }
    try:
        r = official_session.get(CGV_OFFICIAL_URL, params=params, timeout=REQUEST_TIMEOUT)
        dur = time.monotonic() - started
        if r.status_code == 429:
            return FetchResult(False, [], dur, 429, "HTTP 429", parse_retry_after(r.headers.get("Retry-After")))
        if r.status_code != 200:
            return FetchResult(False, [], dur, r.status_code, f"HTTP {r.status_code}")

        payload = r.json()
        if isinstance(payload, dict) and payload.get("statusCode") not in (0, "0", None):
            return FetchResult(False, [], dur, 200, f"CGV statusCode={payload.get('statusCode')}")

        data = payload.get("data", []) if isinstance(payload, dict) else []
        if not isinstance(data, list):
            return FetchResult(False, [], dur, 200, "CGV data is not list")

        target_movie = normalize(TARGET_MOVIE)
        rows: List[Screening] = []

        for row in data:
            if not isinstance(row, dict):
                continue
            movie = str(row.get("movNm") or "").strip()
            if target_movie not in normalize(movie):
                continue

            grade = str(row.get("tcscnsGradNm") or "").strip()
            hall = str(row.get("scnsNm") or "").strip()
            blob = normalize(f"{grade} {hall}")
            if "IMAX" not in blob and "아이맥스" not in blob:
                continue

            rows.append(Screening(
                movie=movie,
                start=parse_hhmm(row.get("scnsrtTm")),
                end=parse_hhmm(row.get("scnendTm")),
                hall=hall or grade or TARGET_FORMAT,
                grade=grade,
                seats_left=to_int(row.get("frSeatCnt")),
                seats_total=to_int(row.get("stcnt")),
                mov_no=str(row.get("movNo") or "").strip() or None,
                scn_sseq=str(row.get("scnSseq") or "").strip() or None,
                scns_no=str(row.get("scnsNo") or "").strip() or None,
                scn_ymd=play_date,
                source="CGV-direct",
            ))

        return FetchResult(True, rows, dur, 200)

    except requests.Timeout:
        return FetchResult(False, [], time.monotonic() - started, error="timeout")
    except Exception as e:
        return FetchResult(False, [], time.monotonic() - started, error=f"{type(e).__name__}: {e}")

# ============================================================================
# Source B: relay
# ============================================================================

MOVIE_KEYS = ("movNm", "movieName", "movieNm", "title", "movTitle")
TIME_KEYS = ("scnsrtTm", "startTime", "start_time", "playStartTime", "showTime", "time")
END_KEYS = ("scnendTm", "endTime", "end_time")
HALL_KEYS = ("scnsNm", "screenName", "screenNm", "roomName", "auditoriumName", "hallName", "screen", "hall")
GRADE_KEYS = ("tcscnsGradNm", "format", "formatName", "screenType", "screenTypeName", "specialType", "specialTypeName")
SEAT_KEYS = ("frSeatCnt", "remainingSeats", "availableSeats", "remainSeatCnt", "freeSeats")
TOTAL_KEYS = ("stcnt", "totalSeats", "seatCount", "totalSeatCnt")

def walk_dicts(obj: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_dicts(v)

def first(row: Dict[str, Any], keys: Iterable[str]) -> Any:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return None

def relay_fetch(play_date: str) -> FetchResult:
    started = time.monotonic()
    try:
        r = relay_session.get(
            RELAY_URL,
            params={"playDate": play_date, "theaterCode": THEATER_ID, "limit": "500"},
            timeout=REQUEST_TIMEOUT,
        )
        dur = time.monotonic() - started
        if r.status_code == 429:
            return FetchResult(False, [], dur, 429, "HTTP 429", parse_retry_after(r.headers.get("Retry-After")))
        if r.status_code != 200:
            return FetchResult(False, [], dur, r.status_code, f"HTTP {r.status_code}")

        payload = r.json()
        rows = []
        seen = set()

        for d in walk_dicts(payload):
            if not any(k in d for k in TIME_KEYS):
                continue
            movie = str(first(d, MOVIE_KEYS) or "").strip()
            if normalize(TARGET_MOVIE) not in normalize(movie):
                continue
            hall = str(first(d, HALL_KEYS) or "").strip()
            grade = " ".join(str(d.get(k)) for k in GRADE_KEYS if d.get(k) not in (None, ""))
            if "IMAX" not in normalize(f"{hall} {grade}") and "아이맥스" not in normalize(f"{hall} {grade}"):
                continue

            key = (movie, parse_hhmm(first(d, TIME_KEYS)), hall)
            if key in seen:
                continue
            seen.add(key)

            rows.append(Screening(
                movie=movie,
                start=parse_hhmm(first(d, TIME_KEYS)),
                end=parse_hhmm(first(d, END_KEYS)),
                hall=hall or grade or TARGET_FORMAT,
                grade=grade,
                seats_left=to_int(first(d, SEAT_KEYS)),
                seats_total=to_int(first(d, TOTAL_KEYS)),
                mov_no=None,
                scn_sseq=None,
                scns_no=None,
                scn_ymd=play_date,
                source="relay",
            ))

        return FetchResult(True, rows, dur, 200)

    except requests.Timeout:
        return FetchResult(False, [], time.monotonic() - started, error="timeout")
    except Exception as e:
        return FetchResult(False, [], time.monotonic() - started, error=f"{type(e).__name__}: {e}")

# ============================================================================
# Source health / backoff
# ============================================================================

def backoff(result: FetchResult, errors: int) -> float:
    if result.status == 429:
        return min(300.0, max(result.retry_after or 15.0, 10.0) + random.uniform(0.2, 1.0))
    if result.status == 403:
        return min(300.0, 30.0 * (2 ** min(errors - 1, 3)))
    if result.status and 500 <= result.status <= 599:
        return min(60.0, 5.0 * (2 ** min(errors - 1, 3)))
    return min(60.0, 5.0 * (2 ** min(errors - 1, 3)))

def apply_result(state: SourceState, result: FetchResult, current_date: str) -> None:
    if result.ok:
        recovered = state.errors >= 3
        state.errors = 0
        state.next_due = time.monotonic() + SOURCE_INTERVAL
        if recovered and state.degraded_notified:
            send_message(f"✅ {state.name} 감시 경로 복구\n현재 {pretty_date(current_date)} 감시 중", silent=True)
            state.degraded_notified = False
        return

    state.errors += 1
    delay = backoff(result, state.errors)
    state.next_due = time.monotonic() + delay
    log(f"{state.name} error #{state.errors}: {result.error}; backoff={delay:.1f}s")

    if state.errors >= 3 and not state.degraded_notified:
        send_message(
            f"⚠️ {state.name} 감시 경로 불안정\n"
            f"현재 {pretty_date(current_date)}\n"
            f"오류: {result.error or result.status}\n"
            f"약 {delay:.0f}초 후 재시도\n"
            "다른 경로는 독립적으로 계속 감시합니다."
        )
        state.degraded_notified = True

# ============================================================================
# Browser automation
# ============================================================================

class BookingBrowser:
    def __init__(self):
        self.pw = None
        self.context: Optional[BrowserContext] = None

    def start(self):
        Path(PROFILE_DIR).mkdir(parents=True, exist_ok=True)
        Path(SCREENSHOT_DIR).mkdir(parents=True, exist_ok=True)

        # Headed Chromium requires the Xvfb display created by /app/start.sh.
        # A missing X socket almost always means Railway bypassed start.sh
        # with a custom Start Command such as "python app.py".
        display = os.getenv("DISPLAY", "").strip()
        if not display:
            raise RuntimeError(
                "DISPLAY is missing. Railway Start Command must run /app/start.sh."
            )

        if display.startswith(":"):
            display_num = display[1:].split(".")[0]
            x_socket = Path(f"/tmp/.X11-unix/X{display_num}")
            if not x_socket.exists():
                raise RuntimeError(
                    f"X server socket {x_socket} is missing. "
                    "Railway must start this service with /app/start.sh."
                )

        self.pw = sync_playwright().start()
        self.context = self.pw.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            headless=False,
            executable_path=os.getenv("CHROMIUM_PATH", "/usr/bin/chromium"),
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-features=Translate",
                "--window-size=1500,950",
            ],
            viewport={"width": 1480, "height": 900},
            locale="ko-KR",
            timezone_id="Asia/Seoul",
        )
        if not self.context.pages:
            self.context.new_page()
        log("Browser started")

    def stop(self):
        try:
            if self.context:
                self.context.close()
        except Exception:
            pass
        try:
            if self.pw:
                self.pw.stop()
        except Exception:
            pass

    def new_page(self) -> Page:
        assert self.context is not None
        p = self.context.new_page()
        p.set_default_timeout(7000)
        return p

    def screenshot(self, page: Page, name: str) -> str:
        ts = now_kst().strftime("%Y%m%d_%H%M%S")
        path = str(Path(SCREENSHOT_DIR) / f"{ts}_{name}.png")
        page.screenshot(path=path, full_page=True)
        return path

    def booking_url(self, s: Screening) -> str:
        return (
            "https://cgv.co.kr/cnm/movieBook/movie"
            f"?movNo={quote_plus(s.mov_no or '')}"
            f"&scnSseq={quote_plus(s.scn_sseq or '')}"
            f"&scnYmd={quote_plus(s.scn_ymd)}"
            f"&scnsNo={quote_plus(s.scns_no or '')}"
            f"&siteNm={quote_plus('CGV ' + THEATER_NAME)}"
            f"&siteNo={quote_plus(THEATER_ID)}"
        )

    def page_text(self, page: Page) -> str:
        try:
            return page.locator("body").inner_text(timeout=3000)
        except Exception:
            return ""

    def get_session_page(self) -> Page:
        assert self.context is not None
        # Keep one dedicated page alive for authentication/session checks.
        for p in self.context.pages:
            if getattr(p, "_cgv_session_page", False):
                return p
        p = self.context.pages[0] if self.context.pages else self.context.new_page()
        try:
            setattr(p, "_cgv_session_page", True)
        except Exception:
            pass
        p.set_default_timeout(7000)
        return p

    def is_logged_in(self, page: Optional[Page] = None) -> bool:
        """Conservative browser-side authentication check."""
        page = page or self.get_session_page()
        try:
            page.goto(
                "https://cgv.co.kr/cnm/mypage",
                wait_until="domcontentloaded",
                timeout=12000,
            )
            page.wait_for_timeout(600)
        except Exception:
            pass

        url = (page.url or "").lower()
        txt = self.page_text(page)

        if "/mem/login" in url:
            return False
        try:
            if page.locator('input[type="password"]').count() > 0:
                return False
        except Exception:
            pass
        if "비밀번호" in txt and "아이디" in txt and "로그인" in txt:
            return False

        # A surviving mypage route / explicit logout UI indicates a usable login session.
        return ("/cnm/mypage" in url) or ("로그아웃" in txt) or ("마이페이지" in txt)

    def try_auto_login(self, page: Optional[Page] = None) -> Tuple[bool, str]:
        """Normal credential login only; never bypass security challenges."""
        page = page or self.get_session_page()
        if not CGV_ID or not CGV_PASSWORD:
            return False, "CGV_ID/CGV_PASSWORD 미설정"

        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=12000)
            page.wait_for_timeout(500)

            id_box = None
            for sel in [
                'input[placeholder*="아이디"]',
                'input[name*="id" i]',
                'input[id*="id" i]',
                'input[type="text"]',
            ]:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 5)):
                    el = loc.nth(i)
                    if el.is_visible():
                        id_box = el
                        break
                if id_box:
                    break

            pw_box = None
            for sel in [
                'input[placeholder*="비밀번호"]',
                'input[type="password"]',
                'input[name*="pw" i]',
                'input[id*="pw" i]',
            ]:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 5)):
                    el = loc.nth(i)
                    if el.is_visible():
                        pw_box = el
                        break
                if pw_box:
                    break

            if not id_box or not pw_box:
                return False, "로그인 입력창 자동 식별 실패"

            id_box.fill(CGV_ID)
            pw_box.fill(CGV_PASSWORD)

            clicked = False
            loc = page.get_by_role("button", name=re.compile("^로그인$"))
            for i in range(min(loc.count(), 5)):
                el = loc.nth(i)
                if el.is_visible():
                    el.click()
                    clicked = True
                    break
            if not clicked:
                loc = page.get_by_text("로그인", exact=True)
                for i in range(min(loc.count(), 8)):
                    el = loc.nth(i)
                    if el.is_visible():
                        try:
                            el.click()
                            clicked = True
                            break
                        except Exception:
                            pass
            if not clicked:
                return False, "로그인 버튼 자동 식별 실패"

            page.wait_for_timeout(1200)
            if self.needs_login(page):
                return False, "추가 인증 또는 로그인 확인 필요"
            if self.is_logged_in(page):
                return True, "자동 로그인 성공"
            return False, "로그인 성공 여부 확인 실패"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def ensure_logged_in(self, wait_for_manual: bool = True) -> bool:
        """Do not return until an authenticated persistent CGV session exists."""
        page = self.get_session_page()
        if self.is_logged_in(page):
            log("CGV persistent login session active")
            return True

        ok, reason = self.try_auto_login(page)
        if ok:
            send_message("✅ CGV 로그인 완료 — 오픈 감시를 시작합니다.", silent=True)
            return True

        log(f"CGV pre-login failed/unavailable: {reason}")
        if not wait_for_manual:
            return False

        send_message(
            "🔐 CGV 로그인 대기 중\n"
            "아직 오픈 감시는 시작하지 않았습니다.\n"
            "원격 브라우저에서 로그인을 완료하면 자동으로 감시가 시작됩니다."
            + (f"\n🖥 {REMOTE_DESKTOP_URL}" if REMOTE_DESKTOP_URL else "")
        )

        while running:
            if self.is_logged_in(page):
                send_message("✅ CGV 로그인 확인 — 오픈 감시 시작")
                return True
            if CGV_ID and CGV_PASSWORD:
                ok, _ = self.try_auto_login(page)
                if ok:
                    send_message("✅ CGV 자동 로그인 복구 — 오픈 감시 시작")
                    return True
            time.sleep(LOGIN_RETRY_SECONDS)
        return False

    def session_keepalive(self) -> bool:
        """Keep the authenticated browser warm; no booking action is performed."""
        page = self.get_session_page()
        try:
            page.goto(
                "https://cgv.co.kr/cnm/movieBook/cinema"
                "?siteNm=%EC%9A%A9%EC%82%B0%EC%95%84%EC%9D%B4%ED%8C%8C%ED%81%AC%EB%AA%B0"
                "&siteNo=0013",
                wait_until="domcontentloaded",
                timeout=10000,
            )
            page.wait_for_timeout(250)
        except Exception:
            pass
        return self.is_logged_in(page)

    def needs_login(self, page: Page) -> bool:
        text = self.page_text(page)
        url = page.url.lower()
        if "/mem/login" in url:
            return True
        # Be conservative: explicit login form indicators.
        return (
            ("비밀번호" in text and "로그인" in text and "아이디" in text)
            or page.locator('input[type="password"]').count() > 0
        )

    def click_text_candidates(self, page: Page, names: List[str]) -> bool:
        for name in names:
            # Buttons first
            loc = page.get_by_role("button", name=re.compile(re.escape(name), re.I))
            try:
                for i in range(min(loc.count(), 6)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click()
                        return True
            except Exception:
                pass

            # Any clickable text
            loc2 = page.get_by_text(name, exact=False)
            try:
                for i in range(min(loc2.count(), 8)):
                    el = loc2.nth(i)
                    if el.is_visible():
                        el.click()
                        return True
            except Exception:
                pass
        return False

    def ensure_showtime_selected(self, page: Page, s: Screening):
        # Query parameters normally preselect the screening. This is a fallback.
        try:
            body = self.page_text(page)
            if s.start in body:
                candidates = page.get_by_text(s.start, exact=False)
                for i in range(min(candidates.count(), 8)):
                    el = candidates.nth(i)
                    if not el.is_visible():
                        continue
                    try:
                        el.click(timeout=2500)
                        page.wait_for_timeout(500)
                        return
                    except Exception:
                        pass
        except Exception:
            pass

    def advance_to_seat_screen(self, page: Page, s: Screening) -> bool:
        self.ensure_showtime_selected(page, s)

        # Try only labels that clearly mean moving into seat selection.
        if self.click_text_candidates(page, ["좌석선택", "좌석 선택", "인원/좌석선택", "인원/좌석 선택"]):
            page.wait_for_timeout(1200)
            return True

        # Some CGV flows enter the seat/person screen as soon as the showtime is selected.
        txt = self.page_text(page)
        if "좌석" in txt and ("인원" in txt or "일반" in txt):
            return True

        return False

    def set_party_size(self, page: Page) -> bool:
        """
        Heuristic: locate an exact-number button whose nearby ancestor contains
        the configured ticket type. Never clicks plus/minus blindly.
        """
        target_num = str(PARTY_SIZE)
        ticket = TICKET_TYPE

        js = r"""
        ({ticket, targetNum}) => {
          const vis = el => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
          };
          const buttons = [...document.querySelectorAll('button,[role="button"],a')].filter(vis);
          for (const b of buttons) {
            const txt = (b.innerText || b.textContent || '').trim();
            if (txt !== targetNum) continue;
            let p = b;
            for (let depth=0; depth<6 && p; depth++, p=p.parentElement) {
              const t = (p.innerText || p.textContent || '');
              if (t.includes(ticket)) {
                b.setAttribute('data-ai-party-target','1');
                return true;
              }
            }
          }
          return false;
        }
        """
        try:
            marked = page.evaluate(js, {"ticket": ticket, "targetNum": target_num})
            if marked:
                page.locator('[data-ai-party-target="1"]').first.click()
                page.wait_for_timeout(500)
                return True
        except Exception as e:
            log(f"Party selector heuristic failed: {e}")

        # If party size is one, don't fail immediately: some flows default to 1.
        return PARTY_SIZE == 1

    def extract_available_seats(self, page: Page) -> List[Seat]:
        """
        Generic DOM parser. It marks candidate DOM nodes with data-ai-seat-id.
        It supports labels such as J12, J 12, J열 12번.
        """
        js = r"""
        () => {
          const all = [...document.querySelectorAll(
            'button,[role="button"],a,[data-seat],[data-seat-no],[data-seat-name],[data-seat-id],[aria-label],[title]'
          )];

          const visible = el => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width >= 6 && r.height >= 6 && s.display !== 'none' &&
                   s.visibility !== 'hidden' && Number(s.opacity || 1) > 0.05;
          };

          const disabledLike = el => {
            const c = String(el.className || '').toLowerCase();
            const aria = String(el.getAttribute('aria-disabled') || '').toLowerCase();
            if (el.disabled || aria === 'true') return true;
            return /(disabled|sold|reserved|unavailable|occupied|dim|off)/.test(c);
          };

          const labelOf = el => {
            const vals = [
              el.getAttribute('data-seat-name'),
              el.getAttribute('data-seat'),
              el.getAttribute('data-seat-no'),
              el.getAttribute('data-seat-id'),
              el.getAttribute('aria-label'),
              el.getAttribute('title'),
              el.innerText,
              el.textContent
            ].filter(Boolean).map(x => String(x).trim());
            return vals.join(' | ').slice(0,180);
          };

          const parse = label => {
            let m = label.match(/(?:^|[^A-Z])([A-Z])\s*(?:열)?\s*[-_ ]?\s*(\d{1,2})\s*(?:번)?(?:[^0-9]|$)/i);
            if (!m) m = label.match(/([A-Z])\s*(\d{1,2})/i);
            if (!m) return null;
            return {row:m[1].toUpperCase(), num:parseInt(m[2],10)};
          };

          const candidates = [];
          let seq = 0;
          for (const el of all) {
            if (!visible(el) || disabledLike(el)) continue;
            const label = labelOf(el);
            if (!label) continue;
            const p = parse(label);
            if (!p) continue;

            // Prefer genuinely clickable/small seat-like nodes over huge containers.
            const r = el.getBoundingClientRect();
            if (r.width > 180 || r.height > 180) continue;

            const id = 's' + (++seq);
            el.setAttribute('data-ai-seat-id', id);
            candidates.push({
              row:p.row,
              num:p.num,
              ai_id:id,
              label:label,
              area:r.width*r.height
            });
          }

          // Deduplicate same row/number, preferring the smallest candidate node.
          const best = new Map();
          for (const c of candidates) {
            const k = c.row + '-' + c.num;
            if (!best.has(k) || c.area < best.get(k).area) best.set(k,c);
          }
          return [...best.values()];
        }
        """
        try:
            raw = page.evaluate(js)
            return [
                Seat(str(x["row"]).upper(), int(x["num"]), str(x["ai_id"]), str(x.get("label","")))
                for x in raw
            ]
        except Exception as e:
            log(f"Seat extraction failed: {type(e).__name__}: {e}")
            return []

    def seat_block(self, seat_num: int) -> str:
        """
        Physical horizontal block.

        LEFT   : <= 13
        CENTER : 14~31
        RIGHT  : >= 32

        Cross-aisle pairs such as 13-14 and 31-32 are invalid even though
        their seat numbers are consecutive.
        """
        if CENTRAL_BLOCK_MIN <= seat_num <= CENTRAL_BLOCK_MAX:
            return "CENTER"
        if seat_num < CENTRAL_BLOCK_MIN:
            return "LEFT"
        return "RIGHT"

    def pair_quality_tier(self, row: str, nums: List[int], block: str) -> int:
        """
        Lower is better.

        The map is tuned for two-person Yongsan IMAX viewing and combines:
        - July 2026 guide: H/I center 14~31 = S; G/J/K center = A
        - current Yongsan guide: G~J, 16~29 recommended
        - side guidance: if side is unavoidable, I row or farther back is safer
        - A/B/C overall and D~F side are heavily deprioritized

        The narrower 16~29 "core" gets a bonus because it is horizontally
        safer than the outer edges of the 14~31 center block.
        """
        row = row.upper()
        in_core = all(CORE_CENTER_MIN <= n <= CORE_CENTER_MAX for n in nums)
        in_center = block == "CENTER"

        if in_center:
            # Best: documented top rows + narrower recommended horizontal core.
            if row in ("H", "I") and in_core:
                return 0  # S+
            # Strong central choices with excellent horizontal centering.
            if row in ("G", "J") and in_core:
                return 1  # A+
            # H/I still top-guide seats even at the outer part of central block.
            if row in ("H", "I"):
                return 2  # S-edge
            # K is A-grade in recent guide, but slightly behind G/J for 1.43:1.
            if row == "K" and in_core:
                return 3  # A
            if row in ("G", "J", "K"):
                return 4  # A-edge
            # Mid-depth central fallbacks.
            if row in ("F", "L") and in_core:
                return 5
            if row in ("F", "L", "M"):
                return 6
            if row in ("N", "O", "P"):
                return 7
            # Center but closer than the commonly recommended range.
            if row in ("D", "E"):
                return 9
            # Current guides explicitly advise avoiding A-C overall.
            if row in ("A", "B", "C"):
                return 11
            return 8

        # SIDE BLOCKS
        #
        # Current guide says side seats should generally be I row or farther
        # back. These can beat very poor A-C center seats, but never beat the
        # documented central S/A bands.
        if row in ("I", "J", "K", "L"):
            return 8
        if row in ("M", "N", "O", "P"):
            return 9
        # G/H side is explicitly poor in recent guide.
        if row in ("G", "H"):
            return 12
        # D-F side is explicitly in the avoid category.
        if row in ("D", "E", "F"):
            return 13
        if row in ("A", "B", "C"):
            return 14
        return 10

    def pair_horizontal_score(self, nums: List[int], block: str) -> float:
        """
        Smaller is better.

        CENTER:
          distance of the pair midpoint from seat 23.

        LEFT/RIGHT:
          distance from the center aisle, not absolute seat number.
          This treats 12-13 and 32-33 symmetrically as the best side-block
          fallbacks near the center aisle.
        """
        if block == "CENTER":
            midpoint = (nums[0] + nums[-1]) / 2.0
            return abs(midpoint - THEATER_CENTER_SEAT)

        if block == "LEFT":
            # pair end 13 is closest possible to the center aisle
            return float((CENTRAL_BLOCK_MIN - 1) - nums[-1])

        # RIGHT: pair start 32 is closest possible to the center aisle
        return float(nums[0] - (CENTRAL_BLOCK_MAX + 1))

    def choose_seat_group(self, seats: List[Seat]) -> List[Seat]:
        """
        Rank every valid contiguous PARTY_SIZE group using a 2026 Yongsan
        IMAX quality map.

        Hard validity:
          - numerically contiguous
          - same row
          - same physical block
          - therefore never cross an aisle

        Ranking:
          1) pair quality tier (recent guide-derived)
          2) horizontal centrality within that tier
          3) vertical row tie order
          4) deterministic starting seat number

        This is intentionally NOT "center block always wins":
        e.g. an A/B/C-row center pair can rank below a tolerable I/J/K side
        pair, reflecting current viewing guidance.
        """
        if not seats:
            return []

        by_row: Dict[str, Dict[int, Seat]] = {}
        for s in seats:
            by_row.setdefault(s.row.upper(), {})[s.num] = s

        row_rank = {r: i for i, r in enumerate(ROW_TIE_ORDER)}
        candidates = []

        for row, mapping in by_row.items():
            nums_available = sorted(mapping.keys())
            if len(nums_available) < PARTY_SIZE:
                continue

            for start_num in nums_available:
                needed = list(range(start_num, start_num + PARTY_SIZE))

                # Must be truly contiguous and available.
                if not all(n in mapping for n in needed):
                    continue

                # Must not cross a physical aisle.
                blocks = {self.seat_block(n) for n in needed}
                if len(blocks) != 1:
                    continue
                block = next(iter(blocks))

                group = [mapping[n] for n in needed]
                tier = self.pair_quality_tier(row, needed, block)
                horizontal = self.pair_horizontal_score(needed, block)
                rr = row_rank.get(row, 999)

                score = (
                    tier,
                    horizontal,
                    rr,
                    needed[0],
                )
                candidates.append((score, group, block))

        if not candidates:
            return []

        candidates.sort(key=lambda x: x[0])
        best_score, best_group, best_block = candidates[0]

        log(
            "Best seat pair: "
            + ",".join(f"{s.row}{s.num}" for s in best_group)
            + f" block={best_block} tier={best_score[0]}"
            + f" horizontal={best_score[1]:.2f}"
        )

        return best_group

    def click_seat(self, page: Page, seat: Seat) -> bool:
        # Re-extract to survive a React rerender after every click.
        current = self.extract_available_seats(page)
        match = next((s for s in current if s.row == seat.row and s.num == seat.num), None)
        if not match:
            return False
        try:
            page.locator(f'[data-ai-seat-id="{match.ai_id}"]').click(timeout=3500)
            page.wait_for_timeout(180)
            return True
        except Exception as e:
            log(f"Click seat {seat.row}{seat.num} failed: {e}")
            return False

    def advance_after_seats(self, page: Page) -> bool:
        """
        Only clicks unambiguous seat-confirm/next buttons.
        It never clicks a button containing '결제'.
        """
        safe_names = ["선택완료", "선택 완료", "좌석선택완료", "좌석 선택 완료", "다음"]
        for name in safe_names:
            try:
                loc = page.get_by_role("button", name=re.compile(re.escape(name), re.I))
                for i in range(min(loc.count(), 5)):
                    el = loc.nth(i)
                    if el.is_visible():
                        txt = (el.inner_text() or "")
                        if "결제" in txt:
                            continue
                        el.click()
                        page.wait_for_timeout(1200)
                        return True
            except Exception:
                pass
        return False

    def payment_or_hold_marker(self, page: Page) -> str:
        txt = self.page_text(page)
        payment_markers = ["결제수단", "최종결제", "결제 정보", "결제정보"]
        if any(x in txt for x in payment_markers):
            return "PAYMENT_PAGE"
        if "선택완료" in txt or "좌석" in txt:
            return "SEAT_SELECTED"
        return "UNKNOWN"

    def auto_hold(self, screening: Screening) -> Tuple[bool, str, Optional[str]]:
        if not screening.booking_ready:
            return False, "CGV 직접 소스의 예매 식별자가 아직 없습니다.", None

        page = self.new_page()
        url = self.booking_url(screening)
        log(f"Open booking page: {pretty_date(screening.scn_ymd)} {screening.start}")

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)

            if self.needs_login(page):
                path = self.screenshot(page, "login_required")
                msg = (
                    "CGV 로그인이 필요합니다. 원격 브라우저에서 직접 로그인한 뒤 "
                    "세션을 유지해주세요."
                )
                return False, msg, path

            if not self.advance_to_seat_screen(page, screening):
                path = self.screenshot(page, "cannot_enter_seat")
                return False, "좌석 선택 화면 진입 버튼을 자동 식별하지 못했습니다.", path

            # People count
            party_ok = self.set_party_size(page)
            page.wait_for_timeout(500)

            seats = self.extract_available_seats(page)
            if not seats:
                path = self.screenshot(page, "seat_dom_not_detected")
                return False, "좌석 DOM을 자동 식별하지 못했습니다. 화면 진단이 필요합니다.", path

            group = self.choose_seat_group(seats)
            if not group:
                path = self.screenshot(page, "no_group")
                return False, f"{PARTY_SIZE}석 연속 좌석을 찾지 못했습니다.", path

            chosen = ", ".join(f"{s.row}{s.num}" for s in group)

            if DRY_RUN or not AUTO_HOLD:
                path = self.screenshot(page, "dry_run_seat_candidates")
                return True, (
                    f"DRY RUN 성공: 좌석 화면 진입 및 후보 계산 완료\n"
                    f"후보: {chosen}\n"
                    f"감지 가능한 좌석: {len(seats)}개\n"
                    f"인원선택 추정: {'성공/기본1석' if party_ok else '미확인'}\n"
                    "실제 좌석은 클릭하지 않았습니다."
                ), path

            # Real seat clicks
            clicked = []
            for s in group:
                if not self.click_seat(page, s):
                    path = self.screenshot(page, "seat_click_failed")
                    return False, (
                        f"좌석 클릭 도중 실패했습니다. 성공한 좌석: "
                        f"{', '.join(clicked) if clicked else '없음'}"
                    ), path
                clicked.append(f"{s.row}{s.num}")

            # Commit only via a safe seat-confirm/next action.
            self.advance_after_seats(page)
            marker = self.payment_or_hold_marker(page)
            path = self.screenshot(page, "hold_success")

            return True, (
                f"좌석 선택/홀딩 단계 진입 완료\n"
                f"좌석: {', '.join(clicked)}\n"
                f"현재 단계: {marker}\n"
                "최종 결제 버튼은 자동 클릭하지 않았습니다."
            ), path

        except PlaywrightTimeoutError as e:
            path = None
            try:
                path = self.screenshot(page, "timeout")
            except Exception:
                pass
            return False, f"브라우저 timeout: {e}", path
        except Exception as e:
            path = None
            try:
                path = self.screenshot(page, "exception")
            except Exception:
                pass
            return False, f"{type(e).__name__}: {e}", path

# ============================================================================
# Selection policy
# ============================================================================

def screening_sort_key(s: Screening):
    if SHOWTIME_POLICY == "LATEST":
        hhmm = s.start.replace(":", "")
        try:
            t = -int(hhmm)
        except Exception:
            t = 0
        return (t,)
    if SHOWTIME_POLICY == "EARLIEST":
        return (s.start,)
    # default: more remaining seats, then earlier show
    seats = s.seats_left if s.seats_left is not None else -1
    return (-seats, s.start)

def official_booking_rows(play_date: str) -> List[Screening]:
    r = official_fetch(play_date)
    if not r.ok:
        return []
    return [x for x in r.rows if x.booking_ready]

def choose_booking_candidates(play_date: str, detected_rows: List[Screening]) -> List[Screening]:
    direct = [x for x in detected_rows if x.booking_ready]
    if not direct:
        direct = official_booking_rows(play_date)
    direct.sort(key=screening_sort_key)
    return direct

# ============================================================================
# Bootstrap
# ============================================================================

def date_is_open(play_date: str) -> Tuple[bool, bool]:
    a = official_fetch(play_date)
    if a.ok and a.rows:
        return True, True
    time.sleep(0.2)
    b = relay_fetch(play_date)
    if b.ok and b.rows:
        return True, True
    return False, (a.ok or b.ok)

def first_unopened_date() -> str:
    """
    Find the first unopened date, but NEVER terminate the service merely
    because both timetable paths are temporarily unavailable.

    This matters on Railway because a transient network/API failure at boot
    should not create a crash/restart loop.
    """
    current = START_DATE
    checked_open_dates = 0
    consecutive_dual_failures = 0
    warned = False

    while running:
        opened, valid = date_is_open(current)

        if opened:
            log(f"Bootstrap skip {pretty_date(current)}")
            current = next_date(current)
            checked_open_dates += 1
            consecutive_dual_failures = 0
            warned = False

            if checked_open_dates >= MAX_BOOTSTRAP_DAYS:
                raise RuntimeError("No unopened date found in bootstrap range")
            continue

        if valid:
            return current

        # Both sources failed. Keep the same date and retry instead of exiting.
        consecutive_dual_failures += 1
        wait_s = min(60.0, 5.0 * (2 ** min(consecutive_dual_failures - 1, 3)))
        log(
            f"Bootstrap dual-source failure #{consecutive_dual_failures} "
            f"for {pretty_date(current)}; retry in {wait_s:.1f}s"
        )

        if consecutive_dual_failures >= 2 and not warned:
            send_message(
                f"⚠️ {pretty_date(current)} 초기 시간표 조회가 두 경로 모두 실패했습니다.\n"
                "프로그램은 종료하지 않고 자동 재시도합니다."
            )
            warned = True

        # Interruptible sleep
        end = time.monotonic() + wait_s
        while running and time.monotonic() < end:
            time.sleep(0.2)

    raise RuntimeError("Service stopping")

# ============================================================================
# Main
# ============================================================================

def handle_signal(signum, frame):
    global running
    running = False

def main() -> int:
    global running

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    parse_date(START_DATE)
    validate_telegram()

    browser = BookingBrowser()
    try:
        browser.start()
    except Exception as e:
        send_message(f"🚨 v5.2 브라우저 시작 실패\n{type(e).__name__}: {e}")
        raise

    # v5: login is a prerequisite for monitoring.
    if REQUIRE_LOGIN_BEFORE_MONITOR:
        if not browser.ensure_logged_in(wait_for_manual=True):
            browser.stop()
            return 2

    try:
        current_date = first_unopened_date()
    except Exception as e:
        send_message(f"🚨 v5 초기화 실패\n{type(e).__name__}: {e}")
        browser.stop()
        return 2

    remote = f"\n🖥 원격 브라우저: {REMOTE_DESKTOP_URL}" if REMOTE_DESKTOP_URL else ""
    send_message(
        "✅ CGV Pre-Login Auto-Hold v5 시작\n"
        f"🎬 {TARGET_MOVIE} / {TARGET_FORMAT}\n"
        f"🎯 현재 감시: {pretty_date(current_date)}\n"
        f"👤 인원: {PARTY_SIZE}명 ({TICKET_TYPE})\n"
        f"💺 선호열: {','.join(PREFERRED_ROWS)}\n"
        f"🧪 DRY_RUN: {DRY_RUN}\n"
        f"🔒 AUTO_HOLD: {AUTO_HOLD}"
        f"{remote}"
    )

    base = time.monotonic()
    sources = [
        SourceState("CGV-direct", official_fetch, base),
        SourceState("relay", relay_fetch, base + STAGGER_SECONDS),
    ]
    booking_attempts: Dict[str, int] = {}
    last_booking_try: Dict[str, float] = {}
    both_down_notified = False
    last_login_healthcheck = time.monotonic()
    last_session_keepalive = time.monotonic()

    while running:
        now = time.monotonic()

        # Restore authentication BEFORE an open event, rather than after it.
        if now - last_session_keepalive >= SESSION_KEEPALIVE_SECONDS:
            if not browser.session_keepalive():
                send_message("⚠️ CGV 로그인 세션이 풀렸습니다. 오픈 전에 복구합니다.")
                browser.ensure_logged_in(wait_for_manual=True)
            last_session_keepalive = time.monotonic()
            last_login_healthcheck = last_session_keepalive

        if now - last_login_healthcheck >= LOGIN_HEALTHCHECK_SECONDS:
            if not browser.is_logged_in():
                send_message("⚠️ CGV 로그인 상태 점검 실패 — 복구 후 감시를 계속합니다.")
                browser.ensure_logged_in(wait_for_manual=True)
            last_login_healthcheck = time.monotonic()
            now = last_login_healthcheck
        due = [s for s in sources if s.next_due <= now]
        if not due:
            time.sleep(min(0.12, max(0.02, min(s.next_due for s in sources) - now)))
            continue

        state = min(due, key=lambda s: s.next_due)
        result = state.fetcher(current_date)
        log(
            f"{state.name} {pretty_date(current_date)} "
            f"{'OK' if result.ok else 'ERR'} {result.duration:.3f}s "
            f"rows={len(result.rows)} http={result.status}"
        )
        apply_result(state, result, current_date)

        if result.ok and result.rows:
            # Avoid hammering the browser on repeated open detections after a failed UI attempt.
            prev = last_booking_try.get(current_date, 0)
            attempts = booking_attempts.get(current_date, 0)

            if attempts < MAX_BOOKING_ATTEMPTS_PER_DATE and time.monotonic() - prev >= BOOKING_RETRY_SECONDS:
                last_booking_try[current_date] = time.monotonic()
                booking_attempts[current_date] = attempts + 1

                candidates = choose_booking_candidates(current_date, result.rows)
                if not candidates:
                    send_message(
                        f"⚠️ {pretty_date(current_date)} 오픈은 감지했지만 "
                        "CGV 직접 예매 식별자를 아직 얻지 못했습니다. 계속 재시도합니다.",
                        silent=True,
                    )
                else:
                    succeeded = False
                    last_reason = ""

                    for candidate in candidates[:4]:
                        ok, reason, shot = browser.auto_hold(candidate)
                        last_reason = reason

                        if shot:
                            send_photo(
                                shot,
                                caption=(
                                    f"{pretty_date(current_date)} {candidate.start}\n"
                                    f"{reason[:800]}"
                                ),
                            )

                        if ok:
                            succeeded = True
                            mode = "DRY RUN" if (DRY_RUN or not AUTO_HOLD) else "AUTO HOLD"
                            send_message(
                                f"🎯 {mode} 처리 완료\n"
                                f"📅 {pretty_date(current_date)}\n"
                                f"🕒 {candidate.start} / {candidate.hall}\n"
                                f"{reason}"
                                + (f"\n🖥 {REMOTE_DESKTOP_URL}" if REMOTE_DESKTOP_URL else "")
                            )
                            break

                    if succeeded:
                        # In DRY_RUN we deliberately do NOT advance the monitoring date:
                        # it lets the user inspect/tune this exact date without losing it.
                        if DRY_RUN or not AUTO_HOLD:
                            # stop retrying browser UI for this date to avoid spam,
                            # but continue monitor health polling.
                            booking_attempts[current_date] = MAX_BOOKING_ATTEMPTS_PER_DATE
                        else:
                            opened = current_date
                            current_date = next_date(opened)
                            log(f"Auto-hold success {pretty_date(opened)} -> {pretty_date(current_date)}")
                            base = time.monotonic()
                            for s in sources:
                                s.errors = 0
                                s.degraded_notified = False
                            sources[0].next_due = base
                            sources[1].next_due = base + STAGGER_SECONDS
                            both_down_notified = False
                            continue
                    else:
                        send_message(
                            f"⚠️ {pretty_date(current_date)} 자동 좌석 처리 실패 "
                            f"({booking_attempts[current_date]}/{MAX_BOOKING_ATTEMPTS_PER_DATE})\n"
                            f"{last_reason}\n"
                            "오픈 감시는 계속 유지합니다."
                            + (f"\n🖥 {REMOTE_DESKTOP_URL}" if REMOTE_DESKTOP_URL else "")
                        )

        both_down = all(s.errors >= 3 for s in sources)
        if both_down and not both_down_notified:
            send_message(
                f"🚨 두 감시 경로 모두 불안정\n현재: {pretty_date(current_date)}\n"
                "각 경로는 독립적으로 자동 재시도합니다."
            )
            both_down_notified = True
        elif not both_down and both_down_notified:
            send_message("✅ 최소 한 감시 경로 복구", silent=True)
            both_down_notified = False

    browser.stop()
    return 0

if __name__ == "__main__":
    sys.exit(main())
