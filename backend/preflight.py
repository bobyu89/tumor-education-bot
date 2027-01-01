"""
收案前檢查：把「開始收案前要確認的事」列成一張清單，給不熟悉主機設定的管理者看。

每一項：state（ok 可以了｜warn 請確認｜bad 還不行）、現在的情況、該怎麼做。只提醒、不阻擋任何功能。
系統看不到的事（LINE 後台的設定、臨床審查）由管理者自己勾選，記下是誰、什麼時候勾的。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import auth
import config_version
import db
import departments
import leaflets
import service_hours
import staff_notify
from config import settings
from llm_client import get_client

STUDY_MODEL = "claude-sonnet-5-5"            # 系統說明書寫的模型；要換須先送 IRB 修正案
CONSENT_MIN = 60                             # 同意書寫的 1 小時
LEAFLET_COUNT = 15                           # IRB 核准的單張數
BACKUP_MAX = timedelta(hours=36)             # 每天備份一次，超過一天半就是漏了
DEMO_PASSWORDS = {"P001": "patient123", "R001": "research123", "A001": "admin123"}    # main._seed_demo_if_empty
TICKS_KEY, LIVE_KEY = "preflight_ticks", "preflight_live_test"

TICKS = {
    "line_auto_reply_off": ("LINE 後台已關閉「自動回應訊息」", "沒有關閉的話，病人會同時收到兩種回答。LINE 官方帳號管理後台 → 設定 → 回應設定。"),
    "line_greeting_off": ("LINE 後台已關閉「加入好友的歡迎訊息」", "系統會自己傳歡迎訊息，兩邊都開會重複。位置同上。"),
    "line_no_console_chat": ("所有人都知道：不在 LINE 後台回覆病人", "在 LINE 後台打的字不會留下研究紀錄。請一律在「病人訊息」回覆。"),
    "clinical_review": ("臨床專家已審查緊急判斷規則、固定文字與衛教單張", "系統說明書寫「收案前由臨床專家審查」。審查紀錄請另外保存。"),
    "spend_cap": ("AI 公司的帳戶已設定每月費用上限", "在 Anthropic Console → Billing 設定，避免費用超出預算。上限要留足夠空間，用完後 AI 會停止回答。"),
}

OK, WARN, BAD = "ok", "warn", "bad"
RESTART = "請負責主機的人"


def _item(key: str, title: str, state: str, text: str, fix: str = "") -> dict:
    return {"key": key, "title": title, "state": state, "text": text, "fix": "" if state == OK else fix}


def _llm() -> list[dict]:
    provider, model = settings.LLM_PROVIDER, settings.PRIMARY_MODEL
    claude = provider == "anthropic"
    demo = {"mock": "現在是演示模式，回答是用規則拼出來的，不是 AI。",
            "google": "目前使用 Google 的模型，它的條款允許用輸入內容改善產品，不可以用在真實病人。"}.get(provider, f"目前的 AI 設定是 {provider}。")
    out = [_item("provider", "使用正式的 AI", OK if claude else BAD, "已使用正式的 AI。" if claude else demo,
                 f"{RESTART}在 .env 設定 LLM_PROVIDER=anthropic，再重新啟動。"),
           _item("model", "AI 模型和系統說明書相同", OK if claude and model == STUDY_MODEL else BAD,
                 ("目前是演示模式，沒有使用模型" if provider == "mock" else f"目前是 {model}") + f"；說明書寫的是 {STUDY_MODEL}。",
                 f"{RESTART}在 .env 設定 PRIMARY_MODEL={STUDY_MODEL}。要改用其他模型，先確認是否要送 IRB 修正案。")]
    single = not settings.ANTHROPIC_REFUSAL_FALLBACK and settings.ANTHROPIC_INFERENCE_GEO == "us"
    out.append(_item("llm_rules", "只用一個模型、只在美國運算", OK if single else BAD,
                     "拒答時不會換成別的模型，資料只送到美國。" if single else "設定允許換成別的模型，或允許在美國以外的地區運算，和說明書不同。",
                     f"{RESTART}在 .env 設定 ANTHROPIC_REFUSAL_FALLBACK=false、ANTHROPIC_INFERENCE_GEO=us。"))
    live = db.get_setting(LIVE_KEY)
    key = bool(settings.ANTHROPIC_API_KEY)
    fresh = bool(live and live["ok"] and live["model"] == model)
    out.append(_item("api_key", "AI 金鑰可以使用", OK if key and fresh else BAD if not key or (live and not live["ok"]) else WARN,
                     "還沒設定金鑰（ANTHROPIC_API_KEY）。" if not key
                     else f"{_when(live['ts'])} 測試成功，{live['seconds']} 秒回答。" if fresh
                     else f"{_when(live['ts'])} 測試失敗：{live['error']}" if live and not live["ok"]
                     else "已設定金鑰，但還沒用目前的模型實際問過一題。",
                     "按「實際問 AI 一題」。" if key else f"{RESTART}在 .env 填入 ANTHROPIC_API_KEY。"))
    return out


def _notify() -> list[dict]:
    line, mail = staff_notify.line_ready(), staff_notify.email_ready()
    active = {c["channel"] for c in staff_notify.list_contacts() if c["status"] == "active"}
    usable = {c for c, ready in (("line", line), ("email", mail)) if ready and c in active}
    missing = "和 ".join(n for c, n in (("line", "LINE"), ("email", "email")) if c not in usable)
    failed = staff_notify.status()["last_failed_at"]
    return [
        _item("line", "LINE 已接好", OK if line else BAD, "已設定 LINE 金鑰。" if line else "還沒設定 LINE 金鑰，病人無法使用 LINE。",
              f"{RESTART}在 .env 填入 LINE_CHANNEL_SECRET 和 LINE_CHANNEL_ACCESS_TOKEN。"),
        _item("contacts", "緊急時有人會收到通知", BAD if not usable else WARN if missing or failed else OK,
              "目前沒有任何人會收到緊急通知。" if not usable
              else f"還沒有可以用 {missing} 收通知的人。" if missing
              else f"最近一次通知有人沒收到（{_when(failed)}）。" if failed else "LINE 和 email 都至少有一位會收到。",
              "在「帳號與通知」新增通知對象（LINE 和 email 至少各一位），再按「傳送測試訊息」。"
              + ("" if mail else f"email 要先{RESTART}設定 SMTP_HOST 和 SMTP_FROM。"))]


def _accounts() -> list[dict]:
    with db.get_conn() as conn:
        rows = conn.execute("""SELECT u.account, u.role, u.password_hash, p.status FROM users u
                               LEFT JOIN patients p ON p.user_id = u.id
                               WHERE u.disabled_at IS NULL AND u.account IN (?,?,?)""", tuple(DEMO_PASSWORDS)).fetchall()
    # 比對密碼而不是帳號名稱：P001、R001 也可能是正式的代號
    demo = [r for r in rows if (r["status"] or "active") == "active"
            and auth.verify_password(DEMO_PASSWORDS[r["account"]], r["password_hash"])]
    names = "、".join(r["account"] for r in demo)
    how = ["在「帳號與通知」停用 R001、A001（先建立您自己的管理者帳號）。"] if any(r["role"] != "patient" for r in demo) else []
    how += ["在「病人管理」把 P001 按「結束參加」。"] if any(r["role"] == "patient" for r in demo) else []
    secret = settings.AUTH_SECRET
    return [
        _item("demo", "沒有示範帳號", BAD if demo else WARN if settings.DEMO_SEED else OK,
              f"{names} 還在使用公開的示範密碼，任何人都能登入。" if demo
              else "示範帳號已停用，但主機設定仍是 DEMO_SEED=true。" if settings.DEMO_SEED else "沒有使用公開密碼的帳號。",
              "".join(how) + (f"{RESTART}把 .env 的 DEMO_SEED 改成 false。" if settings.DEMO_SEED else "")),
        _item("secret", "登入保護已設定", BAD if not secret else WARN if len(secret) < 32 else OK,
              "還沒設定 AUTH_SECRET，每次重新啟動所有人都會被登出。" if not secret
              else "AUTH_SECRET 太短，容易被猜到。" if len(secret) < 32 else "已設定。",
              f"{RESTART}在 .env 設定 AUTH_SECRET（用 openssl rand -hex 32 產生）。")]


def _kb(chunks: dict[str, int]) -> dict:
    """chunks：{單張代碼: 向量庫裡的段數}，由 main 提供。"""
    dept = settings.DEFAULT_DEPARTMENT
    items = [x for x in leaflets.list_leaflets(dept) if x["active"]]
    original = {code for code, (fm, *_) in leaflets._builtin(dept).items() if fm.get("rag_index")}
    now = {x["code"] for x in items}
    empty = sorted(c for c in now if not chunks.get(c))
    notes = [f"少了 {'、'.join(sorted(original - now))}"] if original - now else []
    notes += [f"多了 {'、'.join(sorted(now - original))}"] if now - original else []
    notes += [f"{'、'.join(x['code'] for x in items if x['origin'] == 'uploaded' and x['code'] in original)} 已換成上傳的版本"] \
        if any(x["origin"] == "uploaded" and x["code"] in original for x in items) else []
    notes += [f"{'、'.join(empty)} 還沒進入資料庫"] if empty else []
    state = BAD if empty or len(now) != LEAFLET_COUNT or now != original else WARN if notes else OK
    return _item("leaflets", f"{LEAFLET_COUNT} 份核准的單張都在使用", state,
                 f"使用中 {len(now)} 份" + (f"：{'；'.join(notes)}。" if notes else "，和核准的清單相同。"),
                 "到「衛教資料」核對。和 IRB 核准的清單不同時，先確認是否要送修正案。")


def _limits() -> dict:
    a, b = settings.ALERT_SLA_HIGH_MIN, settings.STAFF_REPLY_WAIT_MIN
    return _item("limits", "1 小時的時限和同意書相同", OK if a == b == CONSENT_MIN else BAD,
                 f"緊急警示 {a} 分鐘內處理；訊息 {b} 分鐘沒回覆就改打電話。同意書都寫 {CONSENT_MIN} 分鐘。",
                 f"{RESTART}在 .env 把 ALERT_SLA_HIGH_MIN 和 STAFF_REPLY_WAIT_MIN 都設成 {CONSENT_MIN}。")


def last_backup() -> datetime | None:
    """deploy/backup.sh 成功後寫入 data/last_backup。內容是時間；讀不懂就用檔案的修改時間。"""
    path = db.DB_PATH.parent / "last_backup"
    try:
        text, mtime = path.read_text(encoding="utf-8").strip(), path.stat().st_mtime
    except OSError:
        return None
    try:
        at = datetime.fromtimestamp(int(text), timezone.utc) if text.isdigit() else datetime.fromisoformat(text)
        return at if at.tzinfo else at.replace(tzinfo=service_hours.TW)
    except (ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(mtime, timezone.utc)


def _others() -> list[dict]:
    at, now = last_backup(), datetime.now(timezone.utc)
    late = at is None or now - at > BACKUP_MAX
    year = str(now.astimezone(service_hours.TW).year)
    days = [d for d in service_hours.holidays() if d.startswith(year)]
    contact = db.get_setting("self_harm_contact")
    return [
        _item("backup", "資料每天備份", WARN if late else OK,
              "沒有備份紀錄。" if at is None else f"上次備份：{_when(at.isoformat())}。" + ("已經超過一天半。" if late else ""),
              f"{RESTART}執行 deploy/backup.sh，並設定每天自動備份（步驟在檔案開頭）。"),
        _item("holidays", "已輸入今年的國定假日", OK if days else WARN,
              f"{year} 年已輸入 {len(days)} 天。" if days else f"還沒輸入 {year} 年的假日，系統會把國定假日當成上班日計時。",
              "在「帳號與通知」輸入國定假日。"),
        _item("self_harm", "自傷警示知道要聯絡誰", OK if contact else WARN,
              "已設定聯絡單位。" if contact else "還沒設定。病人有自傷念頭時，研究人員會不知道要找誰。",
              "在「帳號與通知」填入院內負責自傷個案的單位。")]


def _when(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone(service_hours.TW).strftime("%m/%d %H:%M") if iso else ""


def run(chunks: dict[str, int]) -> dict:
    done = db.get_setting(TICKS_KEY, {})
    return {"items": [*_llm(), *_notify(), *_accounts(), _kb(chunks), _limits(), *_others()],
            "ticks": [{"key": k, "title": t, "text": d, "done": done.get(k)} for k, (t, d) in TICKS.items()],
            "can_test": settings.LLM_PROVIDER == "anthropic" and bool(settings.ANTHROPIC_API_KEY),
            "department": departments.get(settings.DEFAULT_DEPARTMENT).name, **config_version.status()}


def tick(key: str, done: bool, by: str) -> None:
    if key not in TICKS:
        raise LookupError(key)
    ticks = db.get_setting(TICKS_KEY, {})
    if done:
        ticks[key] = {"by": by, "at": db._now()}
    else:
        ticks.pop(key, None)
    db.set_setting(TICKS_KEY, ticks, by)
    db.log_event("preflight_tick", None, {"key": key, "done": done}, actor=by)


class NotReady(Exception):
    """現在沒有可以測試的 AI。"""


def live_test(by: str) -> dict:
    """實際問 AI 一題，確認金鑰、模型與連線都可以用。只送一句固定的話，不含任何病人資料，也不送單張，費用很低。"""
    if settings.LLM_PROVIDER != "anthropic" or not settings.ANTHROPIC_API_KEY:
        raise NotReady("還沒設定正式的 AI 或金鑰，不能測試")
    start, out = time.monotonic(), {"ts": db._now(), "model": settings.PRIMARY_MODEL, "ok": False, "error": ""}
    try:
        r = get_client().generate("這是連線測試。請只回答「測試成功」四個字。", [], "請回答", settings.PRIMARY_MODEL)
        out["ok"] = not r.refused and bool(r.text.strip())
        out["error"] = "" if out["ok"] else "AI 沒有給出回答"
    except Exception as e:                      # 含套件沒安裝、模型名稱錯誤
        logging.warning("[preflight] AI 測試失敗：%s", e)
        out["error"] = _reason(str(e))
    out["seconds"] = round(time.monotonic() - start, 1)
    db.set_setting(LIVE_KEY, out, by)
    db.log_event("preflight_live_test", None, {"ok": out["ok"], "model": out["model"]}, actor=by)
    return out


def _reason(error: str) -> str:
    e = error.lower()
    for words, text in ((("401", "authentication"), "金鑰不正確"), (("credit", "billing", "402"), "帳戶餘額不足"),
                        (("403", "404", "permission"), "這把金鑰不能使用這個模型，或模型名稱錯誤"),
                        (("429",), "使用量超過上限，請稍後再試"), (("timeout",), "等太久沒有回應"),
                        (("connection",), "主機連不上 AI 公司")):
        if any(w in e for w in words):
            return text
    return "原因不明，詳細內容在主機的紀錄裡"
