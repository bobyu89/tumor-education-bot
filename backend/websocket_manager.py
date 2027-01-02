"""
WebSocket 連線管理：支援多位護理師同時監控
"""
from fastapi import WebSocket
import json

import auth


class NurseAlertManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket, user: dict | None = None):
        """user：驗證過的登入內容，每次推播前再確認一次仍有效。"""
        await websocket.accept()
        websocket.state.user, websocket.state.account = user, (user or {}).get("account")
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def close_account(self, account: str) -> None:
        """帳號停用、重設密碼或改身分時，這個人開著的畫面立刻停止收到推播。"""
        for conn in [c for c in self.active_connections if getattr(c.state, "account", None) == account]:
            self.disconnect(conn)
            try:
                await conn.close(code=1008)
            except Exception:
                pass          # 對方早已離線

    async def broadcast_event(self, kind: str, patient_code: str | None = None, channel: str | None = None) -> None:
        """一般訊息進來、系統回覆完成、有人處理了一筆（UPDATED）：請工作台重新整理清單。只送代號與管道，不送內容，也不算「已通知」。"""
        await self.broadcast_alert({"type": kind, "patient_id": patient_code, "channel": channel})

    async def broadcast_alert(self, alert_data: dict) -> int:
        """廣播提醒給所有在線的護理端連線，回傳「實際送達」的連線數。

        回傳 0 代表當下沒有任何人在線 —— 呼叫端必須據實記錄（notified_channels=[]），
        不可對病患宣稱「已通知」（2026-11 同儕審查 M2）。
        """
        message = json.dumps(alert_data, ensure_ascii=False)
        dead, delivered = [], 0
        for conn in list(self.active_connections):
            user = getattr(conn.state, "user", None)
            if user and not auth.live_user(user):        # 在伺服器以外重設了密碼（scripts/reset_admin.py）：舊畫面不可以再收到，也不算有人在線
                await self.close_account(user["account"])
                continue
            try:
                await conn.send_text(message)
                delivered += 1
            except Exception:
                dead.append(conn)
        for conn in dead:
            self.disconnect(conn)
        return delivered

    @property
    def connection_count(self) -> int:
        return len(self.active_connections)


manager = NurseAlertManager()
