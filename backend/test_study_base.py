"""服務時段計算、分析範圍、schema v12 遷移。執行：python -X utf8 test_study_base.py"""
import testutil  # noqa: F401  必須最先
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import db

db.DB_PATH = Path(tempfile.mkdtemp()) / "t.sqlite3"
import service_hours as sh
import study

passed = total = 0


def check(name, ok):
    global passed, total
    total += 1; passed += bool(ok)
    print(f"  {'✓' if ok else '✗'} {name}{'' if ok else '  ← 失敗'}")


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=sh.TW)


print("=== 舊資料庫升級 ===")
con = sqlite3.connect(db.DB_PATH)
con.executescript("""
CREATE TABLE users (id INTEGER PRIMARY KEY, account TEXT, password_hash TEXT, role TEXT, created_at TEXT);
CREATE TABLE patients (user_id INTEGER, pseudonym TEXT, real_name TEXT, created_at TEXT);
CREATE TABLE alerts (id INTEGER PRIMARY KEY, patient_code TEXT, trigger TEXT, level TEXT, source_message_id INTEGER, ts TEXT,
                     notified_channels TEXT, ack_by TEXT, ack_at TEXT);
INSERT INTO users VALUES (1,'P001','x','patient','2026-01-01'); INSERT INTO patients VALUES (1,'P001',NULL,'2026-01-01');
INSERT INTO alerts VALUES (1,'P001','發燒','high',NULL,'2026-01-01','[]',NULL,NULL);
""")
con.commit(); con.close()
db.init_db(); db.init_db()
with db.get_conn() as c:
    p = dict(c.execute("SELECT * FROM patients").fetchone()); u = dict(c.execute("SELECT * FROM users").fetchone())
    a = dict(c.execute("SELECT * FROM alerts").fetchone())
check("舊病患＝進行中、非測試", (p["status"], p["is_test"], p["exclude_data"]) == ("active", 0, 0))
check("舊帳號可用、版本 0", (u["disabled_at"], u["token_version"], u["must_change"]) == (None, 0, 0))
check("舊警示保留", a["trigger"] == "發燒" and a["category"] is None and a["outcome"] is None)

print("=== 服務時段 ===")
db.set_setting("holidays", ["2027-01-01"], "A001")
check("設定存取", db.get_setting("holidays") == ["2027-01-01"] and db.get_setting("沒有", 3) == 3)
check("平日 08:00 在內、17:00 不在", sh.in_service(at("2027-01-04T08:00")) and not sh.in_service(at("2027-01-04T17:00")))
check("週末、假日不在", not sh.in_service(at("2027-01-02T10:00")) and not sh.in_service(at("2027-01-01T10:00")))
check("同一天 90 分鐘", sh.minutes_between(at("2027-01-04T09:00"), at("2027-01-04T10:30")) == 90)
check("週四 16:50 → 週一 08:50（跨假日與週末）＝60 分鐘", sh.minutes_between(at("2026-12-31T16:50"), at("2027-01-04T08:50")) == 60)
check("半夜發生，上班前不計時", sh.minutes_between(at("2027-01-05T02:00"), at("2027-01-05T07:59")) == 0)
check("下一個上班時間", sh.next_service(at("2026-12-31T18:00")) == at("2027-01-04T08:00")
      and sh.next_service(at("2027-01-05T06:00")) == at("2027-01-05T08:00") and sh.next_service(at("2027-01-05T09:00")) == at("2027-01-05T09:00"))
check("UTC 時間也對", sh.minutes_between(datetime.fromisoformat("2027-01-04T00:00:00+00:00"), at("2027-01-04T09:00")) == 60)

print("=== 分析範圍 ===")
with db.get_conn() as c:
    c.execute("INSERT INTO users(account,password_hash,role,created_at) VALUES ('P002','x','patient','t'),('P003','x','patient','t')")
    c.execute("INSERT INTO patients(user_id,pseudonym,created_at,is_test,exclude_data) VALUES (2,'P002','t',1,0),(3,'P003','t',0,1)")
    c.execute("INSERT INTO line_bindings(line_user_id,patient_code,bound_at,revoked_at,revoked_reason) "
              "VALUES ('U','P001','2026-05-01','2026-05-03','wrong_person')")
keep = study.filter_data()
check("測試帳號與不同意使用者排除", keep("P001") and not keep("P002") and not keep("P003"))
check("綁錯人期間排除，其他時間保留", not keep("P001", "2026-05-02") and keep("P001", "2026-05-04") and keep("P001", "2026-04-30"))

print(f"\n通過 {passed} / {total}")
sys.exit(passed != total)
