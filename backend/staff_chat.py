"""
研究人員從後台傳訊息給病患（訊息為主，緊急時電話備用）。

流程：研究人員在警示旁寫訊息 → 送到病患的 LINE（未綁定 LINE 則等病患登入網頁時顯示）→
病患回覆後，後台看得到，也通知研究人員 → 緊急警示過了 STAFF_REPLY_WAIT_MIN 分鐘仍沒回覆，
系統提醒研究人員改用電話聯絡（系統不會自己打電話）→ 研究人員記錄每通電話的結果（contact_log）→
選處理結果結案。有傷害自己想法的病患（alerts.category=self_harm）一開始就請研究人員打電話。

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
import service_hours
import staff_notify
from config import settings
from safety_text import STAFF_QUICK_REPLIES, staff_message
from websocket_manager import manager

MAX_LEN = 1000
AWAIT_WINDOW = timedelta(hours=24)        # 超過就不再把病患的話當成回覆
SETTLED = ("已經就醫", "已經好多了")           # 病患這樣回覆後，研究人員再補一句關心，不用催打電話
INBOX_WINDOW = timedelta(days=7)          # 病患登入網頁時，往回顯示幾天內的研究人員訊息
CHECK_EVERY_SEC = 30
ONE_WAY = ("info", "review")               # 回答問題或更正：說明完就結案，病患接著問的話仍由 AI 回答
REACHED = ("reached", "emergency_reached")
CALL_RESULTS = {"reached": "接通", "no_answer": "沒接",
                "emergency_reached": "已聯絡緊急聯絡人", "emergency_no_answer": "緊急聯絡人沒接"}
OUTCOMES = {"got_care": "已就醫", "improved": "症狀緩解", "team_contacted": "已聯絡醫療團隊",
            "unreachable": "聯絡不到", "false_alarm": "誤判"}


class SendError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _ago(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).isoformat()


def _open_alert(conn, alert_id: int) -> dict:
    a = conn.execute("SELECT id, patient_code, level, category, ack_at FROM alerts WHERE id=?", (alert_id,)).fetchone()
    if a is None:
        raise SendError(404, "無此警示")
    if a["ack_at"]:
        raise SendError(409, "此警示已由其他人處理")
    return dict(a)


def _replies_for(level: str, category: str | None) -> list[str]:
    return STAFF_QUICK_REPLIES.get("self_harm" if category == "self_harm" else level, [])


# ── 傳送 ──────────────────────────────────────────────────────────
async def send(alert_id: int, text: str, account: str) -> dict:
    """傳訊息給這筆警示的病患。先存檔再傳送：LINE 失敗時病患仍可在網頁看到，後台也看得到原因。"""
    text = (text or "").strip()
    if not text:
        raise SendError(400, "請輸入訊息內容")
    if len(text) > MAX_LEN:
        raise SendError(400, f"訊息請勿超過 {MAX_LEN} 字")
    with db.get_conn() as conn:
        a = _open_alert(conn, alert_id)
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
    if line_user and staff_notify.line_ready():
        error = await staff_notify.deliver_line(line_user, _line_message(pid, text, level, a["category"]))
        via = "web" if error else "line"
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via=?, error=? WHERE id=?", (via, error, mid))
    db.log_event("staff_message_sent", pid, {"alert_id": alert_id, "message_id": mid, "via": via, "error": error},
                 actor=account)
    return {"id": mid, "via": via, "error": error}


def _contact(pid: str) -> str:
    from chat_service import _contact as contact, _dept_of      # 延遲載入：chat_service 也要用本模組
    return contact(_dept_of(pid))


def _line_message(pid: str, text: str, level: str, category: str | None) -> dict:
    import line_bot                                             # 延遲載入：line_bot → chat_service → 本模組
    return line_bot.build_message(staff_message("line", text, _contact(pid), level), private=True,
                                  quick_replies=_replies_for(level, category), alt=line_bot.STAFF_ALT)


# ── 電話、自傷標記與結案 ──────────────────────────────────────────
def log_call(alert_id: int, result: str, account: str) -> None:
    """記錄一通電話的結果。只增不改：按錯時再記一次正確的，以最後一次為準。"""
    with db.get_conn() as conn:
        a = _open_alert(conn, alert_id)
        if a["level"] in ONE_WAY:
            raise SendError(400, "只有緊急與不舒服需要記錄電話")
        conn.execute("INSERT INTO contact_log(alert_id, patient_code, account, ts, result) VALUES (?,?,?,?,?)",
                     (alert_id, a["patient_code"], account, db._now(), result))
    db.log_event("call_logged", a["patient_code"], {"alert_id": alert_id, "result": result}, actor=account)


def mark_self_harm(alert_id: int, account: str) -> None:
    """AI 判斷的急症沒有分類，由研究人員看過內容後標成自傷，改用自傷的處理步驟。"""
    with db.get_conn() as conn:
        a = _open_alert(conn, alert_id)
        if a["level"] != "high":
            raise SendError(400, "只有緊急警示可以標成自傷")
        conn.execute("UPDATE alerts SET category='self_harm' WHERE id=?", (alert_id,))
    db.log_event("alert_self_harm", a["patient_code"], {"alert_id": alert_id, "before": a["category"]}, actor=account)


def close(alert_id: int, account: str, outcome: str | None = None, process_started: bool = False,
          also: list[int] = ()) -> list[int]:
    """結案，回傳結案的編號。緊急要有處理結果；自傷要確認已啟動院內流程（誤判除外）。
    also：同一位病患一起結案的其他緊急警示，由畫面帶來研究人員看到的編號，之後才進來的新警示不會被一起關掉。"""
    with db.get_conn() as conn:
        first = _open_alert(conn, alert_id)
        targets = [first]
        for i in dict.fromkeys(also):
            a = conn.execute("SELECT id, patient_code, level, category, ack_at FROM alerts WHERE id=?", (i,)).fetchone()
            if a is None or a["patient_code"] != first["patient_code"] or a["level"] != "high" or first["level"] != "high":
                raise SendError(400, "只能一起結案同一位病人的緊急警示")
            if not a["ack_at"] and i != alert_id:
                targets.append(dict(a))
    if first["level"] in ONE_WAY:
        outcome = None
    if first["level"] == "high" and not outcome:
        raise SendError(400, "請選擇處理結果")
    self_harm = any(a["category"] == "self_harm" for a in targets)
    if self_harm and outcome != "false_alarm" and not process_started:
        raise SendError(400, "請先啟動院內自殺防治流程，再勾選確認")
    closed = []
    for a in targets:
        if db.ack_alert(a["id"], account, outcome) != "ok":
            continue                                            # 剛好被別人先結案
        closed.append(a["id"])
        db.log_event("ack_alert", a["patient_code"], {"alert_id": a["id"], "outcome": outcome,
                     **({"process_started": process_started} if a["category"] == "self_harm" else {})}, actor=account)
    if alert_id not in closed:
        raise SendError(409, "此警示已由其他人處理")
    return closed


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


def inbox(pid: str, after: int = 0) -> list[dict]:
    """病患網頁用：近期的研究人員訊息（不回傳研究人員帳號）；取出即記為已讀。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT s.id, s.content, s.ts, s.read_at, a.level, a.category FROM staff_messages s JOIN alerts a ON a.id = s.alert_id
               WHERE s.patient_code=? AND s.id>? AND s.ts>=? ORDER BY s.id""",
            (pid, after, _ago(INBOX_WINDOW))).fetchall()
        conn.executemany("UPDATE staff_messages SET read_at=? WHERE id=? AND read_at IS NULL",
                         [(db._now(), r["id"]) for r in rows])
    pending = awaiting(pid)
    contact = _contact(pid) if rows else ""
    return [{"id": r["id"], "ts": r["ts"], "text": staff_message("web", r["content"], contact, r["level"]),
             "quick_replies": _replies_for(r["level"], r["category"]) if pending and pending["id"] == r["id"] else []}
            for r in rows]


# ── 後台顯示 ──────────────────────────────────────────────────────
def _state(a: dict, sent: list[dict], replies: list[dict], calls: list[dict], failed: bool,
           now: datetime) -> tuple[str, int | None, str | None, list[dict]]:
    """聯絡狀態、還可等幾分鐘、為什麼要打電話、還沒得到回應的聯絡（訊息與沒接的電話）。
    none 還沒聯絡／waiting 等回覆／replied 已回覆／reached 電話已聯絡上／call 該打電話了。
    病患回覆或電話接通後研究人員又傳訊息，就從那一則重新計時：同意書寫「訊息傳出 1 小時後還沒有回覆，會改打電話」。"""
    got = [c["ts"] for c in calls if c["result"] in REACHED]
    self_harm = a["category"] == "self_harm"
    if self_harm and not got:                                  # 傳過訊息、病患回覆過，都還是要通上電話
        return "call", 0, "no_answer" if calls else "self_harm", sent + calls
    answered = max([*got, *(r["ts"] for r in replies)], default="")
    last_sent = sent[-1]["ts"] if sent else ""
    sent = [m for m in sent if m["ts"] > answered]
    missed = [c for c in calls if c["ts"] > answered and c["result"] not in REACHED]
    open_ = sent + missed
    if missed:
        return "call", 0, "no_answer", open_
    if not sent:
        if got and got[-1] > last_sent:
            return "reached", None, None, []
        if replies:
            return "replied", None, None, []
        return ("call", 0, "bot_failed", []) if failed else ("none", None, None, [])
    settled = replies and replies[-1]["content"].strip() in SETTLED and not self_harm
    if a["level"] in ONE_WAY or (settled and a["level"] == "high"):
        return "waiting", None, None, open_
    if all(m["via"] == "web" and not m["read_at"] for m in sent):
        return "call", 0, "not_delivered", open_               # LINE 沒送到、網頁也沒看到
    if a["level"] != "high":
        return "waiting", None, None, open_
    left = settings.STAFF_REPLY_WAIT_MIN - (now - datetime.fromisoformat(sent[0]["ts"])).total_seconds() / 60
    return ("call", 0, "no_reply", open_) if left <= 0 else ("waiting", max(1, round(left)), None, open_)


def annotate(items: list[dict], now: datetime | None = None) -> None:
    """為每筆警示加上：thread（往返訊息與電話）、contact（聯絡狀態）、phone（為什麼要打、幾通沒接）、
    contacted（警示後是否真的聯絡過）、others（同一位病患其他未結案的緊急警示）。"""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)      # 資料庫的時間是 UTC 文字，比較前要同一時區
    with db.get_conn() as conn:
        for a in items:
            pid, end = a["patient_code"], a["ack_at"] or now.isoformat()
            sent = [dict(r) for r in conn.execute(
                "SELECT id, account, content, ts, via, error, read_at FROM staff_messages WHERE alert_id=? ORDER BY id",
                (a["id"],))]
            # 電話是打給人的：同一位病患的每一筆警示都看得到，不必各打一次
            calls = [] if a["level"] in ONE_WAY else [dict(r) for r in conn.execute(
                "SELECT account, ts, result FROM contact_log WHERE patient_code=? AND ts>? AND ts<=? ORDER BY id",
                (pid, a["ts"], end))]
            start = min([m["ts"] for m in sent[:1]] + [c["ts"] for c in calls if c["result"] not in REACHED][:1], default=None)
            replies = [dict(r) for r in conn.execute(
                "SELECT content, ts FROM messages WHERE patient_code=? AND role='patient' AND ts>? AND ts<=? ORDER BY id",
                (pid, start, end))] if start else []
            # 緊急指引本身沒送到 LINE：病患什麼都沒收到，直接打電話
            failed = a["level"] == "high" and conn.execute(
                "SELECT 1 FROM messages WHERE reply_to=? AND role='bot' AND delivery_error IS NOT NULL LIMIT 1",
                (a["source_message_id"],)).fetchone() is not None
            state, left, why, open_ = _state(a, sent, replies, calls, failed, now)
            missed = [m for m in open_ if "result" in m]
            a["contact"] = {"state": state, "wait_min": left}
            a["phone"] = {"why": why, "missed": sum(c["result"] == "no_answer" for c in missed),
                          "last": missed[-1]["result"] if missed else None, "last_ts": missed[-1]["ts"] if missed else "",
                          "waiting_since": next((m["ts"] for m in open_ if "via" in m), None)}
            a["thread"] = sorted([{"who": "staff", **m} for m in sent] + [{"who": "patient", **r} for r in replies]
                                 + [{"who": "call", **c} for c in calls], key=lambda m: m["ts"])[-10:]
            # 同一病患的多筆警示，聯絡一次就算都有人處理中，不重複標逾時。沒送到的訊息不算聯絡過
            a["contacted"] = conn.execute(
                """SELECT 1 FROM staff_messages WHERE patient_code=? AND ts>? AND (via='line' OR read_at IS NOT NULL)
                   UNION ALL SELECT 1 FROM contact_log WHERE patient_code=? AND ts>? LIMIT 1""",
                (pid, a["ts"], pid, a["ts"])).fetchone() is not None
            a["others"] = [dict(r) for r in conn.execute(
                "SELECT id, trigger, category FROM alerts WHERE patient_code=? AND level='high' AND ack_at IS NULL AND id<>? ORDER BY id",
                (pid, a["id"]))] if a["level"] == "high" and not a["ack_at"] else []


# ── 沒回覆 → 提醒改打電話 ─────────────────────────────────────────
async def remind_due(now: datetime | None = None) -> int:
    """緊急警示的訊息傳出已滿 STAFF_REPLY_WAIT_MIN 分鐘、畫面顯示該打電話而還沒有人打 → 每一輪提醒一次。回傳提醒筆數。
    下班後才到時間的，等下一個上班時間再提醒：那時才有人能打。"""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not service_hours.in_service(now):
        return 0
    with db.get_conn() as conn:
        items = [dict(r) for r in conn.execute(
            "SELECT id, patient_code, level, category, ts, ack_at, source_message_id, call_reminded_at "
            "FROM alerts WHERE level='high' AND ack_at IS NULL ORDER BY id")]
    annotate(items, now)
    limit = (now - timedelta(minutes=settings.STAFF_REPLY_WAIT_MIN)).isoformat()
    due = [a for a in items if a["contact"]["state"] == "call" and (since := a["phone"]["waiting_since"])
           and since <= limit and a["phone"]["last_ts"] < since and (a["call_reminded_at"] or "") < since]
    with db.get_conn() as conn:             # 先記下再通知：重啟或重複執行也只提醒一次
        conn.executemany("UPDATE alerts SET call_reminded_at=? WHERE id=?", [(now.isoformat(), a["id"]) for a in due])
    for a in due:
        await manager.broadcast_alert({"type": "CALL_NEEDED", "severity": "high",
                                       "patient_id": a["patient_code"], "alert_id": a["id"]})
        db.log_event("call_reminder", a["patient_code"], {"alert_id": a["id"]})
        await staff_notify.notify_text(
            a["id"], a["patient_code"], "請改用電話聯絡",
            f"訊息已傳出超過 {settings.STAFF_REPLY_WAIT_MIN} 分鐘，還沒有聯絡上研究對象，請以電話聯絡，處理後按「已處理好了」。")
    return len(due)


async def remind_loop() -> None:
    """伺服器啟動後常駐；以資料庫為準，重啟後會接續未完成的提醒。"""
    first = True
    while True:
        jobs = (remind_due, staff_notify.second_notice, staff_notify.morning_notice)
        for job in (staff_notify.resend_missed, *jobs) if first else jobs:      # 補送只在啟動時：平常可能正在傳送中
            try:
                await job()
            except Exception:
                logging.exception("[staff_chat] 定時檢查 %s 發生錯誤", job.__name__)
        first = False
        await asyncio.sleep(CHECK_EVERY_SEC)
