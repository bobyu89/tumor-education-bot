"""
研究人員從後台傳訊息給病患（訊息為主，緊急時電話備用）。

流程：研究人員在警示旁寫訊息 → 送到病患的 LINE（未綁定 LINE 則等病患登入網頁時顯示）→
病患回覆後，後台看得到，也通知研究人員 → 緊急警示過了 STAFF_REPLY_WAIT_MIN 分鐘仍沒回覆，
系統提醒研究人員改用電話聯絡（系統不會自己打電話）。

- 訊息另存 staff_messages 表，不放進 messages：研究人員寫的內容不會送給外部 AI。
- 病患在「等待回覆」期間說的第一句話視為回覆研究人員：照樣先做紅旗篩檢，但不交給 AI 回答，
  只回固定文字；之後的訊息恢復一般問答。
- LINE「已傳送」只代表 LINE 已接收，系統不知道病患有沒有讀；網頁則以病患端實際顯示為「已讀」。
- 通知研究人員的內容與緊急警示相同原則：只有警示編號與時間。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import binding
import db
import staff_notify
from config import settings
from safety_text import STAFF_QUICK_REPLIES, staff_message
from websocket_manager import manager

MAX_LEN = 1000
AWAIT_WINDOW = timedelta(hours=24)        # 超過就不再把病患的話當成回覆、也不再提醒打電話
SETTLED = ("已經就醫", "已經好多了")           # 病患這樣回覆後，研究人員再補一句關心，不用催打電話
INBOX_WINDOW = timedelta(days=7)          # 病患登入網頁時，往回顯示幾天內的研究人員訊息
CHECK_EVERY_SEC = 30
ONE_WAY = ("info", "review")               # 回答問題或更正：說明完就結案，病患接著問的話仍由 AI 回答


class SendError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _ago(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).isoformat()


# ── 傳送 ──────────────────────────────────────────────────────────
async def send(alert_id: int, text: str, account: str) -> dict:
    """傳訊息給這筆警示的病患。先存檔再傳送：LINE 失敗時病患仍可在網頁看到，後台也看得到原因。"""
    text = (text or "").strip()
    if not text:
        raise SendError(400, "請輸入訊息內容")
    if len(text) > MAX_LEN:
        raise SendError(400, f"訊息請勿超過 {MAX_LEN} 字")
    with db.get_conn() as conn:
        a = conn.execute("SELECT patient_code, level, ack_at FROM alerts WHERE id=?", (alert_id,)).fetchone()
        if a is None:
            raise SendError(404, "無此警示")
        if a["ack_at"]:
            raise SendError(409, "此警示已處理，不能再傳訊息")
        pid, level = a["patient_code"], a["level"]
        mid = conn.execute(
            "INSERT INTO staff_messages(patient_code, alert_id, account, content, ts, via) VALUES (?,?,?,?,?,'web')",
            (pid, alert_id, account, text, db._now())).lastrowid
    # 真人已接手：結束進行中的症狀追問，否則病患的回覆會被當成評估答案
    if level not in ONE_WAY and db.get_assessment_state(pid):
        db.clear_assessment_state(pid)
        db.log_event("assessment_abort", pid, {"by": "staff_message"})

    via, error = "web", None
    line_user = binding.line_for_patient(pid)
    if line_user and binding.is_blocked(line_user):
        error = binding.BLOCKED               # LINE 對封鎖的帳號仍會回「已收下」，傳了也不會到
    elif line_user and staff_notify.line_ready():
        error = await staff_notify.deliver_line(line_user, _line_message(pid, text, level))
        via = "web" if error else "line"
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via=?, error=? WHERE id=?", (via, error, mid))
    db.log_event("staff_message_sent", pid, {"alert_id": alert_id, "message_id": mid, "via": via, "error": error},
                 actor=account)
    return {"id": mid, "via": via, "error": error}


def _contact(pid: str) -> str:
    from chat_service import _contact as contact, _dept_of      # 延遲載入：chat_service 也要用本模組
    return contact(_dept_of(pid))


def _line_message(pid: str, text: str, level: str) -> dict:
    import line_bot                                             # 延遲載入：line_bot → chat_service → 本模組
    return line_bot.build_message(staff_message("line", text, _contact(pid), level), private=True,
                                  quick_replies=STAFF_QUICK_REPLIES.get(level), alt=line_bot.STAFF_ALT)


# ── 病患端 ────────────────────────────────────────────────────────
def awaiting(pid: str) -> dict | None:
    """這位病患目前是否有等待回覆的研究人員訊息（警示未結案、傳出後病患還沒說過話）。"""
    with db.get_conn() as conn:
        row = conn.execute(
            """SELECT s.id, s.alert_id, a.level FROM staff_messages s JOIN alerts a ON a.id = s.alert_id
               WHERE s.patient_code=? AND a.ack_at IS NULL AND a.level NOT IN ('info','review') AND s.ts >= ?
                 AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.patient_code = s.patient_code
                                 AND m.role='patient' AND m.ts > s.ts)
               ORDER BY s.id DESC LIMIT 1""", (pid, _ago(AWAIT_WINDOW))).fetchone()
    return dict(row) if row else None


async def on_reply(pending: dict, pid: str) -> None:
    """病患回覆了：更新開著的後台畫面；緊急警示若沒有人在線上，改以 LINE／email 通知。"""
    delivered = await manager.broadcast_alert(
        {"type": "PATIENT_REPLY", "severity": pending["level"], "patient_id": pid, "alert_id": pending["alert_id"]})
    db.log_event("patient_replied", pid, {"alert_id": pending["alert_id"]})
    if not delivered and pending["level"] == "high":
        staff_notify.run_in_background(staff_notify.notify_text(
            pending["alert_id"], pid, "病人已回覆", "研究對象已回覆您的訊息，請登入管理系統查看。"))


async def on_unreadable(pending: dict, pid: str) -> None:
    """正在等病患回覆時，他傳了照片、語音等系統讀不到的訊息：更新後台畫面；緊急警示沒人在線上就通知。"""
    delivered = await manager.broadcast_alert(
        {"type": "UNREADABLE", "severity": pending["level"], "patient_id": pid, "alert_id": pending["alert_id"]})
    if not delivered and pending["level"] == "high":
        staff_notify.run_in_background(staff_notify.notify_text(
            pending["alert_id"], pid, "請改用電話聯絡", "研究對象傳了系統無法讀取的訊息，請登入管理系統查看，並以電話聯絡。"))


def inbox(pid: str, after: int = 0) -> list[dict]:
    """病患網頁用：近期的研究人員訊息（不回傳研究人員帳號）；取出即記為已讀。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT s.id, s.content, s.ts, s.read_at, a.level FROM staff_messages s JOIN alerts a ON a.id = s.alert_id
               WHERE s.patient_code=? AND s.id>? AND s.ts>=? ORDER BY s.id""",
            (pid, after, _ago(INBOX_WINDOW))).fetchall()
        conn.executemany("UPDATE staff_messages SET read_at=? WHERE id=? AND read_at IS NULL",
                         [(db._now(), r["id"]) for r in rows])
    pending = awaiting(pid)
    contact = _contact(pid) if rows else ""
    return [{"id": r["id"], "ts": r["ts"], "text": staff_message("web", r["content"], contact, r["level"]),
             "quick_replies": STAFF_QUICK_REPLIES.get(r["level"], []) if pending and pending["id"] == r["id"] else []}
            for r in rows]


# ── 後台顯示 ──────────────────────────────────────────────────────
def _state(level: str, sent: list[dict], replies: list[dict], now: datetime) -> tuple[str, int | None]:
    """聯絡狀態與還可等幾分鐘。call＝該打電話了（只有緊急警示）。
    病患回覆後研究人員又傳訊息，就從那一則重新計時：同意書寫的是「訊息傳出 1 小時後還沒有回覆，會改打電話」。"""
    if not sent:
        return "none", None
    answered = replies[-1]["ts"] if replies else ""
    sent = [m for m in sent if m["ts"] > answered]             # 最後一次回覆之後傳的訊息
    if not sent:
        return "replied", None
    if level != "high" or (replies and replies[-1]["content"].strip() in SETTLED):
        return "waiting", None
    if all(m["via"] == "web" and not m["read_at"] for m in sent):
        return "call", 0                                       # LINE 沒送到、網頁也沒看到
    left = settings.STAFF_REPLY_WAIT_MIN - (now - datetime.fromisoformat(sent[0]["ts"])).total_seconds() / 60
    return ("call", 0) if left <= 0 else ("waiting", max(1, round(left)))


def annotate(items: list[dict]) -> None:
    """為 GET /alerts 的每筆警示加上 thread（往返訊息）、contact（狀態）與 contacted（警示後是否已有人聯絡）。"""
    now = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        for a in items:
            sent = [dict(r) for r in conn.execute(
                "SELECT id, account, content, ts, via, error, read_at FROM staff_messages WHERE alert_id=? ORDER BY id",
                (a["id"],))]
            replies = [dict(r) for r in conn.execute(
                "SELECT content, ts FROM messages WHERE patient_code=? AND role='patient' AND ts>? AND ts<=? ORDER BY id",
                (a["patient_code"], sent[0]["ts"], a["ack_at"] or now.isoformat()))] if sent else []
            state, left = _state(a["level"], sent, replies, now)
            a["contact"] = {"state": state, "wait_min": left}
            a["thread"] = sorted([{"who": "staff", **m} for m in sent] + [{"who": "patient", **r} for r in replies],
                                 key=lambda m: m["ts"])[-6:]
            # 同一病患的多筆警示，聯絡一次就算都有人處理中，不重複標逾時
            a["contacted"] = conn.execute("SELECT 1 FROM staff_messages WHERE patient_code=? AND ts>? LIMIT 1",
                                          (a["patient_code"], a["ts"])).fetchone() is not None


# ── 沒回覆 → 提醒改打電話 ─────────────────────────────────────────
def _settled(conn, pid: str, since: str) -> bool:
    row = conn.execute("SELECT content FROM messages WHERE patient_code=? AND role='patient' AND ts>? ORDER BY id DESC LIMIT 1",
                       (pid, since)).fetchone()
    return bool(row) and row["content"].strip() in SETTLED


async def remind_due() -> int:
    """緊急警示的訊息傳出已滿 STAFF_REPLY_WAIT_MIN 分鐘、之後病患沒說過話、尚未結案 → 每一輪提醒一次。回傳提醒筆數。"""
    with db.get_conn() as conn:
        due = conn.execute(
            """SELECT a.id, a.patient_code, a.ts AS alert_ts, MIN(s.ts) AS first_ts FROM alerts a JOIN staff_messages s ON s.alert_id = a.id
               WHERE a.level='high' AND a.ack_at IS NULL
                 AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.patient_code = a.patient_code
                                 AND m.role='patient' AND m.ts > s.ts)
               GROUP BY a.id HAVING first_ts <= ? AND first_ts >= ?
                 AND (a.call_reminded_at IS NULL OR a.call_reminded_at < first_ts)""",
            (_ago(timedelta(minutes=settings.STAFF_REPLY_WAIT_MIN)), _ago(AWAIT_WINDOW))).fetchall()
        due = [r for r in due if not _settled(conn, r["patient_code"], r["alert_ts"])]
        for r in due:                       # 先記下再通知：重啟或重複執行也只提醒一次
            conn.execute("UPDATE alerts SET call_reminded_at=? WHERE id=?", (db._now(), r["id"]))
    for r in due:
        await manager.broadcast_alert({"type": "CALL_NEEDED", "severity": "high",
                                       "patient_id": r["patient_code"], "alert_id": r["id"]})
        db.log_event("call_reminder", r["patient_code"], {"alert_id": r["id"]})
        await staff_notify.notify_text(
            r["id"], r["patient_code"], "請改用電話聯絡",
            f"訊息已傳出 {settings.STAFF_REPLY_WAIT_MIN} 分鐘，研究對象尚未回覆，請以電話聯絡，處理後按「已處理好了」。")
    return len(due)


async def remind_loop() -> None:
    """伺服器啟動後常駐；以資料庫為準，重啟後會接續未完成的提醒。"""
    while True:
        try:
            await remind_due()
        except Exception:
            logging.exception("[staff_chat] 檢查未回覆訊息時發生錯誤")
        await asyncio.sleep(CHECK_EVERY_SEC)
