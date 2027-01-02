"""
每個人的活動 LOG。

- patient_activity(code)：一位病患的完整時間軸 —— 對話、紅旗、症狀分數、測驗、了解程度、
  登入、LINE 綁定，以及「哪位研究者在何時看過他的資料」。研究者/管理者可看。
- staff_audit(account)：研究者/管理者做過的事 —— 登入、查看誰的資料、匯出、發通行碼。限管理者。

只用假名代號與帳號；不輸出 patients.real_name。
"""
from __future__ import annotations

import json

from assessment import PROTOCOLS
from db import get_conn
from staff_chat import CALL_RESULTS, OUTCOMES

_SYMPTOM_NAMES = {p.key: p.name for p in PROTOCOLS}   # diarrhea → 腹瀉（畫面用；CSV 匯出保留英文代碼）

# events 中要放進病患時間軸的類型。redflag_high / quiz_submit / assessment_complete
# 已由 alerts / quiz_results / symptom_scores 呈現，不重複列。
_PATIENT_EVENTS = {
    "login": "登入",
    "assessment_start": "開始症狀追問",
    "assessment_abort": "中止症狀追問",
    "user_created": "建立帳號",
    "binding_code_issued": "發出 LINE 通行碼",
    "line_bound": "完成 LINE 綁定",
    "pii_masked": "輸入內容含個資，已遮蔽後才送出",
    "line_unbound": "解除 LINE 綁定",
    "binding_failed": "LINE 通行碼輸入錯誤",
    "line_blocked": "病患封鎖了 LINE 官方帳號",
    "line_unblocked": "病患解除封鎖 LINE 官方帳號",
    "line_unreadable": "傳了照片、語音等訊息，系統無法讀取",
    "reply_undelivered": "系統回覆沒有送到 LINE",
    "call_reminder": "病患未回覆訊息，提醒研究人員改打電話",
    "second_notice": "緊急警示還沒有人聯絡，再通知研究人員一次",
    "call_logged": "打電話",
    "ack_alert": "警示已處理",
    "alert_self_harm": "標為有傷害自己的想法",
    "view_history": "查看對話紀錄",
    "view_trends": "查看症狀趨勢",
    "view_activity_log": "查看活動 LOG",
    "view_replies": "查看病人訊息",
    "reply_reviewed": "核對系統回覆",
    "patient_updated": "修改病人資料",
    "participation_ended": "結束參加",
    "participation_reopened": "復原參加",
    "goodbye_sent": "傳送結束參加的感謝訊息",
    "goodbye_not_sent": "結束參加的感謝訊息沒有傳到 LINE",
}

_STAFF_EVENTS = {
    "login": "登入",
    "login_failed": "登入失敗",
    "view_sessions": "查看病患清單",
    "view_history": "查看對話紀錄",
    "view_trends": "查看症狀趨勢",
    "view_activity_log": "查看病患 LOG",
    "view_staff_audit": "查看人員稽核",
    "view_alerts": "查看警示清單",
    "view_stats": "查看統計",
    "view_patient_list": "查看病人名單",
    "view_replies": "查看病人訊息",
    "reply_reviewed": "核對系統回覆",
    "ack_alert": "確認警示（已處理）",
    "reopen_alert": "復原警示（重新列入要處理）",
    "call_logged": "記錄電話",
    "alert_self_harm": "標為有傷害自己的想法",
    "settings_updated": "更改設定",
    "export_csv": "匯出 CSV",
    "view_leaflet_text": "對照單張內容",
    "user_created": "建立帳號",
    "binding_code_issued": "發出 LINE 通行碼",
    "line_unbound": "解除 LINE 綁定",
    "staff_contact_added": "新增警示通知對象",
    "staff_contact_removed": "移除警示通知對象",
    "staff_message_sent": "傳訊息給病患",
    "login_disabled": "帳號已停用，登入被拒絕",
    "password_changed": "更改自己的密碼",
    "password_reset": "重設密碼",
    "user_disabled": "停用帳號",
    "user_enabled": "恢復帳號",
    "user_role_changed": "更改帳號身分",
    "patient_updated": "修改病人資料",
    "participation_ended": "登錄結束參加",
    "participation_reopened": "復原參加",
    "goodbye_sent": "傳送結束參加的感謝訊息",
    "goodbye_not_sent": "結束參加的感謝訊息沒有傳到 LINE",
    "preflight_tick": "收案前檢查：更改勾選",
    "preflight_live_test": "收案前檢查：實際問 AI 一題",
    "baseline_set": "記住收案版本",
    "ai_down": "AI 無法回答，已通知研究人員",
    "ai_recovered": "AI 恢復正常",
    "alert_notified": "傳送警示通知測試（成功）",
    "alert_notify_failed": "傳送警示通知測試（失敗）",
}

_VIEWS = {"home": "首頁", "todo": "全部要處理", "urgent": "緊急", "care": "不舒服", "unanswered": "沒答到",
          "check": "要檢查", "all": "所有訊息", "spot": "每週抽查"}

# 由研究者/管理者觸發、在病患時間軸上標示為「存取」的事件
_ACCESS_EVENTS = {"view_history", "view_trends", "view_activity_log", "view_replies"}

_SETTINGS = {"holidays": "假日", "self_harm_contact": "自殺防治窗口"}


def _result(payload: dict) -> str | None:
    """事件裡的固定選項：電話結果、處理結果、改了哪項設定。"""
    done = "已啟動院內自殺防治流程" if payload.get("process_started") else None
    return "・".join(x for x in (CALL_RESULTS.get(payload.get("result")), OUTCOMES.get(payload.get("outcome")), done,
                                _SETTINGS.get(payload.get("key"))) if x) or None


_ALERT_NAMES = {"high": "紅旗（緊急）", "medium": "紅旗（注意）", "info": "待處理提問", "review": "待處理"}


def patient_activity(patient_code: str, limit: int = 500) -> list[dict]:
    items: list[dict] = []
    with get_conn() as conn:
        for r in conn.execute(
            "SELECT role, content, ts, redflag_level, answer_quality FROM messages "
            "WHERE patient_code=?", (patient_code,)
        ):
            items.append({
                "ts": r["ts"], "kind": "message",
                "who": "病患" if r["role"] == "patient" else "機器人",
                "summary": r["content"][:120],
                "detail": {"redflag_level": r["redflag_level"], "answer_quality": r["answer_quality"]},
            })
        for r in conn.execute(
            "SELECT account, content, ts FROM staff_messages WHERE patient_code=?", (patient_code,)
        ):
            items.append({"ts": r["ts"], "kind": "message", "who": f"研究人員 {r['account']}",
                          "summary": r["content"][:120], "detail": {}})
        for r in conn.execute(
            "SELECT trigger, level, ts FROM alerts WHERE patient_code=?", (patient_code,)
        ):
            items.append({"ts": r["ts"], "kind": "alert", "who": "系統",
                          "summary": f"{_ALERT_NAMES.get(r['level'], r['level'])}：{r['trigger']}", "detail": {}})
        for r in conn.execute(
            "SELECT esas_symptom, score, extra, ts FROM symptom_scores WHERE patient_code=?",
            (patient_code,)
        ):
            name = _SYMPTOM_NAMES.get(r["esas_symptom"], r["esas_symptom"])
            items.append({"ts": r["ts"], "kind": "symptom", "who": "病患",
                          "summary": f"症狀評估 {name} {r['score']}/10",
                          "detail": json.loads(r["extra"] or "{}")})
        for r in conn.execute(
            "SELECT onc_code, phase, score, ts FROM quiz_results WHERE patient_code=?",
            (patient_code,)
        ):
            phase = "前測" if r["phase"] == "pre" else "後測"
            items.append({"ts": r["ts"], "kind": "quiz", "who": "病患",
                          "summary": f"知識測驗 {r['onc_code']} {phase} {r['score']} 分", "detail": {}})
        for r in conn.execute(
            "SELECT onc_code, rating, ts FROM comprehension_checks WHERE patient_code=?",
            (patient_code,)
        ):
            items.append({"ts": r["ts"], "kind": "comprehension", "who": "病患",
                          "summary": f"了解程度 {r['onc_code']}：{r['rating']}", "detail": {}})
        placeholders = ",".join("?" * len(_PATIENT_EVENTS))
        for r in conn.execute(
            f"SELECT ts, event_type, actor, payload FROM events WHERE patient_code=? "
            f"AND event_type IN ({placeholders})", (patient_code, *_PATIENT_EVENTS)
        ):
            access = r["event_type"] in _ACCESS_EVENTS
            items.append({
                "ts": r["ts"], "kind": "access" if access else "event",
                "who": _actor_label(r["actor"]) if r["actor"] else "系統" if r["event_type"] in ("call_reminder", "second_notice", "reply_undelivered") else "病患",
                "summary": "：".join(x for x in (_PATIENT_EVENTS[r["event_type"]], _result(json.loads(r["payload"] or "{}"))) if x),
                "detail": {},
            })

    items.sort(key=lambda x: x["ts"], reverse=True)   # 新的在上
    return items[:limit]


def staff_audit(account: str | None = None, limit: int = 500) -> list[dict]:
    """研究者/管理者的操作紀錄。排除病患自己與 LINE 使用者（actor 以 line: 開頭）。"""
    sql = ("SELECT e.ts, e.event_type, e.actor, e.patient_code, e.payload FROM events e "
           "LEFT JOIN users u ON u.account = e.actor "
           "WHERE e.actor IS NOT NULL AND e.actor NOT LIKE 'line:%' "
           "AND (u.role IS NULL OR u.role != 'patient')")
    params: list = []
    if account:
        sql += " AND e.actor = ?"
        params.append(account)
    sql += " ORDER BY e.ts DESC LIMIT ?"
    params.append(limit)
    out = []
    with get_conn() as conn:
        for r in conn.execute(sql, params):
            payload = json.loads(r["payload"] or "{}")
            label = _STAFF_EVENTS.get(r["event_type"], r["event_type"])
            other = payload.get("account")            # 對哪個帳號做的（登入類事件的 account 就是本人，不重複顯示）
            target = "・".join(str(x) for x in (r["patient_code"] or payload.get("table"), not r["patient_code"] and other != r["actor"] and other, _result(payload), _VIEWS.get(payload.get("view")),
                                               payload.get("q") and f"搜尋「{payload['q']}」",
                                               not r["patient_code"] and payload.get("alert_id") and f"編號 {payload['alert_id']}") if x)
            out.append({"ts": r["ts"], "actor": r["actor"], "action": label,
                        "target": target, "event_type": r["event_type"]})
    return out


def _actor_label(actor: str) -> str:
    return "LINE" if actor.startswith("line:") else actor
