"""
LINE 通行碼綁定：管理者為病患發一組一次性通行碼，病患在 LINE 輸入後，
其 LINE userId 就綁定到該病患代號。之後 LINE 訊息的身分一律由綁定決定（見 security.py）。

取代 v2.0 架構書的「在 LINE 輸入 P001 就綁定」—— 那讓任何人都能冒用他人身分。

- 通行碼 8 碼（顯示為 XXXX-XXXX），字元集去掉易混淆的 0 O 1 I L，方便長輩輸入
- 一次性、72 小時過期；重新發碼會作廢前一組未使用的碼
- 資料庫只存 SHA-256 雜湊，明碼只在發碼當下回傳一次
- 同一 LINE 帳號 15 分鐘內輸錯 5 次即暫時鎖定，防暴力猜碼
- 一位病患同時只綁一個 LINE；新綁定會讓舊綁定失效
- 解除綁定要選原因（revoked_reason）。綁錯人（wrong_person）的那段期間不納入分析（study.py），也不再交給 AI 當對話歷史
- 結束參加（patients.status）：解除綁定、作廢通行碼；這個 LINE 之後傳來的話只回固定文字，不記錄
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import date, datetime, timedelta, timezone

from db import _now, clear_assessment_state, get_conn, log_event
from service_hours import TW

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 8
CODE_TTL = timedelta(hours=72)
MAX_FAILS = 5
FAIL_WINDOW = timedelta(minutes=15)

UNBIND_REASONS = ("new_phone", "wrong_person", "other")       # 管理者可選的；ended、rebound 由系統填


class ParticipationError(ValueError):
    """和參加狀態衝突的操作；訊息直接顯示給管理者看。"""


def normalize(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch not in " -\t\n")


def looks_like_code(raw: str) -> bool:
    n = normalize(raw)
    return len(n) == CODE_LEN and all(ch in ALPHABET for ch in n)


def _hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode()).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _line_actor(line_user_id: str) -> str:
    return f"line:{line_user_id}"


def patient_exists(patient_code: str) -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM patients WHERE pseudonym=?", (patient_code,)).fetchone() is not None


def issue_code(patient_code: str, issued_by: str) -> dict:
    if not patient_exists(patient_code):
        raise LookupError(patient_code)
    if is_ended(patient_code):
        raise ParticipationError("這位病人已結束參加，不能發通行碼。如果是按錯了，請先按「復原參加」")
    code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    now = datetime.now(timezone.utc)
    expires = now + CODE_TTL
    with get_conn() as conn:
        conn.execute(   # 作廢這位病患先前未使用的碼
            "UPDATE binding_codes SET revoked_at=? "
            "WHERE patient_code=? AND used_at IS NULL AND revoked_at IS NULL",
            (_iso(now), patient_code),
        )
        conn.execute(
            "INSERT INTO binding_codes(code_hash, patient_code, created_by, created_at, expires_at) "
            "VALUES (?,?,?,?,?)",
            (_hash(code), patient_code, issued_by, _iso(now), _iso(expires)),
        )
    log_event("binding_code_issued", patient_code, {"expires_at": _iso(expires)}, actor=issued_by)
    return {"patient_code": patient_code, "code": f"{code[:4]}-{code[4:]}", "expires_at": _iso(expires)}


def patient_for_line(line_user_id: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT patient_code FROM line_bindings WHERE line_user_id=? AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (line_user_id,)
        ).fetchone()
    return row["patient_code"] if row else None


def line_for_patient(patient_code: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT line_user_id FROM line_bindings WHERE patient_code=? AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (patient_code,)
        ).fetchone()
    return row["line_user_id"] if row else None


def _recent_failures(line_user_id: str) -> int:
    since = _iso(datetime.now(timezone.utc) - FAIL_WINDOW)
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM events WHERE event_type='binding_failed' AND actor=? AND ts>=?",
            (_line_actor(line_user_id), since),
        ).fetchone()["c"]


def redeem(line_user_id: str, raw_code: str) -> dict:
    """回傳 {"ok": bool, "reason": ..., "patient_code": ...}。
    reason：bound（成功）| already_bound | rate_limited | invalid"""
    existing = patient_for_line(line_user_id)
    if existing:
        return {"ok": False, "reason": "already_bound", "patient_code": existing}
    if _recent_failures(line_user_id) >= MAX_FAILS:
        return {"ok": False, "reason": "rate_limited"}

    now = _now()
    claimed = False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, patient_code FROM binding_codes WHERE code_hash=? "
            "AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
            (_hash(normalize(raw_code)), now),
        ).fetchone()
        if row:
            # 以 used_at IS NULL 為條件更新，兩人同時兌換同一組碼時只有一人成功
            claimed = conn.execute(
                "UPDATE binding_codes SET used_at=? WHERE id=? AND used_at IS NULL", (now, row["id"])
            ).rowcount == 1
            if claimed:
                conn.execute(   # 一位病患同時只綁一個 LINE
                    "UPDATE line_bindings SET revoked_at=?, revoked_reason='rebound' "
                    "WHERE patient_code=? AND revoked_at IS NULL", (now, row["patient_code"]),
                )
                conn.execute(
                    "INSERT INTO line_bindings(line_user_id, patient_code, bound_at) VALUES (?,?,?)",
                    (line_user_id, row["patient_code"], now),
                )
    if claimed:
        log_event("line_bound", row["patient_code"], {}, actor=_line_actor(line_user_id))
        return {"ok": True, "reason": "bound", "patient_code": row["patient_code"]}
    log_event("binding_failed", None, {}, actor=_line_actor(line_user_id))
    return {"ok": False, "reason": "invalid"}


def _release(conn, patient_code: str, reason: str) -> bool:
    """解除綁定並作廢還沒用的通行碼：舊碼若還能用，拿到舊紙條的人就能綁成這位病人。回傳原本是否有綁定。"""
    now = _now()
    n = conn.execute("UPDATE line_bindings SET revoked_at=?, revoked_reason=? WHERE patient_code=? AND revoked_at IS NULL",
                     (now, reason, patient_code)).rowcount
    conn.execute("UPDATE binding_codes SET revoked_at=? WHERE patient_code=? AND used_at IS NULL AND revoked_at IS NULL",
                 (now, patient_code))
    return n > 0


def unbind(patient_code: str, by: str, reason: str = "other") -> bool:
    if line_for_patient(patient_code) is None:
        return False
    with get_conn() as conn:
        _release(conn, patient_code, reason)
    clear_assessment_state(patient_code)        # 問到一半的症狀評估不可以由下一個綁定的人接著回答
    log_event("line_unbound", patient_code, {"reason": reason}, actor=by)
    return True


# ── 參加狀態 ──────────────────────────────────────────────────────
def _today() -> date:
    """台灣日期（主機時區可能是 UTC）。"""
    return datetime.now(TW).date()


def is_ended(patient_code: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM patients WHERE pseudonym=?", (patient_code,)).fetchone()
    return row is not None and row["status"] != "active"


def ended_patient(line_user_id: str) -> bool:
    """這個 LINE 最後一次綁定的病人是否已結束參加。復原參加後就不算，會回到「請輸入通行碼」。"""
    with get_conn() as conn:
        row = conn.execute("""SELECT b.revoked_reason, p.status FROM line_bindings b JOIN patients p ON p.pseudonym = b.patient_code
                              WHERE b.line_user_id=? ORDER BY b.id DESC LIMIT 1""", (line_user_id,)).fetchone()
    return row is not None and row["revoked_reason"] == "ended" and row["status"] != "active"


def open_alerts(patient_code: str) -> list[dict]:
    """結束參加前要先看的：這位病人還沒處理完的警示，緊急的在前。"""
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, level, trigger, ts FROM alerts WHERE patient_code=? AND ack_at IS NULL "
            "ORDER BY level!='high', level!='medium', id", (patient_code,))]


def update_patient(patient_code: str, changes: dict, by: str) -> None:
    """更正病人資料。changes 只含要改的欄位（由 models.PatientUpdate 驗證）。"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM patients WHERE pseudonym=?", (patient_code,)).fetchone()
        if row is None:
            raise LookupError(patient_code)
        if (changes.get("enrolled_on") or "") > (row["ended_on"] or _today().isoformat()):
            raise ParticipationError("加入日期不能晚於今天或結束日期")
        changes = {k: v for k, v in changes.items() if row[k] != v}
        if not changes:
            return
        conn.execute(f"UPDATE patients SET {', '.join(f'{k}=?' for k in changes)} WHERE pseudonym=?",
                     (*changes.values(), patient_code))
    log_event("patient_updated", patient_code, {k: [row[k], v] for k, v in changes.items()}, actor=by)


def end_participation(patient_code: str, status: str, ended_on: date, exclude_data: bool, by: str,
                      confirm_urgent: bool = False) -> str | None:
    """結束參加（completed＝完成，withdrawn＝退出）。回傳原本綁定的 LINE，供呼叫端傳感謝訊息；沒有綁定回 None。
    未結案的警示不會被關掉，仍留在待處理清單。"""
    if not patient_exists(patient_code):
        raise LookupError(patient_code)
    if is_ended(patient_code):
        raise ParticipationError("這位病人已經結束參加")
    if ended_on > _today():
        raise ParticipationError("結束日期不能是以後的日子")
    with get_conn() as conn:
        enrolled = conn.execute("SELECT enrolled_on FROM patients WHERE pseudonym=?", (patient_code,)).fetchone()["enrolled_on"]
    if enrolled and ended_on.isoformat() < enrolled:
        raise ParticipationError(f"結束日期不能早於加入日期（{enrolled}）")
    if not confirm_urgent and any(a["level"] == "high" for a in open_alerts(patient_code)):
        raise ParticipationError("這位病人還有緊急警示沒有處理。請先處理，或勾選「我知道」再繼續")
    line_user = line_for_patient(patient_code)
    with get_conn() as conn:
        conn.execute("UPDATE patients SET status=?, ended_on=?, exclude_data=? WHERE pseudonym=?",
                     (status, ended_on.isoformat(), int(exclude_data), patient_code))
        _release(conn, patient_code, "ended")
    clear_assessment_state(patient_code)
    log_event("participation_ended", patient_code,
              {"status": status, "ended_on": ended_on.isoformat(), "exclude_data": exclude_data}, actor=by)
    return line_user


def undo_end(patient_code: str, by: str) -> None:
    """按錯時復原。LINE 不會自動接回來（病人已收到結束訊息），要重新發通行碼。"""
    if not patient_exists(patient_code):
        raise LookupError(patient_code)
    if not is_ended(patient_code):
        raise ParticipationError("這位病人仍在參加中，不需要復原")
    with get_conn() as conn:
        conn.execute("UPDATE patients SET status='active', ended_on=NULL, exclude_data=0 WHERE pseudonym=?", (patient_code,))
    log_event("participation_reopened", patient_code, {}, actor=by)


def list_patients() -> list[dict]:
    """管理者用：所有病患與 LINE 綁定狀態。不含真名。"""
    now = _now()
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT p.pseudonym, p.cancer_type, p.age, p.gender, p.education_level, p.department,
                      p.status, p.is_test, p.enrolled_on, p.ended_on, p.exclude_data,
                      (SELECT bound_at FROM line_bindings b
                        WHERE b.patient_code=p.pseudonym AND b.revoked_at IS NULL
                        ORDER BY b.id DESC LIMIT 1) AS bound_at,
                      (SELECT expires_at FROM binding_codes c
                        WHERE c.patient_code=p.pseudonym AND c.used_at IS NULL
                          AND c.revoked_at IS NULL AND c.expires_at > ?
                        ORDER BY c.id DESC LIMIT 1) AS pending_code_expires_at
               FROM patients p ORDER BY p.pseudonym""",
            (now,),
        ).fetchall()
    return [dict(r) for r in rows]
