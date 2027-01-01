"""
緊急（HIGH）警示自動通知研究人員：LINE 推播與 email。

護理端網頁的即時警示只有「當下開著頁面的人」收得到；這個模組補上頁面沒開時的通知。

- 只通知 HIGH。MEDIUM 與待處理提問仍在「未確認警示」清單，避免通知太多而被忽略。
  服務時段內過了 45 分鐘沒有人聯絡，再通知一次；每個上班日早上另傳一則只有件數的狀態通知。
- 訊息只寫警示編號與時間（或件數），不含病患代號、症狀或對話內容 —— LINE 與信箱是院外服務，
  手機鎖定畫面也可能被旁人看到。內容一律登入管理系統後查看。
- 在背景傳送，不延後病患收到就醫指引的時間；失敗會重試，仍失敗則留紀錄並在護理端畫面顯示。
- 「已傳送」只代表 LINE／郵件伺服器已接收，不代表有人看到；是否處理以網頁上的「已處理」為準。

通知對象（staff_contacts 表）由管理者在網頁設定：
  email —— 直接填地址
  line  —— 發一組一次性代碼，研究人員加入同一個官方帳號後輸入代碼完成設定
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import smtplib
import ssl
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx

import binding
import db
import service_hours
from config import settings
from websocket_manager import manager

LINE_PUSH = "https://api.line.me/v2/bot/message/push"
RETRY_DELAYS = (2, 10)                    # 第一次失敗後隔幾秒再試（共 3 次）
REPEAT_WINDOW = timedelta(minutes=5)      # 同一病患的前一則緊急警示剛通知過且尚未處理 → 不重複傳
TAIPEI = timezone(timedelta(hours=8))
EMAIL_RE = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+")
CHANNEL_NAME = {"line": "LINE", "email": "email"}

_tasks: set[asyncio.Task] = set()         # 保留參照，避免背景工作在完成前被回收


class NotifyError(Exception):
    """傳送失敗。retry：再試一次可能會成功（逾時、對方伺服器錯誤）。訊息不含收件地址。"""
    def __init__(self, reason: str, retry: bool = False):
        super().__init__(reason)
        self.retry = retry


# ── 設定狀態 ──────────────────────────────────────────────────────
def line_ready() -> bool:
    return bool(settings.LINE_CHANNEL_SECRET and settings.LINE_CHANNEL_ACCESS_TOKEN)


def email_ready() -> bool:
    return bool(settings.SMTP_HOST and settings.SMTP_FROM)


def _ready(channel: str) -> bool:
    return line_ready() if channel == "line" else email_ready()


# ── 通知對象 ──────────────────────────────────────────────────────
def add_contact(label: str, channel: str, address: str | None, by: str) -> dict:
    """新增通知對象。line 會回傳一次性代碼（只出現這一次，資料庫只存雜湊）。"""
    label = (label or "").strip()
    if not label:
        raise ValueError("請填寫稱呼，例如「研究護理師」")
    now = datetime.now(timezone.utc)
    code = code_hash = expires = None
    if channel == "email":
        address = (address or "").strip()
        if not EMAIL_RE.fullmatch(address):
            raise ValueError("email 格式不正確")
        if any(c["channel"] == "email" and c["address"].lower() == address.lower() for c in _active()):
            raise ValueError("這個 email 已經在通知名單中")
    elif channel == "line":
        address = None
        code = "".join(secrets.choice(binding.ALPHABET) for _ in range(binding.CODE_LEN))
        code_hash, expires = binding._hash(code), (now + binding.CODE_TTL).isoformat()
    else:
        raise ValueError("通知方式只能是 line 或 email")
    with db.get_conn() as conn:
        cid = conn.execute(
            "INSERT INTO staff_contacts(label, channel, address, code_hash, code_expires_at, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (label, channel, address, code_hash, expires, by, now.isoformat())).lastrowid
    db.log_event("staff_contact_added", None, {"contact_id": cid, "channel": channel}, actor=by)
    out = {"id": cid, "label": label, "channel": channel}
    if code:
        out |= {"code": f"{code[:4]}-{code[4:]}", "expires_at": expires}
    return out


def remove_contact(contact_id: int, by: str) -> bool:
    with db.get_conn() as conn:
        n = conn.execute("UPDATE staff_contacts SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                         (db._now(), contact_id)).rowcount
    if n:
        db.log_event("staff_contact_removed", None, {"contact_id": contact_id}, actor=by)
    return n > 0


def _active() -> list[dict]:
    """可以收到通知的對象（LINE 要已輸入代碼）。"""
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, label, channel, address FROM staff_contacts "
            "WHERE revoked_at IS NULL AND address IS NOT NULL ORDER BY id")]


def _mask(channel: str, address: str | None) -> str:
    if channel != "email" or not address:
        return ""
    name, _, domain = address.partition("@")
    return f"{name[:2]}***@{domain}"


def list_contacts() -> list[dict]:
    """管理者用。不回傳 LINE userId，email 只顯示部分。"""
    now = db._now()
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM staff_contacts WHERE revoked_at IS NULL ORDER BY id").fetchall()
    return [{"id": r["id"], "label": r["label"], "channel": r["channel"],
             "address": _mask(r["channel"], r["address"]), "code_expires_at": r["code_expires_at"],
             "status": "active" if r["address"] else "pending" if r["code_expires_at"] > now else "expired"}
            for r in rows]


def is_staff_line(line_user_id: str) -> bool:
    return any(c["channel"] == "line" and c["address"] == line_user_id for c in _active())


def redeem_line(line_user_id: str, raw_code: str) -> bool:
    """研究人員在 LINE 輸入代碼。輸錯次數由 binding.redeem 統一計算（這裡沒對到就交給它）。"""
    if binding._recent_failures(line_user_id) >= binding.MAX_FAILS:
        return False
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM staff_contacts WHERE channel='line' AND address IS NULL AND revoked_at IS NULL "
            "AND code_hash=? AND code_expires_at > ?",
            (binding._hash(binding.normalize(raw_code)), db._now())).fetchone()
        if not row or conn.execute(
                "UPDATE staff_contacts SET address=?, bound_at=?, code_hash=NULL WHERE id=? AND address IS NULL",
                (line_user_id, db._now(), row["id"])).rowcount != 1:
            return False
    db.log_event("staff_line_bound", None, {"contact_id": row["id"]}, actor=f"line:{line_user_id}")
    return True


def drop_line(line_user_id: str) -> None:
    """研究人員封鎖官方帳號後就收不到通知 → 從名單移除，讓管理畫面如實顯示。"""
    with db.get_conn() as conn:
        n = conn.execute("UPDATE staff_contacts SET revoked_at=? "
                         "WHERE channel='line' AND address=? AND revoked_at IS NULL",
                         (db._now(), line_user_id)).rowcount
    if n:
        db.log_event("staff_line_unfollowed", None, {}, actor=f"line:{line_user_id}")


# ── 傳送 ──────────────────────────────────────────────────────────
def compose(alert_id: int, ts: str, title: str = "緊急警示",
            body: str = "有研究對象觸發緊急警示。請登入管理系統查看內容並依流程聯絡，處理後按「已處理好了」。") -> str:
    when = datetime.fromisoformat(ts).astimezone(TAIPEI).strftime("%m/%d %H:%M")
    text = f"【{title}】編號 {alert_id}（{when}）\n{body}"
    return f"{text}\n{settings.SITE_URL}" if settings.SITE_URL else text


async def _send_line(user_id: str, message: dict, retry_key: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(LINE_PUSH, json={"to": user_id, "messages": [message]},
                                  headers={"Authorization": f"Bearer {settings.LINE_CHANNEL_ACCESS_TOKEN}",
                                           "X-Line-Retry-Key": retry_key})   # 同一把鑰匙重試，LINE 不會重複送
    except httpx.HTTPError as e:
        raise NotifyError(f"連線失敗（{type(e).__name__}）", retry=True)
    if r.status_code in (200, 409):       # 409：同一把鑰匙的前一次請求已被接受
        return
    raise NotifyError(f"LINE 回應 {r.status_code}" + ("（可能是本月訊息額度用完）" if r.status_code == 429 else ""),
                      retry=r.status_code >= 500)


def _send_email_sync(to: str, text: str) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = text.split("\n", 1)[0], settings.SMTP_FROM, to
    msg.set_content(text)
    ctx = ssl.create_default_context()
    try:
        if settings.SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(settings.SMTP_HOST, 465, timeout=15, context=ctx)
        else:
            server = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15)
        with server:
            if settings.SMTP_PORT != 465:
                server.starttls(context=ctx)          # 一律加密；伺服器不支援就視為失敗
            if settings.SMTP_USER:
                server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise NotifyError("郵件伺服器帳號或密碼錯誤")
    except smtplib.SMTPRecipientsRefused:
        raise NotifyError("郵件伺服器拒收這個地址")
    except smtplib.SMTPNotSupportedError:
        raise NotifyError("郵件伺服器不支援加密連線或登入")
    except (smtplib.SMTPException, OSError) as e:
        raise NotifyError(f"郵件傳送失敗（{type(e).__name__}）", retry=True)


async def deliver_line(user_id: str, message: dict) -> str | None:
    """用同一套重試機制傳一則 LINE 訊息（staff_chat 傳給病患時用）。成功回 None，失敗回原因。"""
    return await _deliver({"id": "patient", "channel": "line", "address": user_id}, message)


async def _deliver(contact: dict, text: str | dict) -> str | None:
    """傳給一位對象，必要時重試。成功回 None，失敗回原因。text 為 dict 時是組好的 LINE 訊息。"""
    if not _ready(contact["channel"]):
        return f"{CHANNEL_NAME[contact['channel']]} 尚未設定"
    key = str(uuid.uuid4())
    for delay in (*RETRY_DELAYS, None):
        try:
            if contact["channel"] == "line":
                await _send_line(contact["address"], text if isinstance(text, dict) else {"type": "text", "text": text}, key)
            else:
                await asyncio.to_thread(_send_email_sync, contact["address"], text)
            return None
        except NotifyError as e:
            if not e.retry or delay is None:
                return str(e)
            await asyncio.sleep(delay)
        except Exception as e:                        # 不讓單一對象的意外錯誤影響其他人
            logging.exception("[notify] 傳送時發生未預期的錯誤 contact=%s", contact["id"])
            return f"未預期的錯誤（{type(e).__name__}）"


async def _deliver_all(text: str) -> list[dict]:
    contacts = _active()
    errors = await asyncio.gather(*(_deliver(c, text) for c in contacts))
    return [{"contact_id": c["id"], "label": c["label"], "channel": c["channel"], "ok": e is None, "error": e}
            for c, e in zip(contacts, errors)]


def _recently_notified(patient_code: str, alert_id: int) -> bool:
    since = (datetime.now(timezone.utc) - REPEAT_WINDOW).isoformat()
    with db.get_conn() as conn:
        rows = conn.execute("SELECT notified_channels FROM alerts WHERE patient_code=? AND level='high' "
                            "AND id<? AND ts>=? AND ack_at IS NULL", (patient_code, alert_id, since)).fetchall()
    return any({"line", "email"} & set(json.loads(r["notified_channels"] or "[]")) for r in rows)


async def notify_high(alert_id: int, patient_code: str) -> None:
    """把一筆 HIGH 警示傳給所有通知對象，結果寫回 alerts.notified_channels 與 events。"""
    try:
        if not _active():
            return
        if _recently_notified(patient_code, alert_id):
            db.log_event("alert_notify_skipped", patient_code, {"alert_id": alert_id})
            return
        results = await _deliver_all(compose(alert_id, _alert_ts(alert_id)))
        sent = sorted({r["channel"] for r in results if r["ok"]})
        if sent:
            db.add_alert_channels(alert_id, sent)
        _log_results(results, alert_id, patient_code)
    except Exception:
        logging.exception("[notify] 警示 %s 通知流程失敗", alert_id)
        db.log_event("alert_notify_failed", patient_code, {"alert_id": alert_id, "errors": ["系統錯誤"]})


def _alert_ts(alert_id: int) -> str:
    with db.get_conn() as conn:
        return conn.execute("SELECT ts FROM alerts WHERE id=?", (alert_id,)).fetchone()["ts"]


async def notify_text(alert_id: int, patient_code: str, title: str, body: str) -> None:
    """同一筆警示的後續通知（病患已回覆、請改打電話）。body 同樣不可含病患代號、症狀或對話。"""
    try:
        if _active():
            _log_results(await _deliver_all(compose(alert_id, _alert_ts(alert_id), title, body)), alert_id, patient_code)
    except Exception:
        logging.exception("[notify] 警示 %s 後續通知失敗", alert_id)
        db.log_event("alert_notify_failed", patient_code, {"alert_id": alert_id, "errors": ["系統錯誤"]})


async def notify_system(subject: str, text: str) -> None:
    """與任何一筆警示無關的系統通知（例如 AI 中斷）。不可含病患代號或內容。"""
    try:
        if _active():
            body = f"【{subject}】\n{text}" + (f"\n{settings.SITE_URL}" if settings.SITE_URL else "")
            _log_results(await _deliver_all(body), None)
    except Exception:
        logging.exception("[notify] 系統通知失敗：%s", subject)
        db.log_event("alert_notify_failed", None, {"alert_id": None, "errors": ["系統錯誤"]})


# ── 定時檢查（staff_chat.remind_loop 呼叫）────────────────────────
def _untouched(where: str = "1", args: tuple = ()) -> list[dict]:
    """還沒有人處理的緊急警示：沒有人為它傳過訊息，也沒有打電話或用別筆警示聯絡過這位病患（staff_chat.annotate）。"""
    import staff_chat                                  # 延遲載入：staff_chat → 本模組
    with db.get_conn() as conn:
        items = [dict(r) for r in conn.execute(
            "SELECT id, patient_code, level, category, ts, ack_at, source_message_id, second_notice_at FROM alerts "
            f"WHERE level='high' AND ack_at IS NULL AND {where} ORDER BY id", args)]
    staff_chat.annotate(items)
    return [a for a in items if not a["touched"]]


async def resend_missed(now: datetime | None = None) -> int:
    """伺服器重啟時正在排隊的通知會遺失：24 小時內的緊急警示若查不到任何傳送結果，補送一次。"""
    since = ((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(hours=24)).isoformat()
    lost = _untouched("""ts>=? AND id NOT IN (
              SELECT json_extract(payload, '$.alert_id') FROM events WHERE ts>=? AND event_type IN
              ('alert_notified','alert_notify_failed','alert_notify_skipped') AND json_extract(payload, '$.alert_id') IS NOT NULL)""", (since, since))
    for a in lost:
        await notify_high(a["id"], a["patient_code"])
    return len(lost)


async def second_notice(now: datetime | None = None) -> int:
    """緊急警示在服務時段內過了 ALERT_SECOND_NOTICE_MIN 分鐘還沒有人聯絡 → 再通知一次（同一位病患只傳一則）。"""
    now = now or datetime.now(timezone.utc)
    off = service_hours.holidays()
    if not service_hours.in_service(now, off):
        return 0
    due = [a for a in _untouched("second_notice_at IS NULL")
           if service_hours.minutes_between(datetime.fromisoformat(a["ts"]), now, off) >= settings.ALERT_SECOND_NOTICE_MIN]
    with db.get_conn() as conn:
        conn.executemany("UPDATE alerts SET second_notice_at=? WHERE id=?", [(now.astimezone(timezone.utc).isoformat(), a["id"]) for a in due])
    first = {a["patient_code"]: a["id"] for a in reversed(due)}
    for pid, alert_id in first.items():
        await manager.broadcast_alert({"type": "STILL_OPEN", "severity": "high", "patient_id": pid, "alert_id": alert_id})
        db.log_event("second_notice", pid, {"alert_id": alert_id})
        await notify_text(alert_id, pid, "再次提醒：緊急警示",
                          f"服務時段內已超過 {settings.ALERT_SECOND_NOTICE_MIN} 分鐘，還沒有人聯絡。請登入管理系統處理。")
    return len(first)


async def morning_notice(now: datetime | None = None) -> bool:
    """每個上班日 08:00 傳一則狀態通知，只有件數。沒有待處理也照傳：沒收到就代表系統可能停了。"""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(service_hours.TW).date().isoformat()
    if not service_hours.in_service(now) or db.get_setting("morning_notice_date") == today:
        return False
    db.set_setting("morning_notice_date", today)       # 先記下再傳：重啟不會重複傳
    import workbench                                   # 延遲載入：workbench → staff_chat → 本模組
    n = workbench.listing("todo")["counts"]
    db.log_event("morning_notice", None, {"todo": n["todo"], "urgent": n["urgent"]})
    text = (f"【每日狀態】系統運作正常，待處理 {n['todo']} 件（緊急 {n['urgent']} 件）\n"
            + ("請登入管理系統，從最急的開始處理。" if n["todo"] else "目前沒有待處理的事。")
            + "上班日早上沒有收到這則通知時，請確認系統是否正常。")
    _log_results(await _deliver_all(f"{text}\n{settings.SITE_URL}" if settings.SITE_URL else text), None)
    return True


def _log_results(results: list[dict], alert_id: int | None, patient_code: str | None = None,
                 actor: str | None = None) -> None:
    ok = [r["contact_id"] for r in results if r["ok"]]
    bad = [f"{r['label']}（{CHANNEL_NAME[r['channel']]}）：{r['error']}" for r in results if not r["ok"]]
    if ok:
        db.log_event("alert_notified", patient_code, {"alert_id": alert_id, "contact_ids": ok}, actor=actor)
    if bad:      # 後寫：部分失敗時，畫面以失敗為準提醒管理者檢查
        logging.error("[notify] %s 有 %d 位對象傳送失敗", f"警示 {alert_id}" if alert_id else "系統通知", len(bad))
        db.log_event("alert_notify_failed", patient_code, {"alert_id": alert_id, "errors": bad}, actor=actor)


def schedule(alert_id: int, patient_code: str) -> None:
    """在背景通知，立刻返回：病患的就醫指引不等待 LINE 或郵件伺服器。"""
    run_in_background(notify_high(alert_id, patient_code))


def run_in_background(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def drain(timeout: float = 20) -> None:
    """關機前等進行中的通知送完（最多 timeout 秒）。"""
    if _tasks:
        await asyncio.wait(set(_tasks), timeout=timeout)


async def send_test(by: str) -> list[dict]:
    results = await _deliver_all("【測試】緊急警示通知測試\n收到這則訊息代表設定成功，不需處理。")
    _log_results(results, None, actor=by)
    return results


def status() -> dict:
    """護理端畫面用：目前幾位對象會收到通知、最近一次傳送是否失敗。"""
    with db.get_conn() as conn:
        last = conn.execute("SELECT ts, event_type, payload FROM events WHERE event_type IN "
                            "('alert_notified','alert_notify_failed') ORDER BY id DESC LIMIT 1").fetchone()
    failed = last is not None and last["event_type"] == "alert_notify_failed"
    return {"recipients": sum(_ready(c["channel"]) for c in _active()),
            "last_failed_at": last["ts"] if failed else None,
            "last_errors": json.loads(last["payload"]).get("errors", []) if failed else []}
