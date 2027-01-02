"""
用「沒看過規則的人」寫的新句子，測緊急判斷抓到幾成。

    pip install "openpyxl>=3.1"                               # 只有讀 Excel 檔才需要；CSV 不用
    python -X utf8 scripts/validate_cases.py 測試句.xlsx
    python -X utf8 scripts/validate_cases.py 測試句.csv --ai   # 連同 AI 的緊急判斷（句子會送到外部 AI，會產生費用）

檔案要有兩欄：「句子」「應判等級」（緊急／注意／一般）。其他欄位會略過。
可以多加一欄「之前說過」：病患先前說過、系統已經請他就醫的話。只有 AI 會看到，用來測舊症狀會不會重複警示。
請寫的人包含口語、錯字和台語寫法，至少 100 句緊急、80 句一般；寫好之前不要看系統的規則。

結果寫在同一個資料夾：一頁摘要（.txt）和逐句結果（.csv），都記下檔案與規則的指紋，日後可以對照是哪一版測的。
**不會寫入 backend/redflag_cases.json。** 漏掉的句子拿去改規則以後，這份檔案就不再是獨立測試，要重新估計就再寫一批新的。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import assessment  # noqa: E402
import config_version  # noqa: E402
import departments  # noqa: E402
import kb  # noqa: E402
import pii  # noqa: E402
import prompt  # noqa: E402
import quality  # noqa: E402
import redflag  # noqa: E402
import safety_text  # noqa: E402
from config import settings  # noqa: E402

LEVELS = {"緊急": "high", "注意": "medium", "一般": "none"}
NAMES = {v: k for k, v in LEVELS.items()}
AI_WORKERS = 4                                       # 同時問 AI 的句數；太多會被限流


class BadFile(ValueError):
    """檔案內容有問題，訊息直接給使用者看。"""


def read_rows(path: Path) -> list[dict]:
    if path.suffix.lower() == ".csv":
        try:
            rows = list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
        except UnicodeDecodeError:
            raise BadFile("CSV 不是 UTF-8。請在 Excel 另存新檔，選「CSV UTF-8（逗號分隔）」，或直接用 .xlsx。")
    elif path.suffix.lower() == ".xlsx":
        try:
            import openpyxl
        except ImportError:
            raise BadFile('讀 Excel 檔要先執行：pip install "openpyxl>=3.1"')
        sheet = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
        rows = [["" if v is None else str(v) for v in r] for r in sheet.iter_rows(values_only=True)]
    else:
        raise BadFile("只能讀 .xlsx 或 .csv")
    head = [c.strip() for c in rows[0]] if rows else []
    if "句子" not in head or "應判等級" not in head:
        raise BadFile("第一列要有「句子」和「應判等級」兩欄")
    at, lv = head.index("句子"), head.index("應判等級")
    past = head.index("之前說過") if "之前說過" in head else None
    out, seen, bad = [], set(), []
    for n, r in enumerate(rows[1:], 2):
        r = [*r, *[""] * len(head)]
        text, level = r[at].strip(), r[lv].strip()
        if not text and not level:
            continue
        if not text or level not in LEVELS:
            bad.append(n)
        elif (text, before := r[past].strip() if past is not None else "") not in seen:    # 同一句只算一次，不然會灌高或拉低比率
            seen.add((text, before))
            out.append({"row": n, "text": text, "expect": LEVELS[level], **({"before": before} if before else {})})
    if bad:
        raise BadFile(f"第 {'、'.join(map(str, bad[:20]))} 列沒有句子，或等級不是「緊急」「注意」「一般」")
    if not out:
        raise BadFile("檔案裡沒有句子")
    return out


def interval(hit: int, n: int) -> tuple[float, float]:
    """比率的 95% 信賴區間（Wilson）。句數不多時也適用。"""
    z, p = 1.959964, hit / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / (1 + z * z / n)), min(1.0, (mid + half) / (1 + z * z / n))


def rate(hit: int, n: int) -> str:
    if not n:
        return "沒有這一類的句子"
    low, high = interval(hit, n)
    return f"{hit}／{n}＝{hit / n:.1%}（95% 信賴區間 {low:.1%}–{high:.1%}）"


def rules_digest(dept: str) -> str:
    """規則程式、科別設定和向量模型的指紋。任何一個改了就不同。"""
    from embedding import REDFLAG_MODEL
    source = (ROOT / "backend" / "redflag.py").read_bytes()
    conf = json.dumps([departments.get(dept).redflag, REDFLAG_MODEL], ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(source + conf).hexdigest()[:16]


def prompt_digest(dept: str) -> str:
    """AI 那一道的指紋：安全規則、固定文字、聯絡方式、單張版本、給單張的方式、思考程度。"""
    source = b"".join((ROOT / "backend" / f).read_bytes() for f in ("prompt.py", "safety_text.py"))
    conf = [config_version._leaflets(dept), departments.get(dept).emergency_contact or settings.EMERGENCY_CONTACT, kb.mode_for(dept), settings.LLM_EFFORT]
    return hashlib.sha256(source + json.dumps(conf, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def ai_flags(text: str, dept: str, client, before: str = "") -> bool:
    """規則沒判為緊急時，AI 會不會標記緊急。走和正式系統相同的步驟。
    before：病患之前說過、系統已經請他就醫的話。"""
    from rag import retriever
    contact = departments.get(dept).emergency_contact or settings.EMERGENCY_CONTACT
    cag = kb.mode_for(dept) == "cag"
    docs = kb.full_docs(dept) if cag else retriever.query(text, dept=dept)
    if not quality.pre_check(docs):
        return False
    history = [{"role": "patient", "content": pii.scrub(before)},
               {"role": "bot", "content": safety_text.emergency_reply("line", redflag.screen(before, True, dept).category or "other", contact,
                                                                          departments.get(dept).safety_text)}] if before else []
    build = prompt.build_system_blocks if cag else prompt.build_prompt
    result = client.generate(build(None, docs, channel="line", emergency_contact=contact), history, pii.scrub(text), settings.PRIMARY_MODEL)
    return prompt.EMERGENCY_MARK in result.text


def run(rows: list[dict], dept: str, client=None) -> None:
    for r in rows:
        found = redflag.screen(r["text"], True, dept)
        r.update(rule=found.severity, matched="、".join(found.matched_keywords), ai="")

    def ask(r: dict) -> None:
        try:
            r["ai"] = "high" if ai_flags(r["text"], dept, client, r.get("before", "")) else "no"
        except Exception as e:                       # 一句失敗不中斷；算成沒抓到，並在摘要寫出句數
            r["ai"] = f"error:{type(e).__name__}"

    todo = [r for r in rows if client and r["rule"] != "high"]
    asked = [r for r in todo if assessment.detect_symptom(r["text"], dept) is not None]
    for r in asked:                                  # 正式系統會先問症狀，不送 AI
        r["ai"] = "asked"
    todo = [r for r in todo if r not in asked]
    if todo:
        ask(todo[0])                                 # 第一句先單獨送，讓單張寫進快取，後面才便宜
        with ThreadPoolExecutor(AI_WORKERS) as pool:
            list(pool.map(ask, todo[1:]))
    for r in rows:
        r["got"] = "high" if r["ai"] == "high" else r["rule"]


def said(r: dict) -> str:
    return r["text"] + (f"（之前說過：{r['before']}）" if r.get("before") else "")


def summary(rows: list[dict], path: Path, dept: str, ai: bool, now: datetime) -> str:
    group = {lv: [r for r in rows if r["expect"] == lv] for lv in NAMES}
    missed = [r for r in group["high"] if r["got"] != "high"]
    false = [r for r in group["none"] if r["got"] == "high"]
    dev = {redflag.normalize(c["text"]) for c in json.loads((ROOT / "backend" / "redflag_cases.json").read_text(encoding="utf-8"))["cases"]}
    known = sum(redflag.normalize(r["text"]) in dev for r in rows)
    errors = sum(r["ai"].startswith("error") for r in rows)
    lines = ["緊急判斷測試結果", "",
             f"測試時間：{now:%Y-%m-%d %H:%M}（台灣時間）", f"檔案：{path.name}，{len(rows)} 句",
             f"檔案指紋（SHA-256）：{hashlib.sha256(path.read_bytes()).hexdigest()}",
             f"規則指紋：{rules_digest(dept)}（{departments.get(dept).name}）",
             f"語意比對模型：{'有載入' if redflag._embedder else '沒有載入，結果會比正式系統低'}",
             f"AI：{settings.PRIMARY_MODEL}（提示詞指紋 {prompt_digest(dept)}）" if ai else "AI：沒有測（加上 --ai 才會測）", "",
             f"抓到緊急：{rate(len(group['high']) - len(missed), len(group['high']))}"]
    if ai:
        by_rule = sum(r["rule"] == "high" for r in group["high"])
        lines.append(f"　其中固定規則抓到 {by_rule} 句，AI 另外補抓 {len(group['high']) - len(missed) - by_rule} 句")
    lines += [f"誤報（一般的句子被判為緊急）：{rate(len(false), len(group['none']))}",
              f"「注意」的句子被判為緊急：{rate(sum(r['got'] == 'high' for r in group['medium']), len(group['medium']))}"]
    waiting = sum(r["ai"] == "asked" for r in rows)
    if waiting:
        lines.append(f"有 {waiting} 句提到症狀，正式系統會先問嚴重度，所以沒有送 AI")
    if errors:
        lines.append(f"注意：有 {errors} 句 AI 沒有回應，算成沒抓到。請重跑一次再採用這份結果。")
    if known:
        lines.append(f"注意：有 {known} 句和開發規則用的題庫相同，不是獨立測試。請換掉這些句子再測。")
    lines += ["", f"漏掉的緊急句子（{len(missed)} 句）：", *(f"  第 {r['row']} 列　{said(r)}　→ 系統判為{NAMES[r['got']]}" for r in missed),
              "", f"誤報的一般句子（{len(false)} 句）：", *(f"  第 {r['row']} 列　{said(r)}　→ 對到「{r['matched'] or ('AI' if r['ai'] == 'high' else '語意比對')}」" for r in false),
              "", "漏掉的句子拿去改規則以後，這份檔案就不能再用來估計命中率，要請人另外寫一批。"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(description="用新句子測緊急判斷抓到幾成")
    ap.add_argument("file", type=Path)
    ap.add_argument("--dept", default=settings.DEFAULT_DEPARTMENT, help="科別代碼")
    ap.add_argument("--ai", action="store_true", help="連同 AI 的緊急判斷一起測（句子會送到外部 AI，會產生費用）")
    ap.add_argument("--out", type=Path, help="結果放哪個資料夾；預設和檔案同一個")
    a = ap.parse_args(argv)
    try:
        if not a.file.is_file():
            raise BadFile(f"找不到檔案：{a.file}")
        if not departments.exists(a.dept):
            raise BadFile(f"沒有這個科別：{a.dept}")
        rows = read_rows(a.file)
        if a.ai and client is None:
            if settings.LLM_PROVIDER != "anthropic" or not settings.ANTHROPIC_API_KEY:
                raise BadFile("--ai 需要 .env 設定 LLM_PROVIDER=anthropic 和 ANTHROPIC_API_KEY")
            from llm_client import get_client
            client = get_client()
    except BadFile as e:
        print(f"無法測試：{e}", file=sys.stderr)
        return 2
    run(rows, a.dept, client if a.ai else None)
    now = datetime.now(timezone(timedelta(hours=8)))
    text = summary(rows, a.file, a.dept, a.ai, now)
    print(text)
    out = a.out or a.file.parent
    out.mkdir(parents=True, exist_ok=True)
    base = out / f"{a.file.stem}_結果_{now:%Y%m%d-%H%M%S}"
    base.with_suffix(".txt").write_text(text, encoding="utf-8-sig")
    with base.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["列", "句子", "應判等級", "系統判斷", "固定規則", "AI", "對到的字", "對不對", "之前說過"])
        for r in rows:
            safe, before = (("'" + t) if t[:1] and t[0] in "=+-@" else t for t in (r["text"], r.get("before", "")))    # 開啟時不可變成公式
            w.writerow([r["row"], safe, NAMES[r["expect"]], NAMES[r["got"]], NAMES[r["rule"]],
                        {"high": "緊急", "no": "沒有", "asked": "先問症狀，沒有送 AI", "": "沒測"}.get(r["ai"], "沒有回應"), r["matched"],
                        "對" if (r["got"] == "high") == (r["expect"] == "high") else "漏掉" if r["expect"] == "high" else "誤報", before])
    print(f"已存成：{base}.txt 和 .csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
