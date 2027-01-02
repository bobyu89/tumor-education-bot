"""
「病患說了一句話」的完整處理流程。網頁 /chat 與 LINE webhook 共用同一個入口 process_message()。

流程：
  ① 紅旗瞬間篩檢（redflag.screen）—— 不進 RAG/LLM，毫秒級
     HIGH → 立刻推播 + 立刻回固定安全文字 + 落庫 → return
     研究人員傳過訊息、正在等回覆 → 這句話當成回覆（staff_chat），回固定文字 → return
  ② 症狀結構化追問（assessment）—— 進行中則推進；偵測到新症狀則開始
     整則訊息就是問候、道謝、「使用說明」、「找研究人員」等 → 固定文字（fixed_reply），不經 AI
  ③ 一般 RAG 問答：品質前置 → LLM → 品質標記 → 落庫

channel 決定給病患的求助指引：
  web  —— 住院病患在病房用網頁，可以按呼叫鈴
  line —— 化療後居家病患，沒有呼叫鈴；指引改為撥打電話，且不承諾「護理師會回覆」，
          因為系統無法保證當下有人在看警示

警示紀錄（alerts 表）據實記錄（2026-11 同儕審查 M2）：
  - notified_channels 只在 WebSocket「實際送達 ≥1 個在線護理端」時才寫 "websocket"；
  - high 另外在背景以 LINE／email 通知研究人員（staff_notify.py），送達後補記 "line"／"email"；
  - high / medium 都推播並落庫，護理端以 GET /alerts 看未確認清單、POST /alerts/{id}/ack 確認；
  - 知識庫外提問記為 level="info"（待處理問題），讓問題進入護理端清單，而不是石沉大海；
  - 病患端文字不宣稱「已通知」，見 safety_text.py。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import ai_status
import assessment
import db
import departments
import fixed_reply
import kb
import pii
import quality
import staff_chat
import staff_notify
from config import settings
from llm_client import LLMError, get_client
from models import ChatResponse, PatientProfile
from prompt import build_prompt, build_system_blocks
from rag import retriever
from redflag import screen as redflag_screen
from safety_text import (ai_unavailable, deflect_reply, emergency_reply, escalation_reply,
                         fixed_reply as fixed_text, help_text, painkiller_note, participation_ended, plain_text, staff_reply_ack)
from websocket_manager import manager

Channel = str   # "web" | "line"


def _contact(dept: str | None = None) -> str:
    """科別的緊急聯絡指引；科別設定未填時沿用 .env 的 EMERGENCY_CONTACT。"""
    return departments.get(dept).emergency_contact or settings.EMERGENCY_CONTACT


def _help_text(channel: Channel, dept: str | None = None) -> str:
    return help_text(channel, _contact(dept))


def _emergency_reply(channel: Channel, category: str = "other", dept: str | None = None, recorded: bool = True) -> str:
    return emergency_reply(channel, category, _contact(dept), departments.get(dept).safety_text, recorded)


def _dept_of(pid: str) -> str:
    """病患所屬科別；未設定或科別已不存在時用預設科別（並留紀錄，避免靜默套錯規則）。"""
    with db.get_conn() as conn:
        row = conn.execute("SELECT department FROM patients WHERE pseudonym=?", (pid,)).fetchone()
    dept = row["department"] if row else None
    if dept and departments.exists(dept):
        return dept
    if dept:
        logging.warning("[dept] 病患 %s 的科別 %s 不存在，改用預設科別 %s", pid, dept, settings.DEFAULT_DEPARTMENT)
    return settings.DEFAULT_DEPARTMENT


def _trigger(flag) -> str:
    """警示上顯示的觸發原因。台語換成華語才比對到的要註明，研究人員才不會在原文裡找不到這些字。"""
    return ("；".join(flag.matched_keywords) or f"vector:{flag.via}") + ("（台語換成華語後比對到）" if flag.converted else "")


async def _notify(payload: dict, pid: str, trigger: str, level: str, msg_id: int | None) -> int:
    """推播給在線護理端並落庫；HIGH 另在背景以 LINE／email 通知研究人員。
    notified_channels 依「實際送達」據實記錄。回傳 alert id。"""
    delivered = await manager.broadcast_alert(payload)
    channels = ["websocket"] if delivered else []
    alert_id = db.add_alert(pid, trigger, level, msg_id, notified_channels=channels, category=payload.get("category"))
    if level == "high":
        staff_notify.schedule(alert_id, pid)
    if not delivered and level == "high":
        # 沒有任何護理端在線：留下可稽核的紀錄（供每日檢視「無人即時看到的 HIGH」）
        db.log_event("alert_undelivered", pid, {"alert_id": alert_id, "level": level, "trigger": trigger})
    return alert_id


async def process_message(pid: str, text: str, channel: Channel = "web") -> ChatResponse:
    """處理一則病患訊息；系統回覆完成後，通知開著的工作台更新（網頁與 LINE 都一樣即時）。"""
    try:
        return await _process(pid, text, channel)
    finally:
        await manager.broadcast_event("REPLY_DONE", pid, channel)


async def _process(pid: str, text: str, channel: Channel) -> ChatResponse:
    db.ensure_session(pid)
    dept = _dept_of(pid)      # 決定紅旗設定、症狀評估、知識庫範圍與緊急電話

    # ① 紅旗瞬間篩檢（向量補充層會跑嵌入模型，丟到 thread 執行，不阻塞事件迴圈）
    flag = await asyncio.to_thread(redflag_screen, text, True, dept)
    pending = staff_chat.awaiting(pid)      # 要在存入這則訊息之前判斷
    msg_id = db.add_message(pid, "patient", text,
                            redflag_level=flag.severity,
                            redflag_terms=flag.matched_keywords, channel=channel)
    db.CURRENT_TURN.set((pid, msg_id))      # 之後存的機器人回覆都對應到這一則

    if pending:
        await staff_chat.on_reply(pending, pid)

    # 評估正在問次數，病患回「拉了8次」：交給評估判為緊急，才會留下嚴重度與次數（通知一樣會送出）
    state = None if pending else assessment.current(pid)
    counted = bool(state and flag.matched_keywords) and flag.category == "dehydration" and all(k[-1] in "次回趟遍" for k in flag.matched_keywords) \
        and assessment.is_high_count(state, text, dept)
    if flag.severity == "high" and not counted:
        await _notify({
            "type": "EMERGENCY_ALERT", "severity": "high",
            "patient_id": pid,                       # 只送假名代號，不送真名（資安審查 S2/S5）
            "channel": channel,
            "message": text,
            "keywords": flag.matched_keywords,
            "category": flag.category,
            "via": flag.via,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, pid, _trigger(flag), "high", msg_id)
        db.log_event("redflag_high", pid,
                     {"terms": flag.matched_keywords, "via": flag.via, "channel": channel,
                      "category": flag.category})
        reply = _emergency_reply(channel, flag.category, dept)
        db.add_message(pid, "bot", reply, answer_quality="redflag_shortcut")
        state = state or db.get_assessment_state(pid)
        if state:       # 已經請病患就醫，接著的「好，我現在去醫院」不可以再被當成評估的答案
            assessment.end(pid, state, "redflag")
        return _response(pid, reply, is_emergency=True, keywords=flag.matched_keywords)

    await manager.broadcast_event("NEW_MESSAGE", pid, channel)      # 緊急的已經另外推播，不讓它多等這一步

    # MEDIUM：推播（非緊急）＋進入未確認清單，不論之後走評估或衛教路徑都只記一次
    await _record_medium_alert(pid, flag, msg_id, channel, text)

    if pending:        # 病患在回覆研究人員，不是在問 AI，也不是在回答症狀評估
        await settle_assessment(pid, "staff_message")
        reply = staff_reply_ack(channel, _contact(dept))
        db.add_message(pid, "bot", reply, answer_quality="staff_reply_ack")
        return _response(pid, reply, keywords=flag.matched_keywords)

    # 整則訊息是不是固定用語；有任何不舒服的跡象就不算
    fixed = fixed_reply.match(text, _last_reply(pid)) if flag.severity == "none" else None

    # ② 症狀結構化追問
    asked = None                            # 剛才問過、沒有問出結果的症狀，不要馬上再問一次
    if state:
        ar = assessment.advance(pid, state, text, dept, off_topic=bool(fixed))
        if fixed in fixed_reply.TRIGGERS and ar.escalate:
            fixed_reply.record_request(pid, fixed, msg_id)      # 照樣先處理嚴重症狀，但想找真人也要留下來
        if ar.passed:
            asked = ar.symptom
        elif not ar.done:
            return _assess_reply(pid, ar, flag)
        elif ar.escalate:
            return await _escalate(pid, ar, msg_id, channel, dept)
        elif ar.educate and fixed not in fixed_reply.TRIGGERS:
            lead = assessment.score_lead(_sym_name(ar.symptom, dept), ar.score)
            return await _rag_answer(pid, _edu_query(ar, dept), flag, msg_id, channel, lead=lead,
                                     code=ar.doc_code, dept=dept, said=ar.question or "")
        elif not ar.educate:
            return _assess_reply(pid, ar, flag)          # 病患中止評估
    if fixed:
        return _fixed_reply(pid, fixed, msg_id, channel, dept)
    proto = assessment.detect_symptom(text, dept)
    if proto is not None and proto.key != asked:
        return _assess_reply(pid, assessment.start(pid, proto, text), flag)

    # ③ 一般 RAG 問答
    return await _rag_answer(pid, text, flag, msg_id, channel, dept=dept)


def _response(pid: str, reply: str, *, sources=None, is_emergency=False, keywords=None,
              quick_replies=None) -> ChatResponse:
    return ChatResponse(response=reply, sources=sources or [], is_emergency=is_emergency,
                        emergency_keywords=keywords or [], session_id=pid,
                        timestamp=datetime.now(), quick_replies=quick_replies or [])


def _last_reply(pid: str) -> dict | None:
    """系統上一則回覆（研究人員的訊息另外存，不在這裡）。"""
    with db.get_conn() as conn:
        row = conn.execute("SELECT content, model_id FROM messages WHERE patient_code=? AND role='bot' "
                           "ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    return dict(row) if row else None


def _fixed_reply(pid: str, kind: str, msg_id: int, channel: Channel, dept: str) -> ChatResponse:
    """問候、操作說明、想找真人、想退出：回固定文字，不經 AI。"""
    if kind in fixed_reply.TRIGGERS:
        fixed_reply.record_request(pid, kind, msg_id)
    reply = fixed_text(kind, channel, _contact(dept))
    db.add_message(pid, "bot", reply, answer_quality="fixed_reply")
    return _response(pid, reply, quick_replies=departments.get(dept).examples if kind == "help" else [])


def _assess_reply(pid: str, ar, flag) -> ChatResponse:
    db.add_message(pid, "bot", ar.reply, answer_quality="assessment")
    return _response(pid, ar.reply, keywords=flag.matched_keywords, quick_replies=ar.choices)


async def finish_silent() -> int:
    """定時檢查：病患說了 7 分以上，接著問次數或確認時就沒有再回答。滿 2 小時用已知的嚴重度完成評估並建立警示，
    研究人員才知道要關心。不再傳訊息給病患。回傳建立幾筆。"""
    with db.get_conn() as conn:
        waiting = [r["patient_code"] for r in conn.execute("SELECT patient_code FROM assessment_state ORDER BY patient_code")]
    made = 0
    for pid in waiting:
        state = db.get_assessment_state(pid)
        if state and assessment.is_expired(state) and assessment.severe_score(state) is not None:
            made += await settle_assessment(pid, "expired")
    return made


async def settle_assessment(pid: str, by: str) -> int:
    """不再問下去：已經知道 7 分以上就照樣建立警示，否則直接結束。回傳建立幾筆。"""
    state = db.get_assessment_state(pid)
    if not state:
        return 0
    if assessment.severe_score(state) is None:
        assessment.end(pid, state, by)
        return 0
    with db.get_conn() as conn:
        last = conn.execute("SELECT id, channel FROM messages WHERE patient_code=? AND role='patient' ORDER BY id DESC LIMIT 1",
                            (pid,)).fetchone()
    dept = _dept_of(pid)
    ar = assessment.finish(pid, state, dept)
    if not ar or not ar.escalate:
        return 0
    await _notify_symptom(pid, ar, last["id"] if last else None, last["channel"] if last else None, dept)
    return 1


async def _escalate(pid: str, ar, msg_id: int, channel: Channel, dept: str | None = None) -> ChatResponse:
    name = await _notify_symptom(pid, ar, msg_id, channel, dept)
    proto = assessment.get_protocol(ar.symptom, dept)
    field = assessment._fmt_field(proto, ar.extra) if proto else ""
    reply = escalation_reply(channel, name, ar.score, f"，{field}" if field else "", ar.escalate_level, _contact(dept))
    db.add_message(pid, "bot", reply, answer_quality="assessment_escalated")
    return _response(pid, reply, is_emergency=True, keywords=[name])


async def _notify_symptom(pid: str, ar, msg_id: int | None, channel: str | None, dept: str | None) -> str:
    """症狀評估達門檻：推播並建立警示。回傳症狀名稱。"""
    name = _sym_name(ar.symptom, dept)
    await _notify({
        "type": "SYMPTOM_ALERT", "severity": ar.escalate_level,
        "patient_id": pid, "channel": channel,
        "message": f"{name} 嚴重度 {ar.score}/10",
        "keywords": [name], "via": "assessment",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }, pid, f"{name} {ar.score}/10", ar.escalate_level, msg_id)
    return name


def _sym_name(key: str, dept: str | None = None) -> str:
    p = assessment.get_protocol(key, dept)
    return p.name if p else key


def _edu_query(ar, dept: str | None = None) -> str:
    """評估後衛教用的提問：症狀名（命中對應的單張）＋病患的原話。只用症狀名的話，
    「拉肚子可以喝牛奶嗎」問完嚴重度之後，就沒有人回答能不能喝牛奶了。"""
    return f"{_sym_name(ar.symptom, dept)}的自我照顧與注意事項" + (f"。{ar.question}" if ar.question else "")


async def _rag_answer(pid: str, query_text: str, flag, msg_id: int, channel: Channel,
                      *, lead: str = "", code: str | None = None, dept: str | None = None,
                      said: str = "") -> ChatResponse:
    """知識庫 → 品質前置 → LLM → 品質標記 → 落庫。一般問答與評估後衛教共用。
    知識庫依 kb.mode_for(dept)：rag = 檢索相關段落；cag = 本科全部單張（固定前段由 Claude 快取）。
    code：限制在單一衛教單張（評估後衛教用，症狀→單張對應是確定的，不該靠語意猜）。
    dept：只用病患所屬科別的單張。
    said：病患自己說的話。query_text 是系統組的提問時要給，警示才看得到原話。"""
    profile = load_profile(pid)
    cag = kb.mode_for(dept) == "cag"
    if cag:
        rag_docs = await asyncio.to_thread(kb.full_docs, dept, code)
    else:
        rag_docs = await asyncio.to_thread(retriever.query, query_text, code_filter=code, dept=dept)
    sources = [d["source"] for d in rag_docs]

    if not quality.pre_check(rag_docs):
        reply = deflect_reply(channel, _contact(dept))
        db.add_message(pid, "bot", reply, rag_sources=[], answer_quality="deflected_no_source")
        # 知識庫外提問進入護理端待處理清單（level=info，不推播、不承諾回覆）
        db.add_alert(pid, f"知識庫外提問：{(said or query_text)[:40]}", "info", msg_id, notified_channels=[])
        return _response(pid, reply, keywords=flag.matched_keywords)

    if channel == "line":
        _show_waiting(pid)
    if cag:
        system_prompt = build_system_blocks(profile, rag_docs, channel=channel, emergency_contact=_contact(dept))
    else:
        system_prompt = build_prompt(profile, rag_docs, channel=channel, emergency_contact=_contact(dept))
    history = db.get_history(pid, limit=12)
    # 病患這則訊息在流程開頭已落庫，會出現在 history 最後；query_text 又會再送一次 → 去重，避免重複
    if history and history[-1]["role"] == "patient" and history[-1]["content"] == query_text:
        history = history[:-1]
    # 個資遮蔽：病患說的話離開主機前先遮掉電話、身分證號等（pii.py）；本機資料庫仍保留原文
    llm_query, masked = pii.mask(query_text)
    history = [{**m, "content": pii.scrub(m["content"])} if m["role"] == "patient" else m for m in history]
    if masked:
        db.log_event("pii_masked", pid, {"types": masked, "message_id": msg_id})   # 只記類別，不記內容
    model_id = settings.PRIMARY_MODEL

    try:
        result = await asyncio.to_thread(
            get_client().generate, system_prompt, history, llm_query, model_id
        )
    except LLMError as e:
        logging.error(f"[LLM Error] {e}")
        ai_status.failed(str(e))              # 連續失敗時通知研究人員，不然只有病患知道
        reply = lead + ai_unavailable(channel, _contact(dept))
        db.add_message(pid, "bot", reply, rag_sources=sources, model_id=model_id,
                       provider=settings.LLM_PROVIDER, answer_quality="llm_error")
        return _response(pid, reply, keywords=flag.matched_keywords)
    ai_status.succeeded()

    if result.refused or not result.text.strip():
        label = "llm_refusal"
        used = rag_docs
    else:
        known = await asyncio.to_thread(retriever.known_codes)
        label = quality.classify(result.text, rag_docs, known)
        used = rag_docs
        if cag:
            # CAG 提供了整科單張：來源與版本只記回答實際引用的單張，不然每則都列出全科單張
            cited = quality.cited_codes(result.text, known)
            used = [d for d in rag_docs if d["code"] in cited]
            sources = list(dict.fromkeys(d["source"] for d in used))
    versions = {d["code"]: d.get("doc_version", "") for d in used if d.get("code")}
    if label == "llm_emergency":
        # 第二道防線：紅旗規則漏接、模型判斷是急症。處理方式與規則命中相同：固定文字＋HIGH 警示
        reply = _emergency_reply(channel, "other", dept)
        db.add_message(pid, "bot", reply, rag_sources=[],
                       model_id=result.model_id, provider=result.provider,
                       prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                       cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens,
                       answer_quality=label)
        await _notify({
            "type": "EMERGENCY_ALERT", "severity": "high",
            "patient_id": pid, "channel": channel, "message": said or query_text,
            "keywords": [], "category": "other", "via": "llm",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, pid, f"模型判斷急症：{(said or query_text)[:40]}", "high", msg_id)
        db.log_event("redflag_high", pid, {"terms": [], "via": "llm", "channel": channel, "category": "other"})
        return _response(pid, reply, is_emergency=True)
    if label in ("llm_refusal", "deflected_unanswerable"):
        # 模型拒答、回傳空白，或依規則表示「資料無法回答」：不顯示模型的文字，
        # 改回固定轉介文字，並把問題放進護理端待處理清單
        reply = deflect_reply(channel, _contact(dept))
        db.add_message(pid, "bot", lead + reply, rag_sources=sources,
                       model_id=result.model_id, provider=result.provider,
                       prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                       cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens,
                       refusal_category=result.refusal_category,
                       answer_quality=label, rag_doc_versions=versions)
        db.add_alert(pid, f"衛教資料無法回答：{(said or query_text)[:40]}", "info", msg_id, notified_channels=[])
        # 固定轉介文字不是依單張回答，不顯示來源（檢索結果仍記在 messages 供分析）
        return _response(pid, lead + reply, sources=[], keywords=flag.matched_keywords)

    if lead:
        lead += assessment.ADVICE_LEAD
    # 先整理成純文字再存檔：存的內容與病患在 LINE、網頁上讀到的相同
    text = plain_text(result.text, {d["code"]: d["source"] for d in rag_docs if d.get("code")})
    reply = text + painkiller_note(text, channel, _contact(dept))
    db.add_message(pid, "bot", lead + reply, rag_sources=sources,
                   model_id=result.model_id, provider=result.provider,
                   prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                   cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens,
                   answer_quality=label, rag_doc_versions=versions)
    return _response(pid, lead + reply, sources=sources, keywords=flag.matched_keywords)


def ended_response(text: str, channel: Channel) -> ChatResponse:
    """已結束參加的人傳來的話：不存檔、不通知、不送 AI，只回固定文字；像急症時先給就醫指引。"""
    flag = redflag_screen(text, use_vector=False)
    urgent = flag.severity == "high"
    emergency = _emergency_reply(channel, flag.category, recorded=False) if urgent else ""
    return _response("", participation_ended(_contact(), emergency), is_emergency=urgent)


def _show_waiting(pid: str) -> None:
    """LINE 顯示「輸入中」的動畫，讓病患知道系統正在查。在背景傳送，失敗也不影響回答。"""
    import line_bot                          # 延遲載入：line_bot 也要用本模組
    if line_bot.enabled():
        staff_notify.run_in_background(line_bot.show_waiting(pid))


async def _record_medium_alert(pid: str, flag, msg_id: int, channel: Channel, text: str):
    """MEDIUM 紅旗：推播（非緊急）並落庫，進入護理端未確認清單。v1 只落庫、不通知任何人。"""
    if flag.severity != "medium":
        return
    await _notify({
        "type": "MEDIUM_FLAG", "severity": "medium",
        "patient_id": pid, "channel": channel, "message": text,
        "keywords": flag.matched_keywords, "category": flag.category, "via": flag.via,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }, pid, _trigger(flag), "medium", msg_id)


def load_profile(patient_code: str) -> PatientProfile | None:
    """組 prompt 用的病患資料。刻意不讀 real_name：真名不該送進第三方 LLM（資安審查 S5）。"""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT pseudonym, age, cancer_type, diagnosis, medications, education_level, department "
            "FROM patients WHERE pseudonym=?", (patient_code,)
        ).fetchone()
    if not row:
        return None
    return PatientProfile(
        patient_id=row["pseudonym"],
        age=row["age"],
        diagnosis=json.loads(row["diagnosis"] or "[]"),
        medications=json.loads(row["medications"] or "[]"),
        education_level=row["education_level"] or "general",
        department=row["department"],
    )
