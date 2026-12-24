"""
遮蔽病患自行輸入的個人識別資訊。只用標準函式庫，兩個地方共用同一份規則：

  1. 送進外部 LLM 之前（chat_service._rag_answer）：當次提問與歷史對話中病患說的話
  2. 研究資料匯出時（stats.export_csv）

本機資料庫仍保留原文（護理端判讀警示需要），所以遮蔽發生在「資料離開主機」的那一刻。

規則能涵蓋：email、LINE ID、身分證／居留證號、手機與市話、病歷號、長串數字、
「我叫○○○」「姓名：○○○」這類自我介紹、含路名與門牌號的地址、「生日是…」。
**限制：沒有前後文線索的人名、不完整的地址無法用規則可靠偵測**，所以仍須在使用前說明並在畫面提醒
「請勿輸入姓名、身分證字號、病歷號、電話、地址」，不能宣稱保證完全去識別化。
臨床數值（體溫、血球數、次數、天數）不可被遮掉，見 test_pii.py。
"""
from __future__ import annotations

import re

# 全形英數與常用符號轉半形，避免「０９１２…」繞過規則（不用 NFKC，以免改到中文標點）
_FULLWIDTH = {c: c - 0xFEE0 for r in ((0xFF10, 0xFF19), (0xFF21, 0xFF3A), (0xFF41, 0xFF5A)) for c in range(r[0], r[1] + 1)}
_FULLWIDTH |= {0xFF0D: 0x2D, 0xFF20: 0x40, 0xFF0B: 0x2B, 0xFF0E: 0x2E}

# 常見姓氏：人名規則必須「有自我介紹的字樣＋姓氏開頭」才遮，避免吃掉「我叫不出聲音」這類症狀描述
_SURNAMES = ("陳林黃張李王吳劉蔡楊許鄭謝郭洪曾邱廖賴周徐蘇葉莊呂江何蕭羅高潘簡朱鍾彭游詹胡施沈余趙盧梁顏柯"
             "孫魏翁戴范方宋鄧杜傅侯曹薛丁卓馬阮董唐溫藍蔣石古紀姚連馮歐程湯田康姜白汪鄒尤巫鐘龔嚴韓黎阿")
_NUM = r"[\d一二三四五六七八九十百]"

_PATTERNS: list[tuple[str, re.Pattern, str]] = [
    ("email", re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), "[EMAIL]"),
    ("line_id", re.compile(r"(?i)(?<![a-z])line\s*(?:id\s*[:：是]?\s*@?[a-z0-9_.-]{3,}"
                           r"|[:：是]?\s*@?(?=[0-9_.-]*[a-z])[a-z0-9_.-]{3,})"), "[LINE_ID]"),
    ("id_no", re.compile(r"(?i)(?<![a-z])[a-z][1289]\d{8}(?!\d)"), "[ID_NO]"),            # 身分證／居留證號
    ("mrn", re.compile(r"(病歷號碼?|病歷)\s*[:：是為]?\s*[A-Za-z]?\d[\d-]{3,}"), r"\1[MRN]"),
    ("birthday", re.compile(r"(生日|出生(?:年月日|日期)?)\s*[:：是在]?\s*(?:民國)?\s*\d{2,4}\s*[年/.\-]\s*\d{1,2}"
                            r"\s*[月/.\-]\s*\d{1,2}\s*日?"), r"\1[BIRTHDAY]"),
    ("phone", re.compile(r"(?:\+?886[-\s]?|0)9\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)"), "[PHONE]"),   # 手機
    ("phone", re.compile(r"(?<![\d.])\(?0\d{1,2}\)?[-\s]?\d{3,4}[-\s]?\d{4}(?!\d)"), "[PHONE]"),  # 市話
    ("number", re.compile(r"(?<![\d.])\d{7,}(?![\d.])"), "[NUMBER]"),                     # 長串數字（可能是病歷號）
    ("address", re.compile(
        r"(?:[\u4e00-\u9fff]{2}[市縣])?(?:[\u4e00-\u9fff]{1,3}[區鄉鎮市])?(?:[\u4e00-\u9fff]{1,3}[村里])?"
        r"[\u4e00-\u9fff]{1,4}(?:路|街|大道)(?:" + _NUM + r"{1,3}段)?(?:" + _NUM + r"{1,4}巷)?(?:" + _NUM + r"{1,4}弄)?"
        + _NUM + r"{1,4}(?:[之-]" + _NUM + r"{1,3})?號(?:" + _NUM + r"{1,3}樓)?(?:之" + _NUM + r"{1,3})?"), "[ADDRESS]"),
    ("name", re.compile(
        r"(我叫做?|我的名字[是叫]|名字[是叫]|姓名\s*[:：是]?)\s*[" + _SURNAMES + r"][\u4e00-\u9fff]{1,2}"
        r"(?=$|[\s,，。.!！?？、;；:：()（）]|今年|住|電話|手機|身分證|病歷|生日|我|是|的)"), r"\1[NAME]"),
]


def mask(text: str) -> tuple[str, list[str]]:
    """回傳（遮蔽後文字, 遮蔽到的類別）。沒有個資時文字原樣回傳。"""
    if not isinstance(text, str) or not text:
        return text, []
    out, kinds = text.translate(_FULLWIDTH), []
    for kind, pattern, repl in _PATTERNS:
        out, n = pattern.subn(repl, out)
        if n and kind not in kinds:
            kinds.append(kind)
    return (out, kinds) if kinds else (text, [])


def scrub(text):
    return mask(text)[0]
