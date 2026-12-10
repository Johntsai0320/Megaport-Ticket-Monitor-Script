"""拓元 tixCraft 場次狀態頁 HTML 解析、目標票種匹配與封鎖偵測模組。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

BASE_TIXCRAFT_URL = "https://tixcraft.com"

SOLD_OUT_KEYWORDS = (
    "已售完",
    "售完",
    "選購一空",
    "尚無票券",
    "暫無票券",
    "暫停販售",
    "尚未開賣",
    "已結束",
    "no tickets available",
    "sold out",
    "not yet on sale",
)

AVAILABLE_BUTTON_KEYWORDS = (
    "立即訂購",
    "立即購票",
    "find tickets",
    "buy now",
    "buy tickets",
)

BLOCK_SIGNATURES = (
    ("imperva_incapsula", ("incapsula", "_incapsula_resource")),
    ("ticketmaster_eps", ("pardon our interruption", "eps-mgr", "identity.ticketmaster")),
    ("cloudflare_challenge", ("cf-browser-verification", "just a moment...", "attention required! | cloudflare")),
    ("access_denied", ("access denied", "request unsuccessful", "you don't have permission to access")),
    ("bot_captcha", ("are you a human", "verify you are human", "hcaptcha", "recaptcha/api")),
    ("tixcraft_busy", ("您的連線異常", "系統忙碌中", "請稍後再試")),
)


@dataclass(frozen=True)
class TicketSession:
    row_key: str
    date_text: str
    name_text: str
    venue_text: str
    status_text: str
    available: bool
    buy_url: Optional[str]
    matched_targets: List[str] = field(default_factory=list)

    @property
    def display_title(self) -> str:
        parts = [p for p in (self.date_text, self.name_text) if p]
        return " | ".join(parts) if parts else self.row_key


@dataclass(frozen=True)
class ParseResult:
    ok: bool
    blocked_reason: Optional[str]
    sessions: List[TicketSession]

    @property
    def matched_sessions(self) -> List[TicketSession]:
        return [s for s in self.sessions if s.matched_targets]


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _is_two_day_ticket(combined_text: str) -> bool:
    """判斷是否為「身心障礙雙日聯票（身心障礙票雙日票）」。"""
    text = combined_text.lower()
    has_two_day_keyword = any(
        kw in text for kw in ("雙日聯票", "雙日票", "雙日", "兩日聯票", "兩日票", "2日聯票", "2日票", "2-day", "two-day")
    )
    has_single_day_keyword = "單日" in text or "1日" in text
    if has_two_day_keyword and not has_single_day_keyword:
        return True

    # 若場次日期同時包含 3/20 與 3/21（例如 2027/03/20 (六) ~ 2027/03/21 (日)）且未標註單日
    has_0320 = bool(re.search(r"(?:2027/)?0?3/20|0?3月20", text))
    has_0321 = bool(re.search(r"(?:2027/)?0?3/21|0?3月21", text))
    if has_0320 and has_0321 and not has_single_day_keyword:
        return True

    return False


def _is_0321_single_day_ticket(combined_text: str) -> bool:
    """判斷是否為「2027/03/21 身心障礙單日票」。"""
    text = combined_text.lower()
    if _is_two_day_ticket(text):
        return False

    # 排除 3/20 單日票或跨日區間
    if re.search(r"(?:2027/)?0?3/20|0?3月20", text):
        return False
    if any(kw in text for kw in ("雙日", "聯票", "兩日", "2日")):
        return False

    has_0321 = bool(re.search(r"(?:2027/)?0?3/21|0?3月21", text))
    return has_0321


def match_target_labels(date_text: str, name_text: str, venue_text: str = "") -> List[str]:
    """回傳該場次命中的監控目標清單。"""
    combined = _normalize_text(f"{date_text} {name_text} {venue_text}")
    labels: List[str] = []

    if _is_two_day_ticket(combined):
        labels.append("身心障礙雙日聯票")
    elif _is_0321_single_day_ticket(combined):
        labels.append("2027/03/21 身心障礙單日票")

    return labels


def detect_block_reason(status_code: int, html: str, final_url: str = "") -> Optional[str]:
    """檢查 HTTP 狀態碼、重新導向網址與回應內容是否遭到 WAF / 封鎖 / 登入攔截。"""
    if status_code == 403:
        return "HTTP 403 Forbidden（疑似遭拓元 WAF 封鎖或 Cookie 已失效）"
    if status_code == 429:
        return "HTTP 429 Too Many Requests（請求頻率過高）"
    if status_code == 401:
        return "HTTP 401 Unauthorized（登入狀態失效）"
    if status_code >= 500:
        return f"HTTP {status_code} 伺服器錯誤"
    if status_code != 200:
        return f"非預期 HTTP 狀態碼 {status_code}"

    final_lower = (final_url or "").lower()
    if "/login" in final_lower or "auth.ticketmaster" in final_lower:
        return f"遭導向登入頁面（{final_url}）"

    body = (html or "").strip()
    if not body:
        return "伺服器回傳空白內容"

    body_lower = body.lower()
    for sig_name, patterns in BLOCK_SIGNATURES:
        if any(pattern in body_lower for pattern in patterns):
            # 若同時已經正常包含 #gameList 場次表，則不誤判為封鎖
            if "gamelist" not in body_lower and "data-href" not in body_lower:
                return f"偵測到封鎖或驗證頁特徵（{sig_name}）"

    return None


def _is_disabled_element(tag: Tag) -> bool:
    if tag.has_attr("disabled"):
        return True
    classes = tag.get("class") or []
    class_str = " ".join(classes).lower() if isinstance(classes, list) else str(classes).lower()
    if "disabled" in class_str:
        return True
    aria_disabled = str(tag.get("aria-disabled") or "").lower()
    return aria_disabled == "true"


def _extract_action_status(action_cell: Tag, row: Tag, base_url: str) -> tuple[bool, Optional[str], str]:
    """從場次列的操作欄解析是否可購票、購票連結與狀態文字。"""
    raw_status = _normalize_text(action_cell.get_text(" ", strip=True))
    raw_status_lower = raw_status.lower()

    # 1. 優先尋找帶有 data-href 的 button/input 或指向 /ticket/ 的 <a>
    candidates: List[Tag] = []
    candidates.extend(action_cell.select("button, input[type='button'], input[type='submit'], a"))
    if not candidates:
        candidates.extend(row.select("button[data-href], input[data-href], a[href*='/ticket/']"))

    for elem in candidates:
        if _is_disabled_element(elem):
            continue

        href = (elem.get("data-href") or elem.get("href") or "").strip()
        elem_text = _normalize_text(elem.get_text(" ", strip=True) or str(elem.get("value") or ""))
        elem_text_lower = elem_text.lower()

        if any(kw in elem_text_lower for kw in SOLD_OUT_KEYWORDS):
            continue

        if href and ("/ticket/" in href or "/activity/verify/" in href):
            full_url = urljoin(base_url, href)
            return True, full_url, elem_text or raw_status or "立即訂購"

        if any(kw in elem_text_lower for kw in AVAILABLE_BUTTON_KEYWORDS):
            full_url = urljoin(base_url, href) if href else None
            return True, full_url, elem_text or raw_status or "立即訂購"

    # 2. 若操作欄明確標示售完或未開賣
    if any(kw in raw_status_lower for kw in SOLD_OUT_KEYWORDS):
        return False, None, raw_status

    return False, None, raw_status or "無法購票"


def parse_game_page(
    html: str,
    base_url: str = BASE_TIXCRAFT_URL,
    status_code: int = 200,
    final_url: str = "",
) -> ParseResult:
    """解析拓元 /activity/game/<id> 頁面，回傳所有場次與命中目標。"""
    block_reason = detect_block_reason(status_code=status_code, html=html, final_url=final_url)
    if block_reason:
        return ParseResult(ok=False, blocked_reason=block_reason, sessions=[])

    soup = BeautifulSoup(html, "html.parser")
    rows: Sequence[Tag] = soup.select("#gameList table tbody tr")
    if not rows:
        rows = soup.select("#gameList tr")
    if not rows:
        rows = soup.select("table tbody tr")
    if not rows:
        rows = soup.select("tr.gridc")

    sessions: List[TicketSession] = []
    for idx, row in enumerate(rows, start=1):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue

        date_text = _normalize_text(cells[0].get_text(" ", strip=True))
        if len(cells) >= 4:
            name_text = _normalize_text(cells[1].get_text(" ", strip=True))
            venue_text = _normalize_text(cells[2].get_text(" ", strip=True))
            action_cell = cells[3]
        elif len(cells) == 3:
            name_text = _normalize_text(cells[1].get_text(" ", strip=True))
            venue_text = ""
            action_cell = cells[2]
        else:
            name_text = ""
            venue_text = ""
            action_cell = cells[1]

        available, buy_url, status_text = _extract_action_status(action_cell, row, base_url)
        data_key = str(row.get("data-key") or "").strip()
        row_key = data_key or f"{date_text}|{name_text}" or f"row-{idx}"
        matched = match_target_labels(date_text=date_text, name_text=name_text, venue_text=venue_text)

        sessions.append(
            TicketSession(
                row_key=row_key,
                date_text=date_text,
                name_text=name_text,
                venue_text=venue_text,
                status_text=status_text,
                available=available,
                buy_url=buy_url,
                matched_targets=matched,
            )
        )

    if not sessions:
        page_text = _normalize_text(soup.get_text(" ", strip=True))
        if any(kw in page_text for kw in ("目前無可售場次", "尚無場次", "暫無場次", "已結束")):
            return ParseResult(ok=True, blocked_reason=None, sessions=[])
        return ParseResult(
            ok=False,
            blocked_reason="頁面回應 200 但未解析到場次表格（可能為驗證頁、改版或 Cookie 失效）",
            sessions=[],
        )

    return ParseResult(ok=True, blocked_reason=None, sessions=sessions)
