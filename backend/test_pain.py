"""
止痛藥安全規則測試（不需 API key）：單張 NSG-13 原文寫副作用時「應即時停止使用該種藥物」，
系統不轉述這一句，回答提到止痛藥時固定附上「不要自行停藥、加量或減量」。

執行：cd backend && python -X utf8 test_pain.py
"""
import testutil  # 必須最先（設定 DEMO_SEED）
import asyncio
import sys
import tempfile
from pathlib import Path

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_pain.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

import assessment
import auth
import chat_service
import kb
import prompt
import safety_text
from config import settings
from llm_client import LLMResult, MockClient

_pass = _fail = 0
def check(name, cond):
    global _pass, _fail
    if cond: _pass += 1; print(f"  ✓ {name}")
    else: _fail += 1; print(f"  ✗ {name}  ← 失敗")

H = "hemato-oncology"
NOTE = "請不要自行停藥、加量或減量"
STOP = safety_text.STOP_DRUG_PHRASE
db.init_db()
for c in ("P901", "P902", "P903", "P904"):
    auth.create_user(c, f"pw-{c}", "patient", pseudonym=c, department=H)

def ask(pid, text, client, mode="rag", channel="web"):
    old = chat_service.get_client, settings.KB_MODE, settings.LLM_PROVIDER
    chat_service.get_client = lambda: client
    settings.KB_MODE = mode
    settings.LLM_PROVIDER = "anthropic" if mode == "cag" else "mock"
    try:
        return asyncio.run(chat_service.process_message(pid, text, channel=channel))
    finally:
        chat_service.get_client, settings.KB_MODE, settings.LLM_PROVIDER = old

class Fixed:
    def __init__(self, text): self.text = text
    def generate(self, system_prompt, history, user_message, model_id):
        self.system = system_prompt
        return LLMResult(text=self.text, model_id=model_id, provider="anthropic", prompt_tokens=1, completion_tokens=1)

print("=== 單張與提示詞 ===")
check("單張原文保留該句（沒有改單張）", any(STOP in d["content"] for d in kb.full_docs(H, "NSG-13")))
rule = prompt.safety_boundary("line", "請撥 119")
check("安全規則：止痛藥不可自行停藥、加量或減量", "自行停藥、加量或減量" in rule and STOP in rule)
check("規則是最優先的安全規則，排在單張內容前面",
      (lambda s: s.index("不要轉述這一句") < s.index("衛教知識庫內容"))(
          prompt.build_system_blocks(None, kb.full_docs(H), channel="line", emergency_contact="請撥 119")[0]))

print("\n=== 固定附註（不靠模型）===")
r = ask("P901", "吃止痛藥會不會上癮", Fixed("成癮的機率小於千分之一（NSG-13）。"), "cag")
check("沒有提到止痛的回答不附註", NOTE not in r.response)
r = ask("P901", "止痛貼片可以碰水嗎", Fixed("使用止痛貼片時避免弄濕（NSG-13）。"), "cag")
check("提到止痛藥的回答附上固定說明", r.response.count(NOTE) == 1 and "呼叫鈴" in r.response)
with db.get_conn() as conn:
    m = conn.execute("SELECT content, answer_quality FROM messages WHERE patient_code='P901' AND role='bot' ORDER BY id DESC LIMIT 1").fetchone()
check("存檔內容與病患看到的一致、品質標記不受影響", NOTE in m["content"] and m["answer_quality"] == "grounded")
r = ask("P902", "止痛藥有什麼副作用", Fixed("止痛藥可能會便祕（NSG-13）。"), "cag", "line")
check("LINE 版用緊急電話，不提呼叫鈴", NOTE in r.response and "119" in r.response and "呼叫鈴" not in r.response)
r = ask("P902", "掉髮怎麼辦", Fixed("可以戴假髮（ONC-24）。"), "cag")
check("其他問題不附註", NOTE not in r.response)

print("\n=== 演示模式 ===")
for q in ("止痛藥有什麼副作用", "吃止痛藥會不會上癮", "止痛藥可以停嗎"):
    r = ask("P903", q, MockClient())
    check(f"「{q}」依 NSG-13 回答、有附註、沒有轉述停藥那句",
          any(s.startswith("NSG-13") for s in r.sources) and NOTE in r.response and STOP not in r.response)

print("\n=== 疼痛評估 ===")
check("「疼痛分數要怎麼打」是在問知識，不進評估", assessment.detect_symptom("疼痛分數要怎麼打", H) is None)
check("疼痛評估對應單張 NSG-13", assessment.get_protocol("pain", H).doc_code == "NSG-13")
ask("P904", "我的背在痛", MockClient())
r = ask("P904", "3", MockClient())
check("評估後的衛教只引用 NSG-13", r.sources and all(s.startswith("NSG-13") for s in r.sources) and STOP not in r.response)

print("\n=== 緊急情況 ===")
r = ask("P904", "吃完止痛藥呼吸變慢", MockClient())
check("呼吸變慢 → 固定就醫指引", r.is_emergency)
r = ask("P904", "打化療的地方腫起來了", MockClient())
check("化療藥外滲 → 固定指引（安全規則，不引用單張）", r.is_emergency and "外滲" in r.response and "ONC-06" not in r.response)
r = ask("P904", "我吃了太多止痛藥", MockClient())
check("止痛藥過量 → 固定指引", r.is_emergency and "過多" in r.response)

print(f"\n{'='*40}\n通過 {_pass} / {_pass + _fail}")
db.DB_PATH.unlink(missing_ok=True)
sys.exit(0 if _fail == 0 else 1)
