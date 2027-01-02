"""
AI 腫瘤衛教機器人 FastAPI 主程式 —— 只放路由。

- 身分：一律經 security.py 取得（token 或 LINE 綁定），請求 body 不能自報身分
- 病患訊息處理：chat_service.process_message（網頁與 LINE 共用）
- 研究者每次查看病患資料都記入 events（actor = 帳號），供存取稽核
"""
from fastapi import (BackgroundTasks, Depends, FastAPI, HTTPException, Query,
                     Request, WebSocket, WebSocketDisconnect)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from datetime import datetime
from pathlib import Path
import asyncio
import json
import logging
import secrets

import activity
import ai_status
import auth
import binding
import config_version
import db
import departments
import kb
import leaflets
import line_bot
import preflight
import quiz
import safety_text
import service_hours
import staff_chat
import staff_notify
import stats
import workbench
from chat_service import _dept_of, ended_response, process_message
from config import settings
from models import (AlertAck, CallLog, ChatRequest, ChatResponse, LeafletAction, LeafletDraftUpdate, LeafletUpload, LoginRequest,
                    ParticipationEnd, PasswordChange, PatientCreate, PatientUpdate, PreflightTick, QuizSubmit, ReplyReview,
                    RoleChange, StaffContactCreate, StaffCreate, StaffMessage, StaffSettings)
from rag import retriever
from safety_text import goodbye
from security import (admin_user, check_patient_code, is_valid_patient_code,
                      patient_user, session_user, staff_from_ws_ticket, staff_user)
from websocket_manager import manager

app = FastAPI(
    title="AI 腫瘤衛教機器人",
    version="1.2.0",
    description="RAG + LLM 個人化癌症化療衛教系統",
)

# 前端由同一個服務提供（同網域），預設不需要 CORS。只有前端另外部署時才開白名單。
_cors = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()]
if _cors:
    app.add_middleware(
        CORSMiddleware, allow_origins=_cors,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-Auth-Token"],
    )

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.on_event("startup")
async def startup():
    db.init_db()
    _bootstrap_accounts()
    await asyncio.to_thread(config_version.record)      # 之後每則回覆都記下用的是哪個版本
    app.state.remind_task = asyncio.create_task(staff_chat.remind_loop())   # 病患沒回覆時提醒改打電話


@app.on_event("shutdown")
async def shutdown():
    app.state.remind_task.cancel()
    await staff_notify.drain()        # 更新或重啟時，先把進行中的緊急通知送完


def _bootstrap_accounts():
    """正式環境不植入任何預設帳密（資安審查 S6）。
    - DEMO_SEED=true：本機開發用，植入 P001/R001/A001 示範帳號
    - ADMIN_PASSWORD 有值且尚無管理者：建立第一個管理者
    """
    if settings.DEMO_SEED:
        _seed_demo_if_empty()
    with db.get_conn() as conn:
        has_admin = conn.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone()
        has_any = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    if not has_admin and settings.ADMIN_PASSWORD:
        # .env 裡留著這組密碼，所以第一次登入就要換掉
        auth.create_user(settings.ADMIN_ACCOUNT, settings.ADMIN_PASSWORD, "admin",
                         created_by="bootstrap", must_change=True)
        logging.info(f"[bootstrap] 已建立管理者帳號 {settings.ADMIN_ACCOUNT}")
    elif not has_any:
        logging.warning("[bootstrap] 尚無任何帳號。請在 .env 設定 ADMIN_PASSWORD，"
                        "或本機開發時設定 DEMO_SEED=true。")


def _seed_demo_if_empty():
    with db.get_conn() as conn:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return
    auth.create_user("P001", "patient123", "patient", pseudonym="P001",
                     real_name="測試病患", age=58, gender="男",
                     cancer_type="口腔癌", diagnosis=["口腔癌", "化學治療中"],
                     medications=["Cisplatin", "5-Fluorouracil"],
                     education_level="general", created_by="demo_seed")
    auth.create_user("R001", "research123", "researcher", created_by="demo_seed")
    auth.create_user("A001", "admin123", "admin", created_by="demo_seed")
    db.add_message("P001", "patient", "我化療之後嘴巴一直破，很痛怎麼辦？", redflag_level="none")
    db.add_message("P001", "bot",
                   "口腔黏膜炎是化療常見副作用。建議每天用溫鹽水漱口4-6次，避免辛辣燙食，"
                   "保持嘴唇濕潤。嚴重疼痛時請告知護理師。",
                   rag_sources=["ONC-17 口腔黏膜炎"], answer_quality="grounded")
    logging.warning("[demo] 已植入示範帳號 P001/R001/A001（僅限本機，勿用於正式環境）")


def _audit(user: dict, event: str, patient_code: str | None = None, **payload):
    """記錄研究者/管理者對資料的存取。"""
    db.log_event(event, patient_code, payload, actor=user["account"])


# ── 認證 ──────────────────────────────────────────────────────────
@app.post("/login")
async def login(req: LoginRequest):
    try:
        result = auth.authenticate(req.account.strip(), req.password)
    except auth.LoginLocked:
        raise HTTPException(status_code=429,
                            detail=f"登入失敗次數過多，請 {settings.LOGIN_LOCK_MINUTES} 分鐘後再試，或聯絡管理者")
    except auth.AccountDisabled:
        raise HTTPException(status_code=403, detail="這個帳號已停用，請聯絡管理者")
    if not result:
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    return result


@app.post("/password")
async def change_password(req: PasswordChange, user: dict = Depends(session_user)):
    """本人更改密碼。回傳新的 token 給這個畫面繼續用；這個帳號在其他地方的登入都失效。"""
    try:
        token = auth.change_password(user, req.old_password, req.new_password)
    except auth.LoginLocked:
        raise HTTPException(status_code=429, detail=f"密碼輸入錯誤次數過多，請 {settings.LOGIN_LOCK_MINUTES} 分鐘後再試")
    except auth.AccountError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await manager.close_account(user["account"])
    return {"token": token}


@app.get("/")
async def serve_frontend():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return {"message": "AI 腫瘤衛教機器人 API"}


# ── 病患 ──────────────────────────────────────────────────────────
@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, user: dict = Depends(patient_user)):
    if binding.is_ended(user["patient_code"]):
        return ended_response(req.message, "web")
    return await process_message(user["patient_code"], req.message, channel="web")


@app.get("/staff-messages")
async def patient_inbox(after: int = Query(default=0, ge=0), user: dict = Depends(patient_user)):
    """研究人員傳給這位病患的訊息（網頁定時查詢）；取出即記為已讀。"""
    return staff_chat.inbox(user["patient_code"], after)


@app.get("/quiz/topics")
async def quiz_topics():
    return quiz.topics()


@app.get("/quiz/{onc_code}")
async def quiz_get(onc_code: str):
    q = quiz.get_questions(onc_code)
    if not q:
        raise HTTPException(status_code=404, detail="無此主題測驗")
    return q


@app.post("/quiz/{onc_code}")
async def quiz_submit(onc_code: str, req: QuizSubmit, user: dict = Depends(patient_user)):
    if binding.is_ended(user["patient_code"]):
        raise HTTPException(status_code=403, detail="您已結束參加這項研究")
    try:
        result = quiz.score(user["patient_code"], onc_code, req.answers, req.phase)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if result is None:
        raise HTTPException(status_code=404, detail="無此主題測驗")
    return result


# ── 研究者 / 管理者 ───────────────────────────────────────────────
@app.get("/sessions")
async def list_sessions(user: dict = Depends(staff_user)):
    _audit(user, "view_sessions")
    return db.list_sessions_summary()


@app.get("/history/{patient_code}")
async def get_history(patient_code: str, user: dict = Depends(staff_user)):
    check_patient_code(patient_code)
    _audit(user, "view_history", patient_code)
    return {"patient_code": patient_code, "messages": db.get_patient_messages(patient_code)}


@app.get("/stats/overview")
async def stats_overview(user: dict = Depends(staff_user)):
    if workbench.should_audit(user["account"], "stats"):
        _audit(user, "view_stats")
    return stats.cohort_overview()


@app.get("/stats/patient/{patient_code}")
async def stats_patient(patient_code: str, user: dict = Depends(staff_user)):
    check_patient_code(patient_code)
    _audit(user, "view_trends", patient_code)
    return stats.patient_trends(patient_code)


def _download(content: bytes, name: str, media: str) -> Response:
    return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/export/all.zip")
async def export_all(user: dict = Depends(staff_user)):
    """全部研究資料＋資料字典，一個壓縮檔。"""
    content, rows, left_out = await asyncio.to_thread(stats.export_zip)
    _audit(user, "export_csv", table="全部（zip）", rows=rows, excluded=left_out)
    return _download(content, f"research-data-{datetime.now(service_hours.TW):%Y%m%d-%H%M}.zip", "application/zip")


@app.get("/export/{table}.csv")
async def export_table(table: str, user: dict = Depends(staff_user)):
    try:
        text, rows, left_out = await asyncio.to_thread(stats.export_table, table)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    _audit(user, "export_csv", table=table, rows=rows, excluded=left_out)
    return _download(text.encode(stats.CSV_ENCODING), f"{table}.csv", "text/csv; charset=utf-8")


# ── 警示確認（護理端）──────────────────────────────────────────────
@app.get("/alerts")
async def list_alerts(status: str = Query(default="open", pattern="^(open|acked|all)$"),
                      user: dict = Depends(staff_user)):
    """未確認（或全部）警示，high 優先。overdue＝超過時限仍沒有人確認、也沒有人聯絡病患（時限見 config.ALERT_SLA_*）。"""
    _audit(user, "view_alerts", status=status)
    items = workbench.decorate(db.list_alerts(status))
    return {"status": status, "nurse_connections": manager.connection_count,
            "notify": staff_notify.status(), "items": items}


@app.post("/alerts/{alert_id}/ack")
async def ack_alert(alert_id: int, req: AlertAck = AlertAck(), user: dict = Depends(staff_user)):
    """確認警示（表示已有人處理）。只能確認一次，保留第一位確認者。緊急警示要附處理結果。"""
    closed = _staff_call(staff_chat.close, alert_id, user["account"], req.outcome, req.process_started, req.also)
    await manager.broadcast_event("UPDATED")          # 其他人開著的畫面也要馬上知道已有人處理
    return {"ok": True, "alert_id": alert_id, "ack_by": user["account"], "closed": closed}


def _staff_call(fn, *args):
    try:
        return fn(*args)
    except staff_chat.SendError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@app.post("/alerts/{alert_id}/call", status_code=201)
async def log_call(alert_id: int, req: CallLog, user: dict = Depends(staff_user)):
    """記錄一通電話的結果（接通、沒接、緊急聯絡人）。沒接不會結案。"""
    _staff_call(staff_chat.log_call, alert_id, req.result, user["account"])
    await manager.broadcast_event("UPDATED")
    return {"ok": True, "alert_id": alert_id}


@app.post("/alerts/{alert_id}/self-harm")
async def mark_self_harm(alert_id: int, user: dict = Depends(staff_user)):
    """研究人員看過內容後，把緊急警示標成「有傷害自己的想法」。"""
    _staff_call(staff_chat.mark_self_harm, alert_id, user["account"])
    await manager.broadcast_event("UPDATED")
    return {"ok": True, "alert_id": alert_id}


@app.get("/staff-templates")
async def staff_templates(user: dict = Depends(staff_user)):
    """傳訊息用的固定範本（backend/safety_text.py）：{情境: [[按鈕文字, 內容], …]}。"""
    return safety_text.STAFF_TEMPLATES


@app.post("/alerts/{alert_id}/reopen")
async def reopen_alert(alert_id: int, user: dict = Depends(staff_user)):
    """按錯「已處理好了」時復原：原來的等級、時限與打電話提醒都恢復。誰結案、誰復原都留在操作紀錄。"""
    before = db.reopen_alert(alert_id)
    if before is None:
        raise HTTPException(status_code=404, detail="無此警示")
    if not before["ack_at"]:
        raise HTTPException(status_code=409, detail="此警示本來就在要處理的清單")
    _audit(user, "reopen_alert", before["patient_code"], alert_id=alert_id,
           ack_by=before["ack_by"], ack_at=before["ack_at"], outcome=before["outcome"])
    await manager.broadcast_event("UPDATED")
    return {"ok": True, "alert_id": alert_id}


@app.post("/alerts/{alert_id}/message", status_code=201)
async def message_patient(alert_id: int, req: StaffMessage, user: dict = Depends(staff_user)):
    """從後台傳訊息給這筆警示的病患。via＝line（LINE 已接收）或 web（等病患登入網頁）。"""
    try:
        return await staff_chat.send(alert_id, req.text, user["account"])
    except staff_chat.SendError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


# ── 研究工作台：回覆狀況 ──────────────────────────────────────────
@app.get("/home")
async def staff_home(user: dict = Depends(staff_user)):
    """工作台首頁：現在要處理什麼、最近的訊息、近 7 天的圖。"""
    if workbench.should_audit(user["account"], "home"):
        _audit(user, "view_replies", None, view="home")
    return await asyncio.to_thread(workbench.home) | {"notify": staff_notify.status(), "ai": ai_status.status(),
                                                      "config_changes": config_version.status()["changes"]}


@app.get("/replies")
async def list_replies(view: str = Query(default="todo", pattern=f"^({'|'.join(workbench.VIEWS)}|spot)$"),
                       patient: str | None = None, q: str = Query(default="", max_length=100),
                       before: int | None = None, limit: int = Query(default=50, ge=1, le=200),
                       user: dict = Depends(staff_user)):
    """所有病人的提問與系統回覆；view=todo 只列需要處理的（緊急與等最久的在前）。"""
    if patient:
        check_patient_code(patient)
    if workbench.should_audit(user["account"], view, patient, q, before):
        _audit(user, "view_replies", patient, view=view, q=q, before=before)
    return {**workbench.listing(view, patient, q, before, limit), "notify": staff_notify.status(), "ai": ai_status.status()}


@app.get("/replies/{message_id}")
async def get_reply(message_id: int, user: dict = Depends(staff_user)):
    item = workbench.get(message_id)
    if item is None:
        raise HTTPException(status_code=404, detail="無此提問")
    if workbench.should_audit(user["account"], "message", item["patient_code"]):
        _audit(user, "view_replies", item["patient_code"], view="message")
    return item


@app.get("/replies/{message_id}/leaflets")
async def reply_leaflets(message_id: int, user: dict = Depends(staff_user)):
    """這則回答引用的單張全文（只能看），核對內容時對照用。盡量給回答當時的版本。"""
    item = workbench.get(message_id)
    if item is None:
        raise HTTPException(status_code=404, detail="無此提問")
    if workbench.should_audit(user["account"], "leaflets", message_id):
        _audit(user, "view_leaflet_text", item["patient_code"], message_id=message_id)
    return {"items": await asyncio.to_thread(workbench.leaflets_for, item)}


@app.post("/replies/{message_id}/review")
async def review_reply(message_id: int, req: ReplyReview, user: dict = Depends(staff_user)):
    """核對系統回覆：ok＝沒問題；issue＝有問題，開一筆待處理以便傳訊息給病人更正。"""
    try:
        item = workbench.review(message_id, req.verdict, req.note, user["account"], req.seen)
    except workbench.Conflict:
        raise HTTPException(status_code=409, detail="這則剛才已由其他人核對")
    if item is None:
        raise HTTPException(status_code=404, detail="無此提問")
    await manager.broadcast_event("UPDATED")
    return item


# ── 活動 LOG ──────────────────────────────────────────────────────
@app.get("/logs/patient/{patient_code}")
async def patient_log(patient_code: str, user: dict = Depends(staff_user)):
    """一位病患的完整活動時間軸（含誰看過他的資料）。查看本身也會被記錄。"""
    check_patient_code(patient_code)
    _audit(user, "view_activity_log", patient_code)
    return {"patient_code": patient_code, "items": activity.patient_activity(patient_code)}


@app.get("/logs/staff")
async def staff_log(account: str | None = None, user: dict = Depends(admin_user)):
    """研究者/管理者的操作紀錄，限管理者。"""
    _audit(user, "view_staff_audit", account=account)
    return {"account": account, "items": activity.staff_audit(account)}


# ── 管理者：病患與 LINE 通行碼 ────────────────────────────────────
def _patient_call(fn, *args):
    try:
        return fn(*args)
    except binding.ParticipationError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except LookupError:
        raise HTTPException(status_code=404, detail="查無此病患")


@app.get("/admin/patients")
async def admin_list_patients(user: dict = Depends(admin_user)):
    if workbench.should_audit(user["account"], "patients"):
        _audit(user, "view_patient_list")
    return binding.list_patients()


@app.post("/admin/patients", status_code=201)
async def admin_create_patient(req: PatientCreate, user: dict = Depends(admin_user)):
    """建立病患。平台不收真名：代號與真人的對照由研究團隊另外保管（資料最小化）。
    病患走 LINE，不需要網頁密碼，所以設一組隨機密碼。"""
    if not is_valid_patient_code(req.pseudonym):
        raise HTTPException(status_code=400, detail="代號格式需為 P 加 3–6 位數字，例如 P012")
    if binding.patient_exists(req.pseudonym):
        raise HTTPException(status_code=409, detail="此代號已存在")
    if req.department and not departments.exists(req.department):
        raise HTTPException(status_code=400, detail=f"未知的科別：{req.department}")
    auth.create_user(req.pseudonym, secrets.token_urlsafe(24), "patient",
                     pseudonym=req.pseudonym, created_by=user["account"],
                     cancer_type=req.cancer_type, age=req.age, gender=req.gender,
                     education_level=req.education_level,
                     department=req.department or settings.DEFAULT_DEPARTMENT,
                     enrolled_on=binding._today().isoformat(), is_test=req.is_test)
    return {"pseudonym": req.pseudonym, "department": req.department or settings.DEFAULT_DEPARTMENT}


@app.get("/departments")
async def list_departments(user: dict = Depends(staff_user)):
    """可用科別（knowledge/*/manifest.json），供建立病患時選擇。"""
    return [{"id": d.id, "name": d.name, "default": d.id == settings.DEFAULT_DEPARTMENT}
            for d in departments.load_all().values()]


@app.post("/admin/patients/{patient_code}/binding-code")
async def admin_issue_code(patient_code: str, user: dict = Depends(admin_user)):
    """發一組一次性通行碼。明碼只在這次回應出現，資料庫只存雜湊。"""
    check_patient_code(patient_code)
    return _patient_call(binding.issue_code, patient_code, user["account"])


@app.delete("/admin/patients/{patient_code}/binding")
async def admin_unbind(patient_code: str, reason: str = Query(default="other", pattern=f"^({'|'.join(binding.UNBIND_REASONS)})$"),
                       user: dict = Depends(admin_user)):
    """解除綁定。reason=wrong_person（綁錯人）時，那段期間的訊息不納入分析，也不再給 AI 看。"""
    check_patient_code(patient_code)
    if not binding.unbind(patient_code, user["account"], reason):
        raise HTTPException(status_code=404, detail="此病患目前沒有綁定 LINE")
    return {"unbound": patient_code}


@app.patch("/admin/patients/{patient_code}")
async def admin_update_patient(patient_code: str, req: PatientUpdate, user: dict = Depends(admin_user)):
    """更正年齡、性別、說明方式、加入日期，或標示為測試用。年齡與說明方式會影響 AI 怎麼回答。"""
    check_patient_code(patient_code)
    _patient_call(binding.update_patient, patient_code, req.model_dump(exclude_unset=True, mode="json"), user["account"])
    return {"updated": patient_code}


@app.get("/admin/patients/{patient_code}/end")
async def admin_end_preview(patient_code: str, user: dict = Depends(admin_user)):
    """結束參加前先看：這位病人還有哪些警示沒處理。"""
    check_patient_code(patient_code)
    if workbench.should_audit(user["account"], "end", patient_code):
        _audit(user, "view_alerts", patient_code)
    return {"alerts": binding.open_alerts(patient_code)}


@app.post("/admin/patients/{patient_code}/end")
async def admin_end_participation(patient_code: str, req: ParticipationEnd, user: dict = Depends(admin_user)):
    """登錄完成或退出：解除 LINE、作廢通行碼，傳一則感謝訊息。還有緊急警示時要先確認。
    goodbye：sent 已傳｜failed 沒送到｜none 沒有綁定 LINE。"""
    check_patient_code(patient_code)
    contact = departments.get(_dept_of(patient_code)).emergency_contact or settings.EMERGENCY_CONTACT
    blocked = binding.is_blocked(binding.line_for_patient(patient_code) or "")      # 解除綁定以後就查不到了
    line_user = _patient_call(binding.end_participation, patient_code, req.status, req.ended_on, req.exclude_data,
                              user["account"], req.confirm_urgent)
    sent = "none"
    if line_user and blocked:
        sent = "failed"            # LINE 對封鎖的帳號仍回成功，傳了病人也收不到
    elif line_user:
        try:       # 不等太久：重試也送不到時，畫面會請研究人員改用電話告知
            error = await asyncio.wait_for(staff_notify.deliver_line(line_user, {"type": "text", "text": goodbye(contact)}), 15)
        except asyncio.TimeoutError:
            error = "等太久沒有回應"
        sent = "failed" if error else "sent"
    db.log_event("goodbye_sent" if sent == "sent" else "goodbye_not_sent", patient_code, {"result": sent}, actor=user["account"])
    await manager.broadcast_event("UPDATED")
    return {"ended": patient_code, "goodbye": sent}


@app.delete("/admin/patients/{patient_code}/end")
async def admin_undo_end(patient_code: str, user: dict = Depends(admin_user)):
    """按錯時復原參加。LINE 要重新發通行碼才能再用。"""
    check_patient_code(patient_code)
    _patient_call(binding.undo_end, patient_code, user["account"])
    return {"reopened": patient_code}


# ── 管理者：研究人員帳號 ──────────────────────────────────────────
async def _account_call(fn, *args, close: str | None = None):
    """close：帳號狀態改變後，立刻關掉這個人開著的即時連線（登入本身由 token_version 擋下）。"""
    try:
        out = fn(*args)
    except auth.AccountError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except LookupError:
        raise HTTPException(status_code=404, detail="沒有這個研究人員帳號")
    if close:
        await manager.close_account(close)
    return out or {"ok": True}


@app.get("/admin/users")
async def admin_list_users(user: dict = Depends(admin_user)):
    return auth.list_staff()


@app.post("/admin/users", status_code=201)
async def admin_create_user(req: StaffCreate, user: dict = Depends(admin_user)):
    """回傳的一次性密碼只出現這一次；本人第一次登入就要換掉。"""
    return await _account_call(auth.create_staff, req.account, req.role, user["account"])


@app.post("/admin/users/{account}/reset")
async def admin_reset_user(account: str, user: dict = Depends(admin_user)):
    return await _account_call(auth.reset_password, account, user["account"], close=account)


@app.post("/admin/users/{account}/disable")
async def admin_disable_user(account: str, user: dict = Depends(admin_user)):
    return await _account_call(auth.set_disabled, account, True, user["account"], close=account)


@app.post("/admin/users/{account}/enable")
async def admin_enable_user(account: str, user: dict = Depends(admin_user)):
    return await _account_call(auth.set_disabled, account, False, user["account"])


@app.post("/admin/users/{account}/role")
async def admin_change_role(account: str, req: RoleChange, user: dict = Depends(admin_user)):
    return await _account_call(auth.set_role, account, req.role, user["account"], close=account)


# ── 管理者：收案前檢查與版本紀錄 ──────────────────────────────────
@app.get("/admin/preflight")
async def admin_preflight(user: dict = Depends(admin_user)):
    return await asyncio.to_thread(lambda: preflight.run(_chunk_counts(settings.DEFAULT_DEPARTMENT)))


@app.post("/admin/preflight/live-test")
async def admin_live_test(user: dict = Depends(admin_user)):
    """實際問 AI 一題（會產生很少的費用），只在管理者按按鈕時執行。"""
    try:
        return await asyncio.to_thread(preflight.live_test, user["account"])
    except preflight.NotReady as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.post("/admin/preflight/tick")
async def admin_preflight_tick(req: PreflightTick, user: dict = Depends(admin_user)):
    try:
        preflight.tick(req.key, req.done, user["account"])
    except LookupError:
        raise HTTPException(status_code=404, detail="沒有這個檢查項目")
    return {"ok": True}


@app.post("/admin/preflight/baseline")
async def admin_set_baseline(user: dict = Depends(admin_user)):
    """記住目前版本（開始收案）。之後的設定不同時，首頁會提醒。"""
    if await asyncio.to_thread(config_version.set_baseline, user["account"]) is None:
        raise HTTPException(status_code=500, detail="無法記錄目前版本，詳細原因在主機的紀錄裡")
    return config_version.status()


# ── 管理者：緊急警示的通知對象 ────────────────────────────────────
@app.get("/admin/notify")
async def admin_notify(user: dict = Depends(admin_user)):
    return {"line_ready": staff_notify.line_ready(), "email_ready": staff_notify.email_ready(),
            "contacts": staff_notify.list_contacts()}


@app.post("/admin/notify/contacts", status_code=201)
async def admin_add_contact(req: StaffContactCreate, user: dict = Depends(admin_user)):
    try:
        return staff_notify.add_contact(req.label, req.channel, req.address, user["account"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/admin/notify/contacts/{contact_id}")
async def admin_remove_contact(contact_id: int, user: dict = Depends(admin_user)):
    if not staff_notify.remove_contact(contact_id, user["account"]):
        raise HTTPException(status_code=404, detail="無此通知對象")
    return {"removed": contact_id}


@app.post("/admin/notify/test")
async def admin_test_notify(user: dict = Depends(admin_user)):
    """傳一則測試訊息給所有通知對象，回傳每一位的結果。"""
    return {"results": await staff_notify.send_test(user["account"])}


# ── 管理者：假日與自殺防治窗口 ────────────────────────────────────
@app.get("/admin/settings")
async def admin_settings(user: dict = Depends(admin_user)):
    return {"holidays": db.get_setting("holidays", []), "self_harm_contact": db.get_setting("self_harm_contact", "")}


@app.post("/admin/settings")
async def admin_save_settings(req: StaffSettings, user: dict = Depends(admin_user)):
    changed = {}
    if req.holidays is not None:
        try:
            changed["holidays"] = service_hours.parse_holidays(req.holidays)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if req.self_harm_contact is not None:
        changed["self_harm_contact"] = " ".join(req.self_harm_contact.split())
    for key, value in changed.items():
        if value != db.get_setting(key):
            db.set_setting(key, value, user["account"])
            _audit(user, "settings_updated", key=key)
    await manager.broadcast_event("UPDATED")
    return await admin_settings(user)


# ── 管理者：單張管理（上傳 → 預覽 → 上架／停用／退回）─────────────
def _leaflet_call(fn, *args, **kwargs):
    """leaflets 模組的錯誤轉成 HTTP 狀態碼：可修正的問題 400、找不到 404。"""
    try:
        return fn(*args, **kwargs)
    except leaflets.LeafletError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


def _leaflet_change(fn, *args):
    """上架、停用、退回：完成後記下新的版本組合（config_version）。"""
    out = _leaflet_call(fn, *args)
    config_version.record()
    return out


def _chunk_counts(dept: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    if retriever.collection.count():
        for m in retriever.collection.get(where={"dept": dept}, include=["metadatas"])["metadatas"]:
            counts[m.get("code", "")] = counts.get(m.get("code", ""), 0) + 1
    return counts


@app.get("/admin/leaflets")
async def admin_list_leaflets(dept: str = Query(default=None), user: dict = Depends(admin_user)):
    dept = dept or settings.DEFAULT_DEPARTMENT
    return {"dept": dept, "items": _leaflet_call(leaflets.list_leaflets, dept, _chunk_counts(dept)),
            "drafts": _leaflet_call(leaflets.list_drafts, dept)}


@app.get("/admin/leaflets/{dept}/{code}/versions")
async def admin_leaflet_versions(dept: str, code: str, user: dict = Depends(admin_user)):
    item = next((x for x in _leaflet_call(leaflets.list_leaflets, dept) if x["code"] == code.upper()), None)
    return {"dept": dept, "code": code.upper(), "current": item,
            "versions": _leaflet_call(leaflets.versions, dept, code)}


@app.get("/admin/leaflets/{dept}/{code}/text")
async def admin_leaflet_text(dept: str, code: str, user: dict = Depends(admin_user)):
    """AI 實際讀到的單張內容（不含參考資料與測驗題）。"""
    docs = kb.full_docs(dept, code.upper()) if departments.exists(dept) else []
    if not docs:
        raise HTTPException(status_code=404, detail="這份單張目前沒有使用")
    return {"code": code.upper(), "doc_version": docs[0].get("doc_version", ""), "text": "\n\n".join(f"【{d['section']}】\n{d['content']}" for d in docs)}


@app.post("/admin/leaflets/drafts", status_code=201)
async def admin_upload_leaflet(req: LeafletUpload, user: dict = Depends(admin_user)):
    meta = req.model_dump(include={"code", "title", "topic", "category", "doc_version", "source"})
    return _leaflet_call(leaflets.create_draft, req.dept, req.filename, req.content_b64, meta, user["account"])


@app.get("/admin/leaflets/drafts/{version_id}")
async def admin_get_draft(version_id: int, user: dict = Depends(admin_user)):
    return _leaflet_call(leaflets.get_draft, version_id)


@app.put("/admin/leaflets/drafts/{version_id}")
async def admin_update_draft(version_id: int, req: LeafletDraftUpdate, user: dict = Depends(admin_user)):
    meta = {k: v for k, v in req.model_dump(exclude={"body", "reviewed"}).items() if v is not None}
    return _leaflet_call(leaflets.update_draft, version_id, meta, req.body, req.reviewed)


@app.delete("/admin/leaflets/drafts/{version_id}")
async def admin_discard_draft(version_id: int, user: dict = Depends(admin_user)):
    _leaflet_call(leaflets.discard_draft, version_id, user["account"])
    return {"discarded": version_id}


@app.post("/admin/leaflets/drafts/{version_id}/publish")
async def admin_publish_leaflet(version_id: int, req: LeafletAction, user: dict = Depends(admin_user)):
    """上架並同步向量索引（約數秒）：下一則病人提問就用新版。"""
    import asyncio
    return await asyncio.to_thread(_leaflet_change, leaflets.publish, version_id, user["account"],
                                   req.reviewed, req.note)


@app.post("/admin/leaflets/{dept}/{code}/retire")
async def admin_retire_leaflet(dept: str, code: str, req: LeafletAction, user: dict = Depends(admin_user)):
    import asyncio
    return await asyncio.to_thread(_leaflet_change, leaflets.retire, dept, code, user["account"], req.note)


@app.post("/admin/leaflets/{dept}/{code}/restore")
async def admin_restore_leaflet(dept: str, code: str, req: LeafletAction, user: dict = Depends(admin_user)):
    import asyncio
    return await asyncio.to_thread(_leaflet_change, leaflets.restore, dept, code, req.version_id,
                                   user["account"], req.note)


@app.get("/admin/leaflets/versions/{version_id}/original")
async def admin_leaflet_original(version_id: int, user: dict = Depends(admin_user)):
    path, name = _leaflet_call(leaflets.original_file, version_id)
    return FileResponse(path, filename=name)


# ── LINE webhook（病患端）─────────────────────────────────────────
@app.post("/line/webhook")
async def line_webhook(request: Request, background: BackgroundTasks):
    """立刻回 200，事件交給背景處理（LINE 要求快速回應，LLM 回答則可能要數十秒）。"""
    if not line_bot.enabled():
        raise HTTPException(status_code=404)     # 未設定 LINE 金鑰時當作不存在
    body = await request.body()
    if not line_bot.verify_signature(body, request.headers.get("X-Line-Signature", "")):
        raise HTTPException(status_code=400, detail="invalid signature")
    try:
        events = json.loads(body).get("events", [])
    except (json.JSONDecodeError, AttributeError):
        raise HTTPException(status_code=400, detail="invalid body")
    for event in events:
        event_id = event.get("webhookEventId")
        if event_id and not line_bot.first_seen(event_id):
            continue                              # LINE 重送的事件，已處理過
        background.add_task(line_bot.handle_event, event)
    return {"status": "ok"}


@app.post("/ws/ticket")
async def ws_ticket(user: dict = Depends(staff_user)):
    """取得 60 秒有效的 WebSocket 連線票券（網址裡只放票券，不放登入 token）。"""
    return {"ticket": auth.make_ws_ticket(user)}


@app.websocket("/ws/nurse")
async def nurse_websocket(websocket: WebSocket, ticket: str = Query(default="")):
    # 瀏覽器的 WebSocket 不能帶自訂 header → 用 ?ticket= 短效票券驗證（資安審查 S2；2026-11 同儕審查）
    staff = staff_from_ws_ticket(ticket)
    if staff is None:
        await websocket.close(code=1008)
        return
    await manager.connect(websocket, staff)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


@app.get("/health")
async def health():
    return {"status": "ok", "rag_chunks": retriever.collection.count(),
            "nurse_connections": manager.connection_count}
