# 2027 大港開唱票券即時監控腳本（拓元 tixCraft → ntfy.sh）

專為 **Synology / QNAP NAS** 長期常駐執行打造的拓元票券即時監控容器，即時追蹤 **2027 大港開唱身心障礙票券** 與 **一般票券 3/21 單日票**，採兩階段真實庫存驗證，一偵測到實際釋票立即發送 **ntfy Priority 5 緊急推播** 至手機與電腦。

---

## 🎯 監控目標

1. **身心障礙票券**（[`27_megaport_d`](https://tixcraft.com/activity/game/27_megaport_d)）
   - **身心障礙雙日聯票（身心障礙票雙日票）**
   - **2027/03/21 身心障礙單日票**
2. **一般票券**（[`27_megaport`](https://tixcraft.com/activity/game/27_megaport) → [`/ticket/area/27_megaport/24353`](https://tixcraft.com/ticket/area/27_megaport/24353)）
   - **一般票券 2027/03/21 單日票**

（系統會自動排除 2027/03/20 單日票、套票與已結束優先購等非目標場次，僅於上述三項目標在選區頁出現真實可購票區域時才觸發推播。）

---

## ✨ 核心功能特色

1. **兩階段真實庫存驗證（杜絕假釋票誤報）**：先檢查各活動場次狀態頁（`/activity/game/27_megaport_d` 與 `/activity/game/27_megaport`），若目標場次顯示「立即訂購」，會自動再進入選區頁（`/ticket/area/...`）確認 `.zone` / `areaUrlList` 是否真的存在可購票區域，避免拓元場次頁按鈕仍亮著但選區頁「已售完」造成的誤報。
2. **隨機間隔安全巡檢**：預設每 **30～60 秒**隨機間隔檢查一次，並使用 `curl_cffi` 模擬 Chrome TLS 指紋，降低觸發 WAF 封鎖風險。
3. **ntfy Priority 5 緊急推播**：確認選區頁真的有票釋出時，立即以 ntfy JSON API 發送最高優先級（Priority 5 / urgent）通知，點擊通知直接跳轉至對應票區的購票頁。
4. **防洗版冷卻與售完再釋出立即通知**：
   - 若同一票種持續維持可購票狀態，預設冷卻 **300 秒**內不會重複洗版。
   - 若票券被搶光（售完）後**再次釋出**，會**忽略冷卻時間立即重新發送緊急通知**。
5. **連續封鎖警告與恢復通知**：連續 3 次遭遇 HTTP 403／429、WAF 驗證頁或解析異常時，自動推播警告提醒更新 Cookie；恢復正常後自動發送恢復通知。
6. **NAS Cookie 免重啟熱重載**：直接於 NAS 檔案總管（File Station / SMB）覆蓋更新 `cookies.txt`，容器將於下一次巡檢自動熱重載新 Cookie，**無需重啟容器**。

---

## 🚀 部署方式一：Synology / QNAP NAS 透過 Docker Compose 部署（最推薦）

> 與 [`Johntsai0320/novel`](https://github.com/Johntsai0320/novel) 相同之 NAS Docker Compose 部署流程。

1. 在 NAS 上下載本專案（或透過 Synology **Container Manager → 專案** 建立）：
   ```bash
   git clone https://github.com/Johntsai0320/Megaport-Ticket-Monitor-Script.git
   cd Megaport-Ticket-Monitor-Script
   ```
2. 建立環境變數檔 `.env`（由範本複製）並設定專屬的 `NTFY_TOPIC`：
   ```bash
   cp .env.example .env
   # 編輯 .env，將 NTFY_TOPIC 改為不易被猜到的專屬主題名稱（並在手機 ntfy App 訂閱相同主題）
   ```
3. 將瀏覽器匯出的拓元 **Netscape HTTP Cookie File** 存為 `config/cookies.txt`（此檔已加入 `.gitignore`，不會上傳至 GitHub）：
   ```bash
   cp config/cookies.txt.example config/cookies.txt
   # 將真實 Netscape cookies 貼入 config/cookies.txt
   ```
4. 啟動背景常駐容器：
   ```bash
   docker compose up -d --build
   ```
5. 查看即時巡檢日誌或測試推播：
   ```bash
   docker compose logs -f
   # 單獨測試 Priority 5 推播是否正常：
   docker compose exec megaport-monitor python monitor.py --test-notify
   ```

---

## 🚀 部署方式二：Synology Container Manager 匯入 `synology-docker-config.json`（免 SSH／免手動 Build）

> 與 [`Johntsai0320/novel`](https://github.com/Johntsai0320/novel) 相同之 Synology JSON 一鍵匯入方式，容器啟動時自動從 GitHub 拉取最新程式碼並啟動。

1. 在 Synology File Station 建立資料夾 `/docker/megaport-monitor/config`，並將您的 Netscape Cookie 檔案放進去命名為 `cookies.txt`（即 `/docker/megaport-monitor/config/cookies.txt`）。
2. 下載本儲存庫的 [`synology-docker-config.json`](./synology-docker-config.json)。
3. 開啟 Synology **Container Manager**：
   - 先於 **映像檔** 下載 `python:3.12-slim`（或匯入時自動拉取）。
   - 進入 **容器 → 設定 → 匯入設定**，選擇 `synology-docker-config.json`。
4. **務必修改環境變數**：將 `NTFY_TOPIC` 由 `CHANGE_ME_TO_YOUR_SECRET_TOPIC` 改為您在手機 ntfy App 訂閱的專屬主題名稱。
5. 啟動容器，並在容器「日誌」分頁確認啟動成功與場次解析結果！

> **日後更新程式碼**：只需在 Container Manager 中點擊「重新啟動」容器，即會自動 `git pull` 最新版本。  
> **日後更新 Cookie**：只需覆蓋 NAS 上的 `/docker/megaport-monitor/config/cookies.txt`，免重啟容器即可自動生效。

---

## 🚀 部署方式三：本機或 NAS 直接以 Python 執行

```bash
git clone https://github.com/Johntsai0320/Megaport-Ticket-Monitor-Script.git
cd Megaport-Ticket-Monitor-Script
pip install -r requirements.txt

cp .env.example .env
# 編輯 .env 設定 NTFY_TOPIC，並將 Cookie 存為 config/cookies.txt

# 1. 測試 ntfy Priority 5 推播
python3 monitor.py --test-notify

# 2. 測試單次抓取與解析（不推播）
python3 monitor.py --once --dry-run

# 3. 正式啟動持續監控
python3 monitor.py
```

---

## ⚙️ 環境變數說明

| 變數名稱 | 預設值 | 說明 |
| --- | --- | --- |
| `NTFY_TOPIC` | *(必填)* | ntfy.sh 推播主題名稱（建議取隨機難猜名稱） |
| `NTFY_SERVER` | `https://ntfy.sh` | ntfy 伺服器網址（支援自架 ntfy） |
| `NTFY_TOKEN` | *(選填)* | 自架／私密 ntfy Bearer Token |
| `NTFY_USERNAME` / `NTFY_PASSWORD` | *(選填)* | 自架／私密 ntfy Basic Auth 帳密 |
| `ENABLE_DISABILITY_MONITOR` | `true` | 是否啟用身心障礙票券監控 |
| `TARGET_URL` | `https://tixcraft.com/activity/game/27_megaport_d` | 身心障礙票券場次即時狀態頁網址 |
| `ENABLE_GENERAL_MONITOR` | `true` | 是否啟用一般票券 3/21 單日票監控 |
| `GENERAL_TARGET_URL` | `https://tixcraft.com/activity/game/27_megaport` | 一般票券場次即時狀態頁網址 |
| `GENERAL_AREA_URL` | `https://tixcraft.com/ticket/area/27_megaport/24353` | 一般票券 3/21 單日票指定選區頁網址 |
| `CHECK_AREA_PAGE` | `true` | 場次頁顯示「立即訂購」時自動進入選區頁驗證真實庫存 |
| `COOKIE_FILE` | `/config/cookies.txt` | Netscape 格式 Cookie 檔路徑（支援熱重載） |
| `TIXCRAFT_COOKIE` | *(選填)* | 直接以單行字串提供 Cookie（備用方案） |
| `CHECK_INTERVAL_MIN` | `30` | 巡檢最短間隔（秒） |
| `CHECK_INTERVAL_MAX` | `60` | 巡檢最長間隔（秒） |
| `NOTIFY_COOLDOWN_SECONDS` | `300` | 持續有票時的防洗版冷卻時間（秒） |
| `BLOCK_ALERT_THRESHOLD` | `3` | 連續封鎖／異常幾次後發送警告推播 |
| `BLOCK_ALERT_COOLDOWN_SECONDS` | `1800` | 封鎖警告再次發送的冷卻時間（秒） |
| `NOTIFY_ON_STARTUP` | `true` | 容器啟動時發送一則確認通知 |
| `DEBUG_LOG_ALL_ROWS` | `false` | 是否每次巡檢皆印出所有場次列（預設僅於首次及狀態變動時印出） |

---

## 🔒 安全提醒

- 本儲存庫為公開專案，**請勿將包含真實 `TIXUISID`、`eps_sid`、`tmpt` 的 `cookies.txt` 或含真實主題的 `.env` 提交至 Git**（已於 `.gitignore` 與 CI 自動防護）。
- 若收到連續封鎖警告，代表 `tmpt` / `eps_sid` / `TIXUISID` 可能已過期，請重新在瀏覽器開啟拓元頁面後匯出最新 `cookies.txt` 覆蓋 NAS 上的檔案即可。
