#!/usr/bin/env python3
"""2027 大港開唱身心障礙票券即時監控腳本（拓元 tixCraft -> ntfy.sh）。"""

from __future__ import annotations

import argparse
import logging
import random
import signal
import sys
import threading
import time
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from src.config import MonitorConfig, MonitorSource
from src.cookies import CookieManager
from src.fetcher import TixcraftFetcher
from src.notifier import NtfyNotifier
from src.parser import ParseResult, TicketSession, parse_area_page, parse_game_page
from src.state import MonitorState

logger = logging.getLogger("megaport_monitor")


def configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )


class TicketMonitor:
    """協調整體監控生命週期：Cookie 熱重載、多活動兩階段抓取解析（場次頁 + 選區庫存頁）、防洗版推播與連續封鎖告警。"""

    def __init__(
        self,
        config: MonitorConfig,
        cookie_manager: Optional[CookieManager] = None,
        fetcher: Optional[TixcraftFetcher] = None,
        notifier: Optional[NtfyNotifier] = None,
        state: Optional[MonitorState] = None,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.cookie_manager = cookie_manager or CookieManager(
            cookie_file=config.cookie_file,
            cookie_header=config.cookie_header,
        )
        self.fetcher = fetcher or TixcraftFetcher(
            referer_url=config.detail_url,
            timeout=config.request_timeout,
            impersonate=config.http_impersonate,
        )
        self.notifier = notifier or NtfyNotifier(
            server=config.ntfy_server,
            topic=config.ntfy_topic,
            token=config.ntfy_token,
            username=config.ntfy_username,
            password=config.ntfy_password,
            timeout=config.request_timeout,
        )
        self.state = state or MonitorState(
            notify_cooldown_seconds=config.notify_cooldown_seconds,
            block_alert_threshold=config.block_alert_threshold,
            block_alert_cooldown_seconds=config.block_alert_cooldown_seconds,
        )
        self._last_row_signature: Optional[Tuple[Tuple[str, str, str], ...]] = None

    def _log_sessions(self, sessions: List[TicketSession], force: bool = False) -> None:
        signature = tuple((s.row_key, s.display_title, s.status_text) for s in sessions)
        should_log_all = force or self.config.debug_log_all_rows or signature != self._last_row_signature
        self._last_row_signature = signature

        if should_log_all:
            logger.info("本次共解析到 %d 個場次：", len(sessions))
            for idx, s in enumerate(sessions, start=1):
                if s.matched_targets:
                    target_tag = f" [目標: {', '.join(s.matched_targets)}]"
                    avail_tag = "可購票" if s.available else "不可購票"
                else:
                    target_tag = ""
                    avail_tag = "非監控目標"
                logger.info(
                    "  #%d %s | 狀態=%s (%s)%s",
                    idx,
                    s.display_title,
                    s.status_text,
                    avail_tag,
                    target_tag,
                )
        else:
            matched = [s for s in sessions if s.matched_targets]
            summary = " ; ".join(
                f"{'/'.join(s.matched_targets)}={s.status_text}" for s in matched
            ) or "無命中目標場次"
            logger.info("巡檢正常：%s", summary)

    def _handle_block(self, reason: str, now: float) -> None:
        should_alert, count = self.state.record_block(now=now)
        logger.warning("抓取或解析異常（連續第 %d 次）：%s", count, reason)
        if should_alert:
            if self.dry_run:
                logger.info("[dry-run] 略過發送連續封鎖警告（第 %d 次）", count)
            else:
                self.notifier.send_block_warning(
                    consecutive_blocks=count,
                    reason=reason,
                    target_url=self.config.target_url,
                )

    def _verify_target_areas(
        self,
        sessions: List[TicketSession],
        cookies: Dict[str, str],
        referer_url: str,
    ) -> Tuple[List[TicketSession], Optional[str]]:
        """對場次頁顯示『立即訂購』的目標場次，進一步進入 /ticket/area/ 確認真實票區庫存。"""
        verified_sessions: List[TicketSession] = []
        area_checks_done = 0

        for session in sessions:
            if (
                not self.config.check_area_page
                or not session.matched_targets
                or not session.available
                or not session.buy_url
                or "/ticket/area/" not in session.buy_url
            ):
                verified_sessions.append(session)
                continue

            if area_checks_done > 0 and self.config.area_check_delay_seconds > 0:
                time.sleep(self.config.area_check_delay_seconds)
            area_checks_done += 1

            area_resp = self.fetcher.fetch(
                session.buy_url,
                cookies=cookies,
                referer=referer_url,
            )
            if area_resp.error:
                return [], f"選區頁連線異常（{'/'.join(session.matched_targets)}）：{area_resp.error}"

            if area_resp.response_cookies:
                self.cookie_manager.update_from_response(area_resp.response_cookies)
                cookies.update(area_resp.response_cookies)

            area_parsed = parse_area_page(
                html=area_resp.html,
                base_url=session.buy_url,
                status_code=area_resp.status_code,
                final_url=area_resp.final_url,
            )
            if not area_parsed.ok:
                return [], f"選區頁檢查異常（{'/'.join(session.matched_targets)}）：{area_parsed.blocked_reason}"

            direct_url = (
                area_parsed.available_areas[0].buy_url
                if area_parsed.available_areas and area_parsed.available_areas[0].buy_url
                else session.buy_url
            )
            verified_sessions.append(
                replace(
                    session,
                    available=area_parsed.available,
                    status_text=area_parsed.status_text,
                    buy_url=direct_url,
                    area_url=session.buy_url,
                    available_areas=[a.label for a in area_parsed.available_areas],
                )
            )

        return verified_sessions, None

    def _run_source(self, source: MonitorSource, cookies: Dict[str, str]) -> Tuple[List[TicketSession], Optional[str]]:
        """對單一活動來源執行兩階段巡檢（場次頁 -> 目標選區庫存頁）。"""
        resp = self.fetcher.fetch(source.game_url, cookies=cookies, referer=source.detail_url)
        if resp.error:
            return [], f"[{source.label}] {resp.error}"

        if resp.response_cookies:
            self.cookie_manager.update_from_response(resp.response_cookies)
            cookies.update(resp.response_cookies)

        parsed = parse_game_page(
            html=resp.html,
            base_url=source.game_url,
            status_code=resp.status_code,
            final_url=resp.final_url,
            mode=source.mode,
            source_id=source.source_id,
            source_label=source.label,
            source_game_url=source.game_url,
            source_detail_url=source.detail_url,
            target_game_id=source.pinned_game_id,
            pinned_area_url=source.pinned_area_url,
        )
        if not parsed.ok:
            return [], f"[{source.label}] {parsed.blocked_reason or '未知解析錯誤'}"

        verified_sessions, area_block_reason = self._verify_target_areas(
            parsed.sessions,
            cookies=cookies,
            referer_url=source.game_url,
        )
        if area_block_reason:
            return [], f"[{source.label}] {area_block_reason}"

        if not any(s.matched_targets for s in verified_sessions):
            logger.warning("[%s] 頁面解析成功，但未匹配到目標票種，請檢查場次列表。", source.label)

        return verified_sessions, None

    def run_once(self, now: Optional[float] = None) -> ParseResult:
        """執行單次全來源兩階段巡檢流程（場次頁 -> 目標選區庫存頁）。"""
        current_time = time.monotonic() if now is None else now
        cookies, reloaded = self.cookie_manager.load()
        if reloaded:
            self.fetcher.reset_cookies()

        all_sessions: List[TicketSession] = []
        source_errors: List[str] = []

        for idx, source in enumerate(self.config.sources):
            if idx > 0 and self.config.area_check_delay_seconds > 0:
                time.sleep(self.config.area_check_delay_seconds)
            sessions, err = self._run_source(source, cookies=cookies)
            if err:
                source_errors.append(err)
            else:
                all_sessions.extend(sessions)

        if source_errors:
            combined_error = " ; ".join(source_errors)
            self._handle_block(combined_error, now=current_time)
        else:
            recovered, previous_blocks = self.state.record_success()
            if recovered:
                logger.info("監控已從連續 %d 次異常恢復正常。", previous_blocks)
                if not self.dry_run:
                    self.notifier.send_recovery_notice(previous_blocks, self.config.target_url)

        if all_sessions:
            self._log_sessions(all_sessions)
            matched = [s for s in all_sessions if s.matched_targets]
            alerts = self.state.evaluate_availability(matched, now=current_time)
            if alerts:
                for session, reason in alerts:
                    logger.warning(
                        "🚨 命中可購票目標 [%s] (%s)：%s | %s -> %s",
                        ", ".join(session.matched_targets),
                        reason,
                        session.display_title,
                        session.status_text,
                        session.buy_url or session.source_game_url or self.config.target_url,
                    )
                if self.dry_run:
                    logger.info("[dry-run] 略過發送 Priority 5 釋票推播（共 %d 筆）", len(alerts))
                else:
                    self.notifier.send_ticket_alert(
                        alerts,
                        target_url=self.config.target_url,
                        detail_url=self.config.detail_url,
                    )

        return ParseResult(
            ok=not bool(source_errors),
            blocked_reason=" ; ".join(source_errors) if source_errors else None,
            sessions=all_sessions,
        )

    def _source_descriptions(self) -> List[str]:
        descriptions: List[str] = []
        for source in self.config.sources:
            if source.mode == "general_0321":
                descriptions.append(
                    f"一般票券 2027/03/21 單日票 ({source.pinned_area_url or source.game_url})"
                )
            elif source.mode == "disability_0321":
                descriptions.append(
                    f"2027/03/21 身心障礙單日票 ({source.game_url})"
                )
            elif source.mode == "disability_two_day":
                descriptions.append(
                    f"身心障礙雙日聯票 ({source.game_url})"
                )
            else:
                descriptions.append(
                    f"身心障礙雙日聯票 & 2027/03/21 身心障礙單日票 ({source.game_url})"
                )
        return descriptions

    def run_forever(self, stop_event: threading.Event) -> None:
        """持續巡檢直到收到終止訊號。"""
        cookies, _ = self.cookie_manager.load(force=True)
        logger.info("==================================================")
        logger.info("2027 大港開唱票券即時監控啟動（共 %d 個活動來源）", len(self.config.sources))
        for desc in self._source_descriptions():
            logger.info("監控目標：%s", desc)
        logger.info("ntfy 伺服器：%s / 主題：%s", self.config.ntfy_server, self.config.ntfy_topic)
        logger.info(
            "檢查間隔：%.0f～%.0f 秒隨機 | 防洗版冷卻：%.0f 秒 | 封鎖警告門檻：%d 次",
            self.config.check_interval_min,
            self.config.check_interval_max,
            self.config.notify_cooldown_seconds,
            self.config.block_alert_threshold,
        )
        logger.info("==================================================")

        if self.config.notify_on_startup and not self.dry_run:
            self.notifier.send_startup_notice(
                target_url=self.config.target_url,
                interval_min=self.config.check_interval_min,
                interval_max=self.config.check_interval_max,
                cookie_names=list(cookies.keys()),
                source_descriptions=self._source_descriptions(),
            )

        while not stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.exception("巡檢過程發生未預期錯誤：%s", exc)

            delay = random.uniform(self.config.check_interval_min, self.config.check_interval_max)
            logger.debug("下次檢查將於 %.1f 秒後進行...", delay)
            stop_event.wait(timeout=delay)

        logger.info("收到停止訊號，監控腳本已安全結束。")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="2027 大港開唱票券即時監控腳本（拓元 tixCraft -> ntfy.sh）"
    )
    parser.add_argument("--once", action="store_true", help="僅執行單次巡檢後即結束")
    parser.add_argument("--test-notify", action="store_true", help="發送一則 Priority 5 測試推播至 ntfy 並結束")
    parser.add_argument("--dry-run", action="store_true", help="僅抓取與解析，不實際發送 ntfy 推播")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        config = MonitorConfig.from_env(require_topic=not args.dry_run)
    except ValueError as exc:
        configure_logging("INFO")
        logger.error("設定錯誤：%s", exc)
        return 1

    configure_logging(config.log_level)

    if args.test_notify:
        notifier = NtfyNotifier(
            server=config.ntfy_server,
            topic=config.ntfy_topic,
            token=config.ntfy_token,
            username=config.ntfy_username,
            password=config.ntfy_password,
            timeout=config.request_timeout,
        )
        ok = notifier.send_test_notice(config.target_url)
        return 0 if ok else 1

    monitor = TicketMonitor(config=config, dry_run=args.dry_run)

    if args.once:
        result = monitor.run_once()
        return 0 if result.ok else 2

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("收到系統訊號 (%s)，準備優雅關閉...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    monitor.run_forever(stop_event=stop_event)
    return 0


if __name__ == "__main__":
    sys.exit(main())
