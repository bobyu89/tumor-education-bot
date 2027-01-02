"""
收案前檢查（preflight.py）與版本紀錄（config_version.py）。AI、LINE 都是假的，不需 API key。

執行：cd backend && python -X utf8 test_preflight.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import db
TMP = Path(tempfile.mkdtemp(prefix="tumor_bot_preflight_"))      # 備份紀錄檔放在資料庫旁邊，所以用獨立資料夾
db.DB_PATH = TMP / "t.sqlite3"

from fastapi.testclient import TestClient

import auth
import config_version
import leaflets
import main
import preflight
import staff_notify
from config import settings

settings.LLM_PROVIDER, settings.PRIMARY_MODEL, settings.ANTHROPIC_API_KEY = "mock", "gemini-x", ""
settings.LINE_CHANNEL_SECRET = settings.LINE_CHANNEL_ACCESS_TOKEN = settings.SMTP_HOST = settings.SMTP_FROM = ""
settings.ALERT_SLA_HIGH_MIN = settings.STAFF_REPLY_WAIT_MIN = 60

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")

def versions():
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT id, digest, summary FROM config_versions ORDER BY id")]


with TestClient(main.app) as client:
    A = testutil.login_headers(client, "A001", "admin123")
    R = testutil.login_headers(client, "R001", "research123")
    P = testutil.login_headers(client, "P001", "patient123")
    data = lambda: client.get("/admin/preflight", headers=A).json()
    item = lambda key: next(i for i in data()["items"] if i["key"] == key)
    state = lambda key: item(key)["state"]

    print("=== 權限 ===")
    for m, path, body in [("GET", "/admin/preflight", None), ("POST", "/admin/preflight/live-test", None),
                          ("POST", "/admin/preflight/tick", {"key": "clinical_review", "done": True}), ("POST", "/admin/preflight/baseline", None)]:
        check(f"{m} {path}：研究人員與病人 → 403", all(client.request(m, path, json=body, headers=h).status_code == 403 for h in (R, P)))

    print("\n=== 版本紀錄 ===")
    v = versions()
    s = json.loads(v[0]["summary"])
    check("啟動時記下一筆", len(v) == 1 and db.CONFIG_ID == v[0]["id"])
    check("內容含模型、提示詞、規則、固定文字、單張版本", s["provider"] == "mock" and all(s[k] for k in ("prompt", "redflag", "assessment", "safety_text", "program"))
          and len(s["leaflets"][settings.DEFAULT_DEPARTMENT]) == preflight.LEAFLET_COUNT)
    config_version.record()
    check("沒有變動 → 不重複新增", len(versions()) == 1)
    db.add_message("P001", "patient", "問題")
    db.add_message("P001", "bot", "回答")
    with db.get_conn() as conn:
        ids = {r["role"]: r["config_id"] for r in conn.execute("SELECT role, config_id FROM messages")}
    check("機器人回覆記下版本，病人的訊息不記", ids == {"patient": None, "bot": v[0]["id"]})
    check("還沒記住收案版本 → 首頁不提醒", client.get("/home", headers=R).json()["config_changes"] == [] and data()["baseline"] is None)

    r = client.post("/admin/preflight/baseline", headers=A).json()
    check("記住目前版本：誰、哪一版", r["baseline"]["id"] == v[0]["id"] and r["baseline"]["by"] == "A001" and r["changes"] == [])
    settings.LLM_PROVIDER, settings.PRIMARY_MODEL = "anthropic", "claude-opus-5-5"
    config_version.record()
    ch = client.get("/home", headers=R).json()["config_changes"]
    check("換了模型 → 首頁說出哪裡不同", any(c == "AI 模型：演示（沒有使用 AI） → claude-opus-5-5" for c in ch))
    check("之後的回覆指到新的版本", db.CONFIG_ID == versions()[-1]["id"] != v[0]["id"])
    client.post("/admin/preflight/baseline", headers=A)
    check("改記成現在的版本 → 提醒消失", client.get("/home", headers=R).json()["config_changes"] == [])

    _full = config_version.kb.full_docs
    config_version.kb.full_docs = lambda d: [x | ({"content": x["content"] + "改"} if x["code"] == "ONC-17" else {"doc_version": "9.9"} if x["code"] == "NSG-13" else {})
                                             for x in _full(d) if x["code"] != "ONC-21"]
    n = len(versions())
    config_version.record()
    ch = config_version.status()["changes"]
    check("單張停用、改版、只改內容都看得出來", "單張 ONC-21：停用" in ch and "單張 ONC-17：內容有更動" in ch
          and any(c.startswith("單張 NSG-13：") and c.endswith("→ 9.9") for c in ch) and len(ch) == 3 and len(versions()) == n + 1)
    config_version.kb.full_docs = _full
    calls, _record = [], config_version.record
    config_version.record = lambda: calls.append(1)
    main._leaflet_change(lambda: {"ok": 1})
    config_version.record = _record
    check("單張上架、停用、退回後會重算版本", calls == [1])
    _summary, config_version.summary = config_version.summary, lambda: 1 / 0
    check("算不出版本 → 不影響系統，只是不記", config_version.record() is None and db.add_message("P001", "bot", "x") is not None)
    check("算不出版本時不能記住收案版本 → 500", client.post("/admin/preflight/baseline", headers=A).status_code == 500)
    config_version.summary = _summary
    config_version.record()

    print("\n=== 檢查項目 ===")
    settings.LLM_PROVIDER, settings.PRIMARY_MODEL = "mock", "gemini-x"
    d = data()
    check("每一項都有狀態與說明，沒通過的都寫怎麼做", all(i["state"] in ("ok", "warn", "bad") and i["text"] and (i["state"] == "ok" or i["fix"]) for i in d["items"]))
    check("演示模式 → 還不行", state("provider") == "bad" and "演示" in item("provider")["text"] and state("model") == "bad" and state("api_key") == "bad")
    settings.LLM_PROVIDER, settings.PRIMARY_MODEL = "anthropic", "claude-opus-5-5"
    check("模型和說明書不同 → 還不行", state("provider") == "ok" and state("model") == "bad")
    settings.PRIMARY_MODEL = preflight.STUDY_MODEL
    check("模型相同 → 可以了", state("model") == "ok")
    settings.ANTHROPIC_REFUSAL_FALLBACK = True
    check("允許換成別的模型 → 還不行", state("llm_rules") == "bad")
    settings.ANTHROPIC_REFUSAL_FALLBACK = False
    check("沒有 LINE、沒有通知對象 → 還不行", state("line") == "bad" and state("contacts") == "bad")
    settings.LINE_CHANNEL_SECRET = settings.LINE_CHANNEL_ACCESS_TOKEN = "x"
    settings.SMTP_HOST, settings.SMTP_FROM = "smtp.test", "a@test.example"
    staff_notify.add_contact("研究護理師", "email", "n@test.example", "A001")
    staff_notify.add_contact("還沒輸入代碼的人", "line", None, "A001")
    check("只有 email → 請確認，並說缺 LINE", state("contacts") == "warn" and "LINE" in item("contacts")["text"])
    with db.get_conn() as conn:
        conn.execute("UPDATE staff_contacts SET address='U1' WHERE channel='line'")
    check("兩種都有 → 可以了", state("contacts") == "ok")
    check("示範帳號還在用公開密碼 → 還不行，列出帳號", state("demo") == "bad" and "P001" in item("demo")["text"])
    settings.DEMO_SEED = False
    auth.create_user("A777", "my-own-password", "admin")
    auth.set_disabled("R001", True, "A777")
    auth.change_password({"account": "A001", "role": "admin"}, "admin123", "another-long-pass")
    A = testutil.login_headers(client, "A777", "my-own-password")
    client.post("/admin/patients/P001/end", headers=A, json={"status": "completed", "ended_on": main.binding._today().isoformat(), "exclude_data": True})
    check("停用、換密碼、結束參加後 → 可以了", state("demo") == "ok")
    for secret, want in (("", "bad"), ("short", "warn"), ("x" * 64, "ok")):
        settings.AUTH_SECRET = secret
        check(f"AUTH_SECRET 長度 {len(secret)} → {want}", state("secret") == want)
    full = {x["code"]: 3 for x in leaflets.list_leaflets(settings.DEFAULT_DEPARTMENT) if x["active"]}
    check("15 份單張都在用 → 可以了", preflight._kb(full)["state"] == "ok")
    miss = preflight._kb({k: v for k, v in full.items() if k != "ONC-17"})
    check("有單張還沒進資料庫 → 還不行並說是哪一份", miss["state"] == "bad" and "ONC-17" in miss["text"])
    settings.STAFF_REPLY_WAIT_MIN = 30
    check("時限和同意書不同 → 還不行", state("limits") == "bad")
    settings.STAFF_REPLY_WAIT_MIN = 60
    check("60／60 → 可以了", state("limits") == "ok")

    f = TMP / "last_backup"
    check("沒有備份紀錄 → 請確認", state("backup") == "warn")
    now = datetime.now(timezone.utc)
    for text, want in ((now.isoformat(), "ok"), (str(int(now.timestamp())), "ok"), ((now - timedelta(days=3)).isoformat(), "warn"), ("看不懂的內容", "ok")):
        f.write_text(text + "\n", encoding="utf-8")
        check(f"備份紀錄「{text[:10]}」→ {want}", state("backup") == want)
    check("假日、自傷聯絡單位沒設定 → 請確認", state("holidays") == "warn" and state("self_harm") == "warn")
    db.set_setting("holidays", [f"{datetime.now(preflight.service_hours.TW).year}-01-01"], "A777")
    db.set_setting("self_harm_contact", "測試單位", "A777")
    check("設定後 → 可以了", state("holidays") == "ok" and state("self_harm") == "ok")

    print("\n=== 人工勾選 ===")
    tick = lambda key, done: client.post("/admin/preflight/tick", json={"key": key, "done": done}, headers=A).status_code
    ticked = lambda key: next(t for t in data()["ticks"] if t["key"] == key)["done"]
    check("勾選 → 記下是誰、什麼時候", tick("clinical_review", True) == 200 and ticked("clinical_review")["by"] == "A777" and ticked("clinical_review")["at"])
    check("取消勾選", tick("clinical_review", False) == 200 and ticked("clinical_review") is None)
    check("不存在的項目 → 404", tick("nope", True) == 404)

    print("\n=== 實際問 AI 一題 ===")
    asked = []
    def fake(reply):
        def generate(system, history, message, model, **k):
            asked.append((system, history, message, model))
            if isinstance(reply, Exception): raise reply
            return reply
        preflight.get_client = lambda: SimpleNamespace(generate=generate)
    live = lambda: client.post("/admin/preflight/live-test", headers=A)
    fake(SimpleNamespace(text="測試成功", refused=False))
    settings.ANTHROPIC_API_KEY = ""
    check("沒有金鑰 → 409，不呼叫", live().status_code == 409 and not asked and data()["can_test"] is False)
    settings.ANTHROPIC_API_KEY = "test"
    check("有金鑰但沒測過 → 請確認；看檢查頁不會自己呼叫", state("api_key") == "warn" and not asked)
    check("測試成功 → 可以了", live().json()["ok"] and state("api_key") == "ok" and len(asked) == 1)
    check("只送一句固定的話，沒有對話紀錄", asked[0][1] == [] and len(asked[0][0]) < 60 and asked[0][3] == preflight.STUDY_MODEL)
    settings.PRIMARY_MODEL = "claude-opus-5-5"
    check("換了模型 → 要重新測", state("api_key") == "warn")
    settings.PRIMARY_MODEL = preflight.STUDY_MODEL
    fake(RuntimeError("Error code: 401 - authentication_error sk-secret"))
    r = live().json()
    check("金鑰錯誤 → 說明原因，不顯示原始錯誤", not r["ok"] and r["error"] == "金鑰不正確" and state("api_key") == "bad")
    fake(SimpleNamespace(text="", refused=True))
    check("AI 沒回答 → 失敗", not live().json()["ok"])
    log = {i["event_type"]: i for i in client.get("/logs/staff", headers=A).json()["items"]}
    check("操作紀錄有勾選、測試、記住版本", all(log[k]["action"] != k for k in ("preflight_tick", "preflight_live_test", "baseline_set")))

for x in TMP.glob("*"): x.unlink()
TMP.rmdir()
print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
sys.exit(0 if _fail == 0 else 1)
