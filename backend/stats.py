"""
研究統計與匯出。純 DB 讀，不需 API key。

去識別化硬要求：所有查詢只用假名代號（patient_code / pseudonym），永不觸碰 patients.real_name；
研究人員帳號一律換成 R-1、R-2（同一位在每個檔案裡都是同一個代號）。

但「人自己打的字」可能含個資（2026-11 同儕審查：自由文字不是天然去識別化），所以匯出時對病患的訊息、
警示的觸發內容、研究人員的訊息與核對說明遮蔽電話、身分證／居留證號、email、LINE ID、病歷號等（規則見 pii.py）。
限制：**人名、地址無法用規則可靠偵測**，正式分析前仍需人工抽查。LINE userId 不在任何匯出欄位內。

哪些資料不納入（測試帳號、退出且不同意使用、綁錯人期間）由 study.py 決定，統計與匯出共用。
匯出欄位只定義在 EXPORTS 一處，CSV 的欄位與「資料字典.csv」都由它產生。
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import datetime, timezone

import assessment
import fixed_reply
import pii
import service_hours
import staff_chat
import study
import workbench
from config import settings
from db import get_conn


# ── 世代總覽 ──────────────────────────────────────────────────────
def cohort_overview() -> dict:
    """納入分析的資料統計；excluded 是沒有算進去的筆數。"""
    keep = study.filter_data()
    with get_conn() as conn:
        def load(sql: str) -> tuple[list[dict], int]:
            rows = [dict(r) for r in conn.execute(sql)]
            kept = [r for r in rows if keep(r["patient_code"], r["ts"])]
            return kept, len(rows) - len(kept)
        messages, left_out = load("SELECT patient_code, ts, role, answer_quality FROM messages")
        alerts, alerts_out = load("SELECT patient_code, ts, level FROM alerts")
        scores, scores_out = load("SELECT patient_code, ts, esas_symptom, score FROM symptom_scores")
        quizzes, _ = load("SELECT patient_code, ts, onc_code, phase, score FROM quiz_results")

    by_symptom: dict[str, list] = {}
    for r in scores:
        by_symptom.setdefault(r["esas_symptom"], []).append(r["score"])
    symptoms = []
    for key, values in sorted(by_symptom.items(), key=lambda kv: -len(kv[1])):
        p, known = assessment.get_protocol(key), [v for v in values if v is not None]
        symptoms.append({"symptom": key, "name": p.name if p else key, "n": len(values),
                         "avg_score": _avg(known), "max_score": max(known, default=None),
                         "severe_n": sum(v >= 7 for v in known)})          # 分數≥7 視為嚴重
    answer_quality: dict[str, int] = {}
    for r in messages:
        if r["role"] == "bot" and r["answer_quality"]:
            answer_quality[r["answer_quality"]] = answer_quality.get(r["answer_quality"], 0) + 1
    groups: dict[tuple, list] = {}
    for r in quizzes:
        groups.setdefault((r["onc_code"], r["phase"]), []).append(r["score"])
    quiz: dict[str, dict] = {}                                             # 各主題 pre/post 平均分
    for (code, phase), values in groups.items():
        quiz.setdefault(code, {})[phase] = {"avg": _avg(values), "n": len(values)}

    return {
        "patients": len({r["patient_code"] for r in messages}),
        "messages": len(messages),
        "alerts": {lv: sum(r["level"] == lv for r in alerts) for lv in ("high", "medium")},
        "symptoms": symptoms,
        "answer_quality": answer_quality,
        "quiz": quiz,
        "excluded": {"messages": left_out, "alerts": alerts_out, "symptom_scores": scores_out},
        "first_contact": first_contact_summary(),
        "spot_weeks": workbench.spot_weeks(),
    }


def _avg(values: list) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


# ── 緊急警示多久內有人聯絡 ────────────────────────────────────────
CONTACT_WAY = {"reached": "call_reached", "no_answer": "call_no_answer",
               "emergency_reached": "call_emergency_contact_reached", "emergency_no_answer": "call_emergency_contact_no_answer"}


def _contacts(conn) -> dict[str, list[dict]]:
    """{病患代號: [聯絡紀錄（訊息與電話），依時間]}。reached_at：病患最早什麼時候看得到，None＝沒有送到。
    為綁錯的人所做的聯絡不算（那些警示不在分析裡）。"""
    wrong = {i for pid, p in study.wrong_periods(conn).items() for i in study.wrong_alerts(conn, pid, p)}
    rows = [{**dict(r), "message": True, "way": r["via"] if r["via"] == "line" or not r["error"] else "line_failed",
             "reached_at": r["ts"] if r["via"] == "line" else r["read_at"]} for r in conn.execute(
        "SELECT s.patient_code, s.alert_id, s.account, s.ts, s.via, s.error, s.read_at, a.level "
        "FROM staff_messages s LEFT JOIN alerts a ON a.id = s.alert_id")]
    rows += [{**dict(r), "message": False, "way": CONTACT_WAY.get(r["result"], r["result"]), "reached_at": r["ts"], "level": None} for r in conn.execute(
        "SELECT patient_code, alert_id, account, ts, result FROM contact_log")]
    periods = study.wrong_periods(conn)      # 那段時間用 LINE 傳出去的，是別人看到的
    rows = [r for r in rows if r["alert_id"] not in wrong
            and not (r["way"] == "line" and study.within(periods.get(r["patient_code"], []), r["ts"]))]
    out: dict[str, list] = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        out.setdefault(r["patient_code"], []).append(r)
    return out


def _after_alert(contacts: dict, a: dict) -> list[dict]:
    """這筆警示之後的聯絡。同一位病患同時有好幾筆警示時，聯絡一次就算；結案後為別的事聯絡、
    以及回答別的問題（沒答到、更正）的不算，和工作台的「逾時」同一個規則（staff_chat.annotate）。"""
    return [c for c in contacts.get(a["patient_code"], []) if c["ts"] >= a["ts"] and (
        c["alert_id"] == a["id"] or c["ts"] <= (a["ack_at"] or c["ts"]) and c["level"] not in staff_chat.ONE_WAY)]


def first_contact_summary() -> dict:
    """緊急警示在時限內（只算服務時段）有人傳訊息或打電話的有幾筆；病患看不到的不算（LINE 沒送到、網頁沒打開）。還在時限內、尚未聯絡的列在 waiting，不算進分母。"""
    keep, off, now = study.filter_data(), service_hours.holidays(), datetime.now(timezone.utc)
    limit, out = settings.ALERT_SLA_HIGH_MIN, {"limit_min": settings.ALERT_SLA_HIGH_MIN, "in_time": 0, "total": 0, "waiting": 0}
    with get_conn() as conn:
        contacts = _contacts(conn)
        alerts = [dict(r) for r in conn.execute("SELECT id, patient_code, ts, ack_at FROM alerts WHERE level='high'")]
    for a in alerts:
        if not keep(a["patient_code"], a["ts"]):
            continue
        first = min((c["reached_at"] for c in _after_alert(contacts, a) if c["reached_at"]), default=None)
        used = service_hours.minutes_between(_dt(a["ts"]), _dt(first) if first else now, off)
        if not first and not a["ack_at"] and used <= limit:
            out["waiting"] += 1
            continue
        out["total"] += 1
        out["in_time"] += bool(first) and used <= limit
    return out


# ── 個別病患趨勢 ──────────────────────────────────────────────────
def patient_trends(patient_code: str) -> dict:
    with get_conn() as conn:
        srows = conn.execute(
            "SELECT esas_symptom, score, ts FROM symptom_scores "
            "WHERE patient_code=? AND score IS NOT NULL ORDER BY ts",
            (patient_code,),
        ).fetchall()
        arows = conn.execute(
            "SELECT trigger, level, ts FROM alerts WHERE patient_code=? ORDER BY ts",
            (patient_code,),
        ).fetchall()

    series: dict[str, list] = {}
    for r in srows:
        series.setdefault(r["esas_symptom"], []).append({"ts": r["ts"], "score": r["score"]})

    return {
        "patient_code": patient_code,
        "symptom_series": series,
        "alerts": [dict(r) for r in arows],
    }


# ── 匯出（去識別化）──────────────────────────────────────────────
# {檔名: (說明, [(欄位, 說明)], 取資料的函式)}。欄位說明就是資料字典，改欄位時一起改
_MASKED = "電話、證號等已自動遮蔽；人名與地址無法保證，分析前請人工抽查"
_STAFF = "研究人員代號（R-1、R-2…，各檔案一致）"
_CODE = ("patient_code", "研究編號，例如 P001")
_MSG = ("message_id", "病患訊息的編號，對應 messages 的 id")
EXPORTS: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "participants": ("研究對象，含沒有傳過訊息的人", [
        _CODE, ("age", "年齡"), ("gender", "性別"),
        ("education_level", "說明方式：simple 淺白、general 一般、detailed 詳細"),
        ("status", "active 參與中、completed 完成、withdrawn 退出"),
        ("enrolled_on", "開始日期；沒有另外填寫時為建立代號的日期"), ("ended_on", "結束日期；空白＝還在參與"),
        ("first_bound_at", "第一次完成 LINE 綁定的時間；空白＝沒有綁定過（綁錯人的不算）"), ("questions", "傳過幾則訊息")]),
    "messages": ("病患與系統的對話，一列一則", [
        ("id", "訊息編號"), ("reply_to", "這則系統回覆在回答哪一則病患訊息；病患的訊息為空白"), _CODE,
        ("role", "patient 病患、bot 系統"), ("channel", "病患從哪裡傳來：line、web；空白＝舊資料未記錄，或系統的回覆"),
        ("redflag_level", "病患訊息的篩檢結果：high 緊急、medium 不舒服、none 沒有"),
        ("answer_quality", "系統回覆的類型：grounded 有寫依據、uncited 沒寫依據、citation_mismatch 依據對不上、deflected_no_source 找不到相關單張、deflected_unanswerable 單張沒有答案、llm_refusal AI 拒絕回答（以上都算沒答到）、"
                           "deflected_off_source AI 自行請病患問醫護、redflag_shortcut 規則判為緊急、llm_emergency AI 判為緊急、"
                           "safety_escalation AI 提到 119 但沒判為緊急、assessment 詢問症狀、assessment_escalated 症狀達門檻、"
                           "staff_reply_ack 病患在回覆研究人員、fixed_reply 問候、使用說明、想找研究人員或想退出的固定回覆（不經 AI）、llm_error 系統錯誤、llm_refusal AI 拒答"),
        ("model_id", "AI 模型"), ("provider", "AI 服務商"), ("config_id", "當時的系統版本，對應 config_versions 的 id"),
        ("delivery_error", "回覆沒有送到 LINE 的原因；空白＝沒有錯誤"), ("rag_doc_versions", "依據的單張與版本（JSON）"),
        ("prompt_tokens", "AI 讀入的字元單位數"), ("completion_tokens", "AI 產生的字元單位數"),
        ("cache_read_tokens", "從快取讀入的單位數"), ("cache_write_tokens", "寫入快取的單位數"),
        ("refusal_category", "AI 拒答的類別"), ("spot_week", "被抽中每週抽查時，那一週的星期一；空白＝沒被抽中"),
        ("ts", "時間"), ("content", f"內容；病患的訊息{_MASKED}")]),
    "alerts": ("系統提醒研究人員的事，一列一筆", [
        ("id", "警示編號，和通知上的編號相同"), _MSG, _CODE,
        ("level", "high 緊急、medium 不舒服、info 沒答到，或病患想找研究人員、想退出、review 研究人員標記要更正"), ("category", "緊急的類別，例如 fever 發燒、self_harm 自傷"),
        ("source", "由誰判斷：rule 固定規則、ai AI 判斷、assessment 症狀評估、unanswered 沒答到、patient_request 病患想找研究人員或想退出、staff 研究人員標記"),
        ("trigger", f"觸發的內容；{_MASKED}"), ("ts", "發生時間"),
        ("in_service_hours", "發生時是否在服務時段（週一至週五 08:00–17:00，假日除外）：1 是、0 否"),
        ("notified_channels", "通知送達的管道：websocket 開著的網頁、line、email；空白＝都沒有送達"),
        ("nobody_online", "當時沒有人開著網頁：1 是、0 否；沒答到與要更正的不即時通知，為空白"),
        ("first_contact_at", "警示之後第一次聯絡病患（訊息或電話）的時間"),
        ("first_contact_way", "line 訊息已交給 LINE、web 病患登入網頁才看得到、line_failed LINE 沒有送到、call_reached 電話接通、"
                              "call_no_answer 電話沒接、call_emergency_contact_* 打給緊急聯絡人"),
        ("first_contact_by", _STAFF), ("first_contact_service_min", "從警示到第一次聯絡，經過幾分鐘（只算服務時段）"),
        ("first_reply_at", "病患看得到研究人員的訊息以後，第一次回話的時間（結案前）"),
        ("second_notice_at", "沒有人處理，再通知一次的時間"), ("call_reminded_at", "提醒改打電話的時間"),
        ("closed_at", "結案時間；空白＝還沒結案"), ("closed_by", _STAFF), ("outcome", "處理結果"), ("reopen_count", "結案後又重新打開幾次")]),
    "staff_messages": ("研究人員傳給病患的訊息", [
        ("id", "編號"), ("alert_id", "為了哪一筆警示，對應 alerts 的 id"), _CODE, ("staff", _STAFF),
        ("via", "line 已交給 LINE、web 等病患登入網頁"), ("error", "LINE 沒有送到的原因"), ("read_at", "網頁顯示給病患的時間（LINE 無法得知）"),
        ("ts", "時間"), ("content", f"內容；{_MASKED}")]),
    "calls": ("電話聯絡紀錄（不含電話號碼與談話內容）", [
        ("id", "編號"), ("alert_id", "為了哪一筆警示，對應 alerts 的 id"), _CODE, ("staff", _STAFF),
        ("result", "reached 接通、no_answer 沒接、emergency_reached 緊急聯絡人接通、emergency_no_answer 緊急聯絡人沒接"), ("ts", "時間")]),
    "reviews": ("研究人員核對系統回覆的結果；同一則有好幾筆時，以最後一筆為準", [
        ("id", "編號"), _MSG, _CODE, ("verdict", "ok 正確、issue 有錯；病患沒有收到回覆時不是核對對錯：no_contact_needed 判斷不用聯絡、contact 要聯絡"), ("spot_check", "是否為每週抽查抽中的：1 是、0 否"),
        ("staff", _STAFF), ("note", f"哪裡有錯；{_MASKED}"), ("ts", "核對時間")]),
    "symptom_scores": ("症狀評估的分數", [
        _CODE, ("esas_symptom", "症狀代碼，例如 diarrhea 腹瀉"), ("score", "嚴重度 0–10"), ("extra", "次數或天數（JSON）"), ("ts", "時間"), ("source", "patient_initiated 病患主動提到")]),
    "config_versions": ("系統版本：AI 模型、規則與單張的組合", [
        ("id", "版本編號，對應 messages 的 config_id"), ("ts", "開始使用的時間"), ("digest", "內容指紋，相同代表完全一樣"), ("summary", "內容（JSON）")]),
}
# 系統沒有任何地方會寫入這張表，不放進「下載全部」；舊的下載網址仍可用
_UNUSED = {"comprehension_checks": ("了解程度（目前沒有使用）", [_CODE, ("onc_code", "單張代碼"), ("rating", "自評"), ("ts", "時間")])}

# 每張表要讀的原始資料。keep_ts：判斷要不要納入的時間（核對、聯絡都跟著原本那則訊息或警示）
_SQL = {
    "participants": "SELECT pseudonym AS patient_code, NULL AS keep_ts, age, gender, education_level, status, enrolled_on, ended_on, created_at "
                    "FROM patients ORDER BY pseudonym",
    "messages": "SELECT m.*, m.ts AS keep_ts, s.week AS spot_week FROM messages m LEFT JOIN spot_checks s "
                "ON s.message_id = CASE m.role WHEN 'patient' THEN m.id ELSE m.reply_to END ORDER BY m.id",
    "alerts": "SELECT a.*, COALESCE(m.ts, a.ts) AS keep_ts, a.source_message_id AS message_id, a.ack_at AS closed_at, m.redflag_level, "
              "(SELECT answer_quality FROM messages b WHERE b.reply_to = a.source_message_id ORDER BY b.id LIMIT 1) AS quality "
              "FROM alerts a LEFT JOIN messages m ON m.id = a.source_message_id ORDER BY a.id",
    "staff_messages": "SELECT s.*, COALESCE(m.ts, a.ts, s.ts) AS keep_ts FROM staff_messages s LEFT JOIN alerts a ON a.id = s.alert_id "
                      "LEFT JOIN messages m ON m.id = a.source_message_id ORDER BY s.id",
    "calls": "SELECT c.*, COALESCE(m.ts, a.ts, c.ts) AS keep_ts FROM contact_log c LEFT JOIN alerts a ON a.id = c.alert_id "
             "LEFT JOIN messages m ON m.id = a.source_message_id ORDER BY c.id",
    "reviews": "SELECT r.id, r.message_id, r.patient_code, r.note, r.account, r.ts, COALESCE(m.ts, r.ts) AS keep_ts, "
               "CASE WHEN EXISTS (SELECT 1 FROM messages b WHERE b.reply_to = r.message_id AND b.role='bot' AND b.delivery_error IS NULL AND b.ts <= r.ts) "
               "THEN r.verdict WHEN r.verdict='ok' THEN 'no_contact_needed' ELSE 'contact' END AS verdict, EXISTS (SELECT 1 FROM spot_checks s WHERE s.message_id = r.message_id) AS spot_check "
               "FROM reply_reviews r LEFT JOIN messages m ON m.id = r.message_id ORDER BY r.id",
    "symptom_scores": "SELECT *, ts AS keep_ts FROM symptom_scores ORDER BY id",
    "config_versions": "SELECT *, ts AS keep_ts FROM config_versions ORDER BY id",
    "comprehension_checks": "SELECT *, ts AS keep_ts FROM comprehension_checks ORDER BY id",
}
_TIMES = {"ts", "read_at", "first_bound_at", "first_contact_at", "first_reply_at", "second_notice_at", "call_reminded_at", "closed_at"}


def _dt(ts: str) -> datetime:
    at = datetime.fromisoformat(ts)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _tw(ts: str | None) -> str | None:
    """資料庫存 UTC；匯出一律台灣時間並附時差，例如 2027-01-04T09:30:00+08:00。"""
    try:
        return _dt(ts).astimezone(service_hours.TW).isoformat(timespec="seconds") if ts else ts
    except ValueError:
        return ts


def _staff_codes(conn) -> dict[str, str]:
    """帳號 → R-1、R-2…。依帳號建立順序，所以每次下載都一樣。"""
    return {r["account"]: f"R-{n}" for n, r in enumerate(conn.execute("SELECT account FROM users WHERE role != 'patient' ORDER BY id"), 1)}


def _fill(table: str, rows: list[dict], conn, keep) -> None:
    """補上要計算或轉換的欄位。"""
    if table == "participants":
        bound, asked = {}, {}
        for r in conn.execute("SELECT patient_code, bound_at FROM line_bindings WHERE COALESCE(revoked_reason, '') != 'wrong_person' ORDER BY bound_at DESC"):
            bound[r["patient_code"]] = r["bound_at"]
        for r in conn.execute("SELECT patient_code, ts FROM messages WHERE role='patient'"):
            asked[r["patient_code"]] = asked.get(r["patient_code"], 0) + keep(r["patient_code"], r["ts"])
        for r in rows:
            r["enrolled_on"] = r["enrolled_on"] or (_tw(r["created_at"]) or "")[:10]
            r["first_bound_at"], r["questions"] = bound.get(r["patient_code"]), asked.get(r["patient_code"], 0)
    elif table == "alerts":
        contacts, off = _contacts(conn), service_hours.holidays()
        reopened: dict[int, int] = {}
        for r in conn.execute("SELECT payload FROM events WHERE event_type='reopen_alert'"):
            n = json.loads(r["payload"] or "{}").get("alert_id")
            reopened[n] = reopened.get(n, 0) + 1
        for r in rows:
            after = _after_alert(contacts, r)
            first = next(iter(after), None)
            sent = min((c["reached_at"] for c in after if c["message"] and c["reached_at"]), default=None)      # 病患看得到訊息以後才算回話
            reply = sent and next((m["ts"] for m in conn.execute(
                "SELECT ts FROM messages WHERE patient_code=? AND role='patient' AND ts>? AND ts<=? ORDER BY ts",
                (r["patient_code"], sent, r["ack_at"] or "9")) if keep(r["patient_code"], m["ts"])), None)
            channels = json.loads(r["notified_channels"] or "[]")
            r.update(source=_source(r), in_service_hours=int(service_hours.in_service(_dt(r["ts"]), off)),
                     notified_channels=";".join(channels), first_reply_at=reply or None, closed_by=r["ack_by"],
                     nobody_online=int("websocket" not in channels) if r["level"] in ("high", "medium") else None,
                     reopen_count=reopened.get(r["id"], 0))
            if first:
                r.update(first_contact_at=first["ts"], first_contact_way=first["way"], first_contact_by=first["account"],
                         first_contact_service_min=round(service_hours.minutes_between(_dt(r["ts"]), _dt(first["ts"]), off)))
    elif table in ("staff_messages", "calls", "reviews"):
        for r in rows:
            r["staff"] = r["account"]


def _source(a: dict) -> str:
    """由警示自己的內容判斷：同一則訊息可能同時有規則與 AI 各開一筆，不能只看回覆的類型。"""
    trigger = a["trigger"] or ""
    if a["level"] == "info":
        return "patient_request" if trigger in fixed_reply.TRIGGERS.values() else "unanswered"
    if a["level"] == "review":
        return "staff"
    return "ai" if trigger.startswith("模型判斷急症：") else "assessment" if re.search(r" \d+/10$", trigger) else "rule"


def _table(table: str, conn) -> tuple[list[str], list[list], int]:
    """回傳 (欄位, 每一列, 沒有納入的筆數)。"""
    cols = [c for c, _ in (EXPORTS.get(table) or _UNUSED[table])[1]]
    keep = study.filter_data()
    found = [dict(r) for r in conn.execute(_SQL[table])]
    rows = [r for r in found if "patient_code" not in r or keep(r["patient_code"], r["keep_ts"])]
    _fill(table, rows, conn, keep)
    staff = _staff_codes(conn)
    return cols, [[_csv_safe(_export_value(table, r, c, staff)) for c in cols] for r in rows], len(found) - len(rows)


def _csv(cols: list, rows: list) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerows([cols, *rows])
    return buf.getvalue()


def export_table(table: str) -> tuple[str, int, int]:
    """(CSV 文字, 筆數, 沒有納入的筆數)。不在清單內的表一律拒絕（users、通知對象…）。"""
    if table not in EXPORTS and table not in _UNUSED:
        raise ValueError(f"不可匯出的表：{table}")
    with get_conn() as conn:
        cols, rows, left_out = _table(table, conn)
    return _csv(cols, rows), len(rows), left_out


def export_csv(table: str) -> str:
    return export_table(table)[0]


def data_dictionary() -> str:
    return _csv(["檔案", "檔案內容", "欄位", "說明"],
                [[f"{t}.csv", about, col, text] for t, (about, cols) in EXPORTS.items() for col, text in cols])


def export_zip() -> tuple[bytes, dict[str, int], dict[str, int]]:
    """全部檔案＋資料字典＋匯出說明。回傳 (zip, 各檔筆數, 各檔沒有納入的筆數)。"""
    counts, left = {}, {}
    buf = io.BytesIO()
    with get_conn() as conn, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        conn.execute("BEGIN")               # 同一個時間點的資料：匯出途中有新訊息，各檔仍互相對得起來
        for table in EXPORTS:
            cols, rows, left[table] = _table(table, conn)
            counts[table] = len(rows)
            z.writestr(f"{table}.csv", _csv(cols, rows).encode(CSV_ENCODING))
        z.writestr("資料字典.csv", data_dictionary().encode(CSV_ENCODING))
        now = _tw(datetime.now(timezone.utc).isoformat())
        lines = [f"匯出時間：{now}", "時間都是台灣時間。各欄位的意思見「資料字典.csv」。",
                 "沒有納入：測試帳號、退出且不同意使用資料的人、LINE 綁錯人期間的資料。", "",
                 *(f"{t}.csv（{EXPORTS[t][0]}）：{counts[t]} 筆" + (f"，沒有納入 {left[t]} 筆" if left[t] else "") for t in EXPORTS), "",
                 f"{_MASKED}。"]
        z.writestr("匯出說明.txt", "\r\n".join(lines).encode(CSV_ENCODING))
    return buf.getvalue(), counts, left


CSV_ENCODING = "utf-8-sig"      # 開頭加 BOM，Excel 直接開啟才不會變成亂碼


# ── 匯出前遮蔽人打的字（規則見 pii.py，與送進 LLM 前的遮蔽共用）、換掉帳號、轉成台灣時間 ──
def _export_value(table: str, row: dict, col: str, staff: dict[str, str]):
    value = row.get(col)
    if col in ("staff", "closed_by", "first_contact_by"):
        return staff.get(value, "R-?") if value else value
    if col in _TIMES:
        return _tw(value)
    if (table == "messages" and col == "content" and row["role"] == "patient") or \
            (table, col) in (("alerts", "trigger"), ("staff_messages", "content"), ("reviews", "note")):
        return pii.scrub(value)
    return value


_FORMULA_PREFIX = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value):
    """病患訊息若以 = + - @ 開頭，Excel 開啟時會當成公式執行（CSV injection，資安審查 M4）。
    在前面加單引號讓 Excel 當純文字。只處理字串，數字不動。"""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIX):
        return "'" + value
    return value
