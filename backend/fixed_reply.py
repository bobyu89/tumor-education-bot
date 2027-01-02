"""
不需要 AI 的固定回覆：問候、道謝、操作說明、想找真人、想退出研究。文字在 safety_text.fixed_reply。

只在「整則訊息」就是這些話時才算，句子裡有其他內容一律交給後面的流程（症狀評估、AI）：
「謝謝，可是我還是很痛」不是道謝。由 chat_service 在紅旗篩檢、回覆研究人員、進行中的症狀評估之後才呼叫。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

import db
from safety_text import CONTACT_TRIGGER, WITHDRAW_TRIGGER

MAX_LEN = 20
ASK_AGAIN = timedelta(hours=24)        # 同一個請求還沒處理時，這段時間內不重複開案
TRIGGERS = {"contact": CONTACT_TRIGGER, "withdraw": WITHDRAW_TRIGGER}

# 表示不舒服或求救的表情符號不可以當成打招呼，交給 AI
_SICK_EMOJI = set("🤮🤢🤒🤕🤧🥵🥶😵😷🩸💔😰😱😭😢😖😣😫🆘🚑💊")

_END = "(?:喔|哦|啊|呀|囉|啦|了|的|唷|哈|呢|吧|嗎)*"
_YOU = "(?:你們?|您們?|大家)?(?:小幫手|護理師|醫師|醫生|研究人員)?"
_WANT = "(?:請問|請|麻煩|幫我|我|想要|想|要|可不可以|能不能|可以|能|如何|怎麼|直接|有沒有辦法)*"
_PERSON = "(?:真人|專人|人員|研究人員|研究護理師|護理師|醫師|醫生|客服)"

_RULES = [(kind, re.compile(pattern)) for kind, pattern in (
    ("withdraw", f"{_WANT}(?:退出|不參加|停止參加|中止參加|不想再?參加|不做)(?:這個|這項|本|你們的|您們的)?(?:研究|試驗|計畫)(?:可以|行)?{_END}"),
    ("withdraw", f"我?(?:(?:想|要|想要)退出|不想再?參加){_END}"),
    ("contact", f"{_WANT}(?:找|聯絡|連絡|聯繫|連繫|轉接|轉|跟|和|與|呼叫)(?:一下|一個|你們的?|您們的?)?{_PERSON}"
                f"(?:講話|說話|聊天|聊聊|談談|談|通話|聯絡|連絡|講)?(?:可以|一下)?{_END}"),
    ("contact", f"(?:有沒有|有){_PERSON}{_END}|{_PERSON}在(?:不在|嗎)|真人|真人客服|研究人員"),
    ("help", "使用(?:說明|方法|方式)|操作(?:說明|方法)|說明|主?選單|功能表?|(?:這裡|小幫手|機器人|系統)(?:要|該)?(?:怎麼用|怎麼使用|如何使用)"
             "|(?:你|您)(?:是誰|會什麼|能做什麼|可以做什麼|是真人|是機器人|是ai)嗎?|我?可以問什麼"),
    ("howto", "(?:這個)?(?:要|該)?(?:怎麼用|怎麼使用|如何使用)"),
    ("thanks", f"(?:好的?|知道了|了解|收到|ok)?{_END}(?:非常|真的|真是|很|太|十分)?(?:謝謝|感謝|感恩|多謝|謝了|謝啦|辛苦了?|thankyou|thanks){{1,3}}{_YOU}"
               f"(?:的?(?:幫忙|協助|回覆|回答|說明|提醒|關心|解答))?{_END}"),
    ("hello", f"(?:{_YOU}(?:你|您)好|哈囉|嗨+|hi|hello|早安|午安|晚安|早|安安|有人在?嗎|在嗎){_YOU}{_END}"),
    ("ack", f"(?:好+的?|好喔|ok|嗯+|喔+|知道|了解|明白|收到|沒問題){_END}"),
)]


def _plain(text: str) -> str:
    """去掉標點、空白與表情符號，只留文字與數字。(love) 這類是 LINE 表情貼的代稱。"""
    t = unicodedata.normalize("NFKC", text).lower()
    t = re.sub(r"\([a-z_ ]+\)", "", t)
    return "".join(c for c in t if unicodedata.category(c)[0] in "LN")


def match(text: str, last: dict | None = None) -> str | None:
    """整則訊息屬於哪一種固定回覆；都不是回 None。
    last：系統的上一則回覆（messages 的一列）。有些短句要看它才知道意思：它以問句結尾時，「好」「👍」是在回答；
    它是 AI 的回答時，「怎麼用」多半在問剛才提到的東西（例如漱口水）。這兩種都交給 AI。"""
    if len(text) > MAX_LEN * 2 or set(text) & _SICK_EMOJI:
        return None
    plain = _plain(text)
    if len(plain) > MAX_LEN:
        return None
    kind = next((k for k, p in _RULES if p.fullmatch(plain)), None) if plain else "emoji"
    if kind in ("ack", "emoji") and last and last["content"].rstrip()[-1:] in ("?", "？"):
        return None
    if kind == "howto":
        return None if last and last["model_id"] else "help"
    return kind


def record_request(pid: str, kind: str, message_id: int) -> None:
    """想找真人、想退出：開一筆待處理。同一件事還沒處理完、而且在 24 小時內，不重複開。"""
    since = (datetime.now(timezone.utc) - ASK_AGAIN).isoformat()
    with db.get_conn() as conn:
        if conn.execute("SELECT 1 FROM alerts WHERE patient_code=? AND trigger=? AND ack_at IS NULL AND ts>=?",
                        (pid, TRIGGERS[kind], since)).fetchone():
            return
    db.add_alert(pid, TRIGGERS[kind], "info", message_id, notified_channels=[])
