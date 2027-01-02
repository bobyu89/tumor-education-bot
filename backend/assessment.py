"""
症狀結構化追問引擎（Phase 2）。

病患回報症狀時，先做一段簡短的 ESAS-r 0–10 評估（了解狀況），再依嚴重度：
  嚴重（達門檻）→ 升級為紅旗，通知護理師；
  可自我照護    → 交回 main.py 走該症狀的 RAG 衛教。

混合設計（見 spec）：固定欄位驅動「問什麼」，措辭用溫暖模板（不需 API key、可測試）；
LLM 潤飾問句與自由文字抽取列為 enhancement，本期用規則解析。

狀態存 db.assessment_state（可持久化，重啟後續作）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timedelta, timezone

import db
import departments

ESAS_SEVERE = 7   # ESAS-r ≥ 7 視為嚴重
EXPIRES = timedelta(hours=2)      # 問到一半，病患隔了這麼久才再說話 → 當成新的話題，不再當作評估的答案


# ── 症狀協定 ──────────────────────────────────────────────────────
# 協定內容放在各科別的設定檔：knowledge/<科別>/manifest.json 的 assessment 區塊（不寫死在程式裡）。
# escalate_count：特有欄位（次數/天數）達此值也升級；None 表示只看 ESAS 分數
@dataclass
class Protocol:
    key: str
    name: str
    keywords: list[str]
    doc_code: str | None = None            # 評估後衛教要鎖定的單張代碼
    field_key: str | None = None          # 特有欄位（如 count / days）
    field_question: str | None = None
    escalate_count: int | None = None
    escalates: bool = True                 # 例如落髮不升級
    high_count: int | None = None          # 特有欄位達此值 → 升級為 HIGH（例：CTCAE v5.0 grade 3）

    @classmethod
    def from_dict(cls, d: dict) -> "Protocol":
        return cls(key=d["key"], name=d["name"], keywords=list(d["keywords"]),
                   doc_code=d.get("doc_code"), field_key=d.get("field"),
                   field_question=d.get("question"), escalate_count=d.get("escalate_count"),
                   escalates=d.get("escalates", True), high_count=d.get("high_count"))


_protocol_cache: dict[int, list[Protocol]] = {}


def protocols(dept: str | None = None) -> list[Protocol]:
    """科別的症狀評估協定（未指定用預設科別）。科別設定重新載入時自動更新。"""
    d = departments.get(dept)
    key = id(d)
    if key not in _protocol_cache:
        _protocol_cache[key] = [Protocol.from_dict(x) for x in d.assessment]
    return _protocol_cache[key]


def get_protocol(key: str, dept: str | None = None) -> Protocol | None:
    return next((p for p in protocols(dept) if p.key == key), None)


# 與舊程式相容：預設科別的協定
PROTOCOLS: list[Protocol] = protocols()
_BY_KEY = {p.key: p for p in PROTOCOLS}

# 病患想中止評估的訊號
_ABORT = ["先不用", "不用了", "算了", "沒事了", "不想說", "跳過", "不用問"]

# 可點選的回覆：長輩不用自己打數字（2026-11 同儕審查，護理審查 minor）。
# LINE Quick Reply 上限 13 個按鈕；最後一顆一律是「先不用了」（命中 _ABORT，可隨時中止評估）。
STOP_CHOICE = "先不用了"
SEVERITY_CHOICES = [str(i) for i in range(11)] + [STOP_CHOICE]
CONFIRM_CHOICES = ["是", "不是", STOP_CHOICE]
CONFIRM_ASK = "您的意思是 7 分以上、比較嚴重嗎？"
# 問到一半的固定文字（scripts/export_review.py 會列出來給審查者簽名）
ASK_NUMBER = "方便用 0 到 10 的數字告訴我嗎？（0＝完全不會，10＝最嚴重）"
ASK_AGAIN = "好的，那您會給幾分呢？（0＝完全不會，10＝最嚴重）"
STOPPED = "好的，那我們先不談這個。您有其他想了解的嗎？"
ADVICE_LEAD = "以下提供一些照護建議：\n\n"


def score_lead(name: str, score) -> str:
    return f"了解了，您的「{name}」嚴重度是 {score}/10。"


def field_choices(proto: "Protocol") -> list[str]:
    if proto.field_key == "count":
        return [f"{i}次" for i in range(1, 10)] + ["10次以上", STOP_CHOICE]
    if proto.field_key == "days":
        return [f"{i}天" for i in range(1, 7)] + ["7天以上", STOP_CHOICE]
    return []


@dataclass
class AssessmentResult:
    reply: str
    done: bool = False
    escalate: bool = False
    escalate_level: str = "medium"
    educate: bool = False
    passed: bool = False                   # 這句話不是在回答評估：評估已結束，請照一般訊息處理
    question: str = ""                     # 病患開始評估前說的原話，衛教時要回答的是這個
    symptom: str | None = None
    doc_code: str | None = None
    score: int | None = None
    extra: dict = dc_field(default_factory=dict)
    choices: list[str] = dc_field(default_factory=list)   # 可點選的回覆（LINE Quick Reply／網頁按鈕）


# ── 偵測 ──────────────────────────────────────────────────────────
# 資訊型提問的線索：問預防、假設、原因，而不是在描述當下的不舒服。
# 例：「化療前要怎麼預防想吐」不該被反問「您會給幾分」（2026-11 同儕審查，護理審查第 6 點）
INFO_CUES = ["預防", "避免", "會不會", "化療前", "打針前", "如果", "萬一", "要是", "假如",
             "是什麼", "為什麼", "原因", "什麼時候會", "多久會", "疼痛分數", "評估疼痛"]
# 描述當下狀況的線索：有這些詞就仍然進症狀評估（例：「我一直拉肚子要怎麼避免脫水」）
PRESENT_CUES = ["一直", "現在", "已經", "今天", "昨天", "這幾天", "好幾天", "剛剛", "目前", "正在"]


def is_info_question(text: str) -> bool:
    return any(c in text for c in INFO_CUES) and not any(c in text for c in PRESENT_CUES)


def detect_symptom(text: str, dept: str | None = None) -> Protocol | None:
    if is_info_question(text):
        return None                       # 交給一般衛教（RAG），不進 0–10 分評估
    for p in protocols(dept):
        if any(kw in text for kw in p.keywords):
            return p
    return None


# ── 解析 ──────────────────────────────────────────────────────────
_CN_DIGIT = {"零": 0, "一": 1, "兩": 2, "二": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(s: str) -> int | None:
    """把中文數字字串轉整數，支援 個位、十、十X、X十、X十X（足夠次數/天數用）。"""
    s = s.strip()
    if not s:
        return None
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_DIGIT.get(left, 1) if left else 1     # 「十」= 10、「二十」=20
        ones = _CN_DIGIT.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_DIGIT:
        return _CN_DIGIT[s]
    return None


_CN_NUM = "[零一二兩三四五六七八九十]+"
_OTHER_UNITS = "次回趟遍天日週周月年度℃點小時個包杯顆公"      # 接這些單位的數字不是分數
_FILLER = re.compile(r"[\s，。、！？!?.~～]|大概|大約|差不多|應該|可能|我|覺得|給|約|是|有|吧|啊|喔|左右")


def _extract_number(text: str) -> int | None:
    """泛用取數：阿拉伯數字（後面不接其他單位），或整句就是中文數字（可帶「大概」「左右」等虛詞）。

    中文數字不能隨便抓第一個：「我一直拉肚子」的「一」不是 1 分、「有一點」不是 1，
    抓錯會把嚴重症狀記成輕微而不升級（2026-12 修正）。判斷不出來就回 None，由系統再問一次。
    """
    m = re.search(rf"(?<!\d)(\d+)(?!\d|\s*[{_OTHER_UNITS}]|\s*分鐘)", text)
    if m:
        return int(m.group(1))
    rest = _FILLER.sub("", text)
    return _cn_to_int(rest) if re.fullmatch(_CN_NUM, rest) else None


def _extract_count(text: str, units: str) -> int | None:
    """欄位取數：數字須緊接單位（如『七次』『三天』），避免撞到『一天』的『一』。"""
    # 阿拉伯數字 + 單位
    m = re.search(rf"(\d+)\s*[{units}]", text)
    if m:
        return int(m.group(1))
    # 中文數字 + 單位
    m = re.search(rf"([零一二兩三四五六七八九十]+)\s*[{units}]", text)
    if m:
        return _cn_to_int(m.group(1))
    # 退而求其次：整句取數（可能是純數字回覆）
    return _extract_number(text)


# 拿來比較的以前時間
_EARLIER = ("以前|之前|昨天|前天|前幾天|前陣子|平常|平時|上次|上禮拜|上週|上星期"
            "|本來|原本|原來|一開始|剛開始|過去|化療前|早上|晚上|白天|剛剛|剛才")
# 程度詞 → 分數，由上往下先中先贏：否定與輕微的說法一定要排在「很」前面，否則「不會很嚴重」會變成 7 分。
# None＝有程度詞但看不出是好是壞（「不太好」「沒有比較好」「不是普通的痛」），要再問一次，不可以猜。
# 演示引擎直接讀這張表（build_pages.py 匯出），pattern 只用 Python 與 JavaScript 都支援的寫法。
DEGREE: list[tuple[int | None, str]] = [
    (None, r"(沒有?過?|不會)(這麼|那麼)(好|舒服|輕鬆)"),      # 「從來沒有這麼舒服」
    # 「比昨天沒有那麼痛」「吃藥以來沒有這麼痛了」是變好；「好久沒有這麼痛了」不是
    (2, rf"比起?({_EARLIER})+(都|也|還|又)*(沒有?|不會)(這麼|那麼)"
        r"|^(?!.*(久|從來|輩子|這麼大)).*(沒有?|不會)(這麼|那麼)(?!.*(?<!難)過).*了(啊|喔|啦|耶)*$"),
    # 「從來沒有這麼痛（過）」「早上沒有這麼痛」「這輩子沒這麼痛」是現在比較嚴重；「難過」的過不算
    (9, r"沒有?(這麼|那麼|過這麼)(?!難過).*過|從來?(都|也|就)*沒有?過?那麼"
        r"|(從來?|以來|久|到現在)(都|也|就|還)*(沒有?|不會|不曾)(覺得|感覺|過)*這麼"
        rf"|({_EARLIER}|輩子|這麼大)(都|也|就|還)*(沒有?|不會|不曾)(覺得|感覺|過)*(這麼|那麼)"),
    (None, r"(不是|不太|不算|沒有?)(很|太|比較|那麼|這麼|變|多)*(好|舒服|改善)|不是普通|不是輕微|不輕微|是不是|會不會|有沒有"),
    (0, r"^(現在|今天|目前|都|已經|完全|一點也?都?)*(不會|沒有|不痛|不會痛|沒有?不舒服|不會不舒服|沒感覺|沒有感覺)(了|啊|喔|啦|耶)*$"
        r"|(很|蠻|滿|挺)(好|不錯|舒服)(的|了|啊|喔|啦)*$|^(已經|都)好了|還好沒事"),
    (2, r"輕微|不嚴重|(好多了|好很多)(?!.*(很|非常|受不))|(很|好)少|不明顯|(不會|不是|沒有?|不算|不)(到|有|會|覺得)*(很|太|那麼|這麼|非常|特別|多)(?!好|舒服|能|行|想吃|吃)"),
    (9, r"受不了|非常|超級|最嚴重|太痛|崩潰|撐不住"),
    (7, r"很|蠻|挺|滿|厲害|難受|嚴重"),
    (5, r"中等|中間|一半"),
    (4, r"有點|一點|普通|還好|普普"),
]
_CLAUSE = re.compile(r"[，,。；;！!？?、\s]+|但是?|可是|不過|只是|雖然")


def _severity_number(text: str) -> int | None:
    n = _extract_number(text)
    if n is None:                          # 句子裡的「七分」「我給七分」
        m = re.search(rf"({_CN_NUM})\s*分(?!鐘)", text)
        n = _cn_to_int(m.group(1)) if m else None
    return None if n is None else max(0, min(10, n))


def _severity_words(text: str) -> int | None:
    """逐句看程度詞，取最嚴重的一句：「不會很痛，只是很累」仍要當成嚴重再確認。"""
    found = [next((score for score, p in DEGREE if re.search(p, c)), None) for c in _CLAUSE.split(text) if c]
    return max((s for s in found if s is not None), default=None)


def parse_severity(text: str) -> int | None:
    """0–10。優先數字；否則用程度詞對應。"""
    n = _severity_number(text)
    return _severity_words(text) if n is None else n


# ── 狀態機 ────────────────────────────────────────────────────────
def first_question(proto: Protocol) -> str:
    return (f"聽起來您有「{proto.name}」的不舒服，我先簡單了解一下狀況。"
            f"如果 0 分是完全不會、10 分是最嚴重，您會給幾分呢？")


def severe_score(state: dict) -> int | None:
    """問到一半，但已經知道有 7 分以上：在問次數或天數，或只差確認「很痛」是不是 7 分以上。這種不可以就這樣算了。"""
    score = state["data"].get({"ask_field": "score", "confirm_severe": "said"}.get(state["step"], ""))
    return score if score is not None and score >= ESAS_SEVERE else None


def is_expired(state: dict) -> bool:
    return datetime.now(timezone.utc) - datetime.fromisoformat(state["updated_at"]) > EXPIRES


def finish(patient_code: str, state: dict, dept: str | None = None) -> AssessmentResult | None:
    """不再等病患回答，用已經知道的嚴重度完成評估。"""
    proto = get_protocol(state["symptom"], dept)
    return _complete(patient_code, proto, {**state["data"], "score": severe_score(state)}) if proto else None


def current(patient_code: str) -> dict | None:
    """進行中的評估；太久沒有回答的先結束。已經知道很嚴重的留著，讓這一句把它問完（沒有再說話的由 chat_service.finish_silent 處理）。"""
    state = db.get_assessment_state(patient_code)
    if state and is_expired(state) and severe_score(state) is None:
        end(patient_code, state, "expired")
        return None
    return state


def end(patient_code: str, state: dict, by: str) -> None:
    """沒有問完就結束。by：patient | expired | unclear（聽不懂）| redflag（已判為緊急）"""
    db.clear_assessment_state(patient_code)
    db.log_event("assessment_abort", patient_code, {"symptom": state["symptom"], "by": by})


def start(patient_code: str, proto: Protocol, text: str = "") -> AssessmentResult:
    """text：病患的原話，問完後衛教要回答的是它，不是症狀名稱。"""
    db.set_assessment_state(patient_code, proto.key, "ask_severity", {"question": text})
    db.log_event("assessment_start", patient_code, {"symptom": proto.key})
    return AssessmentResult(reply=first_question(proto), symptom=proto.key, choices=SEVERITY_CHOICES)


def advance(patient_code: str, state: dict, message: str, dept: str | None = None,
            off_topic: bool = False) -> AssessmentResult:
    """off_topic：這句話是固定用語（謝謝、找研究人員…）。聽不懂時直接結束評估，不再追問一次。"""
    proto = get_protocol(state["symptom"], dept)
    if proto is None:                       # 資料異常，放棄
        db.clear_assessment_state(patient_code)
        return AssessmentResult(reply="", done=True)

    # 中止意圖
    if any(w in message for w in _ABORT):
        # 不想再回答，但前面已經說了 7 分以上：照樣通知。只差確認時說「沒事了」，是在否認，就不算
        if severe_score(state) is not None and not (state["step"] == "confirm_severe" and "沒事" in message):
            return finish(patient_code, state, dept)
        end(patient_code, state, "patient")
        return AssessmentResult(reply=STOPPED,
                                done=True, symptom=proto.key)

    data = state["data"]

    if state["step"] in ("ask_severity", "confirm_severe"):
        score = _severity_number(message)
        words = score is None
        if words:
            score = _severity_words(message)
        bare_no = re.fullmatch(r"\s*(不是|不對|不會|沒有|不|沒)(的|啦|喔|啊|吧)*[，。！!\s]*", message)
        if state["step"] == "confirm_severe" and words and (bare_no or score is None or score >= ESAS_SEVERE):
            if bare_no or message.strip().startswith(("不是", "不對")):
                db.set_assessment_state(patient_code, proto.key, "ask_severity", data)
                return AssessmentResult(reply=ASK_AGAIN,
                                        symptom=proto.key, choices=SEVERITY_CHOICES)
            score = data["said"]              # 「是」，或沒有正面回答：照原本說的算，寧可多通知一次
        elif words and score is not None and score >= ESAS_SEVERE and "said" not in data:
            # 只憑「很」「受不了」就判嚴重容易誤會，先確認一次；自己給數字的不用確認
            data["said"] = score
            db.set_assessment_state(patient_code, proto.key, "confirm_severe", data)
            return AssessmentResult(reply=CONFIRM_ASK, symptom=proto.key, choices=CONFIRM_CHOICES)
        if score is None:
            if off_topic or data.get("retried"):
                end(patient_code, state, "unclear")
                return AssessmentResult(reply="", done=True, passed=True, symptom=proto.key)
            data["retried"] = True
            data["question"] = "。".join(filter(None, (data.get("question"), message)))   # 追問中又問的問題也要回答
            db.set_assessment_state(patient_code, proto.key, "ask_severity", data)
            return AssessmentResult(
                reply=ASK_NUMBER,
                symptom=proto.key, choices=SEVERITY_CHOICES)
        data["score"] = score
        # 有特有欄位 → 續問；否則完成。病患已經在說別的事（找研究人員、謝謝）就不續問
        if proto.field_key and not off_topic:
            db.set_assessment_state(patient_code, proto.key, "ask_field", data)
            return AssessmentResult(reply=proto.field_question, symptom=proto.key,
                                    choices=field_choices(proto))
        return _complete(patient_code, proto, data)

    if state["step"] == "ask_field":
        units = "次回趟遍" if proto.field_key == "count" else "天日"
        cnt = _extract_count(message, units)
        if cnt is not None:
            data[proto.field_key] = cnt
        elif not off_topic:
            data["question"] = "。".join(filter(None, (data.get("question"), message)))
        # 欄位可有可無，抓不到就略過，不卡病患
        return _complete(patient_code, proto, data)

    # 未知步驟，重置
    db.clear_assessment_state(patient_code)
    return AssessmentResult(reply="", done=True)


def is_high_count(state: dict, message: str, dept: str | None = None) -> bool:
    """正在問腹瀉次數，而且這則回答一定會由 advance 判為緊急（有任何疑問就回 False，走紅旗）。"""
    proto = get_protocol(state["symptom"], dept)
    if (proto is None or proto.key != "diarrhea" or state["step"] != "ask_field" or proto.field_key != "count"
            or proto.high_count is None or proto.escalate_count is None or not proto.escalates
            or any(w in message for w in _ABORT)):
        return False
    return (_extract_count(message, "次回趟遍") or 0) >= proto.high_count


def _complete(patient_code: str, proto: Protocol, data: dict) -> AssessmentResult:
    score = data.get("score")
    extra = {proto.field_key: data[proto.field_key]} if proto.field_key in data else {}

    # 落庫
    db.add_symptom_score(patient_code, proto.key, score, extra, source="patient_initiated")
    db.clear_assessment_state(patient_code)

    # 升級判斷
    over_score = score is not None and score >= ESAS_SEVERE
    over_count = (proto.escalate_count is not None
                  and proto.field_key in extra
                  and extra[proto.field_key] >= proto.escalate_count)
    escalate = proto.escalates and (over_score or over_count)
    over_high = (proto.high_count is not None and proto.field_key in extra
                 and extra[proto.field_key] >= proto.high_count)
    level = "high" if escalate and over_high else "medium"

    db.log_event("assessment_complete", patient_code,
                 {"symptom": proto.key, "score": score, "extra": extra, "escalate": escalate})

    if escalate:
        # 回覆由 chat_service 依管道組成（含聯絡電話）
        return AssessmentResult(reply="", done=True, escalate=True,
                                escalate_level=level, symptom=proto.key,
                                doc_code=proto.doc_code, score=score, extra=extra)

    # 未達門檻 → 交回 main.py 走 RAG 衛教
    return AssessmentResult(reply="", done=True, educate=True, symptom=proto.key,
                            doc_code=proto.doc_code, score=score, extra=extra, question=data.get("question", ""))


def _fmt_field(proto: Protocol, extra: dict) -> str:
    if proto.field_key and proto.field_key in extra:
        unit = {"count": "次", "days": "天"}.get(proto.field_key, "")
        label = {"count": "次數", "days": "天數"}.get(proto.field_key, proto.field_key)
        return f"{label}約 {extra[proto.field_key]} {unit}"
    return ""
