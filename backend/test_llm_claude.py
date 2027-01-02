"""
Claude Sonnet 5.5 / Opus 5.5 串接測試（不呼叫 API、不需 API key、不花錢）。

用假的 API 物件攔截 messages.create 的參數，驗證：
  - 不送 temperature（Sonnet 5.5 / Opus 5.5 會回 400），改用 output_config.effort
  - 研究收案預設關閉 server-side fallback（單一模型）；可用設定開啟
  - 預設只在美國運算（inference_geo=us）
  - 只取 text 區塊（略過 thinking）；記錄實際回答的模型
  - 拒答（stop_reason=refusal）→ refused=True；chat_service 改回固定轉介並進待處理清單
  - SDK 例外轉成 chat_service 能分類的 LLMError
  - 目前這則訊息不會在 history 與 user_message 重複送出

執行：cd backend && python -X utf8 test_llm_claude.py
"""
import testutil  # 必須最先
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import db
db.DB_PATH = Path(tempfile.gettempdir()) / "tumor_bot_llm_claude.sqlite3"
db.DB_PATH.unlink(missing_ok=True)

import anthropic
import httpx2

import chat_service
import llm_client
import rag
from config import settings
from llm_client import ClaudeClient, LLMError, LLMResult

_pass = _fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1; print(f"  ✓ {name}")
    else:
        _fail += 1; print(f"  ✗ {name}  ← 失敗")


def fake_resp(text="好的，以下是建議。", stop_reason="end_turn", model="claude-sonnet-5-5"):
    return NS(
        stop_reason=stop_reason, stop_details=None, model=model, _request_id="req_test",
        content=[NS(type="thinking", thinking=""), NS(type="text", text=text)],
        usage=NS(input_tokens=1200, output_tokens=300),
    )


class FakeAPI:
    def __init__(self, resp=None, exc=None):
        self.calls, self.resp, self.exc = [], resp, exc

    def create(self, **kw):
        self.calls.append(kw)
        if self.exc:
            raise self.exc
        return self.resp


def client_with(api_beta, api_ga=None):
    c = ClaudeClient()
    c.client = NS(beta=NS(messages=api_beta), messages=api_ga or FakeAPI())
    return c


settings.LLM_PROVIDER = "anthropic"
settings.PRIMARY_MODEL = "claude-sonnet-5-5"
HIST = [{"role": "patient", "content": "我嘴巴破了"}, {"role": "bot", "content": "請問嚴重度幾分？"}]

print("=== 請求參數 ===")
c = ClaudeClient()
req = c.build_request("系統提示", HIST, "要怎麼漱口？", "claude-sonnet-5-5")
check("不送 temperature / top_p / top_k", not ({"temperature", "top_p", "top_k"} & set(req)))
check("output_config.effort = low（預設）", req["output_config"] == {"effort": "low"})
check("不設定 thinking（兩個模型皆為 adaptive）", "thinking" not in req)
check("max_tokens 足夠容納思考（≥2000）", req["max_tokens"] >= 2000)
check("server-side fallback 預設關閉（研究只用單一模型）", "fallbacks" not in req and "betas" not in req)
check("預設只在美國運算（inference_geo=us）", req["extra_body"] == {"inference_geo": "us"})
check("角色對應 patient→user、bot→assistant",
      [m["role"] for m in req["messages"]] == ["user", "assistant", "user"])
check("system prompt 走原生 system 欄位", req["system"] == "系統提示")
settings.ANTHROPIC_REFUSAL_FALLBACK = True
req2 = c.build_request("s", [], "q", "claude-opus-5-5")
check("開啟 fallback：帶 betas／fallbacks", req2["fallbacks"] == "default" and req2["betas"] == ["server-side-fallback-2026-07-01"])
check("Opus 5.5 模型 ID", req2["model"] == "claude-opus-5-5")
settings.ANTHROPIC_INFERENCE_GEO = ""
check("ANTHROPIC_INFERENCE_GEO 留空：不送 inference_geo", "extra_body" not in c.build_request("s", [], "q", "claude-opus-5-5"))
settings.ANTHROPIC_INFERENCE_GEO = "us"
from config import Settings
try:
    Settings(ANTHROPIC_INFERENCE_GEO="tw")
    check("ANTHROPIC_INFERENCE_GEO 只接受 us／global／空白", False)
except Exception:
    check("ANTHROPIC_INFERENCE_GEO 只接受 us／global／空白", True)

print("\n=== 回應解析 ===")
settings.ANTHROPIC_REFUSAL_FALLBACK = True
beta = FakeAPI(fake_resp())
r = client_with(beta).generate("s", HIST, "q", "claude-sonnet-5-5")
check("走 beta endpoint（fallback 需要）", len(beta.calls) == 1)
check("只取 text 區塊、略過 thinking", r.text == "好的，以下是建議。")
check("記錄 token 用量", r.prompt_tokens == 1200 and r.completion_tokens == 300)
r = client_with(FakeAPI(fake_resp(model="claude-sonnet-5"))).generate("s", [], "q", "claude-sonnet-5-5")
check("fallback 時記錄實際回答的模型", r.model_id == "claude-sonnet-5")
r = client_with(FakeAPI(fake_resp(text="", stop_reason="refusal"))).generate("s", [], "q", "claude-sonnet-5-5")
check("拒答 → refused=True、text 為空", r.refused is True and r.text == "")
settings.ANTHROPIC_REFUSAL_FALLBACK = False
ga = FakeAPI(fake_resp())
client_with(FakeAPI(), ga).generate("s", [], "q", "claude-sonnet-5-5")
check("關閉 fallback 時走一般 endpoint", len(ga.calls) == 1)

print("\n=== 真實 SDK 序列化（本機模擬 HTTP，不連網）===")
import json as _json
captured = {}


def _handler(request):
    captured["body"] = _json.loads(request.content)
    captured["headers"] = dict(request.headers)
    return httpx2.Response(200, json={
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": "請用軟毛牙刷。"}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5}})


settings.ANTHROPIC_REFUSAL_FALLBACK = True
real = ClaudeClient()
real.client = anthropic.Anthropic(api_key="sk-ant-test-dummy",
                                  http_client=httpx2.Client(transport=httpx2.MockTransport(_handler)))
r = real.generate("系統提示", HIST, "要怎麼漱口？", "claude-sonnet-5-5")
b = captured["body"]
check("SDK 送出的 body 不含 temperature", "temperature" not in b)
check("SDK 送出 output_config.effort", b.get("output_config") == {"effort": "low"})
check("SDK 送出 fallbacks=default", b.get("fallbacks") == "default")
check("SDK 帶 fallback beta header", "server-side-fallback-2026-07-01" in captured["headers"].get("anthropic-beta", ""))
check("SDK 送出 inference_geo=us（beta endpoint）", b.get("inference_geo") == "us")
settings.ANTHROPIC_REFUSAL_FALLBACK = False
r = real.generate("系統提示", HIST, "要怎麼漱口？", "claude-sonnet-5-5")
b = captured["body"]
check("SDK 送出 inference_geo=us（一般 endpoint，研究預設）", b.get("inference_geo") == "us" and "fallbacks" not in b)
check("一般 endpoint 不帶 fallback beta header", "server-side-fallback" not in captured["headers"].get("anthropic-beta", ""))
check("SDK 回應解析：只取 text", r.text == "請用軟毛牙刷。" and r.model_id == "claude-sonnet-5-5")

print("\n=== 例外轉換 ===")
req_obj = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
for exc, needle in [
    (anthropic.APITimeoutError(request=req_obj), "timeout"),
    (anthropic.RateLimitError("rate", response=httpx2.Response(429, request=req_obj), body=None), "429"),
    (anthropic.APIConnectionError(request=req_obj), "connection"),
]:
    try:
        client_with(FakeAPI(exc=exc), FakeAPI(exc=exc)).generate("s", [], "q", "claude-sonnet-5-5")
        check(f"{type(exc).__name__} → LLMError", False)
    except LLMError as e:
        check(f"{type(exc).__name__} → LLMError（含「{needle}」）", needle in str(e).lower())

print("\n=== get_client 防呆 ===")
llm_client._client = None
settings.PRIMARY_MODEL = "gemma-3-12b-it"
try:
    llm_client.get_client(); check("anthropic + gemma 模型 → 明確錯誤", False)
except LLMError as e:
    check("anthropic + gemma 模型 → 明確錯誤", "claude-sonnet-5-5" in str(e))
settings.PRIMARY_MODEL = "claude-sonnet-5-5"

print("\n=== chat_service 整合（假 LLM）===")
db.init_db()
db.ensure_session("P900")
seen = {}


class FakeLLM:
    def __init__(self, result):
        self.result = result

    def generate(self, system_prompt, history, user_message, model_id):
        seen["history"], seen["user"] = history, user_message
        return self.result


_orig_query = rag.retriever.query
rag.retriever.query = lambda *a, **k: [{"source": "ONC-17 口腔黏膜炎", "content": "餐後以軟毛牙刷清潔口腔。", "score": 0.9}]

llm_client._client = FakeLLM(LLMResult("可以用軟毛牙刷。", "claude-sonnet-5", "anthropic", 100, 50))
r = asyncio.run(chat_service.process_message("P900", "刷牙要注意什麼", channel="line"))
check("正常回答", "軟毛牙刷" in r.response)
check("目前訊息不在 history 重複", not seen["history"] or seen["history"][-1]["content"] != seen["user"])
with db.get_conn() as conn:
    m = conn.execute("SELECT model_id, answer_quality FROM messages WHERE patient_code='P900' AND role='bot' "
                     "ORDER BY id DESC").fetchone()
check("messages 記錄實際回答的模型", m["model_id"] == "claude-sonnet-5")

llm_client._client = FakeLLM(LLMResult("", "claude-sonnet-5-5", "anthropic", 100, 0, refused=True))
r = asyncio.run(chat_service.process_message("P900", "口腔要怎麼保養", channel="line"))
check("拒答 → 固定轉介文字（不空白）", "沒辦法回答" in r.response)
with db.get_conn() as conn:
    m = conn.execute("SELECT answer_quality FROM messages WHERE patient_code='P900' AND role='bot' "
                     "ORDER BY id DESC").fetchone()
    a = conn.execute("SELECT level, trigger FROM alerts WHERE patient_code='P900' ORDER BY id DESC").fetchone()
check("標記 answer_quality = llm_refusal", m["answer_quality"] == "llm_refusal")
check("進護理端待處理清單（info）", a["level"] == "info" and "無法回答" in a["trigger"])

llm_client._client = FakeLLM(LLMResult("[無法回答]", "claude-sonnet-5-5", "anthropic", 100, 5))
r = asyncio.run(chat_service.process_message("P900", "牙刷要多久換一次", channel="line"))
with db.get_conn() as conn:
    m = conn.execute("SELECT answer_quality FROM messages WHERE patient_code='P900' AND role='bot' "
                     "ORDER BY id DESC").fetchone()
check("模型輸出無法回答標記 → 固定轉介、不顯示標記", "沒辦法回答" in r.response and "[無法回答]" not in r.response)
check("標記 answer_quality = deflected_unanswerable", m["answer_quality"] == "deflected_unanswerable")

print("\n=== 病患看到純文字，存檔也一樣 ===")
llm_client._client = FakeLLM(LLMResult("## 刷牙\n**請用軟毛牙刷**\n- 每天兩次\n\n(ONC-18)", "claude-sonnet-5-5", "anthropic", 10, 5))
r = asyncio.run(chat_service.process_message("P900", "牙刷怎麼選比較好", channel="web"))
with db.get_conn() as conn:
    m = conn.execute("SELECT content, answer_quality FROM messages WHERE patient_code='P900' AND role='bot' ORDER BY id DESC").fetchone()
check(f"沒有 Markdown 符號 {r.response!r}", not any(x in r.response for x in ("**", "##", "- ")) and "• 每天兩次" in r.response)
check("最後的代碼補上單張名稱，依據仍對得上", "（衛教單張 ONC-18" in r.response and m["answer_quality"] == "grounded")
check("存檔與病患看到的相同", m["content"] == r.response)
from safety_text import plain_text
check("不動一般文字", plain_text("體溫 38*C、2*3=6，1-2 天") == "體溫 38*C、2*3=6，1-2 天")

print("\n=== AI 連不上 ===")
import ai_status
import staff_notify
from datetime import datetime, timedelta, timezone
told, clock = [], [datetime(2027, 1, 4, 2, 0, tzinfo=timezone.utc)]
async def fake_notify(subject, text): told.append((subject, text))
staff_notify.notify_system = fake_notify
ai_status._now = lambda: clock[0]
class DownLLM:
    err = "timeout"
    def generate(self, *a, **k): raise LLMError(self.err)
down = llm_client._client = DownLLM()
ask = lambda ch="line": asyncio.run(chat_service.process_message("P900", "牙刷怎麼選比較好", channel=ch))
r = ask()
check("病患：目前無法回答、問題留下、不會即時回覆、緊急找 119", all(w in r.response for w in ("目前無法回答", "已經留下", "不會即時回覆", "119")))
with db.get_conn() as conn:
    m = conn.execute("SELECT content, answer_quality FROM messages WHERE patient_code='P900' AND role='bot' ORDER BY id DESC").fetchone()
check("存檔與病患看到的相同，列入要檢查", m["content"] == r.response and m["answer_quality"] == "llm_error")
ask(); check("兩次失敗還不通知", not told and ai_status.status() is None)
clock[0] += timedelta(minutes=11); ask(); check("超過 10 分鐘的不算連續", not told)
ask(); ask(); ask()
check("10 分鐘內 3 次 → 通知一次，之後不重複", len(told) == 1 and "無法回答" in told[0][1] and ai_status.status())
check("通知不含病患代號與提問", "P900" not in told[0][1] and "牙刷" not in told[0][1])
ai_status._fails.clear()
ask(); ask(); ask(); check("重新啟動後（記憶體清空）仍不重複通知", len(told) == 1)
llm_client._client = FakeLLM(LLMResult("請用軟毛牙刷（ONC-18）", "claude-sonnet-5-5", "anthropic", 10, 5))
ask(); ask()
check("恢復 → 再通知一次，橫條消失", len(told) == 2 and told[1][0] == "系統恢復" and ai_status.status() is None)
llm_client._client = down
for err, n in (("429 rate limit", 2), ("500 api_key backend", 2), ("401 invalid x-api-key", 3)):
    down.err = err; ask(); check(f"{err} → {'一次就通知' if n == 3 else '不會只憑一次就通知'}", len(told) == n)
check("金鑰問題會請研究人員找系統管理者", "金鑰" in told[-1][1] and ai_status.status()["account"])
down.err = "400 Your credit balance is too low"
llm_client._client = FakeLLM(LLMResult("請用軟毛牙刷（ONC-18）", "claude-sonnet-5-5", "anthropic", 10, 5)); ask()
llm_client._client = down; ask()
check("額度用完也算", ai_status.status()["account"])

rag.retriever.query = _orig_query
llm_client._client = None

print("\n=== 逾時、重試與沒有金鑰 ===")
import os
os.environ.pop("ANTHROPIC_API_KEY", None); os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
c = ClaudeClient()
check("每次最多等 30 秒、只重試 1 次", c.client.timeout == 30 and c.client.max_retries == 1)
c.client = NS(beta=NS(messages=FakeAPI(exc=TypeError("Could not resolve authentication method"))), messages=FakeAPI(exc=TypeError("Could not resolve authentication method")))
try:
    c.generate("系統", [], "你好", "claude-sonnet-5-5"); check("沒有金鑰 → LLMError", False)
except LLMError as e:
    check("沒有金鑰 → LLMError，並判為金鑰問題", bool(ai_status._ACCOUNT.search(str(e))))

print(f"\n通過 {_pass} / {_pass + _fail}")
if _fail:
    raise SystemExit(1)
