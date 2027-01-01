"""
研究工作台「回覆狀況」（workbench.py）測試，不需 API key、不連外。

驗證：提問與回覆正確配對（含連續兩則）、需要處理的項目不漏列、核對與標記有問題的流程、
標記不混入紅旗統計、權限與稽核、舊資料庫升級。

執行：cd backend && python -X utf8 test_workbench.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import asyncio
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_workbench.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

from fastapi.testclient import TestClient
import auth
import chat_service
import main
import staff_chat
import stats
import workbench as wb
from config import settings

settings.LLM_PROVIDER = "mock"
restore = testutil.service_all_day()
staff_chat.CHECK_EVERY_SEC = 3600
_pass = _fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗")


def rows(sql, *a):
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(sql, a)]


def old(mid, minutes):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with db.get_conn() as conn:
        conn.execute("UPDATE messages SET ts=? WHERE id=?", (ts, mid))
        conn.execute("UPDATE alerts SET ts=? WHERE source_message_id=?", (ts, mid))


def turn(pid, q, a, quality, minutes=0):
    m = db.add_message(pid, "patient", q)
    db.add_message(pid, "bot", a, answer_quality=quality, rag_sources=["ONC-17 口腔黏膜炎"])
    if minutes:
        old(m, minutes)
    return m


with TestClient(main.app) as c:
    staff = testutil.login_headers(c, "R001", "research123")
    admin = testutil.login_headers(c, "A001", "admin123")
    patient = testutil.login_headers(c, "P001", "patient123")
    for i in range(2, 6):
        auth.create_user(f"P00{i}", "patient123", "patient", pseudonym=f"P00{i}")
    get = lambda **k: c.get("/replies", headers=staff, params=k).json()

    print("[1] 配對與分類")
    good = turn("P001", "嘴巴破怎麼辦", "用溫鹽水漱口（ONC-17）", "grounded")
    bad = turn("P001", "可以吃木瓜嗎", "可以", "uncited")
    d = get(view="all")
    by = {i["id"]: i for i in d["items"]}
    check("提問與回覆成對", by[good]["answer"].startswith("用溫鹽水") and by[good]["kind"] == "ok" and not by[good]["todo"])
    check("沒標依據 → 需要核對", by[bad]["kind"] == "check" and by[bad]["todo"])
    check("新的在前", [i["id"] for i in d["items"]][:2] == [bad, good])
    check("todo 只列需要處理的", [i["id"] for i in get()["items"]] == [bad])
    for q in ("citation_mismatch", "deflected_off_source", "llm_error", "safety_escalation"):
        m = turn("P002", q, "x", q)
        check(f"{q} → 需要核對", wb.get(m)["kind"] == "check")
    for q in ("assessment", "staff_reply_ack"):
        check(f"{q} → 不用處理", not wb.get(turn("P002", q, "x", q))["todo"])
    silent = db.add_message("P003", "patient", "有人在嗎", channel="web")
    check("剛送出還沒回覆 → 不算問題", wb.get(silent)["kind"] == "pending" and not wb.get(silent)["todo"])
    old(silent, 5)
    check("超過 2 分鐘沒有回覆 → 列出來", wb.get(silent)["kind"] == "no_answer" and wb.get(silent)["todo"])

    legacy = db.add_message("P003", "patient", "舊資料")
    old(legacy, 5)
    check("舊資料（未記錄管道）的配對是推算的，不判定沒回覆", not wb.get(legacy)["todo"])
    two_r = turn("P003", "連問兩題", "第一則回覆", "grounded")
    db.add_message("P003", "bot", "第二則沒標依據", answer_quality="uncited")
    check("同一則有兩筆回覆時，有問題的那筆不會被蓋掉", wb.get(two_r)["todo"] and wb.get(two_r)["answer"] == "第二則沒標依據")
    c.post(f"/replies/{two_r}/review", headers=staff, json={"verdict": "ok"})
    slow_m = db.add_message("P003", "patient", "很慢才回", channel="line")
    old(slow_m, 5)
    c.post(f"/replies/{slow_m}/review", headers=staff, json={"verdict": "ok"})
    check("沒回覆的核對後離開清單", not wb.get(slow_m)["todo"])
    db.add_message("P003", "bot", "遲到又沒標依據", answer_quality="uncited")
    check("核對之後才到的回覆要重新檢查", wb.get(slow_m)["todo"] and wb.get(slow_m)["kind"] == "check")
    seen = wb.get(slow_m)["review"]["id"]
    c.post(f"/replies/{slow_m}/review", headers=admin, json={"verdict": "ok", "seen": seen})
    r = c.post(f"/replies/{slow_m}/review", headers=staff, json={"verdict": "issue", "seen": seen})
    check("兩人同時核對：後按的收到 409，不覆蓋先核對的", r.status_code == 409 and wb.get(slow_m)["review"]["account"] == "A001"
          and not wb.get(slow_m)["alerts"])

    print("[2] 同一位病患連續傳兩則，回覆不會配錯")

    async def two():
        ev = asyncio.Event()
        orig = chat_service._rag_answer

        async def slow(pid, text, *a, **k):
            if "白血球" in text:
                await ev.wait()                       # 第一則較慢，第二則先回
            r = await orig(pid, text, *a, **k)
            ev.set()
            return r
        chat_service._rag_answer = slow
        try:
            await asyncio.gather(chat_service.process_message("P004", "白血球低下要怎麼預防感染"),
                                 chat_service.process_message("P004", "掉頭髮要怎麼照顧"))
        finally:
            chat_service._rag_answer = orig
    asyncio.run(two())
    p4 = {i["question"]: i for i in get(view="all", patient="P004")["items"]}
    check("第一則（較慢）配到白血球單張", any("ONC-25" in s for s in p4["白血球低下要怎麼預防感染"]["sources"]))
    check("第二則（先回）配到掉髮單張", any("ONC-24" in s for s in p4["掉頭髮要怎麼照顧"]["sources"]))

    print("[3] 警示與排序")
    c.post("/chat", headers=patient, json={"message": "明天股票會漲嗎"})
    c.post("/chat", headers=patient, json={"message": "我發燒 38.5 度"})
    d = get()
    check("緊急排最前面", d["items"][0]["kind"] == "high" and d["items"][0]["alerts"][0]["level"] == "high")
    check("知識庫外提問列入答不出來", [i["question"] for i in get(view="unanswered")["items"]] == ["明天股票會漲嗎"])
    check("各分類筆數與清單一致", all(len(get(view=v)["items"]) == d["counts"][v] for v in wb.VIEWS))
    hid = d["items"][0]["alerts"][0]["id"]
    old(d["items"][0]["id"], 90)
    check("超過時限標逾時", get(view="urgent")["items"][0]["alerts"][0]["overdue"])
    with db.get_conn() as conn:
        conn.execute("INSERT INTO alerts(patient_code, trigger, level, source_message_id, ts) VALUES ('P005','舊警示','high',NULL,?)", (db._now(),))
    check("沒有對應訊息的警示也列出來", any(i["id"] is None and i["patient_code"] == "P005" for i in get()["items"]))
    oid = next(i for i in get()["items"] if i["id"] is None)["alerts"][0]["id"]
    GOT = {"outcome": "got_care"}
    c.post(f"/alerts/{oid}/ack", headers=staff, json=GOT); c.post(f"/alerts/{hid}/ack", headers=staff, json=GOT)
    check("處理結果存在警示上", rows("SELECT outcome FROM alerts WHERE id=?", hid)[0]["outcome"] == "got_care")
    check("已處理後離開清單", not get(view="urgent")["items"] and get()["counts"]["urgent"] == 0)
    with db.get_conn() as conn:
        conn.execute("UPDATE alerts SET call_reminded_at='x' WHERE id=?", (hid,))
    check("按錯可以復原：回到緊急，打電話提醒重新計算", c.post(f"/alerts/{hid}/reopen", headers=staff).status_code == 200
          and get(view="urgent")["items"][0]["kind"] == "high"
          and rows("SELECT ack_by, ack_at, outcome, call_reminded_at FROM alerts WHERE id=?", hid)
          == [dict(ack_by=None, ack_at=None, outcome=None, call_reminded_at=None)])
    check("復原留下紀錄，寫明原本是誰結案", "R001" in rows("SELECT payload FROM events WHERE event_type='reopen_alert'")[0]["payload"])
    check("沒結案的不能再復原；不存在 404；病患不能用", c.post(f"/alerts/{hid}/reopen", headers=staff).status_code == 409
          and c.post("/alerts/99999/reopen", headers=staff).status_code == 404
          and c.post(f"/alerts/{hid}/reopen", headers=patient).status_code == 403)
    c.post(f"/alerts/{hid}/message", headers=staff, json={"text": "請問是否已就醫？"})
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via='line' WHERE alert_id=?", (hid,))
    asyncio.run(chat_service.process_message("P005", "我發燒 39 度", channel="line"))
    new = get()["items"]
    check("已傳訊息在等回覆的，不擋住新的緊急警示", new[0]["patient_code"] == "P005" and new[-1]["alerts"][0]["id"] == hid
          and c.get("/home", headers=staff).json()["next"]["patient_code"] == "P005")
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET ts=? WHERE alert_id=?", ((datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(), hid))
    check("60 分鐘沒回覆要打電話的，回到最前面", get()["items"][0]["alerts"][0]["id"] == hid)
    check("對已經開著的警示按復原（409）不會重設提醒", staff_chat and c.post(f"/alerts/{hid}/reopen", headers=staff).status_code == 409)
    ago = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).isoformat()
    with db.get_conn() as conn:                       # 病人回覆後又追問，之後沒消息：沒有倒數，不可以沉到最後
        conn.execute("UPDATE staff_messages SET ts=? WHERE alert_id=?", (ago(70), hid))
        conn.execute("INSERT INTO messages(patient_code,role,content,ts,channel) VALUES ('P001','patient','還沒',?,'line')", (ago(69),))
        conn.execute("INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via) VALUES ('P001',?,'R001','請去急診',?,'line')", (hid, ago(68)))
    check("追問後沒消息的緊急警示仍排在一般事項前面", {i["kind"] for i in get()["items"][:2]} == {"high"})
    med = db.add_message("P002", "patient", "有點頭暈", channel="line")
    db.add_message("P002", "bot", "請多休息（ONC-37）", answer_quality="grounded")
    mid = db.add_alert("P002", "頭暈", "medium", med)
    where = lambda: [i["id"] for i in get()["items"]].index(med)
    with db.get_conn() as conn:
        conn.execute("INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via) VALUES ('P002',?,'R001','還好嗎',?,'line')", (mid, db._now()))
    n_all = len(get()["items"])
    check("不舒服：訊息已送到，先排後面", where() == n_all - 1)
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via='web', error='x' WHERE alert_id=?", (mid,))
    check("不舒服：訊息沒送到，留在原本順序", where() < n_all - 1)
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_messages SET via='line', error=NULL, ts=? WHERE alert_id=?", (ago(300), mid))
    check("不舒服：超過時限沒回覆，回到原本順序", where() < n_all - 1)
    c.post(f"/alerts/{mid}/ack", headers=staff)
    for i in get(view="urgent")["items"]:
        c.post(f"/alerts/{i['alerts'][0]['id']}/ack", headers=staff, json=GOT)

    print("[3b] 服務時段與自傷排序")
    asyncio.run(chat_service.process_message("P003", "我發燒 39 度", channel="line"))
    asyncio.run(chat_service.process_message("P004", "我不想活了", channel="line"))
    check("自傷排在其他緊急前面", get()["items"][0]["patient_code"] == "P004" and get()["items"][1]["patient_code"] == "P003")
    for i in get(view="urgent")["items"]:
        c.post(f"/alerts/{i['alerts'][0]['id']}/ack", headers=staff, json={"outcome": "got_care", "process_started": True})
    restore()
    TW = timezone(timedelta(hours=8))
    at = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=TW)          # 2027-01-08 是星期五
    def seen(level, made, now):
        a = {"id": 0, "patient_code": "P009", "level": level, "category": None, "ack_at": None, "source_message_id": None,
             "ts": made.astimezone(timezone.utc).isoformat()}
        return wb.decorate([a], now)[0]
    over = lambda *a: seen(*a)["overdue"]
    check("週五 16:50 的緊急：週末不算，週一 08:50 才滿 1 小時", not over("high", at(8, 16, 50), at(10, 12))
          and not over("high", at(8, 16, 50), at(11, 8, 49)) and over("high", at(8, 16, 50), at(11, 8, 51)))
    check("不舒服 4 小時", not over("medium", at(8, 9), at(8, 12, 59)) and over("medium", at(8, 9), at(8, 13, 1)))
    check("沒答到與要更正 1 個工作日", all(not over(l, at(7, 9), at(8, 8, 59)) and over(l, at(7, 9), at(8, 9, 1)) for l in ("info", "review")))
    check("下班後發生的，寫出哪天上午處理；服務時段內的不寫", seen("high", at(8, 20), at(9, 9))["due_day"] == "2027-01-11"
          and seen("high", at(8, 10), at(8, 10, 5))["due_day"] is None)
    db.set_setting("holidays", ["2027-01-11"])
    check("假日往後延", seen("high", at(8, 20), at(9, 9))["due_day"] == "2027-01-12" and not over("high", at(8, 20), at(11, 12)))
    db.set_setting("holidays", [])
    late = lambda *t: seen("high", at(8, 9), at(8, *t))["late_today"]
    check("16:00 以後傳訊息，1 小時後已下班 → 建議直接打電話", not late(15, 59) and late(16, 0) and late(20, 0) and not late(7, 30))
    testutil.service_all_day()

    print("[4] 核對與標記")
    before = stats.cohort_overview()["alerts"]
    r = c.post(f"/replies/{bad}/review", headers=staff, json={"verdict": "ok"}).json()
    check("核對沒問題 → 不再列入，留下核對者", not r["todo"] and r["review"]["account"] == "R001")
    r = c.post(f"/replies/{good}/review", headers=staff, json={"verdict": "issue", "note": "漱口次數不對"}).json()
    check("標記有問題 → 開一筆待處理", r["todo"] and r["kind"] == "review" and "漱口次數不對" in r["alerts"][0]["trigger"])
    c.post(f"/replies/{good}/review", headers=staff, json={"verdict": "issue"})
    check("重複標記不會重複開", len(wb.get(good)["alerts"]) == 1)
    check("標記不算紅旗", stats.cohort_overview()["alerts"] == before)
    aid = r["alerts"][0]["id"]
    s = c.post(f"/alerts/{aid}/message", headers=staff, json={"text": "補充說明：每天四次"})
    check("可以從這一則傳訊息給病人", s.status_code == 201 and wb.get(good)["alerts"][0]["thread"][0]["content"].startswith("補充說明"))
    box = c.get("/staff-messages", headers=patient).json()
    check("更正訊息不要求病人回覆", "補充說明" in box[-1]["text"] and "請直接在這裡回覆" not in str(box[-1]))
    a = c.post("/chat", headers=patient, json={"message": "白血球低下要怎麼預防感染"}).json()
    check("更正後病人接著問，仍由 AI 回答", a["sources"] and "已收到您的回覆" not in a["response"])
    c.post(f"/alerts/{aid}/ack", headers=staff)
    check("已處理後離開清單", not wb.get(good)["todo"] and wb.get(good)["kind"] == "review")
    check("不會送出緊急通知", not rows("SELECT 1 FROM events WHERE event_type LIKE 'alert_notif%' AND payload LIKE ?", f'%"alert_id": {aid}%'))

    print("[5] 篩選與分頁")
    check("搜尋提問與回答", [i["id"] for i in get(view="all", q="木瓜")["items"]] == [bad])
    check("搜尋字元照字面比對", not get(view="all", q="%")["items"])
    check("只看一位病人", {i["patient_code"] for i in get(view="all", patient="P002")["items"]} == {"P002"})
    p1 = get(view="all", limit=2); p2 = get(view="all", limit=2, before=p1["items"][-1]["id"])
    check("往前翻頁不重複", p1["more"] and max(i["id"] for i in p2["items"]) < min(i["id"] for i in p1["items"]))

    print("[5b] 首頁、分類與 LINE 標示")
    h = c.get("/home", headers=staff).json()
    n = h["counts"]
    check("四類加起來就是要處理的總數", n["todo"] == n["urgent"] + n["care"] + n["unanswered"] + n["check"] > 0)
    check("每類的數字和清單筆數一致", all(len(get(view=v)["items"]) == n[v] for v in ("urgent", "care", "unanswered", "check")))
    check("首頁的下一步就是清單第一筆", h["next"] == get()["items"][0] or h["next"]["id"] == get()["items"][0]["id"])
    asyncio.run(chat_service.process_message("P005", "白血球低下要怎麼預防感染", channel="line"))
    h2 = c.get("/home", headers=staff).json()
    check("LINE 訊息馬上出現在最新訊息並標示 LINE", h2["latest"][0]["patient_code"] == "P005" and h2["latest"][0]["channel"] == "line")
    check("近 7 天依管道計數", len(h2["trend"]) == 7 and h2["trend"][-1]["line"] == h["trend"][-1]["line"] + 1)
    sent = []
    async def spy(d): sent.append(d); return 0
    real, main.manager.broadcast_alert = main.manager.broadcast_alert, spy
    asyncio.run(chat_service.process_message("P005", "白血球低下可以運動嗎", channel="line"))
    main.manager.broadcast_alert = real
    check("一般訊息也即時推給工作台，且不含內容", [s["type"] for s in sent] == ["NEW_MESSAGE", "REPLY_DONE"]
          and all(set(s) == {"type", "patient_id", "channel"} for s in sent))
    check("病患看不到首頁資料", c.get("/home", headers=patient).status_code == 403)

    print("[6] 權限與稽核")
    check("病患不能看", c.get("/replies", headers=patient).status_code == 403
          and c.post(f"/replies/{good}/review", headers=patient, json={"verdict": "ok"}).status_code == 403)
    check("沒登入不能看", c.get("/replies").status_code == 401)
    check("不存在的提問 404", c.post("/replies/99999/review", headers=staff, json={"verdict": "ok"}).status_code == 404)
    check("機器人的訊息不能當成提問", c.get(f"/replies/{good + 1}", headers=staff).status_code == 404)
    check("參數不合法 422", c.get("/replies", headers=staff, params={"view": "x"}).status_code == 422)
    views = lambda: len(rows("SELECT 1 FROM events WHERE event_type='view_replies' AND actor='R001'"))
    n = views(); get(); get(); get(view="all", q="木瓜")
    check("自動更新、重複看同一範圍不會灌爆稽核紀錄", views() == n)
    get(view="all", q="沒搜過的字")
    log = c.get("/logs/staff", headers=admin).json()["items"]
    check("換了搜尋範圍就會記錄，並寫出看了什麼", views() == n + 1 and any("沒搜過的字" in x["target"] for x in log)
          and any(x["target"] == "首頁" for x in log))
    check("看單一病人會記到該病人", rows("SELECT 1 FROM events WHERE event_type='view_replies' AND patient_code='P002'"))
    check("核對留有稽核紀錄", rows("SELECT 1 FROM events WHERE event_type='reply_reviewed' AND actor='R001'"))
    check("回傳內容不含真名", "測試病患" not in c.get("/replies?view=all", headers=staff).text)

    print("[7] 單張全文")
    t = c.get("/admin/leaflets/hemato-oncology/ONC-17/text", headers=admin)
    check("管理者看得到 AI 讀到的內容", t.status_code == 200 and "漱口" in t.json()["text"])
    check("研究人員看不到", c.get("/admin/leaflets/hemato-oncology/ONC-17/text", headers=staff).status_code == 403)
    check("未啟用的單張 404", c.get("/admin/leaflets/hemato-oncology/ONC-06/text", headers=admin).status_code == 404)

print("[8] 舊資料庫升級")
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_workbench_old.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
db.init_db()
o = sqlite3.connect(db.DB_PATH)
o.executescript("DROP INDEX idx_messages_reply; ALTER TABLE messages DROP COLUMN reply_to; DROP TABLE reply_reviews;"
                "DELETE FROM schema_version; INSERT INTO schema_version VALUES (9,'x');"
                "INSERT INTO messages(patient_code,role,content,ts) VALUES ('P001','patient','問1','2026-01-01T00:00:00+00:00'),"
                "('P002','patient','別人','2026-01-01T00:00:01+00:00'),('P001','bot','答1','2026-01-01T00:00:02+00:00');")
o.close()
db.init_db(); db.init_db()
check("舊版 → 最新版：舊回覆補上對應的提問", wb.get(1)["answer"] == "答1" and wb.get(2)["answer"] is None
      and rows("SELECT MAX(version) v FROM schema_version")[0]["v"] == db.SCHEMA_VERSION)

print(f"\n通過 {_pass} / {_pass + _fail}")
if _fail:
    raise SystemExit(1)
