"""環境變數與設定載入模組。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlparse

DEFAULT_TARGET_URL = "https://tixcraft.com/activity/game/27_megaport_d"
DEFAULT_GENERAL_TARGET_URL = "https://tixcraft.com/activity/game/27_megaport"
DEFAULT_GENERAL_AREA_URL = "https://tixcraft.com/ticket/area/27_megaport/24353"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
PLACEHOLDER_TOPICS = {
    "",
    "your-secret-topic",
    "change_me",
    "change_me_to_your_secret_topic",
}


def load_dotenv_file(dotenv_path: Path) -> None:
    """輕量載入 .env 檔案（僅填入尚未設定的環境變數）。"""
    if not dotenv_path.is_file():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_float(value: Optional[str], default: float, minimum: float) -> float:
    if value is None or value.strip() == "":
        return default
    parsed = float(value.strip())
    if parsed < minimum:
        raise ValueError(f"設定值 {parsed} 不可小於 {minimum}")
    return parsed


def _parse_int(value: Optional[str], default: int, minimum: int) -> int:
    if value is None or value.strip() == "":
        return default
    parsed = int(value.strip())
    if parsed < minimum:
        raise ValueError(f"設定值 {parsed} 不可小於 {minimum}")
    return parsed


def derive_detail_url(target_url: str) -> str:
    """由 /activity/game/<id> 推導對應的 /activity/detail/<id> 頁面網址。"""
    if "/activity/game/" in target_url:
        return target_url.replace("/activity/game/", "/activity/detail/", 1)
    return target_url


def derive_game_url_from_area_url(area_url: str) -> Optional[str]:
    """由 /ticket/area/<activity>/<game_id> 推導 /activity/game/<activity>。"""
    if not area_url:
        return None
    match = re.match(r"^(https?://[^/]+)/ticket/area/([^/?#]+)(?:/[^/?#]+)?", area_url.strip())
    if not match:
        return None
    return f"{match.group(1)}/activity/game/{match.group(2)}"


def extract_game_id_from_area_url(area_url: str) -> Optional[str]:
    """由 /ticket/area/<activity>/<game_id> 擷取場次 ID（例如 24353）。"""
    if not area_url:
        return None
    match = re.match(r"^https?://[^/]+/ticket/area/[^/?#]+/([^/?#]+)", area_url.strip())
    return match.group(1) if match else None


def derive_activity_id(url: str, fallback: str) -> str:
    parsed = urlparse(url.strip())
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "activity" and parts[1] in {"game", "detail"}:
        return parts[2]
    if len(parts) >= 3 and parts[0] == "ticket" and parts[1] == "area":
        return parts[2]
    return fallback


def resolve_cookie_file(explicit_path: Optional[str]) -> Optional[Path]:
    """依序尋找設定的 Cookie 檔案路徑。"""
    if explicit_path and explicit_path.strip():
        return Path(explicit_path.strip())

    candidates = [
        Path("/config/cookies.txt"),
        Path("config/cookies.txt"),
        Path("cookies.txt"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path("/config/cookies.txt")


@dataclass(frozen=True)
class MonitorSource:
    source_id: str
    label: str
    game_url: str
    detail_url: str
    mode: str
    pinned_area_url: Optional[str] = None
    pinned_game_id: Optional[str] = None


@dataclass(frozen=True)
class MonitorConfig:
    target_url: str
    detail_url: str
    sources: Tuple[MonitorSource, ...]
    ntfy_server: str
    ntfy_topic: str
    ntfy_token: Optional[str]
    ntfy_username: Optional[str]
    ntfy_password: Optional[str]
    cookie_file: Optional[Path]
    cookie_header: Optional[str]
    check_interval_min: float
    check_interval_max: float
    request_timeout: float
    notify_cooldown_seconds: float
    block_alert_threshold: int
    block_alert_cooldown_seconds: float
    notify_on_startup: bool
    debug_log_all_rows: bool
    check_area_page: bool
    area_check_delay_seconds: float
    http_impersonate: str
    log_level: str

    @classmethod
    def from_env(cls, dotenv_path: Optional[Path] = None, require_topic: bool = True) -> "MonitorConfig":
        if dotenv_path is not None:
            load_dotenv_file(dotenv_path)
        else:
            for candidate in (Path("/config/.env"), Path(".env")):
                if candidate.is_file():
                    load_dotenv_file(candidate)
                    break

        target_url = (os.getenv("TARGET_URL") or DEFAULT_TARGET_URL).strip()
        detail_url = (os.getenv("DETAIL_URL") or derive_detail_url(target_url)).strip()
        ntfy_server = (os.getenv("NTFY_SERVER") or DEFAULT_NTFY_SERVER).strip().rstrip("/")
        ntfy_topic = (os.getenv("NTFY_TOPIC") or "").strip().strip("/")

        if require_topic and ntfy_topic.lower() in PLACEHOLDER_TOPICS:
            raise ValueError(
                "尚未設定有效的 NTFY_TOPIC 環境變數。"
                "請於 .env、docker-compose.yml 或 Synology Container Manager 環境變數中設定專屬 ntfy 主題名稱。"
            )

        enable_disability = _parse_bool(os.getenv("ENABLE_DISABILITY_MONITOR"), True)
        disability_mode_raw = (os.getenv("DISABILITY_TARGET_MODE") or "0321_only").strip().lower()
        disability_mode_map = {
            "0321_only": "disability_0321",
            "disability_0321": "disability_0321",
            "all": "disability",
            "disability": "disability",
            "disability_all": "disability",
            "two_day_only": "disability_two_day",
            "disability_two_day": "disability_two_day",
        }
        if disability_mode_raw not in disability_mode_map:
            raise ValueError(
                f"無效的 DISABILITY_TARGET_MODE：{disability_mode_raw}（支援：0321_only / all / two_day_only）"
            )
        disability_mode = disability_mode_map[disability_mode_raw]

        general_target_env = (os.getenv("GENERAL_TARGET_URL") or "").strip()
        general_area_env = (os.getenv("GENERAL_AREA_URL") or "").strip()
        enable_general = _parse_bool(os.getenv("ENABLE_GENERAL_MONITOR"), False)

        sources: List[MonitorSource] = []
        if enable_disability:
            sources.append(
                MonitorSource(
                    source_id=derive_activity_id(target_url, fallback="disability"),
                    label="身障票",
                    game_url=target_url,
                    detail_url=detail_url,
                    mode=disability_mode,
                )
            )

        if enable_general:
            general_area_url = general_area_env or DEFAULT_GENERAL_AREA_URL
            general_target_url = (
                general_target_env
                or derive_game_url_from_area_url(general_area_url)
                or DEFAULT_GENERAL_TARGET_URL
            )
            general_detail_url = (
                os.getenv("GENERAL_DETAIL_URL") or derive_detail_url(general_target_url)
            ).strip()
            sources.append(
                MonitorSource(
                    source_id=derive_activity_id(general_target_url, fallback="general"),
                    label="一般票",
                    game_url=general_target_url,
                    detail_url=general_detail_url,
                    mode="general_0321",
                    pinned_area_url=general_area_url or None,
                    pinned_game_id=extract_game_id_from_area_url(general_area_url),
                )
            )

        if not sources:
            raise ValueError("未啟用任何監控目標，請至少啟用 ENABLE_DISABILITY_MONITOR 或 ENABLE_GENERAL_MONITOR。")

        interval_min = _parse_float(os.getenv("CHECK_INTERVAL_MIN"), 30.0, minimum=5.0)
        interval_max = _parse_float(os.getenv("CHECK_INTERVAL_MAX"), 60.0, minimum=interval_min)

        return cls(
            target_url=target_url,
            detail_url=detail_url,
            sources=tuple(sources),
            ntfy_server=ntfy_server,
            ntfy_topic=ntfy_topic,
            ntfy_token=(os.getenv("NTFY_TOKEN") or "").strip() or None,
            ntfy_username=(os.getenv("NTFY_USERNAME") or "").strip() or None,
            ntfy_password=(os.getenv("NTFY_PASSWORD") or "").strip() or None,
            cookie_file=resolve_cookie_file(os.getenv("COOKIE_FILE")),
            cookie_header=(os.getenv("TIXCRAFT_COOKIE") or "").strip() or None,
            check_interval_min=interval_min,
            check_interval_max=interval_max,
            request_timeout=_parse_float(os.getenv("REQUEST_TIMEOUT"), 20.0, minimum=5.0),
            notify_cooldown_seconds=_parse_float(os.getenv("NOTIFY_COOLDOWN_SECONDS"), 300.0, minimum=0.0),
            block_alert_threshold=_parse_int(os.getenv("BLOCK_ALERT_THRESHOLD"), 3, minimum=1),
            block_alert_cooldown_seconds=_parse_float(
                os.getenv("BLOCK_ALERT_COOLDOWN_SECONDS"), 1800.0, minimum=60.0
            ),
            notify_on_startup=_parse_bool(os.getenv("NOTIFY_ON_STARTUP"), True),
            debug_log_all_rows=_parse_bool(os.getenv("DEBUG_LOG_ALL_ROWS"), False),
            check_area_page=_parse_bool(os.getenv("CHECK_AREA_PAGE"), True),
            area_check_delay_seconds=_parse_float(os.getenv("AREA_CHECK_DELAY_SECONDS"), 0.8, minimum=0.0),
            http_impersonate=(os.getenv("HTTP_IMPERSONATE") or "chrome").strip(),
            log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
        )
