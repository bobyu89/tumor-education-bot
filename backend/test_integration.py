"""
整合測試（不需 API key）：app 啟動、/health、/login、紅旗 /chat 短路。
驗證 rag.py 用 ONNX 嵌入層載入成功、main.py 全鏈路可跑。

執行：cd backend && python -X utf8 test_integration.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import sys
import tempfile
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_integ.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

from fastapi.testclient import TestClient
import main

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")

with TestClient(main.app) as client:   # with 觸發 startup（init_db + seed）
    print("=== /health ===")
    r = client.get("/health")
    check("/health 200", r.status_code == 200)
    check("回報 rag_chunks", "rag_chunks" in r.json())
    print(f"    rag_chunks = {r.json().get('rag_chunks')}, provider = {r.json().get('llm_provider')}")

    print("\n=== /login（seed 帳號）===")
    r = client.post("/login", json={"account": "R001", "password": "research123"})
    check("研究者登入 200", r.status_code == 200 and r.json()["role"] == "researcher")
    r = client.post("/login", json={"account": "R001", "password": "wrong"})
    check("錯密碼 401", r.status_code == 401)
    r = client.post("/login", json={"account": "P001", "password": "patient123"})
    check("病患登入帶 patient_code", r.json().get("patient_code") == "P001")
    P = testutil.login_headers(client, "P001", "patient123")
    R = testutil.login_headers(client, "R001", "research123")

    print("\n=== 紅旗 /chat 短路（不呼叫 LLM）===")
    r = client.post("/chat", json={"message": "我突然胸痛喘不過氣"}, headers=P)
    body = r.json()
    check("回應 200", r.status_code == 200)
    check("標記為 emergency", body["is_emergency"] is True)
    check("回覆含呼叫鈴指示", "呼叫鈴" in body["response"])
    check("未走 RAG（sources 空）", body["sources"] == [])

    print("\n=== 紅旗事件已落庫 ===")
    sess = client.get("/sessions", headers=R).json()
    p001 = next((s for s in sess if s["patient_code"] == "P001"), None)
    check("P001 有 has_emergency", p001 and p001["has_emergency"] is True)

    print("\n=== 品質閘：無來源時 deflect（以空 RAG 模擬）===")
    # LLM 正常路徑需有效 API key，整合測試不涵蓋；此處直接驗證「無來源→轉介」邏輯，
    # 暫時讓 retriever 回傳空來源，確認不呼叫 LLM 也不編造。
    import rag
    _orig = rag.retriever.query
    rag.retriever.query = lambda *a, **k: []
    try:
        r = client.post("/chat", json={"message": "化療期間可以做什麼運動"}, headers=P)
        body = r.json()
        check("無來源被轉介（未呼叫 LLM、未編造）",
              "護理師" in body["response"] and body["sources"] == [])
    finally:
        rag.retriever.query = _orig

    print("\n=== 固定回覆（不經 AI）===")
    import fixed_reply
    from safety_text import SERVICE_HOURS
    import service_hours
    kinds = {"thanks": ["謝謝", "好的，謝謝您！", "謝謝護理師的說明"], "hello": ["你好", "早安☀️", "有人在嗎"],
             "ack": ["好", "知道了", "OK"], "emoji": ["👍", "(love)", "？"], "help": ["使用說明", "選單", "你是真人嗎"],
             "contact": ["找研究人員", "我要找護理師", "可以跟真人講話嗎", "真人"],
             "withdraw": ["退出研究", "我想退出", "我不想參加了", "可以退出研究嗎"]}
    bad = [(t, k, fixed_reply.match(t)) for k, ts in kinds.items() for t in ts if fixed_reply.match(t) != k]
    check(f"整則就是這些話 → 固定回覆 {bad or ''}", not bad)
    keep = ["很痛", "好痛", "好累", "想吐", "沒力氣", "頭暈", "謝謝，可是我還是很痛", "你好，我拉肚子", "我不好", "救命", "help", "🤮", "🆘",
            "我要找護理師因為我肚子痛", "不做化療可以嗎", "早上吐了", "3", "是", "不是", "可以吃木瓜嗎", "護理師"]
    check(f"有症狀、求救或其他內容 → 不攔 {[t for t in keep if fixed_reply.match(t)] or ''}", not any(map(fixed_reply.match, keep)))
    q = {"content": "要我再說明一次嗎？", "model_id": "x"}
    check("上一則是問句時，「好」是在回答", fixed_reply.match("好", q) is None and fixed_reply.match("👍", q) is None)
    check("「怎麼用」：剛開始是問系統，AI 回答之後是問剛才那件事", fixed_reply.match("怎麼用") == "help" and fixed_reply.match("怎麼用", q) is None)

    def rows(sql, *a):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, a)]
    say = lambda t: client.post("/chat", json={"message": t}, headers=P).json()
    r = say("使用說明")
    check("使用說明：是 AI、可能出錯、不是 24 小時，附範例問題", all(w in r["response"] for w in ("AI", "出錯", "不是 24 小時", "119"))
          and len(r["quick_replies"]) == 3)
    last = rows("SELECT answer_quality, model_id FROM messages WHERE role='bot' ORDER BY id DESC LIMIT 1")[0]
    check("標為 fixed_reply、沒有用到 AI", last == {"answer_quality": "fixed_reply", "model_id": None})
    r = say("找研究人員"); say("找研究人員")
    a = rows("SELECT * FROM alerts WHERE trigger='想聯絡研究人員'")
    check("進待處理一筆；24 小時內重複說不再多開", len(a) == 1 and a[0]["level"] == "info")
    check("說明服務時段、不會馬上回覆，緊急找 119", SERVICE_HOURS in r["response"] and "不會馬上" in r["response"] and "119" in r["response"])
    check("服務時段文字與程式設定一致", f"{service_hours.START:%H:%M}–{service_hours.END:%H:%M}" in SERVICE_HOURS)
    with db.get_conn() as conn:
        conn.execute("UPDATE alerts SET ts='2020-01-01T00:00:00+00:00' WHERE id=?", (a[0]["id"],))
    say("找研究人員")
    check("超過 24 小時還沒處理 → 再開一筆", len(rows("SELECT 1 FROM alerts WHERE trigger='想聯絡研究人員'")) == 2)
    r = say("我要退出研究")
    check("退出研究 → 開一筆，說明不影響醫療照護", len(rows("SELECT 1 FROM alerts WHERE trigger='想退出研究'")) == 1 and "不會影響" in r["response"])
    o = client.get("/home", headers=R).json()["outcome"]
    check("首頁統計：固定回覆自成一類，不算沒答到或要檢查", o["fixed"] == 5 and o["check"] == 0)

print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
db.DB_PATH.unlink(missing_ok=True)
sys.exit(0 if _fail == 0 else 1)
