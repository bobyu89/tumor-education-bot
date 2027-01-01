#!/bin/sh
# 容器啟動：檢查必要設定 → 首次啟動建立向量索引 → 啟動 API（單一 worker）
set -eu
cd /app

fail() { echo "[entrypoint] 錯誤：$1" >&2; exit 1; }

# ── 正式環境必要設定 ──
# AUTH_SECRET 未設定時每次重啟都換密鑰，所有人會被登出；正式環境一律要求固定值
[ -n "${AUTH_SECRET:-}" ] || fail "未設定 AUTH_SECRET（請在 .env 設定一組長隨機字串，例如 openssl rand -hex 32）"
if [ "${DEMO_SEED:-false}" = "true" ]; then
  echo "[entrypoint] 警告：DEMO_SEED=true 會建立示範帳號（P001/R001/A001），正式環境請勿開啟" >&2
fi
if [ "${LLM_PROVIDER:-google}" = "google" ]; then
  echo "[entrypoint] 警告：LLM_PROVIDER=google（Google AI Studio）。免費方案條款允許用輸入資料改善產品，" \
       "不可用於真實病患；正式收案請設 LLM_PROVIDER=anthropic" >&2
fi

if [ "${LLM_PROVIDER:-google}" = "mock" ]; then
  echo "[entrypoint] 警告：LLM_PROVIDER=mock（演示模式），回答不是由 AI 產生。正式收案請設 LLM_PROVIDER=anthropic；" \
       "登入後到「帳號與通知」看「收案前檢查」" >&2
fi

# ── 每次啟動都同步向量索引（單張新增、改版、停用後重新部署即生效）──
# 首次啟動會下載兩個嵌入模型（檢索 + 紅旗，共約 0.9GB）並建立全部段落；之後只處理有變動的單張，沒變動時幾秒內完成。
# 換了檢索模型（EMBED_MODEL）時會自動整個重建。
# 同步若發現沒有任何可索引的單張會直接失敗，容器不會啟動（避免清空向量庫後照常服務）。
echo "[entrypoint] 同步衛教單張與向量索引…"
python -X utf8 scripts/index_vault.py

# ── 啟動 ──
# 必須是單一 worker：護理端 WebSocket 連線清單與 LINE 事件去重都在同一個行程內
cd backend
exec python -X utf8 -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1 \
     --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
