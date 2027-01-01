"""
Phase 3a 測試（不需 API key）：統計聚合、CSV 去識別化、權限把關。

執行：cd backend && python -X utf8 test_phase3.py
"""
import sys
import tempfile
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_p3.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
db.init_db()

import auth
import stats

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")


# ── 塞入已知資料 ──
auth.create_user("P001", "patient123", "patient", pseudonym="P001",
                 real_name="王大明真名", age=58, cancer_type="口腔癌")
auth.create_user("R001", "research123", "researcher")
db.add_message("P001", "patient", "我一直拉肚子", redflag_level="medium")
db.add_message("P001", "bot", "建議…", rag_sources=["ONC-22 腹瀉"], answer_quality="grounded")
db.add_symptom_score("P001", "diarrhea", 8, {"count": 7}, "patient_initiated")
db.add_symptom_score("P001", "diarrhea", 3, {"count": 2}, "patient_initiated")
db.add_symptom_score("P001", "nausea", 5, {}, "patient_initiated")
db.add_alert("P001", "diarrhea:8", "medium", 1, ["websocket"])
db.add_alert("P001", "胸痛", "high", 1, ["websocket"])

print("=== 世代總覽 ===")
ov = stats.cohort_overview()
check("病患數 = 1", ov["patients"] == 1)
check("high alert = 1", ov["alerts"]["high"] == 1)
check("medium alert = 1", ov["alerts"]["medium"] == 1)
diarrhea = next(s for s in ov["symptoms"] if s["symptom"] == "diarrhea")
check("腹瀉樣本數 = 2", diarrhea["n"] == 2)
check("腹瀉平均 = 5.5", abs(diarrhea["avg_score"] - 5.5) < 0.01)
check("腹瀉嚴重數(≥7) = 1", diarrhea["severe_n"] == 1)
check("品質分布含 grounded", ov["answer_quality"].get("grounded") == 1)

print("\n=== 個別病患趨勢 ===")
tr = stats.patient_trends("P001")
check("腹瀉序列 2 點", len(tr["symptom_series"]["diarrhea"]) == 2)
check("噁心序列 1 點", len(tr["symptom_series"]["nausea"]) == 1)
check("alert 2 筆", len(tr["alerts"]) == 2)

print("\n=== CSV 去識別化（關鍵）===")
csv_scores = stats.export_csv("symptom_scores")
check("CSV 有表頭 patient_code", csv_scores.splitlines()[0].startswith("patient_code"))
check("CSV 含假名 P001", "P001" in csv_scores)
check("CSV 不含真名『王大明真名』", "王大明真名" not in csv_scores)
csv_msg = stats.export_csv("messages")
check("messages CSV 也不含真名", "王大明真名" not in csv_msg)
try:
    stats.export_csv("users")   # users 不在白名單（含密碼）
    check("不可匯出 users → 應擋下", False)
except ValueError:
    check("不可匯出 users（白名單擋下）", True)

print("\n=== 權限把關（TestClient）===")
from fastapi.testclient import TestClient
import main
with TestClient(main.app) as client:
    r = client.get("/stats/overview")
    check("無 token → 401", r.status_code == 401)
    pat = client.post("/login", json={"account": "P001", "password": "patient123"}).json()
    r = client.get("/stats/overview", headers={"X-Auth-Token": pat["token"]})
    check("病患 token → 403", r.status_code == 403)
    res = client.post("/login", json={"account": "R001", "password": "research123"}).json()
    r = client.get("/stats/overview", headers={"X-Auth-Token": res["token"]})
    check("研究者 token → 200", r.status_code == 200)
    r = client.get("/export/symptom_scores.csv", headers={"X-Auth-Token": res["token"]})
    check("匯出 CSV → 200 且 text/csv", r.status_code == 200 and "text/csv" in r.headers["content-type"])
    check("匯出內容不含真名", "王大明真名" not in r.text)

print("\n=== 匯出前遮蔽病患自行輸入的個資（2026-11 同儕審查）===")
mid = db.add_message("P001", "patient", "我的電話是0912-345-678，身分證A123456789，體溫38.5度")
db.add_message("P001", "bot", "請撥打科室電話 (02) 8792-7056")
db.add_alert("P001", "知識庫外提問：請打給我 0987654321", "info", mid)
csv_msg2 = stats.export_csv("messages")
check("病患訊息的手機被遮蔽", "0912-345-678" not in csv_msg2 and "[PHONE]" in csv_msg2)
check("身分證字號被遮蔽", "A123456789" not in csv_msg2 and "[ID_NO]" in csv_msg2)
check("臨床數值保留（體溫 38.5）", "38.5度" in csv_msg2)
check("機器人回覆不遮蔽（科室電話保留）", "8792-7056" in csv_msg2)
csv_alert = stats.export_csv("alerts")
check("alerts.trigger 也遮蔽", "0987654321" not in csv_alert and "[PHONE]" in csv_alert)

print("\n=== 匯出內容（2027-01 補齊）===")
import csv
import io
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from config import settings

table = lambda name: list(csv.DictReader(io.StringIO(stats.export_csv(name))))
def put(sql, *a):
    with db.get_conn() as conn:
        return conn.execute(sql, a).lastrowid
def alert(ts, **k):                      # 直接指定時間，不受執行測試當下是星期幾影響
    m = db.add_message("P002", "patient", "我發燒了", redflag_level="high", channel="line")
    i = db.add_alert("P002", "發燒", "high", m, k.pop("channels", ["line"]), category="fever")
    put("UPDATE messages SET ts=? WHERE id=?", ts, m)
    for col, v in {"ts": ts, **k}.items():
        put(f"UPDATE alerts SET {col}=? WHERE id=?", v, i)
    return i, m
msg = lambda a, ts, who="R001", via="line", err=None: put(
    "INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via,error) VALUES ('P002',?,?,'您好，電話0912345678',?,?,?)", a, who, ts, via, err)
call = lambda a, ts, result="reached": put("INSERT INTO contact_log(alert_id,patient_code,account,ts,result) VALUES (?,'P002','A001',?,?)", a, ts, result)

with db.get_conn() as conn:
    staff = [r["account"] for r in conn.execute("SELECT account FROM users WHERE role!='patient' ORDER BY id")]
code = {a: f"R-{n}" for n, a in enumerate(staff, 1)}
for p in ("P002", "P003", "P004"):
    auth.create_user(p, "patient123", "patient", pseudonym=p, age=60, gender="女") if p not in staff else None
if "A001" not in code:
    auth.create_user("A001", "admin123", "admin"); code["A001"] = f"R-{len(code) + 1}"

# 2027-01-04 是星期一；台灣 09:30＝UTC 01:30
a1, m1 = alert("2027-01-04T01:30:00+00:00", ack_at="2027-01-04T03:00:00+00:00", ack_by="A001", outcome="safe", second_notice_at="2027-01-04T02:00:00+00:00")
call(a1, "2027-01-04T02:10:00+00:00", "no_answer"); msg(a1, "2027-01-04T02:20:00+00:00")
reply = db.add_message("P002", "patient", "已經就醫"); put("UPDATE messages SET ts='2027-01-04T02:25:00+00:00' WHERE id=?", reply)
db.log_event("reopen_alert", "P002", {"alert_id": a1}, actor="R001")
a2, _ = alert("2027-01-08T08:50:00+00:00", channels=["websocket"], ack_at="2027-01-11T02:00:00+00:00", ack_by="R001")       # 週五 16:50
call(a2, "2027-01-11T00:30:00+00:00")                                                                                        # 下週一 08:30
a3, _ = alert("2027-01-12T01:00:00+00:00", ack_at="2027-01-12T09:00:00+00:00", ack_by="R001")                               # 只按已處理，沒有聯絡
a4, _ = alert("2027-01-13T01:00:00+00:00", ack_at="2027-01-13T09:00:00+00:00", ack_by="R001")
msg(a4, "2027-01-13T01:05:00+00:00", via="web", err="LINE 沒有送到")
R = {int(r["id"]): r for r in table("alerts")}
x = R[a1]
check("第一次聯絡取訊息與電話中較早的", x["first_contact_way"] == "call_no_answer" and x["first_contact_at"] == "2027-01-04T10:10:00+08:00"
      and x["first_contact_by"] == code["A001"] and x["first_contact_service_min"] == "40")
check("病患第一次回話、再次通知、結案、重新打開", x["first_reply_at"] == "2027-01-04T10:25:00+08:00" and x["second_notice_at"].endswith("10:00:00+08:00")
      and x["closed_at"].endswith("11:00:00+08:00") and x["closed_by"] == code["A001"] and x["outcome"] == "safe" and x["reopen_count"] == "1")
check("類別、來源、訊息編號、服務時段、有沒有人在線上", x["category"] == "fever" and x["source"] == "rule" and x["message_id"] == str(m1)
      and x["in_service_hours"] == "1" and x["nobody_online"] == "1" and R[a2]["nobody_online"] == "0")
check("下班時間不計：週五 16:50 到週一 08:30 是 40 分鐘", R[a2]["first_contact_service_min"] == "40")
check("沒有聯絡過就留白", R[a3]["first_contact_at"] == "" and R[a3]["first_contact_way"] == "")
check("LINE 沒送到會寫出來", R[a4]["first_contact_way"] == "line_failed")
fc = stats.first_contact_summary()
old = sum(1 for r in R.values() if r["level"] == "high") - 4
check("1 小時內聯絡 x／y：沒聯絡與沒送到的不算做到", fc["in_time"] == 2 and fc["total"] + fc["waiting"] == 4 + old and fc["limit_min"] == settings.ALERT_SLA_HIGH_MIN)

P = {r["patient_code"]: r for r in table("participants")}
check("研究對象含沒有傳過訊息的人", P["P003"]["questions"] == "0" and P["P003"]["age"] == "60" and P["P002"]["questions"] == "5")
put("INSERT INTO line_bindings(line_user_id,patient_code,bound_at,revoked_at,revoked_reason) VALUES ('Uwrong','P003','2027-01-01T00:00:00+00:00','2027-01-02T00:00:00+00:00','wrong_person')")
put("INSERT INTO line_bindings(line_user_id,patient_code,bound_at) VALUES ('Uright','P003','2027-01-03T00:00:00+00:00')")
check("第一次綁定不算綁錯的那次", {r["patient_code"]: r for r in table("participants")}["P003"]["first_bound_at"] == "2027-01-03T08:00:00+08:00")
wrong = db.add_message("P003", "patient", "別人說的話"); put("UPDATE messages SET ts='2027-01-01T12:00:00+00:00' WHERE id=?", wrong)
db.add_message("P004", "patient", "退出的人說的話"); put("UPDATE patients SET exclude_data=1 WHERE pseudonym='P004'")
text, n, left = stats.export_table("messages")
check("綁錯人期間與不同意使用的資料不匯出，並回報筆數", "別人說的話" not in text and "退出的人說的話" not in text and left == 2)
check("統計也排除同樣的資料", stats.cohort_overview()["excluded"]["messages"] == 2)
check("不同意使用的人不在研究對象名單", "P004" not in {r["patient_code"] for r in table("participants")})

# 綁錯人期間的訊息，晚一點才建立的警示與聯絡也不納入
late = db.add_alert("P003", "腹瀉 8/10", "medium", wrong); put("UPDATE alerts SET ts='2027-01-02T01:00:00+00:00' WHERE id=?", late)
put("INSERT INTO staff_messages(patient_code,alert_id,account,content,ts,via) VALUES ('P003',?,'R001','x','2027-01-02T02:00:00+00:00','line')", late)
put("INSERT INTO contact_log(alert_id,patient_code,account,ts,result) VALUES (?,'P003','R001','2027-01-02T02:00:00+00:00','reached')", late)
check("綁錯的人引起的警示、訊息、電話都不匯出", not any(r["patient_code"] == "P003" for t in ("alerts", "staff_messages", "calls") for r in table(t)))

# 網頁訊息病患沒打開：不算在時限內聯絡到
before = stats.first_contact_summary()
w1, _ = alert("2027-01-05T01:00:00+00:00"); msg(w1, "2027-01-05T01:10:00+00:00", via="web")
mid = stats.first_contact_summary()
put("UPDATE staff_messages SET read_at='2027-01-05T01:20:00+00:00' WHERE alert_id=?", w1)
after = stats.first_contact_summary()
check("網頁訊息打開看過才算聯絡到", mid["in_time"] == before["in_time"] and mid["total"] == before["total"] + 1 and after["in_time"] == before["in_time"] + 1)

# 沒送到的訊息之後，病患問別的問題不算回話；沒收到回覆時按「不用處理」不算核對正確
lost, lost_m = alert("2027-01-06T01:00:00+00:00"); msg(lost, "2027-01-06T01:10:00+00:00", via="web", err="LINE 回應 500")
q = db.add_message("P002", "patient", "嘴巴破要怎麼漱口"); put("UPDATE messages SET ts='2027-01-06T01:20:00+00:00' WHERE id=?", q)
first_reply = lambda: next(r["first_reply_at"] for r in table("alerts") if int(r["id"]) == lost)
unseen = first_reply(); put("UPDATE staff_messages SET read_at='2027-01-06T01:15:00+00:00' WHERE alert_id=?", lost)
check("病患看得到訊息以後說的話才算回話", unseen == "" and first_reply() == "2027-01-06T09:20:00+08:00")
nr = put("INSERT INTO reply_reviews(message_id,patient_code,verdict,account,ts) VALUES (?,'P002','ok','R001','2027-01-07T00:00:00+00:00')", q)
verdict = lambda: next(r["verdict"] for r in table("reviews") if int(r["id"]) == nr)
v1 = verdict()
b = db.add_message("P002", "bot", "漱口（ONC-17）", answer_quality="grounded"); put("UPDATE messages SET reply_to=?, ts='2027-01-06T01:20:05+00:00' WHERE id=?", q, b)
check("病患沒收到回覆時按「不用處理」，不會匯出成「正確」", (v1, verdict()) == ("no_contact_needed", "ok"))
put("DELETE FROM reply_reviews WHERE id=?", nr); put("DELETE FROM messages WHERE id IN (?,?,?)", q, b, lost_m)
put("DELETE FROM staff_messages WHERE alert_id=?", lost); put("DELETE FROM alerts WHERE id=?", lost)

import fixed_reply, workbench
def src(level, trigger):
    i = db.add_alert("P002", trigger, level, None)
    return next(r["source"] for r in table("alerts") if int(r["id"]) == i)
check("警示來源分得出來", [src("info", fixed_reply.WITHDRAW_TRIGGER), src("info", "衛教單張沒有答案"), src("review", "x"), src("high", "模型判斷急症：頭暈"),
      src("medium", "腹瀉 8/10"), src("high", "發燒")] == ["patient_request", "unanswered", "staff", "ai", "assessment", "rule"])
put("DELETE FROM alerts WHERE ts >= '2027-01-02' AND id > ?", w1); put("DELETE FROM staff_messages WHERE alert_id=?", w1); put("DELETE FROM alerts WHERE id=?", w1)

rid = put("INSERT INTO reply_reviews(message_id,patient_code,verdict,note,account,ts) VALUES (?,'P002','issue','請打 0912345678','R001','2027-01-05T00:00:00+00:00')", m1)
put("INSERT INTO spot_checks(message_id,week,ts) VALUES (?,'2027-01-04','2027-01-05T00:00:00+00:00')", m1)
rv = {int(r["id"]): r for r in table("reviews")}[rid]
check("核對結果：抽查、代號、說明遮蔽", rv["spot_check"] == "1" and rv["staff"] == code["R001"] and "0912345678" not in rv["note"] and "[PHONE]" in rv["note"])
check("研究人員在各檔案是同一個代號，不出現帳號", {r["staff"] for r in table("calls")} == {code["A001"]}
      and not any(a in stats.export_csv(t) for t in stats.EXPORTS for a in ("R001", "A001")))
put("INSERT INTO reply_reviews(message_id,patient_code,verdict,note,account,ts) VALUES (?,'P002','issue','=HYPERLINK(1)','R001','2027-01-05T00:00:00+00:00')", m1)
check("開頭是等號的字不會變成公式", "'=HYPERLINK(1)" in [r["note"] for r in table("reviews")])

with TestClient(main.app) as client:
    login = lambda a, p: {"X-Auth-Token": client.post("/login", json={"account": a, "password": p}).json()["token"]}
    rs, pt = login("R001", "research123"), login("P001", "patient123")
    z = client.get("/export/all.zip", headers=rs)
    files = zipfile.ZipFile(io.BytesIO(z.content))
    check("下載全部：每個表＋資料字典＋說明", z.status_code == 200 and set(files.namelist()) == {*(f"{t}.csv" for t in stats.EXPORTS), "資料字典.csv", "匯出說明.txt"})
    check("都有 BOM，Excel 直接開不會亂碼", all(files.read(f).startswith(b"\xef\xbb\xbf") for f in files.namelist())
          and client.get("/export/messages.csv", headers=rs).content.startswith(b"\xef\xbb\xbf"))
    words = list(csv.DictReader(io.StringIO(files.read("資料字典.csv").decode("utf-8-sig"))))
    for t in stats.EXPORTS:
        head = files.read(f"{t}.csv").decode("utf-8-sig").splitlines()[0].split(",")
        if head != [w["欄位"] for w in words if w["檔案"] == f"{t}.csv"]:
            check(f"資料字典與 {t} 的欄位一致", False)
    said = next(w["說明"] for w in words if w["欄位"] == "answer_quality" and w["檔案"] == "messages.csv")
    missing = [q for q in workbench.OUTCOME if q not in said]
    check(f"資料字典寫出每一種回覆類型 {missing or ''}", not missing)
    check("資料字典每個欄位都有說明，且與 CSV 欄位一致", all(w["說明"] for w in words))
    check("匯出說明寫出沒有納入幾筆", "沒有納入 2 筆" in files.read("匯出說明.txt").decode("utf-8-sig"))
    check("病患與未登入不能下載", client.get("/export/all.zip", headers=pt).status_code == 403 and client.get("/export/all.zip").status_code == 401)
    with db.get_conn() as conn:
        ev = [r["payload"] for r in conn.execute("SELECT payload FROM events WHERE event_type='export_csv' ORDER BY id")]
    check("每次下載記下筆數", '"rows"' in ev[-1] and '"excluded"' in ev[-1])
    ov = client.get("/stats/overview", headers=rs).json()
    check("統計頁有聯絡時效", ov["first_contact"]["in_time"] == 2)

print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
db.DB_PATH.unlink(missing_ok=True)
sys.exit(0 if _fail == 0 else 1)
