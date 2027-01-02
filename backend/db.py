"""
SQLite 持久化層。

取代原本的記憶體 session（重啟即清空）。所有病患資料、對話、紅旗、
症狀分數、稽核日誌都落地，供研究匯出。

設計原則：
- 身分與研究資料分表：真名只在 patients，其餘表只存假名代號（pseudonym, 如 P001）
  → 匯出走假名 = 天然去識別化。
- messages 存滿軌跡（紅旗等級、RAG來源、model、tokens、品質）→ 一表餵養品質稽核與研究。
- 第二、三期的表（symptom_scores / comprehension_checks / quiz_results）現在就建、先不填
  → 避免日後 migration 動到已存資料。
- 只用標準庫 sqlite3，不依賴 torch（避免 Smart App Control 封鎖問題）。

執行緒安全：FastAPI 在 thread pool 呼叫，故每次操作開新連線（check_same_thread 由
連線層處理），並開啟 WAL 提升並發讀寫。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 12   # v2：assessment_state；v3：events.actor + LINE 通行碼綁定；v4：messages.rag_doc_versions；v5：patients.department；v6：leaflet_versions；v7：messages 快取用量與拒答類別；v8：staff_contacts；v9：staff_messages、alerts.call_reminded_at；v10：messages.reply_to、reply_reviews；v11：messages.channel；v12：見 init_db 的 _V12
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "tumor_bot.sqlite3"


# 正在處理的病患訊息 (patient_code, message_id)，由 chat_service 設定：同一位病患連續傳兩則時，回覆才會對到正確的那一則
CURRENT_TURN: ContextVar[tuple[str, int] | None] = ContextVar("current_turn", default=None)
# 目前使用的模型、提示詞、規則與單張版本組合（config_versions.id），由 config_version.record() 設定；存機器人回覆時一併記下
CONFIG_ID: int | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ── Schema ────────────────────────────────────────────────────────
_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account       TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK(role IN ('patient','researcher','admin')),
    created_at    TEXT NOT NULL
);

-- 敏感身分表：真名只存在這裡，其餘表一律用 pseudonym
CREATE TABLE IF NOT EXISTS patients (
    user_id         INTEGER PRIMARY KEY REFERENCES users(id),
    pseudonym       TEXT UNIQUE NOT NULL,     -- P001
    real_name       TEXT,
    age             INTEGER,
    gender          TEXT,
    cancer_type     TEXT,                     -- 分組變項
    diagnosis       TEXT,                     -- json array
    medications     TEXT,                     -- json array
    education_level TEXT DEFAULT 'general',
    department      TEXT,                     -- 科別代號（knowledge/<科別>）；NULL = 預設科別
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code  TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    ended_at      TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code      TEXT NOT NULL,
    role              TEXT NOT NULL CHECK(role IN ('patient','bot')),
    content           TEXT NOT NULL,
    ts                TEXT NOT NULL,
    redflag_level     TEXT,                   -- none|medium|high
    redflag_terms     TEXT,                   -- json array
    rag_sources       TEXT,                   -- json array
    model_id          TEXT,
    provider          TEXT,
    prompt_tokens     INTEGER,
    completion_tokens INTEGER,
    answer_quality    TEXT                    -- 見 quality.py 品質標籤；另有 llm_error|llm_refusal|assessment*
);

CREATE TABLE IF NOT EXISTS alerts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code      TEXT NOT NULL,
    trigger           TEXT,                   -- 觸發的症狀/關鍵字
    level             TEXT NOT NULL,          -- high|medium|info（知識庫外提問）|review（研究人員標記回答有問題）；後兩者不是紅旗
    source_message_id INTEGER,
    ts                TEXT NOT NULL,
    notified_channels TEXT,                   -- json array；實際送達的管道 websocket|line|email，都沒有即 []
    ack_by            TEXT,
    ack_at            TEXT
);

-- 以下三張為第二、三期用，現在就建、先不填
CREATE TABLE IF NOT EXISTS symptom_scores (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code  TEXT NOT NULL,
    esas_symptom  TEXT NOT NULL,
    score         INTEGER,                    -- 0-10
    extra         TEXT,                       -- json: 頻率/天數等
    ts            TEXT NOT NULL,
    source        TEXT                        -- patient_initiated|scheduled
);

CREATE TABLE IF NOT EXISTS comprehension_checks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code      TEXT NOT NULL,
    onc_code          TEXT,                   -- 衛教主題 ONC-17…
    rating            TEXT,                   -- 完全懂|不確定|不懂
    ts                TEXT NOT NULL,
    source_message_id INTEGER
);

CREATE TABLE IF NOT EXISTS quiz_results (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code  TEXT NOT NULL,
    onc_code      TEXT,
    phase         TEXT,                       -- pre|post
    score         INTEGER,
    ts            TEXT NOT NULL
);

-- 只增不改的稽核日誌（IRB 常要求可重建當時發生什麼）
CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    patient_code TEXT,
    event_type   TEXT NOT NULL,
    payload      TEXT                          -- json
);

-- 進行中的症狀評估狀態（Phase 2）。一人同時一個評估，可持久化、重啟後續作。
CREATE TABLE IF NOT EXISTS assessment_state (
    patient_code TEXT PRIMARY KEY,
    symptom      TEXT,
    step         TEXT,                         -- ask_severity | ask_field
    data         TEXT,                         -- json：已收集欄位
    updated_at   TEXT NOT NULL
);

-- LINE 通行碼（v3）。只存雜湊，明碼只在發碼當下顯示一次。
CREATE TABLE IF NOT EXISTS binding_codes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash    TEXT UNIQUE NOT NULL,
    patient_code TEXT NOT NULL,
    created_by   TEXT,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT,
    revoked_at   TEXT
);

-- LINE userId ↔ 病患代號（v3）。revoked_at 非空即失效。
CREATE TABLE IF NOT EXISTS line_bindings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    line_user_id TEXT NOT NULL,
    patient_code TEXT NOT NULL,
    bound_at     TEXT NOT NULL,
    revoked_at   TEXT
);

-- 緊急警示的通知對象（v8，backend/staff_notify.py）。line：輸入一次性代碼後才有 address；代碼只存雜湊
CREATE TABLE IF NOT EXISTS staff_contacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    label           TEXT NOT NULL,            -- 稱呼，例如「研究護理師」
    channel         TEXT NOT NULL,            -- line | email
    address         TEXT,                     -- LINE userId 或 email
    code_hash       TEXT,
    code_expires_at TEXT,
    created_by      TEXT, created_at TEXT NOT NULL,
    bound_at        TEXT,
    revoked_at      TEXT
);

-- 研究人員從後台傳給病患的訊息（v9，backend/staff_chat.py）。與 messages 分開：不送給外部 AI
CREATE TABLE IF NOT EXISTS staff_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_code TEXT NOT NULL,
    alert_id     INTEGER NOT NULL,
    account      TEXT NOT NULL,            -- 傳送的研究人員帳號
    content      TEXT NOT NULL,
    ts           TEXT NOT NULL,
    via          TEXT NOT NULL,            -- line＝LINE 已接收；web＝等病患登入網頁時顯示
    error        TEXT,                     -- LINE 傳送失敗的原因
    read_at      TEXT                      -- 網頁實際顯示給病患的時間（LINE 無法得知是否已讀）
);

-- 研究人員核對系統回覆的結果（v10，backend/workbench.py）。只增不改，以最新一筆為準
CREATE TABLE IF NOT EXISTS reply_reviews (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id   INTEGER NOT NULL,         -- 病患的提問（messages.id）
    patient_code TEXT NOT NULL,
    verdict      TEXT NOT NULL CHECK(verdict IN ('ok','issue')),
    note         TEXT,
    account      TEXT NOT NULL,
    ts           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reply_reviews ON reply_reviews(message_id, id);

-- LINE 會重送 webhook，以事件 ID 去重，避免同一個急症通知兩次（v3）
CREATE TABLE IF NOT EXISTS line_events_seen (
    event_id TEXT PRIMARY KEY,
    ts       TEXT NOT NULL
);

-- 單張管理後台的版本紀錄（backend/leaflets.py）：草稿、上架、停用、被取代；上架中的內容另寫到 data/leaflets/
CREATE TABLE IF NOT EXISTS leaflet_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    dept            TEXT NOT NULL,
    code            TEXT NOT NULL,
    title           TEXT,
    topic           TEXT,
    category        TEXT,
    doc_version     TEXT,
    source          TEXT,
    source_format   TEXT NOT NULL,            -- md | docx | pdf | retire（停用紀錄）
    original_name   TEXT,
    original_sha256 TEXT,
    markdown        TEXT NOT NULL,            -- 上架用的全文（含 frontmatter）
    extracted_text  TEXT,                     -- 原檔轉出的文字，比對管理者是否改了內容
    status          TEXT NOT NULL,            -- draft | published | retired | superseded | discarded
    reviewed        INTEGER NOT NULL DEFAULT 0,
    created_by      TEXT, created_at TEXT NOT NULL,
    published_by    TEXT, published_at TEXT,
    note            TEXT
);
CREATE INDEX IF NOT EXISTS idx_leaflet_versions ON leaflet_versions(dept, code, id);

-- 電話聯絡紀錄（v12）。系統不存電話號碼，也不存談話內容，只存結果
CREATE TABLE IF NOT EXISTS contact_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id     INTEGER NOT NULL,
    patient_code TEXT NOT NULL,
    account      TEXT NOT NULL,
    ts           TEXT NOT NULL,
    result       TEXT NOT NULL CHECK(result IN ('reached','no_answer','emergency_reached','emergency_no_answer'))
);
CREATE INDEX IF NOT EXISTS idx_contact_log ON contact_log(alert_id, id);

-- 管理者在網頁改的設定（v12）：key → JSON 值。機密一律放 .env，不放這裡
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);

-- 每週隨機抽查的回答（v12）。核對結果在 reply_reviews
CREATE TABLE IF NOT EXISTS spot_checks (
    message_id INTEGER PRIMARY KEY,            -- 病患的提問（messages.id）
    week       TEXT NOT NULL,                  -- 抽出的那一週的星期一（台灣日期）
    ts         TEXT NOT NULL
);

-- 模型、提示詞、規則、單張版本的組合（v12）；有變動才新增一筆，messages.config_id 指到當時的那一筆
CREATE TABLE IF NOT EXISTS config_versions (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    digest  TEXT NOT NULL,
    summary TEXT NOT NULL                      -- json
);

CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_patient ON messages(patient_code, ts);
CREATE INDEX IF NOT EXISTS idx_alerts_patient   ON alerts(patient_code, ts);
CREATE INDEX IF NOT EXISTS idx_symptom_patient  ON symptom_scores(patient_code, ts);
CREATE INDEX IF NOT EXISTS idx_events_patient   ON events(patient_code, ts);
CREATE INDEX IF NOT EXISTS idx_staff_messages  ON staff_messages(alert_id, id);
CREATE INDEX IF NOT EXISTS idx_staff_msg_pt    ON staff_messages(patient_code, ts);
CREATE INDEX IF NOT EXISTS idx_line_bindings    ON line_bindings(line_user_id);
"""


# v12 遷移：舊資料表要補的欄位
_V12 = {
    "alerts": {"category": "TEXT",               # 紅旗類別（self_harm、cardiorespiratory…），決定處理畫面
               "outcome": "TEXT",                # 處理結果（固定選項）
               "second_notice_at": "TEXT"},      # 服務時段內沒人處理，已再通知一次
    "messages": {"delivery_error": "TEXT",       # 回覆沒有送到 LINE 的原因
                 "config_id": "INTEGER"},
    "line_bindings": {"blocked_at": "TEXT",      # 病患封鎖官方帳號；解除封鎖後清空
                      "revoked_reason": "TEXT"}, # new_phone | wrong_person | ended | other | rebound
    "users": {"disabled_at": "TEXT", "token_version": "INTEGER NOT NULL DEFAULT 0",
              "must_change": "INTEGER NOT NULL DEFAULT 0"},
    "patients": {"is_test": "INTEGER NOT NULL DEFAULT 0",
                 "status": "TEXT NOT NULL DEFAULT 'active'",     # active | completed | withdrawn
                 "enrolled_on": "TEXT", "ended_on": "TEXT",      # 台灣日期 YYYY-MM-DD
                 "exclude_data": "INTEGER NOT NULL DEFAULT 0"},  # 退出且不同意使用已收集的資料
}


def init_db() -> None:
    """建立所有表並套用遷移；冪等，可重複呼叫。"""
    with get_conn() as conn:
        conn.executescript(_SCHEMA)

        # v3 遷移：events 加 actor（誰做的）。CREATE IF NOT EXISTS 不會幫舊表加欄位。
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        if "actor" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN actor TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_actor ON events(actor, ts)")

        # v4 遷移：messages 記錄回答所依據的單張版本 {代碼: 版本}，單張改版後仍可追溯當時依據哪一版
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        if "rag_doc_versions" not in mcols:
            conn.execute("ALTER TABLE messages ADD COLUMN rag_doc_versions TEXT")

        # v7 遷移：CAG 的 prompt cache 用量（每週算命中率與實際費用）與拒答類別（統計拒答率）
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        for col, typ in (("cache_read_tokens", "INTEGER"), ("cache_write_tokens", "INTEGER"),
                         ("refusal_category", "TEXT")):
            if col not in mcols:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {typ}")

        # v5 遷移：病患所屬科別（決定知識庫範圍、紅旗設定、症狀評估與緊急電話）
        pcols = {r["name"] for r in conn.execute("PRAGMA table_info(patients)")}
        if "department" not in pcols:
            conn.execute("ALTER TABLE patients ADD COLUMN department TEXT")

        # v9 遷移：是否已提醒研究人員改用電話聯絡（每筆警示只提醒一次）
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(alerts)")}
        if "call_reminded_at" not in acols:
            conn.execute("ALTER TABLE alerts ADD COLUMN call_reminded_at TEXT")

        # v10 遷移：機器人的回覆對應到哪一則病患訊息。舊資料以「前一則病患訊息」補上
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        if "reply_to" not in mcols:
            conn.execute("ALTER TABLE messages ADD COLUMN reply_to INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_reply ON messages(reply_to)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_pt_id ON messages(patient_code, role, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_source ON alerts(source_message_id)")
        conn.execute("""UPDATE messages SET reply_to = (SELECT MAX(p.id) FROM messages p
                          WHERE p.patient_code = messages.patient_code AND p.role='patient' AND p.id < messages.id)
                        WHERE role='bot' AND reply_to IS NULL""")

        # v11 遷移：病患從哪裡傳來（web／line）。舊資料不知道管道，留空，不猜
        if "channel" not in mcols:
            conn.execute("ALTER TABLE messages ADD COLUMN channel TEXT")

        for table, columns in _V12.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in columns.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        if row["v"] is None or row["v"] < SCHEMA_VERSION:
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, _now()),
            )


# ── 稽核日誌 ──────────────────────────────────────────────────────
def log_event(event_type: str, patient_code: str | None = None,
              payload: dict | None = None, actor: str | None = None) -> None:
    """actor：做這件事的人（研究者/管理者帳號、或 line:<userId>）。病患自己的動作可留空。"""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO events(ts, patient_code, event_type, payload, actor) VALUES (?,?,?,?,?)",
            (_now(), patient_code, event_type,
             json.dumps(payload or {}, ensure_ascii=False), actor),
        )


# ── 網頁上可改的設定 ──────────────────────────────────────────────
def get_setting(key: str, default=None):
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(key: str, value, account: str | None = None) -> None:
    with get_conn() as conn:
        conn.execute("""INSERT INTO app_settings(key, value, updated_by, updated_at) VALUES (?,?,?,?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by,
                        updated_at=excluded.updated_at""", (key, json.dumps(value, ensure_ascii=False), account, _now()))


# ── Sessions ──────────────────────────────────────────────────────
def ensure_session(patient_code: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM sessions WHERE patient_code=? AND ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (patient_code,),
        ).fetchone()
        if row:
            return row["id"]
        cur = conn.execute(
            "INSERT INTO sessions(patient_code, started_at) VALUES (?, ?)",
            (patient_code, _now()),
        )
        return cur.lastrowid


# ── Messages ──────────────────────────────────────────────────────
def add_message(
    patient_code: str,
    role: str,
    content: str,
    *,
    redflag_level: str | None = None,
    redflag_terms: list[str] | None = None,
    rag_sources: list[str] | None = None,
    model_id: str | None = None,
    provider: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    answer_quality: str | None = None,
    rag_doc_versions: dict[str, str] | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    refusal_category: str | None = None,
    channel: str | None = None,
) -> int:
    with get_conn() as conn:
        reply_to = None
        if role == "bot":
            turn = CURRENT_TURN.get()
            reply_to = turn[1] if turn and turn[0] == patient_code else conn.execute(
                "SELECT MAX(id) AS i FROM messages WHERE patient_code=? AND role='patient'", (patient_code,)).fetchone()["i"]
        cur = conn.execute(
            """INSERT INTO messages
               (patient_code, role, content, ts, redflag_level, redflag_terms,
                rag_sources, model_id, provider, prompt_tokens, completion_tokens, answer_quality,
                rag_doc_versions, cache_read_tokens, cache_write_tokens, refusal_category, reply_to, channel, config_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                patient_code, role, content, _now(), redflag_level,
                json.dumps(redflag_terms or [], ensure_ascii=False),
                json.dumps(rag_sources or [], ensure_ascii=False),
                model_id, provider, prompt_tokens, completion_tokens, answer_quality,
                json.dumps(rag_doc_versions, ensure_ascii=False) if rag_doc_versions else None,
                cache_read_tokens, cache_write_tokens, refusal_category, reply_to, channel, CONFIG_ID if role == "bot" else None,
            ),
        )
        return cur.lastrowid


def mark_undelivered(patient_code: str, reason: str) -> None:
    """剛才那則系統回覆沒有送到 LINE：記下原因，工作台才會列出來。"""
    with get_conn() as conn:
        turn = CURRENT_TURN.get()
        if turn and turn[0] == patient_code:
            conn.execute("UPDATE messages SET delivery_error=? WHERE id=(SELECT MAX(id) FROM messages WHERE reply_to=?)",
                         (reason, turn[1]))
    log_event("reply_undelivered", patient_code, {"message_id": turn and turn[1], "error": reason})


def get_history(patient_code: str, limit: int = 12) -> list[dict]:
    """回傳最近 N 則（時間正序），供組裝對話歷史。
    只取目前這個 LINE 綁定之後、以及上一次「綁錯人」解除之後的訊息：別人說過的話不可以拿來回答這位病人。"""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT role, content FROM messages WHERE patient_code=? AND ts >= COALESCE((
                 SELECT MAX(CASE WHEN revoked_at IS NULL THEN bound_at ELSE revoked_at END) FROM line_bindings
                 WHERE patient_code=? AND (revoked_at IS NULL OR revoked_reason='wrong_person')), '')
               ORDER BY id DESC LIMIT ?""",
            (patient_code, patient_code, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


# ── Alerts ────────────────────────────────────────────────────────
def add_alert(
    patient_code: str,
    trigger: str,
    level: str,
    source_message_id: int | None,
    notified_channels: list[str] | None = None,
    category: str | None = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO alerts
               (patient_code, trigger, level, source_message_id, ts, notified_channels, category)
               VALUES (?,?,?,?,?,?,?)""",
            (
                patient_code, trigger, level, source_message_id, _now(),
                json.dumps(notified_channels or [], ensure_ascii=False), category,
            ),
        )
        return cur.lastrowid


def add_alert_channels(alert_id: int, channels: list[str]) -> None:
    """背景通知送達後補記管道（line／email），保留原有的 websocket。"""
    with get_conn() as conn:
        row = conn.execute("SELECT notified_channels FROM alerts WHERE id=?", (alert_id,)).fetchone()
        have = json.loads(row["notified_channels"] or "[]")
        conn.execute("UPDATE alerts SET notified_channels=? WHERE id=?",
                     (json.dumps(have + [c for c in channels if c not in have]), alert_id))


_LEVEL_ORDER = {"high": 0, "medium": 1, "info": 2}


def list_alerts(status: str = "open", limit: int = 200) -> list[dict]:
    """護理端警示清單。status：open（未確認）| acked | all。依等級、時間排序（high 優先）。"""
    where = {"open": "WHERE a.ack_at IS NULL", "acked": "WHERE a.ack_at IS NOT NULL", "all": ""}[status]
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT a.id, a.patient_code, a.trigger, a.level, a.category, a.outcome, a.ts, a.notified_channels,
                       a.ack_by, a.ack_at, a.source_message_id, m.content AS message
                FROM alerts a LEFT JOIN messages m ON m.id = a.source_message_id
                {where} ORDER BY a.ts DESC LIMIT ?""", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["notified_channels"] = json.loads(d["notified_channels"] or "[]")
        out.append(d)
    out.sort(key=lambda d: (_LEVEL_ORDER.get(d["level"], 9), d["ts"]))
    return out


def ack_alert(alert_id: int, account: str, outcome: str | None = None) -> str:
    """確認警示。回傳 "ok" | "not_found" | "already"。只寫一次，不可覆蓋（保留第一位確認者與處理結果）。"""
    with get_conn() as conn:
        row = conn.execute("SELECT ack_at FROM alerts WHERE id=?", (alert_id,)).fetchone()
        if row is None:
            return "not_found"
        if row["ack_at"]:
            return "already"
        done = conn.execute("UPDATE alerts SET ack_by=?, ack_at=?, outcome=? WHERE id=? AND ack_at IS NULL",
                            (account, _now(), outcome, alert_id)).rowcount
    return "ok" if done else "already"


def reopen_alert(alert_id: int) -> dict | None:
    """把已結案的警示改回未結案，回傳改之前的內容（無此警示回 None）。處理結果清空、提醒重新計算；電話紀錄保留。"""
    with get_conn() as conn:
        row = conn.execute("SELECT patient_code, ack_by, ack_at, outcome FROM alerts WHERE id=?", (alert_id,)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE alerts SET ack_by=NULL, ack_at=NULL, outcome=NULL, call_reminded_at=NULL, second_notice_at=NULL "
                     "WHERE id=? AND ack_at IS NOT NULL", (alert_id,))
    return dict(row)


# ── 研究者查詢用 ──────────────────────────────────────────────────
def list_sessions_summary() -> list[dict]:
    with get_conn() as conn:
        patients = conn.execute(
            "SELECT DISTINCT patient_code FROM messages"
        ).fetchall()
        out = []
        for p in patients:
            code = p["patient_code"]
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE patient_code=?", (code,)
            ).fetchone()["c"]
            flags = conn.execute(
                "SELECT trigger, level, ts FROM alerts WHERE patient_code=? "
                "AND level IN ('high','medium') ORDER BY ts DESC",     # info（知識庫外提問）不算紅旗
                (code,),
            ).fetchall()
            last = conn.execute(
                "SELECT content FROM messages WHERE patient_code=? ORDER BY id DESC LIMIT 1",
                (code,),
            ).fetchone()
            out.append({
                "patient_code": code,
                "message_count": cnt,
                "red_flags": [dict(f) for f in flags],
                "has_emergency": any(f["level"] == "high" for f in flags),
                "last_message": (last["content"][:50] if last else ""),
            })
        return out


def get_patient_messages(patient_code: str) -> list[dict]:
    """完整對話，含研究人員從後台傳的訊息（role=staff）。"""
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT role, content, ts, channel, redflag_level, answer_quality, delivery_error "
            "FROM messages WHERE patient_code=? ORDER BY id", (patient_code,))]
        staff = [dict(r) for r in conn.execute(
            "SELECT 'staff' AS role, content, ts, account FROM staff_messages WHERE patient_code=? ORDER BY id",
            (patient_code,))]
    return sorted(rows + staff, key=lambda m: m["ts"]) if staff else rows


# ── 症狀評估（Phase 2）────────────────────────────────────────────
def get_assessment_state(patient_code: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT symptom, step, data, updated_at FROM assessment_state WHERE patient_code=?",
            (patient_code,),
        ).fetchone()
    if not row:
        return None
    return {"symptom": row["symptom"], "step": row["step"], "updated_at": row["updated_at"],
            "data": json.loads(row["data"] or "{}")}


def set_assessment_state(patient_code: str, symptom: str, step: str, data: dict) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO assessment_state(patient_code, symptom, step, data, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(patient_code) DO UPDATE SET
                 symptom=excluded.symptom, step=excluded.step,
                 data=excluded.data, updated_at=excluded.updated_at""",
            (patient_code, symptom, step, json.dumps(data, ensure_ascii=False), _now()),
        )


def clear_assessment_state(patient_code: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM assessment_state WHERE patient_code=?", (patient_code,))


def add_symptom_score(patient_code: str, esas_symptom: str, score: int | None,
                      extra: dict | None = None, source: str = "patient_initiated") -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO symptom_scores(patient_code, esas_symptom, score, extra, ts, source)
               VALUES (?,?,?,?,?,?)""",
            (patient_code, esas_symptom, score,
             json.dumps(extra or {}, ensure_ascii=False), _now(), source),
        )
        return cur.lastrowid


def add_quiz_result(patient_code: str, onc_code: str, phase: str, score: int) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO quiz_results(patient_code, onc_code, phase, score, ts) VALUES (?,?,?,?,?)",
            (patient_code, onc_code, phase, score, _now()),
        )
        return cur.lastrowid


def get_symptom_scores(patient_code: str, symptom: str | None = None) -> list[dict]:
    """研究/趨勢用：取某病患的症狀分數（可指定症狀）。"""
    with get_conn() as conn:
        if symptom:
            rows = conn.execute(
                "SELECT esas_symptom, score, extra, ts, source FROM symptom_scores "
                "WHERE patient_code=? AND esas_symptom=? ORDER BY ts",
                (patient_code, symptom),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT esas_symptom, score, extra, ts, source FROM symptom_scores "
                "WHERE patient_code=? ORDER BY ts",
                (patient_code,),
            ).fetchall()
    return [dict(r) for r in rows]
