"""
版本紀錄：目前用哪個 AI 模型、提示詞、緊急判斷規則、固定文字與衛教單張。

系統說明書寫「研究期間固定使用同一模型」。啟動時與單張上架／停用／退回後各算一次，和上一筆不同才新增一筆
config_versions；每則機器人回覆都記下當時的版本（messages.config_id），事後能說明哪一則回答是在什麼設定下產生的。

管理者在「收案前檢查」按「記住目前版本（開始收案）」後，之後有任何不同，首頁會提醒。只提醒、不阻擋：安全修正不能被擋下來。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from functools import lru_cache
from pathlib import Path

import db
import departments
import embedding
import kb
from config import settings

BACKEND = Path(__file__).resolve().parent
BASELINE = "baseline_config"                 # app_settings：開始收案時的 config_versions.id

NAMES = {"provider": "AI 供應商", "model": "AI 模型", "effort": "AI 思考深度", "max_tokens": "回答長度上限",
         "refusal_fallback": "拒答時改用別的模型", "inference_geo": "AI 運算地區", "kb_mode": "衛教資料給 AI 的方式",
         "embed_model": "搜尋衛教資料的模型", "prompt": "給 AI 的指示", "redflag": "緊急判斷規則",
         "assessment": "症狀詢問規則", "safety_text": "固定安全文字", "emergency_contact": "緊急聯絡方式", "program": "系統程式"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()[:12]


@lru_cache(maxsize=None)                     # 執行中的是啟動時載入的程式；之後檔案被換掉，要重新啟動才算換版
def _source(name: str) -> str:
    return (BACKEND / name).read_text(encoding="utf-8")


def _app_version() -> str:
    """映像檔版本（APP_VERSION）或 git 版本，只供人查對；是否有變動看 program（程式內容的指紋），兩者都沒有也能比對。"""
    if os.environ.get("APP_VERSION"):
        return os.environ["APP_VERSION"]
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=BACKEND, capture_output=True, text=True,
                              timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _leaflets(dept_id: str) -> dict[str, str]:
    """使用中的單張 {代碼: 版本#內容指紋}。版本號沒改、內容改了也看得出來。"""
    texts: dict[str, list] = {}
    for d in kb.full_docs(dept_id):
        texts.setdefault(d["code"], [d.get("doc_version", "")]).append(d["section"] + d["content"])
    return {code: f"{t[0]}#{_sha(''.join(t[1:]))[:6]}" for code, t in sorted(texts.items())}


def summary() -> dict:
    depts = departments.load_all()
    manifest = lambda key: json.dumps({i: getattr(d, key) for i, d in depts.items()}, ensure_ascii=False, sort_keys=True)
    mock = settings.LLM_PROVIDER == "mock"
    return {
        "provider": settings.LLM_PROVIDER, "model": "演示（沒有使用 AI）" if mock else settings.PRIMARY_MODEL,
        "effort": settings.LLM_EFFORT, "max_tokens": settings.LLM_MAX_TOKENS,
        "refusal_fallback": settings.ANTHROPIC_REFUSAL_FALLBACK, "inference_geo": settings.ANTHROPIC_INFERENCE_GEO,
        "kb_mode": kb.mode_for(settings.DEFAULT_DEPARTMENT), "embed_model": embedding.EMBED_MODEL,
        "prompt": _sha(_source("prompt.py")),
        "redflag": _sha(_source("redflag.py") + manifest("redflag")),
        "assessment": _sha(_source("assessment.py") + manifest("assessment")),
        "safety_text": _sha(_source("safety_text.py") + manifest("safety_text")),
        "emergency_contact": departments.get(settings.DEFAULT_DEPARTMENT).emergency_contact or settings.EMERGENCY_CONTACT,
        "program": _sha("".join(_source(p.name) for p in sorted(BACKEND.glob("*.py")) if not p.name.startswith("test"))),
        "leaflets": {i: _leaflets(i) for i in depts},
        "version": _app_version(),
    }


def _digest(s: dict) -> str:
    return _sha(json.dumps({k: v for k, v in s.items() if k != "version"}, ensure_ascii=False, sort_keys=True))


def record() -> int | None:
    """算出目前版本，和最後一筆不同才新增；之後存的機器人回覆都指到這一筆。失敗只記錄，不可讓系統停擺。"""
    try:
        s = summary()
        digest = _digest(s)
        with db.get_conn() as conn:
            last = conn.execute("SELECT id, digest FROM config_versions ORDER BY id DESC LIMIT 1").fetchone()
            db.CONFIG_ID = last["id"] if last and last["digest"] == digest else conn.execute(
                "INSERT INTO config_versions(ts, digest, summary) VALUES (?,?,?)",
                (db._now(), digest, json.dumps(s, ensure_ascii=False))).lastrowid
    except Exception:
        logging.exception("[config] 無法記錄目前版本")
        db.CONFIG_ID = None
    return db.CONFIG_ID


def _load(config_id: int | None) -> dict | None:
    if not config_id:
        return None
    with db.get_conn() as conn:
        row = conn.execute("SELECT id, ts, digest, summary FROM config_versions WHERE id=?", (config_id,)).fetchone()
    return {**dict(row), "summary": json.loads(row["summary"])} if row else None


def diff(old: dict, new: dict) -> list[str]:
    """兩個版本的差別，一行一項，直接顯示給管理者看。"""
    out = []
    for key, name in NAMES.items():
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        out.append(f"{name}有更動" if key in ("prompt", "redflag", "assessment", "safety_text", "program")
                   else f"{name}：{_plain(a)} → {_plain(b)}")
    for dept in sorted({*old.get("leaflets", {}), *new.get("leaflets", {})}):
        a, b = old.get("leaflets", {}).get(dept, {}), new.get("leaflets", {}).get(dept, {})
        for code in sorted({*a, *b}):
            if a.get(code) == b.get(code):
                continue
            va, vb = (x.split("#")[0] if x else "" for x in (a.get(code), b.get(code)))
            out.append(f"單張 {code}：" + ("新增" if code not in a else "停用" if code not in b
                                         else f"{va} → {vb}" if va != vb else "內容有更動"))
    return out


def _plain(v) -> str:
    return {"True": "是", "False": "否", "": "沒有", "None": "沒有"}.get(str(v), str(v))


def set_baseline(by: str) -> int | None:
    """記住目前版本，當作開始收案的版本。"""
    current = record()
    if current:
        db.set_setting(BASELINE, current, by)
        db.log_event("baseline_set", None, {"config_id": current}, actor=by)
    return current


def status() -> dict:
    """收案版本與目前版本。changes 為空＝相同；baseline 為 None＝還沒按過「開始收案」。"""
    base, now = _load(db.get_setting(BASELINE)), _load(db.CONFIG_ID)
    out = {"baseline": None, "current": None, "changes": []}
    if now:
        out["current"] = {"id": now["id"], "ts": now["ts"], "version": now["summary"].get("version", "")}
    if base:
        with db.get_conn() as conn:
            r = conn.execute("SELECT updated_by, updated_at FROM app_settings WHERE key=?", (BASELINE,)).fetchone()
        out["baseline"] = {"id": base["id"], "by": r["updated_by"], "at": r["updated_at"]}
        if now and now["digest"] != base["digest"]:
            out["changes"] = diff(base["summary"], now["summary"])
    return out
