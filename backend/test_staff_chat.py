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
from safety_text import STAFF_QUICK_REPLIES, STAFF_TEMPLATES

settings.LLM_PROVIDER = "mock"
restore_hours = testutil.service_all_day()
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
    llm.clear(); chat("化療後可以吃什麼")
    check("沒綁 LINE、也還沒打開網頁看到：這句不是回覆，照常回答", llm == ["化療後可以吃什麼"] and item(a["id"])["contact"]["state"] == "call")
    client.get("/staff-messages", headers=P)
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
    client.post(f"/alerts/{a2['id']}/call", json={"result": "reached"}, headers=R)
    check("電話接通後不再催", item(a2["id"])["contact"]["state"] == "reached")
    ack_all(); photo()
    check("沒有在等回覆 → 不影響任何警示", [m["ts"] for m in item(a2["id"])["thread"] if m.get("unreadable")] == [it["thread"][-1]["ts"]])
    run_sql("DELETE FROM contact_log")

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
    check("不舒服：訊息沒送到 → 請改打電話，但不另外通知", item(a3["id"])["contact"]["state"] == "call"
          and item(a3["id"])["phone"]["why"] == "not_delivered" and asyncio.run(sc.remind_due()) == 0)
    client.get("/staff-messages", headers=P3)
    check("不舒服：病人在網頁看到了 → 等待回覆，不催打電話", item(a3["id"])["contact"] == {"state": "waiting", "wait_min": None})
    ack_all()
    db.set_assessment_state("P003", "diarrhea", "ask_severity", {})
    aid = db.add_alert("P003", "x", "medium", None); send(aid)
    check("還沒看到研究人員的訊息 → 症狀追問照常進行", db.get_assessment_state("P003") is not None)
    client.get("/staff-messages", headers=P3); chat("好一點了", P3)
    check("回覆研究人員 → 結束進行中的症狀追問", db.get_assessment_state("P003") is None)
    ack_all()
    db.set_assessment_state("P003", "diarrhea", "ask_field", {"score": 8})
    aid = db.add_alert("P003", "體溫37.6度", "medium", None); send(aid)
    client.get("/staff-messages", headers=P3); chat("一天5次", P3)
    check("正在問次數時被研究人員的訊息打斷：說過的 8 分仍建立警示並留下分數", alert_of("P003")["trigger"].endswith("8/10")
          and rows("SELECT score FROM symptom_scores WHERE patient_code='P003'") == [{"score": 8}])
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
    mid = send(x).json()["id"]
    check("訊息沒有送到 → 不算聯絡過，仍標逾時", item(x)["overdue"] and item(y)["overdue"])
    run_sql("UPDATE staff_messages SET via='line' WHERE id=?", mid)
    check("聯絡過 → 同一病患的警示都不再標逾時", not item(x)["overdue"] and not item(y)["overdue"])

    print("\n=== 電話紀錄 ===")
    def call(aid, result, h=R):
        return client.post(f"/alerts/{aid}/call", json={"result": result}, headers=h)

    def ack(aid, h=R, **k):
        return client.post(f"/alerts/{aid}/ack", json=k, headers=h)

    def phone(aid):
        i = item(aid); return i["contact"]["state"], i["phone"]["why"], i["phone"]["missed"]

    ack_all(); run_sql("DELETE FROM staff_messages")
    x, y = db.add_alert("P004", "發燒", "high", None, category="fever"), db.add_alert("P004", "胸痛", "high", None)
    run_sql("UPDATE alerts SET ts=? WHERE id IN (?,?)", ago(90), x, y)
    check("病患、未登入都不能記", call(x, "reached", P).status_code == 403
          and client.post(f"/alerts/{x}/call", json={"result": "reached"}).status_code == 401)
    check("結果只能是固定選項，不收文字", call(x, "病患說很喘").status_code == 422)
    check("不存在 → 404；沒答到不用記電話 → 400", call(99999, "reached").status_code == 404
          and call(db.add_alert("P004", "停車", "info", None), "reached").status_code == 400)
    check("以上都沒有留下紀錄", not rows("SELECT * FROM contact_log"))
    check("沒接 → 請再打，不會結案", call(x, "no_answer").status_code == 201 and phone(x) == ("call", "no_answer", 1)
          and item(x)["ack_at"] is None)
    check("打過電話就不再標逾時，同一位病患的另一筆也看得到", not item(x)["overdue"] and phone(y) == ("call", "no_answer", 1))
    call(y, "no_answer"); call(x, "no_answer")
    check("沒接 3 次（不論記在哪一筆）", phone(x)[2] == 3)
    call(x, "emergency_no_answer")
    check("緊急聯絡人也沒接", item(x)["phone"]["last"] == "emergency_no_answer" and phone(x)[0] == "call")
    call(x, "emergency_reached")
    check("聯絡上緊急聯絡人 → 已聯絡上", phone(x) == ("reached", None, 0) and item(x)["thread"][-1]["who"] == "call")
    call(x, "no_answer"); check("按錯再記一次，以最後一次為準", phone(x)[0] == "call"); call(x, "reached")
    m4 = send(x, "剛剛電話裡提到的，請現在去急診").json()["id"]
    run_sql("UPDATE staff_messages SET via='line' WHERE id=?", m4)
    check("聯絡上之後又傳訊息 → 重新等 60 分鐘", item(x)["contact"] == {"state": "waiting", "wait_min": 60})
    run_sql("UPDATE staff_messages SET ts=? WHERE id=?", ago(61), m4); run_sql("UPDATE contact_log SET ts=?", ago(80))
    check("等了 60 分鐘沒回覆 → 提醒一次", asyncio.run(sc.remind_due()) == 1 and asyncio.run(sc.remind_due()) == 0)
    run_sql("UPDATE alerts SET call_reminded_at=NULL"); call(x, "no_answer")
    check("已經有人在打電話 → 不用再提醒", asyncio.run(sc.remind_due()) == 0)
    check("資料表沒有號碼或文字欄位", set(rows("SELECT * FROM contact_log")[0]) == {"id", "alert_id", "patient_code", "account", "ts", "result"})

    print("\n=== 結案與處理結果 ===")
    check("處理結果只能是固定選項", ack(x, outcome="其他").status_code == 422)
    z = db.add_alert("P004", "剛進來的", "high", None)
    check("同一位病患的其他緊急會列出來", {o["id"] for o in item(x)["others"]} == {y, z})
    other = db.add_alert("P003", "別人", "high", None)
    check("不能一起結案別的病患 → 400，什麼都沒關", ack(x, outcome="got_care", also=[other]).status_code == 400 and not item(x)["ack_at"])
    r = ack(x, outcome="got_care", also=[y])
    check("一起結案，只關畫面上看到的那幾筆", r.status_code == 200 and r.json()["closed"] == [x, y]
          and item(y)["outcome"] == "got_care" and item(z)["ack_at"] is None)
    check("已結案不能再記電話 → 409", call(x, "reached").status_code == 409)
    client.post(f"/alerts/{x}/reopen", headers=R)
    check("復原：處理結果清空，電話紀錄還在", item(x)["outcome"] is None and any(t["who"] == "call" for t in item(x)["thread"]))
    a5 = db.add_alert("P003", "有點頭暈", "medium", None)
    check("不舒服：可以不選結果", ack(a5).status_code == 200)
    a5 = db.add_alert("P003", "停車", "info", None)
    check("沒答到：不存處理結果", ack(a5, outcome="got_care").status_code == 200 and item(a5)["outcome"] is None)
    acts = client.get("/logs/staff", headers=A).json()["items"]
    check("操作紀錄寫出電話結果與處理結果", any(i["action"] == "記錄電話" and "P004・沒接" in i["target"] for i in acts)
          and any(i["event_type"] == "ack_alert" and "P004・已就醫" in i["target"] for i in acts))
    log = [i["summary"] for i in client.get("/logs/patient/P004", headers=R).json()["items"]]
    check("病人的活動紀錄也有", "打電話：沒接" in log and "警示已處理：已就醫" in log)

    print("\n=== 系統的回覆沒有送到 LINE ===")
    ack_all(); q = db.add_message("P003", "patient", "我喘不過氣", channel="line")
    db.add_message("P003", "bot", "請撥打 119", answer_quality="redflag_shortcut")
    b = db.add_alert("P003", "喘不過氣", "high", q, category="cardiorespiratory")
    check("有送到 → 還沒聯絡", phone(b)[0] == "none")
    run_sql("UPDATE messages SET delivery_error='LINE 回應 429' WHERE reply_to=?", q)
    check("就醫指引沒送到 → 馬上請研究人員打電話", phone(b) == ("call", "bot_failed", 0))
    call(b, "reached"); check("電話聯絡上之後就不再催", phone(b)[0] == "reached")

    print("\n=== 有傷害自己的想法 ===")
    ack_all()
    db.set_setting("self_harm_contact", "社工室 分機 1234", "A001")
    chat("我不想活了", P2); s = alert_of("P002", "high")["id"]
    it = item(s)
    check("一開始就是請打電話，附院內窗口", phone(s) == ("call", "self_harm", 0) and it["self_harm_contact"] == "社工室 分機 1234")
    line_calls.clear(); mid = send(s, STAFF_TEMPLATES["self_harm"][0][1]).json()["id"]
    sent_msg = json.dumps(line_calls[0][1], ensure_ascii=False)
    check("也可以傳訊息：附 1925 與專用按鈕", "1925" in sent_msg and all(w in sent_msg for w in STAFF_QUICK_REPLIES["self_harm"])
          and "還沒就醫" not in sent_msg)
    check("傳了訊息還是要打電話", phone(s)[0] == "call")
    chat("已經好多了", P2)
    check("病患說好多了也不會停止提醒", phone(s)[0] == "call")
    run_sql("UPDATE staff_messages SET ts=? WHERE id=?", ago(70), mid); run_sql("UPDATE alerts SET ts=? WHERE id=?", ago(71), s)
    line_calls.clear()
    check("1 小時沒有電話紀錄 → 提醒研究人員，內容不透露類別", asyncio.run(sc.remind_due()) == 1
          and not any(w in json.dumps(line_calls, ensure_ascii=False) for w in ("自傷", "傷害", "P002")))
    call(s, "no_answer"); check("沒接 → 請再打", phone(s) == ("call", "no_answer", 1))
    call(s, "reached"); check("接通 → 已聯絡上", phone(s)[0] == "reached")
    check("沒勾「已啟動流程」不能結案", ack(s, outcome="got_care").status_code == 400 and item(s)["ack_at"] is None)
    f = db.add_alert("P002", "發燒", "high", None, category="fever")
    check("從別筆一起結案，也不能跳過這個確認", ack(f, outcome="got_care", also=[s]).status_code == 400 and item(f)["ack_at"] is None)
    check("勾選後可以結案，留下帳號與確認", ack(s, outcome="team_contacted", process_started=True).status_code == 200
          and json.loads(rows("SELECT payload FROM events WHERE event_type='ack_alert' ORDER BY id DESC LIMIT 1")[0]["payload"])["process_started"] is True)
    o = db.add_alert("P002", "模型判斷急症：人生好累", "high", None, category="other")
    mark = lambda aid, h=R: client.post(f"/alerts/{aid}/self-harm", headers=h).status_code
    check("AI 判斷的急症可以標成自傷；病患不能標", mark(o, P) == 403 and mark(o) == 200 and phone(o)[:2] == ("call", "self_harm"))
    check("已結案 409、不舒服 400、不存在 404", (mark(s), mark(db.add_alert("P002", "x", "medium", None)), mark(99999)) == (409, 400, 404))
    check("誤判可以直接結案，不用啟動流程", ack(o, outcome="false_alarm").status_code == 200)
    ack_all()

    print("\n=== 沒送到的訊息、電話聯絡上以後 ===")
    run_sql("DELETE FROM contact_log"); run_sql("DELETE FROM messages WHERE patient_code='P002'")
    x = db.add_alert("P002", "發燒", "high", None)
    line_fail[0] = "LINE 拒絕傳送"; send(x); line_fail[0] = None
    chat("謝謝", P2)
    check("沒送到之後病患說別的話：仍要打電話", phone(x)[:2] == ("call", "not_delivered") and not item(x)["contacted"])
    send(x)
    check("再傳一次有送到：等回覆", phone(x)[0] == "waiting")
    call(x, "reached"); llm.clear(); chat("化療後可以吃什麼", P2)
    check("電話已經聯絡上：病患接著問的問題照常回答", llm == ["化療後可以吃什麼"])
    h = db.add_alert("P002", "不想活", "high", None, category="self_harm")
    send(h); chat("我在家", P2); call(h, "no_answer")
    check("自傷：病患回覆過、電話沒接 → 還是要打電話", phone(h)[:2] == ("call", "no_answer"))
    call(h, "reached"); call(h, "no_answer")
    check("自傷：最後一次沒通就還沒完成", phone(h)[0] == "call")
    ack_all()
    i, u = db.add_alert("P002", "沒有答案", "info", None), db.add_alert("P002", "發燒", "high", None)
    send(i, "請回診時詢問您的醫師")
    check("只回答了別的問題，不算聯絡過緊急警示", not item(u)["contacted"] and not item(u)["touched"])
    ack_all()

    print("\n=== 沒接到電話以後，病患問別的問題 ===")
    run_sql("DELETE FROM contact_log"); run_sql("DELETE FROM messages WHERE patient_code='P002'")
    x = db.add_alert("P002", "發燒", "high", None)
    line_fail[0] = "LINE 拒絕傳送"; send(x); line_fail[0] = None
    call(x, "no_answer"); chat("化療後可以吃生魚片嗎", P2)
    check("不算回覆，仍要打電話", phone(x) == ("call", "no_answer", 1))
    send(x); chat("還沒就醫", P2); call(x, "no_answer"); chat("化療後可以吃生魚片嗎", P2)
    check("回覆過、之後沒接電話，再問別的問題：還是要再打", phone(x) == ("call", "no_answer", 1))
    send(x); call(x, "reached"); call(x, "no_answer"); llm.clear(); chat("還沒就醫", P2)
    check("接通按錯、改記沒接：病患的回覆照樣交給研究人員，不算電話已聯絡上", llm == [] and phone(x)[0] == "replied")
    ack_all()
    y, z = db.add_alert("P002", "發燒", "high", None), db.add_alert("P002", "體溫37.6度", "medium", None)
    send(y); send(z)
    check("兩筆都在等回覆：當作回覆緊急的那筆", sc.awaiting("P002")["alert_id"] == y)
    ack_all()
    w = db.add_alert("P003", "發燒", "high", None); send(w); call(w, "reached")
    client.get("/staff-messages", headers=P3)
    run_sql("UPDATE staff_messages SET ts=? WHERE alert_id=?", ago(70), w)
    check("電話已接通，病患後來才打開網頁：不會又變成要打電話", phone(w)[0] == "reached" and asyncio.run(sc.remind_due()) == 0 and sc.awaiting("P003") is None)
    ack_all()
    h, u = db.add_alert("P002", "不想活", "high", None, category="self_harm"), db.add_alert("P002", "發燒", "high", None)
    other = lambda: item(u)["others"][0]["reached"]
    before = other(); call(h, "reached")
    check("另一筆自傷是否已經通過電話", (before, other()) == (False, True))
    ack_all()

    print("\n=== 結束參加以後，還沒結案的緊急警示 ===")
    e1 = db.add_alert("P004", "發燒", "high", None); send(e1)
    e2 = db.add_alert("P004", "體溫37.6度", "medium", None)
    run_sql("UPDATE patients SET status='completed' WHERE pseudonym='P004'")
    check("請打電話，不能再傳訊息", phone(e1)[:2] == ("call", "ended") and send(e1).status_code == 409 and item(e2)["contact"]["state"] == "none")
    run_sql("UPDATE patients SET status='active' WHERE pseudonym='P004'"); ack_all()

    print("\n=== 綁錯人 ===")
    bind = lambda pid, uid: binding.redeem(uid, client.post(f"/admin/patients/{pid}/binding-code", headers=A).json()["code"])["ok"]
    say = lambda uid, text, n: (asyncio.run(line_bot._handle_event({"type": "message", "source": {"type": "user", "userId": uid}, "replyToken": "t",
        "webhookEventId": f"wrong{n}", "message": {"type": "text", "id": f"w{n}", "text": text}})), settle())
    check("綁錯人", bind("P003", "Uother"))
    say("Uother", "我發燒39度", 1)
    w = alert_of("P003")["id"]
    client.delete("/admin/patients/P003/binding?reason=wrong_person", headers=A)
    check("標出不是這位病人，並請改打電話給當時綁定的人", item(w)["wrong_person"] and phone(w)[:2] == ("call", "wrong_person"))
    line_calls.clear()
    r = send(w)
    check("不能傳訊息給這位病人 → 409", r.status_code == 409 and "綁錯人" in r.json()["detail"] and not line_calls)
    check("綁定本人", bind("P003", "Umine"))
    say("Umine", "我胸痛喘不過氣", 2)
    mine = alert_of("P003")["id"]
    call(w, "reached")
    m = item(mine)
    check("打給綁錯的人，不算聯絡過這位病人", not m["wrong_person"] and not m["contacted"] and m["others"] == [] and item(w)["contacted"])
    check("兩邊不能一起結案 → 400", ack(mine, outcome="got_care", also=[w]).status_code == 400 and ack(w, outcome="got_care", also=[mine]).status_code == 400)
    check("各自可以結案", ack(w, outcome="got_care").status_code == 200 and item(mine)["ack_at"] is None)
    send(mine); say("Umine", "已經在醫院了", 3)
    check("本人的警示照常聯絡與回覆", item(mine)["contact"]["state"] == "replied")
    ack_all()

    print("\n=== 說很嚴重以後就沒有再回答 ===")
    import assessment
    def quiet(step, data, hours, pid="P004"):
        db.set_assessment_state(pid, "diarrhea", step, data)
        run_sql("UPDATE assessment_state SET updated_at=? WHERE patient_code=?", ago(hours * 60), pid)
        n = len(rows("SELECT id FROM alerts")); asyncio.run(chat_service.finish_silent()); settle()
        return len(rows("SELECT id FROM alerts")) - n
    check("滿 2 小時：用已知的嚴重度建立警示", quiet("ask_field", {"score": 8}, 2.1) == 1 and alert_of("P004")["trigger"].endswith("8/10")
          and db.get_assessment_state("P004") is None)
    check("說「很痛」卻沒有確認是不是 7 分以上：也建立", quiet("confirm_severe", {"said": 7}, 2.1) == 1)
    check("還沒滿 2 小時、或不嚴重：不建立", [quiet("ask_field", {"score": 8}, 1.5), quiet("ask_field", {"score": 3}, 3), quiet("ask_severity", {}, 3)] == [0, 0, 0])
    db.set_assessment_state("P004", "diarrhea", "ask_field", {"score": 8})
    r = assessment.advance("P004", db.get_assessment_state("P004"), "不用了")
    check("說了 8 分後不想再回答次數：照樣通知", r.done and r.escalate and r.score == 8)
    ack_all()

    print("\n=== 訊息範本 ===")
    t = client.get("/staff-templates", headers=R).json()
    check("每種情境都有範本", set(t) == {"high", "self_harm", "medium", "self_harm_after", "info", "contact", "withdraw", "review", "no_answer", "after_reply"} and all(t.values()))
    check("病患不能讀", client.get("/staff-templates", headers=P).status_code == 403)
    texts = [x[1] for v in t.values() for x in v]
    check("範本不含停藥、調藥的指示，自傷範本有 1925", not any(w in s for s in texts for w in ("停藥", "劑量", "吃藥", "止痛"))
          and all("1925" in x[1] for x in t["self_harm"] + t["self_harm_after"]))
    ack_all()

    print("\n=== 稽核與匯出 ===")
    x = db.add_alert("P004", "發燒", "high", None)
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

    print("\n=== 服務時段：下班後才到時間的提醒，等下一個上班時間（假時鐘）===")
    restore_hours(); ack_all(); run_sql("DELETE FROM contact_log")
    TW = timezone(timedelta(hours=8))
    at = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=TW)          # 2027-01-08 是星期五
    utc = lambda t: t.astimezone(timezone.utc).isoformat()
    f = db.add_alert("P004", "發燒", "high", None)
    run_sql("UPDATE alerts SET ts=? WHERE id=?", utc(at(8, 16, 30)), f)
    run_sql("INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via) VALUES ('P004',?,'R001','還好嗎',?,'line')", f, utc(at(8, 16, 50)))
    remind = lambda t: asyncio.run(sc.remind_due(t))
    line_calls.clear()
    check("週五 16:50 傳、17:50 到時間 → 下班後、週末都不提醒", [remind(at(8, 17, 55)), remind(at(9, 10)), remind(at(10, 10))] == [0, 0, 0] and not line_calls)
    db.set_setting("holidays", ["2027-01-11"])
    check("週一放假 → 也不提醒", remind(at(11, 9)) == 0)
    check("週二 08:00 提醒一次", remind(at(12, 7, 59)) == 0 and remind(at(12, 8)) == 1 and remind(at(12, 8, 1)) == 0 and len(line_calls) == 1)
    db.set_setting("holidays", [])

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
