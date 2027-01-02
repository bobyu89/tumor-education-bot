"""
LINE 通行碼綁定與 webhook 測試。不需真的 LINE 帳號：
用測試用 Channel Secret 自行簽章，並攔截送往 LINE API 的請求。不需 API key。

執行：cd backend && python -X utf8 test_binding.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import base64
import hashlib
import hmac
import json
import sys
import tempfile
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_binding.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

from fastapi.testclient import TestClient

import binding
import line_bot
import main
import rag
import staff_notify
from config import settings

rag.retriever.query = lambda *a, **k: []     # 不呼叫外部 LLM

SENT: list[tuple[str, dict]] = []
WAITING: list[dict] = []                      # 「輸入中」動畫
REPLY_OK, PUSH_ERROR = [True], [None]
async def _fake_call(url, payload):           # 攔截送往 LINE 的請求
    if url == line_bot.LOADING:
        WAITING.append(payload); return True
    SENT.append((url.removeprefix(line_bot.API), payload))
    return REPLY_OK[0]
async def _fake_push(user_id, message, retry_key):      # 推播走 staff_notify（失敗會重試）
    SENT.append(("/push", {"to": user_id, "messages": [message]}))
    if PUSH_ERROR[0]:
        raise staff_notify.NotifyError(*PUSH_ERROR[0])
line_bot._call = _fake_call
staff_notify._send_line = _fake_push
staff_notify.RETRY_DELAYS = (0, 0)

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")


def last_text() -> str:
    msg = SENT[-1][1]["messages"][0]
    return msg["text"] if msg["type"] == "text" else "\n".join(t["text"] for t in msg["contents"]["body"]["contents"])


def rows(sql, *a):
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(sql, a)]


with TestClient(main.app) as client:
    A = testutil.login_headers(client, "A001", "admin123")
    R = testutil.login_headers(client, "R001", "research123")

    print("=== 管理者建立病患 ===")
    check("研究者不能建立病患 → 403",
          client.post("/admin/patients", json={"pseudonym": "P002"}, headers=R).status_code == 403)
    check("代號格式錯誤 → 400",
          client.post("/admin/patients", json={"pseudonym": "王小明"}, headers=A).status_code == 400)
    r = client.post("/admin/patients", headers=A,
                    json={"pseudonym": "P002", "cancer_type": "肺癌", "age": 61, "gender": "女"})
    check("建立 P002 → 201", r.status_code == 201)
    check("重複代號 → 409",
          client.post("/admin/patients", json={"pseudonym": "P002"}, headers=A).status_code == 409)

    print("\n=== 發通行碼 ===")
    check("研究者不能發碼 → 403",
          client.post("/admin/patients/P002/binding-code", headers=R).status_code == 403)
    check("不存在的病患 → 404",
          client.post("/admin/patients/P777/binding-code", headers=A).status_code == 404)
    first = client.post("/admin/patients/P002/binding-code", headers=A).json()["code"]
    issued = client.post("/admin/patients/P002/binding-code", headers=A).json()
    code = issued["code"]
    check("格式 XXXX-XXXX", len(code) == 9 and code[4] == "-")
    check("不含易混淆字元 0 O 1 I L", not set(code.replace("-", "")) & set("0O1IL"))
    with db.get_conn() as conn:
        stored = [r["code_hash"] for r in conn.execute("SELECT code_hash FROM binding_codes")]
    check("資料庫只存雜湊，不存明碼", code.replace("-", "") not in json.dumps(stored))

    print("\n=== 兌換 ===")
    check("重新發碼後，舊碼失效", binding.redeem("U_old", first)["reason"] == "invalid")
    ok = binding.redeem("U_alice", code.lower().replace("-", " "))   # 小寫、空格也接受
    check("正確通行碼 → 綁定成功", ok["ok"] and ok["patient_code"] == "P002")
    check("LINE userId 已對應 P002", binding.patient_for_line("U_alice") == "P002")
    check("同一組碼不能再用", binding.redeem("U_bob", code)["reason"] == "invalid")
    check("已綁定者再兌換 → already_bound", binding.redeem("U_alice", code)["reason"] == "already_bound")

    print("\n=== 手打與貼上的各種寫法 ===")
    for raw in ("通行碼：ABCD-2345", "abcd 2345", "ＡＢＣＤ－２３４５", "ABCD—2345", "我的碼是ABCD2345，謝謝", "「ABCD-2345」", "ABCD\n2345"):
        check(f"{raw!r} → 找得到", binding.find_code(raw) == "ABCD2345")
    for raw in ("你好", "我發燒39度", "0912345678", "血小板 23000", "ABCD-234"):
        check(f"{raw!r} → 不當成通行碼", binding.find_code(raw) is None)
    check("少一個字 → 說明要 8 個字", "8 個字" in binding.code_problem("ABCD-234"))
    check("打成 0 或 O → 提醒沒有這些字", "不會有數字 0" in binding.code_problem("ABCD-2340"))
    check("一般的話不提醒", binding.code_problem("你好") is None and binding.code_problem("0912345678") is None and binding.code_problem("我想問白血球") is None)

    print("\n=== 防暴力猜碼 ===")
    for _ in range(binding.MAX_FAILS):
        binding.redeem("U_attacker", "AAAA-AAAA")
    fresh = client.post("/admin/patients/P001/binding-code", headers=A).json()["code"]
    check(f"輸錯 {binding.MAX_FAILS} 次後，即使碼正確也暫時鎖定",
          binding.redeem("U_attacker", fresh)["reason"] == "rate_limited")
    check("其他人不受影響", binding.redeem("U_carol", fresh)["ok"])

    print("\n=== 過期 ===")
    exp = client.post("/admin/patients/P002/binding-code", headers=A).json()["code"]
    with db.get_conn() as conn:
        conn.execute("UPDATE binding_codes SET expires_at='2000-01-01T00:00:00+00:00' WHERE used_at IS NULL")
    check("過期的碼不能用", binding.redeem("U_dave", exp)["reason"] == "invalid")

    print("\n=== 一位病患只綁一個 LINE ===")
    again = client.post("/admin/patients/P002/binding-code", headers=A).json()["code"]
    binding.redeem("U_alice_newphone", again)
    check("新 LINE 綁定 P002", binding.patient_for_line("U_alice_newphone") == "P002")
    check("舊 LINE 自動失效", binding.patient_for_line("U_alice") is None)

    print("\n=== 解除綁定 ===")
    check("研究者不能解除 → 403", client.delete("/admin/patients/P002/binding", headers=R).status_code == 403)
    check("管理者解除 → 200", client.delete("/admin/patients/P002/binding", headers=A).status_code == 200)
    check("解除後查不到", binding.patient_for_line("U_alice_newphone") is None)
    check("再解除一次 → 404", client.delete("/admin/patients/P002/binding", headers=A).status_code == 404)

    print("\n=== 病患清單（含綁定狀態，無真名）===")
    plist = client.get("/admin/patients", headers=A).json()
    p1 = next(p for p in plist if p["pseudonym"] == "P001")
    check("P001 顯示已綁定（U_carol）", p1["bound_at"] is not None)
    check("清單不含真名", "測試病患" not in json.dumps(plist, ensure_ascii=False))

    # ── LINE webhook ──
    print("\n=== Webhook：未設定金鑰時不存在 ===")
    settings.LINE_CHANNEL_SECRET, settings.LINE_CHANNEL_ACCESS_TOKEN = "", ""
    check("未設定 → 404", client.post("/line/webhook", content=b"{}").status_code == 404)

    settings.LINE_CHANNEL_SECRET, settings.LINE_CHANNEL_ACCESS_TOKEN = "test-channel-secret", "test-token"

    def hook(events, *, good_sig=True):
        body = json.dumps({"destination": "x", "events": events}, ensure_ascii=False).encode()
        sig = base64.b64encode(hmac.new(b"test-channel-secret", body, hashlib.sha256).digest()).decode()
        return client.post("/line/webhook", content=body,
                           headers={"X-Line-Signature": sig if good_sig else "forged",
                                    "Content-Type": "application/json"})

    def text_event(uid, text, eid):
        return {"type": "message", "webhookEventId": eid, "replyToken": f"rt-{eid}",
                "source": {"type": "user", "userId": uid},
                "message": {"type": "text", "id": eid, "text": text}}

    print("\n=== Webhook：驗簽 ===")
    check("偽造簽章 → 400", hook([], good_sig=False).status_code == 400)
    check("LINE Console『Verify』（空事件）→ 200", hook([]).status_code == 200)

    print("\n=== Webhook：病患完整流程 ===")
    hook([{"type": "follow", "webhookEventId": "e0", "replyToken": "rt0",
           "source": {"type": "user", "userId": "U_new"}}])
    check("加好友 → 歡迎並請輸入通行碼，說明是 AI", "通行碼" in last_text() and "AI" in last_text())
    hook([{"type": "message", "webhookEventId": "e0i", "replyToken": "rt", "source": {"type": "user", "userId": "U_new"},
           "message": {"type": "image", "id": "1"}}])
    check("未綁定傳照片 → 看不到，並請輸入通行碼", "看不到照片" in last_text() and "通行碼" in last_text())
    hook([text_event("U_new", "ABCD-234", "e0c")])
    check("少打一個字 → 提示，不算輸錯", "8 個字" in last_text() and binding._recent_failures("U_new") == 0)

    hook([text_event("U_new", "你好", "e1")])
    check("未綁定打招呼 → 請輸入通行碼（不算輸錯）",
          "通行碼" in last_text() and binding._recent_failures("U_new") == 0)

    hook([text_event("U_new", "我突然胸痛", "e2")])
    check("未綁定但說胸痛 → 仍先給緊急指引", "119" in last_text())
    check("未綁定：沒有記錄也沒有通知，不可以說有", "提醒研究人員" not in last_text() and "不要等待" in last_text())

    line_code = client.post("/admin/patients/P002/binding-code", headers=A).json()["code"]
    hook([text_event("U_new", f"通行碼：{line_code.lower()}", "e3")])
    check("輸入通行碼 → 綁定完成", "綁定完成" in last_text() and binding.patient_for_line("U_new") == "P002")
    check("綁定完成訊息：是 AI、不是 24 小時、不要寫個資、附範例問題",
          all(w in last_text() for w in ("不是真人", "不是 24 小時", "119", line_bot.PRIVACY_NOTE))
          and len(SENT[-1][1]["messages"][0]["quickReply"]["items"]) == 3)
    hook([text_event("U_new", line_code, "e3b")])
    check("再傳一次通行碼 → 說已經完成；不存檔", "已經綁定" in last_text() and not rows("SELECT 1 FROM messages WHERE patient_code='P002'"))

    SENT.clear()
    hook([text_event("U_new", "我突然胸痛喘不過氣", "e4")])
    msg = SENT[-1][1]["messages"][0]
    check("已綁定說胸痛 → 用 reply token 立即回覆", SENT[-1][0] == "/reply")
    check("居家版指引：119，不叫人按呼叫鈴", "119" in last_text() and "呼叫鈴" not in last_text())
    check("通知預覽只顯示中性文字（不露症狀）", msg["type"] == "flex" and "胸痛" not in msg["altText"])
    with db.get_conn() as conn:
        alert = conn.execute("SELECT trigger, level FROM alerts WHERE patient_code='P002'").fetchone()
    check("紅旗記在 P002 名下", alert and alert["level"] == "high")
    stored = rows("SELECT content FROM messages WHERE patient_code='P002' AND role='bot' ORDER BY id DESC LIMIT 1")[0]["content"]
    check("存檔文字與病患讀到的相同，分段、字放大", last_text() == "\n".join(p for p in stored.split("\n") if p.strip())
          and all(t["size"] == "lg" and t["scaling"] for t in msg["contents"]["body"]["contents"]))

    print("\n=== 緊急回覆的撥打按鈕 ===")
    def buttons(contact):
        settings.EMERGENCY_CONTACT, keep = contact, settings.EMERGENCY_CONTACT
        try:
            m = line_bot.build_message(line_bot._emergency_reply("line", "chest_breath", None), private=True, urgent=True)
        finally:
            settings.EMERGENCY_CONTACT = keep
        return [(b["action"]["label"], b["action"]["uri"]) for b in m["contents"]["footer"]["contents"]]
    check("科室電話讀得到 → 兩個按鈕", buttons("請立即撥打 119，或聯絡血液腫瘤科 (02) 8792-7056")
          == [("撥打 119", "tel:119"), ("撥打血液腫瘤科", "tel:0287927056")])
    check("沒有寫科室電話 → 只有 119", buttons("若情況緊急請直接撥打 119") == [("撥打 119", "tel:119")])
    check("分機寫在按鈕上", buttons("請撥打 119 或腫瘤科 02-2345-6789 轉 123")[1] == ("撥打腫瘤科（轉 123）", "tel:0223456789"))
    m = line_bot.build_message("想找人談談請撥打安心專線 1925，或撥打 119。", private=True, urgent=True)
    check("自傷訊息另有 1925 按鈕", m["contents"]["footer"]["contents"][0]["action"]["uri"] == "tel:1925")
    check("一般回覆沒有撥打按鈕", "footer" not in line_bot.build_message("多喝水", private=True)["contents"])

    print("\n=== Webhook：重送去重、群組忽略 ===")
    n_before = len(SENT)
    hook([text_event("U_new", "我突然胸痛喘不過氣", "e4")])        # 同一個 webhookEventId
    check("LINE 重送同一事件 → 不重複處理", len(SENT) == n_before)
    hook([{"type": "message", "webhookEventId": "g1", "replyToken": "rtg",
           "source": {"type": "group", "groupId": "G1", "userId": "U_new"},
           "message": {"type": "text", "id": "g1", "text": "胸痛"}}])
    check("群組訊息不處理", len(SENT) == n_before)

    print("\n=== Reply token 失效時改用 Push ===")
    REPLY_OK[0] = False
    SENT.clear()
    hook([text_event("U_new", "我胸痛", "e5")])
    err = lambda: rows("SELECT delivery_error FROM messages WHERE patient_code='P002' AND role='bot' ORDER BY id DESC LIMIT 1")[0]["delivery_error"]
    check("先試 reply，失敗後 push", [p for p, _ in SENT] == ["/reply", "/push"] and err() is None)

    print("\n=== 沒有送到病患 ===")
    R_get = lambda path: client.get(path, headers=R).json()
    PUSH_ERROR[0] = ("LINE 沒有回應", True)
    SENT.clear()
    hook([text_event("U_new", "我胸痛", "f1")])
    check("推播失敗會重試，共 3 次", [p for p, _ in SENT] == ["/reply"] + ["/push"] * 3)
    check("記下原因", err() == "LINE 沒有回應")
    top = next(i for i in R_get("/replies")["items"] if i["delivery_error"])
    check("病患沒收到就醫指引 → 警示直接請研究人員打電話", top["kind"] == "high" and top["alerts"][0]["contact"]["state"] == "call")
    with db.get_conn() as conn:
        conn.execute("UPDATE alerts SET ack_at='2020-01-01', ack_by='R001'")
    it = [i for i in R_get("/replies?view=check")["items"] if i["delivery_error"]]
    check("警示結案了，仍要有人看過一次", len(it) == 1 and it[0]["kind"] == "undelivered")
    client.post(f"/replies/{it[0]['id']}/review", json={"verdict": "ok"}, headers=R)
    check("看過就不再列出", not [i for i in R_get("/replies")["items"] if i["delivery_error"]])
    PUSH_ERROR[0], REPLY_OK[0] = None, True

    print("\n=== 照片、語音、貼圖 ===")
    def media(kind, eid):
        hook([{"type": "message", "webhookEventId": eid, "replyToken": "rt", "source": {"type": "user", "userId": "U_new"},
               "message": {"type": kind, "id": "9", "fileName": "王小明.pdf"}}])
        return last_text()
    n_msg = len(rows("SELECT 1 FROM messages"))
    check("照片 → 看不到、研究人員也收不到、請打字、緊急找 119", all(w in media("image", "m1") for w in ("看不到照片", "研究人員也不會收到", "文字", "119")))
    check("語音 → 教他用鍵盤麥克風", "麥克風" in media("audio", "m2"))
    check("貼圖、檔案、沒看過的類型都有回覆", "貼圖" in media("sticker", "m3") and "看不到檔案" in media("file", "m4") and "看不到" in media("xyz", "m5"))
    ev = rows("SELECT payload FROM events WHERE event_type='line_unreadable' ORDER BY id")
    check("只記類型，不存內容與檔名", [json.loads(e["payload"])["type"] for e in ev] == ["image", "audio", "sticker", "file", "other"]
          and "王小明" not in json.dumps(ev, ensure_ascii=False) and len(rows("SELECT 1 FROM messages")) == n_msg)

    print("\n=== 封鎖與解除封鎖 ===")
    other = lambda kind, eid: hook([{"type": kind, "webhookEventId": eid, "replyToken": "rt", "source": {"type": "user", "userId": "U_new"}}])
    listed = lambda: next(p for p in client.get("/admin/patients", headers=A).json() if p["pseudonym"] == "P002")
    other("unfollow", "b1")
    check("封鎖 → 綁定保留，清單標示", binding.is_blocked("U_new") and listed()["blocked_at"] and listed()["bound_at"])
    other("follow", "b2")
    check("解除封鎖 → 歡迎回來，不用再輸入通行碼", "歡迎回來" in last_text() and not listed()["blocked_at"])
    _orig_pm = line_bot.process_message
    async def _blocks_midway(*a, **k):
        out = await _orig_pm(*a, **k); binding.set_blocked("U_new", True); return out
    line_bot.process_message = _blocks_midway
    hook([text_event("U_new", "你好", "b3")]); line_bot.process_message = _orig_pm
    check("回答還沒送出就封鎖 → 算沒送到（LINE 仍會回成功）", err() == binding.BLOCKED)
    hook([text_event("U_new", "謝謝", "b4")])
    check("又傳訊息來 → 視為已解除封鎖", not binding.is_blocked("U_new") and "不客氣" in last_text())

    print("\n=== 等待 AI 時顯示「輸入中」===")
    WAITING.clear()
    hook([text_event("U_new", "謝謝", "w1")])
    check("固定回覆很快，不顯示", not WAITING)
    import chat_service
    rag.retriever.query, rq = (lambda *a, **k: [{"text": "x", "code": "ONC-25", "source": "ONC-25 白血球低下", "section": "s", "version": "1", "score": .9}]), rag.retriever.query
    settings.LLM_PROVIDER, prov = "mock", settings.LLM_PROVIDER
    hook([text_event("U_new", "白血球低可以運動嗎", "w2")])
    check("要問 AI 時顯示，對象是這位病患", WAITING == [{"chatId": "U_new", "loadingSeconds": 60}])
    rag.retriever.query, settings.LLM_PROVIDER = rq, prov

    print("\n=== 症狀評估附 Quick Reply 按鈕 ===")
    SENT.clear()
    hook([text_event("U_new", "我一直拉肚子", "q1")])
    m = SENT[-1][1]["messages"][0]
    items = m.get("quickReply", {}).get("items", [])
    check("問 0–10 分時附 12 個按鈕（0–10＋先不用了）", len(items) == 12
          and items[0]["action"] == {"type": "message", "label": "0", "text": "0"}
          and items[-1]["action"]["text"] == "先不用了")
    check("按鈕數不超過 LINE 上限 13", len(items) <= 13)
    hook([text_event("U_new", "先不用了", "q2")])
    check("點「先不用了」→ 中止、不再附按鈕", "quickReply" not in SENT[-1][1]["messages"][0])

    print("\n=== 處理失敗時仍回覆病患（webhook 已回 200，LINE 不會重送）===")
    _orig_pm = line_bot.process_message
    async def _boom(*a, **k):
        raise RuntimeError("模擬下游故障（資料庫或 LLM）")
    line_bot.process_message = _boom
    SENT.clear()
    hook([text_event("U_new", "化療後可以吃什麼", "e6")])
    check("一般訊息失敗 → 回備援訊息＋緊急電話", "暫時無法處理" in last_text() and "119" in last_text())
    SENT.clear()
    hook([text_event("U_new", "我發燒38.5度", "e7")])
    check("急症訊息失敗 → 仍給確定性的緊急指引（發燒）", "退燒藥" in last_text() and "119" in last_text())
    line_bot.process_message = _orig_pm
    with db.get_conn() as conn:
        n_fail = conn.execute("SELECT COUNT(*) c FROM events WHERE event_type='line_event_failed'").fetchone()["c"]
    check("失敗留有紀錄可稽核", n_fail == 2)

    print("\n=== 病人管理：測試帳號、更正資料 ===")
    import study
    from datetime import date, timedelta
    patient = lambda c: next(p for p in client.get("/admin/patients", headers=A).json() if p["pseudonym"] == c)
    bind = lambda c, line: binding.redeem(line, client.post(f"/admin/patients/{c}/binding-code", headers=A).json()["code"])
    today = binding._today()
    client.post("/admin/patients", json={"pseudonym": "P010", "age": 60}, headers=A)
    client.post("/admin/patients", json={"pseudonym": "P011", "is_test": True}, headers=A)
    check("新病人：參加中、記下加入日期（台灣時間）", patient("P010")["status"] == "active" and patient("P010")["enrolled_on"] == today.isoformat())
    check("測試帳號標示出來", patient("P011")["is_test"] and not patient("P010")["is_test"])
    for m, path in [("PATCH", "/admin/patients/P010"), ("GET", "/admin/patients/P010/end"), ("POST", "/admin/patients/P010/end"), ("DELETE", "/admin/patients/P010/end")]:
        check(f"{m} {path} 研究人員 → 403", client.request(m, path, headers=R).status_code == 403)
    patch = lambda body, c="P010": client.patch(f"/admin/patients/{c}", json=body, headers=A).status_code
    check("更正年齡與說明方式", patch({"age": 72, "education_level": "simple"}) == 200 and patient("P010")["age"] == 72
          and patient("P010")["education_level"] == "simple" and patient("P010")["enrolled_on"] == today.isoformat())
    check("清空年齡", patch({"age": None}) == 200 and patient("P010")["age"] is None)
    check("年齡超過範圍、說明方式不在選項 → 422", [patch({"age": 300}), patch({"education_level": "x"}), patch({"education_level": None})] == [422] * 3)
    check("加入日期在未來 → 409", patch({"enrolled_on": (today + timedelta(days=2)).isoformat()}) == 409)
    check("不存在的病人 → 404", patch({"age": 1}, "P999") == 404)

    print("\n=== 換手機、綁錯人 ===")
    bind("P010", "U_phone1")
    client.post("/admin/patients/P010/binding-code", headers=A)
    old_code = client.post("/admin/patients/P010/binding-code", headers=A).json()["code"]
    check("原因不在選項內 → 422", client.delete("/admin/patients/P010/binding?reason=ended", headers=A).status_code == 422)
    check("換手機 → 解除", client.delete("/admin/patients/P010/binding?reason=new_phone", headers=A).status_code == 200)
    check("解除後，之前沒用過的通行碼不能再用", not binding.redeem("U_finder", old_code)["ok"])
    bind("P010", "U_wrong")
    hook([text_event("U_wrong", "綁錯的人說的話", "adm-w1")])
    client.delete("/admin/patients/P010/binding?reason=wrong_person", headers=A)
    check("重複解除 → 404", client.delete("/admin/patients/P010/binding?reason=wrong_person", headers=A).status_code == 404)
    bind("P010", "U_right")
    hook([text_event("U_right", "化療後可以吃什麼", "adm-w2")])
    hist = json.dumps(db.get_history("P010"), ensure_ascii=False)
    check("給 AI 看的對話從這次綁定開始，不含綁錯的人", "綁錯的人" not in hist and "可以吃什麼" in hist)
    check("研究人員仍看得到全部", any("綁錯的人" in m["content"] for m in db.get_patient_messages("P010")))
    with db.get_conn() as conn:
        reasons = [r["revoked_reason"] for r in conn.execute("SELECT revoked_reason FROM line_bindings WHERE patient_code='P010' ORDER BY id")]
    check("每次解除都記下原因", reasons == ["new_phone", "wrong_person", None])

    said = {m["content"]: study.filter_data()("P010", m["ts"]) for m in db.get_patient_messages("P010") if m["role"] == "patient"}
    check("綁錯人期間的訊息不納入分析，之後的照常納入", said == {"綁錯的人說的話": False, "化療後可以吃什麼": True})

    print("\n=== 結束參加 ===")
    end = lambda c="P010", **k: client.post(f"/admin/patients/{c}/end", headers=A,
                                            json={"status": "completed", "ended_on": today.isoformat(), "exclude_data": False} | k)
    hook([text_event("U_right", "我突然胸痛喘不過氣", "adm-x1")])
    left = client.get("/admin/patients/P010/end", headers=A).json()["alerts"]
    check("先列出沒處理的警示，緊急的在前", left and left[0]["level"] == "high")
    r = end()
    check("還有緊急警示 → 409，狀態不變", r.status_code == 409 and "緊急" in r.json()["detail"] and patient("P010")["status"] == "active")
    check("沒選是否納入分析 → 422", client.post("/admin/patients/P010/end", headers=A,
          json={"status": "completed", "ended_on": today.isoformat(), "confirm_urgent": True}).status_code == 422)
    check("日期在未來、早於加入 → 409", [end(confirm_urgent=True, ended_on=(today + timedelta(days=d)).isoformat()).status_code for d in (2, -2)] == [409, 409])
    check("狀態不在選項內 → 422", end(status="active").status_code == 422)
    unused = client.post("/admin/patients/P010/binding-code", headers=A).json()["code"]
    SENT.clear()
    r = end(confirm_urgent=True, exclude_data=True)
    check("確認後可以結束，並傳感謝訊息到 LINE", r.json() == {"ended": "P010", "goodbye": "sent"}
          and SENT[-1][1]["to"] == "U_right" and "119" in last_text())
    p = patient("P010")
    check("狀態、日期、不納入分析、解除綁定", (p["status"], p["ended_on"], bool(p["exclude_data"]), p["bound_at"]) == ("completed", today.isoformat(), True, None))
    check("不納入分析的病人、測試帳號都被排除", [study.filter_data()(c, None) for c in ("P010", "P011", "P002")] == [False, False, True])
    check("沒處理的警示仍留著", len(binding.open_alerts("P010")) == len(left))
    check("結束後通行碼不能用，也不能再發", not binding.redeem("U_x", unused)["ok"]
          and client.post("/admin/patients/P010/binding-code", headers=A).status_code == 409)
    check("重複結束 → 409", end().status_code == 409)

    def n_rows():
        with db.get_conn() as conn:
            return [conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"] for t in ("messages", "alerts")]
    before = n_rows(); SENT.clear()
    _pm, line_bot.process_message = line_bot.process_message, None      # 若被呼叫就會出錯
    hook([text_event("U_right", "化療後可以吃什麼", "adm-z1")])
    check("結束後傳訊息 → 只回「您已結束參加」", "您已結束參加" in last_text())
    hook([text_event("U_right", "我突然胸痛喘不過氣", "adm-z2")])
    check("結束後說到急症 → 仍請他撥 119", "119" in last_text() and "已結束參加" in last_text())
    line_bot.process_message = _pm
    check("結束後的訊息不記錄、不建立警示", n_rows() == before)
    client.post("/admin/patients", json={"pseudonym": "P012"}, headers=A)
    check("同一支手機可以用新的通行碼綁定另一位", bind("P012", "U_right")["ok"] and not binding.ended_patient("U_right"))

    r = client.delete("/admin/patients/P010/end", headers=A)
    p = patient("P010")
    check("復原參加：狀態、日期、納入分析都恢復，LINE 要重新綁", r.status_code == 200
          and (p["status"], p["ended_on"], bool(p["exclude_data"]), p["bound_at"]) == ("active", None, False, None))
    check("參加中的病人沒有東西可復原 → 409", client.delete("/admin/patients/P010/end", headers=A).status_code == 409)
    check("復原後可以再發通行碼並綁定", bind("P010", "U_phone3")["ok"])

    PUSH_ERROR[0] = ("LINE 停機", False)
    r = end("P012", status="withdrawn")
    PUSH_ERROR[0] = None
    check("感謝訊息傳不出去：照樣結束，並說沒送到", r.json()["goodbye"] == "failed" and patient("P012")["status"] == "withdrawn")
    client.post("/admin/patients", json={"pseudonym": "P014"}, headers=A); bind("P014", "U_block"); binding.set_blocked("U_block", True)
    SENT.clear(); r = end("P014")
    check("病人已封鎖官方帳號：不當成有送到", r.json()["goodbye"] == "failed" and not SENT)
    check("沒有綁定 LINE 的病人：不傳訊息", end("P011").json()["goodbye"] == "none")

    PW = testutil.login_headers(client, "P001", "patient123")
    end("P001", status="withdrawn", confirm_urgent=True)
    before = n_rows()
    check("網頁登入的病人結束後：固定文字、不記錄", "您已結束參加" in client.post("/chat", json={"message": "可以吃什麼"}, headers=PW).json()["response"]
          and n_rows() == before)
    check("結束後不能再交測驗 → 403", client.post("/quiz/ONC-17", json={"answers": {}, "phase": "pre"}, headers=PW).status_code == 403)
    log = [i["summary"] for i in client.get("/logs/patient/P010", headers=A).json()["items"]]
    check("病人紀錄有結束與復原", "結束參加" in log and "復原參加" in log)

    print("\n=== LOG 有記到綁定 ===")
    log = client.get("/logs/patient/P002", headers=A).json()["items"]
    check("病患 LOG：發出通行碼", any(it["summary"] == "發出 LINE 通行碼" for it in log))
    check("病患 LOG：完成綁定（來源 LINE）",
          any(it["summary"] == "完成 LINE 綁定" and it["who"] == "LINE" for it in log))
    staff = client.get("/logs/staff?account=A001", headers=A).json()["items"]
    check("人員稽核：A001 發碼", any(it["event_type"] == "binding_code_issued" for it in staff))

print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
db.DB_PATH.unlink(missing_ok=True)
sys.exit(0 if _fail == 0 else 1)
