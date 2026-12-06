# -*- coding: utf-8 -*-
"""
Telegram 新聞 Bot（管理員審批訂閱＋個人關鍵字置頂＋多線程加速版）

Railway 環境變數：
- BOT_TOKEN：Telegram Bot Token
- ADMIN_ID（或 ADMIN_CHAT_ID）：管理員的 Telegram numeric chat ID
- DATA_DIR：建議設為 /app/data，並把 Railway Volume 掛載到 /app/data
- HKET_WORKER_URL：經濟日報 Cloudflare Worker 網址（含 key，取代原有 TOPick）
- HKET_SOURCE_LABEL：（選填）經濟日報顯示名稱，預設為「📜 經濟日報」
- FEEDS_SHEET_CSV_URL：（選填）Google Sheets CSV／分享連結，設定後將定期熱更新新聞來源（免重啟）
- SHEET_SYNC_INTERVAL：（選填，預設 300）Google Sheets 同步間隔秒數（最少 60 秒）
- GROUP_SOURCES_CONFIG / PRIORITY_SOURCES_CONFIG：（選填）私密覆蓋新聞來源清單
- SKIP_INITIAL_FLOOD：（選填，預設 true）冷啟動或新增來源時首輪靜默記為已讀，防止舊聞洗版
"""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import quote

import feedparser
import pytz
import requests
from requests.adapters import HTTPAdapter


# ================== 0. 系統與日誌優化 ==================
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

HK_TZ = pytz.timezone("Asia/Hong_Kong")


class HKTimeFormatter(logging.Formatter):
    """使用香港時間輸出日誌。"""

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, HK_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


def setup_logging() -> logging.Logger:
    log = logging.getLogger("news_bot")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    log.propagate = False

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(HKTimeFormatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(handler)
    return log


logger = setup_logging()

_THREAD_LOCAL = threading.local()


def get_http_session() -> requests.Session:
    """為每個線程建立獨立的 requests.Session，避免多線程共用 cookie jar 風險。"""
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=15, pool_maxsize=15)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _THREAD_LOCAL.session = session
    return session


# ================== 1. 基本設定 ==================
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()

_raw_ids = os.environ.get("CHAT_IDS", "").strip()
INITIAL_CHAT_IDS = []
if _raw_ids:
    INITIAL_CHAT_IDS = [cid.strip() for cid in _raw_ids.split(",") if cid.strip()]
elif os.environ.get("CHAT_ID"):
    INITIAL_CHAT_IDS.append(os.environ.get("CHAT_ID", "").strip())
INITIAL_CHAT_IDS = list(dict.fromkeys(cid for cid in INITIAL_CHAT_IDS if cid))

ADMIN_ID = (
    os.environ.get("ADMIN_ID")
    or os.environ.get("ADMIN_CHAT_ID")
    or ""
).strip()

if not ADMIN_ID and INITIAL_CHAT_IDS:
    ADMIN_ID = INITIAL_CHAT_IDS[0]

ADMIN_CHAT_ID = ADMIN_ID

RAW_DATA_DIR_ENV = os.environ.get("DATA_DIR")
DATA_DIR = (RAW_DATA_DIR_ENV or ".").strip()
os.makedirs(DATA_DIR, exist_ok=True)

STATE_FILE = os.path.join(DATA_DIR, "subscriber_state.json")
SENT_FILE = os.path.join(DATA_DIR, "sent_urls_per_chat.json")

MAX_SENT_CACHE_PER_SOURCE = 400
MAX_LEGACY_SENT_CACHE = 3000
MAX_GLOBAL_SEEN_PER_SOURCE = 1000

TELEGRAM_POLL_INTERVAL = 3
TELEGRAM_LONG_POLL_TIMEOUT = 20
PRIORITY_NEWS_INTERVAL = 60
GROUPED_NEWS_INTERVAL = 360
STALE_FEED_SECONDS = 48 * 3600

HKET_WORKER_URL = (os.environ.get("HKET_WORKER_URL") or "").strip()
HKET_SOURCE_LABEL = (os.environ.get("HKET_SOURCE_LABEL") or "📜 經濟日報").strip()
FEEDS_SHEET_CSV_URL = (os.environ.get("FEEDS_SHEET_CSV_URL") or "").strip()
try:
    SHEET_SYNC_INTERVAL = max(60, int(os.environ.get("SHEET_SYNC_INTERVAL") or 300))
except ValueError:
    SHEET_SYNC_INTERVAL = 300
SKIP_INITIAL_FLOOD = (
    os.environ.get("SKIP_INITIAL_FLOOD") or "true"
).strip().lower() not in ("0", "false", "no")


def normalize_google_sheet_csv_url(url: str) -> str:
    """將 Google Sheets 一般分享連結或 pubhtml 連結自動轉為 CSV 下載連結。"""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    if "output=csv" in cleaned or "format=csv" in cleaned:
        return cleaned
    if "/pubhtml" in cleaned:
        converted = cleaned.replace("/pubhtml", "/pub")
        sep = "&" if "?" in converted else "?"
        return f"{converted}{sep}output=csv"
    match = re.search(r"https?://docs\.google\.com/spreadsheets/d/([a-zA-Z0-9_-]+)", cleaned)
    if match and "/d/e/" not in cleaned:
        sheet_id = match.group(1)
        gid_match = re.search(r"[?&#]gid=(\d+)", cleaned)
        gid = gid_match.group(1) if gid_match else "0"
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
    return cleaned


def _resolve_source_url(label: str, raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    if url.lower().startswith("env:"):
        env_name = url[4:].strip()
        env_val = (os.environ.get(env_name) or "").strip()
        if not env_val:
            logger.warning("來源 %s 指定的環境變數 %s 未設定或為空，已略過。", label, env_name)
            return ""
        url = env_val
    if not (url.startswith("http://") or url.startswith("https://")):
        return ""
    return url


def parse_feeds_csv(
    csv_text: str,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], dict[str, int]]:
    """
    解析 Google Sheets 匯出的 CSV：
    欄位順序：type (priority/group), label, url, enabled (TRUE/FALSE), threshold (選填錯誤閾值)
    亦兼容 2 欄格式（label, url，預設視為 group）。
    """
    priority_list: list[tuple[str, str]] = []
    group_list: list[tuple[str, str]] = []
    thresholds: dict[str, int] = {}
    seen_priority: set[str] = set()
    seen_group: set[str] = set()

    header_checked = False
    reader = csv.reader(io.StringIO(csv_text or ""))
    for row in reader:
        cells = [cell.strip() for cell in row]
        if not cells or all(not c for c in cells):
            continue
        if cells[0].startswith("#"):
            continue

        col0 = cells[0] if len(cells) > 0 else ""
        col1 = cells[1] if len(cells) > 1 else ""
        col2 = cells[2] if len(cells) > 2 else ""
        col3 = cells[3] if len(cells) > 3 else ""
        col4 = cells[4] if len(cells) > 4 else ""

        if not header_checked:
            header_checked = True
            if (
                col0.lower() in ("type", "類型", "類別", "category", "分組")
                or col1.lower() in ("name", "名稱", "媒體", "媒體名稱", "label", "source")
                or col2.lower() in ("url", "網址", "rss", "link")
            ):
                continue

        # 兼容 2 欄格式（名稱, 網址）
        if not col2 and (col1.startswith("http") or col1.lower().startswith("env:")):
            feed_type = "group"
            label = col0
            raw_url = col1
            enabled_raw = ""
            threshold_raw = ""
        else:
            feed_type = col0.lower()
            label = col1
            raw_url = col2
            enabled_raw = col3
            threshold_raw = col4

        if enabled_raw.lower() in ("false", "0", "no", "off", "n", "停用", "關閉"):
            continue

        if not label or not raw_url:
            continue

        resolved_url = _resolve_source_url(label, raw_url)
        if not resolved_url:
            continue

        if threshold_raw:
            try:
                th_val = int(threshold_raw)
                if th_val > 0:
                    thresholds[label] = th_val
            except ValueError:
                pass

        if feed_type in ("priority", "即時", "即時新聞"):
            if label not in seen_priority:
                seen_priority.add(label)
                priority_list.append((label, resolved_url))
        else:
            if label not in seen_group:
                seen_group.add(label)
                group_list.append((label, resolved_url))

    return priority_list, group_list, thresholds


def parse_sources_env(raw_value: str) -> list[tuple[str, str]]:
    """
    從環境變數解析新聞來源清單，支援兩種格式：
    1. JSON 陣列：[["媒體名稱", "網址"], ...]
    2. 逐行設定：每行「媒體名稱|網址」（支援 # 註解）
    網址若為 env:環境變數名（例如 env:HKET_WORKER_URL），會自動讀取對應環境變數。
    """
    raw = (raw_value or "").strip()
    if not raw:
        return []

    pairs: list[tuple[str, str]] = []
    if raw.lstrip().startswith("["):
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                for item in loaded:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        pairs.append((str(item[0]).strip(), str(item[1]).strip()))
        except Exception as exc:
            logger.warning("解析來源設定 JSON 失敗（%s），將改用預設來源。", type(exc).__name__)
            return []
    else:
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "|" not in stripped:
                continue
            label, url = stripped.split("|", 1)
            pairs.append((label.strip(), url.strip()))

    resolved_sources: list[tuple[str, str]] = []
    for label, url in pairs:
        if not label or not url:
            continue
        resolved = _resolve_source_url(label, url)
        if resolved:
            resolved_sources.append((label, resolved))

    return resolved_sources


# 預設新聞來源設定（使用 HKET_WORKER_URL 取代原本的 📜 TOPick，其餘來源維持不變）
DEFAULT_PRIORITY_SOURCES = [
    ("🏛 新聞稿", "https://www.info.gov.hk/gia/rss/general_zh.xml"),
    ("📻 RTHK 電台", "https://rthk.hk/rthk/news/rss/c_expressnews_clocal.xml"),
]

DEFAULT_GROUP_SOURCES = [
    ("💡 On.cc", "https://politepaul.com/fd/cTsVfG4sKP6c.xml"),
    ("📰 HK01", "https://web-data.api.hk01.com/v2/feed/category/0"),
    ("📰 HK01突發", "https://web-data.api.hk01.com/v2/feed/category/6?limit=20&bucketId=00000"),
    ("🐯 星島", "https://www.stheadline.com/rss"),
    ("📝 明報", "https://politepaul.com/fd/irsr7msXsno4.xml"),
    ("🐯 nowTV", "https://politepaul.com/fd/Lk7D530mgplN.xml"),
    ("🐯 Now新聞 (官方)", "https://newsapi1.now.com/pccw-news-api/api/getNewsList?category=119&pageSize=200&pageNo=1"),
    ("🐯 TVB", "https://politepaul.com/fd/BTyYcpixBubP.xml"),
    ("📺 有線新聞", "https://politepaul.com/fd/7vsPHGi1tzC9.xml"),
    ("📜 信報", "https://politepaul.com/fd/tBTzOcfkQWzF.xml"),
    ("📜 商報評論", "https://politepaul.com/fd/GO5FgkDR2gmP.xml"),
    ("🍊 橙新聞即時", "https://politepaul.com/fd/KZGhqIiTnOCq.xml"),
    ("🍊 橙新聞專欄", "https://politepaul.com/fd/8fzf6zRfoy6H.xml"),
    ("📜 文匯即時", "https://politepaul.com/fd/C499xnjIBdRm.xml"),
]
if HKET_WORKER_URL:
    DEFAULT_GROUP_SOURCES.append((HKET_SOURCE_LABEL, HKET_WORKER_URL))
DEFAULT_GROUP_SOURCES.extend([
    ("🔵 點新聞即時", "https://politepaul.com/fd/xbfGvXWovqfk.xml"),
    ("🔵 點新聞評論", "https://politepaul.com/fd/59PndwU1mb82.xml"),
    ("🔵 文匯評論", "https://politepaul.com/fd/6oljXv2E75Pp.xml"),
    (
        "🔵 商台即時",
        "https://www.881903.com/api/news/section/morelist?news_column_id=11&limit=20",
    ),
])

PRIORITY_SOURCES = (
    parse_sources_env(os.environ.get("PRIORITY_SOURCES_CONFIG", ""))
    or DEFAULT_PRIORITY_SOURCES
)
GROUP_SOURCES = (
    parse_sources_env(os.environ.get("GROUP_SOURCES_CONFIG", ""))
    or DEFAULT_GROUP_SOURCES
)

# 健康監控追蹤器
FEED_ERRORS = {}
DEFAULT_ALERT_THRESHOLD = 10
CUSTOM_THRESHOLDS = {
    "📜 商報評論": 50,
    "🔵 點新聞評論": 30,
    "🔵 文匯評論": 30,
    "📝 明報": 15,
}

STATE_LOCK = threading.RLock()
FEED_LOCK = threading.Lock()
STOP_EVENT = threading.Event()

FEED_STATS = {}
DYNAMIC_THRESHOLDS: dict[str, int] = {}
SEEN_GLOBAL_BY_SOURCE = {}
PENDING_SILENT_SEED_SOURCES: set[str] = set()


def get_priority_sources() -> list[tuple[str, str]]:
    with FEED_LOCK:
        return list(PRIORITY_SOURCES)


def get_group_sources() -> list[tuple[str, str]]:
    with FEED_LOCK:
        return list(GROUP_SOURCES)


def get_alert_threshold(label: str) -> int:
    with FEED_LOCK:
        if label in DYNAMIC_THRESHOLDS:
            return DYNAMIC_THRESHOLDS[label]
    return CUSTOM_THRESHOLDS.get(label, DEFAULT_ALERT_THRESHOLD)


USER_COMMANDS = [
    {"command": "menu", "description": "顯示所有可用指令"},
    {"command": "add_kw", "description": "新增關鍵字（支援空白或逗號分隔詞組）"},
    {"command": "del_kw", "description": "刪除關鍵字（例：/del_kw 禁毒）"},
    {"command": "my_kw", "description": "查看我的關鍵字清單"},
    {"command": "clear_kw", "description": "清空我的所有關鍵字"},
    {"command": "pause", "description": "暫停接收新聞推送（保留關鍵字）"},
    {"command": "resume", "description": "恢復接收新聞推送"},
    {"command": "subscribe", "description": "申請訂閱新聞快訊"},
    {"command": "status", "description": "查看訂閱狀態"},
    {"command": "unsubscribe", "description": "取消新聞訂閱"},
]

ADMIN_COMMANDS = USER_COMMANDS + [
    {"command": "subscribers", "description": "[管理員] 查看已批准訂閱者"},
    {"command": "pending", "description": "[管理員] 查看待審批申請"},
    {"command": "approve", "description": "[管理員] 批准訂閱 (/approve ID)"},
    {"command": "reject", "description": "[管理員] 拒絕申請 (/reject ID)"},
    {"command": "remove", "description": "[管理員] 移除訂閱者 (/remove ID)"},
    {"command": "health", "description": "[管理員] 查看各新聞來源健康狀態"},
    {"command": "reload_feeds", "description": "[管理員] 從 Google Sheets 重新載入來源"},
    {"command": "clear_history", "description": "[管理員] 清空已發送新聞紀錄"},
]


# ================== 2. 通用工具函數 ==================
def html_escape_text(value: str) -> str:
    if not value:
        return ""
    value = html.unescape(str(value))
    return html.escape(value, quote=True)


def html_escape_attr(value: str) -> str:
    """僅在輸出至 HTML 屬性（如 href）時進行跳脫，避免污染去重 URL。"""
    if not value:
        return ""
    return html.escape(str(value), quote=True)


def clean_title_simple(value: str) -> str:
    if not value:
        return ""
    value = re.sub(r"<[^>]+>", "", str(value))
    value = html.unescape(value)
    value = re.sub(r"\s*\d+(分鐘|小時|天)前.*", "", value)
    value = value.replace("分享", "")
    value = re.sub(r"\d{4}-\d{2}-\d{2}", "", value)
    value = re.sub(r"\s*\d{1,2}:\d{2}$", "", value.strip())
    return value.strip()


def clean_url(url: str) -> str:
    """正規化並百分號編碼 URL（保留 # anchor，不做 HTML 跳脫）。"""
    if not url:
        return ""
    url = url.strip()
    if "hkej.com" in url:
        url = url.replace("m.hkej.com", "www.hkej.com").replace("++", "")
    return quote(url, safe=":/%?=&+#;,@!$'()*~-._")


def get_unique_id(title: str, url: str, pub_time: str) -> str:
    """標題、URL 與發佈時間合併的防重複憑證。"""
    return f"{title}|{url}|{pub_time}"


def utc_timestamp() -> int:
    return int(time.time())


def hk_time_str(ts: int | float | None = None) -> str:
    if ts is None:
        return datetime.now(HK_TZ).strftime("%m/%d %H:%M")
    return datetime.fromtimestamp(ts, HK_TZ).strftime("%m/%d %H:%M")


def display_name_from_user(user: dict) -> str:
    first_name = str(user.get("first_name", "")).strip()
    last_name = str(user.get("last_name", "")).strip()
    full_name = " ".join(part for part in (first_name, last_name) if part).strip()
    return full_name or "未提供名稱"


def normalize_chat_id(value) -> str:
    return str(value).strip()


# ================== 3. 訂閱、關鍵字與發送紀錄持久化 ==================
def default_state() -> dict:
    return {
        "subscribers": {},
        "pending": {},
        "last_update_id": 0,
    }


def load_state() -> dict:
    state = default_state()
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as file:
                loaded = json.load(file)
            if isinstance(loaded, dict):
                state["subscribers"] = loaded.get("subscribers", {}) or {}
                state["pending"] = loaded.get("pending", {}) or {}
                state["last_update_id"] = int(loaded.get("last_update_id", 0) or 0)
    except Exception as exc:
        logger.warning("讀取訂閱狀態失敗：%s", exc)

    for chat_id in INITIAL_CHAT_IDS:
        state["subscribers"].setdefault(
            normalize_chat_id(chat_id),
            {
                "name": "Railway 初始訂閱者",
                "username": "",
                "approved_at": utc_timestamp(),
                "approved_by": "environment",
                "keywords": [],
                "paused": False,
            },
        )

    # 確保所有既有訂閱者都有 keywords 與 paused 欄位
    for record in state["subscribers"].values():
        if isinstance(record, dict):
            if not isinstance(record.get("keywords"), list):
                record["keywords"] = []
            if not isinstance(record.get("paused"), bool):
                record["paused"] = False

    return state


def save_state() -> None:
    with STATE_LOCK:
        temp_file = f"{STATE_FILE}.tmp"
        try:
            with open(temp_file, "w", encoding="utf-8") as file:
                json.dump(BOT_STATE, file, ensure_ascii=False, indent=2)
            os.replace(temp_file, STATE_FILE)
        except Exception as exc:
            logger.error("儲存訂閱狀態失敗：%s", exc)


def load_sent_map() -> dict:
    """
    載入按來源分區的已發送快取：{chat_id: {source_label: {uid: None}}}。
    自動兼容舊版扁平 list 格式（遷移至 "__legacy__" 區）。
    """
    try:
        if os.path.exists(SENT_FILE):
            with open(SENT_FILE, "r", encoding="utf-8") as file:
                data = json.load(file)
            result = {}
            if not isinstance(data, dict):
                return {}
            for chat_key, value in data.items():
                cid = str(chat_key)
                if isinstance(value, list):
                    result[cid] = {"__legacy__": dict.fromkeys(str(v) for v in value)}
                elif isinstance(value, dict):
                    per_source = {}
                    for src_label, uids in value.items():
                        if isinstance(uids, list):
                            per_source[str(src_label)] = dict.fromkeys(str(v) for v in uids)
                    result[cid] = per_source
            return result
    except Exception as exc:
        logger.warning("讀取新聞發送紀錄失敗：%s", exc)
    return {}


def save_sent_map(sent_map: dict) -> None:
    with STATE_LOCK:
        temp_file = f"{SENT_FILE}.tmp"
        try:
            serializable = {}
            for chat_key, sources_dict in sent_map.items():
                if not isinstance(sources_dict, dict):
                    continue
                chat_serializable = {}
                for src_label, values in sources_dict.items():
                    if not isinstance(values, dict):
                        continue
                    limit = (
                        MAX_LEGACY_SENT_CACHE
                        if src_label == "__legacy__"
                        else MAX_SENT_CACHE_PER_SOURCE
                    )
                    value_list = list(values.keys())
                    if len(value_list) > limit:
                        value_list = value_list[-limit:]
                        sources_dict[src_label] = dict.fromkeys(value_list)
                    chat_serializable[str(src_label)] = value_list
                serializable[str(chat_key)] = chat_serializable

            with open(temp_file, "w", encoding="utf-8") as file:
                json.dump(serializable, file, ensure_ascii=False)
            os.replace(temp_file, SENT_FILE)
        except Exception as exc:
            logger.error("儲存新聞發送紀錄失敗：%s", exc)


def ensure_chat_key(sent_map: dict, chat_id: str) -> None:
    if chat_id not in sent_map or not isinstance(sent_map[chat_id], dict):
        sent_map[chat_id] = {}


def is_item_sent(
    chat_sent: dict,
    source_label: str,
    title: str,
    link: str,
    pub_time: str,
) -> bool:
    uid = get_unique_id(title, link, pub_time)
    if uid in chat_sent.get(source_label, {}):
        return True
    legacy = chat_sent.get("__legacy__")
    if legacy:
        if uid in legacy:
            return True
        legacy_escaped_uid = get_unique_id(title, html_escape_attr(link), pub_time)
        if legacy_escaped_uid in legacy:
            return True
    return False


def mark_item_sent(chat_id: str, source_label: str, uid: str) -> None:
    ensure_chat_key(SENT_MAP, chat_id)
    source_map = SENT_MAP[chat_id].setdefault(source_label, {})
    source_map[uid] = None


def snapshot_reference_sent_history() -> dict:
    """取得參考的已發送紀錄快照（優先管理員，其次合併現有用戶），用於新批准或恢復推送時防止洗版。"""
    with STATE_LOCK:
        admin_history = SENT_MAP.get(ADMIN_CHAT_ID)
        if isinstance(admin_history, dict) and admin_history:
            return {
                src: dict(ids)
                for src, ids in admin_history.items()
                if isinstance(ids, dict)
            }

        merged = {}
        for sources_dict in SENT_MAP.values():
            if not isinstance(sources_dict, dict):
                continue
            for src, ids in sources_dict.items():
                if not isinstance(ids, dict):
                    continue
                target = merged.setdefault(src, {})
                for uid in ids:
                    target[uid] = None
        return merged


def merge_sent_history(target: dict, source: dict) -> None:
    for src, ids in source.items():
        if not isinstance(ids, dict):
            continue
        dst = target.setdefault(src, {})
        for uid in ids:
            dst[uid] = None


def get_approved_chat_ids() -> list[str]:
    with STATE_LOCK:
        return list(BOT_STATE["subscribers"].keys())


def get_active_chat_ids() -> list[str]:
    with STATE_LOCK:
        return [
            cid
            for cid, record in BOT_STATE["subscribers"].items()
            if isinstance(record, dict) and not record.get("paused", False)
        ]


def get_user_keywords(chat_id: str) -> list[str]:
    with STATE_LOCK:
        record = BOT_STATE["subscribers"].get(normalize_chat_id(chat_id), {})
        kws = record.get("keywords", [])
        return list(kws) if isinstance(kws, list) else []


def match_keywords(title: str, keywords: list[str]) -> bool:
    if not title or not keywords:
        return False
    title_lower = title.lower()
    return any(kw.lower() in title_lower for kw in keywords if kw)


def seed_global_seen_from_sent_map() -> None:
    with STATE_LOCK:
        snapshot = {
            src: list(ids.keys())
            for chat_sources in SENT_MAP.values()
            if isinstance(chat_sources, dict)
            for src, ids in chat_sources.items()
            if isinstance(ids, dict) and src != "__legacy__"
        }
    with FEED_LOCK:
        for src, uids in snapshot.items():
            seen = SEEN_GLOBAL_BY_SOURCE.setdefault(src, {})
            for uid in uids[-MAX_GLOBAL_SEEN_PER_SOURCE:]:
                seen[uid] = None
            if len(seen) > MAX_GLOBAL_SEEN_PER_SOURCE:
                trimmed = list(seen.keys())[-MAX_GLOBAL_SEEN_PER_SOURCE:]
                SEEN_GLOBAL_BY_SOURCE[src] = dict.fromkeys(trimmed)


def init_silent_seed_sources(had_sent_file: bool | None = None) -> None:
    """
    冷啟動或新增未曾記錄的來源時，先標記為「首輪靜默已讀」，避免重啟或加新來源後舊聞洗版。
    """
    if had_sent_file is None:
        had_sent_file = HAD_SENT_FILE_AT_STARTUP

    all_labels = [lbl for lbl, _ in get_priority_sources() + get_group_sources()]

    with STATE_LOCK:
        PENDING_SILENT_SEED_SOURCES.clear()
        if not SKIP_INITIAL_FLOOD:
            return

        if not had_sent_file or not SENT_MAP:
            PENDING_SILENT_SEED_SOURCES.update(all_labels)
            return

        known_sources = {
            src
            for chat_sources in SENT_MAP.values()
            if isinstance(chat_sources, dict)
            for src in chat_sources.keys()
            if src != "__legacy__"
        }
        has_legacy = any(
            isinstance(chat_sources, dict) and "__legacy__" in chat_sources
            for chat_sources in SENT_MAP.values()
        )

        if not has_legacy:
            for lbl in all_labels:
                if lbl not in known_sources:
                    PENDING_SILENT_SEED_SOURCES.add(lbl)
        else:
            if HKET_WORKER_URL and HKET_SOURCE_LABEL not in known_sources:
                PENDING_SILENT_SEED_SOURCES.add(HKET_SOURCE_LABEL)


def consume_silent_seed(label: str, items: list[tuple[str, str, str]]) -> bool:
    """若來源處於首輪防洗版佇列，將現有新聞靜默寫入已讀並跳過本輪推送。"""
    if not items:
        return False

    with STATE_LOCK:
        if label not in PENDING_SILENT_SEED_SOURCES:
            return False
        PENDING_SILENT_SEED_SOURCES.discard(label)
        sub_ids = list(BOT_STATE["subscribers"].keys())
        for cid in sub_ids:
            for title, link, pub_time in items:
                mark_item_sent(cid, label, get_unique_id(title, link, pub_time))
        if sub_ids:
            save_sent_map(SENT_MAP)

    logger.info(
        "冷啟動／新來源防洗版：已將 %s 現有 %s 條新聞靜默標記為已讀，下一輪起僅推送新文章。",
        label,
        len(items),
    )
    return True


HAD_SENT_FILE_AT_STARTUP = os.path.exists(SENT_FILE)
BOT_STATE = load_state()
SENT_MAP = load_sent_map()
save_state()
seed_global_seen_from_sent_map()
init_silent_seed_sources(HAD_SENT_FILE_AT_STARTUP)


# ================== 4. Telegram API ==================
def telegram_api_request(
    method: str,
    payload: dict | None = None,
    timeout: int = 20,
) -> tuple[bool, object, int, str]:
    """呼叫 Telegram Bot API，回傳 (ok, result, error_code, description)，支援 429 自動退避重試。"""
    if not BOT_TOKEN:
        logger.error("尚未設定 BOT_TOKEN")
        return False, None, 0, "BOT_TOKEN not configured"

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    session = get_http_session()

    for attempt in range(3):
        try:
            response = session.post(url, data=payload or {}, timeout=timeout)
            try:
                result = response.json()
            except ValueError:
                result = {}

            if response.status_code == 200 and result.get("ok"):
                return True, result.get("result"), 200, ""

            error_code = int(result.get("error_code", response.status_code) or response.status_code)
            description = str(result.get("description", "") or response.text)

            if error_code == 429 and attempt < 2:
                retry_after = int(
                    (result.get("parameters") or {}).get("retry_after", 3) or 3
                )
                wait_seconds = max(1, min(retry_after + 1, 30))
                logger.warning(
                    "Telegram API %s 觸發限流 (429)，等待 %s 秒後重試。",
                    method,
                    wait_seconds,
                )
                if STOP_EVENT.wait(wait_seconds):
                    return False, None, 429, "stopped during retry wait"
                continue

            logger.error(
                "Telegram API %s 失敗：HTTP %s, code=%s, %s",
                method,
                response.status_code,
                error_code,
                description,
            )
            return False, None, error_code, description
        except Exception as exc:
            logger.error("Telegram API %s 例外：%s", method, exc)
            return False, None, 0, str(exc)

    return False, None, 429, "rate limit retries exhausted"


def telegram_api(method: str, payload: dict | None = None, timeout: int = 20):
    ok, result, _, _ = telegram_api_request(method, payload, timeout=timeout)
    return result if ok else None


def send_message_with_status(
    chat_id: str,
    html_text: str,
    disable_preview: bool = False,
    reply_markup: dict | None = None,
) -> str:
    """發送訊息並回傳狀態：'ok'、'blocked'（403 封鎖／停用）或 'error'。"""
    payload = {
        "chat_id": normalize_chat_id(chat_id),
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true" if disable_preview else "false",
    }
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)

    ok, _, error_code, _ = telegram_api_request("sendMessage", payload)
    if ok:
        return "ok"
    if error_code == 403:
        return "blocked"
    return "error"


def send_message_to(
    chat_id: str,
    html_text: str,
    disable_preview: bool = False,
    reply_markup: dict | None = None,
) -> bool:
    return (
        send_message_with_status(
            chat_id,
            html_text,
            disable_preview=disable_preview,
            reply_markup=reply_markup,
        )
        == "ok"
    )


def handle_blocked_subscriber(chat_id: str) -> None:
    """用戶封鎖或停用 Bot（403）時自動暫停推送並通知管理員。"""
    cid = normalize_chat_id(chat_id)
    user_name = "未知用戶"
    should_notify = False

    with STATE_LOCK:
        record = BOT_STATE["subscribers"].get(cid)
        if isinstance(record, dict):
            user_name = str(record.get("name", "未提供名稱"))
            if not record.get("blocked", False) or not record.get("paused", False):
                record["paused"] = True
                record["blocked"] = True
                record["blocked_at"] = utc_timestamp()
                save_state()
                should_notify = True

    if should_notify:
        logger.warning("用戶 %s (%s) 已封鎖 Bot，已自動暫停推送。", cid, user_name)
        if ADMIN_CHAT_ID and cid != ADMIN_CHAT_ID:
            send_message_to(
                ADMIN_CHAT_ID,
                "⚠️ <b>用戶已封鎖或停用 Bot（HTTP 403）</b>\n\n"
                f"姓名：{html_escape_text(user_name)}\n"
                f"Chat ID：<code>{html_escape_text(cid)}</code>\n"
                f"已自動將該用戶設為暫停推送，如需徹底移除請使用：<code>/remove {html_escape_text(cid)}</code>",
            )


def answer_callback_query(callback_query_id: str, text: str = "") -> None:
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    telegram_api("answerCallbackQuery", payload)


def edit_admin_decision_message(
    admin_chat_id: str,
    message_id: int,
    html_text: str,
) -> None:
    telegram_api(
        "editMessageText",
        {
            "chat_id": admin_chat_id,
            "message_id": message_id,
            "text": html_text,
            "parse_mode": "HTML",
        },
    )


def ensure_long_polling_mode() -> None:
    """如曾設定 webhook，先移除，否則 getUpdates 不會運作。"""
    telegram_api("deleteWebhook", {"drop_pending_updates": "false"})


def sync_chat_commands(chat_id: str, is_admin_user: bool = False) -> None:
    """針對指定私人對話同步指令選單，促使 Telegram 用戶端即時更新。"""
    cid = normalize_chat_id(chat_id)
    if not cid:
        return
    try:
        numeric_id = int(cid)
    except ValueError:
        return

    commands = ADMIN_COMMANDS if is_admin_user else USER_COMMANDS
    scope = {"type": "chat", "chat_id": numeric_id}
    telegram_api(
        "setMyCommands",
        {
            "commands": json.dumps(commands, ensure_ascii=False),
            "scope": json.dumps(scope),
        },
    )


def register_bot_commands() -> None:
    """
    自動向 Telegram 註冊目前生效的指令選單：
    1. 清除舊有 default / all_private_chats 快取選單
    2. 同時設定 default 與 all_private_chats 為一般用戶最新選單
    3. 強制開啟 commands 選單按鈕
    4. 為管理員與現有已批准訂閱者個別同步 chat scope，確保非管理員用戶端即時看到新功能
    """
    telegram_api("deleteMyCommands", {"scope": json.dumps({"type": "default"})})
    telegram_api("deleteMyCommands", {"scope": json.dumps({"type": "all_private_chats"})})

    telegram_api(
        "setMyCommands",
        {"commands": json.dumps(USER_COMMANDS, ensure_ascii=False)},
    )
    telegram_api(
        "setMyCommands",
        {
            "commands": json.dumps(USER_COMMANDS, ensure_ascii=False),
            "scope": json.dumps({"type": "all_private_chats"}),
        },
    )
    telegram_api(
        "setChatMenuButton",
        {"menu_button": json.dumps({"type": "commands"})},
    )

    if ADMIN_CHAT_ID:
        try:
            sync_chat_commands(ADMIN_CHAT_ID, is_admin_user=True)
        except Exception as exc:
            logger.warning("註冊管理員選單失敗：%s", exc)

    for cid in get_approved_chat_ids():
        if cid == ADMIN_CHAT_ID:
            continue
        try:
            sync_chat_commands(cid, is_admin_user=False)
            time.sleep(0.05)
        except Exception as exc:
            logger.warning("同步用戶 %s 指令選單失敗：%s", cid, exc)


# ================== 5. 訂閱審批與指令邏輯 ==================
def is_admin(user_id) -> bool:
    return bool(ADMIN_CHAT_ID) and normalize_chat_id(user_id) == ADMIN_CHAT_ID


def build_applicant_record(message: dict) -> dict:
    user = message.get("from", {}) or {}
    chat = message.get("chat", {}) or {}
    return {
        "name": display_name_from_user(user),
        "username": str(user.get("username", "") or ""),
        "user_id": normalize_chat_id(user.get("id", "")),
        "chat_type": str(chat.get("type", "")),
        "requested_at": utc_timestamp(),
        "keywords": [],
        "paused": False,
    }


def notify_admin_of_request(chat_id: str, applicant: dict) -> bool:
    if not ADMIN_CHAT_ID:
        logger.error("尚未設定 ADMIN_CHAT_ID，無法通知管理員。")
        return False

    username = applicant.get("username", "")
    username_text = f"@{html_escape_text(username)}" if username else "未設定"
    text = (
        "🔔 <b>新的新聞訂閱申請</b>\n\n"
        f"姓名：<b>{html_escape_text(applicant.get('name', ''))}</b>\n"
        f"Username：{username_text}\n"
        f"Chat ID：<code>{html_escape_text(chat_id)}</code>\n\n"
        "請選擇是否批准："
    )
    keyboard = {
        "inline_keyboard": [[
            {
                "text": "✅ 批准",
                "callback_data": f"approve:{chat_id}",
            },
            {
                "text": "❌ 拒絕",
                "callback_data": f"reject:{chat_id}",
            },
        ]]
    }
    return send_message_to(ADMIN_CHAT_ID, text, reply_markup=keyboard)


def handle_subscribe_request(message: dict) -> None:
    chat = message.get("chat", {}) or {}
    chat_id = normalize_chat_id(chat.get("id", ""))
    chat_type = str(chat.get("type", ""))

    if chat_type != "private":
        send_message_to(
            chat_id,
            "⚠️ 為保障私隱，請在與本 Bot 的私人對話中輸入 /subscribe。",
        )
        return

    with STATE_LOCK:
        if chat_id in BOT_STATE["subscribers"]:
            send_later = "already_approved"
        elif chat_id in BOT_STATE["pending"]:
            send_later = "already_pending"
        else:
            applicant = build_applicant_record(message)
            BOT_STATE["pending"][chat_id] = applicant
            save_state()
            send_later = "notify"

    if send_later == "already_approved":
        send_message_to(chat_id, "✅ 你的新聞訂閱已獲批准，無需再次申請。")
        return
    if send_later == "already_pending":
        send_message_to(chat_id, "⏳ 你的申請仍在等待管理員審批。")
        return

    if notify_admin_of_request(chat_id, applicant):
        send_message_to(
            chat_id,
            "📨 已把你的訂閱申請送交管理員。批准後，Bot 會再通知你。",
        )
    else:
        with STATE_LOCK:
            BOT_STATE["pending"].pop(chat_id, None)
            save_state()
        send_message_to(
            chat_id,
            "❌ 暫時未能送出申請，請稍後再試或聯絡管理員。",
        )


def approve_subscriber(chat_id: str) -> tuple[bool, str]:
    chat_id = normalize_chat_id(chat_id)
    with STATE_LOCK:
        applicant = BOT_STATE["pending"].pop(chat_id, None)

        if chat_id in BOT_STATE["subscribers"]:
            save_state()
            return False, "這位用戶早已獲批准。"

        if not applicant:
            return False, "找不到待審批申請，可能已處理。"

        BOT_STATE["subscribers"][chat_id] = {
            **applicant,
            "approved_at": utc_timestamp(),
            "approved_by": ADMIN_CHAT_ID,
            "keywords": applicant.get("keywords", []),
            "paused": False,
        }
        save_state()

        SENT_MAP[chat_id] = snapshot_reference_sent_history()
        save_sent_map(SENT_MAP)

    sync_chat_commands(chat_id, is_admin_user=is_admin(chat_id))
    sent = send_message_to(
        chat_id,
        "✅ <b>你的新聞訂閱申請已獲批准。</b>\n\n"
        "從現在開始，你會收到新的新聞快訊。\n"
        "輸入 /menu 可查看所有指令（含個人關鍵字設定及暫停／恢復功能）。",
    )
    if not sent:
        logger.warning("已批准 %s，但未能向該用戶發送確認訊息。", chat_id)

    return True, "已批准訂閱。"


def reject_subscriber(chat_id: str) -> tuple[bool, str]:
    chat_id = normalize_chat_id(chat_id)
    with STATE_LOCK:
        applicant = BOT_STATE["pending"].pop(chat_id, None)
        if not applicant:
            return False, "找不到待審批申請，可能已處理。"
        save_state()

    send_message_to(
        chat_id,
        "❌ 你的新聞訂閱申請未獲批准。如有疑問，請聯絡管理員。",
    )
    return True, "已拒絕申請。"


def unsubscribe_chat(chat_id: str) -> bool:
    chat_id = normalize_chat_id(chat_id)
    with STATE_LOCK:
        removed = BOT_STATE["subscribers"].pop(chat_id, None)
        BOT_STATE["pending"].pop(chat_id, None)
        save_state()
        if removed:
            SENT_MAP.pop(chat_id, None)
            save_sent_map(SENT_MAP)
            return True
        return False


def format_subscriber_list() -> str:
    with STATE_LOCK:
        subscribers = list(BOT_STATE["subscribers"].items())
    if not subscribers:
        return "目前沒有已批准訂閱者。"

    lines = [f"👥 <b>已批准訂閱者：{len(subscribers)}</b>"]
    for index, (chat_id, record) in enumerate(subscribers, start=1):
        name = html_escape_text(record.get("name", "未提供名稱"))
        username = record.get("username", "")
        username_text = f" @{html_escape_text(username)}" if username else ""
        tags = []
        if record.get("blocked"):
            tags.append("已封鎖")
        elif record.get("paused"):
            tags.append("已暫停")
        tag_label = " / ".join(tags)
        tag_text = f" [{tag_label}]" if tags else ""
        lines.append(f"{index}. {name}{username_text}{tag_text} — <code>{html_escape_text(chat_id)}</code>")
    return "\n".join(lines)


def format_pending_list() -> str:
    with STATE_LOCK:
        pending = list(BOT_STATE["pending"].items())
    if not pending:
        return "目前沒有待審批申請。"

    lines = [f"⏳ <b>待審批申請：{len(pending)}</b>"]
    for index, (chat_id, record) in enumerate(pending, start=1):
        name = html_escape_text(record.get("name", "未提供名稱"))
        username = record.get("username", "")
        username_text = f" @{html_escape_text(username)}" if username else ""
        lines.append(f"{index}. {name}{username_text} — <code>{html_escape_text(chat_id)}</code>")
    return "\n".join(lines)


def format_health_report() -> str:
    now_ts = time.time()
    with FEED_LOCK:
        priority_snapshot = list(PRIORITY_SOURCES)
        group_snapshot = list(GROUP_SOURCES)
        stats_snapshot = {k: dict(v) for k, v in FEED_STATS.items()}
        dyn_thresholds = dict(DYNAMIC_THRESHOLDS)

    all_groups = [
        ("即時新聞來源", priority_snapshot),
        ("綜合媒體來源", group_snapshot),
    ]

    sections = [f"🩺 <b>新聞來源健康監控（{hk_time_str()}）</b>"]
    for group_title, sources in all_groups:
        lines = [f"\n<b>【{group_title}】</b>"]
        for label, _ in sources:
            stat = stats_snapshot.get(label)
            threshold = dyn_thresholds.get(
                label, CUSTOM_THRESHOLDS.get(label, DEFAULT_ALERT_THRESHOLD)
            )
            if not stat or not stat.get("last_fetch_at"):
                lines.append(f"⚪ <b>{html_escape_text(label)}</b> — 尚未抓取")
                continue

            err_count = int(stat.get("consecutive_errors", 0))
            last_ok = stat.get("last_success_at")
            last_new = stat.get("last_new_item_at")
            stale = bool(last_new and (now_ts - last_new) > STALE_FEED_SECONDS)

            if err_count >= threshold:
                icon = "🔴"
            elif err_count > 0 or stale:
                icon = "🟡"
            else:
                icon = "🟢"

            ok_str = hk_time_str(last_ok) if last_ok else "從未成功"
            new_str = hk_time_str(last_new) if last_new else "尚無紀錄"
            stale_note = "（逾48小時無新文章）" if stale else ""
            lines.append(
                f"{icon} <b>{html_escape_text(label)}</b>｜連錯 {err_count}/{threshold}｜"
                f"最近成功：{ok_str}｜最新文章：{new_str}{stale_note}"
            )
        sections.append("\n".join(lines))

    return "\n".join(sections)


def format_menu_text(is_admin_user: bool) -> str:
    text = (
        "📰 <b>新聞快訊 Bot 指令選單</b>\n\n"
        "<b>【重點關鍵字（個人專屬）】</b>\n"
        "• /add_kw 關鍵字1 關鍵字2 — 新增置頂關注字眼（含空白詞組可用逗號分隔，如：<code>/add_kw Security Bureau, Hong Kong</code>）\n"
        "• /del_kw 關鍵字 — 刪除關鍵字\n"
        "• /my_kw — 查看我的關鍵字清單\n"
        "• /clear_kw — 清空所有關鍵字\n\n"
        "<b>【訂閱與推送控制】</b>\n"
        "• /pause — 暫停接收新聞推送（保留關鍵字設定）\n"
        "• /resume — 恢復接收新聞推送\n"
        "• /subscribe — 申請訂閱新聞\n"
        "• /status — 查看申請／訂閱狀態\n"
        "• /unsubscribe — 取消訂閱\n"
        "• /menu — 顯示此指令選單"
    )
    if is_admin_user:
        text += (
            "\n\n<b>【管理員專用】</b>\n"
            "• /subscribers — 查看已批准訂閱者\n"
            "• /pending — 查看待審批申請\n"
            "• /approve &lt;chat_id&gt; — 手動批准訂閱\n"
            "• /reject &lt;chat_id&gt; — 手動拒絕申請\n"
            "• /remove &lt;chat_id&gt; — 移除訂閱者\n"
            "• /health — 查看各新聞來源健康狀態\n"
            "• /reload_feeds — 從 Google Sheets 重新載入來源\n"
            "• /clear_history — 清空所有已發送新聞紀錄"
        )
    return text


def parse_command(text: str) -> tuple[str, str, list[str]]:
    stripped = text.strip()
    if not stripped:
        return "", "", []
    parts = stripped.split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lower()
    raw_arg = parts[1].strip() if len(parts) > 1 else ""
    args = raw_arg.split() if raw_arg else []
    return command, raw_arg, args


def parse_keywords_arg(raw_arg: str) -> list[str]:
    """
    若輸入包含逗號、頓號、分號或換行，依該分隔符切分（支援如 'Security Bureau, Hong Kong' 含空白詞組）；
    否則維持空白分隔。
    """
    if not raw_arg:
        return []
    if re.search(r"[,，、;；\n]", raw_arg):
        tokens = re.split(r"[,，、;；\n]+", raw_arg)
    else:
        tokens = raw_arg.split()
    return [tok.strip() for tok in tokens if tok and tok.strip()]


def handle_message_update(message: dict) -> None:
    chat = message.get("chat", {}) or {}
    chat_id = normalize_chat_id(chat.get("id", ""))
    chat_type = str(chat.get("type", ""))
    sender = message.get("from", {}) or {}
    sender_id = normalize_chat_id(sender.get("id", ""))
    text = str(message.get("text", "") or "").strip()

    if not chat_id or not text.startswith("/"):
        return

    command, raw_arg, args = parse_command(text)

    if command in ("/start", "/help", "/menu"):
        if chat_type == "private":
            sync_chat_commands(chat_id, is_admin_user=is_admin(sender_id))
        send_message_to(chat_id, format_menu_text(is_admin(sender_id)))
        return

    if command == "/subscribe":
        handle_subscribe_request(message)
        return

    if command == "/status":
        with STATE_LOCK:
            if chat_id in BOT_STATE["subscribers"]:
                record = BOT_STATE["subscribers"][chat_id]
                kw_count = len(record.get("keywords", []) or [])
                if record.get("paused", False):
                    response = (
                        f"⏸️ 你的訂閱目前已<b>暫停推送</b>（保留了 {kw_count} 個關鍵字）。\n"
                        "輸入 /resume 可隨時恢復接收新聞。"
                    )
                else:
                    response = f"✅ 你的訂閱已獲批准並正常推送中（已設 {kw_count} 個關鍵字）。"
            elif chat_id in BOT_STATE["pending"]:
                response = "⏳ 你的申請正在等待管理員審批。"
            else:
                response = "ℹ️ 你尚未申請訂閱。輸入 /subscribe 可以提出申請。"
        send_message_to(chat_id, response)
        return

    if command == "/unsubscribe":
        if unsubscribe_chat(chat_id):
            send_message_to(chat_id, "✅ 你已取消新聞訂閱。")
            if ADMIN_CHAT_ID and chat_id != ADMIN_CHAT_ID:
                name = display_name_from_user(sender)
                send_message_to(
                    ADMIN_CHAT_ID,
                    "ℹ️ <b>用戶已自行取消訂閱</b>\n\n"
                    f"姓名：{html_escape_text(name)}\n"
                    f"Chat ID：<code>{html_escape_text(chat_id)}</code>",
                )
        else:
            send_message_to(chat_id, "ℹ️ 你目前並非已批准訂閱者。")
        return

    if command in ("/pause", "/resume"):
        with STATE_LOCK:
            if chat_id not in BOT_STATE["subscribers"]:
                status_flag = "not_subscriber"
            else:
                record = BOT_STATE["subscribers"][chat_id]
                if command == "/pause":
                    if record.get("paused", False):
                        status_flag = "already_paused"
                    else:
                        record["paused"] = True
                        save_state()
                        status_flag = "paused_ok"
                else:
                    was_paused = bool(record.get("paused", False))
                    was_blocked = bool(record.get("blocked", False))
                    record["paused"] = False
                    record.pop("blocked", None)
                    record.pop("blocked_at", None)
                    save_state()
                    if was_paused or was_blocked:
                        ensure_chat_key(SENT_MAP, chat_id)
                        merge_sent_history(SENT_MAP[chat_id], snapshot_reference_sent_history())
                        save_sent_map(SENT_MAP)
                        status_flag = "resumed_ok"
                    else:
                        status_flag = "already_active"

        if status_flag == "not_subscriber":
            send_message_to(chat_id, "⛔ 只有已批准訂閱者可使用此功能，請先輸入 /subscribe。")
        elif status_flag == "already_paused":
            send_message_to(chat_id, "ℹ️ 你的新聞推送目前已處於暫停狀態，輸入 /resume 可恢復。")
        elif status_flag == "paused_ok":
            send_message_to(chat_id, "⏸️ 已暫停新聞推送（你的個人關鍵字設定已保留）。隨時輸入 /resume 即可恢復。")
        elif status_flag == "already_active":
            send_message_to(chat_id, "ℹ️ 你的新聞推送本來就是開啟狀態。")
        else:
            send_message_to(chat_id, "▶️ 已恢復新聞推送，後續有最新新聞會即時通知你。")
        return

    # 個人關鍵字管理（限已批准訂閱者）
    if command in ("/add_kw", "/del_kw", "/my_kw", "/clear_kw"):
        with STATE_LOCK:
            if chat_id not in BOT_STATE["subscribers"]:
                not_sub = True
            else:
                not_sub = False
                record = BOT_STATE["subscribers"][chat_id]
                kws = record.setdefault("keywords", [])

                if command == "/my_kw":
                    kws_copy = list(kws)
                elif command == "/clear_kw":
                    cleared_count = len(kws)
                    record["keywords"] = []
                    if cleared_count > 0:
                        save_state()
                elif command == "/add_kw":
                    parsed_kws = parse_keywords_arg(raw_arg)
                    added = []
                    existing_lower = {k.lower() for k in kws}
                    for kw in parsed_kws:
                        if kw.lower() not in existing_lower:
                            kws.append(kw)
                            existing_lower.add(kw.lower())
                            added.append(kw)
                    total_kws = len(kws)
                    if added:
                        save_state()
                elif command == "/del_kw":
                    existing_lower = {k.lower() for k in kws}
                    raw_lower = raw_arg.strip().lower()
                    if raw_lower and raw_lower in existing_lower:
                        targets_lower = {raw_lower}
                    else:
                        parsed_kws = parse_keywords_arg(raw_arg)
                        targets_lower = {k.lower() for k in parsed_kws}
                    new_kws = [k for k in kws if k.lower() not in targets_lower]
                    removed_count = len(kws) - len(new_kws)
                    record["keywords"] = new_kws
                    remaining_kws = len(new_kws)
                    if removed_count > 0:
                        save_state()

        if not_sub:
            send_message_to(chat_id, "⛔ 只有已批准訂閱者可使用關鍵字功能，請先輸入 /subscribe。")
            return

        if command == "/my_kw":
            if not kws_copy:
                send_message_to(
                    chat_id,
                    "ℹ️ 你目前尚未設定任何關鍵字。\n"
                    "用法：<code>/add_kw 保安局 禁毒</code> 或 <code>/add_kw Security Bureau, Hong Kong</code>",
                )
            else:
                kw_display = "、".join(html_escape_text(k) for k in kws_copy)
                send_message_to(chat_id, f"🔍 <b>你的重點關注關鍵字（{len(kws_copy)}）：</b>\n{kw_display}")
            return

        if command == "/clear_kw":
            if cleared_count > 0:
                send_message_to(chat_id, f"🗑️ 已清空全部 {cleared_count} 個關鍵字。")
            else:
                send_message_to(chat_id, "ℹ️ 你目前沒有任何關鍵字需要清空。")
            return

        if not raw_arg:
            send_message_to(
                chat_id,
                f"用法：<code>{command} 關鍵字1 關鍵字2</code>\n"
                f"若關鍵字包含空白，請以逗號分隔：<code>{command} Security Bureau, Hong Kong</code>",
            )
            return

        if command == "/add_kw":
            if added:
                added_display = "、".join(html_escape_text(k) for k in added)
                send_message_to(
                    chat_id,
                    f"✅ 已新增關鍵字：<b>{added_display}</b>\n"
                    f"目前共 {total_kws} 個關鍵字（輸入 /my_kw 查看）。",
                )
            else:
                send_message_to(chat_id, "ℹ️ 這些關鍵字已在你的清單中。")
            return

        if command == "/del_kw":
            if removed_count > 0:
                send_message_to(
                    chat_id,
                    f"🗑️ 已刪除 {removed_count} 個關鍵字，目前剩餘 {remaining_kws} 個。",
                )
            else:
                send_message_to(chat_id, "ℹ️ 找不到指定的關鍵字。")
            return

    # 以下為管理員專用指令。
    if command in (
        "/subscribers",
        "/pending",
        "/approve",
        "/reject",
        "/remove",
        "/health",
        "/reload_feeds",
        "/clear_history",
    ):
        if not is_admin(sender_id):
            send_message_to(chat_id, "⛔ 你沒有管理員權限。")
            return

        if command == "/subscribers":
            send_message_to(chat_id, format_subscriber_list())
            return

        if command == "/pending":
            send_message_to(chat_id, format_pending_list())
            return

        if command == "/health":
            report = format_health_report()
            for chunk_text, _ in build_safe_chunks_with_ids(
                [{"header": "", "items": [(line, ("", "")) for line in report.split("\n")], "footer": ""}],
                max_chars=3500,
            ):
                send_message_to(chat_id, chunk_text, disable_preview=True)
            return

        if command == "/reload_feeds":
            ok, msg = sync_sources_from_google_sheet(force_log=True)
            prefix = "✅" if ok else "⚠️"
            send_message_to(chat_id, f"{prefix} {html_escape_text(msg)}")
            return

        if command == "/clear_history":
            with STATE_LOCK:
                SENT_MAP.clear()
                PENDING_SILENT_SEED_SOURCES.clear()
                save_sent_map(SENT_MAP)
            with FEED_LOCK:
                SEEN_GLOBAL_BY_SOURCE.clear()
            send_message_to(
                chat_id,
                "🗑️ 已清空所有已發送新聞紀錄，下一輪抓取將重新發送最新新聞。",
            )
            return

        if not args:
            send_message_to(chat_id, f"用法：{command} &lt;chat_id&gt;")
            return

        target_chat_id = normalize_chat_id(args[0])
        if command == "/approve":
            _, result_text = approve_subscriber(target_chat_id)
        elif command == "/reject":
            _, result_text = reject_subscriber(target_chat_id)
        else:
            removed = unsubscribe_chat(target_chat_id)
            result_text = "已移除訂閱者。" if removed else "找不到該訂閱者。"
            if removed:
                send_message_to(
                    target_chat_id,
                    "ℹ️ 管理員已停止你的新聞訂閱。",
                )
        send_message_to(chat_id, html_escape_text(result_text))
        return


def handle_callback_update(callback_query: dict) -> None:
    callback_id = str(callback_query.get("id", ""))
    sender = callback_query.get("from", {}) or {}
    sender_id = normalize_chat_id(sender.get("id", ""))
    data = str(callback_query.get("data", "") or "")
    callback_message = callback_query.get("message", {}) or {}

    if not is_admin(sender_id):
        answer_callback_query(callback_id, "你沒有管理員權限。")
        return

    if ":" not in data:
        answer_callback_query(callback_id, "無效操作。")
        return

    action, target_chat_id = data.split(":", 1)
    target_chat_id = normalize_chat_id(target_chat_id)

    if action == "approve":
        success, result_text = approve_subscriber(target_chat_id)
        decision = "✅ 已批准" if success else "ℹ️ 未有變更"
    elif action == "reject":
        success, result_text = reject_subscriber(target_chat_id)
        decision = "❌ 已拒絕" if success else "ℹ️ 未有變更"
    else:
        answer_callback_query(callback_id, "不支援的操作。")
        return

    answer_callback_query(callback_id, result_text)

    admin_message_chat = normalize_chat_id(
        (callback_message.get("chat", {}) or {}).get("id", ADMIN_CHAT_ID)
    )
    message_id = callback_message.get("message_id")
    if message_id:
        edit_admin_decision_message(
            admin_message_chat,
            int(message_id),
            f"{decision}\n\nChat ID：<code>{html_escape_text(target_chat_id)}</code>\n"
            f"結果：{html_escape_text(result_text)}",
        )


def poll_telegram_updates(long_poll_timeout: int = TELEGRAM_LONG_POLL_TIMEOUT) -> bool:
    with STATE_LOCK:
        offset = int(BOT_STATE.get("last_update_id", 0) or 0) + 1

    ok, result, _, _ = telegram_api_request(
        "getUpdates",
        {
            "offset": offset,
            "timeout": long_poll_timeout,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        },
        timeout=long_poll_timeout + 10,
    )

    if not ok or not isinstance(result, list):
        return False

    for update in result:
        update_id = int(update.get("update_id", 0) or 0)
        try:
            if "message" in update:
                handle_message_update(update["message"])
            elif "callback_query" in update:
                handle_callback_update(update["callback_query"])
        except Exception as exc:
            logger.error("處理 Telegram update %s 失敗：%s", update_id, exc)
        finally:
            with STATE_LOCK:
                if update_id > int(BOT_STATE.get("last_update_id", 0) or 0):
                    BOT_STATE["last_update_id"] = update_id
                    save_state()

    return True


def telegram_polling_worker(stop_event: threading.Event) -> None:
    """獨立線程持續 Long Polling Telegram 更新，避免抓取 RSS 時指令卡頓。"""
    logger.info("Telegram 指令監聽線程已啟動（Long Polling %ss）", TELEGRAM_LONG_POLL_TIMEOUT)
    while not stop_event.is_set():
        try:
            ok = poll_telegram_updates(TELEGRAM_LONG_POLL_TIMEOUT)
            if not ok:
                stop_event.wait(TELEGRAM_POLL_INTERVAL)
        except Exception as exc:
            logger.error("Telegram Polling 線程例外：%s", exc)
            stop_event.wait(TELEGRAM_POLL_INTERVAL)


# ================== 6. 抓取與補全 ==================
def parse_hket_worker_html(html_text: str) -> list[tuple[str, str, str]]:
    """
    解析 HKET Cloudflare Worker 回傳的 HTML 清單：
    使用每篇自帶的 [文章編號]（或網址中的 /article/ID）作為 pub_time 去重，
    不使用頁面頂部共用的「更新時間」，避免每輪被當成新文章重推。
    """
    entries: list[tuple[str, str, str]] = []
    if not html_text:
        return entries

    for li_match in re.finditer(r"<li\b[^>]*>(.*?)</li>", html_text, re.IGNORECASE | re.DOTALL):
        li_html = li_match.group(1)
        a_match = re.search(
            r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
            li_html,
            re.IGNORECASE | re.DOTALL,
        )
        if not a_match:
            continue

        link = clean_url(a_match.group(1).strip())
        title = clean_title_simple(a_match.group(2))
        if not title or not link.startswith("http"):
            continue

        id_match = re.search(
            r"<small\b[^>]*>\s*\[?(\d+)\]?\s*</small>",
            li_html,
            re.IGNORECASE | re.DOTALL,
        )
        if not id_match:
            id_match = re.search(r"/article/(\d+)", link)
        article_id = id_match.group(1) if id_match else ""

        entries.append((title, link, article_id))
        if len(entries) >= 15:
            break

    return entries


def _sanitize_url_for_log(text: str) -> str:
    """遮罩錯誤訊息中網址的 query string 與試算表 ID，防止密鑰或私人連結洩漏到日誌。"""
    masked = re.sub(r"(https?://[^\s'\"]*\?)[^\s'\"]+", r"\1***", str(text))
    return re.sub(r"(/spreadsheets/d/(?:e/)?)[^/\s'\"]+", r"\1***", masked)


def fetch_feed_entries(source_label: str, rss_url: str) -> list[tuple[str, str, str]]:
    entries = []
    session = get_http_session()

    if (HKET_WORKER_URL and rss_url == HKET_WORKER_URL) or "workers.dev" in rss_url:
        try:
            response = session.get(
                rss_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
            )
            if response.status_code == 200:
                entries = parse_hket_worker_html(response.text)
            else:
                logger.warning("%s Worker 回應異常：HTTP %s", source_label, response.status_code)
        except Exception as exc:
            logger.warning(
                "%s Worker 抓取錯誤：%s",
                source_label,
                _sanitize_url_for_log(exc),
            )

    elif "api.hk01.com" in rss_url:
        try:
            response = session.get(
                rss_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
            )
            if response.status_code == 200:
                for item in response.json().get("items", [])[:15]:
                    info = item.get("data", {})
                    title = clean_title_simple(info.get("title", ""))
                    link = info.get("publishUrl", "")
                    pub_time = str(
                        info.get("publishTime", info.get("lastModified", ""))
                    )

                    if link and not link.startswith("http"):
                        link = f"https://www.hk01.com{link}"
                    if title and link:
                        entries.append((title, clean_url(link), pub_time))
        except Exception as exc:
            logger.warning("%s API 抓取錯誤：%s", source_label, exc)

    elif source_label == "🔵 商台即時":
        try:
            response = session.get(
                rss_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
            )
            if response.status_code == 200:
                content_list = response.json().get("response", {}).get("content", [])
                for item in content_list[:15]:
                    title = clean_title_simple(item.get("title", ""))
                    item_id = item.get("item_id", "")
                    uri_code = item.get("article_column", {}).get("uri_code", "local")
                    pub_time = str(item.get("display_ts", ""))
                    link = (
                        f"https://www.881903.com/news/{uri_code}/{item_id}"
                        if item_id
                        else ""
                    )
                    if title and link:
                        entries.append((title, clean_url(link), pub_time))
        except Exception as exc:
            logger.warning("商台 API 抓取錯誤：%s", exc)

    elif "newsapi1.now.com" in rss_url:
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "zh-HK,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                "Origin": "https://news.now.com",
                "Referer": "https://news.now.com/",
            }
            response = session.get(
                rss_url,
                headers=headers,
                timeout=15,
            )
            if response.status_code == 200:
                data = response.json()
                items_list = (
                    data
                    if isinstance(data, list)
                    else data.get("news", data.get("data", []))
                )

                for item in items_list[:15]:
                    title = clean_title_simple(item.get("title", ""))
                    news_id = item.get("newsId", item.get("id", ""))
                    link = (
                        f"https://news.now.com/home/local/player?newsId={news_id}"
                        if news_id
                        else item.get("link", "")
                    )
                    pub_time = str(item.get("publishDate", item.get("publishTime", "")))

                    link = clean_url(link)
                    if title and link.startswith("http"):
                        entries.append((title, link, pub_time))
        except Exception as exc:
            logger.warning("Now API 抓取錯誤：%s", exc)

    else:
        for attempt in range(2):
            try:
                response = session.get(
                    rss_url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=30,
                    verify=False,
                )
                feed = feedparser.parse(response.content)
                for entry in feed.entries[:15]:
                    title = clean_title_simple(getattr(entry, "title", ""))
                    link = (
                        getattr(entry, "link", "")
                        or getattr(entry, "id", "")
                        or ""
                    ).strip()
                    pub_time = str(
                        getattr(entry, "published", getattr(entry, "updated", ""))
                    )

                    if link.startswith("/"):
                        if "7vsPHGi" in rss_url:
                            link = f"https://www.i-cable.com{link}"
                        elif "tBTzOcf" in rss_url:
                            link = f"https://www.hkej.com{link}"
                        elif "Lk7D530m" in rss_url:
                            link = f"https://news.now.com{link}"
                        elif "hkcd" in rss_url or "pl.html" in rss_url:
                            link = f"https://www.hkcd.com.hk{link}"
                        elif "6oljXv" in rss_url or "C499xnj" in rss_url:
                            link = f"https://www.wenweipo.com{link}"
                        elif "59Pndw" in rss_url or "xbfGvXW" in rss_url:
                            link = f"https://www.dotdotnews.com{link}"
                        elif "KZGhq" in rss_url or "8fzf6zR" in rss_url:
                            link = f"https://www.orangenews.hk{link}"

                    link = clean_url(link)
                    if title and link.startswith("http"):
                        entries.append((title, link, pub_time))
                if entries:
                    break
            except Exception as exc:
                if attempt == 1:
                    logger.warning("%s RSS 抓取錯誤：%s", source_label, exc)
                else:
                    time.sleep(2)

    return entries


def fetch_sources_concurrently(
    sources: list[tuple[str, str]], max_workers: int = 4
) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """多線程同時抓取所有來源，並維持原本的媒體順序。"""
    results_map = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_label = {
            executor.submit(fetch_feed_entries, label, url): label
            for label, url in sources
        }
        for future, label in future_to_label.items():
            try:
                results_map[label] = future.result()
            except Exception as exc:
                logger.error("多線程抓取 %s 例外：%s", label, exc)
                results_map[label] = []

    return [(label, results_map.get(label, [])) for label, _ in sources]


# ================== 7. 新聞業務邏輯 ==================
def notify_feed_error(message: str) -> None:
    if ADMIN_CHAT_ID:
        send_message_to(ADMIN_CHAT_ID, message)


def sync_sources_from_google_sheet(force_log: bool = False) -> tuple[bool, str]:
    """從 Google Sheets CSV 熱更新新聞來源清單，失敗時保留現有來源不中斷。"""
    global PRIORITY_SOURCES, GROUP_SOURCES

    if not FEEDS_SHEET_CSV_URL:
        return False, "未設定 FEEDS_SHEET_CSV_URL 環境變數。"

    csv_url = normalize_google_sheet_csv_url(FEEDS_SHEET_CSV_URL)
    session = get_http_session()

    try:
        response = session.get(
            csv_url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
            allow_redirects=True,
        )
        if response.status_code != 200:
            msg = f"Google Sheets 同步失敗：HTTP {response.status_code}（已保留原有來源）"
            logger.warning(msg)
            return False, msg

        raw_text = response.content.decode("utf-8-sig", errors="replace")
        head = raw_text.lstrip()[:200].lower()
        if head.startswith("<!doctype html") or head.startswith("<html"):
            msg = "Google Sheets 回傳了網頁而非 CSV，請確認已設定「知道連結的人皆可檢視」或「發佈到網路」（已保留原有來源）。"
            logger.warning(msg)
            return False, msg

        new_priority, new_group, new_thresholds = parse_feeds_csv(raw_text)
        if not new_priority and not new_group:
            msg = "Google Sheets 解析不到任何有效來源，已保留原有來源。"
            logger.warning(msg)
            return False, msg
    except Exception as exc:
        raw_err = str(exc).replace(FEEDS_SHEET_CSV_URL, "<FEEDS_SHEET_CSV_URL>").replace(
            csv_url, "<FEEDS_SHEET_CSV_URL>"
        )
        safe_err = _sanitize_url_for_log(raw_err)
        msg = f"Google Sheets 同步例外：{safe_err}（已保留原有來源）"
        logger.warning(msg)
        return False, msg

    with FEED_LOCK:
        old_sources = list(PRIORITY_SOURCES) + list(GROUP_SOURCES)
        old_labels = {lbl for lbl, _ in old_sources}
        changed = (
            new_priority != PRIORITY_SOURCES
            or new_group != GROUP_SOURCES
            or new_thresholds != DYNAMIC_THRESHOLDS
        )
        PRIORITY_SOURCES = new_priority
        GROUP_SOURCES = new_group
        DYNAMIC_THRESHOLDS.clear()
        DYNAMIC_THRESHOLDS.update(new_thresholds)

    new_labels = [lbl for lbl, _ in new_priority + new_group]
    added_labels = [lbl for lbl in new_labels if lbl not in old_labels]
    removed_labels = [lbl for lbl, _ in old_sources if lbl not in set(new_labels)]

    if added_labels and SKIP_INITIAL_FLOOD:
        with STATE_LOCK:
            known_sources = {
                src
                for chat_sources in SENT_MAP.values()
                if isinstance(chat_sources, dict)
                for src in chat_sources.keys()
                if src != "__legacy__"
            }
            for lbl in added_labels:
                if lbl not in known_sources:
                    PENDING_SILENT_SEED_SOURCES.add(lbl)

    summary = (
        f"Google Sheets 來源同步完成：即時 {len(new_priority)} 個、綜合 {len(new_group)} 個"
    )
    if added_labels:
        summary += f"，新增：{', '.join(added_labels)}"
    if removed_labels:
        summary += f"，停用／移除：{', '.join(removed_labels)}"

    if changed or force_log:
        logger.info(summary)
    return True, summary


def record_feed_result(label: str, items: list[tuple[str, str, str]]) -> None:
    """更新來源健康狀態並發送故障／恢復通知。"""
    now_ts = time.time()
    threshold = get_alert_threshold(label)
    alert_message = None

    with FEED_LOCK:
        stat = FEED_STATS.setdefault(
            label,
            {
                "consecutive_errors": 0,
                "last_fetch_at": None,
                "last_success_at": None,
                "last_new_item_at": None,
                "last_item_count": 0,
            },
        )
        stat["last_fetch_at"] = now_ts

        if not items:
            prev_errors = FEED_ERRORS.get(label, 0)
            new_errors = prev_errors + 1
            FEED_ERRORS[label] = new_errors
            stat["consecutive_errors"] = new_errors
            stat["last_item_count"] = 0
            if new_errors == threshold:
                alert_message = (
                    f"⚠️ <b>系統警告：RSS 故障</b>\n\n"
                    f"發現 <b>{html_escape_text(label)}</b> 已連續 {threshold} 次無法抓取資料，請抽空檢查！"
                )
        else:
            prev_errors = FEED_ERRORS.get(label, 0)
            if prev_errors >= threshold:
                alert_message = (
                    f"✅ <b>系統通知：RSS 恢復</b>\n\n"
                    f"<b>{html_escape_text(label)}</b> 來源已恢復正常運作！"
                )
            FEED_ERRORS[label] = 0
            stat["consecutive_errors"] = 0
            stat["last_success_at"] = now_ts
            stat["last_item_count"] = len(items)

            seen = SEEN_GLOBAL_BY_SOURCE.setdefault(label, {})
            has_new = False
            for title, link, pub_time in items:
                uid = get_unique_id(title, link, pub_time)
                if uid not in seen:
                    seen[uid] = None
                    has_new = True
            if len(seen) > MAX_GLOBAL_SEEN_PER_SOURCE:
                trimmed = list(seen.keys())[-MAX_GLOBAL_SEEN_PER_SOURCE:]
                SEEN_GLOBAL_BY_SOURCE[label] = dict.fromkeys(trimmed)
            if has_new or stat["last_new_item_at"] is None:
                stat["last_new_item_at"] = now_ts

    if alert_message:
        notify_feed_error(alert_message)


def build_safe_chunks_with_ids(
    blocks: list[dict],
    max_chars: int = 3500,
) -> list[tuple[str, list[tuple[str, str]]]]:
    """
    按字元數自動分段，並追蹤每段包含的新聞 ID（(source_label, unique_id)）。
    每個 block 格式：
    {
        "header": str,
        "cont_header": str (選填，預設同 header),
        "items": list[tuple[str, tuple[str, str]]],
        "footer": str,
    }
    """
    chunks: list[tuple[str, list[tuple[str, str]]]] = []
    cur_parts: list[str] = []
    cur_ids: list[tuple[str, str]] = []
    cur_len = 0

    def flush_current() -> None:
        nonlocal cur_parts, cur_ids, cur_len
        if cur_parts:
            chunks.append(("\n\n".join(cur_parts), cur_ids))
            cur_parts = []
            cur_ids = []
            cur_len = 0

    def add_piece(text: str, ids: list[tuple[str, str]]) -> None:
        nonlocal cur_len
        if not text:
            return
        sep = 2 if cur_parts else 0
        if cur_parts and (cur_len + sep + len(text) > max_chars):
            flush_current()
            sep = 0
        cur_parts.append(text)
        cur_ids.extend(ids)
        cur_len += sep + len(text)

    for block in blocks:
        header = block.get("header", "") or ""
        cont_header = block.get("cont_header")
        if cont_header is None:
            cont_header = header
        items = block.get("items", []) or []
        footer = block.get("footer", "") or ""

        if not items and not header and not footer:
            continue

        item_lines = [line for line, _ in items]
        item_ids = [item_id for _, item_id in items if item_id[0] and item_id[1]]

        parts = ([header] if header else []) + item_lines
        full_block = "\n".join(parts) + footer

        if len(full_block) <= max_chars:
            add_piece(full_block, item_ids)
            continue

        # 此區塊本身大於上限：先清空先前累積內容，再逐行拆分
        flush_current()
        sub_lines: list[str] = [header] if header else []
        sub_ids: list[tuple[str, str]] = []
        sub_item_count = 0
        sub_len = len(header)

        for line, item_id in items:
            sep = 1 if sub_lines else 0
            if sub_item_count > 0 and (sub_len + sep + len(line) > max_chars):
                chunks.append(("\n".join(sub_lines), sub_ids))
                sub_lines = [cont_header] if cont_header else []
                sub_ids = []
                sub_item_count = 0
                sub_len = len(cont_header) if cont_header else 0
                sep = 1 if sub_lines else 0

            sub_lines.append(line)
            sub_item_count += 1
            if item_id[0] and item_id[1]:
                sub_ids.append(item_id)
            sub_len += sep + len(line)

        if footer:
            if sub_lines and (sub_len + len(footer) > max_chars):
                chunks.append(("\n".join(sub_lines), sub_ids))
                sub_lines = [footer.lstrip("\n")]
                sub_ids = []
            elif sub_lines:
                sub_lines[-1] = sub_lines[-1] + footer
            else:
                sub_lines = [footer.lstrip("\n")]

        if sub_lines:
            chunks.append(("\n".join(sub_lines), sub_ids))

    flush_current()
    return chunks


def process_priority_news() -> None:
    """每 1 分鐘處理即時性較高的新聞。"""
    fetched_list = fetch_sources_concurrently(get_priority_sources(), max_workers=2)
    valid_sources = []

    for label, items in fetched_list:
        record_feed_result(label, items)
        if items:
            if consume_silent_seed(label, items):
                continue
            valid_sources.append((label, items))

    if not valid_sources:
        return

    now_str = hk_time_str()
    active_cids = get_active_chat_ids()
    if not active_cids:
        return

    sent_dirty = False

    for label, items in valid_sources:
        is_rthk = label == "📻 RTHK 電台"
        escaped_label = html_escape_text(label)
        gnmis_footer = (
            '\n\n👉 <a href="https://www.isdnews.gov.hk/subscriber/loginpage?lang=0">GNMIS按此</a>'
            if label == "🏛 新聞稿"
            else ""
        )

        for chat_id in active_cids:
            with STATE_LOCK:
                ensure_chat_key(SENT_MAP, chat_id)
                chat_sent = SENT_MAP[chat_id]
                user_kws = get_user_keywords(chat_id)
                unsent = [
                    item
                    for item in items
                    if not is_item_sent(chat_sent, label, item[0], item[1], item[2])
                ]

            if not unsent:
                continue

            if is_rthk or len(unsent) > 1:
                block_items = []
                for title, link, pub_time in unsent:
                    prefix = "🔴 " if match_keywords(title, user_kws) else "• "
                    line = f'{prefix}<a href="{html_escape_attr(link)}">{html_escape_text(title)}</a>'
                    uid = get_unique_id(title, link, pub_time)
                    block_items.append((line, (label, uid)))

                chunks = build_safe_chunks_with_ids(
                    [{"header": "", "items": block_items, "footer": gnmis_footer}],
                    max_chars=3500,
                )
                total_chunks = len(chunks)

                for index, (chunk_text, chunk_ids) in enumerate(chunks, start=1):
                    header_suffix = f" · {index}/{total_chunks}" if total_chunks > 1 else ""
                    full_message = (
                        f"<b>{escaped_label}（{now_str}{header_suffix}）</b>\n"
                        + chunk_text
                    )
                    status = send_message_with_status(
                        chat_id,
                        full_message,
                        disable_preview=is_rthk,
                    )
                    if status == "ok":
                        with STATE_LOCK:
                            for src_lbl, uid in chunk_ids:
                                mark_item_sent(chat_id, src_lbl, uid)
                        sent_dirty = True
                        time.sleep(0.05)
                    elif status == "blocked":
                        handle_blocked_subscriber(chat_id)
                        break
            else:
                title, link, pub_time = unsent[0]
                prefix = "🔴 " if match_keywords(title, user_kws) else "• "
                message = (
                    f'{prefix}<a href="{html_escape_attr(link)}"><b>[{escaped_label}] '
                    f"{html_escape_text(title)}</b></a>"
                )
                if gnmis_footer:
                    message += gnmis_footer

                status = send_message_with_status(chat_id, message)
                if status == "ok":
                    uid = get_unique_id(title, link, pub_time)
                    with STATE_LOCK:
                        mark_item_sent(chat_id, label, uid)
                    sent_dirty = True
                    time.sleep(0.05)
                elif status == "blocked":
                    handle_blocked_subscriber(chat_id)

    if sent_dirty:
        save_sent_map(SENT_MAP)


def process_grouped_news() -> None:
    """每 6 分鐘多線程抓取並分段發送綜合新聞。"""
    fetched_list = fetch_sources_concurrently(get_group_sources(), max_workers=4)
    fetched = {}

    for label, items in fetched_list:
        record_feed_result(label, items)
        if items:
            if consume_silent_seed(label, items):
                continue
            fetched[label] = items

    if not fetched:
        return

    now_str = hk_time_str()
    active_cids = get_active_chat_ids()
    if not active_cids:
        return

    sent_dirty = False

    for chat_id in active_cids:
        with STATE_LOCK:
            ensure_chat_key(SENT_MAP, chat_id)
            chat_sent = SENT_MAP[chat_id]
            user_kws = get_user_keywords(chat_id)

            highlighted_items = []
            normal_blocks = []

            for label, items in fetched.items():
                unsent = [
                    item
                    for item in items
                    if not is_item_sent(chat_sent, label, item[0], item[1], item[2])
                ]
                if not unsent:
                    continue

                escaped_label = html_escape_text(label)
                normal_items = []
                for title, link, pub_time in unsent:
                    uid = get_unique_id(title, link, pub_time)
                    safe_href = html_escape_attr(link)
                    safe_title = html_escape_text(title)
                    if match_keywords(title, user_kws):
                        highlighted_items.append(
                            (
                                f'🔴 <b>[{escaped_label}]</b> <a href="{safe_href}">{safe_title}</a>',
                                (label, uid),
                            )
                        )
                    else:
                        normal_items.append(
                            (
                                f'• <a href="{safe_href}">{safe_title}</a>',
                                (label, uid),
                            )
                        )

                if normal_items:
                    normal_blocks.append(
                        {
                            "header": f"<b>{escaped_label}</b>",
                            "cont_header": f"<b>{escaped_label}（續）</b>",
                            "items": normal_items,
                            "footer": "",
                        }
                    )

        blocks = []
        if highlighted_items:
            blocks.append(
                {
                    "header": "<b>🚨 重點關注（命中關鍵字）</b>",
                    "cont_header": "<b>🚨 重點關注（續）</b>",
                    "items": highlighted_items,
                    "footer": "\n──────────────",
                }
            )
        blocks.extend(normal_blocks)

        if not blocks:
            continue

        chunks = build_safe_chunks_with_ids(blocks, max_chars=3500)
        total_chunks = len(chunks)

        for index, (chunk_text, chunk_ids) in enumerate(chunks, start=1):
            header_suffix = f" · {index}/{total_chunks}" if total_chunks > 1 else ""
            full_message = (
                f"<b>📰 綜合媒體快訊（{now_str}{header_suffix}）</b>\n\n"
                + chunk_text
            )
            status = send_message_with_status(
                chat_id,
                full_message,
                disable_preview=True,
            )
            if status == "ok":
                with STATE_LOCK:
                    for src_lbl, uid in chunk_ids:
                        mark_item_sent(chat_id, src_lbl, uid)
                sent_dirty = True
                time.sleep(0.05)
            elif status == "blocked":
                handle_blocked_subscriber(chat_id)
                break

    if sent_dirty:
        save_sent_map(SENT_MAP)


# ================== 8. 主循環 ==================
def validate_configuration() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("尚未設定 BOT_TOKEN")
    if not ADMIN_CHAT_ID:
        raise RuntimeError(
            "尚未設定 ADMIN_ID（或兼容名稱 ADMIN_CHAT_ID），亦無法從 CHAT_IDS 取得管理員 ID。"
        )


def _handle_shutdown_signal(signum, _frame) -> None:
    logger.info("收到停止訊號 (%s)，正在安全退出……", signum)
    STOP_EVENT.set()


def main_loop() -> None:
    validate_configuration()
    signal.signal(signal.SIGINT, _handle_shutdown_signal)
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)

    abs_data_dir = os.path.abspath(DATA_DIR)
    logger.info("資料持久化目錄：%s", abs_data_dir)
    if not RAW_DATA_DIR_ENV or DATA_DIR == ".":
        logger.warning(
            "DATA_DIR 環境變數未設定或為 '.'，重新部署後訂閱及紀錄可能會被重置（建議設為 /app/data 並掛載 Volume）。"
        )

    ensure_long_polling_mode()

    if FEEDS_SHEET_CSV_URL:
        ok, _ = sync_sources_from_google_sheet(force_log=True)
        if ok:
            init_silent_seed_sources(HAD_SENT_FILE_AT_STARTUP)
    else:
        logger.info("未設定 FEEDS_SHEET_CSV_URL，將使用內建新聞來源清單。")

    register_bot_commands()

    logger.info("News Bot 啟動成功，Telegram 審批及新聞監控中……")
    logger.info("管理員 Chat ID：%s（來源：ADMIN_ID／兼容設定）", ADMIN_CHAT_ID)
    logger.info(
        "已批准訂閱者數目：%s（活躍推送：%s）",
        len(get_approved_chat_ids()),
        len(get_active_chat_ids()),
    )
    if HKET_WORKER_URL:
        logger.info("經濟日報來源已設定（%s），使用 Railway HKET_WORKER_URL。", HKET_SOURCE_LABEL)
    else:
        logger.warning("HKET_WORKER_URL 未設定，已略過經濟日報來源。")
    with STATE_LOCK:
        seed_count = len(PENDING_SILENT_SEED_SOURCES)
    if seed_count:
        logger.info("冷啟動／新來源防洗版已啟用，共 %s 個來源將於首輪靜默建立已讀基準。", seed_count)

    poll_thread = threading.Thread(
        target=telegram_polling_worker,
        args=(STOP_EVENT,),
        name="telegram-polling",
        daemon=True,
    )
    poll_thread.start()

    next_sheet_sync = time.monotonic() + SHEET_SYNC_INTERVAL if FEEDS_SHEET_CSV_URL else float("inf")
    next_priority_news = 0.0
    next_grouped_news = 0.0

    while not STOP_EVENT.is_set():
        now_monotonic = time.monotonic()
        if FEEDS_SHEET_CSV_URL and now_monotonic >= next_sheet_sync:
            try:
                sync_sources_from_google_sheet(force_log=False)
            except Exception as exc:
                logger.error("Google Sheets 同步排程錯誤：%s", exc)
            finally:
                next_sheet_sync = time.monotonic() + SHEET_SYNC_INTERVAL

        hk_now = datetime.now(HK_TZ)
        is_active_time = hk_now.hour >= 8 or (
            hk_now.hour == 0 and hk_now.minute <= 15
        )

        if is_active_time and now_monotonic >= next_priority_news:
            try:
                process_priority_news()
            except Exception as exc:
                logger.error("即時新聞排程錯誤：%s", exc)
            finally:
                next_priority_news = time.monotonic() + PRIORITY_NEWS_INTERVAL

        if is_active_time and now_monotonic >= next_grouped_news:
            try:
                process_grouped_news()
            except Exception as exc:
                logger.error("綜合新聞排程錯誤：%s", exc)
            finally:
                next_grouped_news = time.monotonic() + GROUPED_NEWS_INTERVAL

        STOP_EVENT.wait(1)

    logger.info("News Bot 已停止。")


if __name__ == "__main__":
    main_loop()
