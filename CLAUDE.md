# 腫瘤衛教機器人

針對化學治療病患的 RAG 衛教問答系統。後端 FastAPI（`backend/`），知識庫為 15 份血液腫瘤科
衛教單張向量化後存於 ChromaDB。詳見 [README.md](README.md) 與 [`docs/specs/`](docs/specs/)。

- 病患資料存於 SQLite（`backend/db.py`），身分與研究資料分表（去識別化）。**含病患資料的檔案（`.env`、`data/*.sqlite3`、`chroma_db/`、`models/`）絕不進版控。**
- 嵌入層 `backend/embedding.py`（ONNX，不需 torch）：檢索用 multilingual-e5-small（`EMBED_MODEL`，查詢／段落加 `query: `／`passage: ` 前綴），紅旗向量層固定用 MiniLM（門檻在該模型上校準，不跟著換）。索引記錄建庫模型，不一致時 `index_vault.py` 自動重建、`rag.py` 拒絕檢索。換模型前先跑 `scripts/eval_retrieval.py`，見 `docs/knowledge/檢索評估.md`。
- 測試不需 API key：`cd backend && python -X utf8 test_phase1.py`、`test_phase2.py`、`test_phase3.py`、`test_quiz.py`、`test_integration.py`、`test_redflag.py`、`test_alerts.py`、`test_staff_notify.py`、`test_staff_chat.py`、`test_workbench.py`、`test_pain.py`、`test_llm_claude.py`、`test_kb_update.py`、`test_departments.py`、`test_leaflets.py`、`test_cag.py`、`test_pii.py`、`test_deploy.py`（部署檔，用假的 docker）、`test_security.py`、`test_binding.py`、`test_logs.py`、`test_study_base.py`、`test_preflight.py`、`test_retrieval.py`（需已同步的索引）；演示引擎 `node scripts/test_pages_engine.js`。
- 知識庫交給模型的方式 `KB_MODE`：`auto`（預設：Anthropic Claude 且本科單張總字數 ≤ `CAG_MAX_CHARS` 用 cag，否則 rag；演示模式一律 rag）、`rag`（檢索相關段落）、`cag`（`backend/kb.py`：本科全部單張放進 system 固定前段，Claude prompt caching，`CACHE_TTL` 預設 1h）。messages 記錄快取用量與拒答類別（schema v7）。依據見 `docs/knowledge/RAG與CAG比較.md`；實測比較用 `scripts/live_llm_eval.py --kb rag cag`。
- 正式收案 LLM 為 Anthropic Claude Sonnet 5.5 或 Opus 5.5（`LLM_PROVIDER=anthropic`）；這兩個模型不接受 `temperature`，以 `LLM_EFFORT` 控制。
- 衛教知識庫以院內現行 15 份單張為準，不修改單張內容；範圍外問題由系統轉介。ONC-06（靜脈注射，使用者決定不納入）與 ONC-28（和 ONC-21 內容衝突）放在 `knowledge/hemato-oncology/待確認單張/`，不啟用。
- 止痛藥（單張 NSG-13）：單張寫副作用時「應即時停止使用該種藥物」，系統不轉述這一句（`prompt.SAFETY_BOUNDARY` 規則 2），回答提到止痛藥時由 `safety_text.painkiller_note` 固定附上「不要自行停藥、加量或減量，先聯絡醫療團隊」。改了要跑 `test_pain.py`。
- 科別：`knowledge/<科別>/manifest.json`（單張來源、緊急電話、紅旗擴充、症狀評估協定）；病患綁定科別，檢索、紅旗與評估都依科別。紅旗分「通用核心」（`redflag.py`）與「科別擴充」（manifest）。新增科別見 `docs/knowledge/新增科別說明.md`，不需改程式。
- 管理者可在網頁「衛教資料」一次放多個 Word／Markdown／PDF，系統自動讀編號、版本、章節並切段（讀不到編號時給 `DOC-01`…），核對後按「開始使用」（上架）、停用、退回；預覽的 `errors` 擋上架（含底下沒有內容的「## 標題」，切段時會消失），`confirm` 不擋但清單標「要您確認」；不可改成免核對自動上架（`backend/leaflets.py`，見 `docs/knowledge/單張管理後台.md`）：上架版本寫在 `data/leaflets/<科別>/<代碼>.md` 覆蓋層（同代碼優先於原始單張），版本紀錄在 `leaflet_versions`，上架即同步索引。
- 直接改 repo 單張時：新增、改版（改 frontmatter 的 `doc_version`）或停用（`rag_index: false`）後，執行 `python -X utf8 scripts/index_vault.py` 同步：舊版與停用單張的段落會被刪除，不需 `--rebuild`。引用核對用知識庫實際的單張代碼，不寫死代碼格式。
- 每週抽查（`workbench.spot_draw`）：每週一起算，第一次有人打開工作台時從前 7 天 `grounded` 且沒核對過的回答抽 `SPOT_CHECK_PER_WEEK`（10）則存進 `spot_checks`；不算「要處理」、不計入紅色數字。對照用的單張全文走 `GET /replies/{id}/leaflets`（`kb.leaflet_text`，盡量給回答當時的版本）。
- 匯出欄位與資料字典只定義在 `stats.EXPORTS`；排除規則只在 `study.filter_data()`（待處理清單不套用）；研究人員一律輸出成 R-1、R-2。
- 臨床審查表 `scripts/export_review.py`、獨立測試 `scripts/validate_cases.py`（不可寫入 `redflag_cases.json`）；兩者需要 openpyxl，正式環境不裝。
- 個資遮蔽規則單一來源是 `backend/pii.py`：病患說的話送進 LLM 前與匯出研究資料時都要經過它；本機資料庫保留原文。改規則要跑 `test_pii.py`（臨床數值不可被遮）。
- 紅旗漏接的第二道防線：模型輸出 `[緊急就醫]`（`prompt.EMERGENCY_MARK`）→ `chat_service` 回固定就醫指引並建立 HIGH 警示。給模型的急症清單（`SAFETY_BOUNDARY` 第 1 條）要和 `redflag.HIGH_PHYSICAL` 的類別、科別體溫門檻一致（`test_redflag.py` 檢查）；改了先用 `validate_cases.py docs/knowledge/AI緊急判斷_邊界句.csv --ai` 測（要金鑰、會花錢）。不可照 `緊急症狀測試句_2027-01.csv` 漏掉的句子去改。
- 緊急（HIGH）警示自動通知研究人員：`backend/staff_notify.py`，對象由管理者在網頁設定（`staff_contacts`，schema v8）；LINE 沿用同一個官方帳號，email 用 `SMTP_*`。通知內容只能有警示編號與時間（每日狀態通知只有件數、系統通知只有系統狀態），不可加入病患代號、症狀或對話。服務時段內過 `ALERT_SECOND_NOTICE_MIN`（45）分鐘沒有人聯絡，再通知一次；每個上班日 08:00 傳一則件數（沒有待處理也傳，沒收到代表系統可能停了）。
- 研究人員從後台傳訊息給病患：`backend/staff_chat.py`（`POST /alerts/{id}/message`，schema v9 `staff_messages`）。訊息不進 `messages`、不送外部 AI；病患在等待回覆期間說的第一句話視為回覆，照樣篩紅旗但回固定文字。緊急警示過 `STAFF_REPLY_WAIT_MIN`（60）分鐘沒回覆，提醒研究人員改打電話（病患回覆「還沒就醫」等之後再傳的訊息重新計時；回覆「已經就醫」「已經好多了」就不催）；這個時限與 `ALERT_SLA_HIGH_MIN`（60）都與同意書一致，改了要一起改。
- 時限只算服務時段（`backend/service_hours.py`：週一至週五 08:00–17:00，假日由管理者在網頁填，存 `app_settings`）；病患看到的時段文字寫在 `safety_text.SERVICE_HOURS`，兩邊不同時測試會失敗。
- 「有沒有聯絡上」只有一份規則：`staff_chat.annotate`（再次通知、逾時、畫面都用它；匯出用 `stats._contacts`，規則相同）。沒送到 LINE、網頁沒打開看過的訊息不算；回答別的問題（info、review）不算聯絡過緊急警示；自傷一定要最後一通電話接通才算。
- 綁錯人期間（`study.wrong_periods`）引起的警示標 `wrong_person`：不能傳訊息、不能和本人的警示一起結案，兩邊的電話與回覆互不相算；看的是原本那則訊息的時間。
- 症狀評估中途已知 7 分以上就沒有再回答（含只說「很痛」沒確認）：滿 2 小時由 `chat_service.finish_silent` 建立警示，不再傳訊息給病患。
- 電話紀錄（`contact_log`）只記帳號、時間、結果，只增不改；緊急警示結案必選結果（`alerts.outcome`）。自傷（`alerts.category='self_harm'`）一定要打電話，病患回覆不算聯絡上，結案要勾「已啟動院內自殺防治流程」（誤判除外）。研究人員的常用文字只放在 `safety_text.STAFF_TEMPLATES`。
- 不經 AI 的固定回覆在 `backend/fixed_reply.py`（道謝、問候、使用說明、找研究人員、退出研究；整句相符才算），順序在紅旗、回覆研究人員、進行中的評估之後。LINE 照片、語音等只記類型與時間。
- LINE 沒送到：原因存 `messages.delivery_error`，列入「要檢查」；緊急警示直接變「請打電話」。封鎖官方帳號記在 `line_bindings.blocked_at`（LINE 對封鎖的帳號仍回成功，不能只看傳送結果）。
- 症狀評估的程度詞只有一份：`assessment.DEGREE`（匯出給演示引擎）；`backend/severity_cases.json` 由 Python 與 node 測試共用。只用文字且判為 7 分以上時先確認一次。
- AI 中斷（`backend/ai_status.py`）：10 分鐘內失敗 3 次，或金鑰／額度錯誤，通知一次並在工作台顯示；恢復再通知一次。
- 帳號（`backend/auth.py`）：停用、重設密碼、改身分時 `token_version` 加一，舊登入與 WebSocket 立刻失效；至少留一位管理者。全部管理者都進不去時用 `scripts/reset_admin.py`。
- 病人管理（`backend/binding.py`）：解除綁定要選原因，「綁錯人」期間的訊息不納入分析、也不再給 AI；結束參加後傳來的話不存、不送 AI，像急症時仍給就醫指引。
- 收案前檢查（`backend/preflight.py`）只提醒、不擋。`backend/config_version.py` 記錄模型、提示詞、規則、固定文字與單張版本的組合（`config_versions`，`messages.config_id`）。`preflight.STUDY_MODEL` 與 `CONSENT_MIN` 要和 IRB 文件一起改。
- 工作台首頁 `GET /home`（`workbench.home`）：四種待辦（緊急 > 不舒服 > 沒答到 > 要檢查）互斥，加總等於「要處理」。`messages.channel`（schema v11）記錄 line／web，舊資料為空、不回推。每則訊息進來與回覆完成會推 `NEW_MESSAGE`／`REPLY_DONE`（只有代號與管道，沒有內容；緊急警示一定先推）。狀態顏色、圖示、文字成組定義在前端 `STATE`／`KIND`，顏色不可單獨使用；改按鈕或流程時，同頁的使用說明（`#view-help`）要一起改。
- 研究工作台（`frontend/index.html` 研究人員端，`backend/workbench.py`）：一筆＝病患一則提問＋系統回覆（`messages.reply_to`，schema v10；由 `db.CURRENT_TURN` 帶入）＋警示。已傳訊息、只能等病患回覆的暫時排在後面（`_waiting`，有時限）。按錯「已處理好了」用 `POST /alerts/{id}/reopen` 復原（等級、時限、打電話提醒都恢復）。核對結果存 `reply_reviews`；判為有問題時開一筆 `level=review` 警示，不是紅旗、不計入紅旗統計。未結案的警示一律要出現在「要處理」。
- 紅旗規則抓不到所有說法：2027-01 用沒看過的句子測，緊急句抓到 94／128（73%；改之前 41%），日常提問誤判 0／218，見 `docs/knowledge/緊急症狀辨識評估.md`。用過的句子都收進 `backend/redflag_cases.json`，所以它的通過率不能當成實際命中率；最後一批留在 `docs/knowledge/緊急症狀測試句_2027-01.csv`，不可收進去。規則再改，就要另寫一批才能重新估計。
- 紅旗比對順序：規則（`redflag.py`）→ 台語換成華語再比一次（`TAIGI`，新說法加在這裡，不必每條規則寫兩種）→ 語意比對（只和少數範例句比）。不要加「以前的事不算」「容易」這類壓制詞：會藏起真正的急症（「我去年得血癌 發燒39度」）。未綁定的 LINE 使用者只給就醫指引，不記錄、不通知，文字不可說會通知研究人員。
- 紅旗規則單一來源是 `backend/redflag.py`，病患端安全文字是 `backend/safety_text.py`；改了要跑 `python -X utf8 scripts/build_pages.py` 重建 `docs/demo_data.js`（演示引擎直接讀匯出的規則）。
- Cloudflare 測試部署：`deploy/cloudflare/`（Worker + 容器，網站密碼保護；硬碟暫時、只供測試），映像用根目錄 Dockerfile 加 `BAKE_MODELS=1`；步驟見 `docs/deploy/Cloudflare測試部署.md`。
- 演示不需 API key：`.env` 設 `LLM_PROVIDER=mock`；`scripts/seed_demo.py --reset` 植入模擬病患，`scripts/demo_dry_run.py` 彩排 9 個情境；腳本在 `docs/demo/演示腳本.md`。

## Agent skills

### Issue tracker

Issues live as GitHub issues in `bobyu89/tumor-education-bot`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical labels: `needs-triage` / `needs-info` / `ready-for-agent` / `ready-for-human` / `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context — `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
