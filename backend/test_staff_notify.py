"""
緊急警示自動通知（staff_notify.py）測試，不需 API key、不連外：LINE 與郵件伺服器都是假的。

驗證：只有 HIGH 會通知、內容不含病患資料、病患回覆不等待通知、失敗重試與據實記錄、
通知對象管理（權限、一次性代碼、封鎖後移除）、短時間不重複傳。

執行：cd backend && python -X utf8 test_staff_notify.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import asyncio
import json
import smtplib
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_staff_notify.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

import httpx
from fastapi.testclient import TestClient
import line_bot
import main
import service_hours
import staff_chat
import staff_notify as sn
from config import settings

settings.LLM_PROVIDER = "mock"      # MEDIUM 會繼續走衛教問答，不連外
staff_chat.CHECK_EVERY_SEC = 3600    # 定時檢查由測試用假時鐘呼叫
_pass = _fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗")


# ── 假的 LINE 與郵件伺服器 ──
line_calls, mails, replies = [], [], []
line_status = [200]          # 依序回應；最後一個會重複使用
line_delay = 0.0
smtp_error = None


class FakeClient:
    def __init__(self, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def post(self, url, json=None, headers=None):
        await asyncio.sleep(line_delay)
        line_calls.append({"url": url, "json": json, "headers": headers})
        st = line_status.pop(0) if len(line_status) > 1 else line_status[0]
        if st == "timeout":
            raise httpx.ConnectTimeout("x")
        return httpx.Response(st)


class FakeSMTP:
    tls = False
    def __init__(self, host, port, timeout=None): self.tls = False
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def starttls(self, context=None): self.tls = True
    def login(self, u, p):
        assert self.tls, "未加密就送出密碼"
    def send_message(self, msg):
        if smtp_error: raise smtp_error
        assert self.tls
        mails.append(msg)


class _Httpx:                      # 只替換 staff_notify 用到的 httpx，不影響 TestClient
    AsyncClient, HTTPError = FakeClient, httpx.HTTPError


sn.httpx = _Httpx
sn.smtplib.SMTP = FakeSMTP
sn.RETRY_DELAYS = (0.01, 0.01)


async def fake_send(user_id, token, text, **k):
    replies.append((user_id, text))


line_bot.send = fake_send


def rows(sql, *a):
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(sql, a).fetchall()]


def last_alert():
    r = rows("SELECT * FROM alerts ORDER BY id DESC LIMIT 1")[0]
    r["ch"] = json.loads(r["notified_channels"])
    return r


def ev(kind):
    return rows("SELECT * FROM events WHERE event_type=?", kind)


def ack_all():
    with db.get_conn() as conn:
        conn.execute("UPDATE alerts SET ack_at='x', ack_by='R001' WHERE ack_at IS NULL")


def reset():
    ack_all(); line_calls.clear(); mails.clear()


def line_event(uid, text=None, etype="message"):
    e = {"type": etype, "source": {"type": "user", "userId": uid}, "replyToken": "t"}
    if text is not None:
        e["message"] = {"type": "text", "text": text}
    return e


with TestClient(main.app) as client:
    P = testutil.login_headers(client, "P001", "patient123")
    R = testutil.login_headers(client, "R001", "research123")
    A = testutil.login_headers(client, "A001", "admin123")

    def chat(text):
        r = client.post("/chat", json={"message": text}, headers=P).json()
        for _ in range(200):                       # 等背景通知完成
            if not sn._tasks: break
            time.sleep(0.02)
        return r

    def notify_state():
        return client.get("/alerts", headers=R).json()["notify"]

    print("=== 尚未設定對象 ===")
    chat("我發燒39度")
    check("沒有對象：不傳送、管道為空", last_alert()["ch"] == [] and not line_calls and not mails)
    check("護理端看得到「0 位對象」", notify_state()["recipients"] == 0)
    reset()

    print("\n=== 通知對象管理 ===")
    check("研究者不能管理通知對象", client.get("/admin/notify", headers=R).status_code == 403
          and client.post("/admin/notify/contacts", json={"label": "x", "channel": "line"}, headers=R).status_code == 403
          and client.post("/admin/notify/test", headers=R).status_code == 403)
    check("病患不能管理通知對象", client.get("/admin/notify", headers=P).status_code == 403)
    add = lambda **k: client.post("/admin/notify/contacts", json=k, headers=A)
    check("email 格式錯誤 → 400", add(label="護理師", channel="email", address="abc").status_code == 400)
    check("email 夾帶換行 → 400", add(label="護理師", channel="email", address="a@b.co\nBcc: x@y.zz").status_code == 400)
    check("沒有稱呼 → 400", add(label=" ", channel="email", address="a@b.co").status_code == 400)
    check("未知管道 → 422", add(label="護理師", channel="sms").status_code == 422)
    r = add(label="研究護理師", channel="email", address="nurse@example.org")
    check("新增 email", r.status_code == 201 and "code" not in r.json())
    check("同一 email 不可重複", add(label="b", channel="email", address="Nurse@example.org").status_code == 400)
    check("email 伺服器未設定 → 不算有效對象", notify_state()["recipients"] == 0)
    code = add(label="代理人", channel="line").json()["code"]
    lst = client.get("/admin/notify", headers=A).json()
    check("LINE 對象待輸入代碼", lst["contacts"][1]["status"] == "pending")
    check("清單只顯示部分 email", "nurse@example.org" not in json.dumps(lst))
    check("資料庫不存代碼明碼", code not in json.dumps(rows("SELECT * FROM staff_contacts"))
          and code.replace("-", "") not in json.dumps(rows("SELECT * FROM staff_contacts")))

    print("\n=== 研究人員在 LINE 輸入代碼 ===")
    run = lambda e: asyncio.run(line_bot._handle_event(e))
    run(line_event("Ustaff", "ZZZZ-ZZZZ"))
    check("錯誤代碼 → 不加入", replies[-1][1] == line_bot.INVALID and not sn.is_staff_line("Ustaff"))
    run(line_event("Ustaff", code.lower()))
    check("正確代碼 → 完成設定", replies[-1][1] == line_bot.STAFF_BOUND and sn.is_staff_line("Ustaff"))
    run(line_event("Uother", code))
    check("代碼只能用一次", replies[-1][1] == line_bot.INVALID and not sn.is_staff_line("Uother"))
    n = len(rows("SELECT * FROM messages"))
    run(line_event("Ustaff", "請問白血球低怎麼辦"))
    check("研究人員傳訊息 → 說明用途，不進問答", replies[-1][1] == line_bot.STAFF_ONLY and len(rows("SELECT * FROM messages")) == n)
    run(line_event("Ustaff", "我胸痛喘不過氣"))
    check("研究人員帳號描述急症仍給就醫指引", "119" in replies[-1][1])
    check("清單不回傳 LINE userId", "Ustaff" not in client.get("/admin/notify", headers=A).text)
    with db.get_conn() as conn:
        for _ in range(5):
            db.log_event("binding_failed", None, {}, actor="line:Ubrute")
    c3 = add(label="第三人", channel="line").json()
    check("輸錯 5 次後，正確代碼也不接受", sn.redeem_line("Ubrute", c3["code"]) is False)
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_contacts SET code_expires_at='2020-01-01' WHERE id=?", (c3["id"],))
    check("過期代碼不接受", sn.redeem_line("Ulate", c3["code"]) is False)
    check("過期代碼在清單標示", client.get("/admin/notify", headers=A).json()["contacts"][-1]["status"] == "expired")
    client.delete(f"/admin/notify/contacts/{c3['id']}", headers=A)

    settings.LINE_CHANNEL_SECRET = settings.LINE_CHANNEL_ACCESS_TOKEN = "fake"
    settings.SMTP_HOST, settings.SMTP_FROM = "smtp.test", "bot@example.org"
    settings.SMTP_USER = settings.SMTP_PASSWORD = "x"

    print("\n=== HIGH → LINE 與 email 都通知 ===")
    check("兩位有效對象", notify_state()["recipients"] == 2)
    r = chat("我發燒39度，電話 0912345678")
    a = last_alert()
    check("病患收到緊急指引", r["is_emergency"])
    check("LINE 傳給正確的人", len(line_calls) == 1 and line_calls[0]["json"]["to"] == "Ustaff")
    check("email 傳給正確的人", len(mails) == 1 and mails[0]["To"] == "nurse@example.org")
    check("notified_channels 記錄 email、line", sorted(a["ch"]) == ["email", "line"])
    texts = [line_calls[0]["json"]["messages"][0]["text"], mails[0]["Subject"] + mails[0].get_content()]
    check("內容有警示編號與「緊急警示」", all(f"編號 {a['id']}" in t and "緊急警示" in t for t in texts))
    check("內容不含代號、症狀、電話", not any(w in t for t in texts for w in ("P001", "發燒", "39度", "0912")))
    check("留下傳送紀錄", json.loads(ev("alert_notified")[-1]["payload"])["alert_id"] == a["id"])
    check("狀態正常", notify_state()["last_failed_at"] is None)

    print("\n=== 不重複傳 ===")
    line_calls.clear(); mails.clear()
    chat("我胸痛")
    check("同一病患 5 分鐘內、前一則未處理 → 不再傳", not line_calls and not mails and len(ev("alert_notify_skipped")) == 1)
    check("仍進入警示清單、管道據實為空", last_alert()["level"] == "high" and last_alert()["ch"] == [])
    ack_all()
    chat("我胸痛")
    check("前一則已處理 → 新警示照常通知", len(line_calls) == 1)
    reset()

    print("\n=== 非緊急不通知 ===")
    chat("體溫37.6度")
    check("MEDIUM 不傳", last_alert()["level"] == "medium" and not line_calls and not mails)
    reset()

    print("\n=== 症狀評估升級為 HIGH 也通知 ===")
    chat("我一直拉肚子"); chat("5分"); chat("今天拉了8次")
    check("腹瀉 8 次／天 → 通知", last_alert()["level"] == "high" and len(line_calls) == 1)
    reset()

    print("\n=== 病患回覆不等待通知 ===")
    line_delay = 1.5
    t = time.time(); client.post("/chat", json={"message": "我發燒39度"}, headers=P); took = time.time() - t
    check(f"LINE 要 1.5 秒，病患 {took:.2f} 秒就收到回覆", took < 1.2)
    while sn._tasks: time.sleep(0.05)
    line_delay = 0.0
    check("背景通知最後仍完成", "line" in last_alert()["ch"])
    reset()

    print("\n=== 護理端在線時兩邊都記 ===")
    with client.websocket_connect(f"/ws/nurse?ticket={client.post('/ws/ticket', headers=R).json()['ticket']}"):
        chat("我發燒39度")
    check("websocket＋line＋email", sorted(last_alert()["ch"]) == ["email", "line", "websocket"])
    reset()

    print("\n=== 失敗處理 ===")
    line_status[:] = [500, "timeout", 200]
    chat("我發燒39度")
    keys = {c["headers"]["X-Line-Retry-Key"] for c in line_calls}
    check("伺服器錯誤與逾時會重試到成功", len(line_calls) == 3 and "line" in last_alert()["ch"])
    check("重試用同一把鑰匙，避免重複收到", len(keys) == 1)
    reset(); line_status[:] = [500, 409]
    chat("我發燒39度")
    check("409（前次已接受）視為成功", len(line_calls) == 2 and "line" in last_alert()["ch"])
    reset(); line_status[:] = [429]
    chat("我發燒39度")
    st = notify_state()
    check("額度用完：不重試、只記 email 送達", len(line_calls) == 1 and last_alert()["ch"] == ["email"])
    check("護理端看得到誰沒收到與原因", st["last_failed_at"] and "代理人" in st["last_errors"][0] and "額度" in st["last_errors"][0])
    check("錯誤訊息不含地址", "Ustaff" not in json.dumps(ev("alert_notify_failed")))
    reset(); smtp_error = smtplib.SMTPAuthenticationError(535, b"bad")
    chat("我發燒39度")
    check("全部失敗 → 管道為空、兩個原因都記", last_alert()["ch"] == []
          and len(json.loads(ev("alert_notify_failed")[-1]["payload"])["errors"]) == 2)
    chat("我發燒39度")
    check("前一則沒傳成功 → 下一則不略過", len(line_calls) == 2)
    reset(); smtp_error = None; line_status[:] = [200]

    print("\n=== 測試訊息 ===")
    res = client.post("/admin/notify/test", headers=A).json()["results"]
    check("每位對象都有結果", len(res) == 2 and all(x["ok"] for x in res))
    check("測試訊息標明是測試", "測試" in line_calls[-1]["json"]["messages"][0]["text"])
    check("恢復後失敗提示消失", notify_state()["last_failed_at"] is None)
    staff = client.get("/logs/staff", headers=A).json()["items"]
    check("管理動作有中文稽核紀錄", {"新增警示通知對象", "移除警示通知對象"} <= {i["action"] for i in staff})
    check("稽核沒有未翻譯的代碼", all(i["action"] != i["event_type"] for i in staff))

    print("\n=== 假日與自殺防治窗口（管理者）===")
    save = lambda h=A, **k: client.post("/admin/settings", json=k, headers=h)
    check("研究者與病患不能看也不能改", all(client.get("/admin/settings", headers=h).status_code == 403
          and save(h, holidays="").status_code == 403 for h in (R, P)))
    r = save(holidays="2027/1/11\n\n 2027-01-01 \n2027-01-11")
    check("一行一個日期：排序、去掉重複", r.json()["holidays"] == ["2027-01-01", "2027-01-11"])
    bad = save(holidays="2027-01-01\n一月二日")
    check("看不懂的行：400 並寫明第幾行，原本的不變", bad.status_code == 400 and "第 2 行" in bad.json()["detail"]
          and service_hours.holidays() == {"2027-01-01", "2027-01-11"})
    check("不存在的日期、民國年都擋", save(holidays="2027-02-30").status_code == 400 and "西元" in save(holidays="116-01-01").json()["detail"])
    r = save(self_harm_contact=" 社工室\n分機 1234 ")
    check("只改窗口，假日不變", r.json() == {"holidays": ["2027-01-01", "2027-01-11"], "self_harm_contact": "社工室 分機 1234"})
    acts = [i for i in client.get("/logs/staff", headers=A).json()["items"] if i["event_type"] == "settings_updated"]
    check("留下操作紀錄", {(i["action"], i["target"]) for i in acts} == {("更改設定", "假日"), ("更改設定", "自殺防治窗口")})

    print("\n=== 服務時段：再次提醒、每日狀態、重啟補送（假時鐘）===")
    TW = timezone(timedelta(hours=8))
    at = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=TW)          # 2027-01-08 是星期五；01-11 已設成假日
    def alert_at(t, pid="P001", level="high"):
        i = db.add_alert(pid, "我發燒 39 度", level, None)
        with db.get_conn() as conn:
            conn.execute("UPDATE alerts SET ts=? WHERE id=?", (t.astimezone(timezone.utc).isoformat(), i))
        return i
    texts = lambda: [x["json"]["messages"][0]["text"] for x in line_calls]
    second, morning, resend = (lambda t, f=f: asyncio.run(f(t)) for f in (sn.second_notice, sn.morning_notice, sn.resend_missed))
    reset(); a1 = alert_at(at(8, 16, 50)); alert_at(at(8, 16, 51)); alert_at(at(8, 9), level="medium")
    check("下班前只過 10 分鐘，週末與假日都不提醒", [second(t) for t in (at(8, 16, 59), at(9, 12), at(11, 12))] == [0, 0, 0])
    check("下一個上班日滿 45 分鐘才提醒", second(at(12, 8, 34)) == 0 and second(at(12, 8, 35)) == 1)
    check("同一位病患兩筆只傳一則，寫編號、不含代號與症狀", len(line_calls) == len(mails) == 1 and f"編號 {a1}" in texts()[0]
          and "再次提醒" in texts()[0] and not any(w in texts()[0] for w in ("P001", "發燒")))
    check("第二筆到時間後也提醒一次，之後不再重複", second(at(12, 9)) == 1 and second(at(12, 15)) == 0)
    for name, sql in (("傳過訊息", "INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via) VALUES ('P001',?,'R001','x',?,'line')"),
                      ("打過電話", "INSERT INTO contact_log(patient_code,alert_id,account,ts,result) VALUES ('P001',?,'R001',?,'no_answer')")):
        reset(); i = alert_at(at(12, 9))
        with db.get_conn() as conn:
            conn.execute(sql, (i, at(12, 9, 10).astimezone(timezone.utc).isoformat()))
        check(f"{name} → 不再提醒", second(at(12, 11)) == 0 and not line_calls)
        with db.get_conn() as conn:
            conn.execute("DELETE FROM staff_messages"); conn.execute("DELETE FROM contact_log")
    reset(); alert_at(at(12, 9)); ack_all()
    check("已處理 → 不再提醒", second(at(12, 11)) == 0)
    with client.websocket_connect(f"/ws/nurse?ticket={client.post('/ws/ticket', headers=R).json()['ticket']}") as ws:
        reset(); i = alert_at(at(12, 9)); second(at(12, 10))
        w = json.loads(ws.receive_text())
    check("開著的畫面也會提醒", w["type"] == "STILL_OPEN" and w["alert_id"] == i)

    reset(); db.set_setting("morning_notice_date", "")
    check("08:00 以前、週末、假日不傳", not any(morning(t) for t in (at(12, 7, 59), at(9, 8), at(11, 8))) and not line_calls)
    alert_at(at(12, 7), "P002"); alert_at(at(12, 7), "P003", "medium")
    n = client.get("/home", headers=R).json()["counts"]
    check("上班日 08:00 傳給每位對象，只有件數", morning(at(12, 8)) and len(line_calls) == len(mails) == 1
          and f"待處理 {n['todo']} 件（緊急 {n['urgent']} 件）" in texts()[0] and not any(w in texts()[0] for w in ("P00", "發燒", "編號")))
    check("同一天重啟也不會再傳", not morning(at(12, 8, 1)) and not morning(at(12, 15)) and len(line_calls) == 1)
    reset()
    with db.get_conn() as conn: conn.execute("UPDATE messages SET answer_quality='grounded'")
    check("沒有待處理也照傳，代表系統正常", morning(at(13, 8)) and "系統運作正常，待處理 0 件" in texts()[0])

    reset()
    with db.get_conn() as conn: conn.execute("DELETE FROM events WHERE event_type LIKE 'alert_notif%'")
    lost, stale = alert_at(at(12, 20), "P002"), alert_at(at(11, 19), "P003")
    check("重啟前沒傳出去的，補送一次（不分時段）；超過 24 小時的不補", resend(at(12, 20, 5)) == 1 and len(line_calls) == 1
          and f"編號 {lost}" in texts()[0] and "line" in json.loads(rows("SELECT notified_channels c FROM alerts WHERE id=?", lost)[0]["c"]))
    with db.get_conn() as conn: conn.execute("UPDATE events SET ts=? WHERE event_type='alert_notified'", (at(12, 20, 5).astimezone(timezone.utc).isoformat(),))
    check("再重啟一次不會重複送", resend(at(12, 20, 10)) == 0 and len(line_calls) == 1)

    print("\n=== 系統通知（AI 中斷）===")
    reset()
    asyncio.run(sn.notify_system("系統異常", "AI 暫時無法回答"))
    check("LINE 與 email 都收到，標題是系統異常", len(line_calls) == 1 and len(mails) == 1
          and line_calls[0]["json"]["messages"][0]["text"].startswith("【系統異常】"))
    n = len(ev("alert_notify_failed")); line_status[:] = [400]
    asyncio.run(sn.notify_system("系統異常", "AI 暫時無法回答"))
    check("傳送失敗會留下紀錄，不會丟出例外", len(ev("alert_notify_failed")) == n + 1)
    line_status[:] = [200]
    import ai_status
    reset()
    with client.websocket_connect(f"/ws/nurse?ticket={client.post('/ws/ticket', headers=R).json()['ticket']}") as ws:
        client.portal.call(lambda: ai_status.failed("401 invalid"))
        check("開著的工作台馬上更新", json.loads(ws.receive_text())["type"] == "UPDATED")
    settle = lambda: [time.sleep(0.01) for _ in range(200) if sn._tasks]
    settle()
    check("工作台首頁與訊息頁都有 AI 狀態", client.get("/home", headers=R).json()["ai"]["account"] and client.get("/replies", headers=R).json()["ai"])
    check("通知只傳一次", len(line_calls) == 1 and "金鑰" in line_calls[0]["json"]["messages"][0]["text"])
    client.portal.call(ai_status.succeeded); settle()
    check("恢復後再通知、狀態清空", len(line_calls) == 2 and client.get("/home", headers=R).json()["ai"] is None)
    check("人員稽核看得到中文紀錄", {"AI 無法回答，已通知研究人員", "AI 恢復正常"} <= {i["action"] for i in client.get("/logs/staff", headers=A).json()["items"]})

    print("\n=== 封鎖與移除 ===")
    reset(); run(line_event("Ustaff", etype="unfollow"))
    check("封鎖官方帳號 → 從名單移除", not sn.is_staff_line("Ustaff") and notify_state()["recipients"] == 1)
    cid = client.get("/admin/notify", headers=A).json()["contacts"][0]["id"]
    check("移除對象", client.delete(f"/admin/notify/contacts/{cid}", headers=A).status_code == 200)
    check("重複移除 → 404", client.delete(f"/admin/notify/contacts/{cid}", headers=A).status_code == 404)
    chat("我發燒39度")
    check("移除後不再傳", not line_calls and not mails)
    check("匯出資料不含通知對象", client.get("/export/staff_contacts.csv", headers=R).status_code == 404)

print(f"\n通過 {_pass} / {_pass + _fail}")
if _fail:
    raise SystemExit(1)
