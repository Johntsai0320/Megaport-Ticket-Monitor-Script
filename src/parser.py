"""拓元 tixCraft 場次狀態頁 HTML 解析、目標票種匹配與封鎖偵測模組。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence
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
    available_areas: List[str] = field(default_factory=list)
    area_url: Optional[str] = None
    source_label: str = ""
    source_game_url: Optional[str] = None
    source_detail_url: Optional[str] = None

    @property
    def display_title(self) -> str:
        parts = [p for p in (self.date_text, self.name_text) if p]
        base = " | ".join(parts) if parts else self.row_key
        return f"[{self.source_label}] {base}" if self.source_label else base


@dataclass(frozen=True)
class AreaInfo:
    area_id: str
    label: str
    buy_url: Optional[str]


@dataclass(frozen=True)
class AreaParseResult:
    ok: bool
    blocked_reason: Optional[str]
    available: bool
    available_areas: List[AreaInfo]
    sold_out_areas: List[str]
    status_text: str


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
    """判斷是否為「2027/03/21 單日票」（不含 3/20 與雙日聯票）。"""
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


def _is_general_0321_single_day_ticket(combined_text: str) -> bool:
    """判斷是否為一般票券的「2027/03/21 單日票」（排除套票、優先購與身障專區）。"""
    if not _is_0321_single_day_ticket(combined_text):
        return False
    text = combined_text.lower()
    excluded_keywords = ("身心障礙", "身障", "套票", "船鳴", "大樹", "cube", "優先購", "接駁")
    if any(kw in text for kw in excluded_keywords):
        return False
    return True


def _matches_pinned_game_id(row_key: str, buy_url: Optional[str], target_game_id: Optional[str]) -> bool:
    if not target_game_id:
        return False
    gid = target_game_id.strip()
    if not gid:
        return False
    if row_key == gid:
        return True
    if buy_url and re.search(rf"/{re.escape(gid)}(?:[/?#]|$)", buy_url):
        return True
    return False


def match_target_labels(
    date_text: str,
    name_text: str,
    venue_text: str = "",
    mode: str = "disability",
    row_key: str = "",
    buy_url: Optional[str] = None,
    target_game_id: Optional[str] = None,
) -> List[str]:
    """回傳該場次命中的監控目標清單。"""
    combined = _normalize_text(f"{date_text} {name_text} {venue_text}")
    labels: List[str] = []

    if mode == "general_0321":
        if _matches_pinned_game_id(row_key, buy_url, target_game_id) or _is_general_0321_single_day_ticket(combined):
            labels.append("一般票券 2027/03/21 單日票")
        return labels

    if mode == "disability_0321":
        if _is_0321_single_day_ticket(combined):
            labels.append("2027/03/21 身心障礙單日票")
        return labels

    if mode == "disability_two_day":
        if _is_two_day_ticket(combined):
            labels.append("身心障礙雙日聯票")
        return labels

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
            # 若同時已經正常包含場次表或選區表結構，則不誤判為封鎖
            has_normal_dom = any(
                marker in body_lower for marker in ("gamelist", "data-href", "area-list", "areaurllist")
            )
            if not has_normal_dom:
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
    mode: str = "disability",
    source_id: str = "",
    source_label: str = "",
    source_game_url: Optional[str] = None,
    source_detail_url: Optional[str] = None,
    target_game_id: Optional[str] = None,
    pinned_area_url: Optional[str] = None,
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

    parsed_rows: List[tuple[TicketSession, bool]] = []
    has_exact_game_id_match = False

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
        raw_key = data_key or f"{date_text}|{name_text}" or f"row-{idx}"
        row_key = f"{source_id}:{raw_key}" if source_id else raw_key

        exact_id_hit = _matches_pinned_game_id(raw_key, buy_url, target_game_id)
        if exact_id_hit:
            has_exact_game_id_match = True

        matched = match_target_labels(
            date_text=date_text,
            name_text=name_text,
            venue_text=venue_text,
            mode=mode,
            row_key=raw_key,
            buy_url=buy_url,
            target_game_id=target_game_id,
        )
        if available and not buy_url and pinned_area_url and matched:
            buy_url = pinned_area_url

        parsed_rows.append(
            (
                TicketSession(
                    row_key=row_key,
                    date_text=date_text,
                    name_text=name_text,
                    venue_text=venue_text,
                    status_text=status_text,
                    available=available,
                    buy_url=buy_url,
                    matched_targets=matched,
                    source_label=source_label,
                    source_game_url=source_game_url,
                    source_detail_url=source_detail_url,
                ),
                exact_id_hit,
            )
        )

    sessions: List[TicketSession] = []
    for session, exact_id_hit in parsed_rows:
        if has_exact_game_id_match and not exact_id_hit and session.matched_targets:
            sessions.append(
                TicketSession(
                    row_key=session.row_key,
                    date_text=session.date_text,
                    name_text=session.name_text,
                    venue_text=session.venue_text,
                    status_text=session.status_text,
                    available=session.available,
                    buy_url=session.buy_url,
                    matched_targets=[],
                    source_label=session.source_label,
                    source_game_url=session.source_game_url,
                    source_detail_url=session.source_detail_url,
                )
            )
        else:
            sessions.append(session)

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


def extract_area_url_map(html: str, base_url: str = BASE_TIXCRAFT_URL) -> tuple[bool, Dict[str, str]]:
    """從選區頁 <script> 中擷取 areaUrlList = {...} 對應表。

    回傳 (是否成功解析 areaUrlList 定義, {area_id: 完整購票連結})。
    若腳本語法非標準 JSON 而無法解析，回傳 (False, {}) 讓 DOM <a> 備援邏輯接手，避免漏報。
    """
    match = re.search(r"(?:var|let|const)?\s*areaUrlList\s*=\s*(\{.*?\})\s*(?:;|\r?\n|$)", html or "", re.DOTALL)
    if not match:
        return False, {}

    raw_obj = match.group(1).strip()
    parsed: object = None
    try:
        parsed = json.loads(raw_obj)
    except json.JSONDecodeError:
        # 備援：處理單引號或尾隨逗號的 JS 物件字面值
        pairs = re.findall(r"""['"]([^'"]+)['"]\s*:\s*['"]([^'"]+)['"]""", raw_obj)
        if pairs:
            parsed = {k: v.replace("\\/", "/") for k, v in pairs}
        elif re.fullmatch(r"\{\s*\}", raw_obj):
            parsed = {}
        else:
            return False, {}

    if not isinstance(parsed, dict):
        return False, {}

    resolved: Dict[str, str] = {}
    for key, value in parsed.items():
        if isinstance(key, str) and isinstance(value, str) and value.strip():
            resolved[key.strip()] = urljoin(base_url, value.strip())
    return True, resolved


def parse_area_page(
    html: str,
    base_url: str = BASE_TIXCRAFT_URL,
    status_code: int = 200,
    final_url: str = "",
) -> AreaParseResult:
    """解析拓元選區頁（/ticket/area/<activity>/<game_id>），確認是否真的有可購票區域。

    拓元在 /activity/game/ 頁面即使票區已售完，仍可能保留「立即訂購」按鈕；
    必須進入 /ticket/area/ 檢查 .zone / .area-list 內的 <li> 是否存在可點擊的 <a> 與 areaUrlList。
    """
    block_reason = detect_block_reason(status_code=status_code, html=html, final_url=final_url)
    if block_reason:
        return AreaParseResult(
            ok=False,
            blocked_reason=block_reason,
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="選區頁抓取異常",
        )

    final_lower = (final_url or "").lower()
    if "/activity/detail/" in final_lower or "/activity/game/" in final_lower:
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="已導回節目頁（目前無可售票區）",
        )

    if "/ticket/verify/" in final_lower or "/activity/verify/" in final_lower:
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="需先通過資格或序號驗證",
        )

    has_url_map, area_url_map = extract_area_url_map(html, base_url=base_url)
    soup = BeautifulSoup(html, "html.parser")

    li_nodes: List[Tag] = []
    seen_ids = set()
    for selector in (".zone ul.area-list li", ".zone li", "ul.area-list li", "li.select_form_b", "li.select_form_a"):
        for node in soup.select(selector):
            if id(node) not in seen_ids:
                seen_ids.add(id(node))
                li_nodes.append(node)
        if li_nodes:
            break

    available_areas: List[AreaInfo] = []
    sold_out_areas: List[str] = []

    for li in li_nodes:
        li_text = _normalize_text(li.get_text(" ", strip=True))
        if not li_text:
            continue

        anchor = li.find("a")
        if anchor is None:
            sold_out_areas.append(li_text)
            continue

        if (
            _is_disabled_element(anchor)
            or anchor.has_attr("data-toggle")
            or anchor.has_attr("data-bs-toggle")
        ):
            sold_out_areas.append(li_text)
            continue

        a_text = _normalize_text(anchor.get_text(" ", strip=True))
        combined_lower = f"{li_text} {a_text}".lower()
        if any(kw in combined_lower for kw in SOLD_OUT_KEYWORDS):
            sold_out_areas.append(li_text)
            continue

        a_id = str(anchor.get("id") or "").strip()
        a_href = str(anchor.get("href") or anchor.get("data-href") or "").strip()

        buy_url: Optional[str] = None
        if has_url_map:
            if a_id and a_id in area_url_map:
                buy_url = area_url_map[a_id]
            elif a_href and "/ticket/ticket/" in a_href:
                buy_url = urljoin(base_url, a_href)
            else:
                # 頁面上有 areaUrlList 但此 <a> 未列於可購票清單中，視為不可購買
                sold_out_areas.append(li_text)
                continue
        else:
            if a_href and not a_href.startswith("#") and not a_href.lower().startswith("javascript:"):
                buy_url = urljoin(base_url, a_href)
            elif a_id:
                buy_url = base_url
            else:
                sold_out_areas.append(li_text)
                continue

        available_areas.append(
            AreaInfo(
                area_id=a_id or f"area-{len(available_areas) + 1}",
                label=a_text or li_text,
                buy_url=buy_url,
            )
        )

    if available_areas:
        summary = " / ".join(a.label for a in available_areas[:3])
        if len(available_areas) > 3:
            summary += f" 等共 {len(available_areas)} 區"
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=True,
            available_areas=available_areas,
            sold_out_areas=sold_out_areas,
            status_text=f"有票釋出 ({summary})",
        )

    if sold_out_areas:
        sample = sold_out_areas[0]
        if len(sold_out_areas) > 1:
            status = f"選區已售完 (共 {len(sold_out_areas)} 區，如：{sample})"
        else:
            status = f"選區已售完 ({sample})"
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=False,
            available_areas=[],
            sold_out_areas=sold_out_areas,
            status_text=status,
        )

    # 若 DOM 中未找到 <li> 但 areaUrlList 有可購票連結
    if area_url_map:
        fallback_areas = [
            AreaInfo(area_id=aid, label=aid, buy_url=url) for aid, url in area_url_map.items()
        ]
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=True,
            available_areas=fallback_areas,
            sold_out_areas=[],
            status_text=f"有票釋出 (areaUrlList 共 {len(fallback_areas)} 區)",
        )

    page_text = _normalize_text(soup.get_text(" ", strip=True))
    page_text_lower = page_text.lower()

    if soup.select_one(".zone, .area-list") is not None or has_url_map:
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="選區目前無可售票券",
        )

    if any(kw in page_text_lower for kw in SOLD_OUT_KEYWORDS) or "目前暫無可售" in page_text:
        return AreaParseResult(
            ok=True,
            blocked_reason=None,
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="選區已售完",
        )

    if any(kw in page_text for kw in ("請先登入", "會員登入", "登入會員")):
        return AreaParseResult(
            ok=False,
            blocked_reason="選區頁要求登入會員（TIXUISID Cookie 可能已失效）",
            available=False,
            available_areas=[],
            sold_out_areas=[],
            status_text="需要登入",
        )

    return AreaParseResult(
        ok=False,
        blocked_reason="選區頁回應 200 但未解析到 .zone / area-list 結構（可能為驗證頁、改版或 Cookie 失效）",
        available=False,
        available_areas=[],
        sold_out_areas=[],
        status_text="選區頁結構異常",
    )

