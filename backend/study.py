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
        wrong = wrong_periods(conn)

    def keep(code: str, ts: str | None = None) -> bool:
        return code not in out and not (ts and within(wrong.get(code, []), ts))
    return keep


def wrong_periods(conn) -> dict[str, list[tuple[str, str]]]:
    """{病患代號: [(綁定時間, 解除時間)]}：這段時間用這個代號傳 LINE 的是別人。"""
    out: dict[str, list[tuple[str, str]]] = {}
    for r in conn.execute("SELECT patient_code, bound_at, revoked_at FROM line_bindings WHERE revoked_reason='wrong_person'"):
        out.setdefault(r["patient_code"], []).append((r["bound_at"], r["revoked_at"]))
    return out


def within(periods: list[tuple[str, str]], ts: str) -> bool:
    return any(a <= ts <= b for a, b in periods)


def wrong_alerts(conn, patient_code: str, periods: list[tuple[str, str]]) -> set[int]:
    """綁錯的人引起的警示：不是這位病患，不可以再用這個代號聯絡。看的是原本那則訊息的時間，不是警示的時間。
    同一段時間從網頁傳的是病患本人。"""
    if not periods:
        return set()
    return {r["id"] for r in conn.execute(
        "SELECT a.id, COALESCE(m.ts, a.ts) AS ts FROM alerts a LEFT JOIN messages m ON m.id = a.source_message_id "
        "WHERE a.patient_code=? AND COALESCE(m.channel, 'line') != 'web'", (patient_code,)) if within(periods, r["ts"])}
