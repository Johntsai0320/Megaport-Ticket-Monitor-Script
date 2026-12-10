"""拓元 tixCraft HTTP 請求模組（優先使用 curl_cffi 模擬 Chrome TLS 指紋，自動降級至 requests）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Optional

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover
    curl_requests = None

try:
    import requests as std_requests
except ImportError:  # pragma: no cover
    std_requests = None

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchResponse:
    status_code: int
    html: str
    final_url: str
    response_cookies: Dict[str, str]
    error: Optional[str] = None


class TixcraftFetcher:
    """封裝對拓元場次頁的 HTTP GET 請求。"""

    def __init__(
        self,
        referer_url: str,
        timeout: float = 20.0,
        impersonate: str = "chrome",
    ) -> None:
        self.referer_url = referer_url
        self.timeout = timeout
        self.impersonate = impersonate
        self._engine = "curl_cffi" if (curl_requests is not None and impersonate) else "requests"

        if self._engine == "curl_cffi":
            self._session = curl_requests.Session(impersonate=impersonate)
        elif std_requests is not None:
            self._session = std_requests.Session()
        else:  # pragma: no cover
            raise RuntimeError("請安裝 curl-cffi 或 requests 套件")

        logger.info("HTTP 引擎已初始化：%s%s", self._engine, f" ({impersonate})" if self._engine == "curl_cffi" else "")

    @property
    def engine(self) -> str:
        return self._engine

    def _build_headers(self, referer: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Referer": referer or self.referer_url,
        }
        if self._engine != "curl_cffi":
            headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        return headers

    def reset_cookies(self) -> None:
        """清除 Session 內部暫存的舊 Cookie（於 cookies.txt 熱重載時呼叫）。"""
        try:
            self._session.cookies.clear()
        except Exception:
            pass

    def fetch(
        self,
        url: str,
        cookies: Optional[Dict[str, str]] = None,
        referer: Optional[str] = None,
    ) -> FetchResponse:
        try:
            resp = self._session.get(
                url,
                headers=self._build_headers(referer=referer),
                cookies=cookies or None,
                timeout=self.timeout,
                allow_redirects=True,
            )
            resp_cookies: Dict[str, str] = {}
            try:
                resp_cookies = dict(resp.cookies.items())
            except Exception:
                resp_cookies = {}

            return FetchResponse(
                status_code=int(resp.status_code),
                html=resp.text or "",
                final_url=str(resp.url),
                response_cookies=resp_cookies,
                error=None,
            )
        except Exception as exc:
            return FetchResponse(
                status_code=0,
                html="",
                final_url=url,
                response_cookies={},
                error=f"網路連線異常：{exc}",
            )
