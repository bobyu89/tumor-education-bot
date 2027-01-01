"""
Pydantic 資料模型定義
"""
from pydantic import BaseModel, Field
from typing import Literal, Optional
from datetime import datetime


class PatientProfile(BaseModel):
    patient_id: str
    name: Optional[str] = "病患"
    age: Optional[int] = None
    diagnosis: Optional[list[str]] = []
    medications: Optional[list[str]] = []
    education_level: str = "general"   # simple | general | detailed
    language: str = "zh-TW"
    department: Optional[str] = None   # 科別代號；None = 預設科別


class LoginRequest(BaseModel):
    account: str
    password: str


# 病患身分一律來自登入 token（網頁）或 LINE 綁定，請求 body 不再自報 patient_id
# —— 先前可以在 body 填任何代號冒用他人（資安審查 S3）。多送的欄位會被忽略。
class ChatRequest(BaseModel):
    message: str = Field(max_length=5000)          # 與 LINE 單則上限相同


class LeafletUpload(BaseModel):
    """管理者上傳單張。檔案以 base64 放在 JSON 裡（不需 multipart 套件）；欄位留空時沿用檔案或目前版本的值。"""
    dept: str
    filename: str = Field(max_length=200)
    content_b64: str = Field(max_length=15_000_000)
    code: str = ""
    title: str = ""
    topic: str = ""
    category: str = ""
    doc_version: str = ""
    source: str = ""


class LeafletDraftUpdate(BaseModel):
    code: Optional[str] = None
    title: Optional[str] = None
    topic: Optional[str] = None
    category: Optional[str] = None
    doc_version: Optional[str] = None
    source: Optional[str] = None
    body: Optional[str] = Field(default=None, max_length=500_000)
    reviewed: Optional[bool] = None


class LeafletAction(BaseModel):
    reviewed: bool = False
    note: str = Field(default="", max_length=500)
    version_id: Optional[int] = None   # 退回：指定版本；None = 院內原始版


class StaffContactCreate(BaseModel):
    """緊急警示的通知對象。line 不填 address，系統會發一次性代碼。"""
    label: str = Field(max_length=20)
    channel: Literal["line", "email"]
    address: Optional[str] = Field(default=None, max_length=254)


class StaffMessage(BaseModel):
    """研究人員從後台傳給病患的訊息。"""
    text: str = Field(max_length=2000)


class ReplyReview(BaseModel):
    """研究人員核對系統回覆的結果。"""
    verdict: Literal["ok", "issue"]
    note: str = Field(default="", max_length=300)
    seen: Optional[int] = None      # 畫面上看到的最後一筆核對 id（沒有則 0）；不帶就不檢查


class QuizSubmit(BaseModel):
    answers: dict            # {題號: 作答}，如 {"1": "O", "4": "3"}
    phase: str = "post"      # pre | post


class PatientCreate(BaseModel):
    pseudonym: str                       # P001 格式
    cancer_type: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    education_level: str = "general"     # simple | general | detailed
    department: Optional[str] = None     # 科別代號（GET /departments）；省略 = 預設科別


class ChatResponse(BaseModel):
    response: str
    sources: list[str]
    is_emergency: bool
    emergency_keywords: list[str]
    session_id: str
    timestamp: datetime
    quick_replies: list[str] = []      # 可點選的回覆（症狀評估的 0–10 分、次數）；空 = 自由輸入


class AlertEvent(BaseModel):
    patient_id: str
    patient_name: str
    message: str
    keywords: list[str]
    severity: str    # "high" | "medium"
    timestamp: datetime
