"""ntfy.sh 推播通知模組（採用 JSON API，完整支援繁體中文標題、Priority 5 與動作按鈕）。"""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib import request as urllib_request

from src.parser import TicketSession

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

logger = logging.getLogger(__name__)

REASON_LABELS = {
    "first_available": "偵測到可購票",
    "re_released": "售完後再次釋票",
    "cooldown_reminder": "持續可購票提醒",
}


class NtfyNotifier:
    """透過 ntfy JSON Publish API 發送即時推播。"""

    def __init__(
        self,
        server: str,
        topic: str,
        token: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.server = server.rstrip("/")
        self.topic = topic.strip("/")
        self.token = token
        self.username = username
        self.password = password
        self.timeout = timeout

    def _build_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.username and self.password:
            encoded = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        return headers

    def publish(
        self,
        title: str,
        message: str,
        priority: int = 3,
        tags: Optional[Sequence[str]] = None,
        click: Optional[str] = None,
        actions: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """發送一則 ntfy 推播，成功回傳 True。"""
        payload: Dict[str, Any] = {
            "topic": self.topic,
            "title": title,
            "message": message,
            "priority": priority,
        }
        if tags:
            payload["tags"] = list(tags)
        if click:
            payload["click"] = click
        if actions:
            payload["actions"] = actions

        headers = self._build_headers()

        try:
            if requests is not None:
                resp = requests.post(
                    self.server,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
            else:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib_request.Request(self.server, data=data, headers=headers, method="POST")
                with urllib_request.urlopen(req, timeout=self.timeout) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"ntfy HTTP {resp.status}")
            logger.info("已發送 ntfy 推播（priority=%d）：%s", priority, title)
            return True
        except Exception as exc:
            logger.error("發送 ntfy 推播失敗：%s", exc)
            return False

    def send_ticket_alert(
        self,
        sessions_with_reasons: Sequence[Tuple[TicketSession, str]],
        target_url: str,
        detail_url: str,
    ) -> bool:
        """發送 Priority 5 緊急釋票推播。"""
        if not sessions_with_reasons:
            return False

        now_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        first_session = sessions_with_reasons[0][0]
        primary_url = first_session.buy_url or target_url

        target_names: List[str] = []
        lines: List[str] = []
        for session, reason in sessions_with_reasons:
            label = "、".join(session.matched_targets) or "目標票種"
            if label not in target_names:
                target_names.append(label)
            reason_zh = REASON_LABELS.get(reason, reason)
            lines.append(f"• 【{label}】({reason_zh})")
            lines.append(f"  場次：{session.display_title}")
            lines.append(f"  狀態：{session.status_text}")
            if session.available_areas:
                lines.append(f"  可購票區：{' / '.join(session.available_areas[:3])}")
            if session.buy_url:
                lines.append(f"  直達連結：{session.buy_url}")

        lines.append(f"\n偵測時間：{now_str}")
        title = f"🚨 2027大港開唱釋票！{' / '.join(target_names)}"
        message = "\n".join(lines)

        secondary_url = first_session.area_url or first_session.source_game_url or target_url
        secondary_label = "選區頁面" if first_session.area_url else "場次狀態頁"
        session_detail_url = first_session.source_detail_url or detail_url
        actions = [
            {"action": "view", "label": "立即搶票", "url": primary_url, "clear": False},
            {"action": "view", "label": secondary_label, "url": secondary_url, "clear": False},
            {"action": "view", "label": "節目介紹頁", "url": session_detail_url, "clear": False},
        ]

        return self.publish(
            title=title,
            message=message,
            priority=5,
            tags=["rotating_light", "ticket"],
            click=primary_url,
            actions=actions,
        )

    def send_block_warning(self, consecutive_blocks: int, reason: str, target_url: str) -> bool:
        """發送連續封鎖／異常警告（Priority 4）。"""
        now_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        title = f"⚠️ 拓元監控連續封鎖警告（第 {consecutive_blocks} 次）"
        message = (
            f"連續 {consecutive_blocks} 次檢查拓元場次頁遭到封鎖或回應異常。\n"
            f"原因：{reason}\n"
            f"時間：{now_str}\n\n"
            "建議處理：請重新從瀏覽器匯出 tixcraft.com 的 cookies.txt 並覆蓋 NAS 掛載的 /config/cookies.txt，"
            "程式將自動熱重載新 Cookie，無需重啟容器。"
        )
        return self.publish(
            title=title,
            message=message,
            priority=4,
            tags=["warning", "shield"],
            click=target_url,
        )

    def send_recovery_notice(self, previous_blocks: int, target_url: str) -> bool:
        """發送監控恢復正常通知（Priority 3）。"""
        now_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        title = "✅ 拓元監控已恢復正常"
        message = (
            f"先前的連續異常（共 {previous_blocks} 次）已解除，目前已恢復正常監控。\n"
            f"時間：{now_str}"
        )
        return self.publish(
            title=title,
            message=message,
            priority=3,
            tags=["white_check_mark"],
            click=target_url,
        )

    def send_startup_notice(
        self,
        target_url: str,
        interval_min: float,
        interval_max: float,
        cookie_names: Sequence[str],
        source_descriptions: Optional[Sequence[str]] = None,
    ) -> bool:
        """發送容器啟動確認通知（Priority 3）。"""
        now_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        cookie_summary = f"{len(cookie_names)} 個 ({', '.join(cookie_names)})" if cookie_names else "0 個（尚未載入）"
        if source_descriptions:
            target_lines = "\n".join(f"• {desc}" for desc in source_descriptions)
        else:
            target_lines = (
                "• 身心障礙雙日聯票（身心障礙票雙日票）\n"
                "• 2027/03/21 身心障礙單日票"
            )
        title = "🎫 2027大港開唱票券監控已啟動"
        message = (
            "監控目標（兩階段真實庫存驗證）：\n"
            f"{target_lines}\n\n"
            f"檢查間隔：{int(interval_min)}～{int(interval_max)} 秒隨機\n"
            f"已載入 Cookie：{cookie_summary}\n"
            f"啟動時間：{now_str}"
        )
        return self.publish(
            title=title,
            message=message,
            priority=3,
            tags=["white_check_mark", "bell"],
            click=target_url,
        )

    def send_test_notice(self, target_url: str) -> bool:
        """發送 Priority 5 測試推播。"""
        now_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        return self.publish(
            title="🔔 測試推播：2027大港開唱票券監控",
            message=f"如果您收到此則高優先級通知，代表 ntfy.sh 推播設定完全正常！\n測試時間：{now_str}",
            priority=5,
            tags=["rotating_light", "white_check_mark"],
            click=target_url,
            actions=[{"action": "view", "label": "開啟場次頁", "url": target_url, "clear": False}],
        )
