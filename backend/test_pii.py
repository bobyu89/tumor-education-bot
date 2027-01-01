"""
個資遮蔽測試（pii.py），不需 API key。
  - 規則：該遮的要遮、臨床數值與症狀描述不可被遮
  - chat_service：送進 LLM 的當次提問與歷史對話都已遮蔽；本機資料庫保留原文；事件只記類別
執行：cd backend && python -X utf8 test_pii.py
"""
import testutil  # noqa: F401  必須最先
import asyncio
import json
import tempfile
from pathlib import Path

import db
import pii

_pass = _fail = 0


def check(name, cond, detail=""):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗 {detail}")


print("=== 應遮蔽 ===")
MUST = [
    ("我的手機0912-345-678", "0912", "phone"), ("打給我 0912 345 678", "345", "phone"),
    ("電話０９１２３４５６７８", "５６７８", "phone"), ("+886912345678", "912345678", "phone"),
    ("家裡(02)2345-6789", "2345", "phone"), ("身分證A123456789", "A123456789", "id_no"),
    ("a223456789是我的證號", "a223456789", "id_no"), ("病歷號1234567", "1234567", "mrn"),
    ("病歷號碼：A12345", "12345", "mrn"), ("寄到 test.user@gmail.com", "gmail", "email"),
    ("我的line id: wang_123", "wang_123", "line_id"), ("我叫王小明，嘴巴破了", "王小明", "name"),
    ("我叫陳美麗今年58歲", "陳美麗", "name"), ("姓名：林志明", "林志明", "name"),
    ("我住台北市內湖區成功路二段325號", "成功路", "address"), ("住在中山路100巷5弄3號2樓", "中山路", "address"),
    ("生日是60年3月2日", "3月2日", "birthday"),
]
for text, secret, kind in MUST:
    out, kinds = pii.mask(text)
    check(text, secret not in out and kind in kinds, f"→ {out} {kinds}")
check("遮掉姓名後症狀仍在", "嘴巴破了" in pii.scrub("我叫王小明，嘴巴破了"))

print("\n=== 不可遮蔽（臨床內容）===")
KEEP = ["體溫38.5度", "白血球1200，血小板100000", "嗜中性白血球 500 個/立方毫米", "一天拉了7次，已經3天",
        "我叫不出聲音", "我叫救護車了", "LINE上問過護理師說嘴巴破要漱口", "血壓120/80", "ONC-25 說不能吃生食",
        "走路會喘", "化療第10天發燒", "2026/12/24 要回診", "止吐藥8毫克", "我叫他不要來"]
for text in KEEP:
    check(text, pii.mask(text) == (text, []), f"→ {pii.mask(text)}")

print("\n=== 對話流程：送出前已遮蔽 ===")
import chat_service  # noqa: E402
import main  # noqa: E402,F401
from config import settings  # noqa: E402
from llm_client import LLMResult  # noqa: E402

db.DB_PATH = Path(tempfile.mkdtemp(prefix="pii_")) / "t.sqlite3"
db.init_db()
sent = {}


class FakeClient:
    def generate(self, system_prompt, history, user_message, model_id):
        sent.update(system=system_prompt, history=history, user=user_message)
        return LLMResult(text="以熟食為主（ONC-25）。", model_id=model_id, provider="anthropic")


saved = chat_service.get_client, settings.KB_MODE, settings.LLM_PROVIDER
chat_service.get_client = lambda: FakeClient()
settings.KB_MODE, settings.LLM_PROVIDER = "cag", "anthropic"
try:
    asyncio.run(chat_service.process_message("P901", "我叫王小明，電話0912345678，白血球低的時候飲食要注意什麼"))
    check("當次提問已遮蔽", "王小明" not in sent["user"] and "0912345678" not in sent["user"], sent["user"])
    check("問題內容保留", "白血球低的時候飲食要注意什麼" in sent["user"])
    asyncio.run(chat_service.process_message("P901", "那水果可以吃嗎"))
    blob = json.dumps(sent, ensure_ascii=False)
    check("歷史對話已遮蔽", len(sent["history"]) >= 2 and "王小明" not in blob and "0912345678" not in blob)
    check("研究代號也不送出", "P901" not in blob)
finally:
    chat_service.get_client, settings.KB_MODE, settings.LLM_PROVIDER = saved
with db.get_conn() as conn:
    raw = conn.execute("SELECT content FROM messages WHERE role='patient' ORDER BY id").fetchone()["content"]
    evs = conn.execute("SELECT payload FROM events WHERE event_type='pii_masked'").fetchall()
check("本機資料庫保留原文", "0912345678" in raw)
check("事件只記類別、不記內容，且只記一次", len(evs) == 1 and "0912" not in evs[0]["payload"]
      and set(json.loads(evs[0]["payload"])["types"]) == {"name", "phone"})

print("\n=== 提醒文字 ===")
import line_bot  # noqa: E402
html = (Path(__file__).parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
check("網頁聊天室有提醒", "請勿輸入姓名、身分證字號、病歷號碼、電話或地址" in html)
check("LINE 綁定完成訊息有提醒", "請不要在對話中輸入姓名" in line_bot.PRIVACY_NOTE)

print(f"\n{'=' * 40}\n通過 {_pass} / {_pass + _fail}")
raise SystemExit(0 if _fail == 0 else 1)
