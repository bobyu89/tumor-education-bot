# 待確認單張（未啟用）

這裡的單張由院內 PDF 逐字轉成系統格式，**不在知識庫內，系統不會用來回答**。

| 代碼 | 單張 | 版本 | 不啟用的原因 |
|---|---|---|---|
| ONC-28 | 接受化學治療期間之自我照護 | 2024.08 六版 | 飲食建議和 ONC-21 衝突：ONC-28 要避免高油脂食物，ONC-21 建議冰淇淋、蛋糕、起司補充熱量 |

NSG-13 疼痛、ONC-05 化學治療簡介、ONC-06 靜脈注射注意事項已於 2026-12-30 啟用，
移到 `Obsidian_Vault/衛教知識庫/`。原件圖片（ONC-06 圖一至圖三、NSG-13 疼痛臉譜）沒有轉入。

啟用方式：檔案移到 `Obsidian_Vault/衛教知識庫/`、`rag_index` 改為 `true`、`tags` 改成對應主題，
執行 `scripts/index_vault.py`、`scripts/build_quiz_bank.py`、`scripts/build_pages.py`，
並更新寫死份數的測試與文件（含 IRB 系統說明書），再跑全部測試與 `scripts/eval_retrieval.py`。
