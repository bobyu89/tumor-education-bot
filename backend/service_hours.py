"""
服務時段：週一至週五 08:00–17:00（台灣時間），國定假日除外。同意書與系統說明書都寫這個時段，改了要一起改。

假日由管理者在網頁輸入（app_settings 的 holidays，YYYY-MM-DD 清單）。時限只計算服務時段內經過的時間：
週五 16:50 的緊急警示，到下週一 08:50 才滿 1 小時。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import db

TW = timezone(timedelta(hours=8))
START, END = time(8), time(17)
DAY_MIN = (END.hour - START.hour) * 60        # 1 個工作日＝9 小時


def holidays() -> set[str]:
    return set(db.get_setting("holidays", []))


def parse_holidays(text: str) -> list[str]:
    """管理者貼上的假日清單（一行一個日期）→ 排序後的 YYYY-MM-DD。看不懂的行丟 ValueError，寫明是哪一行。"""
    days = set()
    for n, line in enumerate(text.splitlines(), 1):
        raw = line.strip()
        if not raw:
            continue
        try:
            y, m, d = raw.replace("/", "-").split("-")
            day = date(int(y), int(m), int(d))
        except ValueError:
            raise ValueError(f"第 {n} 行看不懂：「{raw[:20]}」。請寫成 2027-01-01，一行一個日期")
        if not 2020 <= day.year <= 2100:
            raise ValueError(f"第 {n} 行的年份不對：「{raw[:20]}」。請用西元年，例如 2027-01-01")
        days.add(day.isoformat())
    return sorted(days)


def _window(day: date) -> tuple[datetime, datetime]:
    return datetime.combine(day, START, TW), datetime.combine(day, END, TW)


def is_workday(day: date, off: set[str] | None = None) -> bool:
    return day.weekday() < 5 and day.isoformat() not in (holidays() if off is None else off)


def in_service(at: datetime, off: set[str] | None = None) -> bool:
    at = at.astimezone(TW)
    lo, hi = _window(at.date())
    return lo <= at < hi and is_workday(at.date(), off)


def minutes_between(start: datetime, end: datetime, off: set[str] | None = None) -> float:
    """start 到 end 之間，落在服務時段內的分鐘數。"""
    start, end = start.astimezone(TW), end.astimezone(TW)
    off = holidays() if off is None else off
    total, day = 0.0, start.date()
    while day <= end.date():
        if is_workday(day, off):
            lo, hi = _window(day)
            total += max(0.0, (min(end, hi) - max(start, lo)).total_seconds() / 60)
        day += timedelta(days=1)
    return total


def next_service(at: datetime, off: set[str] | None = None) -> datetime:
    """at 在服務時段內就回傳 at，否則回傳下一個上班時間。"""
    at = at.astimezone(TW)
    off = holidays() if off is None else off
    if in_service(at, off):
        return at
    day = at.date() if at.time() < START else at.date() + timedelta(days=1)
    for _ in range(366):                       # 假日清單輸入錯誤時不會無限迴圈
        if is_workday(day, off):
            return _window(day)[0]
        day += timedelta(days=1)
    return at
