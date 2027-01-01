"""
研究人員從後台傳訊息給病患（staff_chat.py）測試，不需 API key、不連外：LINE 是假的。

驗證：送達方式據實記錄、病患的回覆不交給 AI 但照樣篩檢紅旗、1 小時沒回覆提醒打電話（只提醒一次）、
權限與稽核、研究人員寫的內容不進外部 AI、通知內容不含病患資料、匯出遮蔽個資。

執行：cd backend && python -X utf8 test_staff_chat.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import asyncio
import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_staff_chat.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

from fastapi.testclient import TestClient
import auth
import binding
import chat_service
import line_bot
import main
import staff_chat as sc
import staff_notify as sn
from config import settings
from redflag import screen
from safety_text import STAFF_QUICK_REPLIES

settings.LLM_PROVIDER = "mock"
sn.RETRY_DELAYS = (0.01, 0.01)
sc.CHECK_EVERY_SEC = 3600            # 測試自己呼叫 remind_due，不靠背景迴圈
_pass = _fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗")


line_calls, line_fail = [], [None]


async def fake_line(user_id, message, retry_key):
    line_calls.append((user_id, message))
    if line_fail[0]:
        raise sn.NotifyError(line_fail[0])


sn._send_line = fake_line


async def no_line(url, payload):      # 回覆與「輸入中」動畫：不連外
    return True


line_bot._call = no_line


def rows(sql, *a):
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(sql, a).fetchall()]


def run_sql(sql, *a):
    with db.get_conn() as conn:
        conn.execute(sql, a)


def age_staff_message(mid, minutes):
    """把這則訊息改成 minutes 分鐘前傳的；病患在它之前說的話也一起往前移，保持先後順序。"""
    m = rows("SELECT patient_code, ts FROM staff_messages WHERE id=?", mid)[0]
    run_sql("UPDATE messages SET ts='2020-01-01T00:00:00+00:00' WHERE patient_code=? AND ts<?", m["patient_code"], m["ts"])
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    run_sql("UPDATE staff_messages SET ts=? WHERE id=?", ts, mid)
    run_sql("UPDATE alerts SET ts=? WHERE id=(SELECT alert_id FROM staff_messages WHERE id=?) AND ts>?", ts, mid, ts)


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def age_reply(pid, minutes):
    run_sql("UPDATE messages SET ts=? WHERE id=(SELECT MAX(id) FROM messages WHERE patient_code=? AND role='patient')", ago(minutes), pid)


with TestClient(main.app) as client:
    for i in (2, 3, 4):
        auth.create_user(f"P00{i}", "patient123", "patient", pseudonym=f"P00{i}")
    P, P2, P3 = (testutil.login_headers(client, f"P00{i}", "patient123") for i in (1, 2, 3))
    R = testutil.login_headers(client, "R001", "research123")
    A = testutil.login_headers(client, "A001", "admin123")

    def settle():
        for _ in range(200):
            if not sn._tasks: break
            time.sleep(0.01)

    def chat(text, h=P):
        r = client.post("/chat", json={"message": text}, headers=h).json(); settle(); return r

    def alert_of(pid, level=None):
        return rows("SELECT * FROM alerts WHERE patient_code=? AND level=COALESCE(?,level) ORDER BY id DESC LIMIT 1", pid, level)[0]

    def item(aid):
        return next(i for i in client.get("/alerts?status=all", headers=R).json()["items"] if i["id"] == aid)

    def send(aid, text="您好，請問現在狀況如何？", h=R):
        return client.post(f"/alerts/{aid}/message", json={"text": text}, headers=h)

    def ack_all():
        run_sql("UPDATE alerts SET ack_at='2020-01-01', ack_by='R001' WHERE ack_at IS NULL")

    print("=== 權限與輸入檢查 ===")
    chat("我發燒39度")
    a = alert_of("P001")
    check("病患不能傳", send(a["id"], h=P).status_code == 403)
    check("未登入不能傳", client.post(f"/alerts/{a['id']}/message", json={"text": "x"}).status_code == 401)
    check("空白 → 400", send(a["id"], "  ").status_code == 400)
    check("超過 1000 字 → 400", send(a["id"], "字" * 1001).status_code == 400)
    check("不存在的警示 → 404", send(99999).status_code == 404)
    check("以上都沒有留下訊息", not rows("SELECT * FROM staff_messages"))
    check("研究人員不能讀病患收件匣", client.get("/staff-messages", headers=R).status_code == 403)
    check("尚未聯絡", item(a["id"])["contact"]["state"] == "none")

    print("\n=== 沒有綁定 LINE：等病患登入網頁 ===")
    r = send(a["id"], "請問現在狀況如何？")
    check("據實回報 via=web", r.status_code == 201 and r.json()["via"] == "web" and not line_calls)
    check("後台立即顯示應改打電話", item(a["id"])["contact"]["state"] == "call")
    check("別的病患看不到", client.get("/staff-messages", headers=P2).json() == [])
    check("看不到時不會誤記已讀", rows("SELECT read_at FROM staff_messages")[0]["read_at"] is None)
    m = client.get("/staff-messages", headers=P).json()
    check("病患登入後看得到，標明是研究人員", len(m) == 1 and m[0]["text"].startswith("【研究人員訊息】") and "請問現在狀況如何？" in m[0]["text"])
    check("附緊急指引與可點選的回覆", "119" in m[0]["text"] and m[0]["quick_replies"] == STAFF_QUICK_REPLIES["high"])
    check("不透露研究人員帳號", "R001" not in json.dumps(m))
    check("記為已讀 → 改為等待回覆", item(a["id"])["contact"] == {"state": "waiting", "wait_min": 60})
    check("after 之後沒有新訊息", client.get(f"/staff-messages?after={m[0]['id']}", headers=P).json() == [])
    check("after 不接受負數", client.get("/staff-messages?after=-1", headers=P).status_code == 422)

    print("\n=== 病患回覆 ===")
    llm = []
    orig = chat_service._rag_answer
    async def spy(*a, **k):
        llm.append(a[1]); return await orig(*a, **k)
    chat_service._rag_answer = spy
    with client.websocket_connect(f"/ws/nurse?ticket={client.post('/ws/ticket', headers=R).json()['ticket']}") as ws:
        r = chat("還沒就醫")
        w = json.loads(ws.receive_text())
    check("後台即時收到病患回覆", w["type"] == "PATIENT_REPLY" and w["alert_id"] == a["id"])
    check("回固定文字、不交給 AI", "已收到您的回覆" in r["response"] and not llm and not r["is_emergency"])
    check("固定文字不承諾立即處理，附緊急指引", "不要等待" in r["response"] and "119" in r["response"])
    it = item(a["id"])
    check("狀態：已回覆，看得到內容", it["contact"]["state"] == "replied" and it["thread"][-1]["content"] == "還沒就醫")
    r = chat("白血球低下要怎麼預防感染？")
    check("回覆之後恢復一般問答", llm == ["白血球低下要怎麼預防感染？"] and r["sources"])
    check("回覆過就不再顯示按鈕", client.get("/staff-messages", headers=P).json()[0]["quick_replies"] == [])

    print("\n=== 研究人員的話不進外部 AI ===")
    send(a["id"], "密語鳳梨"); chat("好"); llm.clear()
    hist = json.dumps(db.get_history("P001", 50), ensure_ascii=False)
    check("給 AI 的歷史不含研究人員訊息", "密語鳳梨" not in hist and "請問現在狀況" not in hist)
    h = client.get("/history/P001", headers=R).json()["messages"]
    check("研究者的對話紀錄看得到，依時間排序", any(x["role"] == "staff" and x["account"] == "R001" for x in h)
          and [x["ts"] for x in h] == sorted(x["ts"] for x in h))

    print("\n=== 回覆內容又是急症 ===")
    send(a["id"], "現在如何？")
    n = len(rows("SELECT * FROM alerts"))
    r = chat("我現在胸痛喘不過氣")
    check("照樣給緊急指引、建立新警示", r["is_emergency"] and len(rows("SELECT * FROM alerts")) == n + 1)
    check("原警示也記為已回覆", item(a["id"])["contact"]["state"] == "replied")
    ack_all()
    check("已處理的警示不能再傳 → 409", send(a["id"]).status_code == 409)
    for level, qs in STAFF_QUICK_REPLIES.items():
        check(f"按鈕文字不會誤觸緊急（{level}）", all(screen(q).severity != "high" for q in qs))

    print("\n=== 綁定 LINE ===")
    settings.LINE_CHANNEL_SECRET = settings.LINE_CHANNEL_ACCESS_TOKEN = "fake"
    code = client.post("/admin/patients/P002/binding-code", headers=A).json()["code"]
    check("完成綁定", binding.redeem("Upat", code)["ok"])
    chat("我發燒39度", P2)
    a2 = alert_of("P002")
    r = send(a2["id"], "請問就醫了嗎？").json()
    uid, msg = line_calls[-1]
    check("傳到這位病患的 LINE", uid == "Upat" and r["via"] == "line")
    body = "\n".join(t["text"] for t in msg["contents"]["body"]["contents"])
    check("內容標明研究人員、附 119、有按鈕", "【研究人員訊息】" in body and "119" in body and len(msg["quickReply"]["items"]) == 4)
    check("手機通知預覽不露出內容", msg["altText"] == line_bot.STAFF_ALT and "就醫" not in msg["altText"])
    check("等待回覆 60 分鐘", item(a2["id"])["contact"] == {"state": "waiting", "wait_min": 60})
    replies = []
    async def fake_send(user_id, token, text, **k): replies.append(text)
    line_bot.send = fake_send
    asyncio.run(line_bot._handle_event({"type": "message", "source": {"type": "user", "userId": "Upat"}, "replyToken": "t",
                                        "message": {"type": "text", "text": "已經就醫"}}))
    check("LINE 回覆也對得上警示", "已收到您的回覆" in replies[-1] and item(a2["id"])["contact"]["state"] == "replied")
    check("LINE 版不提呼叫鈴", "呼叫鈴" not in replies[-1] and "呼叫鈴" not in body)
    ack_all()

    print("\n=== LINE 傳送失敗 ===")
    line_fail[0] = "LINE 回應 429（可能是本月訊息額度用完）"
    chat("我發燒39度", P2); a2 = alert_of("P002")
    r = send(a2["id"]).json()
    check("據實回報原因，改為網頁等待", r["via"] == "web" and "額度" in r["error"])
    it = item(a2["id"])
    check("後台顯示應改打電話與原因", it["contact"]["state"] == "call" and "額度" in it["thread"][0]["error"])
    line_fail[0] = None; ack_all()

    print("\n=== 病患封鎖 LINE ===")
    chat("我發燒39度", P2); a2 = alert_of("P002")
    line_calls.clear(); binding.set_blocked("Upat", True)
    r = send(a2["id"]).json()
    check("不當成已送達，說明原因", r["via"] == "web" and "封鎖" in r["error"] and not line_calls)
    check("狀態改為請打電話", item(a2["id"])["contact"]["state"] == "call")
    binding.set_blocked("Upat", False); ack_all()

    print("\n=== 等回覆時收到照片 ===")
    async def _photo():
        await line_bot._handle_event({"type": "message", "source": {"type": "user", "userId": "Upat"}, "replyToken": "t",
                                      "message": {"type": "image", "id": "1"}})
        await asyncio.gather(*sn._tasks)          # 等背景通知送完
    photo = lambda: asyncio.run(_photo())
    chat("我發燒39度", P2); a2 = alert_of("P002"); send(a2["id"]); photo()
    it = item(a2["id"])
    check("後台看得到傳了照片，請打電話問清楚", it["thread"][-1]["unreadable"] == "image" and it["contact"]["state"] == "call")
    check("沒有當成病患的文字回覆", sc.awaiting("P002") is not None and "看不到照片" in replies[-1])
    run_sql("INSERT INTO contact_log(alert_id, patient_code, account, ts, result) VALUES (?,?,?,?,'no_answer')", a2["id"], "P002", "R001", db._now())
    check("打過電話後不再催", item(a2["id"])["contact"]["state"] == "waiting")
    ack_all(); photo()
    check("沒有在等回覆 → 不影響任何警示", item(a2["id"])["thread"][-1]["ts"] == it["thread"][-1]["ts"])

    print("\n=== 1 小時沒回覆 → 提醒打電話 ===")
    client.post("/admin/notify/contacts", json={"label": "護理師", "channel": "line"}, headers=A)
    run_sql("UPDATE staff_contacts SET address='Ustaff', bound_at='x'")
    chat("我發燒39度", P2); a2 = alert_of("P002")
    mid = send(a2["id"], "請問就醫了嗎？").json()["id"]
    line_calls.clear()
    check("時間未到不提醒", asyncio.run(sc.remind_due()) == 0)
    age_staff_message(mid, 61)
    check("狀態改為請打電話", item(a2["id"])["contact"]["state"] == "call")
    check("提醒一次", asyncio.run(sc.remind_due()) == 1 and [u for u, _ in line_calls] == ["Ustaff"])
    t = line_calls[0][1]["text"]
    check("提醒內容：編號、改打電話；不含代號、症狀、訊息", f"編號 {a2['id']}" in t and "電話" in t
          and not any(w in t for w in ("P002", "發燒", "39", "就醫了嗎")))
    check("不重複提醒", asyncio.run(sc.remind_due()) == 0 and len(line_calls) == 1)
    line_calls.clear(); photo(); settle()
    check("沒人在線時收到照片 → 通知研究人員打電話，不含代號", [u for u, _ in line_calls] == ["Ustaff"] and "電話" in line_calls[0][1]["text"]
          and "P002" not in line_calls[0][1]["text"])
    line_calls.clear(); chat("我正要去醫院", P2)
    check("沒人在線時，病患回覆以 LINE 通知研究人員，不含內容", len(line_calls) == 1 and "已回覆" in line_calls[0][1]["text"]
          and not any(w in line_calls[0][1]["text"] for w in ("P002", "醫院")))
    ack_all()

    chat("我發燒39度", P2); a2 = alert_of("P002")
    age_staff_message(send(a2["id"]).json()["id"], 200); chat("已經就醫", P2); age_reply("P002", 100)
    check("回覆過就不提醒", asyncio.run(sc.remind_due()) == 0)
    mid = send(a2["id"], "請好好休息").json()["id"]
    check("研究人員補充一句，不會重新催打電話", item(a2["id"])["contact"] == {"state": "waiting", "wait_min": None})
    run_sql("UPDATE staff_messages SET ts=? WHERE id=?", ago(61), mid)
    check("已經就醫後補的一句，過 1 小時也不催", asyncio.run(sc.remind_due()) == 0)
    ack_all()
    chat("我發燒39度", P2); a2 = alert_of("P002")
    age_staff_message(send(a2["id"]).json()["id"], 200); chat("還沒就醫", P2); age_reply("P002", 100)
    mid = send(a2["id"], "請現在就去急診").json()["id"]
    check("還沒就醫 → 再傳的訊息重新計時", item(a2["id"])["contact"] == {"state": "waiting", "wait_min": 60})
    run_sql("UPDATE staff_messages SET ts=? WHERE id=?", ago(61), mid); line_calls.clear()
    check("再傳的訊息 1 小時沒回覆 → 一樣提醒打電話", item(a2["id"])["contact"]["state"] == "call"
          and asyncio.run(sc.remind_due()) == 1 and asyncio.run(sc.remind_due()) == 0)
    ack_all(); llm.clear(); chat("白血球低要注意什麼？", P2)
    check("結案後病患發問直接由 AI 回答", len(llm) == 1)
    chat("我發燒39度", P2); a2 = alert_of("P002"); age_staff_message(send(a2["id"]).json()["id"], 61); ack_all()
    check("已結案不提醒", asyncio.run(sc.remind_due()) == 0)

    print("\n=== 注意、待處理提問 ===")
    chat("體溫37.6度", P3); a3 = alert_of("P003", "medium")
    age_staff_message(send(a3["id"]).json()["id"], 90)
    check("注意：不催打電話", asyncio.run(sc.remind_due()) == 0 and item(a3["id"])["contact"]["state"] == "waiting")
    ack_all()
    db.set_assessment_state("P003", "diarrhea", "ask_severity", {})
    aid = db.add_alert("P003", "x", "medium", None); send(aid)
    check("真人接手 → 結束進行中的症狀追問", db.get_assessment_state("P003") is None)
    ack_all()
    aid = db.add_alert("P003", "知識庫外提問：停車", "info", None); send(aid, "停車場在地下一樓")
    m = client.get("/staff-messages", headers=P3).json()[-1]
    check("待處理提問：單向回答，沒有按鈕、不要求回覆", m["quick_replies"] == [] and "請直接在這裡回覆" not in m["text"])
    llm.clear(); chat("白血球低要注意什麼？", P3)
    check("回答提問後，病患下一句照常由 AI 回答", len(llm) == 1)

    print("\n=== 逾時標示 ===")
    run_sql("DELETE FROM staff_messages")
    old = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
    x, y = db.add_alert("P004", "發燒", "high", None), db.add_alert("P004", "胸痛", "high", None)
    run_sql("UPDATE alerts SET ts=? WHERE id IN (?,?)", old, x, y)
    check("沒聯絡 → 兩筆都逾時", item(x)["overdue"] and item(y)["overdue"])
    send(x)
    check("聯絡過 → 同一病患的警示都不再標逾時", not item(x)["overdue"] and not item(y)["overdue"])

    print("\n=== 稽核與匯出 ===")
    send(x, "請回電 0912345678")
    staff = client.get("/logs/staff", headers=A).json()["items"]
    check("稽核有中文紀錄", any(i["action"] == "傳訊息給病患" and i["target"] == "P004" for i in staff)
          and all(i["action"] != i["event_type"] for i in staff))
    log = client.get("/logs/patient/P004", headers=R).json()["items"]
    check("病患 LOG 看得到研究人員訊息", any("研究人員 R001" == i["who"] for i in log))
    log2 = client.get("/logs/patient/P002", headers=R).json()["items"]
    check("病患 LOG 有打電話提醒，標為系統", any("改打電話" in i["summary"] and i["who"] == "系統" for i in log2))
    csv = client.get("/export/staff_messages.csv", headers=R).text
    check("可匯出、遮蔽電話、不含研究人員帳號", "P004" in csv and "0912345678" not in csv and "R001" not in csv)
    check("對話匯出不受影響", "請回電" not in client.get("/export/messages.csv", headers=R).text)

print("\n=== 舊資料庫升級 ===")
import sqlite3
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_staff_chat_v8.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
db.init_db()
c = sqlite3.connect(db.DB_PATH)
c.executescript("DROP TABLE staff_messages; ALTER TABLE alerts DROP COLUMN call_reminded_at; DELETE FROM schema_version;"
                "INSERT INTO schema_version VALUES (8,'x'); INSERT INTO alerts(patient_code,level,ts) VALUES ('P001','high','x');")
c.close()
db.init_db(); db.init_db()
check("v8 → 最新版：保留資料、補上欄位與表", rows("SELECT MAX(version) v FROM schema_version")[0]["v"] == db.SCHEMA_VERSION
      and rows("SELECT call_reminded_at FROM alerts") == [{"call_reminded_at": None}] and rows("SELECT * FROM staff_messages") == [])

print(f"\n通過 {_pass} / {_pass + _fail}")
if _fail:
    raise SystemExit(1)
