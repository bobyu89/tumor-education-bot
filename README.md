# 腫瘤衛教機器人　Oncology Patient Education Chatbot

針對化學治療病患的 RAG 衛教問答系統。知識庫為三軍總醫院護理部血液腫瘤科使用的 15 份衛教單張，
檢索後由 LLM 依病患年齡／教育程度組裝個人化回答，並在偵測到緊急關鍵字時即時推播護理師。

> ⚠️ 本系統僅供衛教參考，不做診斷、不建議藥物劑量。碰真實病患前請先完成 IRB 與資料隱私規範
> （見 [`docs/specs/`](docs/specs/)）。

**系統架構（現行）**：[`Obsidian_Vault/系統文件/v3.0 系統架構書.md`](Obsidian_Vault/系統文件/v3.0%20系統架構書.md)
—— 處理流程、模組、知識庫（RAG／CAG）、LLM、安全設計、資料庫、API、部署、測試結果與上線前待辦。

**線上演示（GitHub Pages，純前端）**：<https://bobyu89.github.io/tumor-education-bot/> —— 紅旗攔截、症狀追問、
有來源的衛教回覆與護理站即時警示都在瀏覽器內模擬，不需安裝、不需 API key。頁面由 `scripts/build_pages.py` 產生資料、
`docs/demo_engine.js` 移植後端規則（`node scripts/test_pages_engine.js` 驗證）。

## 目前狀態：Phase 1（地基與安全層）

本版重點是把三個地基問題補穩，讓後續的症狀追問（Phase 2）與研究統計（Phase 3）有可靠基礎：

| 問題 | 修正 |
|---|---|
| 緊急警示延遲（偵測到紅旗卻等 LLM 跑完才通知） | `/chat` 改為**紅旗先篩、命中即刻推播+回覆**，不進 RAG/LLM |
| 資料易失（session 存記憶體，重啟清空） | SQLite 持久化（`backend/db.py`），身分與研究資料分表（去識別化） |
| 認證形同虛設（猜到 R001 就能看光對話） | 帳號 + 雜湊密碼 + 角色（`backend/auth.py`），由管理者發放 |

另含：回答品質閘（無來源不編造）、LLM 供應商抽象（Gemma → Sonnet 5 換一個環境變數）、
紅旗改用「關鍵字為底 + 否定處理 + 向量補充」。

**2026-11 同儕審查後修正（紅旗 v2 與警示確認）**：紅旗補上發燒（含體溫 ≥38°C 判讀）、出血、脫水、過敏、
台語說法，否定改為子句內緊貼判斷；病患端不再宣稱「已通知」，LINE 聲明非 24 小時監看；
警示據實記錄是否送達，護理端有未確認警示清單與確認（`GET /alerts`、`POST /alerts/{id}/ack`；按錯用 `POST /alerts/{id}/reopen` 復原）；打電話的結果用 `POST /alerts/{id}/call` 記錄，緊急警示結案要選處理結果。

**研究工作台（2027-01）**：研究人員與管理者登入後的首頁，第一次用的人照畫面做就可以。
- **首頁**：最上面只有一件「現在要做什麼」和「開始處理」；下面是四種待辦的數量（緊急、不舒服、沒答到、要檢查）、
  最新訊息和近 7 天圖表（`GET /home`）。
- **病人訊息**：LINE 與網頁的每一則提問和系統回覆都在這裡，標示來自哪裡，收到後自動出現、不用重新整理。
  點開後分兩步：看病人說了什麼、要做的事（`backend/workbench.py`，`GET /replies`、`POST /replies/{id}/review`）。
- **衛教資料**（管理者）：把 Word／PDF／Markdown 拖進來，系統自動讀出編號、版本和章節、切段；人核對後按「開始使用」，
  自動建立向量並接上 RAG。見 `docs/knowledge/單張管理後台.md`。
- **使用說明**：內建說明書，可列印或存成 PDF。另有病人紀錄、研究資料（統計與 CSV）、病人管理與帳號與通知（管理者）。
- 顏色只用來表示狀態，而且都同時有圖示和文字；圖表附數字表。

**緊急**警示另外自動以 LINE／email 通知研究人員：管理者在網頁「緊急警示通知」設定對象，
通知只含警示編號與時間（`backend/staff_notify.py`；email 需在 `.env` 填 `SMTP_*`）。
研究人員可在警示旁**傳訊息給病患**（LINE；沒有綁定 LINE 的病患可能看不到，要改打電話），病患按按鈕回覆；緊急警示 1 小時沒回覆，
系統會提醒研究人員改打電話（`backend/staff_chat.py`）。時限只算服務時段（週一至週五 08:00–17:00，扣除放假日）；
服務時段內 45 分鐘沒有人聯絡會再通知一次，每個上班日 08:00 另傳一則待處理件數。
值班流程草案見 [`docs/ops/警示處理SOP_草案.md`](docs/ops/警示處理SOP_草案.md)。
⚠️ 紅旗詞庫尚未經臨床人員審核與獨立測試集驗證，仍不可讓真實病患使用。

完整設計見 [`docs/specs/2026-07-16-phase1-foundation-design.md`](docs/specs/2026-07-16-phase1-foundation-design.md)。

## 架構

```
病患訊息
  → ① 紅旗瞬間篩檢（redflag.py）  HIGH → 立刻推播+固定回覆 → 結束
  → ② 回覆研究人員（staff_chat.py）等待回覆期間的第一句話 → 固定文字 → 結束
  → ③ 進行中的症狀評估（assessment.py）達門檻 → 警示
  → ④ 固定回覆（fixed_reply.py）  道謝、使用說明、找研究人員、退出研究 → 結束
  → ⑤ 新的症狀描述 → 開始評估    問嚴重度與次數
  → ⑥ 知識庫（rag.py 或 kb.py）   無來源 → 轉介護理師
  → ⑦ LLM 生成（llm_client.py）   模型判為急症 → 固定就醫指引
  → ⑧ 品質標記（quality.py）→ 全部落 SQLite（db.py）
```

| 模組 | 職責 |
|---|---|
| `backend/main.py` | FastAPI，`/chat` 流程與 API 路由 |
| `backend/db.py` | SQLite 持久化，身分與研究資料分表 |
| `backend/auth.py` | 帳密雜湊 + 角色（patient/researcher/admin）；研究人員帳號：一次性密碼、停用、重設 |
| `backend/binding.py` | LINE 通行碼綁定；病人資料更正、結束參加 |
| `backend/preflight.py`、`backend/config_version.py` | 收案前檢查；版本紀錄（模型、提示詞、規則、單張） |
| `backend/redflag.py` | 紅旗偵測：關鍵字 + 否定 + 向量補充 |
| `backend/fixed_reply.py`、`backend/safety_text.py` | 不經 AI 的固定回覆；病患端安全文字與研究人員常用文字 |
| `backend/staff_notify.py`、`backend/staff_chat.py` | 通知研究人員；研究人員傳訊息給病患、電話紀錄 |
| `backend/service_hours.py` | 服務時段與放假日（時限只算服務時段） |
| `backend/workbench.py`、`backend/study.py`、`backend/stats.py` | 研究工作台、每週抽查；排除規則；匯出與資料字典 |
| `backend/ai_status.py` | AI 中斷與恢復的通知 |
| `backend/quality.py` | 回答品質閘 |
| `backend/llm_client.py` | LLM 供應商抽象（anthropic：Sonnet 5.5 / Opus 5.5；google；mock） |
| `backend/rag.py` | 向量檢索 |
| `backend/embedding.py` | 共用嵌入層，torch → ONNX 自動 fallback |
| `scripts/index_vault.py` | 從 Markdown 知識庫建立向量索引 |
| `frontend/index.html` | 單頁前端（登入 / 病患聊天 / 研究工作台） |

## 快速開始

```bash
# 1. 安裝套件
cd backend && pip install -r requirements.txt && cd ..

# 2. 設定 .env（專案根目錄；.env 不進版控）
cp .env.example .env
#    預設 LLM_PROVIDER=mock（演示模式，不需 API key）
#    正式收案：LLM_PROVIDER=anthropic + PRIMARY_MODEL=claude-sonnet-5-5（或 claude-opus-5-5）+ ANTHROPIC_API_KEY
#    （Google AI Studio 免費方案的條款允許用輸入資料改善產品，只能用於開發，不可用於真實病患）
#    正式環境務必設定：AUTH_SECRET（固定後重啟不會把大家登出）、
#                      ADMIN_PASSWORD（尚無管理者時，啟動會建立帳號 admin）

# 3. 建立向量索引（首次會下載嵌入模型）
python -X utf8 scripts/index_vault.py --rebuild

# 4.（可選）植入模擬案例：5 位虛構病患、兩週對話／症狀／警示／測驗
python -X utf8 scripts/seed_demo.py --reset

# 5. 啟動（本機遊玩可直接執行 start.ps1）
cd backend && python -X utf8 -m uvicorn main:app --port 8000

# 6. 瀏覽器開 http://localhost:8000
```

### 多科別

知識庫依科別分開：`knowledge/<科別>/manifest.json` 指定單張來源、緊急電話、紅旗擴充規則與症狀評估協定，
病患綁定科別後，檢索、紅旗與評估都依科別進行。新增科別不需改程式，見 [`docs/knowledge/新增科別說明.md`](docs/knowledge/新增科別說明.md)。

### 正式部署（Docker）

`docker compose --profile https up -d --build`：FastAPI＋Caddy（自動 HTTPS），資料、索引與模型放在 volume，
映像不含病患資料或密鑰。步驟、`.env` 設定、備份與上線前檢查清單見 [`docs/deploy/部署說明.md`](docs/deploy/部署說明.md)。

### 演示（不需 API key）

完整演示腳本見 [`docs/demo/演示腳本.md`](docs/demo/演示腳本.md)：9 個情境（一般問答、症狀評估、
升級警示、HIGH 紅旗、否定語境、自傷語意、知識庫外轉介、測驗前後測、研究者匯出），
每個情境給輸入原文與預期畫面。`python -X utf8 scripts/demo_dry_run.py` 會把全部情境自動跑一遍當彩排。

演示模式（`LLM_PROVIDER=mock`）只把「生成」換成本地規則從檢索段落組裝，紅旗／評估／RAG／品質閘／落庫
與正式模式完全相同；換真實模型只改 `.env`。

### 測試帳號（僅限本機）

本機要有帳號可登入，二擇一：
- 執行 `scripts/seed_demo.py --reset`：建立下列帳號與兩週模擬資料
- 或用 `start.ps1` 啟動（會設定 `DEMO_SEED=true`）：首次啟動只建立 P001／R001／A001

| 帳號 | 密碼 | 角色 |
|---|---|---|
| P001–P005 | patient123 | 病患（模擬，各有不同年齡／癌別／語氣） |
| R001 | research123 | 研究者 |
| A001 | admin123 | 管理者 |

> **正式環境預設不建立任何預設帳號。** 第一個管理者由 `.env` 的 `ADMIN_PASSWORD` 建立，
> 其餘帳號由管理者發放。

## 測試

```bash
cd backend
python -X utf8 test_security.py      # 資安回歸測試（對應資安審查各項）+ 前後端欄位契約
python -X utf8 test_redflag.py       # 紅旗 v2 回歸測試集（redflag_cases.json，與演示引擎共用）
python -X utf8 test_alerts.py        # 警示送達紀錄、未確認清單與確認、病患端安全文字
python -X utf8 test_staff_notify.py  # 緊急警示自動通知研究人員（LINE／email 為模擬，不連外）
python -X utf8 test_staff_chat.py    # 研究人員傳訊息給病患、回覆、沒回覆提醒打電話（LINE 為模擬）
python -X utf8 test_workbench.py    # 研究工作台：提問與回覆配對、要處理清單、核對與標記
python -X utf8 test_pain.py          # 止痛藥安全規則（不自行停藥）、呼吸變慢、用藥過量
python -X utf8 test_llm_claude.py    # Claude Sonnet 5.5 / Opus 5.5 串接（不呼叫 API）
python -X utf8 test_kb_update.py     # 知識庫同步（改版／停用單張）、引用核對、單張版本紀錄
python -X utf8 test_departments.py   # 多科別：設定檔、紅旗核心＋擴充、評估協定、依科別檢索
python -X utf8 test_phase1.py        # 地基單元測試（db/auth/redflag/quality）
python -X utf8 test_phase2.py        # 症狀追問
python -X utf8 test_phase3.py        # 研究統計與匯出
python -X utf8 test_quiz.py          # 知識測驗
python -X utf8 test_integration.py   # 整合測試（啟動/登入/紅旗/品質閘）
```

全部不需 API key，也不會呼叫外部 LLM。

## LINE 病患端

架構：**病患用 LINE**，研究者與管理者用網頁。兩個管道共用同一條處理流程（紅旗 → 症狀追問 → RAG）。

### 綁定流程

1. 管理者在工作台「病人管理」新增病患（只填代號與研究變項，**不收真名**）
2. 按「發通行碼」→ 畫面顯示 8 碼通行碼（如 `K7RM-4QXP`），**只顯示一次**，交給病患
3. 病患加入 LINE 官方帳號，在聊天室輸入通行碼 → 綁定完成，之後直接對話

通行碼 72 小時有效、限用一次；同一 LINE 帳號 15 分鐘內輸錯 5 次會暫時鎖定。

### 啟用

```bash
# .env
LINE_CHANNEL_SECRET=<LINE Developers → Basic settings>
LINE_CHANNEL_ACCESS_TOKEN=<LINE Developers → Messaging API → Issue>
EMERGENCY_CONTACT=請立即撥打 119，或聯絡血液腫瘤科 (02) 8792-7056   # 請與醫院確認
```

Webhook URL 填 `https://<你的網域>/line/webhook`（LINE 只接受 HTTPS）。兩個金鑰都沒設時，
這個端點會回 404，等同不存在。

- 居家病患沒有呼叫鈴，LINE 管道的緊急回覆改為撥打電話，且不承諾「護理師會回覆」
- 衛教回覆以 Flex 訊息送出，手機通知預覽只顯示「您有一則新的衛教回覆」，不露出症狀
- 尚未綁定的人若傳來急症訊息，仍會先給緊急指引

## 每人活動 LOG

- **病患 LOG**（研究者、管理者）：工作台「病人紀錄」選病患 →「活動紀錄」。對話、紅旗、症狀分數、測驗、
  LINE 綁定，以及**誰在何時看過他的資料**
- **人員操作紀錄**（僅管理者，「帳號與通知」下方）：每位研究者／管理者的登入、登入失敗、查看了誰、匯出了什麼、發了哪些通行碼

查看 LOG 這個動作本身也會被記錄。

## 換成 Claude Sonnet 5

```bash
# .env
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=<你的 key>
PRIMARY_MODEL=claude-sonnet-5
```

不需改任何程式。換 Sonnet 5 同時解決「免費 Google 方案會用對話訓練模型」的隱私問題。

## 安全須知

- **`.env` 不進版控**（`.gitignore` 已排除）。若曾外流過任何 API key，請立即至供應商後台撤銷重發。
- **`chroma_db/`、`models/`、`data/*.sqlite3` 不進版控** —— 向量庫可由 `scripts/index_vault.py` 重建，
  嵌入模型另行下載，SQLite 含病患資料絕不上傳。
- **身分一律來自登入 token**（網頁）或 LINE 綁定，請求內容不能自報病患代號。
  研究者頁、WebSocket 警示、匯出都需要研究者以上權限。
- 送進 LLM 的內容不含病患真名；警示推播只用假名代號。
- 完整資安審查與尚未處理的項目見 `Obsidian_Vault/專案管理/資安審查.md`。

## 藍圖

- **Phase 1**：持久化 + 紅旗 + 品質閘 + 認證 ✅
- **Phase 2**：ESAS-r 症狀結構化追問 → 分級升級紅旗 ✅
- **Phase 3a**：研究統計 + 去識別化 CSV 匯出（研究者專屬）✅
- **Phase 3b（本版）**：知識測驗前後測（`backend/quiz.py`）✅
- **資安與 LINE**：身分貫穿全系統、每人 LOG、LINE 通行碼綁定 ✅
- **Phase 3c**：主動定時回報、Telegram 主持人通知（需先申請 bot token）

### Phase 3b：知識測驗（`backend/quiz.py`）

前後測（pre/post）衡量衛教成效。題庫 `backend/quiz_bank.json` 由
`scripts/build_quiz_bank.py` 從 15 份單張的「護理指導評值」抽出（是非題 + 選擇題 + 正解），
研究用途經嚴格解析與人工校正（ONC-21 原件解答題號誤植已修正並註明）。

| 端點 | 用途 |
|---|---|
| `GET /quiz/topics` | 15 個可測驗主題 |
| `GET /quiz/{onc_code}` | 出題（**不含答案**，防作弊） |
| `POST /quiz/{onc_code}` | 提交作答，評分並存 `quiz_results`（phase=pre/post） |

病患端由聊天畫面右上 📝 進入測驗；研究者 `/stats/overview` 可看各主題 pre/post 平均分。

### Phase 3a：研究統計與匯出（`backend/stats.py`）

研究者/管理者專屬端點（帶 `X-Auth-Token`）：

| 端點 | 用途 |
|---|---|
| `GET /stats/overview` | 世代總覽：病患數、各症狀平均/嚴重度、紅旗數、回答品質分布 |
| `GET /stats/patient/{code}` | 個別病患症狀時間序列 |
| `GET /export/all.zip` | 全部去識別化 CSV＋資料字典＋匯出說明 |
| `GET /export/{table}.csv` | 單一 CSV；表與欄位定義在 `backend/stats.py` 的 `EXPORTS` |

**去識別化**：所有統計與匯出只用假名代號（P001…），永不輸出真實姓名。
研究者頁新增「症狀統計」與「CSV 匯出」區。設計見
[`docs/specs/2026-07-17-phase3a-stats-export-design.md`](docs/specs/2026-07-17-phase3a-stats-export-design.md)。

### Phase 2：症狀追問（`backend/assessment.py`）

病患**回報症狀**時，機器人先做一段簡短的 ESAS-r 0–10 評估再回應：

```
「我一直拉肚子」
  → 「聽起來您有腹瀉的不舒服…0 到 10 分您會給幾分？」
  → 「3 分」  → 「今天大概拉了幾次？」
  → 「一天七次」
     · 次數≥6 或分數≥7 → 升級紅旗、通知護理師
     · 否則           → 給 ONC-22 腹瀉衛教
```

分數落 `symptom_scores`（供第三期趨勢圖與研究匯出）。固定欄位驅動「問什麼」，
措辭用溫暖模板（不需 API key），LLM 潤飾與自由文字抽取列為後續強化。
支援 10 種化療症狀；發燒/出血/呼吸困難/自傷等由 Phase 1 紅旗直接攔截，不進評估。
設計見 [`docs/specs/2026-07-17-phase2-symptom-assessment-design.md`](docs/specs/2026-07-17-phase2-symptom-assessment-design.md)。
