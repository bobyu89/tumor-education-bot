"""
給病患的固定安全回覆文字（確定性、不經 LLM）。

集中在這裡的原因：
  1. 後端（chat_service / quality / assessment / prompt）與 GitHub Pages 演示引擎共用同一份措辭
     （scripts/build_pages.py 會把 SAFETY_TEXT 匯出到 docs/demo_data.js）。
  2. 2026-11 同儕審查指出 v1 措辭有「不實承諾」：
       - LINE 回覆「系統已記錄並通知醫療團隊」，實際上沒有人在線時根本沒送出去；
       - 轉介文字「護理師會盡快回覆您」，系統裡卻沒有任何待回覆機制；
       - 對居家病患說「請按旁邊的呼叫鈴」。
     原則：**系統做不到的事，不對病患承諾。** LINE 一律聲明「不是 24 小時即時監看」。

本模組不 import 任何第三方套件（build_pages.py 需要在無後端相依套件的環境執行）。
聯絡方式由呼叫端傳入（settings.EMERGENCY_CONTACT），避免 import config。
"""
from __future__ import annotations

# 依紅旗類別的第一句（通用版）。各科別可在 knowledge/<科別>/manifest.json 的 safety_text 覆寫，
# 例如血液腫瘤科的發燒會引用單張 ONC-25。
CATEGORY_LEAD = {
    "fever": "發燒可能是感染的警訊，需要盡快就醫。",
    "bleeding": "出血的情形需要立即處理，請盡快就醫。",
    "cardiorespiratory": "胸痛、胸悶或呼吸困難需要立即處理。",
    "neuro": "這個狀況可能是神經方面的急症，需要立即處理。",
    "dehydration": "沒有尿、喝不下水或一直吐瀉，可能已經脫水，需要盡快就醫。",
    "allergy": "臉、嘴唇或喉嚨腫、全身起疹子，可能是嚴重過敏反應，需要立即處理。",
    "injury": "跌倒撞到頭或受傷需要盡快檢查。",
    "medication": "止痛藥用量過多可能有危險，需要立即處理。",
}
DEFAULT_LEAD = "這個狀況需要立即處理。"

# 自傷：同理 + 不讓病患獨自面對 + 24 小時專線（衛福部安心專線 1925）
SELF_HARM_LEAD = ("謝謝您願意告訴我，聽起來您現在真的很辛苦，您不是一個人。"
                  "如果您有傷害自己的想法，請現在就撥打 24 小時安心專線 1925，或撥 119；"
                  "也請讓身邊的家人或朋友知道您現在的感受。")

# AI 判斷為急症時不知道是哪一類，也可能是自傷：在一般緊急回覆後面多附這一句
SELF_HARM_LINE = "如果您有傷害自己的想法，也可以撥打 24 小時安心專線 1925。"

LINE_NOT_RECORDED = "這裡不是 24 小時有醫護人員即時監看，請不要等待這裡的回覆。"      # 還沒綁定或系統故障：沒有記錄、也沒有通知人
LINE_NOT_MONITORED = "這裡不是 24 小時有醫護人員即時監看，系統會記錄並提醒研究人員，但請不要等待這裡的回覆。"


def _web_action(contact: str) -> str:
    """網頁版可能在病房，也可能在家裡用，兩種都要寫。通知的對象是研究人員，不是護理站。"""
    return (f"住院中請立刻按呼叫鈴讓護理師知道；不在醫院時，{contact}。\n"
            "系統會記錄並提醒研究人員，但不一定有人立刻看到，請不要等待這裡的回覆。")


def emergency_reply(channel: str, category: str, contact: str, overrides: dict | None = None,
                    recorded: bool = True) -> str:
    """HIGH 紅旗的固定回覆。overrides：科別設定檔的 safety_text（依類別覆寫第一句；自傷不可覆寫）。"""
    if category == "self_harm":
        lead = SELF_HARM_LEAD
    else:
        lead = (overrides or {}).get(category) or CATEGORY_LEAD.get(category, DEFAULT_LEAD)
    if channel == "line":
        return f"{lead}\n{contact}。\n{LINE_NOT_MONITORED if recorded else LINE_NOT_RECORDED}"
    return f"{lead}\n{_web_action(contact)}"


def escalation_reply(channel: str, symptom_name: str, score, detail: str, level: str, contact: str) -> str:
    """症狀評估達門檻的回覆。level=high 時（CTCAE grade 3）明確建議就醫。"""
    head = f"您的「{symptom_name}」聽起來比較嚴重（嚴重度 {score}/10{detail}）。"
    if level == "high":
        head += "這個程度需要盡快就醫。"
    if channel == "line":
        return f"{head}\n{contact}。\n{LINE_NOT_MONITORED}"
    return f"{head}\n{_web_action(contact)}"


def deflect_reply(channel: str, contact: str) -> str:
    """知識庫沒有可用來源時的固定轉介（不經 LLM）。"""
    if channel == "line":
        return ("這個問題目前的衛教資料沒有涵蓋，我沒辦法回答。"
                "我會把問題記錄下來，研究人員會在服務時段查看，但這裡不會即時回覆；"
                f"建議您回診時也詢問醫護人員。如果身體不舒服或擔心，{contact}。")
    return ("這個問題目前的衛教資料沒有涵蓋，我沒辦法回答。"
            f"住院中請直接詢問您的護理師或按呼叫鈴；不在醫院時請回診詢問。如果身體不舒服或擔心，{contact}。")


def help_text(channel: str, contact: str) -> str:
    """系統錯誤時附加的求助指引。"""
    if channel == "line":
        return f"{contact}。"
    return "住院中請按呼叫鈴通知護理師；情況緊急請撥打 119。"


def safety_rule_for_prompt(channel: str, contact: str) -> str:
    """注入 LLM system prompt 的緊急處置指示（紅旗規則漏接時的第二道防線）。"""
    if channel == "line":
        action = f"「這個症狀需要立即處理，{contact}，請不要等待這裡的回覆」"
    else:
        action = "「這個症狀需要馬上讓護理師或醫師知道，請立刻按呼叫鈴或撥打 119」"
    return action


# ── 止痛藥（單張 NSG-13）──
# 單張原文寫出現副作用「應即時停止使用該種藥物，並告訴醫護人員」。單張不修改，但病患在家自行停藥可能
# 疼痛失控或出現戒斷，所以系統不轉述這一句，並在回答提到止痛藥時固定附上下面的說明（不靠模型記得）。
STOP_DRUG_PHRASE = "停止使用該種藥物"


def painkiller_note(reply: str, channel: str, contact: str) -> str:
    """回答提到止痛藥時要附加的固定說明；沒提到就回空字串。"""
    if "止痛" not in reply:
        return ""
    urgent = f"{contact}。" if channel == "line" else "請立刻按呼叫鈴或撥打 119。"
    return ("\n\n【止痛藥提醒】請不要自行停藥、加量或減量。覺得不舒服或懷疑是副作用時，請先聯絡醫療團隊，"
            f"由醫師決定要不要停藥或換藥。如果呼吸變慢、呼吸困難或叫不醒，{urgent}")


# ── 研究人員從後台傳的訊息（staff_chat.py）──
# 病患可點選的回覆；待處理提問（info）是單向回答，不需要按鈕
STAFF_QUICK_REPLIES = {
    "high": ["已經就醫", "正要去就醫", "還沒就醫", "已經好多了"],
    "medium": ["好多了", "跟之前差不多", "更不舒服了"],
    "self_harm": ["請打電話給我", "我身邊有人"],
}

# 研究人員傳訊息的固定範本（GET /staff-templates）：情境 → [(按鈕文字, 內容)]。由研究人員確認或修改後才送出，不經 AI
STAFF_TEMPLATES = {
    "high": [
        ("問現在的狀況", "您好，我是研究人員。系統顯示您剛才提到身體不舒服，請問現在狀況如何？是否已經就醫？"),
        ("請現在就醫", "您的狀況需要盡快就醫。請現在就到急診，或撥打 119。身邊有人的話，請他陪您一起去。"),
        ("正在聯絡醫療團隊", "我們正在協助聯絡您的醫療團隊。等待時如果更不舒服，請直接到急診或撥打 119，不要等。"),
    ],
    "self_harm": [
        ("關心，說會打電話", "您好，我是研究人員。謝謝您願意說出來，我很關心您。我會打電話給您，請留意來電。"
                     "您身邊現在有人陪著嗎？如果覺得撐不住，請隨時撥打 24 小時安心專線 1925。"),
        ("電話沒接到", "您好，我是研究人員。剛才打電話沒有聯絡上您，我很關心您，會再打給您。"
                  "如果覺得撐不住，請隨時撥打 24 小時安心專線 1925。"),
    ],
    "medium": [
        ("關心現在的狀況", "您好，我是研究人員。想關心您剛才提到的不舒服，現在有沒有好一點？"),
        ("建議提早回診", "您提到的不舒服如果一直沒有改善，建議您聯絡醫療團隊，提早回診，不用等到下次約診。"),
    ],
    "info": [
        ("請回診時詢問", "您好，我是研究人員。您剛才問的問題，要看您個人的狀況，請在回診時詢問您的醫師。"),
        ("單張裡的說明", "您好，我是研究人員。您剛才問的問題，衛教單張裡的說明如下：\n"),
    ],
    "review": [("補充說明", "您好，我是研究人員。關於您剛才問的問題，補充說明如下：\n")],
    "no_answer": [("說明沒有回覆到", "您好，我是研究人員。您剛才的訊息系統沒有回覆到，")],
    # 病患回覆過、或電話聯絡上之後再傳的訊息：取代上面的第一則，不再重複自我介紹與第一次的問題
    "after_reply": [("謝謝回覆", "謝謝您的回覆。請繼續留意自己的狀況，如果又不舒服，請直接聯絡醫療團隊。")],
}


def _urgent_line(channel: str, contact: str) -> str:
    return f"如果情況緊急，{contact}，" if channel == "line" else "如果情況緊急，請按呼叫鈴或撥打 119，"


def staff_message(channel: str, text: str, contact: str, level: str) -> str:
    """在研究人員寫的內容前後加上固定說明：這是真人傳的、可以直接回覆、緊急時不要等。"""
    ask = "" if level in ("info", "review") else "請直接在這裡回覆。"
    return f"【研究人員訊息】\n{text}\n\n{ask}{_urgent_line(channel, contact)}不要等待訊息。"


def staff_reply_ack(channel: str, contact: str) -> str:
    """病患回覆研究人員後的固定文字（不經 LLM）。不承諾多久內有人看到。"""
    return ("已收到您的回覆，研究人員會在服務時段查看。"
            f"{_urgent_line(channel, contact)}不要等待回覆。\n"
            "如果您剛才是想問照護問題，請再輸入一次。")


# ── 結束參加 ──
def participation_ended(contact: str, emergency: str = "") -> str:
    """已結束參加的人又傳訊息時的固定回覆。emergency：訊息像急症時先放就醫指引（emergency_reply）。"""
    text = "您已結束參加這項研究，這裡不會再回答問題，也不會記錄您的訊息。照護上的問題請直接詢問您的醫療團隊。"
    return f"{emergency}\n\n{text}" if emergency else f"{text}\n如有緊急狀況，{contact}。"


def goodbye(contact: str) -> str:
    """管理者登錄「結束參加」時，傳給病人的最後一則訊息。"""
    return ("謝謝您參加這項研究，您的參加已經結束。之後這裡不會再回答問題，也不會記錄您傳來的訊息。\n"
            f"照護上的問題請直接詢問您的醫療團隊；如有緊急狀況，{contact}。")


def export_for_demo(contact: str, overrides: dict | None = None) -> dict:
    """給 scripts/build_pages.py：演示頁（網頁情境）用的同一份文字。"""
    cats = list(dict.fromkeys([*CATEGORY_LEAD, *(overrides or {}), "self_harm", "other"]))
    return {
        "emergency": {c: emergency_reply("web", c, contact, overrides) for c in cats},
        "deflect": deflect_reply("web", contact),
        "painkiller_note": painkiller_note("止痛", "web", contact),
        "stop_drug_phrase": STOP_DRUG_PHRASE,
        "escalation_suffix_web": "\n" + _web_action(contact),
        "escalation_high_note": "這個程度需要盡快就醫。",
    }
