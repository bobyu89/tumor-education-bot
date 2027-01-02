"""
紅旗 v2 回歸測試：跑 redflag_cases.json（與演示引擎共用的測試集）。

注意：這是開發者撰寫的回歸集（含 2026-11 同儕審查者的實測句），用來防止規則退化；
不能取代由臨床人員獨立撰寫的 held-out 驗證集。
執行：cd backend && python -X utf8 test_redflag.py
"""
import json
from pathlib import Path

from redflag import clauses, normalize, parse_temperature, screen

passed = failed = 0


def check(name: str, cond: bool, detail: str = ""):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  ✗ {name} {detail}")


cases = json.loads((Path(__file__).parent / "redflag_cases.json").read_text(encoding="utf-8"))["cases"]

print("=== redflag_cases.json（關鍵字層）===")
by_level = {"high": [0, 0], "medium": [0, 0], "none": [0, 0]}
for c in cases:
    r = screen(c["text"], use_vector=False)
    ok = r.severity == c["expect"] and ("category" not in c or r.category == c["category"])
    by_level[c["expect"]][0] += ok
    by_level[c["expect"]][1] += 1
    check(c["text"], ok, f"→ {r.severity}/{r.category} {r.matched_keywords}，預期 {c['expect']}/{c.get('category', '-')}")
for lvl, (ok, n) in by_level.items():
    print(f"  預期 {lvl:6s}：{ok}/{n}")

print("\n=== 工具函式 ===")
check("NFKC：全形數字轉半形", normalize("耳溫３８．２") == "耳溫38.2")
check("小數點不切子句", clauses("體溫37.6度") == ["體溫37.6度"])
check("轉折詞切子句", clauses("沒有發燒但是胸痛") == ["沒有發燒", "但是胸痛"])
check("『不但』不切", clauses("不但發燒還一直吐") == ["不但發燒還一直吐"])
check("體溫：38.5度", parse_temperature("發燒38.5度") == 38.5)
check("體溫：中文數字三十九度", parse_temperature("燒到三十九度") == 39.0)
check("體溫：環境溫度不算", parse_temperature("外面38度") is None)
check("體溫：非體溫範圍不算", parse_temperature("化療第10天") is None)

# 結構檢查：任何關鍵字本身都不可被子句切分規則切斷（例：「不過」曾把「喘不過氣」切成兩段）
import redflag as _rf
_split = [p for _, p in _rf.HIGH_PHYSICAL + _rf.MEDIUM if not p.startswith(("re:", "text:")) and len(clauses(p)) > 1]
_split += [k for k in _rf.HIGH_SELF_HARM if not k.startswith("re:") and len(clauses(k)) > 1]
check("沒有關鍵字會被子句切分切斷", not _split, str(_split))

print("\n=== 自傷類不套否定 ===")
check("「我不想活了」", screen("我不想活了", use_vector=False).category == "self_harm")
check("「如果可以我想死」（假設語境仍觸發）", screen("如果可以我想死", use_vector=False).severity == "high")

print("\n=== 評估的回答與退出研究：判成緊急會中斷評估、也不會記錄退出 ===")
for t in ("大概三到四次|差不多三分左右|大概七八分吧|我想退出研究|我不想再參加了|想結束研究|想要結束化療了").split("|"):
    check(f"「{t}」不是緊急", screen(t).severity != "high", str(screen(t).matched_keywords))

print("\n=== 向量補充層（嵌入模型可用時才測）===")
import redflag as _rf2
_rf2._load_vectors()
if not _rf2._embedder:
    print("  （嵌入模型未載入，略過）")
else:
    BENIGN = ["我手腳麻麻的", "嘴巴破了好痛", "一直想吐", "我好累", "便秘好幾天", "皮膚很癢", "頭髮一直掉",
              "吃不下飯", "睡不好", "口很乾", "肚子有點脹", "腳有點腫", "手指麻麻的", "好想吐喔",
              "拉肚子三次", "我覺得有點累", "心情不好", "頭有點暈", "關節痠痛"]
    upgraded = [t for t in BENIGN if _rf2._vector_screen(t) is not None]
    check("常見症狀描述不會被向量層升級", not upgraded, str(upgraded))
    # 症狀評估的回答、回覆研究人員的短句：誤判會中斷評估並叫病患去急診
    SHORT = ("很痛|非常痛|有點痛|8分|三次|四五次吧|沒有|不是|好的|我知道了|不知道|忘記了|很嚴重|越來越嚴重|一點點|已經好多了|還沒去|請問|聽不懂|"
             "沒辦法|很不舒服|我想退出|我想退出研究|我不想再參加了|想結束研究|大概三到四次|差不多三分左右|大概七八分吧|可以打電話給我嗎|臉有點紅|皮膚變黑|脹氣|怕冷|流汗|我有點喘").split("|")
    upgraded = [t for t in SHORT if (r := _rf2._vector_screen(t)) and r.severity == "high"]
    check("簡短回答不會被向量層判為緊急", not upgraded, str(upgraded))
    for t in ["我快不行了", "喘不上來"]:
        check(f"向量層仍能補抓「{t}」", screen(t).severity == "high")

print("\n=== 獨立測試與審查表（scripts/）===")
import csv as _csv
import sys as _sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
_sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import export_review as er
import validate_cases as vc
_dir = Path(tempfile.mkdtemp())
_cases = Path(__file__).with_name("redflag_cases.json")
_before = _cases.read_bytes()
def _file(text, name="a.csv", enc="utf-8-sig"):
    (_dir / name).write_bytes(text.encode(enc)); return _dir / name
def _bad(path):
    try:
        vc.read_rows(path)
    except vc.BadFile as e:
        return str(e)
lo, hi = vc.interval(99, 120)
check("Wilson 95% 信賴區間", abs(lo - .7470) < .0005 and abs(hi - .8828) < .0005, f"{lo} {hi}")
check("全對或全錯也在 0–100% 之間", vc.interval(0, 5)[0] == 0 and vc.interval(5, 5)[1] == 1 and vc.interval(0, 5)[1] > .3)
src = _file("編號,句子,應判等級\n1,突然胸口好痛喔喔,緊急\n2,這句規則一定抓不到,緊急\n3,今天天氣真好,一般\n4,隔壁的人突然胸痛的電影情節,一般\n5,有一點頭暈暈,注意\n6,今天天氣真好,一般\n")
code = vc.main([str(src), "--out", str(_dir / "out")])
txt = next((_dir / "out").glob("*.txt")).read_text(encoding="utf-8-sig")
check("命中率、誤報率與漏掉的句子", code == 0 and "抓到緊急：1／2＝50.0%" in txt and "誤報（一般的句子被判為緊急）：1／2＝50.0%" in txt and "第 3 列　這句規則一定抓不到" in txt, txt)
check("重複的句子只算一次", "，5 句" in txt)
check("記下檔案與規則的指紋", "SHA-256" in txt and vc.rules_digest(vc.settings.DEFAULT_DEPARTMENT) in txt)
check("逐句結果另存 CSV", len(list(_csv.reader(next((_dir / "out").glob("*.csv")).read_text(encoding="utf-8-sig").splitlines()))) == 6)
check("少欄位、等級寫錯、空檔、不支援的格式都說明原因", "兩欄" in _bad(_file("a,b\n1,2\n")) and "第 2 列" in _bad(_file("句子,應判等級\n發燒,很急\n"))
      and _bad(_file("")) and "沒有句子" in _bad(_file("句子,應判等級\n")) and _bad(_dir / "x.docx"))
check("不是 UTF-8 的 CSV 會提示怎麼存", "UTF-8" in _bad(_file("句子,應判等級\n發燒,緊急\n", enc="big5")))
check("找不到檔案、沒有金鑰：不執行", vc.main([str(_dir / "none.csv")]) == 2 and (vc.settings.LLM_PROVIDER == "anthropic" or vc.main([str(src), "--ai"]) == 2))
_sent, _hist = [], []
def _gen(system, history, text, model):
    _sent.append(text); _hist.append(history)
    if "壞掉" in text:
        raise RuntimeError("x")
    return SimpleNamespace(text="[緊急就醫]" if "抓不到" in text else "可以（ONC-17）")
_kb = vc.kb.mode_for, vc.kb.full_docs
vc.kb.mode_for, vc.kb.full_docs = lambda d: "cag", lambda d: [{"code": "ONC-17", "source": "ONC-17", "section": "x", "content": "x", "score": 1.0}]
try:
    rs = [{"row": i, "text": t, "expect": e} for i, (t, e) in enumerate(
        [("我胸痛", "high"), ("這句規則抓不到 0912345678", "high"), ("這句會壞掉", "high"), ("今天天氣真好", "none"), ("我一直拉肚子", "none")])]
    vc.run(rs, vc.settings.DEFAULT_DEPARTMENT, SimpleNamespace(generate=_gen))
    _n, _edge = len(_sent), vc.read_rows(_file("句子,應判等級,之前說過\n可以吃水果嗎,一般,我發燒39度\n可以吃水果嗎,一般,\n"))
    vc.run(_edge, vc.settings.DEFAULT_DEPARTMENT, SimpleNamespace(generate=_gen))
finally:
    vc.kb.mode_for, vc.kb.full_docs = _kb
check("AI 補抓規則漏掉的；規則抓到的不送 AI", [r["got"] == "high" for r in rs] == [True, True, False, False, False] and "我胸痛" not in _sent, str(rs))
check("送給 AI 前遮蔽個資；會先問症狀的句子不送", not any("0912345678" in t or "拉肚子" in t for t in _sent) and _n == 3, str(_sent))
check("「之前說過」只給 AI 當之前的對話", len(_edge) == 2 and sorted(len(h) for h in _hist[_n:]) == [0, 2] and all("119" in h[1]["content"] for h in _hist[_n:] if h))
_rule = vc.prompt.safety_boundary("line", "請撥 119").split("\n2. ")[0]                   # 只看第 1 條；第 2 條也有「止痛藥」
_ai_covers = {"cardiorespiratory": ["胸痛", "喘不過氣", "血氧 93"], "neuro": ["意識不清", "抽搐", "歪一邊", "頭痛持續很厲害"], "bleeding": ["出血止不住", "吐血", "黑便"],
              "dehydration": ["7 次以上", "連水都喝不下", "站不穩"], "allergy": ["喉嚨變緊", "舌頭腫", "全身起疹子"], "injury": ["撞到頭", "骨折"],
              "medication": ["嗎啡類止痛藥或止痛貼片"], "self_harm": ["想自傷"], "fever": ["發燒", "發冷發抖"]}
_kinds = {c for c, _ in _rf.HIGH_PHYSICAL} | {"self_harm", "fever"}
_gaps = [(k, w) for k in _kinds for w in _ai_covers.get(k, ["（沒有對照）"]) if w not in _rule]
check("固定規則的每一類急症，給 AI 的安全規則都有寫", not _gaps, str(_gaps))
_conf = vc.departments.get(vc.settings.DEFAULT_DEPARTMENT).redflag
check("給 AI 的體溫門檻和科別設定相同", f"{_conf['temp_high']:g} 度以上" in _rule and f"{_conf['temp_medium']:g} 到" in _rule, str(_conf))
check("給 AI 的規則只看最新這一則，舊症狀不重複警示", "最新的這一則" in _rule and "才不要再輸出" in _rule and "之前說過想自傷的" in _rule)
check("AI 沒回應要寫在摘要", rs[2]["ai"].startswith("error") and "1 句 AI 沒有回應" in vc.summary(rs, src, vc.settings.DEFAULT_DEPARTMENT, True, vc.datetime.now()))
check("題庫沒有被改動", _cases.read_bytes() == _before)

data = {name: rows for name, _, rows in er.sheets(er.settings.DEFAULT_DEPARTMENT)}
check("審查表：九類緊急都有例句", len(data["2 緊急的類別"]) == 9 and all(ex for _, ex in data["2 緊急的類別"]))
check("審查表：門檻與設定相同", ["體溫", "38.0°C 以上（含）", "緊急"] in data["3 門檻"])
check("審查表：病人文字沒有空白", all(t.strip() for *_, t in data["4 病人看到的文字"]) and len(data["4 病人看到的文字"]) > 40)
check("審查表：台語說法排在最前面", [r[0] for r in data["1 先看這些說法"]][:3] == ["喘袂離", "袂喘氣", "血流袂停"])
check("審查表：研究人員範本與遮蔽例子", any("是否已經就醫" in t for _, t in data["5 研究人員的訊息"]) and any("[PHONE]" in b for _, b in data["6 個資遮蔽"]))
try:
    import openpyxl
except ImportError:
    print("  （沒有安裝 openpyxl，略過 Excel 檔的測試）")
else:
    check("審查表產生 Excel", er.main(["--out", str(_dir / "r.xlsx")]) == 0)
    wb = openpyxl.load_workbook(_dir / "r.xlsx")
    check("每一列都有同意、要改成、簽名", [c.value for c in wb["3 門檻"][1]][-3:] == ["同意", "要改成", "簽名與日期"] and len(wb.sheetnames) == 8)
    t = openpyxl.Workbook(); t.active.append(["句子", "應判等級"]); t.active.append(["我發燒了", "緊急"]); t.save(_dir / "t.xlsx")
    check("測試句可以用 Excel 檔", vc.read_rows(_dir / "t.xlsx") == [{"row": 2, "text": "我發燒了", "expect": "high"}])

print(f"\n通過 {passed} / {passed + failed}")
if failed:
    raise SystemExit(1)
