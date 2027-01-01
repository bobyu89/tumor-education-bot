"""
哪些資料納入研究分析。匯出、統計、圖表與抽查都用這裡的規則；待處理清單不套用（每個人的警示都要有人處理）。

排除三種：測試帳號（is_test）、退出且不同意使用已收集資料的人（exclude_data）、
綁錯人期間的訊息（line_bindings.revoked_reason='wrong_person'，從綁定到解除）。
"""
from __future__ import annotations

from typing import Callable

import db


def filter_data() -> Callable[[str, str | None], bool]:
    """回傳 keep(patient_code, ts)：這筆資料是否納入分析。ts 為 None 時只看人。"""
    with db.get_conn() as conn:
        out = {r["pseudonym"] for r in conn.execute("SELECT pseudonym FROM patients WHERE is_test=1 OR exclude_data=1")}
        wrong: dict[str, list[tuple[str, str]]] = {}
        for r in conn.execute("SELECT patient_code, bound_at, revoked_at FROM line_bindings WHERE revoked_reason='wrong_person'"):
            wrong.setdefault(r["patient_code"], []).append((r["bound_at"], r["revoked_at"]))

    def keep(code: str, ts: str | None = None) -> bool:
        return code not in out and not (ts and any(a <= ts <= b for a, b in wrong.get(code, [])))
    return keep
