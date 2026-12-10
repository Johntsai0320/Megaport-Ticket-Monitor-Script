"""防洗版冷卻狀態機（含售完再釋出立即通知）與連續封鎖警告模組。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from src.parser import TicketSession


@dataclass
class TicketAlertState:
    was_available: bool = False
    last_notified_at: Optional[float] = None


class MonitorState:
    """追蹤各目標票種的可用狀態、防洗版冷卻時間與連續封鎖計數。"""

    def __init__(
        self,
        notify_cooldown_seconds: float = 300.0,
        block_alert_threshold: int = 3,
        block_alert_cooldown_seconds: float = 1800.0,
    ) -> None:
        self.notify_cooldown_seconds = notify_cooldown_seconds
        self.block_alert_threshold = block_alert_threshold
        self.block_alert_cooldown_seconds = block_alert_cooldown_seconds

        self._tickets: Dict[str, TicketAlertState] = {}
        self.consecutive_blocks: int = 0
        self._block_alert_sent_at: Optional[float] = None

    def evaluate_availability(
        self,
        matched_sessions: List[TicketSession],
        now: float,
    ) -> List[Tuple[TicketSession, str]]:
        """評估所有命中的目標場次，回傳本次應該通知的 (場次, 通知原因) 清單。

        通知原因：
        - "first_available": 首次偵測到可購票
        - "re_released": 售完後再次釋出（不受冷卻時間限制，立即通知）
        - "cooldown_reminder": 持續有票且已超過冷卻時間，再次提醒
        """
        to_notify: List[Tuple[TicketSession, str]] = []

        for session in matched_sessions:
            state = self._tickets.setdefault(session.row_key, TicketAlertState())

            if session.available:
                if state.last_notified_at is None:
                    reason = "first_available"
                    to_notify.append((session, reason))
                    state.last_notified_at = now
                elif not state.was_available:
                    # 關鍵機制：票券從售完轉為可購票，忽略冷卻時間立即重新通知
                    reason = "re_released"
                    to_notify.append((session, reason))
                    state.last_notified_at = now
                elif (now - state.last_notified_at) >= self.notify_cooldown_seconds:
                    reason = "cooldown_reminder"
                    to_notify.append((session, reason))
                    state.last_notified_at = now

                state.was_available = True
            else:
                state.was_available = False

        return to_notify

    def record_block(self, now: float) -> Tuple[bool, int]:
        """記錄一次封鎖或抓取異常，回傳 (是否應發送封鎖警告, 目前連續封鎖次數)。"""
        self.consecutive_blocks += 1

        if self.consecutive_blocks < self.block_alert_threshold:
            return False, self.consecutive_blocks

        if self._block_alert_sent_at is None or (
            now - self._block_alert_sent_at >= self.block_alert_cooldown_seconds
        ):
            self._block_alert_sent_at = now
            return True, self.consecutive_blocks

        return False, self.consecutive_blocks

    def record_success(self) -> Tuple[bool, int]:
        """記錄一次成功抓取；若先前已發送過封鎖警告，回傳 (True, 先前連續封鎖次數)。"""
        previous_blocks = self.consecutive_blocks
        was_alerted = self._block_alert_sent_at is not None
        self.consecutive_blocks = 0
        self._block_alert_sent_at = None
        return was_alerted, previous_blocks
