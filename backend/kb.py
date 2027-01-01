"""
知識庫交給模型的方式：RAG（檢索相關段落）或 CAG（整個科別的單張全文，搭配 prompt caching）。

KB_MODE（config）：
  rag   每題檢索 RAG_TOP_K 段（rag.py）
  cag   每題提供本科全部單張（排除「參考資料」「護理指導評值」），固定前段由 Claude 快取
  auto  （預設）LLM 是 Anthropic Claude 且本科單張總字數 ≤ CAG_MAX_CHARS 用 cag，否則 rag
        （單張多的科別自動退回 RAG；演示模式 mock 一律 rag）。比較結果見 docs/knowledge/RAG與CAG比較.md

CAG 的單張來源與索引相同：repo 的原始單張＋管理後台上架的覆蓋層（停用的不放）。
後台上架、停用、退回時由 leaflets.sync_index() 呼叫 invalidate()，下一題就用新版。
"""
from __future__ import annotations

import threading

import db
import departments
import leaflets
from config import settings
from leaflets import index_vault

_cache: dict[str, list[dict]] = {}
_lock = threading.Lock()


def invalidate() -> None:
    with _lock:
        _cache.clear()


def full_docs(dept_id: str | None = None, code: str | None = None) -> list[dict]:
    """本科全部單張，每個章節一筆（欄位與 rag.query 的結果相同，品質核對與引用標記可共用）。
    code：只取某一份單張（症狀評估後的衛教）。"""
    dept = departments.get(dept_id)
    with _lock:
        if dept.id not in _cache:
            _cache[dept.id] = _load(dept)
        docs = _cache[dept.id]
    return [d for d in docs if code is None or d["code"] == code]


def _load(dept) -> list[dict]:
    docs = []
    for path, fm, body, _ in index_vault.collect_documents(dept.source_dir, leaflets.store_dir() / dept.id):
        if not fm.get("rag_index", False):
            continue
        code = fm.get("code") or path.stem.split()[0]
        topic = fm.get("topic", "")
        for name, text in _sections(body):
            docs.append({"content": text, "source": f"{code} {topic}".strip(), "code": code,
                         "section": name, "topic": topic, "category": fm.get("category", ""),
                         "doc_version": fm.get("doc_version", ""), "publisher": fm.get("source", ""),
                         "score": 1.0})
    docs.sort(key=lambda d: d["code"])   # 依代碼排序且穩定：快取前綴每次都一樣
    return docs


def _sections(body: str) -> list[tuple[str, str]]:
    """AI 讀得到的章節：[(標題, 文字)]，不含參考資料與測驗題。"""
    parts = ((name, index_vault.clean_markdown(content)) for name, content in index_vault.split_sections(body)
             if not index_vault.is_excluded(name))
    return [(name, text) for name, text in parts if text]


def leaflet_text(dept_id: str, code: str, version: str | None, at: str) -> dict | None:
    """研究人員核對回答時對照的單張內容。找得到回答當時（at）的版本就給那一版（same=True），
    否則給目前的內容並由畫面註明。完全找不到回傳 None。"""
    with db.get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT doc_version, published_at, markdown FROM leaflet_versions WHERE dept=? AND code=? "
            "AND source_format != 'retire' AND published_at IS NOT NULL ORDER BY published_at", (dept_id, code))]
    uploaded = [(r["published_at"], *index_vault.parse_frontmatter(r["markdown"])) for r in rows if version and r["doc_version"] == version]
    builtin = leaflets._builtin(dept_id).get(code)
    found = next(((fm, body) for ts, fm, body in reversed(uploaded) if ts <= at), None)
    if not found and version and builtin and builtin[0].get("doc_version") == version:
        found = builtin[:2]
    if not found and uploaded:                 # 退回舊版會更新上架時間，所以同版本但時間較晚的也算
        found = uploaded[0][1:]
    same = found is not None
    if not found:
        cur = leaflets.current(dept_id, code)
        if cur and cur["fm"].get("rag_index"):
            found = cur["fm"], cur["body"]
        elif rows:                             # 已停用：給最後上架過的內容
            found = index_vault.parse_frontmatter(rows[-1]["markdown"])
        elif builtin:
            found = builtin[:2]
        else:
            return None
    fm, body = found
    return {"code": code, "title": fm.get("topic") or fm.get("title", ""), "doc_version": fm.get("doc_version", ""),
            "recorded_version": version or "", "same": same,
            "text": "\n\n".join(f"【{name}】\n{text}" for name, text in _sections(body))}


def total_chars(dept_id: str | None = None) -> int:
    return sum(len(d["content"]) for d in full_docs(dept_id))


def mode_for(dept_id: str | None = None) -> str:
    """CAG 只用在 Anthropic Claude（靠 prompt caching 壓低費用）；演示模式（mock）只支援 RAG。"""
    mode = (settings.KB_MODE or "rag").lower()
    provider = (settings.LLM_PROVIDER or "").lower()
    if provider == "mock":
        return "rag"
    if mode == "auto":
        return "cag" if provider == "anthropic" and total_chars(dept_id) <= settings.CAG_MAX_CHARS else "rag"
    return mode if mode in ("rag", "cag") else "rag"
