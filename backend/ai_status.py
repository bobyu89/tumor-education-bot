"""
AI 服務是否正常：連續失敗時通知研究人員，恢復時再通知一次。

平常 AI 出錯，只有正在提問的病患看得到。金鑰失效或額度用完時每一則都會失敗，卻沒有人知道。
  - 10 分鐘內連續 3 次失敗，或一次金鑰／額度錯誤 → 記為中斷，通知一次，工作台顯示橫條。
  - 之後第一次成功回答 → 記為恢復，再通知一次。中斷期間不重複通知。
中斷狀態存資料庫（app_settings 的 ai_down）：重新啟動後不會再通知一次，恢復時也還通知得到。
通知不含任何病患資料。紅旗篩檢、症狀評估與緊急通知都不經過 AI，中斷時照常運作。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

import db
import staff_notify
from websocket_manager import manager

FAILS = 3
WINDOW = timedelta(minutes=10)
# 金鑰無效、沒有權限、額度用完、設定錯誤：再試也不會好，一次就通知。太忙（429）與對方故障（5xx）不算
_ACCOUNT = re.compile(r"^(?!429|5\d\d|timeout|connection).*(^401|^403|credit|billing|authentication|api[ _]?key|PRIMARY_MODEL)", re.I | re.S)
_fails: list[datetime] = []                  # 最近一次成功之後的失敗時間


def _now() -> datetime:
    return datetime.now(timezone.utc)


def status() -> dict | None:
    """工作台橫條用：{"since", "account"}；正常時回 None。account＝要檢查金鑰或額度。"""
    return db.get_setting("ai_down")


def failed(error: str) -> None:
    now, account = _now(), bool(_ACCOUNT.search(error))
    _fails[:] = [t for t in _fails if now - t <= WINDOW] + [now]
    if status() or not (account or len(_fails) >= FAILS):
        return
    db.set_setting("ai_down", {"since": now.isoformat(), "account": account}, "系統")
    db.log_event("ai_down", None, {"account": account}, actor="系統")
    _tell("系統異常", "AI 暫時無法回答病人的問題。危險症狀篩檢與緊急通知仍正常。"
          + ("請聯絡系統管理者，檢查 AI 服務的金鑰與額度。" if account else "恢復時會再通知您。"))


def succeeded() -> None:
    _fails.clear()
    if not status():
        return
    db.set_setting("ai_down", None, "系統")
    db.log_event("ai_recovered", None, {}, actor="系統")
    _tell("系統恢復", "AI 已經可以正常回答。中斷期間沒有回答到的問題，請登入管理系統，到「要檢查」查看。")


def _tell(subject: str, text: str) -> None:
    logging.warning("[ai] %s：%s", subject, text)
    staff_notify.run_in_background(staff_notify.notify_system(subject, text))
    staff_notify.run_in_background(manager.broadcast_event("UPDATED"))       # 開著的工作台馬上更新橫條
