"""單元測試與端到端回歸測試（涵蓋 Cookie 解析、拓元場次解析、防洗版冷卻、連續封鎖與 ntfy 推播）。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from src.config import MonitorConfig, derive_detail_url
from src.cookies import CookieManager, parse_cookie_header, parse_netscape_cookies
from src.fetcher import TixcraftFetcher
from src.notifier import NtfyNotifier
from src.parser import detect_block_reason, match_target_labels, parse_game_page
from src.state import MonitorState

SAMPLE_NETSCAPE_COOKIES = """\
# Netscape HTTP Cookie File
# https://curl.haxx.se/rfc/cookie_spec.html
.tixcraft.com\tTRUE\t/\tTRUE\t1899540216\tOptanonConsent\tisGpcEnabled=0
.tixcraft.com\tTRUE\t/\tFALSE\t1898957304\teps_sid\tfake_eps_sid_value=
#HttpOnly_.tixcraft.com\tTRUE\t/\tTRUE\t1898957304\tBID\tfake_bid_value
tixcraft.com\tFALSE\t/\tTRUE\t0\tTIXUISID\tfake_session_id
.tixcraft.com\tTRUE\t/\tFALSE\t1600000000\told_expired\tshould_skip
.otherdomain.com\tTRUE\t/\tTRUE\t1898957304\tunrelated\tignore_me
"""

SAMPLE_GAME_HTML_ALL_SOLD_OUT = """\
<div id="gameList">
  <table class="table table-bordered">
    <thead>
      <tr><th>演出時間</th><th>場次名稱</th><th>場地</th><th>購買狀態</th></tr>
    </thead>
    <tbody>
      <tr class="gridc fcTxt" data-key="1001">
        <td>2027/03/20 (六) ~ 2027/03/21 (日)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】雙日聯票</td>
        <td>高雄駁二藝術特區</td>
        <td><div>已售完</div></td>
      </tr>
      <tr class="gridc fcTxt" data-key="1002">
        <td>2027/03/20 (六)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】3/20單日票</td>
        <td>高雄駁二藝術特區</td>
        <td><button type="button" class="btn btn-primary" data-href="/ticket/area/27_megaport_d/1002">立即訂購</button></td>
      </tr>
      <tr class="gridc fcTxt" data-key="1003">
        <td>2027/03/21 (日)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】3/21單日票</td>
        <td>高雄駁二藝術特區</td>
        <td><div>選購一空</div></td>
      </tr>
    </tbody>
  </table>
</div>
"""

SAMPLE_GAME_HTML_TARGET_AVAILABLE = """\
<div id="gameList">
  <table class="table table-bordered">
    <tbody>
      <tr class="gridc fcTxt" data-key="1001">
        <td>2027/03/20 (六) ~ 2027/03/21 (日)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】身心障礙票雙日票</td>
        <td>高雄駁二藝術特區</td>
        <td><button type="button" class="btn btn-primary" data-href="/ticket/area/27_megaport_d/1001">立即訂購</button></td>
      </tr>
      <tr class="gridc fcTxt" data-key="1002">
        <td>2027/03/20 (六)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】3/20單日票</td>
        <td>高雄駁二藝術特區</td>
        <td><div>已售完</div></td>
      </tr>
      <tr class="gridc fcTxt" data-key="1003">
        <td>2027/03/21 (日)</td>
        <td>2027大港開唱X國泰世華銀行【身心障礙票券】單日票</td>
        <td>高雄駁二藝術特區</td>
        <td><button type="button" class="btn btn-primary" data-href="https://tixcraft.com/ticket/area/27_megaport_d/1003">立即訂購</button></td>
      </tr>
    </tbody>
  </table>
</div>
"""


class TestCookies(unittest.TestCase):
    def test_parse_netscape_cookies_handles_httponly_session_and_expiry(self) -> None:
        cookies, expired = parse_netscape_cookies(SAMPLE_NETSCAPE_COOKIES, now=1799000000)
        self.assertEqual(cookies["TIXUISID"], "fake_session_id")
        self.assertEqual(cookies["BID"], "fake_bid_value")
        self.assertEqual(cookies["eps_sid"], "fake_eps_sid_value=")
        self.assertNotIn("old_expired", cookies)
        self.assertNotIn("unrelated", cookies)
        self.assertEqual(expired, ["old_expired"])

    def test_parse_cookie_header_preserves_equals_sign(self) -> None:
        parsed = parse_cookie_header("TIXUISID=abc123; eps_sid=foo==bar=; tmpt=1:xyz_8")
        self.assertEqual(parsed["TIXUISID"], "abc123")
        self.assertEqual(parsed["eps_sid"], "foo==bar=")
        self.assertEqual(parsed["tmpt"], "1:xyz_8")

    def test_cookie_manager_hot_reload_on_file_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.txt"
            cookie_path.write_text(
                "tixcraft.com\tFALSE\t/\tTRUE\t0\tTIXUISID\tsession_v1\n",
                encoding="utf-8",
            )
            mgr = CookieManager(cookie_file=cookie_path)
            c1, reloaded1 = mgr.load()
            self.assertTrue(reloaded1)
            self.assertEqual(c1["TIXUISID"], "session_v1")

            c2, reloaded2 = mgr.load()
            self.assertFalse(reloaded2)
            self.assertEqual(c2["TIXUISID"], "session_v1")

            # 更新 mtime 與內容，模擬在 NAS 覆蓋新的 cookies.txt
            cookie_path.write_text(
                "tixcraft.com\tFALSE\t/\tTRUE\t0\tTIXUISID\tsession_v2\n",
                encoding="utf-8",
            )
            new_mtime = cookie_path.stat().st_mtime + 10
            os.utime(cookie_path, (new_mtime, new_mtime))

            c3, reloaded3 = mgr.load()
            self.assertTrue(reloaded3)
            self.assertEqual(c3["TIXUISID"], "session_v2")

    def test_parse_cookies_text_supports_raw_header_and_curl(self) -> None:
        from src.cookies import parse_cookies_text

        raw_header = "cookie: TIXUISID=new_sid_123; eps_sid=abc==def=; tmpt=1:xyz_8"
        c_raw, exp_raw = parse_cookies_text(raw_header)
        self.assertEqual(exp_raw, [])
        self.assertEqual(c_raw["TIXUISID"], "new_sid_123")
        self.assertEqual(c_raw["eps_sid"], "abc==def=")
        self.assertEqual(c_raw["tmpt"], "1:xyz_8")

        curl_cmd = "curl 'https://tixcraft.com/activity/game/27_megaport_d' -b 'TIXUISID=curl_sid; BID=bid123'"
        c_curl, exp_curl = parse_cookies_text(curl_cmd)
        self.assertEqual(exp_curl, [])
        self.assertEqual(c_curl["TIXUISID"], "curl_sid")
        self.assertEqual(c_curl["BID"], "bid123")


class TestParser(unittest.TestCase):
    def test_target_matching_excludes_0320_and_matches_two_day_and_0321(self) -> None:
        self.assertEqual(
            match_target_labels("2027/03/20 (六) ~ 2027/03/21 (日)", "身心障礙票雙日票"),
            ["身心障礙雙日聯票"],
        )
        self.assertEqual(
            match_target_labels("2027/03/21 (日)", "2027大港開唱身心障礙單日票"),
            ["2027/03/21 身心障礙單日票"],
        )
        self.assertEqual(
            match_target_labels("2027/03/20 (六)", "2027大港開唱身心障礙單日票"),
            [],
        )

    def test_parse_game_page_sold_out_ignores_non_target_available(self) -> None:
        result = parse_game_page(SAMPLE_GAME_HTML_ALL_SOLD_OUT)
        self.assertTrue(result.ok)
        self.assertEqual(len(result.sessions), 3)
        self.assertEqual(len(result.matched_sessions), 2)
        # 3/20 有票但不屬於監控目標，兩個目標票種皆為不可購票
        self.assertTrue(all(not s.available for s in result.matched_sessions))

    def test_parse_game_page_detects_available_targets_and_resolves_urls(self) -> None:
        result = parse_game_page(SAMPLE_GAME_HTML_TARGET_AVAILABLE)
        self.assertTrue(result.ok)
        matched = result.matched_sessions
        self.assertEqual(len(matched), 2)
        self.assertTrue(all(s.available for s in matched))
        self.assertEqual(matched[0].buy_url, "https://tixcraft.com/ticket/area/27_megaport_d/1001")
        self.assertEqual(matched[1].buy_url, "https://tixcraft.com/ticket/area/27_megaport_d/1003")

    def test_parse_game_page_disabled_button_is_unavailable(self) -> None:
        html = """
        <div id="gameList"><table><tbody>
          <tr data-key="99">
            <td>2027/03/21 (日)</td>
            <td>身心障礙單日票</td>
            <td>高雄駁二</td>
            <td><button disabled data-href="/ticket/area/27_megaport_d/99">立即訂購</button></td>
          </tr>
        </tbody></table></div>
        """
        result = parse_game_page(html)
        self.assertTrue(result.ok)
        self.assertFalse(result.matched_sessions[0].available)

    def test_detect_block_reason_catches_403_waf_and_empty_table(self) -> None:
        self.assertIsNotNone(detect_block_reason(403, "Forbidden"))
        self.assertIsNotNone(detect_block_reason(429, "Too Many Requests"))
        self.assertIsNotNone(detect_block_reason(200, "<html><body>Pardon Our Interruption</body></html>"))
        res = parse_game_page("<html><body>Unexpected page without table</body></html>")
        self.assertFalse(res.ok)
        self.assertIsNotNone(res.blocked_reason)


class TestStateMachine(unittest.TestCase):
    def test_cooldown_and_immediate_rerelease_notification(self) -> None:
        state = MonitorState(notify_cooldown_seconds=300.0)
        avail = parse_game_page(SAMPLE_GAME_HTML_TARGET_AVAILABLE).matched_sessions
        sold_out = parse_game_page(SAMPLE_GAME_HTML_ALL_SOLD_OUT).matched_sessions

        # t=0: 首次偵測有票 -> 立即通知
        n1 = state.evaluate_availability(avail, now=1000.0)
        self.assertEqual(len(n1), 2)
        self.assertEqual(n1[0][1], "first_available")

        # t=60s: 持續有票但在冷卻期內 -> 防洗版不通知
        n2 = state.evaluate_availability(avail, now=1060.0)
        self.assertEqual(len(n2), 0)

        # t=120s: 票券售完 -> 不通知，但重置 was_available
        n3 = state.evaluate_availability(sold_out, now=1120.0)
        self.assertEqual(len(n3), 0)

        # t=150s (仍在 300s 冷卻內): 票券再次釋出 -> 立即重新通知！
        n4 = state.evaluate_availability(avail, now=1150.0)
        self.assertEqual(len(n4), 2)
        self.assertEqual(n4[0][1], "re_released")

        # t=460s (超過 300s 冷卻仍持續有票): 提醒一次
        n5 = state.evaluate_availability(avail, now=1460.0)
        self.assertEqual(len(n5), 2)
        self.assertEqual(n5[0][1], "cooldown_reminder")

    def test_consecutive_block_alert_and_recovery(self) -> None:
        state = MonitorState(block_alert_threshold=3, block_alert_cooldown_seconds=1800.0)
        self.assertEqual(state.record_block(now=100.0), (False, 1))
        self.assertEqual(state.record_block(now=130.0), (False, 2))
        self.assertEqual(state.record_block(now=160.0), (True, 3))
        # 冷卻期間不重複告警
        self.assertEqual(state.record_block(now=200.0), (False, 4))
        # 超過冷卻仍被封鎖 -> 再次警告
        self.assertEqual(state.record_block(now=2000.0), (True, 5))
        # 恢復成功 -> 通知恢復並歸零
        self.assertEqual(state.record_success(), (True, 5))
        self.assertEqual(state.consecutive_blocks, 0)
        self.assertEqual(state.record_success(), (False, 0))


class TestConfigAndEndToEndHttp(unittest.TestCase):
    def test_derive_detail_url(self) -> None:
        self.assertEqual(
            derive_detail_url("https://tixcraft.com/activity/game/27_megaport_d"),
            "https://tixcraft.com/activity/detail/27_megaport_d",
        )

    def test_config_rejects_placeholder_topic(self) -> None:
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "CHANGE_ME_TO_YOUR_SECRET_TOPIC"}, clear=True):
            with self.assertRaises(ValueError):
                MonitorConfig.from_env(dotenv_path=Path("/nonexistent/.env"), require_topic=True)

    def test_end_to_end_mock_tixcraft_and_ntfy_server(self) -> None:
        received_ntfy: List[Dict[str, Any]] = []
        server_state = {"html": SAMPLE_GAME_HTML_TARGET_AVAILABLE, "status": 200}

        class MockHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = server_state["html"].encode("utf-8")
                self.send_response(server_state["status"])
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "TIXUISID=refreshed_sid; Path=/")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                received_ntfy.append(json.loads(raw))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"ok"}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        httpd = HTTPServer(("127.0.0.1", 0), MockHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            base = f"http://127.0.0.1:{port}"
            fetcher = TixcraftFetcher(referer_url=base, timeout=5.0, impersonate="")
            resp = fetcher.fetch(f"{base}/activity/game/27_megaport_d", cookies={"TIXUISID": "init"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.response_cookies.get("TIXUISID"), "refreshed_sid")

            parsed = parse_game_page(resp.html, base_url="https://tixcraft.com", status_code=resp.status_code)
            self.assertTrue(parsed.ok)

            state = MonitorState(notify_cooldown_seconds=300.0)
            alerts = state.evaluate_availability(parsed.matched_sessions, now=time.monotonic())
            self.assertEqual(len(alerts), 2)

            notifier = NtfyNotifier(server=base, topic="megaport-test-topic", timeout=5.0)
            sent = notifier.send_ticket_alert(
                alerts,
                target_url="https://tixcraft.com/activity/game/27_megaport_d",
                detail_url="https://tixcraft.com/activity/detail/27_megaport_d",
            )
            self.assertTrue(sent)
            self.assertEqual(len(received_ntfy), 1)
            payload = received_ntfy[0]
            self.assertEqual(payload["topic"], "megaport-test-topic")
            self.assertEqual(payload["priority"], 5)
            self.assertIn("身心障礙雙日聯票", payload["title"])
            self.assertIn("2027/03/21 身心障礙單日票", payload["title"])
            self.assertEqual(payload["click"], "https://tixcraft.com/ticket/area/27_megaport_d/1001")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_parse_area_page_sold_out_available_and_redirects(self) -> None:
        from src.parser import parse_area_page

        html_sold_out = """
        <div class="zone area-list">
          <div class="zone-label">身心障礙票</div>
          <ul id="group_0" class="area-list">
            <li class="select_form_b"><font color="#cccccc">身心障礙票雙日聯票 2000 已售完</font></li>
          </ul>
        </div>
        <script>var areaUrlList = {};</script>
        """
        r_sold = parse_area_page(html_sold_out)
        self.assertTrue(r_sold.ok)
        self.assertFalse(r_sold.available)
        self.assertEqual(len(r_sold.sold_out_areas), 1)

        html_available = """
        <div class="zone area-list">
          <ul id="group_0" class="area-list">
            <li class="select_form_b">
              <a id="27_1001">身心障礙票雙日聯票 2000 <font color="#FF0000">剩餘 2</font></a>
            </li>
            <li class="select_form_b"><font color="#cccccc">身心障礙單日票 1600 已售完</font></li>
          </ul>
        </div>
        <script>var areaUrlList = {"27_1001": "/ticket/ticket/27_megaport_d/1001/1/1"};</script>
        """
        r_avail = parse_area_page(html_available, base_url="https://tixcraft.com/ticket/area/27_megaport_d/1001")
        self.assertTrue(r_avail.ok)
        self.assertTrue(r_avail.available)
        self.assertEqual(len(r_avail.available_areas), 1)
        self.assertEqual(
            r_avail.available_areas[0].buy_url,
            "https://tixcraft.com/ticket/ticket/27_megaport_d/1001/1/1",
        )

        # 導回節目介紹頁視為目前無可售票區（不誤報）
        r_redirect = parse_area_page("<html>detail</html>", final_url="https://tixcraft.com/activity/detail/27_megaport_d")
        self.assertTrue(r_redirect.ok)
        self.assertFalse(r_redirect.available)

        # 導向登入頁視為異常（累計封鎖警告）
        r_login = parse_area_page("<html>login</html>", final_url="https://tixcraft.com/login")
        self.assertFalse(r_login.ok)
        self.assertIsNotNone(r_login.blocked_reason)

        # 非標準 JSON（單引號或解析失敗的 areaUrlList）不得誤丟有效 <a> 票區
        html_single_quote = """
        <div class="zone area-list"><ul class="area-list">
          <li class="select_form_b"><a id="27_24353_1">預售單日票 剩餘 1</a></li>
        </ul></div>
        <script>var areaUrlList = {'27_24353_1': '/ticket/ticket/27_megaport/24353/1/1',};</script>
        """
        r_sq = parse_area_page(html_single_quote, base_url="https://tixcraft.com/ticket/area/27_megaport/24353")
        self.assertTrue(r_sq.ok and r_sq.available)
        self.assertEqual(r_sq.available_areas[0].buy_url, "https://tixcraft.com/ticket/ticket/27_megaport/24353/1/1")

        html_unparseable_js = """
        <div class="zone area-list"><ul class="area-list">
          <li class="select_form_b"><a id="27_24353_2">預售單日票 熱賣中</a></li>
        </ul></div>
        <script>var areaUrlList = {broken_js_syntax};</script>
        """
        r_fallback = parse_area_page(html_unparseable_js, base_url="https://tixcraft.com/ticket/area/27_megaport/24353")
        self.assertTrue(r_fallback.ok and r_fallback.available)

    def test_ticket_monitor_full_lifecycle_and_block_recovery(self) -> None:
        from monitor import TicketMonitor

        game_html_relative = """
        <div id="gameList">
          <table class="table table-bordered">
            <tbody>
              <tr class="gridc fcTxt" data-key="1001">
                <td>2027/03/20 (六) ~ 2027/03/21 (日)</td>
                <td>2027大港開唱X國泰世華銀行【身心障礙票券】身心障礙票雙日票</td>
                <td>高雄駁二藝術特區</td>
                <td><button type="button" class="btn btn-primary" data-href="/ticket/area/27_megaport_d/1001">立即訂購</button></td>
              </tr>
              <tr class="gridc fcTxt" data-key="1002">
                <td>2027/03/20 (六)</td>
                <td>2027大港開唱X國泰世華銀行【身心障礙票券】3/20單日票</td>
                <td>高雄駁二藝術特區</td>
                <td><button type="button" class="btn btn-primary" data-href="/ticket/area/27_megaport_d/1002">立即訂購</button></td>
              </tr>
              <tr class="gridc fcTxt" data-key="1003">
                <td>2027/03/21 (日)</td>
                <td>2027大港開唱X國泰世華銀行【身心障礙票券】單日票</td>
                <td>高雄駁二藝術特區</td>
                <td><button type="button" class="btn btn-primary" data-href="/ticket/area/27_megaport_d/1003">立即訂購</button></td>
              </tr>
            </tbody>
          </table>
        </div>
        """

        area_sold_out_html = """
        <div class="zone area-list">
          <ul id="group_0" class="area-list">
            <li class="select_form_b"><font color="#cccccc">身心障礙票 2000 已售完</font></li>
          </ul>
        </div>
        <script>var areaUrlList = {};</script>
        """

        area_available_html = """
        <div class="zone area-list">
          <ul id="group_0" class="area-list">
            <li class="select_form_b">
              <a id="27_1001">身心障礙票雙日聯票 2000 <font color="#FF0000">剩餘 1</font></a>
            </li>
          </ul>
        </div>
        <script>var areaUrlList = {"27_1001": "/ticket/ticket/27_megaport_d/1001/1/1"};</script>
        """

        received_ntfy: List[Dict[str, Any]] = []
        server_state = {
            "game_html": game_html_relative,
            "game_status": 200,
            "area_1001_html": area_sold_out_html,
            "area_1003_html": area_sold_out_html,
        }

        class MockServerHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/activity/game/"):
                    body = server_state["game_html"].encode("utf-8")
                    self.send_response(server_state["game_status"])
                elif self.path.endswith("/1001"):
                    body = server_state["area_1001_html"].encode("utf-8")
                    self.send_response(200)
                elif self.path.endswith("/1003"):
                    body = server_state["area_1003_html"].encode("utf-8")
                    self.send_response(200)
                else:
                    body = b"Not Found"
                    self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                received_ntfy.append(json.loads(raw))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"ok"}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        httpd = HTTPServer(("127.0.0.1", 0), MockServerHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            base = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as tmpdir:
                cookie_file = Path(tmpdir) / "cookies.txt"
                cookie_file.write_text(SAMPLE_NETSCAPE_COOKIES, encoding="utf-8")

                env = {
                    "TARGET_URL": f"{base}/activity/game/27_megaport_d",
                    "DISABILITY_TARGET_MODE": "all",
                    "NTFY_SERVER": base,
                    "NTFY_TOPIC": "megaport-e2e-topic",
                    "COOKIE_FILE": str(cookie_file),
                    "NOTIFY_COOLDOWN_SECONDS": "300",
                    "BLOCK_ALERT_THRESHOLD": "3",
                    "AREA_CHECK_DELAY_SECONDS": "0",
                    "HTTP_IMPERSONATE": "",
                }
                with mock.patch.dict(os.environ, env, clear=True):
                    cfg = MonitorConfig.from_env(dotenv_path=Path("/nonexistent/.env"))

                mon = TicketMonitor(config=cfg)

                # 1. 場次頁雖顯示『立即訂購』，但進入 /ticket/area/ 選區頁皆為『已售完』-> 絕不誤報！
                res1 = mon.run_once(now=100.0)
                self.assertTrue(res1.ok)
                self.assertTrue(all(not s.available for s in res1.matched_sessions))
                self.assertEqual(len(received_ntfy), 0)

                # 2. 雙日聯票選區頁真的釋出 1 張 -> 立即推播 Priority 5 且附直達 /ticket/ticket/ 連結
                server_state["area_1001_html"] = area_available_html
                res2 = mon.run_once(now=130.0)
                self.assertTrue(res2.ok)
                self.assertEqual(len(received_ntfy), 1)
                self.assertEqual(received_ntfy[0]["priority"], 5)
                self.assertIn("身心障礙雙日聯票", received_ntfy[0]["title"])
                self.assertEqual(
                    received_ntfy[0]["click"],
                    f"{base}/ticket/ticket/27_megaport_d/1001/1/1",
                )

                # 3. 冷卻內持續有票 -> 不重複洗版
                self.assertTrue(mon.run_once(now=160.0).ok)
                self.assertEqual(len(received_ntfy), 1)

                # 4. 選區售完後再次釋出 -> 忽略冷卻立即通知
                server_state["area_1001_html"] = area_sold_out_html
                self.assertTrue(mon.run_once(now=190.0).ok)
                server_state["area_1001_html"] = area_available_html
                self.assertTrue(mon.run_once(now=220.0).ok)
                self.assertEqual(len(received_ntfy), 2)
                self.assertIn("售完後再次釋票", received_ntfy[1]["message"])

                # 5. 連續 3 次 403 -> 發送封鎖警告 Priority 4
                server_state["game_status"] = 403
                server_state["game_html"] = "Forbidden"
                self.assertFalse(mon.run_once(now=250.0).ok)
                self.assertFalse(mon.run_once(now=280.0).ok)
                self.assertEqual(len(received_ntfy), 2)
                self.assertFalse(mon.run_once(now=310.0).ok)
                self.assertEqual(len(received_ntfy), 3)
                self.assertEqual(received_ntfy[2]["priority"], 4)
                self.assertIn("連續封鎖警告", received_ntfy[2]["title"])

                # 6. 恢復正常（選區皆售完）-> 發送恢復通知 Priority 3
                server_state["game_status"] = 200
                server_state["game_html"] = game_html_relative
                server_state["area_1001_html"] = area_sold_out_html
                self.assertTrue(mon.run_once(now=340.0).ok)
                self.assertEqual(len(received_ntfy), 4)
                self.assertEqual(received_ntfy[3]["priority"], 3)
                self.assertIn("恢復正常", received_ntfy[3]["title"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_default_config_monitors_only_0321_disability_single_day(self) -> None:
        env = {
            "NTFY_TOPIC": "megaport-test-topic",
            "TARGET_URL": "https://tixcraft.com/activity/game/27_megaport_d",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = MonitorConfig.from_env(dotenv_path=Path("/nonexistent/.env"))
        self.assertEqual(len(cfg.sources), 1)
        self.assertEqual(cfg.sources[0].source_id, "27_megaport_d")
        self.assertEqual(cfg.sources[0].mode, "disability_0321")

        # 驗證 disability_0321 模式僅命中 3/21 身障單日票，排除雙日聯票與 3/20 單日票
        parsed = parse_game_page(SAMPLE_GAME_HTML_TARGET_AVAILABLE, mode="disability_0321")
        self.assertTrue(parsed.ok)
        self.assertEqual(len(parsed.matched_sessions), 1)
        self.assertEqual(parsed.matched_sessions[0].matched_targets, ["2027/03/21 身心障礙單日票"])
        self.assertIn("2027/03/21", parsed.matched_sessions[0].date_text)

    def test_multi_source_disability_and_general_0321_two_stage_e2e(self) -> None:
        from monitor import TicketMonitor

        disability_game_html = """
        <div id="gameList"><table><tbody>
          <tr data-key="1001">
            <td>2027/03/20 (六) ~ 2027/03/21 (日)</td>
            <td>2027大港開唱【身心障礙票券】雙日聯票</td>
            <td>高雄駁二</td>
            <td><button data-href="/ticket/area/27_megaport_d/1001">立即訂購</button></td>
          </tr>
          <tr data-key="1003">
            <td>2027/03/21 (日)</td>
            <td>2027大港開唱【身心障礙票券】單日票</td>
            <td>高雄駁二</td>
            <td><div>已售完</div></td>
          </tr>
        </tbody></table></div>
        """

        general_game_html = """
        <div id="gameList"><table><tbody>
          <tr data-key="24351">
            <td>2027/03/20 (六) ~ 2027/03/21 (日)</td>
            <td>2027大港開唱 雙日聯票</td>
            <td>高雄駁二</td>
            <td><div>已售完</div></td>
          </tr>
          <tr data-key="24352">
            <td>2027/03/20 (六)</td>
            <td>2027大港開唱 3/20單日票</td>
            <td>高雄駁二</td>
            <td><button data-href="/ticket/area/27_megaport/24352">立即訂購</button></td>
          </tr>
          <tr data-key="24353">
            <td>2027/03/21 (日)</td>
            <td>2027大港開唱 3/21單日票</td>
            <td>高雄駁二</td>
            <td><button data-href="/ticket/area/27_megaport/24353">立即訂購</button></td>
          </tr>
        </tbody></table></div>
        """

        area_sold_html = """
        <div class="zone area-list"><ul class="area-list">
          <li class="select_form_b"><font color="#ccc">單日票 1800 已售完</font></li>
        </ul></div>
        <script>var areaUrlList = {};</script>
        """

        area_general_avail_html = """
        <div class="zone area-list"><ul class="area-list">
          <li class="select_form_b"><a id="27_24353_a">預售單日票 1800 <font color="#FF0000">熱賣中</font></a></li>
        </ul></div>
        <script>var areaUrlList = {"27_24353_a": "/ticket/ticket/27_megaport/24353/1/1"};</script>
        """

        received_ntfy: List[Dict[str, Any]] = []
        state_flags = {"general_avail": False}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/activity/game/27_megaport_d":
                    body = disability_game_html.encode("utf-8")
                elif self.path == "/activity/game/27_megaport":
                    body = general_game_html.encode("utf-8")
                elif self.path == "/ticket/area/27_megaport_d/1001":
                    body = area_sold_html.encode("utf-8")
                elif self.path == "/ticket/area/27_megaport/24353":
                    body = (area_general_avail_html if state_flags["general_avail"] else area_sold_html).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                received_ntfy.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"ok"}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            base = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as tmpdir:
                cookie_file = Path(tmpdir) / "cookies.txt"
                cookie_file.write_text(SAMPLE_NETSCAPE_COOKIES, encoding="utf-8")
                env = {
                    "TARGET_URL": f"{base}/activity/game/27_megaport_d",
                    "DISABILITY_TARGET_MODE": "all",
                    "ENABLE_GENERAL_MONITOR": "true",
                    "GENERAL_TARGET_URL": f"{base}/activity/game/27_megaport",
                    "GENERAL_AREA_URL": f"{base}/ticket/area/27_megaport/24353",
                    "NTFY_SERVER": base,
                    "NTFY_TOPIC": "megaport-multi-test",
                    "COOKIE_FILE": str(cookie_file),
                    "AREA_CHECK_DELAY_SECONDS": "0",
                    "HTTP_IMPERSONATE": "",
                }
                with mock.patch.dict(os.environ, env, clear=True):
                    cfg = MonitorConfig.from_env(dotenv_path=Path("/nonexistent/.env"))

                mon = TicketMonitor(config=cfg)

                # 1. 兩邊選區實際上都已售完 -> 不推播
                res1 = mon.run_once(now=100.0)
                self.assertTrue(res1.ok)
                self.assertEqual(len(received_ntfy), 0)

                # 2. 一般票券 3/21 (24353) 選區實際釋票 -> 立即推播 Priority 5
                state_flags["general_avail"] = True
                res2 = mon.run_once(now=130.0)
                self.assertTrue(res2.ok)
                self.assertEqual(len(received_ntfy), 1)
                payload = received_ntfy[0]
                self.assertEqual(payload["priority"], 5)
                self.assertIn("一般票券 2027/03/21 單日票", payload["title"])
                self.assertEqual(payload["click"], f"{base}/ticket/ticket/27_megaport/24353/1/1")
                detail_actions = [a for a in payload["actions"] if a["label"] == "節目介紹頁"]
                self.assertEqual(detail_actions[0]["url"], f"{base}/activity/detail/27_megaport")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_synology_docker_config_json_is_valid(self) -> None:
        config_path = Path(__file__).resolve().parent.parent / "synology-docker-config.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(data["container_name"], "megaport-ticket-monitor")
        self.assertEqual(data["image"], "python:3.12-slim")
        self.assertIn("Johntsai0320/Megaport-Ticket-Monitor-Script.git", data["cmd"])
        env_map = {item["key"]: item["value"] for item in data["env_variables"]}
        self.assertIn("NTFY_TOPIC", env_map)
        self.assertIn("COOKIE_FILE", env_map)
        self.assertEqual(env_map.get("DISABILITY_TARGET_MODE"), "0321_only")
        self.assertEqual(env_map.get("ENABLE_GENERAL_MONITOR"), "false")


if __name__ == "__main__":
    unittest.main()
