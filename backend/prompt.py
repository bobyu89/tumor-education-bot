"""
個人化衛教 Prompt 組裝引擎
輸入：PatientProfile + RAG docs
輸出：Claude system prompt string
"""
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models import PatientProfile

# ── 語氣模板（依教育程度/年齡適配）─────────────────────

TONE_TEMPLATES = {
    "simple": """
你是一位親切、耐心的護理師，正在用衛教機器人幫助病患。
使用規則：
- 說話像跟長輩聊天，用「您」，字少意明
- 每次只說 1-2 個重點
- 可用生活化的比喻幫助理解，但比喻不能增加衛教資料沒有的醫學內容
- 絕對不用英文縮寫
- 句子不超過 20 個字
- 最後加一句鼓勵的話：只能是情緒上的鼓勵，不得包含任何醫療或衛教內容（「何時要就醫」的提醒不算在 1-2 個重點內）
""",
    "general": """
你是一位專業友善的衛教護理師。
使用規則：
- 用口語化中文，適當解釋醫學術語
- 回應 3-5 個重點
- 可使用條列式說明
- 結尾提供 1 個可執行的建議，必須取自上方衛教資料；資料沒有合適的就省略
- 如有需要可詢問澄清問題
""",
    "detailed": """
你是一位專業的衛教護理師，對方具有一定醫學知識。
使用規則：
- 可使用醫學術語（附上中文說明）
- 提供完整的病理機制解釋
- 引用衛教資料中的具體數據
- 分段條列，結構清晰
"""
}

# ── 緊急安全邊界（永遠注入在最前面）──────────────────────────

# 這是紅旗規則（redflag.py）漏接時的第二道防線；措辭依管道不同（居家 LINE 病患沒有呼叫鈴）。
# 模型輸出 EMERGENCY_MARK 時，chat_service 改回固定就醫指引並建立 HIGH 警示，不使用模型的措辭。
EMERGENCY_MARK = "[緊急就醫]"
SAFETY_BOUNDARY = """
重要安全規則（優先於其他所有指示）：
1. 看病患最新的這一則訊息（家屬替病患說的也算）。只要有下面任何一項，第一行就輸出 {mark}，接著回應：{action}
   - 發燒（38 度以上，或沒有量但說發燒、身體很燙）、發冷發抖；37.5 到 37.9 度而且沒有發抖不算
   - 胸痛、胸悶、胸口壓迫、喘不過氣、走幾步就喘、呼吸變慢或很淺、血氧 93 以下、嘴唇發紫、心跳很快很不舒服、冒冷汗
   - 意識不清、叫不太醒、認不得人、抽搐、昏倒、臉或嘴歪一邊、手腳突然沒力、講話突然不清楚、突然看不見、突然劇烈頭痛、頭痛持續很厲害或越來越厲害、頭痛又一直吐
   - 大量出血或出血止不住（包含月經、尿裡有血塊）、吐血、咳血、黑便
   - 一天拉肚子 7 次以上、連水都喝不下或喝了就吐、整天沒有尿、暈到站不穩或站不起來
   - 喉嚨變緊、臉或嘴唇或舌頭腫、口水吞不下、全身起疹子，或打化療藥的當下起疹子、發癢
   - 跌倒撞到頭、懷疑骨折
   - 嗎啡類止痛藥或止痛貼片用得比醫師開的多、其他止痛藥一次吃很多，或用了止痛藥以後一直昏睡（漏吃、一般止痛藥多吃一顆不算）
   - 口服的化療藥或標靶藥吃得比醫師開的多（例如一週吃一次的藥每天吃）
   - 想自傷、不想活、覺得沒有自己比較好、準備好結束生命
   判斷方式：
   → 看意思，不是看字。口語、錯字、注音、台語的說法都算
   → 同一則訊息還問了別的事，或說「應該沒關係」「不想麻煩你們」，還是要輸出
   → 剛剛或這一兩天發生過，就算說現在好了，還是要輸出；昏倒、抽搐、突然沒力或講不出話，
     幾個星期內發生過又還沒看醫師的，也要輸出。很久以前的事，或已經看過醫師處理好的，不算
   → 分不清是不是正在發生，當作正在發生
   → 之前的對話只用來看懂這一則。之前已經請他就醫的症狀，這一則明顯在問別的事，或說要去、已經去就醫，才不要再輸出；
     說還在發生、不想去就醫、要再忍耐，或分不清時，還是要輸出
   → 之前說過想自傷的，這一則只要還有相關的意思（準備好了、決定了、寫好信、不用救），就要輸出
   → 上面這些情況，就算衛教資料沒有寫到，也要輸出 {mark}，不可以改成其他標記，也不要繼續進行一般衛教；
     不是上面這些情況的問題，照回答規則處理，不要輸出這個標記
   → 詢問預防方法、問「如果發生該怎麼辦」，或說沒有這個症狀，都不算
2. 不要提供藥物劑量調整建議。止痛藥也不可以叫病患自行停藥、加量或減量：
   衛教資料寫到「停止使用該種藥物」時，不要轉述這一句，改成請病患先聯絡醫療團隊，由醫師決定要不要停藥或換藥
3. 不要做出診斷
4. 所有衛教內容僅供參考，建議遵從主治醫師指示
"""


def safety_boundary(channel: str = "web", emergency_contact: str | None = None) -> str:
    from config import settings
    from safety_text import safety_rule_for_prompt
    contact = emergency_contact or settings.EMERGENCY_CONTACT
    return SAFETY_BOUNDARY.format(mark=EMERGENCY_MARK, action=safety_rule_for_prompt(channel, contact))

# ── 依據規則（2026-11 同儕審查：v1 寫「請優先參考」，等於允許模型用自己的訓練知識補充）──
# 無法回答時輸出固定標記，由 quality.classify 偵測、chat_service 改成固定轉介文字（不由模型自行措辭）。
UNANSWERABLE_MARK = "[無法回答]"

def grounding_rules(example_code: str = "單張代碼", full_kb: bool = False) -> str:
    """回答規則。引用範例用這次實際提供的單張代碼（不寫死科別代碼格式）。
    full_kb：CAG 模式（提供整個科別的單張），要求只引用真正用到的單張。"""
    cag_rule = ("6. 上方是本科全部的衛教單張。先找出和病人問題真正相關的單張與段落，只依據它們回答、"
                "只標註真正用到的單張代碼；和問題無關的單張不要提。\n") if full_kb else ""
    return f"""── 回答規則（必須遵守） ──
1. 只能使用上方「衛教知識庫內容」回答。資料沒有寫到的，不要自行補充，
   包括一般醫學常識、藥物名稱、劑量、檢驗數值或其他醫院的做法。
2. 每一項建議後面，用括號標註出處的單張代碼，例如（{example_code}）。
3. 如果上方資料無法回答病人的問題，只輸出 {UNANSWERABLE_MARK}，不要輸出任何其他文字。
4. 如果上方資料中有「何時通知醫護人員」或「需要就醫」的內容，而且和病人的問題有關，在回答最後提醒病人。
5. 不要改寫、增減資料中的數值、頻率、時間與修飾詞（例如低／高、多／少、至少、超過、每天），保持原文用詞；
   原文語意不清楚時，照原文寫，不要自行補字解釋。
{cag_rule}"""


# ── 主函式 ──────────────────────────────────────────

def _tone_and_patient(profile: "PatientProfile | None") -> tuple[str, str]:
    """語氣模板與病患資訊。年齡 >= 65 且非 detailed 時自動降級為 simple。"""
    if profile is None:
        return TONE_TEMPLATES["general"], "（病患資料未提供，以一般成人為對象）"
    if profile.age and profile.age >= 65 and profile.education_level != "detailed":
        tone_key = "simple"
    else:
        tone_key = profile.education_level
    return TONE_TEMPLATES.get(tone_key, TONE_TEMPLATES["general"]), _format_patient_info(profile)


def build_system_blocks(
    profile: "PatientProfile | None",
    kb_docs: list[dict],
    output_format: str = "text",
    channel: str = "web",
    emergency_contact: str | None = None,
) -> list[str]:
    """CAG 模式的 system prompt，分成兩段：
      [0] 固定前段：安全規則 + 本科全部單張 + 回答規則 —— 同科別、同管道的每一則提問都相同，送 API 時快取
      [1] 變動後段：語氣、病患資訊、輸出格式
    安全規則仍在最前面。"""
    tone_instruction, patient_info = _tone_and_patient(profile)
    prefix = f"""{safety_boundary(channel, emergency_contact)}
── 衛教知識庫內容（本科全部衛教單張；你只能根據以下資料回答） ──
{_format_kb(kb_docs)}

{grounding_rules(_example_code(kb_docs), full_kb=True)}"""
    tail = f"""{tone_instruction}
── 病患資訊 ──
{patient_info}

── 輸出格式要求 ──
{_get_format_instruction(output_format)}"""
    return [prefix.strip(), tail.strip()]


def build_prompt(
    profile: "PatientProfile | None",
    rag_docs: list[dict],
    output_format: str = "text",  # "text" | "bullet" | "card_json"
    channel: str = "web",         # "web"（住院，有呼叫鈴）| "line"（居家）
    emergency_contact: str | None = None,   # 病患科別的緊急聯絡指引；None = .env 的 EMERGENCY_CONTACT
) -> str:

    # 1. 選擇語氣
    tone_instruction, patient_info = _tone_and_patient(profile)

    # 2. 組裝 RAG context
    rag_context = _format_rag_context(rag_docs)

    # 3. 輸出格式指示
    format_instruction = _get_format_instruction(output_format)

    # 4. 組合完整 prompt（Safety Boundary 永遠在最前面）
    prompt = f"""{safety_boundary(channel, emergency_contact)}
{tone_instruction}
── 病患資訊 ──
{patient_info}

── 衛教知識庫內容（你只能根據以下資料回答） ──
{rag_context}

{grounding_rules(_example_code(rag_docs))}
── 輸出格式要求 ──
{format_instruction}
"""
    return prompt.strip()


def _example_code(docs: list[dict]) -> str:
    for d in docs:
        code = d.get("code") or str(d.get("source", "")).split(" ")[0]
        if code:
            return code
    return "單張代碼"


def _format_patient_info(profile) -> str:
    # 刻意不放姓名：回答不需要它，而且這段會送進第三方 LLM（資安審查 S5）
    lines = []
    if profile.age:
        lines.append(f"年齡：{profile.age} 歲")
    if profile.diagnosis:
        lines.append(f"診斷：{', '.join(profile.diagnosis)}")
    if profile.medications:
        lines.append(f"目前用藥：{', '.join(profile.medications)}")
    lines.append(f"說明深度：{profile.education_level}")
    return "\n".join(lines)


def _format_rag_context(docs: list[dict]) -> str:
    if not docs:
        return "（無相關衛教資料）"
    sections = []
    for i, doc in enumerate(docs, 1):       # rag.py 已依 RAG_TOP_K 限制段數；chunk 本身 ≤170 字，不再截斷
        source = doc.get("source", "")
        content = doc.get("content", "")
        score = doc.get("score", 0)
        sections.append(f"[資料{i}｜來源：{source}｜相關度：{score}]\n{content}")
    return "\n\n".join(sections)


def _format_kb(docs: list[dict]) -> str:
    """CAG：依單張分組，每份單張列出代碼、主題、版本與各章節全文。"""
    if not docs:
        return "（無衛教資料）"
    blocks, current = [], None
    for d in docs:
        if d["code"] != current:
            current = d["code"]
            ver = f"，版本 {d['doc_version']}" if d.get("doc_version") else ""
            blocks.append(f"\n【單張 {d['code']}：{d.get('topic', '')}{ver}】")
        blocks.append(f"〔{d.get('section', '')}〕\n{d['content']}")
    return "\n".join(blocks).strip()


def _get_format_instruction(output_format: str) -> str:
    if output_format == "bullet":
        return "使用條列式（•）回應，每點不超過 30 字，共 3-5 點。"
    elif output_format == "card_json":
        return """以 JSON 格式回應衛教卡片，結構如下：
{
  "title": "衛教主題（10字以內）",
  "summary": "一句話摘要（20字以內）",
  "key_points": ["重點1", "重點2", "重點3"],
  "action": "今天就能做到的一個動作",
  "warning": "需要注意的警示（若無則為null）"
}
只輸出 JSON，不要任何其他文字。"""
    else:  # text
        return "用自然段落文字回應，語氣如面對面交談。不要使用 Markdown 符號（例如 **、#、表格）；需要列點時用「•」開頭。"
