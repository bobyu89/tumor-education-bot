"""
研究工作台的「回覆狀況」：所有病人的每一則提問與系統回覆放在同一份清單，有問題的可以直接處理。

一筆 = 病人的一則訊息 ＋ 系統的回覆（messages.reply_to）＋ 由它產生的警示（alerts.source_message_id）。
每一筆待處理只屬於一類，數字加起來就是總數：緊急 > 不舒服 > 沒答到 > 要檢查。
需要處理（todo）有兩種：
  1. 有未結案的警示（緊急、注意、答不出來、研究人員標記）。
  2. 回覆本身要人核對：沒標依據、依據對不上、AI 自行轉介、系統錯誤、根本沒有回覆。
     這些原本只記在 messages.answer_quality，沒有任何畫面會列出來。

核對結果存 reply_reviews。判為「有問題」時另建立一筆 level=review 的警示，沿用同一套傳訊息／等待回覆／
已處理流程（staff_chat.py）；review 不是紅旗，不計入 stats 的 high／medium 統計。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import assessment
import db
import staff_chat
from config import settings

VIEWS = ("todo", "urgent", "care", "unanswered", "check", "all")
PROBLEM = ("uncited", "citation_mismatch", "deflected_off_source", "llm_error")
NO_ANSWER_AFTER = timedelta(minutes=2)       # 超過這個時間還沒有回覆，才算「沒有回覆」（AI 可能還在回答）
AUDIT_EVERY = timedelta(minutes=10)          # 畫面每 20 秒自動更新，同一人看同一範圍不重複記稽核
_last_audit: dict[tuple, datetime] = {}

_TURNS = f"""
WITH al AS (
  SELECT source_message_id AS sid, MAX(ack_at IS NULL) AS open, MAX(level='high' AND ack_at IS NULL) AS high_open,
         MAX(level='medium' AND ack_at IS NULL) AS medium_open, MAX(level='info' AND ack_at IS NULL) AS info_open,
         MIN(CASE level WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END + (ack_at IS NOT NULL) * 10) AS rank
  FROM alerts GROUP BY source_message_id),
rv AS (
  SELECT * FROM reply_reviews WHERE id IN (SELECT MAX(id) FROM reply_reviews GROUP BY message_id)),
t AS (
  SELECT p.id, p.patient_code, p.content AS question, p.ts, p.redflag_level, p.channel,
         b.content AS answer, b.ts AS answer_ts, b.answer_quality AS quality, b.rag_sources, b.rag_doc_versions,
         rv.verdict, rv.note AS review_note, rv.account AS review_by, rv.ts AS review_ts,
         COALESCE(al.high_open, 0) AS urgent, COALESCE(al.medium_open, 0) AS medium, COALESCE(al.info_open, 0) AS info,
         COALESCE(al.open, 0) AS open, COALESCE(al.rank, 9) AS rank,
         (rv.id IS NULL AND (COALESCE(b.answer_quality, '') IN ({','.join('?' * len(PROBLEM))})
                             OR (b.id IS NULL AND p.ts < ?))) AS chk
  FROM messages p
  LEFT JOIN messages b ON b.id = (SELECT MIN(id) FROM messages WHERE reply_to = p.id)
  LEFT JOIN al ON al.sid = p.id
  LEFT JOIN rv ON rv.message_id = p.id
  WHERE p.role = 'patient')
"""
_WHERE = {"todo": "(open OR chk)", "urgent": "urgent", "care": "(medium AND NOT urgent)",
          "unanswered": "(info AND NOT medium AND NOT urgent)",
          "check": "((open OR chk) AND NOT info AND NOT medium AND NOT urgent)", "all": "1"}
# alerts 沒有對應到病人訊息的（舊資料或異常）：仍要列出來，不能因為清單改版而看不到
_ORPHAN = "NOT EXISTS (SELECT 1 FROM messages m WHERE m.id = a.source_message_id AND m.role='patient')"

_ORPHAN_VIEW = {"high": "urgent", "medium": "care", "info": "unanswered"}


def _args() -> list:
    return [*PROBLEM, (datetime.now(timezone.utc) - NO_ANSWER_AFTER).isoformat()]


def sla_minutes(level: str) -> int:
    return {"high": settings.ALERT_SLA_HIGH_MIN, "medium": settings.ALERT_SLA_MEDIUM_MIN}.get(
        level, settings.ALERT_SLA_INFO_MIN)


def decorate(alerts: list[dict]) -> list[dict]:
    """加上往返訊息、聯絡狀態與是否逾時（超過時限仍沒有人確認、也沒有人聯絡病患）。"""
    now = datetime.now(timezone.utc)
    staff_chat.annotate(alerts)
    for a in alerts:
        age = (now - datetime.fromisoformat(a["ts"])).total_seconds() / 60
        a["age_min"], a["sla_min"] = int(age), sla_minutes(a["level"])
        a["overdue"] = a["ack_at"] is None and not a["contacted"] and age > a["sla_min"]
    return alerts


def _alerts(conn, where: str, args: list) -> list[dict]:
    rows = conn.execute(
        f"""SELECT a.id, a.patient_code, a.trigger, a.level, a.ts, a.notified_channels, a.ack_by, a.ack_at,
                   a.source_message_id FROM alerts a WHERE {where} ORDER BY a.id""", args).fetchall()
    return [{**dict(r), "notified_channels": json.loads(r["notified_channels"] or "[]")} for r in rows]


def _kind(t: dict, alerts: list[dict]) -> str:
    """清單上顯示的狀態：取最需要注意的一項；未結案的警示優先於已結案的。"""
    open_levels = {a["level"] for a in alerts if not a["ack_at"]}
    for level in ("high", "medium"):
        if level in open_levels:
            return level
    if t["chk"]:
        return "check" if t["answer"] else "no_answer"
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
    return "ok" if t["answer"] else "pending"


def _item(t: dict, alerts: list[dict]) -> dict:
    review = {"verdict": t["verdict"], "note": t["review_note"], "account": t["review_by"],
              "ts": t["review_ts"]} if t["verdict"] else None
    return {**{k: t[k] for k in ("id", "patient_code", "question", "ts", "channel", "answer", "answer_ts", "quality")},
            "sources": json.loads(t["rag_sources"] or "[]"), "doc_versions": json.loads(t["rag_doc_versions"] or "{}"),
            "needs_check": bool(t["chk"]), "todo": bool(t["open"] or t["chk"]), "review": review,
            "alerts": alerts, "kind": _kind(t, alerts)}


def _orphan_item(a: dict) -> dict:
    return {"id": None, "patient_code": a["patient_code"], "question": "", "ts": a["ts"], "channel": None, "answer": None,
            "answer_ts": None, "quality": None, "sources": [], "doc_versions": {}, "needs_check": False,
            "todo": not a["ack_at"], "review": None, "alerts": [a], "kind": a["level"]}


def _build(conn, rows: list) -> list[dict]:
    by_turn: dict[int, list] = {}
    if rows:
        ids = [r["id"] for r in rows]
        for a in _alerts(conn, f"a.source_message_id IN ({','.join('?' * len(ids))})", ids):
            by_turn.setdefault(a["source_message_id"], []).append(a)
    return [_item(dict(r), by_turn.get(r["id"], [])) for r in rows]


def listing(view: str = "todo", patient: str | None = None, q: str = "", before: int | None = None,
            limit: int = 50) -> dict:
    """all：新的在前，用 before（上一頁最後一筆的 id）往前翻。其他（待處理）：最急、等最久的在前，不分頁。"""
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
    counts["todo"] += len(orphans)
    for a in orphans:
        counts[_ORPHAN_VIEW.get(a["level"], "check")] += 1
    if queue and not q.strip():
        extra = [_orphan_item(a) for a in orphans if (view == "todo" or _ORPHAN_VIEW.get(a["level"], "check") == view)
                 and (not patient or a["patient_code"] == patient)]
        items = sorted(items + extra, key=lambda i: ({"high": 0, "medium": 1}.get(i["kind"], 2), i["ts"]))
    decorate([a for i in items for a in i["alerts"]])
    return {"view": view, "counts": counts, "items": items, "more": len(rows) > cap}



# ── 首頁 ──────────────────────────────────────────────────────────
TW = timezone(timedelta(hours=8))
DAYS = 7


def home() -> dict:
    """首頁只回答兩件事：現在要處理什麼（counts、next）、最近發生什麼（latest 與近 7 天的圖）。"""
    queue, latest = listing("todo"), listing("all", limit=6)
    today = datetime.now(TW).date()
    days = [today - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
    since = datetime(days[0].year, days[0].month, days[0].day, tzinfo=TW).astimezone(timezone.utc).isoformat()
    trend = {d.isoformat(): {"web": 0, "line": 0, "other": 0} for d in days}
    outcome = dict.fromkeys(("answered", "urgent", "unanswered", "check", "asking"), 0)
    with db.get_conn() as conn:
        rows = conn.execute(f"{_TURNS} SELECT ts, channel, answer, quality, redflag_level FROM t WHERE ts >= ?",
                            [*_args(), since]).fetchall()
        symptoms = [dict(r) for r in conn.execute(
            "SELECT esas_symptom AS symptom, COUNT(*) AS n, ROUND(AVG(score), 1) AS avg FROM symptom_scores "
            "WHERE ts >= ? GROUP BY esas_symptom ORDER BY n DESC, avg DESC LIMIT 5", (since,))]
        patients = conn.execute("SELECT COUNT(DISTINCT patient_code) c FROM messages WHERE role='patient' AND ts >= ?",
                                (since,)).fetchone()["c"]
    for s in symptoms:
        p = assessment.get_protocol(s["symptom"])
        s["name"] = p.name if p else s["symptom"]
    for r in rows:
        day = datetime.fromisoformat(r["ts"]).astimezone(TW).date().isoformat()
        if day in trend:
            trend[day][r["channel"] if r["channel"] in ("web", "line") else "other"] += 1
        kind = OUTCOME.get(r["quality"])
        if kind:
            outcome[kind] += 1
    return {"counts": queue["counts"], "next": queue["items"][0] if queue["items"] else None, "latest": latest["items"],
            "trend": [{"day": d, **v} for d, v in trend.items()], "outcome": outcome, "symptoms": symptoms,
            "patients": patients, "messages": len(rows)}


OUTCOME = {"grounded": "answered",
           "redflag_shortcut": "urgent", "llm_emergency": "urgent", "assessment_escalated": "urgent",
           "safety_escalation": "urgent",
           "deflected_no_source": "unanswered", "deflected_unanswerable": "unanswered", "llm_refusal": "unanswered",
           **dict.fromkeys(PROBLEM, "check"), "assessment": "asking"}


def get(message_id: int) -> dict | None:
    with db.get_conn() as conn:
        row = conn.execute(f"{_TURNS} SELECT * FROM t WHERE id = ?", [*_args(), message_id]).fetchone()
        if row is None:
            return None
        item = _build(conn, [row])[0]
    decorate(item["alerts"])
    return item


def review(message_id: int, verdict: str, note: str, account: str) -> dict | None:
    """記錄核對結果。ok＝沒問題；issue＝有問題，並開一筆待處理（已有未結案的警示就沿用那一筆）。
    病患看到的回覆不會被改掉或收回：LINE 已送出的訊息收不回來，要另外傳訊息更正。"""
    note = note.strip()
    with db.get_conn() as conn:
        m = conn.execute("SELECT patient_code, content FROM messages WHERE id=? AND role='patient'",
                         (message_id,)).fetchone()
        if m is None:
            return None
        conn.execute("INSERT INTO reply_reviews(message_id, patient_code, verdict, note, account, ts) VALUES (?,?,?,?,?,?)",
                     (message_id, m["patient_code"], verdict, note or None, account, db._now()))
        opened = conn.execute("SELECT id FROM alerts WHERE source_message_id=? AND ack_at IS NULL LIMIT 1",
                              (message_id,)).fetchone()
    if verdict == "issue" and opened is None:
        db.add_alert(m["patient_code"], f"研究人員標記回答有問題{'：' + note if note else ''}", "review", message_id)
    db.log_event("reply_reviewed", m["patient_code"], {"message_id": message_id, "verdict": verdict}, actor=account)
    return get(message_id)


def should_audit(account: str, patient: str | None) -> bool:
    now, key = datetime.now(timezone.utc), (account, patient or "")
    if key in _last_audit and now - _last_audit[key] < AUDIT_EVERY:
        return False
    _last_audit[key] = now
    return True
