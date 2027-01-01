"""
研究工作台的「回覆狀況」：所有病人的每一則提問與系統回覆放在同一份清單，有問題的可以直接處理。

一筆 = 病人的一則訊息 ＋ 系統的回覆（messages.reply_to）＋ 由它產生的警示（alerts.source_message_id）。
每一筆待處理只屬於一類，數字加起來就是總數：緊急 > 不舒服 > 沒答到 > 要檢查。
需要處理（todo）有兩種：
  1. 有未結案的警示（緊急、注意、答不出來、研究人員標記）。
  2. 回覆本身要人核對：沒標依據、依據對不上、AI 自行轉介、系統錯誤、根本沒有回覆。
     這些原本只記在 messages.answer_quality，沒有任何畫面會列出來。
  3. 回覆沒有送到病人的 LINE（messages.delivery_error）：警示結案了也要有人看過一次。

核對結果存 reply_reviews。判為「有問題」時另建立一筆 level=review 的警示，沿用同一套傳訊息／等待回覆／
已處理流程（staff_chat.py）；review 不是紅旗，不計入 stats 的 high／medium 統計。
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import assessment
import db
import departments
import kb
import quality
import service_hours
import staff_chat
import study
from config import settings

VIEWS = ("todo", "urgent", "care", "unanswered", "check", "all")
# safety_escalation：AI 請病人撥 119／1925，卻沒有標成緊急，所以沒有人收到通知，要有人看一眼
PROBLEM = ("uncited", "citation_mismatch", "deflected_off_source", "llm_error", "safety_escalation")
NOT_RECEIVED = "LINE 沒有送到病人，要聯絡病患"   # 研究人員判斷要聯絡時，警示上的原因
NO_ANSWER_AFTER = timedelta(minutes=2)       # 超過這個時間還沒有回覆，才算「沒有回覆」（AI 可能還在回答）
AUDIT_EVERY = timedelta(minutes=10)          # 畫面每 20 秒自動更新，同一人看同一範圍不重複記稽核
_last_audit: dict[tuple, datetime] = {}

_IN = "('" + "','".join(PROBLEM) + "')"      # 固定常數，不含使用者輸入

# 一則訊息有兩筆回覆時（舊資料補上的對應可能如此），顯示需要檢查的那一筆。
# 沒送到 LINE 的回覆：那一則的警示結案後就算處理完，不必再按一次。
# 核對之後才到的回覆要重新檢查；舊資料（channel 為空）的對應是推算的，不判定「沒有回覆」。
_TURNS = f"""
WITH al AS (
  SELECT source_message_id AS sid, MAX(ack_at) AS acked, MAX(ack_at IS NULL) AS open, MAX(level='high' AND ack_at IS NULL) AS high_open,
         MAX(level='medium' AND ack_at IS NULL) AS medium_open, MAX(level='info' AND ack_at IS NULL) AS info_open,
         MIN(CASE level WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END + (ack_at IS NOT NULL) * 10) AS rank
  FROM alerts GROUP BY source_message_id),
rv AS (
  SELECT * FROM reply_reviews WHERE id IN (SELECT MAX(id) FROM reply_reviews GROUP BY message_id)),
t AS (
  SELECT p.id, p.patient_code, p.content AS question, p.ts, p.redflag_level, p.channel,
         b.content AS answer, b.ts AS answer_ts, b.answer_quality AS quality, b.rag_sources, b.rag_doc_versions, b.delivery_error,
         rv.id AS review_id, rv.verdict, rv.note AS review_note, rv.account AS review_by, rv.ts AS review_ts,
         COALESCE(al.high_open, 0) AS urgent, COALESCE(al.medium_open, 0) AS medium, COALESCE(al.info_open, 0) AS info,
         COALESCE(al.open, 0) AS open, COALESCE(al.rank, 9) AS rank,
         (((COALESCE(b.answer_quality, '') IN {_IN} OR (b.delivery_error IS NOT NULL AND COALESCE(al.acked, '') < b.ts))
           AND (rv.id IS NULL OR rv.ts < b.ts))
          OR (b.id IS NULL AND rv.id IS NULL AND p.channel IS NOT NULL AND p.ts < ?)) AS chk
  FROM messages p
  LEFT JOIN messages b ON b.id = (SELECT id FROM messages WHERE reply_to = p.id
                                  ORDER BY delivery_error IS NULL, COALESCE(answer_quality, '') NOT IN {_IN}, id LIMIT 1)
  LEFT JOIN al ON al.sid = p.id
  LEFT JOIN rv ON rv.message_id = p.id
  WHERE p.role = 'patient')
"""
_WHERE = {"todo": "(open OR chk)", "urgent": "urgent", "care": "(medium AND NOT urgent)",
          "unanswered": "(info AND NOT medium AND NOT urgent)",
          "check": "((open OR chk) AND NOT info AND NOT medium AND NOT urgent)", "all": "1"}
# 每週抽查：本週的星期一（台灣日期）。抽查不算「要處理」，也不計入待處理的數字
WEEK = "date('now', '+8 hours', 'weekday 0', '-6 days')"
_WHERE["spot"] = f"id IN (SELECT message_id FROM spot_checks WHERE week = {WEEK})"
# alerts 沒有對應到病人訊息的（舊資料或異常）：仍要列出來，不能因為清單改版而看不到
_ORPHAN = "NOT EXISTS (SELECT 1 FROM messages m WHERE m.id = a.source_message_id AND m.role='patient')"

_ORPHAN_VIEW = {"high": "urgent", "medium": "care", "info": "unanswered"}


def _args() -> list:
    return [(datetime.now(timezone.utc) - NO_ANSWER_AFTER).isoformat()]


def sla_minutes(level: str) -> int:
    return {"high": settings.ALERT_SLA_HIGH_MIN, "medium": settings.ALERT_SLA_MEDIUM_MIN}.get(level, service_hours.DAY_MIN)


def decorate(alerts: list[dict], now: datetime | None = None) -> list[dict]:
    """加上往返訊息、聯絡狀態與是否逾時（超過時限仍沒有人確認、也沒有人聯絡病患）。時限只算服務時段內的時間。"""
    now, off = now or datetime.now(timezone.utc), service_hours.holidays()
    staff_chat.annotate(alerts, now)
    _not_reached(alerts)
    # 現在傳訊息，等滿 1 小時就下班了，沒有人能接著打電話
    late = not service_hours.in_service(now + timedelta(minutes=settings.STAFF_REPLY_WAIT_MIN), off)
    for a in alerts:
        at, todo = datetime.fromisoformat(a["ts"]), a["ack_at"] is None and not a["contacted"]
        a["age_min"], a["sla_min"] = int((now - at).total_seconds() / 60), sla_minutes(a["level"])
        a["overdue"] = todo and service_hours.minutes_between(at, now, off) > a["sla_min"]
        # 服務時段外發生的：寫出哪一天上午要優先處理（YYYY-MM-DD）
        a["due_day"] = service_hours.next_service(at, off).date().isoformat() \
            if todo and not a["overdue"] and not service_hours.in_service(at, off) else None
        a["late_today"] = late and a["level"] == "high" and a["ack_at"] is None
        if a["category"] == "self_harm":
            a["self_harm_contact"] = db.get_setting("self_harm_contact", "")
    return alerts


def _not_reached(alerts: list[dict]) -> None:
    """等病患回覆時只收到系統讀不到的照片、語音：等不到有用的文字，緊急警示直接改成「該打電話了」。讀不到的訊息也放進往返紀錄。"""
    with db.get_conn() as conn:
        for a in alerts:
            unread = [{"who": "patient", "content": "", "ts": r["ts"], "unreadable": json.loads(r["payload"])["type"]}
                      for r in conn.execute(
                          "SELECT ts, payload FROM events WHERE event_type='line_unreadable' AND patient_code=? AND ts>=? "
                          "AND json_extract(payload, '$.alert_id')=? ORDER BY id", (a["patient_code"], a["ts"], a["id"]))]
            a["thread"] = sorted(a["thread"] + unread, key=lambda m: m["ts"])[-10:]
            if a["level"] == "high" and a["contact"]["state"] == "waiting" and a["thread"][-1].get("unreadable"):
                a["contact"], a["phone"]["why"] = {"state": "call", "wait_min": 0}, "unreadable"


def _alerts(conn, where: str, args: list) -> list[dict]:
    rows = conn.execute(
        f"""SELECT a.id, a.patient_code, a.trigger, a.level, a.category, a.outcome, a.ts, a.notified_channels,
                   a.ack_by, a.ack_at, a.source_message_id FROM alerts a WHERE {where} ORDER BY a.id""", args).fetchall()
    return [{**dict(r), "notified_channels": json.loads(r["notified_channels"] or "[]")} for r in rows]


def _kind(t: dict, alerts: list[dict]) -> str:
    """清單上顯示的狀態：取最需要注意的一項；未結案的警示優先於已結案的。"""
    open_levels = {a["level"] for a in alerts if not a["ack_at"]}
    for level in ("high", "medium"):
        if level in open_levels:
            return level
    if t["chk"]:
        return "undelivered" if t["delivery_error"] else "check" if t["answer"] else "no_answer"
    levels = open_levels or {a["level"] for a in alerts}
    for level in ("high", "medium", "review", "info"):
        if level in levels:
            return level
    if t["quality"] in PROBLEM:
        return "check"
    if t["quality"] in ("assessment", "assessment_escalated"):
        return "assessment"
    if t["quality"] == "staff_reply_ack":
        return "to_staff"
    if t["quality"] == "fixed_reply":
        return "fixed"
    return "ok" if t["answer"] else "pending"


def _item(t: dict, alerts: list[dict]) -> dict:
    review = {"id": t["review_id"], "verdict": t["verdict"], "note": t["review_note"], "account": t["review_by"],
              "ts": t["review_ts"]} if t["verdict"] else None
    return {**{k: t[k] for k in ("id", "patient_code", "question", "ts", "channel", "answer", "answer_ts", "quality",
                                "delivery_error")},
            "sources": json.loads(t["rag_sources"] or "[]"), "doc_versions": json.loads(t["rag_doc_versions"] or "{}"),
            "needs_check": bool(t["chk"]), "todo": bool(t["open"] or t["chk"]), "review": review,
            "alerts": alerts, "kind": _kind(t, alerts)}


def _orphan_item(a: dict) -> dict:
    return {"id": None, "patient_code": a["patient_code"], "question": "", "ts": a["ts"], "channel": None, "answer": None,
            "answer_ts": None, "quality": None, "delivery_error": None, "sources": [], "doc_versions": {}, "needs_check": False,
            "todo": not a["ack_at"], "review": None, "alerts": [a], "kind": a["level"]}


def _patients(conn, codes: set) -> dict:
    """{代號: {department, ended（是否已結束參加）}}"""
    if not codes:
        return {}
    return {r["pseudonym"]: {"department": r["department"], "ended": r["status"] != "active"} for r in conn.execute(
        f"SELECT pseudonym, department, status FROM patients WHERE pseudonym IN ({','.join('?' * len(codes))})", list(codes))}


def _build(conn, rows: list) -> list[dict]:
    by_turn: dict[int, list] = {}
    if rows:
        ids = [r["id"] for r in rows]
        for a in _alerts(conn, f"a.source_message_id IN ({','.join('?' * len(ids))})", ids):
            by_turn.setdefault(a["source_message_id"], []).append(a)
    who, unknown = _patients(conn, {r["patient_code"] for r in rows}), {"department": None, "ended": False}
    off = service_hours.holidays() if any(r["chk"] for r in rows) else set()
    return [_item(dict(r), by_turn.get(r["id"], [])) | who.get(r["patient_code"], unknown) | {
                                                       "check_overdue": bool(r["chk"]) and _over_a_workday(r["ts"], off)} for r in rows]


def _over_a_workday(ts: str, off: set[str]) -> bool:
    """「要檢查」超過 1 個工作日還沒有人看。超過 30 天的不必逐日計算。"""
    at, now = datetime.fromisoformat(ts), datetime.now(timezone.utc)
    return now - at > timedelta(days=30) or service_hours.minutes_between(at, now, off) > service_hours.DAY_MIN


def _waiting(item: dict) -> bool:
    """這一筆目前只能等病患回覆，可以先做別的。只在有期限內算數：緊急是打電話倒數中，不舒服是未滿處理時限（沒送到的狀態是 call，不算等待）；
    時間到、沒送到、或回覆後又再追問的，都留在原本的急迫順序，不會一直沉在後面。"""
    def one(a: dict) -> bool:
        if a["contact"]["state"] != "waiting" or a["level"] not in ("high", "medium"):
            return False
        if a["level"] == "high":
            return a["contact"]["wait_min"] is not None
        if a["thread"][-1].get("unreadable"):       # 傳了照片、語音：要有人去問，不是還在等
            return False
        last = [m for m in a["thread"] if m["who"] == "staff"][-1]
        return service_hours.minutes_between(datetime.fromisoformat(last["ts"]), datetime.now(timezone.utc)) < a["sla_min"]
    opened = [a for a in item["alerts"] if not a["ack_at"]]
    if any(a["wrong_person"] or a["ended"] for a in opened):        # LINE 已解除，等不到回覆
        return False
    return bool(opened) and not item["needs_check"] and all(map(one, opened))


def _self_harm(item: dict) -> bool:
    return any(a["category"] == "self_harm" and not a["ack_at"] for a in item["alerts"])


def listing(view: str = "todo", patient: str | None = None, q: str = "", before: int | None = None,
            limit: int = 50) -> dict:
    """all：新的在前，用 before（上一頁最後一筆的 id）往前翻。其他（待處理）：最急、等最久的在前，不分頁；
    已傳訊息、正在等病患回覆的暫時排在後面（見 _waiting），不擋住還沒有人處理的。"""
    if view == "spot":
        spot_draw()
    where, args = [_WHERE[view]], []
    if patient:
        where.append("patient_code = ?"); args.append(patient)
    if q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(question LIKE ? ESCAPE '\\' OR answer LIKE ? ESCAPE '\\')"); args += [like, like]
    queue = view != "all"
    if before and not queue:
        where.append("id < ?"); args.append(before)
    order = "MIN(rank, 2), id" if queue else "id DESC"
    with db.get_conn() as conn:
        n = conn.execute(f"{_TURNS} SELECT " + ", ".join(f'COALESCE(SUM({w}),0) "{v}"' for v, w in _WHERE.items())
                         + " FROM t", _args()).fetchone()
        counts = dict(n)
        cap = 500 if queue else limit           # 待處理不分頁：漏看比畫面長更危險
        rows = conn.execute(f"{_TURNS} SELECT * FROM t WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?",
                            [*_args(), *args, cap + 1]).fetchall()
        items = _build(conn, rows[:cap])
        orphans = _alerts(conn, f"a.ack_at IS NULL AND {_ORPHAN}", [])
        orphan_who = _patients(conn, {a["patient_code"] for a in orphans})
    counts["todo"] += len(orphans)
    for a in orphans:
        counts[_ORPHAN_VIEW.get(a["level"], "check")] += 1
    if queue and not q.strip():
        extra = [_orphan_item(a) | orphan_who.get(a["patient_code"], {}) for a in orphans if (view == "todo" or _ORPHAN_VIEW.get(a["level"], "check") == view)
                 and (not patient or a["patient_code"] == patient)]
        items += extra
    decorate([a for i in items for a in i["alerts"]])
    if queue:
        items.sort(key=lambda i: (_waiting(i), not _self_harm(i), {"high": 0, "medium": 1}.get(i["kind"], 2), i["ts"]))
    if view == "spot":
        keep = study.filter_data()
        items = sorted((i for i in items if keep(i["patient_code"], i["ts"])), key=lambda i: (bool(i["review"]), i["ts"]))
    return {"view": view, "counts": counts, "spot": spot_week(), "items": items, "more": len(rows) > cap}


# ── 每週抽查 ──────────────────────────────────────────────────────
# 引用的單張代碼對，不代表內容對。每週從「有寫依據」的回答隨機抽幾則，由研究人員對照單張；結果存在 reply_reviews
def spot_draw() -> None:
    """本週第一次有人打開時抽一次並存起來，整週都是同一批。還沒有回答可抽時不存，下次打開再抽。"""
    n, drawn_this_week = settings.SPOT_CHECK_PER_WEEK, f"SELECT 1 FROM spot_checks WHERE week = {WEEK} LIMIT 1"
    with db.get_conn() as conn:
        if n <= 0 or conn.execute(drawn_this_week).fetchone():
            return
    keep, since = study.filter_data(), (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")                 # 兩個人同時打開也只抽一次
        if conn.execute(drawn_this_week).fetchone():
            return
        pool = [r["id"] for r in conn.execute(
            # 沒送到 LINE 的不抽：那種要先問「要不要聯絡病人」，不是核對對錯
            f"{_TURNS} SELECT id, patient_code, ts FROM t WHERE quality = 'grounded' AND delivery_error IS NULL AND review_id IS NULL AND ts >= ? "
            "AND id NOT IN (SELECT message_id FROM spot_checks)", [*_args(), since]) if keep(r["patient_code"], r["ts"])]
        drawn = random.sample(pool, min(n, len(pool)))
        conn.executemany(f"INSERT INTO spot_checks(message_id, week, ts) VALUES (?, {WEEK}, ?)", [(i, db._now()) for i in drawn])
    if drawn:
        db.log_event("spot_check_drawn", None, {"drawn": len(drawn), "pool": len(pool)})       # 抽樣比例，寫報告時要用


def spot_weeks() -> list[dict]:
    """每週抽了幾則、核對了幾則、對與錯各幾則（新的在前）。"""
    keep, weeks = study.filter_data(), {}
    with db.get_conn() as conn:
        for r in conn.execute(
                """SELECT s.week, m.patient_code, m.ts, (SELECT verdict FROM reply_reviews r WHERE r.message_id = s.message_id
                          ORDER BY r.id DESC LIMIT 1) AS verdict
                   FROM spot_checks s JOIN messages m ON m.id = s.message_id ORDER BY s.week DESC"""):
            if keep(r["patient_code"], r["ts"]):
                w = weeks.setdefault(r["week"], {"week": r["week"], "total": 0, "done": 0, "ok": 0, "issue": 0})
                w["total"] += 1
                if r["verdict"]:
                    w["done"] += 1; w[r["verdict"]] += 1
    return list(weeks.values())


def spot_week() -> dict:
    with db.get_conn() as conn:
        week = conn.execute(f"SELECT {WEEK} AS w").fetchone()["w"]
    found = next((w for w in spot_weeks() if w["week"] == week), {"week": week, "total": 0, "done": 0, "ok": 0, "issue": 0})
    return found | {"on": settings.SPOT_CHECK_PER_WEEK > 0}


def leaflets_for(item: dict) -> list[dict]:
    """這則回答引用的單張全文，給研究人員對照；沒有寫依據時給當時查過的單張。"""
    known = list(dict.fromkeys(s.split(" ")[0] for s in item["sources"]))
    answer = item["answer"] or ""
    codes = sorted(quality.cited_codes(answer, set(known)), key=answer.find) or known
    dept = item["department"] if item["department"] and departments.exists(item["department"]) else settings.DEFAULT_DEPARTMENT
    return [kb.leaflet_text(dept, c, item["doc_versions"].get(c), item["answer_ts"] or item["ts"]) or {"code": c, "missing": True}
            for c in codes]


# ── 首頁 ──────────────────────────────────────────────────────────
TW = timezone(timedelta(hours=8))
DAYS = 7


def home() -> dict:
    """首頁只回答兩件事：現在要處理什麼（counts、next）、最近發生什麼（latest 與近 7 天的圖）。
    圖只算納入分析的資料（study.py），沒算進去幾則放在 excluded；待處理與最新訊息不排除任何人。"""
    spot_draw()
    keep = study.filter_data()
    queue, latest = listing("todo"), listing("all", limit=6)
    today = datetime.now(TW).date()
    days = [today - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
    since = datetime(days[0].year, days[0].month, days[0].day, tzinfo=TW).astimezone(timezone.utc).isoformat()
    trend = {d.isoformat(): {"web": 0, "line": 0, "other": 0} for d in days}
    outcome = dict.fromkeys(("answered", "urgent", "unanswered", "check", "asking", "fixed"), 0)
    with db.get_conn() as conn:
        found = conn.execute(f"{_TURNS} SELECT patient_code, ts, channel, answer, quality, redflag_level FROM t WHERE ts >= ?",
                             [*_args(), since]).fetchall()
        rows = [r for r in found if keep(r["patient_code"], r["ts"])]
        scores: dict[str, list] = {}
        for r in conn.execute("SELECT patient_code, esas_symptom, score, ts FROM symptom_scores WHERE ts >= ?", (since,)):
            if keep(r["patient_code"], r["ts"]):
                scores.setdefault(r["esas_symptom"], []).append(r["score"])
    symptoms = []
    for key, values in scores.items():
        p, known = assessment.get_protocol(key), [v for v in values if v is not None]
        symptoms.append({"symptom": key, "name": p.name if p else key, "n": len(values),
                         "avg": round(sum(known) / len(known), 1) if known else None})
    symptoms = sorted(symptoms, key=lambda s: (-s["n"], -(s["avg"] or 0)))[:5]
    for r in rows:
        day = datetime.fromisoformat(r["ts"]).astimezone(TW).date().isoformat()
        if day in trend:
            trend[day][r["channel"] if r["channel"] in ("web", "line") else "other"] += 1
        kind = OUTCOME.get(r["quality"])
        if kind:
            outcome[kind] += 1
    return {"counts": queue["counts"], "next": queue["items"][0] if queue["items"] else None, "latest": latest["items"],
            "trend": [{"day": d, **v} for d, v in trend.items()], "outcome": outcome, "symptoms": symptoms,
            "patients": len({r["patient_code"] for r in rows}), "messages": len(rows), "excluded": len(found) - len(rows),
            "spot": queue["spot"]}


OUTCOME = {"grounded": "answered",
           "redflag_shortcut": "urgent", "llm_emergency": "urgent", "assessment_escalated": "urgent",
           "deflected_no_source": "unanswered", "deflected_unanswerable": "unanswered", "llm_refusal": "unanswered",
           **dict.fromkeys(PROBLEM, "check"), "assessment": "asking", "fixed_reply": "fixed"}


def get(message_id: int) -> dict | None:
    with db.get_conn() as conn:
        row = conn.execute(f"{_TURNS} SELECT * FROM t WHERE id = ?", [*_args(), message_id]).fetchone()
        if row is None:
            return None
        item = _build(conn, [row])[0]
    decorate(item["alerts"])
    return item


class Conflict(Exception):
    """核對的同時，別人已經先核對過。"""


def review(message_id: int, verdict: str, note: str, account: str, seen: int | None = None) -> dict | None:
    """記錄核對結果。ok＝沒問題；issue＝有問題，並開一筆待處理（已有未結案的警示就沿用那一筆）。
    seen：畫面上看到的最後一筆核對 id（沒有則 0）；之後有別人核對過就丟 Conflict，不覆蓋對方的結果。
    病患看到的回覆不會被改掉或收回：LINE 已送出的訊息收不回來，要另外傳訊息更正。"""
    note = note.strip()
    with db.get_conn() as conn:
        m = conn.execute("SELECT patient_code, content FROM messages WHERE id=? AND role='patient'",
                         (message_id,)).fetchone()
        if m is None:
            return None
        last = conn.execute("SELECT MAX(id) AS id FROM reply_reviews WHERE message_id=?", (message_id,)).fetchone()["id"]
        if seen is not None and (last or 0) > seen:
            raise Conflict
        answered = conn.execute("SELECT delivery_error FROM messages WHERE reply_to=? ORDER BY delivery_error IS NULL LIMIT 1",
                                (message_id,)).fetchone()
        conn.execute("INSERT INTO reply_reviews(message_id, patient_code, verdict, note, account, ts) VALUES (?,?,?,?,?,?)",
                     (message_id, m["patient_code"], verdict, note or None, account, db._now()))
        # 回答錯了要另開一筆更正，不可以併進「不舒服」的關心訊息；病患沒收到回覆時，沿用的那筆本來就要聯絡他
        wrong_answer = answered and not answered["delivery_error"]
        opened = conn.execute("SELECT id FROM alerts WHERE source_message_id=? AND ack_at IS NULL"
                              + (" AND level IN ('info','review')" if wrong_answer else "") + " LIMIT 1", (message_id,)).fetchone()
    if verdict == "issue" and opened is None:
        db.add_alert(m["patient_code"], ("系統沒有回覆，要聯絡病患" if not answered else
                                         NOT_RECEIVED if answered["delivery_error"] else "研究人員標記回答有問題")
                     + (f"：{note}" if note else ""), "review", message_id)
    db.log_event("reply_reviewed", m["patient_code"], {"message_id": message_id, "verdict": verdict}, actor=account)
    return get(message_id)


def should_audit(account: str, *scope) -> bool:
    """同一人看同一範圍（分類、搜尋字、病患、翻頁），AUDIT_EVERY 內只記一次。"""
    now, key = datetime.now(timezone.utc), (account, *scope)
    for k in [k for k, t in _last_audit.items() if now - t >= AUDIT_EVERY]:
        del _last_audit[k]
    if key in _last_audit:
        return False
    _last_audit[key] = now
    return True
