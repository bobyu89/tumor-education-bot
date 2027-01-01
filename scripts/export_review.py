"""
產生給醫師、護理師簽名的審查表（Excel）：緊急的類別與例句、體溫與分數門檻、病人會看到的每一段固定文字、
研究人員的訊息範本、個資遮蔽的例子。內容都從程式與設定檔讀出來，所以和系統實際使用的相同。

    pip install "openpyxl>=3.1"
    python -X utf8 scripts/export_review.py [--dept hemato-oncology] [--out 臨床審查表.xlsx]

每一列都有「同意」「要改成」「簽名」。規則或文字改了以後要重新產生、重新簽。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

import assessment  # noqa: E402
import departments  # noqa: E402
import line_bot  # noqa: E402
import pii  # noqa: E402
import redflag  # noqa: E402
import safety_text  # noqa: E402
import staff_notify  # noqa: E402
from config import settings  # noqa: E402

CATEGORY = {"fever": "發燒或感染", "cardiorespiratory": "胸痛、喘", "neuro": "意識、中風、昏倒", "bleeding": "出血",
            "dehydration": "脫水、嚴重腹瀉", "allergy": "過敏反應", "injury": "跌倒撞到頭、骨折", "medication": "止痛藥過量",
            "self_harm": "想傷害自己"}
LEVEL = {"high": "緊急", "medium": "不舒服，不算緊急", "none": "一般"}
# 病人可能這樣說，但開發時沒有把握的台語與口語寫法：請審查者第一個看
CHECK_FIRST = ["喘袂離", "袂喘氣", "血流袂停", "胸坎足艱苦", "頭殼足痛閣一直吐", "規身軀起清瞑", "燒袂退", "落屎落甲無力"]
PII_EXAMPLES = ["我叫陳小明，電話0912-345-678", "身分證A123456789，病歷號1234567", "我住台北市內湖區成功路二段325號",
                "生日是民國50年3月2日", "我的LINE ID是 abc_1234", "體溫38.5度，白血球1200，拉了8次", "我女兒雅婷說我又發燒了"]
EXAMPLES = 10


def _category(text: str, dept: str) -> str:
    found = redflag.screen(text, False, dept)
    return found.category if found.severity == "high" else ""


def categories(dept: str) -> list[list[str]]:
    """每一類實際會判為緊急的例句。例句取自測試題庫，逐句用現在的規則確認過。"""
    cases = json.loads((ROOT / "backend" / "redflag_cases.json").read_text(encoding="utf-8"))["cases"]
    found: dict[str, list[str]] = {}
    for c in sorted((c for c in cases if c["expect"] == "high"), key=lambda c: len(c["text"])):
        found.setdefault(_category(c["text"], dept), []).append(c["text"])
    found.pop("", None)
    # 平均取樣：只拿最短的會都是同一種說法
    pick = lambda xs: [xs[i * len(xs) // EXAMPLES] for i in range(EXAMPLES)] if len(xs) > EXAMPLES else xs
    return [[CATEGORY.get(k, k), "\n".join(pick(found.get(k, [])))] for k in CATEGORY]


def limits(dept: str) -> list[list[str]]:
    p = redflag.profile_for(dept)
    rows = [["體溫", f"{p.temp_high}°C 以上（含）", LEVEL["high"]]] if p.temp_high is not None else []
    if p.temp_medium is not None:
        rows.append(["體溫", f"{p.temp_medium}°C 以上" + (f"，未滿 {p.temp_high}°C" if p.temp_high is not None else ""), LEVEL["medium"]])
    rows += [["只說發燒、沒說幾度", "例如「我發燒了」", LEVEL[p.fever_level]],
             ["一天腹瀉次數（病人直接說出來）", "7 次以上", LEVEL["high"]],
             ["症狀嚴重度（0–10 分）", f"{assessment.ESAS_SEVERE} 分以上", LEVEL["medium"]]]
    unit = {"count": "次", "days": "天"}
    for a in assessment.protocols(dept):
        if not a.escalates:
            rows.append([a.name, "只提供衛教，不論幾分都不通知研究人員", LEVEL["none"]])
        if a.escalate_count is not None:
            rows.append([f"{a.name}（系統詢問後）", f"{a.escalate_count} {unit[a.field_key]}以上", LEVEL["medium"]])
        if a.high_count is not None:
            rows.append([f"{a.name}（系統詢問後）", f"{a.high_count} {unit[a.field_key]}以上", LEVEL["high"]])
    return rows


def patient_texts(dept: str) -> list[list[str]]:
    """病人會看到、不是 AI 寫的每一段文字。LINE 與網頁寫法不同的各列一次。"""
    d = departments.get(dept)
    contact, rows = d.emergency_contact or settings.EMERGENCY_CONTACT, []
    for ch, name in (("line", "LINE"), ("web", "網頁")):
        rows += [[name, f"緊急：{label}", safety_text.emergency_reply(ch, key, contact, d.safety_text)] for key, label in CATEGORY.items()]
        rows += [[name, "緊急：不確定是哪一類（語意比對或 AI 判斷）", safety_text.emergency_reply(ch, "other", contact, d.safety_text)],
                 [name, "症狀達到門檻（緊急）", safety_text.escalation_reply(ch, "腹瀉", 5, "、次數 8 次", "high", contact)],
                 [name, "症狀達到門檻（不舒服）", safety_text.escalation_reply(ch, "疲憊", 8, "", "medium", contact)],
                 [name, "衛教資料沒有答案", safety_text.deflect_reply(ch, contact)],
                 [name, "回答提到止痛藥時固定附上", safety_text.painkiller_note("止痛", ch, contact).strip()],
                 [name, "系統出錯時附上", safety_text.help_text(ch, contact)],
                 [name, "研究人員訊息的前後文字", safety_text.staff_message(ch, "（研究人員寫的內容）", contact, "high")],
                 [name, "病人回覆研究人員以後", safety_text.staff_reply_ack(ch, contact)]]
    rows.append(["LINE", "還沒綁定的人說了緊急的話", safety_text.emergency_reply("line", "fever", contact, d.safety_text, recorded=False)])
    rows += [["LINE", label, getattr(line_bot, key)] for key, label in (
        ("WELCOME", "加入好友"), ("WELCOME_BACK", "解除封鎖後回來"), ("ASK_CODE", "還沒綁定"), ("INVALID", "通行碼錯誤"),
        ("RATE_LIMITED", "通行碼錯太多次"), ("ALREADY_BOUND", "已經綁定又傳通行碼"), ("FAILED", "系統出錯"))]
    rows.append(["LINE", "綁定完成", f"綁定完成！\n{safety_text.intro('line', contact)}\n{line_bot.PRIVACY_NOTE}"])
    rows += [["LINE", f"傳了{label}", safety_text.unreadable_reply(kind, contact)] for kind, label in safety_text.UNREADABLE.items()]
    for ch, name in (("line", "LINE"), ("web", "網頁")):
        rows += [[name, f"固定回覆：{label}", safety_text.fixed_reply(kind, ch, contact)] for kind, label in (
            ("thanks", "說謝謝"), ("hello", "打招呼"), ("ack", "說好、知道了"), ("emoji", "只傳表情符號"), ("help", "問怎麼使用"),
            ("contact", "想找研究人員"), ("withdraw", "想退出研究"))]
        rows.append([name, "AI 沒有回應", safety_text.ai_unavailable(ch, contact)])
    rows += [["LINE", "結束參加時傳的感謝訊息", safety_text.goodbye(contact)], ["兩者", "結束參加以後又傳訊息", safety_text.participation_ended(contact)]]
    rows.append(["兩者", "詢問症狀的第一句（以腹瀉為例）", assessment.first_question(assessment.get_protocol("diarrhea", dept) or assessment.protocols(dept)[0])]
                if assessment.protocols(dept) else ["兩者", "詢問症狀", "（本科沒有設定）"])
    if assessment.protocols(dept):
        rows += [["兩者", label, text] for label, text in (
            ("詢問症狀：只說「很痛」時再確認", assessment.CONFIRM_ASK), ("詢問症狀：聽不懂時重問", assessment.ASK_NUMBER),
            ("詢問症狀：說不是 7 分以上", assessment.ASK_AGAIN), ("詢問症狀：不想回答", assessment.STOPPED),
            ("問完以後，AI 照護建議的開頭", assessment.score_lead("腹瀉", 3) + assessment.ADVICE_LEAD.strip()))]
    rows += [["兩者", f"詢問症狀：{a.name}", a.field_question] for a in assessment.protocols(dept) if a.field_question]
    rows += [["兩者", f"可以按的回覆（{STAFF_GROUPS[k]}）", "\n".join(v)] for k, v in safety_text.STAFF_QUICK_REPLIES.items()]
    return rows


STAFF_GROUPS = {"high": "緊急", "self_harm": "傷害自己的想法", "self_harm_after": "傷害自己的想法，電話已接通", "medium": "不舒服", "info": "AI 沒有答案", "contact": "病人想找研究人員",
                "withdraw": "病人想退出研究", "review": "更正 AI 的回答", "no_answer": "病人沒收到回覆", "after_reply": "聯絡過之後"}


def staff_templates() -> list[list[str]]:
    """研究人員的常用文字（safety_text.STAFF_TEMPLATES）與通知文字。多了新的情境而這裡沒有名稱時，直接出錯，不可以少一段還讓人簽名。"""
    rows = [[f"{STAFF_GROUPS[k]}：{name}", text.strip()] for k, items in safety_text.STAFF_TEMPLATES.items() for name, text in items]
    return [*rows, ["通知研究人員（只有編號與時間）", staff_notify.compose(123, "2027-01-04T01:30:00+00:00")]]


def sheets(dept: str) -> list[tuple[str, list[str], list[list[str]]]]:
    """[(工作表, 欄位, 每一列)]。簽名用的三欄由 write() 加上。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    return [
        ("說明", ["項目", "內容"], [
            ["這份表是什麼", "系統裡由人決定、不是 AI 決定的內容。請確認臨床上是否恰當。"],
            ["怎麼填", "每一列在「同意」選「同意」或「要修改」。要修改時寫在「要改成」，再簽名。最後在「總簽名」寫上日期。"],
            ["產生時間", f"{now:%Y-%m-%d %H:%M}（台灣時間）"], ["科別", departments.get(dept).name],
            ["改了以後", "規則或文字有任何修改，都要重新產生這份表並重新簽名。"]]),
        ("1 先看這些說法", ["病人可能這樣說", "系統現在判為"],
         [[t, LEVEL[redflag.screen(t, True, dept).severity]] for t in CHECK_FIRST]),
        ("2 緊急的類別", ["類別", "病人這樣說會判為緊急（例句）"], categories(dept)),
        ("3 門檻", ["項目", "達到多少", "系統判為"], limits(dept)),
        ("4 病人看到的文字", ["管道", "什麼時候", "文字"], patient_texts(dept)),
        ("5 研究人員的訊息", ["什麼時候", "文字"], staff_templates()),
        ("6 個資遮蔽", ["病人打的字", "送給 AI 和下載時變成"], [[t, pii.scrub(t)] for t in PII_EXAMPLES]),
        ("總簽名", ["審查者", "單位與職稱"], [["", ""] for _ in range(4)]),
    ]


def write(path: Path, data: list) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    wb, line = openpyxl.Workbook(), Side(style="thin", color="999999")
    wb.remove(wb.active)
    for name, head, rows in data:
        ws = wb.create_sheet(name)
        sign = {"說明": [], "總簽名": ["簽名與日期"]}.get(name, ["同意", "要改成", "簽名與日期"])
        ws.append([*head, *sign])
        for r in rows:
            ws.append([*r, *[""] * len(sign)])
        for i, h in enumerate([*head, *sign], 1):
            ws.column_dimensions[get_column_letter(i)].width = {"同意": 10, "要改成": 30, "簽名與日期": 16}.get(
                h, 60 if h in ("文字", "內容") or "例句" in h or "變成" in h else 28)
        for row in ws.iter_rows():
            for c in row:
                c.alignment, c.border = Alignment(wrap_text=True, vertical="top"), Border(line, line, line, line)
                c.font = Font(size=12, bold=c.row == 1)
                if c.row == 1:
                    c.fill = PatternFill("solid", fgColor="DDE3EE")
        if "同意" in sign:
            pick = DataValidation(type="list", formula1='"同意,要修改"', allow_blank=True)
            ws.add_data_validation(pick)
            pick.add(f"{get_column_letter(len(head) + 1)}2:{get_column_letter(len(head) + 1)}{len(rows) + 1}")
        ws.freeze_panes = "A2"
        ws.print_title_rows, ws.page_setup.orientation, ws.page_setup.paperSize = "1:1", "landscape", 9       # A4 橫式，每頁重複標題列
        ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)
        ws.page_setup.fitToHeight = 0
    wb.save(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="產生臨床審查表（Excel）")
    ap.add_argument("--dept", default=settings.DEFAULT_DEPARTMENT, help="科別代碼")
    ap.add_argument("--out", type=Path, default=Path("臨床審查表.xlsx"))
    a = ap.parse_args(argv)
    if not departments.exists(a.dept):
        print(f"沒有這個科別：{a.dept}", file=sys.stderr)
        return 2
    try:
        write(a.out, sheets(a.dept))
    except ImportError:
        print('要先執行：pip install "openpyxl>=3.1"', file=sys.stderr)
        return 2
    print(f"已產生：{a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
