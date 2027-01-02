"""
帳號 + 雜湊密碼 + 角色認證。取代原本「猜到 R001 就能看光病患對話」的白名單。

三角色：patient / researcher / admin，由管理者發放帳密（無自助註冊）。
密碼用 PBKDF2-HMAC-SHA256 雜湊（標準庫，不需安裝 bcrypt，也避開 torch 相依）。

登入回傳一個帶簽章的 token（HMAC，含 account/role/到期），前端後續帶著它呼叫 API。
這是輕量作法，足夠研究用；正式醫療環境若要更嚴謹，之後可換 JWT/OAuth2
（見 [[Review 問題清單]] #7）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone

import logging

from binding import ALPHABET
from config import settings
from db import get_conn, _now, log_event

# token 簽章密鑰。必須從 settings 讀：pydantic-settings 讀 .env 時不會寫回 os.environ，
# 先前用 os.environ.get 導致 .env 裡的 AUTH_SECRET 永遠讀不到。
if settings.AUTH_SECRET:
    _SECRET = settings.AUTH_SECRET.encode()
else:
    _SECRET = secrets.token_hex(32).encode()
    logging.warning("[auth] AUTH_SECRET 未設定，本次啟動使用隨機密鑰；重啟後所有人需重新登入。"
                    "正式環境請在 .env 設定固定值。")
_TOKEN_TTL = 12 * 3600            # 12 小時
_PBKDF2_ROUNDS = 200_000
_WS_TICKET_TTL = 60               # 護理端 WebSocket 連線票券：60 秒內有效


MIN_PASSWORD = 10                 # 自己設定的新密碼至少幾個字
# 研究人員帳號會出現在操作紀錄與警示上，只收英數代號（不收中文姓名），也不能和病人代號混淆
_STAFF_ACCOUNT_RE = re.compile(r"(?!P\d)[A-Za-z][A-Za-z0-9._-]{1,19}")


class AccountDisabled(Exception):
    """帳號密碼正確，但帳號已停用。"""


class AccountError(ValueError):
    """帳號管理的錯誤；訊息直接顯示給管理者或本人看。"""


class LoginLocked(Exception):
    """同一帳號短時間內連續登入失敗太多次，暫時鎖定（2026-11 同儕審查：原本可無限次猜密碼）。"""


# ── 密碼雜湊 ──────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${_PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


_DUMMY_HASH = hash_password(secrets.token_hex(8))


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, rounds, salt_hex, dk_hex = stored.split("$")
        if scheme != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, AttributeError):
        return False


# ── 帳號管理（管理者用）──────────────────────────────────────────
def create_user(account: str, password: str, role: str,
                *, pseudonym: str | None = None, created_by: str | None = None,
                must_change: bool = False, **patient_fields) -> int:
    """建立帳號。role='patient' 時同時在 patients 表建立對應資料。must_change：第一次登入要先設定自己的密碼。"""
    if role not in ("patient", "researcher", "admin"):
        raise ValueError(f"未知角色：{role}")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO users(account, password_hash, role, created_at, must_change) VALUES (?,?,?,?,?)",
            (account, hash_password(password), role, _now(), int(must_change)),
        )
        uid = cur.lastrowid
        if role == "patient":
            conn.execute(
                """INSERT INTO patients
                   (user_id, pseudonym, real_name, age, gender, cancer_type,
                    diagnosis, medications, education_level, department, created_at, enrolled_on, is_test)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    uid, pseudonym or account,
                    patient_fields.get("real_name"),
                    patient_fields.get("age"),
                    patient_fields.get("gender"),
                    patient_fields.get("cancer_type"),
                    json.dumps(patient_fields.get("diagnosis", []), ensure_ascii=False),
                    json.dumps(patient_fields.get("medications", []), ensure_ascii=False),
                    patient_fields.get("education_level", "general"),
                    patient_fields.get("department"),
                    _now(),
                    patient_fields.get("enrolled_on"),
                    int(patient_fields.get("is_test", False)),
                ),
            )
    log_event("user_created", pseudonym, {"account": account, "role": role}, actor=created_by)
    return uid


# ── 登入與 token ──────────────────────────────────────────────────
def _recent_failures(account: str) -> int:
    """最近 LOGIN_LOCK_MINUTES 分鐘內、上次成功登入或重設密碼之後的失敗次數（依 events 表計算，重啟不歸零）。"""
    since = datetime.fromtimestamp(time.time() - settings.LOGIN_LOCK_MINUTES * 60, timezone.utc).isoformat()
    with get_conn() as conn:
        last_ok = conn.execute(
            "SELECT MAX(ts) AS t FROM events WHERE (event_type='login' AND actor=?) "
            "OR (event_type='password_reset' AND json_extract(payload, '$.account')=?)", (account, account)
        ).fetchone()["t"]
        start = max(since, last_ok or "")
        return conn.execute(
            "SELECT COUNT(*) AS c FROM events WHERE event_type='login_failed' AND actor=? AND ts > ?",
            (account, start),
        ).fetchone()["c"]


def authenticate(account: str, password: str) -> dict | None:
    """驗證帳密，成功回傳 {token, role, account, patient_code, must_change}；失敗回 None；
    鎖定中丟 LoginLocked；密碼正確但帳號已停用丟 AccountDisabled。

    鎖定以「帳號」為單位（不存在的帳號也計數，避免藉此探測帳號是否存在）。
    代價：有人故意打錯別人的帳號，可讓對方暫時無法登入 —— 時間短（預設 15 分鐘），且留有紀錄。"""
    if _recent_failures(account) >= settings.LOGIN_MAX_FAILURES:
        log_event("login_locked", None, {"account": account}, actor=account)
        raise LoginLocked(account)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE account=?", (account,)
        ).fetchone()
        if not row:
            verify_password(password, _DUMMY_HASH)   # 讓「帳號不存在」與「密碼錯誤」耗時相同
            log_event("login_failed", None, {"account": account}, actor=account)
            return None
        if not verify_password(password, row["password_hash"]):
            log_event("login_failed", None, {"account": account}, actor=account)
            return None
        if row["disabled_at"]:
            log_event("login_disabled", None, {"account": account}, actor=account)
            raise AccountDisabled(account)
        patient_code = None
        if row["role"] == "patient":
            p = conn.execute(
                "SELECT pseudonym FROM patients WHERE user_id=?", (row["id"],)
            ).fetchone()
            patient_code = p["pseudonym"] if p else None
    token = _make_token(account, row["role"], patient_code, row["token_version"])
    log_event("login", patient_code, {"account": account, "role": row["role"]}, actor=account)
    return {"token": token, "role": row["role"], "account": account,
            "patient_code": patient_code, "must_change": bool(row["must_change"])}


def _make_token(account: str, role: str, patient_code: str | None, version: int = 0) -> str:
    return _sign({"account": account, "role": role, "patient_code": patient_code, "ver": version,
                  "exp": int(time.time()) + _TOKEN_TTL})


def _sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    sig = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def make_ws_ticket(user: dict) -> str:
    """護理端 WebSocket 用的短效票券。瀏覽器的 WebSocket 不能帶自訂 header，憑證只能放在網址，
    而網址常被寫進伺服器／代理的存取紀錄 —— 所以網址裡放的是 60 秒就失效、且不能拿來呼叫 API 的票券，
    不再放 12 小時有效的登入 token（2026-11 同儕審查）。"""
    return _sign({"account": user["account"], "role": user["role"], "typ": "ws_ticket",
                  "ver": user.get("ver", 0), "exp": int(time.time()) + _WS_TICKET_TTL})


def verify_ws_ticket(ticket: str) -> dict | None:
    payload = _verify_signed(ticket)
    if not payload or payload.get("typ") != "ws_ticket":
        return None
    return payload


def verify_token(token: str) -> dict | None:
    """驗證登入 token（API 用）。WebSocket 票券（typ=ws_ticket）不可當登入 token 使用。"""
    payload = _verify_signed(token)
    if not payload or payload.get("typ"):
        return None
    return payload


def _verify_signed(token: str) -> dict | None:
    """驗證簽章與到期，回傳 payload 或 None。"""
    try:
        body, sig = token.split(".")
        expected = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except (ValueError, AttributeError, json.JSONDecodeError):
        return None


def live_user(payload: dict | None) -> dict | None:
    """簽章只證明「曾經登入過」。每次請求都再看一次資料庫：帳號被停用、重設密碼或改了身分，舊的登入立刻失效。
    舊版發出的 token 沒有 ver，視為 0。"""
    if not payload:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT role, disabled_at, token_version, must_change FROM users WHERE account=?",
                           (payload.get("account"),)).fetchone()
    if row is None or row["disabled_at"] or row["role"] != payload.get("role") \
            or row["token_version"] != payload.get("ver", 0):
        return None
    return {**payload, "must_change": bool(row["must_change"])}


# ── 研究人員帳號（管理者在網頁「帳號與通知」管理）──────────────────
# 每一位研究人員用自己的帳號，警示由誰處理的紀錄才有意義。不提供刪除：停用即可，過去的紀錄要留著。
def _one_time_password() -> str:
    """只顯示一次、第一次登入就要換掉的密碼。字元集沒有易混淆的 0 O 1 I L，可以用電話唸。"""
    code = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return f"{code[:4]}-{code[4:8]}-{code[8:]}"


def _staff(conn, account: str):
    row = conn.execute("SELECT * FROM users WHERE account=? AND role!='patient'", (account,)).fetchone()
    if row is None:
        raise LookupError(account)
    return row


def list_staff() -> list[dict]:
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT account, role, created_at, disabled_at, must_change,
                      (SELECT MAX(ts) FROM events e WHERE e.event_type='login' AND e.actor=u.account) AS last_login
               FROM users u WHERE role!='patient' ORDER BY disabled_at IS NOT NULL, role, account""")]
    for r in rows:
        r["must_change"] = bool(r["must_change"])
        r["locked"] = _recent_failures(r["account"]) >= settings.LOGIN_MAX_FAILURES
    return rows


def create_staff(account: str, role: str, by: str) -> dict:
    account = account.strip()
    if not _STAFF_ACCOUNT_RE.fullmatch(account):
        raise AccountError("帳號請用 2–20 個英文字母或數字，開頭是英文字母，例如 R002；不要用姓名，也不能用 P 加數字（那是病人代號）")
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM users WHERE LOWER(account)=LOWER(?)", (account,)).fetchone():
            raise AccountError("這個帳號已經有人使用")
    password = _one_time_password()
    create_user(account, password, role, created_by=by, must_change=True)
    return {"account": account, "password": password}


def reset_password(account: str, by: str) -> dict:
    """發一組新的一次性密碼；原本的登入全部失效，輸錯次數的鎖定也解除。"""
    password = _one_time_password()
    with get_conn() as conn:
        _staff(conn, account)
        conn.execute("UPDATE users SET password_hash=?, must_change=1, token_version=token_version+1 WHERE account=?",
                     (hash_password(password), account))
    log_event("password_reset", None, {"account": account}, actor=by)
    return {"account": account, "password": password}


def _update_keeping_manager(account: str, assignments: str, params: tuple, error: str) -> None:
    """改帳號狀態；會讓系統沒有任何管理者的改動一律拒絕。檢查和更新在同一句 SQL，兩人同時按也不會都成功。"""
    with get_conn() as conn:
        _staff(conn, account)
        done = conn.execute(
            f"""UPDATE users SET {assignments}, token_version=token_version+1 WHERE account=?
                AND (role!='admin' OR disabled_at IS NOT NULL OR EXISTS (
                     SELECT 1 FROM users o WHERE o.role='admin' AND o.disabled_at IS NULL AND o.account!=users.account))""",
            (*params, account)).rowcount
    if not done:
        raise AccountError(error)


def set_disabled(account: str, disabled: bool, by: str) -> None:
    if disabled:
        _update_keeping_manager(account, "disabled_at=COALESCE(disabled_at, ?)", (_now(),),
                                "這是最後一位管理者，不能停用。請先新增另一位管理者")
    else:
        with get_conn() as conn:
            _staff(conn, account)
            conn.execute("UPDATE users SET disabled_at=NULL WHERE account=?", (account,))
    log_event("user_disabled" if disabled else "user_enabled", None, {"account": account}, actor=by)


def set_role(account: str, role: str, by: str) -> None:
    if role == "admin":
        with get_conn() as conn:
            if _staff(conn, account)["role"] != "admin":
                conn.execute("UPDATE users SET role='admin', token_version=token_version+1 WHERE account=?", (account,))
    else:
        _update_keeping_manager(account, "role='researcher'", (),
                                "這是最後一位管理者，不能改成研究人員。請先新增另一位管理者")
    log_event("user_role_changed", None, {"account": account, "role": role}, actor=by)


def change_password(user: dict, old: str, new: str) -> str:
    """本人更改密碼，回傳新的登入 token；其他地方的登入會失效。輸錯目前密碼和登入失敗一起計數，避免被拿來猜密碼。"""
    account = user["account"]
    if _recent_failures(account) >= settings.LOGIN_MAX_FAILURES:
        raise LoginLocked(account)
    with get_conn() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE account=?", (account,)).fetchone()
    if not verify_password(old, row["password_hash"]):
        log_event("login_failed", None, {"account": account}, actor=account)
        raise AccountError("目前的密碼不正確")
    if len(new) < MIN_PASSWORD:
        raise AccountError(f"新密碼至少要 {MIN_PASSWORD} 個字")
    if new == old or (len(account) >= 4 and account.lower() in new.lower()):
        raise AccountError("新密碼不能和原本的密碼相同，也不能包含帳號")
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=?, must_change=0, token_version=token_version+1 WHERE account=?",
                     (hash_password(new), account))
        version = conn.execute("SELECT token_version FROM users WHERE account=?", (account,)).fetchone()["token_version"]
    log_event("password_changed", user.get("patient_code"), {"account": account}, actor=account)
    return _make_token(account, user["role"], user.get("patient_code"), version)
