"""
資安修正回歸測試（對應 Obsidian_Vault/專案管理/資安審查.md 的編號）。不需 API key。

執行：cd backend && python -X utf8 test_security.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_sec.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
import rag
import stats
from chat_service import load_profile

# 本檔不測 LLM：檢索一律回空 → 走「無來源轉介」，確保測試不會真的呼叫外部 API
rag.retriever.query = lambda *a, **k: []
from config import settings
from prompt import build_prompt

FRONTEND = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")


def _raises(fn, error=LookupError) -> bool:
    try: fn()
    except error: return True
    return False


with TestClient(main.app) as client:
    P = testutil.login_headers(client, "P001", "patient123")
    R = testutil.login_headers(client, "R001", "research123")

    print("=== S1 病患對話需研究者權限 ===")
    check("/history 無 token → 401", client.get("/history/P001").status_code == 401)
    check("/history 病患 token → 403", client.get("/history/P001", headers=P).status_code == 403)
    check("/history 研究者 → 200", client.get("/history/P001", headers=R).status_code == 200)
    check("/sessions 無 token → 401", client.get("/sessions").status_code == 401)
    check("/sessions 病患 token → 403", client.get("/sessions", headers=P).status_code == 403)

    print("\n=== S2 WebSocket 需研究者短效票券，且推播不含真名 ===")
    check("病患不能取得 WS 票券", client.post("/ws/ticket", headers=P).status_code == 403)
    ticket = client.post("/ws/ticket", headers=R).json()["ticket"]
    import auth as _auth
    check("票券不能拿來呼叫 API", client.get("/sessions", headers={"X-Auth-Token": ticket}).status_code == 401)
    import time as _time, base64 as _b64, hmac as _hmac, hashlib as _hl
    _exp = _b64.urlsafe_b64encode(json.dumps({"account": "R001", "role": "researcher", "typ": "ws_ticket",
                                              "exp": int(_time.time()) - 1}).encode()).decode()
    expired = f"{_exp}.{_hmac.new(_auth._SECRET, _exp.encode(), _hl.sha256).hexdigest()}"
    for label, url in [("無票券", "/ws/nurse"),
                       ("登入 token 放網址（舊做法）", f"/ws/nurse?ticket={R['X-Auth-Token']}"),
                       ("舊參數 ?token=", f"/ws/nurse?token={R['X-Auth-Token']}"),
                       ("過期票券", f"/ws/nurse?ticket={expired}")]:
        try:
            with client.websocket_connect(url) as ws:
                ws.receive_text()
            check(f"WS {label} → 應被拒", False)
        except WebSocketDisconnect:
            check(f"WS {label} → 被拒", True)
    with client.websocket_connect(f"/ws/nurse?ticket={ticket}") as ws:
        client.post("/chat", json={"message": "我突然胸痛"}, headers=P)
        alert = ws.receive_json()
    check("研究者 WS 收到警示", alert.get("type") == "EMERGENCY_ALERT")
    check("警示不含 patient_name 欄位", "patient_name" not in alert)
    check("警示不含真名", "測試病患" not in json.dumps(alert, ensure_ascii=False))

    print("\n=== S3 身分只來自 token，body 自報的 patient_id 無效 ===")
    check("/chat 無 token → 401", client.post("/chat", json={"message": "hi"}).status_code == 401)
    check("研究者不能以病患身分發話 → 403",
          client.post("/chat", json={"message": "hi"}, headers=R).status_code == 403)
    client.post("/chat", json={"patient_id": "P999", "message": "冒名測試訊息"}, headers=P)
    check("body 填 P999 → 未寫入 P999", db.get_patient_messages("P999") == [])
    check("訊息記在 token 的 P001 名下",
          any(m["content"] == "冒名測試訊息" for m in db.get_patient_messages("P001")))
    r = client.post("/quiz/ONC-17", headers=P,
                    json={"patient_id": "P999", "answers": {"1": "O"}, "phase": "pre"})
    with db.get_conn() as conn:
        n999 = conn.execute("SELECT COUNT(*) c FROM quiz_results WHERE patient_code='P999'").fetchone()["c"]
    check("測驗 body 填 P999 → 未寫入 P999", r.status_code == 200 and n999 == 0)
    check("/quiz 提交無 token → 401",
          client.post("/quiz/ONC-17", json={"answers": {}, "phase": "pre"}).status_code == 401)

    print("\n=== S4 病患代號格式驗證 ===")
    check("非法代號 → 400", client.get("/history/P001x", headers=R).status_code == 400)
    check("注入字串 → 400",
          client.get("/history/x%27%29%3Balert%281%29", headers=R).status_code == 400)
    check("前端代號改放 data-code，不拼進 onclick",
          "onclick=\"selectPatient(this.dataset.code)\"" in FRONTEND
          and "selectPatient('${s.patient_id}')" not in FRONTEND)
    check("escHtml 跳脫單引號", "replace(/'/g,'&#39;')" in FRONTEND)

    print("\n=== S5 真名不進 LLM prompt ===")
    prompt_text = build_prompt(load_profile("P001"), [])
    check("prompt 不含真名『測試病患』", "測試病患" not in prompt_text)
    check("prompt 不含『姓名』欄位", "姓名" not in prompt_text)

    print("\n=== 前後端契約（儀表板欄位必須對得上）===")
    sess = client.get("/sessions", headers=R).json()
    s0 = next(s for s in sess if s["patient_code"] == "P001")
    check("sessions 欄位", {"patient_code", "red_flags", "has_emergency", "last_message",
                            "message_count"} <= set(s0))
    check("red_flags 欄位", s0["red_flags"] and {"trigger", "level", "ts"} <= set(s0["red_flags"][0]))
    msgs = client.get("/history/P001", headers=R).json()["messages"]
    check("history 角色只有 patient/bot", {m["role"] for m in msgs} <= {"patient", "bot"})
    check("history 帶 redflag_level", all("redflag_level" in m for m in msgs))
    for needle in ["s.patient_code", "f.trigger", "f.level", "msg.role === 'patient'", "msg.redflag_level"]:
        check(f"前端讀取 {needle}", needle in FRONTEND)
    for stale in ["s.patient_id", "f.keywords", "msg.role === 'user'", "getElementById('code-input')"]:
        check(f"前端不再使用舊欄位 {stale}", stale not in FRONTEND)

print("\n=== S6 正式環境不植入預設帳密 ===")
check("登入頁不再顯示示範密碼", "patient123" not in FRONTEND and "research123" not in FRONTEND)
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_sec_boot.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
db.init_db()
settings.DEMO_SEED, settings.ADMIN_PASSWORD = False, ""
main._bootstrap_accounts()
with db.get_conn() as conn:
    n = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
check("DEMO_SEED=false 且無 ADMIN_PASSWORD → 不建任何帳號", n == 0)
settings.ADMIN_ACCOUNT, settings.ADMIN_PASSWORD = "chief", "S3cure-Long-Passphrase!"
main._bootstrap_accounts()
import auth
check("ADMIN_PASSWORD → 建立管理者", (auth.authenticate("chief", "S3cure-Long-Passphrase!") or {}).get("role") == "admin")
check("示範帳號 A001/admin123 不存在", auth.authenticate("A001", "admin123") is None)
db.DB_PATH.unlink(missing_ok=True)

print("\n=== M1 AUTH_SECRET 固定時，重啟後 token 仍有效 ===")
env = {**os.environ, "AUTH_SECRET": "test-fixed-secret-123", "PYTHONUTF8": "1"}
backend = str(Path(__file__).resolve().parent)
mk = subprocess.run([sys.executable, "-c",
                     "import auth;print(auth._make_token('R001','researcher',None))"],
                    cwd=backend, env=env, capture_output=True, text=True)
token = mk.stdout.strip().splitlines()[-1]
vf = subprocess.run([sys.executable, "-c",
                     f"import auth;print(bool(auth.verify_token({token!r})))"],
                    cwd=backend, env=env, capture_output=True, text=True)
check("另一個行程（模擬重啟）驗證得過", vf.stdout.strip().endswith("True"))
import inspect
check("auth 從 settings 讀密鑰（.env 才會生效）", "settings.AUTH_SECRET" in inspect.getsource(auth))

print("\n=== M4 CSV 公式注入 ===")
check("= 開頭加單引號", stats._csv_safe("=HYPERLINK(\"http://x\")").startswith("'="))
check("@ 開頭加單引號", stats._csv_safe("@SUM(A1)") == "'@SUM(A1)")
check("一般文字不變", stats._csv_safe("我嘴巴破了") == "我嘴巴破了")
check("數字不變", stats._csv_safe(7) == 7)

print("\n=== 登入失敗鎖定（2026-11 同儕審查）===")
from config import settings as _st
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_sec_lock.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
_st.DEMO_SEED = True
with TestClient(main.app) as client:       # startup：init_db + 植入 R001 等示範帳號
    auth.create_user("LOCKME", "right-password-123", "researcher")
    bad = [client.post("/login", json={"account": "LOCKME", "password": "wrong"}).status_code
           for _ in range(_st.LOGIN_MAX_FAILURES)]
    check(f"前 {_st.LOGIN_MAX_FAILURES} 次錯誤 → 401", bad == [401] * _st.LOGIN_MAX_FAILURES)
    r = client.post("/login", json={"account": "LOCKME", "password": "right-password-123"})
    check("達上限後連正確密碼也暫時拒絕 → 429", r.status_code == 429 and "分鐘後再試" in r.json()["detail"])
    check("其他帳號不受影響", client.post("/login", json={"account": "R001", "password": "research123"}).status_code == 200)
    nobody = [client.post("/login", json={"account": "NO_SUCH", "password": "x"}).status_code
              for _ in range(_st.LOGIN_MAX_FAILURES + 1)]
    check("不存在的帳號也同樣鎖定（不洩漏帳號是否存在）", nobody[-1] == 429)
    with db.get_conn() as conn:
        conn.execute("UPDATE events SET ts='2020-01-01T00:00:00+00:00' WHERE actor='LOCKME' AND event_type='login_failed'")
    check("鎖定時間過後可再登入", client.post("/login", json={"account": "LOCKME", "password": "right-password-123"}).status_code == 200)
    for _ in range(_st.LOGIN_MAX_FAILURES - 1):
        client.post("/login", json={"account": "R001", "password": "wrong"})
    check("成功登入後失敗次數重新計算", client.post("/login", json={"account": "R001", "password": "research123"}).status_code == 200)
db.DB_PATH.unlink(missing_ok=True)

print("\n=== 研究人員帳號 ===")
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_sec_users.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
with TestClient(main.app) as client:
    A = testutil.login_headers(client, "A001", "admin123")
    R = testutil.login_headers(client, "R001", "research123")
    P = testutil.login_headers(client, "P001", "patient123")
    for method, path in [("GET", "/admin/users"), ("POST", "/admin/users"), ("POST", "/admin/users/A001/reset"),
                         ("POST", "/admin/users/A001/disable"), ("POST", "/admin/users/A001/enable"), ("POST", "/admin/users/A001/role")]:
        check(f"{method} {path}：研究人員與病人 → 403", all(client.request(method, path, headers=h).status_code == 403 for h in (R, P)))

    new = lambda account, role="researcher": client.post("/admin/users", json={"account": account, "role": role}, headers=A)
    r = new("R002")
    first = r.json()["password"]
    check("新增研究人員 → 一次性密碼", r.status_code == 201 and len(first) == 14)
    check("重複（不分大小寫）、病人代號、姓名 → 409", [new(a).status_code for a in ("r002", "P777", "王小明")] == [409] * 3)
    check("身分不能填 patient → 422", new("R003", "patient").status_code == 422)
    with db.get_conn() as conn:
        dump = "".join(str(tuple(x)) for t in ("users", "events") for x in conn.execute(f"SELECT * FROM {t}"))
    check("一次性密碼不留在資料庫與操作紀錄", first not in dump)

    d = client.post("/login", json={"account": "R002", "password": first}).json()
    T = {"X-Auth-Token": d["token"]}
    check("第一次登入要先換密碼", d["must_change"] is True and client.get("/home", headers=T).status_code == 403
          and "新密碼" in client.get("/home", headers=T).json()["detail"])
    check("換密碼前也拿不到即時連線票券", client.post("/ws/ticket", headers=T).status_code == 403)
    change = lambda old, new_, h: client.post("/password", json={"old_password": old, "new_password": new_}, headers=h)
    check("太短、和原本相同、包含帳號 → 400", [change(first, x, T).status_code for x in ("short", first, "my-r002-password")] == [400] * 3)
    check("目前的密碼錯誤 → 400，不是 401", change("wrong", "long-enough-pass", T).status_code == 400)
    r = change(first, "long-enough-pass", T)
    T2 = {"X-Auth-Token": r.json()["token"]}
    check("換好後可以使用，舊登入失效", client.get("/home", headers=T2).status_code == 200 and client.get("/home", headers=T).status_code == 401)
    check("一次性密碼不能再用", client.post("/login", json={"account": "R002", "password": first}).status_code == 401)
    check("沒登入不能換密碼", client.post("/password", json={"old_password": "a", "new_password": "b" * 12}).status_code == 401)

    # 停用：登入、開著的即時連線、票券同時失效
    ticket, unused = (client.post("/ws/ticket", headers=T2).json()["ticket"] for _ in range(2))
    with client.websocket_connect(f"/ws/nurse?ticket={ticket}") as ws:
        check("停用 → 200", client.post("/admin/users/R002/disable", headers=A).status_code == 200)
        try: ws.receive_text(); closed = False
        except WebSocketDisconnect: closed = True
    check("停用後開著的即時連線立刻關閉", closed)
    try:
        with client.websocket_connect(f"/ws/nurse?ticket={unused}") as ws: ws.receive_text()
        refused = False
    except WebSocketDisconnect: refused = True
    check("停用前拿到的票券也不能用", refused)
    check("停用後原本的登入 → 401", client.get("/home", headers=T2).status_code == 401)
    r = client.post("/login", json={"account": "R002", "password": "long-enough-pass"})
    check("停用後密碼正確 → 403 並說明", r.status_code == 403 and "停用" in r.json()["detail"])
    check("停用後密碼錯誤 → 401，不透露已停用", client.post("/login", json={"account": "R002", "password": "x"}).status_code == 401)
    client.post("/admin/users/R002/enable", headers=A)
    # 在主機上用指令重設密碼（scripts/reset_admin.py 是另一個程式，不會通知這裡關閉連線）
    from websocket_manager import manager
    h = {"X-Auth-Token": client.post("/login", json={"account": "R002", "password": "long-enough-pass"}).json()["token"]}
    with client.websocket_connect(f"/ws/nurse?ticket={client.post('/ws/ticket', headers=h).json()['ticket']}") as ws:
        send = lambda: client.portal.call(manager.broadcast_alert, {"type": "UPDATED"})
        before = send(); ws.receive_text()
        with db.get_conn() as conn: conn.execute("UPDATE users SET token_version = token_version + 1 WHERE account='R002'")
        after = send()
        try: ws.receive_text(); closed = False
        except WebSocketDisconnect: closed = True
    check("登入失效後，下一次推播就關閉連線，也不算送達", before - after == 1 and closed)
    check("恢復後可用原密碼登入", client.post("/login", json={"account": "R002", "password": "long-enough-pass"}).status_code == 200)

    # 重設密碼會解除鎖定
    for _ in range(_st.LOGIN_MAX_FAILURES):
        client.post("/login", json={"account": "R002", "password": "x"})
    check("清單看得到被鎖住的帳號", next(u for u in client.get("/admin/users", headers=A).json() if u["account"] == "R002")["locked"])
    again = client.post("/admin/users/R002/reset", headers=A).json()["password"]
    r = client.post("/login", json={"account": "R002", "password": again})
    check("重設後立刻可以登入，且要換密碼", r.status_code == 200 and r.json()["must_change"] is True)

    # 最後一位管理者
    r = client.post("/admin/users/A001/disable", headers=A)
    check("最後一位管理者不能停用", r.status_code == 409 and "最後一位管理者" in r.json()["detail"])
    check("最後一位管理者不能改成研究人員", client.post("/admin/users/A001/role", json={"role": "researcher"}, headers=A).status_code == 409)
    client.post("/admin/users/R002/role", json={"role": "admin"}, headers=A)
    check("已有兩位管理者 → 可以改身分，原登入失效", client.post("/admin/users/A001/role", json={"role": "researcher"}, headers=A).status_code == 200
          and client.get("/home", headers=A).status_code == 401)
    check("改身分後沒有管理者權限", client.get("/admin/users", headers=testutil.login_headers(client, "A001", "admin123")).status_code == 403)
    try: auth.set_disabled("R002", True, "test"); kept = False
    except auth.AccountError: kept = True
    check("換人後，新的最後一位管理者也受保護", kept)
    check("病人帳號不能從這裡操作 → LookupError", all(_raises(f) for f in (lambda: auth.reset_password("P001", "t"), lambda: auth.set_disabled("P001", True, "t"))))

    # 舊 token（沒有 ver 欄位）視為版本 0
    old = auth._sign({"account": "R001", "role": "researcher", "exp": int(_time.time()) + 60})
    check("改版前發出的登入仍可用", client.get("/home", headers={"X-Auth-Token": old}).status_code == 200)
    auth.change_password({"account": "R001", "role": "researcher"}, "research123", "another-long-pass")
    check("換過密碼後，改版前的登入失效", client.get("/home", headers={"X-Auth-Token": old}).status_code == 401)

    auth.create_user("A009", "admin-password-9", "admin")
    log = client.get("/logs/staff", headers=testutil.login_headers(client, "A009", "admin-password-9")).json()["items"]
    seen = {(i["event_type"], i["target"]) for i in log}
    check("操作紀錄看得出對哪個帳號做了什麼", {("password_reset", "R002"), ("user_disabled", "R002"), ("user_enabled", "R002")} <= seen
          and all(i["action"] != i["event_type"] for i in log))

print("\n=== 管理者忘記密碼：scripts/reset_admin.py ===")
ROOT = Path(__file__).resolve().parent.parent
def _reset(*args):
    code = ("import sys, runpy; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import db; db.DB_PATH = Path(sys.argv[2]); "
            "script = sys.argv[3]; sys.argv = [script, *sys.argv[4:]]; runpy.run_path(script, run_name='__main__')")
    return subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(ROOT / "backend"), str(db.DB_PATH), str(ROOT / "scripts" / "reset_admin.py"), *args],
                          capture_output=True, text=True, encoding="utf-8")
r = _reset()
check("有兩位管理者、沒指定 → 列出帳號，不動作", r.returncode == 1 and "A009" in r.stdout and "R002" in r.stdout)
check("不是管理者的帳號 → 拒絕", _reset("R001").returncode == 1)
auth.set_disabled("A009", True, "test")
r = _reset("A009")
with db.get_conn() as conn:
    row = conn.execute("SELECT * FROM users WHERE account='A009'").fetchone()
check("重設：給一次性密碼、恢復帳號、要求換密碼", r.returncode == 0 and row["disabled_at"] is None and row["must_change"] == 1
      and auth.verify_password(r.stdout.split("一次性密碼：")[1].split()[0], row["password_hash"]))

print("\n=== 首次啟動用 .env 建立的管理者 ===")
db.DB_PATH.unlink(missing_ok=True); db.init_db()
_st.DEMO_SEED, _st.ADMIN_ACCOUNT, _st.ADMIN_PASSWORD = False, "admin", "from-env-file-1"
main._bootstrap_accounts()
check("第一次登入要換掉 .env 裡的密碼", auth.authenticate("admin", "from-env-file-1")["must_change"] is True)
db.DB_PATH.unlink(missing_ok=True)

print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
sys.exit(0 if _fail == 0 else 1)
