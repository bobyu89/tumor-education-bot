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
import study
from config import settings
from safety_text import STAFF_QUICK_REPLIES, staff_message
from websocket_manager import manager

MAX_LEN = 1000
_SEEN_AT = "(CASE s.via WHEN 'line' THEN s.ts ELSE s.read_at END)"      # 病患最早什麼時候看得到；沒送到 LINE、也沒打開網頁＝NULL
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


def _is_wrong_person(conn, pid: str, alert_id: int) -> bool:
    return alert_id in study.wrong_alerts(conn, pid, study.wrong_periods(conn).get(pid, []))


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
        if _is_wrong_person(conn, pid, alert_id):
            raise SendError(409, f"這則是綁錯人期間傳來的，不是 {pid} 本人，不能傳訊息給 {pid}")
        if binding.is_ended(pid):
            raise SendError(409, f"{pid} 已結束參加，不能再傳訊息。需要時請打電話")
        mid = conn.execute(
            "INSERT INTO staff_messages(patient_code, alert_id, account, content, ts, via) VALUES (?,?,?,?,?,'web')",
            (pid, alert_id, account, text, db._now())).lastrowid
    via, error = "web", None
    line_user = binding.line_for_patient(pid)
    if line_user and binding.is_blocked(line_user):
        error = binding.BLOCKED               # LINE 對封鎖的帳號仍會回「已收下」，傳了也不會到
    elif line_user and staff_notify.line_ready():
        error = await staff_notify.deliver_line(line_user, _line_message(pid, text, level, a["category"]))
        via = "web" if error else "line"
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via=?, error=? WHERE id=?", (via, error, mid))
    db.log_event("staff_message_sent", pid, {"alert_id": alert_id, "message_id": mid, "via": via, "error": error},
                 actor=account)
    # 真人已接手：結束進行中的症狀追問，否則病患的回覆會被當成評估答案。還沒看到訊息的，等他看到並回覆時再結束
    if via == "line" and level not in ONE_WAY:
        from chat_service import settle_assessment      # 延遲載入：chat_service 也要用本模組
        await settle_assessment(pid, "staff_message")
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
        if len(targets) > 1 and any(_is_wrong_person(conn, a["patient_code"], a["id"]) for a in targets):
            raise SendError(400, "其中一筆是綁錯的人傳的，不是同一個人，請分開結案")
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
    """這位病患目前是否有等待回覆的研究人員訊息：警示未結案、病患看得到這則訊息、之後病患還沒說過話、也還沒用電話聯絡上。
    沒送到的訊息不算：病患接著說的是別的事，要照常回答。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            f"""SELECT s.id, s.alert_id, a.level, s.ts, s.via FROM staff_messages s JOIN alerts a ON a.id = s.alert_id
               WHERE s.patient_code=? AND a.ack_at IS NULL AND a.level NOT IN ('info','review') AND s.ts >= ? AND {_SEEN_AT} IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.patient_code = s.patient_code
                                 AND m.role='patient' AND m.ts > {_SEEN_AT})
               ORDER BY a.level='high' DESC, s.id DESC""", (pid, _ago(AWAIT_WINDOW))).fetchall()      # 同時等兩筆時，當作回覆緊急的那筆
        if not rows:
            return None
        periods = study.wrong_periods(conn).get(pid, [])
        wrong = study.wrong_alerts(conn, pid, periods)
        calls = [c for c in conn.execute("SELECT alert_id, ts, result FROM contact_log WHERE patient_code=? ORDER BY id", (pid,))
                 if c["alert_id"] not in wrong]
    talked = calls[-1]["ts"] if calls and calls[-1]["result"] in REACHED else ""      # 按錯再記的，以最後一次為準
    for r in rows:      # 綁錯人期間傳出去的，是別人看到的
        if r["ts"] > talked and r["alert_id"] not in wrong and not (r["via"] == "line" and study.within(periods, r["ts"])):
            return {"id": r["id"], "alert_id": r["alert_id"], "level": r["level"]}
    return None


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
    病患回覆或電話接通後研究人員又傳訊息，就從那一則重新計時：同意書寫「訊息傳出 1 小時後還沒有回覆，會改打電話」。
    sent 的 seen_at＝病患最早什麼時候看得到，None＝沒有送到。"""
    got = [c["ts"] for c in calls if c["result"] in REACHED]
    on_phone = bool(calls) and calls[-1]["result"] in REACHED
    self_harm = a["category"] == "self_harm"
    if self_harm and not on_phone:      # 傳過訊息、病患回覆過，都還是要通上電話；按錯再記的以最後一次為準
        since = max(got, default="")
        return "call", 0, "no_answer" if calls else "self_harm", [m for m in sent + calls if m["ts"] > since]
    replied, talked = max((r["ts"] for r in replies), default=""), got[-1] if on_phone else ""
    last_sent = sent[-1]["ts"] if sent else ""
    # 看得到訊息以後說的第一句話才是回覆研究人員（和 awaiting 相同）；之後問 AI 別的問題，沒接的電話還是要再打
    answered = max((next((r["ts"] for r in replies if r["ts"] > m["seen_at"]), "") for m in sent if m["seen_at"]), default="")
    # 沒送到的訊息，病患說什麼都不算回覆它；之後另外聯絡上（電話接通、另一則有送到）才算過去。
    # 電話接通以前傳的訊息，病患後來才打開網頁看到，也不必再等他回覆
    later = max([talked, *(m["ts"] for m in sent if m["seen_at"])], default="")
    sent = [m for m in sent if m["ts"] > (talked if m["seen_at"] else later) and (not m["seen_at"] or m["seen_at"] > replied)]
    missed = [c for c in calls if c["ts"] > max([*got, answered], default="") and c["result"] not in REACHED]
    open_ = sent + missed
    if missed:
        return "call", 0, "no_answer", open_
    if not sent:
        if on_phone and got[-1] > last_sent:
            return "reached", None, None, []
        if replies:
            return "replied", None, None, []
        if a["wrong_person"] and a["level"] == "high":         # LINE 已經解除，只能查出是誰再打電話
            return "call", 0, "wrong_person", []
        if a["ended"] and a["level"] == "high":                # 結束參加：LINE 已解除，傳不了訊息，也等不到回覆
            return "call", 0, "ended", []
        return ("call", 0, "bot_failed", []) if failed else ("none", None, None, [])
    settled = replies and replies[-1]["content"].strip() in SETTLED and not self_harm
    if a["level"] in ONE_WAY or (settled and a["level"] == "high"):
        return "waiting", None, None, open_
    unseen = not any(m["seen_at"] for m in sent)               # LINE 沒送到、網頁也沒看到
    if a["level"] == "high" or unseen:
        why = "wrong_person" if a["wrong_person"] else "ended" if a["ended"] else "not_delivered" if unseen else None
        if why:
            return "call", 0, why, open_
    if a["level"] != "high":
        return "waiting", None, None, open_
    left = settings.STAFF_REPLY_WAIT_MIN - (now - datetime.fromisoformat(sent[0]["ts"])).total_seconds() / 60
    return ("call", 0, "no_reply", open_) if left <= 0 else ("waiting", max(1, round(left)), None, open_)


def _history(conn, pid: str, periods: list[tuple[str, str]]) -> dict:
    """這位病患的全部聯絡紀錄，標出哪些屬於綁錯的人（wrong）。"""
    wrong = study.wrong_alerts(conn, pid, periods)
    sent = [dict(r) for r in conn.execute(
        f"SELECT s.id, s.alert_id, s.account, s.content, s.ts, s.via, s.error, s.read_at, {_SEEN_AT} AS seen_at, a.level "
        "FROM staff_messages s JOIN alerts a ON a.id = s.alert_id WHERE s.patient_code=? ORDER BY s.id", (pid,))]
    calls = [dict(r) for r in conn.execute(
        "SELECT alert_id, account, ts, result FROM contact_log WHERE patient_code=? ORDER BY id", (pid,))]
    for m in sent:      # 綁錯人期間用 LINE 傳出去的，病患本人沒有看到
        if m["via"] == "line" and study.within(periods, m["ts"]) != (m["alert_id"] in wrong):
            m["seen_at"] = None
    return {"wrong": wrong, "sent": sent, "calls": calls, "ended": binding.is_ended(pid)}


def annotate(items: list[dict], now: datetime | None = None) -> None:
    """為每筆警示加上：thread（往返訊息與電話）、contact（聯絡狀態）、phone（為什麼要打、幾通沒接）、
    contacted（警示後是否真的聯絡過）、touched（有沒有人動過，包括沒送到的訊息）、
    wrong_person（是不是綁錯的人傳的）、others（同一位病患其他未結案的緊急警示）。"""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)      # 資料庫的時間是 UTC 文字，比較前要同一時區
    seen: dict[str, dict] = {}
    with db.get_conn() as conn:
        all_periods = study.wrong_periods(conn) if items else {}
        for a in items:
            pid, end = a["patient_code"], a["ack_at"] or now.isoformat()
            periods = all_periods.get(pid, [])
            if pid not in seen:
                seen[pid] = _history(conn, pid, periods)
            h = seen[pid]
            a["wrong_person"] = bad = a["id"] in h["wrong"]
            a["ended"] = h["ended"] and not bad
            same = lambda c: c["alert_id"] == a["id"] or not bad and c["alert_id"] not in h["wrong"]      # 是不是同一個人的聯絡
            sent = [m for m in h["sent"] if m["alert_id"] == a["id"]]
            # 電話是打給人的：同一位病患的每一筆警示都看得到，不必各打一次
            calls = [] if a["level"] in ONE_WAY else [c for c in h["calls"] if a["ts"] < c["ts"] <= end and same(c)]
            # 病患看得到訊息以後說的話才算回覆。沒接到電話之後問的問題，不是在回覆研究人員
            start = min((m["seen_at"] for m in sent if m["seen_at"]), default=None)
            replies = [dict(r) for r in conn.execute(
                "SELECT content, ts, channel FROM messages WHERE patient_code=? AND role='patient' AND ts>? AND ts<=? ORDER BY id", (pid, start, end))
                if (r["channel"] != "web" and study.within(periods, r["ts"])) == bad] if start else []      # 網頁傳的一定是本人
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
            show = lambda who, m: {"who": who, **{k: v for k, v in m.items() if k not in ("alert_id", "level", "seen_at", "channel")}}
            a["thread"] = sorted([show("staff", m) for m in sent] + [show("patient", r) for r in replies]
                                 + [show("call", c) for c in calls], key=lambda m: m["ts"])[-10:]
            # 同一病患的多筆警示，聯絡一次就算都有人處理中，不重複標逾時。沒送到的訊息不算聯絡過；
            # 回答別的問題（沒答到、更正）也不算，那時不一定知道他另外說了緊急的事
            a["contacted"] = any(c["ts"] > a["ts"] and same(c) for c in h["calls"]) or any(
                m["seen_at"] and m["ts"] > a["ts"] and same(m) and (m["alert_id"] == a["id"] or m["level"] not in ONE_WAY)
                for m in h["sent"])
            a["touched"] = a["contacted"] or bool(sent)
            # others 的 reached：那一筆之後，最後一通電話是否接通（比它更早的電話不算）
            a["others"] = [{k: r[k] for k in ("id", "trigger", "category")} | {"reached": next(
                (c["result"] in REACHED for c in reversed(h["calls"]) if c["ts"] > r["ts"] and same(c)), False)} for r in conn.execute(
                "SELECT id, trigger, category, ts FROM alerts WHERE patient_code=? AND level='high' AND ack_at IS NULL AND id<>? ORDER BY id",
                (pid, a["id"])) if r["id"] not in h["wrong"]] if a["level"] == "high" and not a["ack_at"] and not bad else []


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
    from chat_service import finish_silent      # 延遲載入：chat_service 也要用本模組
    first = True
    while True:
        jobs = (finish_silent, remind_due, staff_notify.second_notice, staff_notify.morning_notice)
        for job in (staff_notify.resend_missed, *jobs) if first else jobs:      # 補送只在啟動時：平常可能正在傳送中
            try:
                await job()
            except Exception:
                logging.exception("[staff_chat] 定時檢查 %s 發生錯誤", job.__name__)
        first = False
        await asyncio.sleep(CHECK_EVERY_SEC)
