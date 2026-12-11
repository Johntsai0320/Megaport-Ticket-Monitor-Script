"""Netscape cookies.txt 解析與自動熱重載模組。"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _domain_matches(cookie_domain: str, target_domain: str) -> bool:
    cd = cookie_domain.strip().lower().lstrip(".")
    td = target_domain.strip().lower().lstrip(".")
    if not td:
        return True
    return cd == td or td.endswith(f".{cd}") or cd.endswith(f".{td}")


def parse_netscape_cookies(
    content: str,
    domain_filter: str = "tixcraft.com",
    now: Optional[float] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """解析 Netscape HTTP Cookie File 格式（支援 #HttpOnly_ 與 session cookie expires=0）。

    回傳 (有效 cookies dict, 已過期 cookie 名稱清單)。
    """
    current_ts = time.time() if now is None else now
    cookies: Dict[str, str] = {}
    expired_names: List[str] = []

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) < 7:
            continue

        domain, _include_sub, _path, _secure, expires_raw, name, value = parts[:7]
        name = name.strip()
        value = value.strip()
        if not name:
            continue

        if domain_filter and not _domain_matches(domain, domain_filter):
            continue

        try:
            expires_ts = int(float(expires_raw.strip())) if expires_raw.strip() else 0
        except ValueError:
            expires_ts = 0

        if expires_ts > 0 and expires_ts < current_ts:
            expired_names.append(name)
            continue

        cookies[name] = value

    return cookies, expired_names


def parse_cookie_header(header: str) -> Dict[str, str]:
    """解析標準 HTTP Cookie 字串（例如 'TIXUISID=xxx; eps_sid=yyy'，可含開頭 'cookie:'）。"""
    cookies: Dict[str, str] = {}
    if not header:
        return cookies
    cleaned = re.sub(r"^\s*cookie\s*:\s*", "", header.strip(), flags=re.IGNORECASE)
    for segment in cleaned.split(";"):
        item = segment.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies[name] = value
    return cookies


def parse_cookies_text(
    content: str,
    domain_filter: str = "tixcraft.com",
    now: Optional[float] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """自動識別並解析 cookies.txt 內容（支援 Netscape 格式、DevTools 原始 Cookie 標頭、Copy as cURL）。"""
    cookies, expired = parse_netscape_cookies(content, domain_filter=domain_filter, now=now)
    if cookies or expired:
        return cookies, expired

    # 備援 1：支援直接貼上 Chrome/Edge「Copy as cURL」指令
    curl_match = re.search(
        r"""(?:-H|--header)\s+['"]cookie\s*:\s*([^'"]+)['"]|(?:-b|--cookie)\s+['"]([^'"]+)['"]""",
        content or "",
        flags=re.IGNORECASE,
    )
    if curl_match:
        header_val = curl_match.group(1) or curl_match.group(2) or ""
        return parse_cookie_header(header_val), []

    # 備援 2：支援直接從 F12 Network -> Request Headers 複製貼上原始 cookie 標頭字串
    active_lines = [
        line.strip()
        for line in (content or "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if active_lines:
        combined = "; ".join(active_lines)
        return parse_cookie_header(combined), []

    return {}, []


class CookieManager:
    """管理 tixCraft Cookie 載入，並於 NAS 上的 cookies.txt 更新時自動熱重載。"""

    def __init__(
        self,
        cookie_file: Optional[Path] = None,
        cookie_header: Optional[str] = None,
        domain_filter: str = "tixcraft.com",
    ) -> None:
        self.cookie_file = cookie_file
        self.cookie_header = cookie_header
        self.domain_filter = domain_filter
        self._last_mtime: Optional[float] = None
        self._cookies: Dict[str, str] = {}
        self._expired_names: List[str] = []
        self._missing_warned: bool = False

    @property
    def expired_names(self) -> List[str]:
        return list(self._expired_names)

    def load(self, force: bool = False, now: Optional[float] = None) -> Tuple[Dict[str, str], bool]:
        """載入或熱重載 Cookie，回傳 (cookies dict, 是否有重新載入)。"""
        reloaded = False

        if self.cookie_file is not None and self.cookie_file.is_file():
            self._missing_warned = False
            mtime = self.cookie_file.stat().st_mtime
            if force or self._last_mtime is None or mtime != self._last_mtime:
                content = self.cookie_file.read_text(encoding="utf-8", errors="ignore")
                file_cookies, expired = parse_cookies_text(
                    content, domain_filter=self.domain_filter, now=now
                )
                merged = dict(file_cookies)
                if self.cookie_header:
                    merged.update(parse_cookie_header(self.cookie_header))
                self._cookies = merged
                self._expired_names = expired
                self._last_mtime = mtime
                reloaded = True

                names_str = ", ".join(self._cookies.keys()) if self._cookies else "(無)"
                logger.info("已從 %s 載入 %d 個 Cookie：%s", self.cookie_file, len(self._cookies), names_str)
                if expired:
                    logger.warning("偵測到已過期 Cookie（已自動忽略）：%s", ", ".join(expired))
        else:
            if force or not self._cookies:
                merged = parse_cookie_header(self.cookie_header or "")
                if merged != self._cookies or force:
                    self._cookies = merged
                    self._expired_names = []
                    reloaded = True
                if self.cookie_file is not None and not self._missing_warned:
                    self._missing_warned = True
                    if self._cookies:
                        logger.info(
                            "未找到 %s，改用環境變數 TIXCRAFT_COOKIE（共 %d 個 Cookie）",
                            self.cookie_file,
                            len(self._cookies),
                        )
                    else:
                        logger.warning(
                            "尚未找到 Cookie 檔 %s 且未設定 TIXCRAFT_COOKIE；若拓元回傳 403，請將 cookies.txt 放入掛載資料夾。",
                            self.cookie_file,
                        )

        return dict(self._cookies), reloaded

    def update_from_response(self, response_cookies: Dict[str, str]) -> None:
        """合併伺服器 Set-Cookie 回傳的新值（例如更新後的 TIXUISID / eps_sid / tmpt）。"""
        for name, value in response_cookies.items():
            if name and value is not None:
                self._cookies[name] = value
