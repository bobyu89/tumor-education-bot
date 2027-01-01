"""
單張管理：管理者放檔案 → 自動讀出編號、標題、版本與章節 → 核對 → 上架／停用／退回舊版。

- 上架中的單張寫在 data/leaflets/<科別>/<代碼>.md（覆蓋層）：同代碼時取代 repo 裡的原始單張，
  frontmatter rag_index: false 表示停用。scripts/index_vault.py 啟動時也讀這裡，重啟後狀態不變。
- 每一版（含草稿）都記在 leaflet_versions，原始上傳檔存在 data/leaflets/_files/，可下載核對。
- 上架、停用、退回後立刻同步向量索引（舊版段落刪除），下一則病人提問就用新版。

單張內容照院內核可版本：系統只做格式轉換（Word、PDF → Markdown），不改寫。
預覽會比對「原檔轉出的文字」與「最後要上架的文字」，管理者在預覽裡調整了章節標記以外的內容時會提醒。
PDF 轉文字常有斷行與表格錯亂，必須勾選「已核對」才能上架。
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import io
import re
import sys
import threading
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import db
import departments

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import index_vault  # noqa: E402

MAX_BYTES = 10 * 1024 * 1024
FORMATS = {".md": "md", ".markdown": "md", ".txt": "md", ".docx": "docx", ".pdf": "pdf"}
# 與 quality._PAREN_CODE 一致：回答中的（代碼）才偵測得到
CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}-\d{1,4}$")
META_FIELDS = ("code", "title", "topic", "category", "doc_version", "source")
_LABEL = {"code": "編號", "title": "標題", "doc_version": "版本"}

_lock = threading.Lock()   # 上架／停用／退回與索引同步一次只做一件


class LeafletError(ValueError):
    """管理者可以修正的問題（回 400）。"""


# ── 存放位置（跟著 db.DB_PATH，測試換資料庫時一起換）──────────────
def store_dir() -> Path:
    return db.DB_PATH.parent / "leaflets"


def _overlay_path(dept: str, code: str) -> Path:
    return store_dir() / dept / f"{code}.md"


def _original_path(version_id: int, fmt: str) -> Path:
    return store_dir() / "_files" / f"{version_id}.{fmt}"


# ── 格式轉換 ──────────────────────────────────────────────────────
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


_LIST_MARK = re.compile(r"[（(]?([一二三四五六七八九十壹貳參肆伍陸柒捌玖拾\d]+|[A-Za-z])[、.．)）]|[①-⑳]")


def docx_to_markdown(data: bytes) -> str:
    """Word → Markdown（只用標準函式庫）。標題樣式 → ## 章節，清單 → 「- 」，表格每列一行。
    全文只有一個最上層標題時當成單張標題（#）。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        doc = ET.fromstring(zf.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        raise LeafletError(f"無法讀取 Word 檔（請確認是 .docx，不是舊版 .doc）：{e}") from e

    style_level: dict[str, int] = {}
    if "word/styles.xml" in zf.namelist():
        for st in ET.fromstring(zf.read("word/styles.xml")).iter(f"{_W}style"):
            sid = st.get(f"{_W}styleId", "")
            name = (st.find(f"{_W}name").get(f"{_W}val", "") if st.find(f"{_W}name") is not None else "").lower()
            lvl = st.find(f"{_W}pPr/{_W}outlineLvl")
            m = re.search(r"(?:heading|標題)\s*(\d)", name)
            if lvl is not None:
                style_level[sid] = int(lvl.get(f"{_W}val", "9"))
            elif m:
                style_level[sid] = int(m.group(1)) - 1
            elif name == "title":
                style_level[sid] = -1

    def para_text(p) -> str:
        out = []
        for node in p.iter():
            if node.tag == f"{_W}t":
                out.append(node.text or "")
            elif node.tag == f"{_W}tab":
                out.append(" ")
            elif node.tag in (f"{_W}br", f"{_W}cr"):
                out.append("\n")
        return "".join(out).strip()

    numbered: set[int] = set()                      # Word 自動編號的標題（文字裡看不到「一、」）
    items: list[tuple[str, int | None, str]] = []   # (種類, 標題層級, 文字)
    body = doc.find(f"{_W}body")
    for el in list(body) if body is not None else []:
        if el.tag == f"{_W}p":
            text = para_text(el)
            if not text:
                continue
            ppr = el.find(f"{_W}pPr")
            level = None
            is_list = False
            if ppr is not None:
                ps = ppr.find(f"{_W}pStyle")
                if ps is not None:
                    level = style_level.get(ps.get(f"{_W}val", ""))
                ol = ppr.find(f"{_W}outlineLvl")
                if ol is not None:
                    level = int(ol.get(f"{_W}val", "9"))
                is_list = ppr.find(f"{_W}numPr") is not None
            if level is not None and level < 9:
                if is_list:
                    numbered.add(len(items))
                items.append(("h", level, text))
            else:
                items.append(("li" if is_list else "p", None, text))
        elif el.tag == f"{_W}tbl":
            for tr in el.iter(f"{_W}tr"):
                cells = [" ".join(para_text(p) for p in tc.iter(f"{_W}p")).strip() for tc in tr.iter(f"{_W}tc")]
                cells = [c for c in cells if c]
                if cells:
                    items.append(("p", None, "｜".join(cells)))

    levels = sorted({lv for kind, lv, _ in items if kind == "h"})
    title_level = section_level = None
    if levels:
        top = levels[0]
        tops = [i for i, (k, lv, _) in enumerate(items) if k == "h" and lv == top]
        first, after = tops[0], items[tops[0] + 1: tops[0] + 2]
        if len(tops) == 1 and len(levels) > 1:
            title_level, section_level = top, levels[1]
        elif len(tops) > 1 and after and after[0][:2] == ("h", top) and not _LIST_MARK.match(items[first][2]) and first not in numbered:
            section_level = top                  # 單張名稱和章節用了同一種標題樣式：第一個當名稱，不是空的章節
            items[first] = ("title", None, items[first][2])
        else:
            section_level = top

    lines: list[str] = []
    for kind, lv, text in items:
        text = text.replace("\n", "  \n")
        if kind == "title" or (kind == "h" and lv == title_level):
            lines += [f"# {text}", ""]
        elif kind == "h" and lv == section_level:
            lines += [f"## {text}", ""]
        elif kind == "li":
            lines.append(f"- {text}")
        else:
            if lines and lines[-1].startswith("- "):
                lines.append("")
            lines += [text, ""]
    return "\n".join(lines).strip() + "\n"


def _docx_margins(data: bytes) -> str:
    """Word 的頁首與頁尾文字（不進內文，只用來找代碼與版本）。"""
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if re.match(r"word/(header|footer)\d*\.xml$", name):
                for p in ET.fromstring(zf.read(name)).iter(f"{_W}p"):
                    out.append("".join(t.text or "" for t in p.iter(f"{_W}t")))
    return "\n".join(out)


_BULLET = re.compile(r"^([•●○■□◆◇▪\-\*‧・]|\(?[0-9０-９]{1,2}[\.、\)）]|[（(]?[一二三四五六七八九十]{1,3}[、\.）)])")
_SENT_END = "。！？：；」）!?:;"
_PAGE_NO = re.compile(r"^(第?\s*\d+\s*(頁|/\s*\d+)?|\d+\s*/\s*\d+|page\s*\d+)$", re.I)


# 院內單張每頁的頁首與頁尾（頁尾帶頁碼，逐頁不同，不能只靠「重複行」判斷）
_LEAFLET_HEADER = re.compile(r"^護理指導資訊\s*[A-Z]{2,4}-\d+$")
# 章節標題：「一、…」開頭、沒有句末標點的短行，以及每份單張固定有的兩節。用 13 份院內 PDF 核對過，標題都認得出來
_PDF_HEADING = re.compile(r"^[一二三四五六七八九十]{1,3}、[^。；;]{2,40}$|^(參考資料|參考文獻|護理指導評值)[：:]?$")
_LEAFLET_FOOTER = re.compile(r"^\d+-[A-Z]{2,4}-\d+\s*[（(].*審核通過.*[）)]\s*-?\s*\d+\s*-?$")
# 院內 PDF 用符號字型畫的項目符號與箭頭，抽出來是私用區字元
_SYMBOL_FONT = {0xF09D: "", 0xF0F0: "⇨"}


def _standard_chars(text: str) -> str:
    """相容漢字（外觀相同、編碼不同，如 U+F9C1「療」）換成標準字，否則檢索與關鍵字比對會漏。
    只動這些字，不對整份做 NFKC，以免改到全形標點。"""
    return "".join(
        unicodedata.normalize("NFKC", ch) if "\uf900" <= ch <= "\ufaff" or "\u2e80" <= ch <= "\u2fdf"
        else _SYMBOL_FONT.get(ord(ch), ch)
        for ch in text
    )


def empty_sections(md: str) -> list[str]:
    """底下沒有內容的「## 標題」。條列「一、發燒」「二、嘔吐」會長得像章節標題，切段時整行會被丟掉，病人就讀不到。
    不自動改：改錯歸屬會把「不可以吃」的清單放到「可以吃」底下，所以擋下來請人確認。"""
    lines = [ln for ln in md.splitlines() if not ln.startswith("# ")]      # 「# 」不會進知識庫，不算內容
    return [ln[3:].strip() for i, ln in enumerate(lines) if ln.startswith("## ") and not index_vault.is_excluded(ln[3:])
            and next((x for x in lines[i + 1:] if x.strip()), "## ").startswith("## ")]


def dropped_headings(md: str, title: str = "") -> list[str]:
    """除了開頭的文件標題，其他「# 標題」切段時會消失（章節要用「## 」）。例如「# 不可以吃」不見了，清單就會接到「可以吃」後面。"""
    lines = [ln for ln in md.splitlines() if ln.strip()]
    return [ln[2:].strip() for i, ln in enumerate(lines) if i and ln.startswith("# ") and ln[2:].strip() != title]


def pdf_to_markdown(data: bytes) -> str:
    """PDF → 文字段落。去掉每頁重複的頁首頁尾與頁碼，把句子中間的斷行接回去，認得出來的章節標題加上 ##
    （「參考資料」「護理指導評值」要成為獨立章節，才不會被當成衛教內容放進知識庫）。"""
    pages = _pdf_pages(data)
    return _pages_to_markdown(pages)


def _pdf_pages(data: bytes) -> list[str]:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = [_standard_chars(page.extract_text() or "") for page in reader.pages]
    except ImportError as e:
        raise LeafletError("伺服器沒有安裝 pypdf，無法讀取 PDF") from e
    except Exception as e:   # pypdf 對損毀檔會丟各種例外
        raise LeafletError(f"無法讀取 PDF：{type(e).__name__}: {e}") from e
    if not any(p.strip() for p in pages):
        raise LeafletError("PDF 裡沒有文字（可能是掃描圖檔），請改上傳 Word 或文字版 PDF")
    return pages


def _pages_to_markdown(pages: list[str]) -> str:
    page_lines = [[ln.strip() for ln in p.splitlines()] for p in pages]
    repeated: set[str] = set()
    if len(pages) >= 3:   # 出現在六成以上頁面的同一行 = 頁首頁尾
        counts: dict[str, int] = {}
        for lines in page_lines:
            for ln in set(lines):
                if ln:
                    counts[ln] = counts.get(ln, 0) + 1
        repeated = {ln for ln, n in counts.items() if n >= 0.6 * len(pages)}

    paras: list[str] = []
    cur = ""
    for lines in page_lines:
        for ln in lines:
            if (not ln or ln in repeated or _PAGE_NO.match(ln)
                    or _LEAFLET_HEADER.match(ln) or _LEAFLET_FOOTER.match(ln)):
                if not ln and cur:
                    paras.append(cur); cur = ""
                continue
            if _PDF_HEADING.match(ln):
                if cur:
                    paras.append(cur); cur = ""
                paras.append("## " + ln.rstrip("：:"))
                continue
            if cur and (_BULLET.match(ln) or cur[-1] in _SENT_END):
                paras.append(cur); cur = ln
            elif cur:
                sep = " " if re.match(r"[A-Za-z0-9]", ln[0]) and re.match(r"[A-Za-z0-9,.]", cur[-1]) else ""
                cur += sep + ln
            else:
                cur = ln
    if cur:
        paras.append(cur)
    # 第一行是短標題、後面還有內容：當成單張標題，不要自成一個只有標題的段落
    if len(paras) > 1 and len(paras[0]) <= 40 and paras[0][-1] not in _SENT_END and not paras[0].startswith("#") \
            and not _BULLET.match(paras[0]):
        paras[0] = "# " + paras[0]
    return "\n\n".join(paras) + "\n"


def convert(filename: str, data: bytes) -> tuple[str, dict, str, str]:
    """回傳 (格式, 檔案內 frontmatter, 內文 Markdown, 用來找代碼與版本的原始文字)。"""
    fmt = FORMATS.get(Path(filename).suffix.lower())
    if not fmt:
        raise LeafletError("只接受 Word（.docx）、Markdown（.md）或 PDF")
    if len(data) > MAX_BYTES:
        raise LeafletError("檔案超過 10 MB")
    if fmt == "md":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise LeafletError("Markdown 檔需為 UTF-8 編碼") from e
        fm, body = index_vault.parse_frontmatter(text.replace("\r\n", "\n").replace("\r", "\n"))
        return fmt, fm, body.strip() + "\n", body
    if fmt == "docx":
        body = docx_to_markdown(data)
        return fmt, {}, body, _docx_margins(data) + "\n" + body
    pages = _pdf_pages(data)
    return fmt, {}, _pages_to_markdown(pages), "\n".join(pages)


# ── 自動讀出單張資料：使用者只要放檔案，不必先填表 ───────────────
# 只認頁首與頁尾：整行就是「護理指導資訊 ONC-21」，或「46-ONC-21（…審核通過…）」。內文提到別份單張不算
_CODE_IN_TEXT = re.compile(r"^[ \t]*護理指導資訊[ \t]*([A-Z]{2,4}-\d{1,4})[ \t]*$"
                           r"|^[ \t]*\d+-([A-Z]{2,4}-\d{1,4})[ \t]*[（(].*審核通過", re.M)
_CODE_IN_NAME = re.compile(r"(?<![A-Za-z])([A-Za-z]{2,4}-\d{1,4})(?!\d)")
# 院內頁尾：「2010.06 …審核通過、2026.03）」或「…審核通過、2024.08 六版)」。其他文件要寫明第幾版才認
_VERSION = re.compile(r"審核通過[、，,\s]*(\d{4}\.\d{1,2})\s*([一二三四五六七八九十]{1,3}版)?\s*[）)]"
                      r"|(\d{4}\.\d{1,2})\s*([一二三四五六七八九十]{1,3}版)\s*[）)]")
FILE_CODE = "檔案裡的編號："   # 草稿的 note：檔案自己寫的編號和使用的編號不同時記下來，核對時提醒
UPLOAD_DATE = "上傳"        # 找不到版次時用「2027.01.01 上傳」當版本


def _name_code(dept_id: str, stem: str) -> re.Match | None:
    """檔名裡的代碼。只認這個科別已經在用的開頭（ONC、NSG…）與 DOC，「ver-2」「PD-1」「CA-125」不是代碼。"""
    with db.get_conn() as conn:
        codes = {r["code"] for r in conn.execute("SELECT DISTINCT code FROM leaflet_versions WHERE dept=?", (dept_id,))}
    known = {c.split("-")[0] for c in codes | set(_builtin(dept_id))} if departments.exists(dept_id) else set()
    return next((m for m in _CODE_IN_NAME.finditer(stem) if m.group(1).upper().split("-")[0] in known | {"DOC"}), None)


def detect_meta(dept_id: str, filename: str, raw: str, body: str) -> dict[str, tuple[str, str]]:
    """{欄位: (值, 從哪裡讀到)}。讀不到的欄位不猜，只有代碼與版本會給可追溯的預設值。"""
    found: dict[str, tuple[str, str]] = {}
    stem = Path(filename).stem.strip()
    codes = [a or b for a, b in _CODE_IN_TEXT.findall(raw)]
    name_code = _name_code(dept_id, stem)
    if codes:
        found["code"] = (Counter(codes).most_common(1)[0][0], "檔案的頁首頁尾")
    elif name_code:
        found["code"] = (name_code.group(1).upper(), "檔名")
    m = _VERSION.search(raw)
    if m:
        found["doc_version"] = (" ".join(x for x in m.groups() if x), "檔案的頁尾")
    h1 = re.search(r"^# +(.+)$", body, re.M)
    title = (stem.replace(name_code.group(1), "", 1) if name_code else stem).strip(" -_－—")
    if h1:
        found["title"] = (h1.group(1).strip(), "檔案裡的標題")
    elif title:
        found["title"] = (title, "檔名")
    return found


def _next_code(dept_id: str) -> str:
    """沒有院內編號的文件：依序給 DOC-01、DOC-02…（含草稿，避免同時上傳撞號）。"""
    with db.get_conn() as conn:
        used = {r["code"] for r in conn.execute(
            "SELECT DISTINCT code FROM leaflet_versions WHERE dept=? AND status != 'discarded'", (dept_id,))}
    used |= set(_builtin(dept_id))
    return next(c for c in (f"DOC-{n:02d}" for n in range(1, 10000)) if c not in used)


def _usual_category(dept_id: str) -> str:
    cats = [fm.get("category") for fm, _, _ in _builtin(dept_id).values() if fm.get("category")]
    return max(set(cats), key=cats.count) if cats else "衛教"

# ── 內文比對：只允許調整格式，不改內容 ───────────────────────────
_FORMAT_CHARS = re.compile(r"[\s#*>\-_=`|｜]+")


def _normalized(md: str) -> str:
    return _FORMAT_CHARS.sub("", md)


def text_changes(original: str, final: str) -> dict:
    """原檔轉出的文字 vs 要上架的文字，忽略空白與 Markdown 符號後的增刪字數。"""
    a, b = _normalized(original), _normalized(final)
    if a == b:
        return {"added": 0, "removed": 0, "samples": []}
    added = removed = 0
    samples = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        removed += i2 - i1
        added += j2 - j1
        if len(samples) < 5:
            samples.append({"removed": a[i1:i2][:40], "added": b[j1:j2][:40]})
    return {"added": added, "removed": removed, "samples": samples}


# ── frontmatter ───────────────────────────────────────────────────
def compose(meta: dict, body: str, rag_index: bool = True) -> str:
    lines = ["---"]
    for k in META_FIELDS:
        v = str(meta.get(k) or "").replace("\n", " ").strip()
        if v:
            lines.append(f"{k}: {v}")
    lines += [f"rag_index: {'true' if rag_index else 'false'}", "---", ""]
    return "\n".join(lines) + body.strip() + "\n"


def _clean_meta(meta: dict) -> dict:
    out = {k: str(meta.get(k) or "").replace("\n", " ").strip() for k in META_FIELDS}
    out["code"] = out["code"].upper()
    if not out["topic"]:
        out["topic"] = out["title"]
    return out


# ── 目前生效的單張 ───────────────────────────────────────────────
def _dept(dept_id: str):
    if not departments.exists(dept_id):
        raise LeafletError(f"未知的科別：{dept_id}")
    return departments.get(dept_id)


def _builtin(dept_id: str) -> dict[str, tuple[dict, str, str]]:
    """repo 裡的原始單張：{代碼: (frontmatter, 內文, 檔名)}。"""
    out = {}
    for path, fm, body, _ in index_vault.collect_documents(_dept(dept_id).source_dir, None):
        out[fm.get("code") or path.stem.split()[0]] = (fm, body, path.name)
    return out


def current(dept_id: str, code: str) -> dict | None:
    """這個代碼目前生效的版本（覆蓋層優先），沒有則 None。"""
    p = _overlay_path(dept_id, code)
    if p.exists():
        fm, body = index_vault.parse_frontmatter(p.read_text(encoding="utf-8"))
        return {"fm": fm, "body": body, "origin": "uploaded"}
    b = _builtin(dept_id).get(code)
    if b:
        return {"fm": b[0], "body": b[1], "origin": "builtin", "file": b[2]}
    return None


def list_leaflets(dept_id: str, chunk_counts: dict[str, int] | None = None) -> list[dict]:
    builtin = _builtin(dept_id)
    codes = set(builtin)
    od = store_dir() / dept_id
    if od.is_dir():
        codes |= {p.stem for p in od.glob("*.md")}
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT code, id, status, published_by, published_at FROM leaflet_versions "
            "WHERE dept=? AND status IN ('published','retired') ORDER BY id", (dept_id,)).fetchall()
        drafts = {r["code"]: r["n"] for r in conn.execute(
            "SELECT code, COUNT(*) n FROM leaflet_versions WHERE dept=? AND status='draft' GROUP BY code",
            (dept_id,))}
    latest = {r["code"]: dict(r) for r in rows}
    out = []
    for code in sorted(codes):
        cur = current(dept_id, code)
        fm = cur["fm"]
        row = latest.get(code)
        out.append({
            "code": code, "title": fm.get("title", ""), "topic": fm.get("topic", ""),
            "category": fm.get("category", ""), "doc_version": fm.get("doc_version", ""),
            "active": bool(fm.get("rag_index", False)),
            "origin": cur["origin"],
            "version_id": row["id"] if row and cur["origin"] == "uploaded" else None,
            "updated_by": row["published_by"] if row and cur["origin"] == "uploaded" else None,
            "updated_at": row["published_at"] if row and cur["origin"] == "uploaded" else None,
            "has_builtin": code in builtin,
            "chunks": (chunk_counts or {}).get(code),
            "drafts": drafts.get(code, 0),
        })
    return out


# ── 預覽 ──────────────────────────────────────────────────────────
_counter = None


def _count_tokens(text: str) -> int:
    global _counter
    if _counter is None:
        _counter = index_vault.get_token_counter()
    return _counter(text)


def _version_month(version: str) -> tuple[int, int] | None:
    """版本開頭的年月；不是「YYYY.MM」開頭時回 None（不猜）。"""
    m = re.match(r"(\d{4})[./-](\d{1,2})", version or "")
    return (int(m[1]), int(m[2])) if m else None


def preview(dept_id: str, meta: dict, body: str, extracted: str, fmt: str, reviewed: bool,
            filename: str = "", file_code: str = "") -> dict:
    """章節、段落與阻擋上架的問題（errors）／提醒（warnings）。"""
    errors, warnings = [], []
    if not CODE_RE.match(meta["code"]):
        errors.append("單張代碼格式需為「英文字母開頭＋連字號＋數字」，例如 ONC-41、CV-01")
    for k, label in (("title", "標題"), ("category", "分類"), ("doc_version", "版本")):
        if not meta[k]:
            errors.append(f"請填寫{label}")
    cur = current(dept_id, meta["code"]) if CODE_RE.match(meta["code"]) else None
    if cur and cur["fm"].get("rag_index") and cur["fm"].get("doc_version", "") == meta["doc_version"]:
        errors.append(f"版本「{meta['doc_version']}」與目前使用中的版本相同，不需要更換；內容真的有改才上傳，並更新版本欄位")
    if not cur:
        warnings.append(f"{meta['code']} 是新增的資料，目前沒有這個編號。啟用後病人的回答就會引用它，"
                        "請先確認已經院內核可；IRB 核准的單張清單若有增加，要先確認是否送修正案")
    old, new = _version_month(cur["fm"].get("doc_version", "")) if cur else None, _version_month(meta["doc_version"])
    older = bool(old and new and new < old and cur["fm"].get("rag_index"))
    # confirm：不擋，但清單要標「要您確認」，不能直接一鍵開始使用
    confirm = []
    if older:
        confirm.append(f"這份（{meta['doc_version']}）比目前使用中的（{cur['fm']['doc_version']}）舊，請確認沒有拿錯檔案")
    if cur and meta["doc_version"].endswith(UPLOAD_DATE):
        confirm.append(f"檔案裡找不到版次，先用上傳日期代替。請確認這份比目前使用中的（{cur['fm'].get('doc_version', '')}）新")
    named = _name_code(dept_id, Path(filename).stem)
    if named and meta["code"] and named.group(1).upper() != meta["code"]:
        confirm.append(f"檔名寫的是 {named.group(1).upper()}，這裡的編號是 {meta['code']}，請確認是哪一份")
    if file_code and file_code != meta["code"]:
        confirm.append(f"檔案裡寫的編號是 {file_code}，這裡的編號是 {meta['code']}，請確認沒有拿錯檔案")
    warnings += confirm
    lost = empty_sections(body)
    if lost:
        errors.append(f"「{'」「'.join(lost)}」底下沒有內容，AI 會讀不到這幾行。請展開下面的「內容或編號不對，我要修改」：如果這幾行是條列，把前面的「## 」刪掉；如果是單張名稱，改成「# 」")
    gone = dropped_headings(body, meta["title"])
    lead = re.search(r"(?m)^# (.*)$", body)
    if lead and "## " not in body[:lead.start()] and lead.group(1).strip() != meta["title"]:
        # 第一個「# 」和單張名稱寫的不同：多半是名稱的另一種寫法，不擋，但要人看一眼
        confirm.append(f"「{lead.group(1).strip()}」會當成單張名稱，AI 不會讀到這一行。如果它是其中一段的標題，請把前面的「# 」改成「## 」")
        warnings.append(confirm[-1])
        gone = [g for g in gone if g != lead.group(1).strip()]
    if gone:
        errors.append(f"「{'」「'.join(gone)}」前面只有一個「#」，AI 會讀不到這幾行。請展開下面的「內容或編號不對，我要修改」，把前面的「# 」改成「## 」")
    versus = text_changes(cur["body"], body) if cur else None
    if versus and cur["fm"].get("rag_index") and not (versus["added"] or versus["removed"]):
        errors.append("內容和目前使用中的完全相同，不需要更換")

    sections = []
    chunks = []
    if meta["category"]:
        fm = {**meta, "rag_index": True}
        try:
            chunks, excluded = index_vault.document_chunks(dept_id, fm, body, _count_tokens)
        except ValueError as e:
            errors.append(str(e))
            excluded = []
        for name, content in index_vault.split_sections(body):
            n = sum(1 for c in chunks if c.section == name)
            sections.append({"name": name, "chars": len(index_vault.clean_markdown(content)),
                             "chunks": n, "excluded": name in excluded})
    if meta["category"] and not chunks:
        errors.append("沒有切出任何段落：內容是空的，或全部章節都被排除")
    if len([s for s in sections if not s["excluded"]]) <= 1 and len(index_vault.clean_markdown(body)) > 300:
        warnings.append("沒有偵測到章節（## 標題），整份會當成一個章節；建議在預覽裡補上章節標題")
    changes = text_changes(extracted, body)
    if changes["added"] or changes["removed"]:
        warnings.append(f"與原檔轉出的文字不同：新增 {changes['added']} 字、刪除 {changes['removed']} 字。"
                        "單張內容應照院內核可版本，請確認只調整了格式")
    if fmt == "pdf" and not reviewed:
        warnings.append("PDF 轉出的文字需逐段與原檔核對（斷行、表格、項目符號），核對後勾選「已核對」才能啟用")
    return {"sections": sections, "chunk_count": len(chunks),
            "chunks": [{"section": c.section, "text": c.text} for c in chunks],
            "errors": errors, "warnings": warnings, "changes": changes, "versus": versus,
            "excluded": [s["name"] for s in sections if s["excluded"]], "is_new": cur is None, "older": older,
            "confirm": confirm}


# ── 草稿 ──────────────────────────────────────────────────────────
def _row(version_id: int) -> dict:
    with db.get_conn() as conn:
        r = conn.execute("SELECT * FROM leaflet_versions WHERE id=?", (version_id,)).fetchone()
    if not r:
        raise LookupError("查無此版本")
    return dict(r)


def _draft_view(r: dict) -> dict:
    fm, body = index_vault.parse_frontmatter(r["markdown"])
    body = body.lstrip("\n")
    meta = _clean_meta({k: fm.get(k, r.get(k)) for k in META_FIELDS})
    return {"id": r["id"], "dept": r["dept"], "status": r["status"], "format": r["source_format"],
            "original_name": r["original_name"], "meta": meta, "body": body, "reviewed": bool(r["reviewed"]),
            "created_by": r["created_by"], "created_at": r["created_at"],
            "preview": preview(r["dept"], meta, body, r["extracted_text"] or "", r["source_format"],
                               bool(r["reviewed"]), r["original_name"] or "",
                               (r["note"] or "").removeprefix(FILE_CODE) if (r["note"] or "").startswith(FILE_CODE) else "")}


def create_draft(dept_id: str, filename: str, content_b64: str, meta: dict, actor: str) -> dict:
    _dept(dept_id)
    try:
        data = base64.b64decode(content_b64, validate=True)
    except ValueError as e:
        raise LeafletError("檔案內容無法解碼") from e
    fmt, file_fm, body, raw = convert(filename, data)
    # 欄位優先序：表單 > 檔案 frontmatter > 從檔案自動讀到 > 同代碼目前的版本 > 預設
    # 標題例外：同代碼已有單張時沿用目前的標題（檔名常有縮寫或日期）
    auto = detect_meta(dept_id, filename, raw, body)
    notes: list[str] = []

    def pick(field: str) -> str:
        v = meta.get(field) or file_fm.get(field)
        if not v and field in auto:
            v, where = auto[field]
            notes.append(f"{_LABEL[field]}「{v}」（{where}）")
        return str(v or "").strip()

    code = pick("code").upper()
    if not code:
        code = _next_code(dept_id)
        notes.append(f"{_LABEL['code']}「{code}」（檔案裡找不到編號，系統自動編的）")
    own = str(file_fm.get("code") or (auto["code"][0] if auto.get("code", ("", ""))[1] == "檔案的頁首頁尾" else "")).upper()
    cur = current(dept_id, code)
    merged = {k: meta.get(k) or file_fm.get(k) or (cur["fm"].get(k) if cur else "") for k in META_FIELDS}
    merged["code"] = code
    merged["doc_version"] = pick("doc_version")
    if not merged["doc_version"]:
        merged["doc_version"] = datetime.now(timezone(timedelta(hours=8))).strftime(f"%Y.%m.%d {UPLOAD_DATE}")
        notes.append(f"{_LABEL['doc_version']}「{merged['doc_version']}」（檔案裡找不到版次，用上傳日期）")
    if not merged["title"]:
        merged["title"] = pick("title")
    if not merged["category"]:
        merged["category"] = _usual_category(dept_id)
    m = _clean_meta(merged)
    with db.get_conn() as conn:
        vid = conn.execute(
            "INSERT INTO leaflet_versions(dept, code, title, topic, category, doc_version, source, source_format, "
            "original_name, original_sha256, markdown, extracted_text, status, reviewed, created_by, created_at, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'draft',0,?,?,?)",
            (dept_id, m["code"], m["title"], m["topic"], m["category"], m["doc_version"], m["source"], fmt,
             Path(filename).name, hashlib.sha256(data).hexdigest(), compose(m, body), body, actor, db._now(),
             FILE_CODE + own if own and own != m["code"] else None),
        ).lastrowid
    p = _original_path(vid, fmt)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    db.log_event("leaflet_draft", payload={"dept": dept_id, "code": m["code"], "version_id": vid,
                                           "file": Path(filename).name}, actor=actor)
    return _draft_view(_row(vid)) | {"detected": notes}


def list_drafts(dept_id: str) -> list[dict]:
    """還沒啟用的草稿（含新編號的），讓上傳到一半的檔案重新整理後還找得到。"""
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM leaflet_versions WHERE dept=? AND status='draft' ORDER BY id DESC",
                            (dept_id,)).fetchall()
    out = []
    for r in rows:
        v = _draft_view(dict(r))
        p = v.pop("preview")
        v.pop("body")
        out.append({**v, "chunk_count": p["chunk_count"], "errors": p["errors"], "is_new": p["is_new"],
                    "confirm": p["confirm"]})
    return out


def get_draft(version_id: int) -> dict:
    return _draft_view(_row(version_id))


def update_draft(version_id: int, meta: dict | None, body: str | None, reviewed: bool | None) -> dict:
    r = _row(version_id)
    if r["status"] != "draft":
        raise LeafletError("只能修改尚未上架的草稿")
    fm, old_body = index_vault.parse_frontmatter(r["markdown"])
    m = _clean_meta({k: (meta or {}).get(k, r[k]) for k in META_FIELDS})
    new_body = old_body if body is None else body.replace("\r\n", "\n")
    rev = r["reviewed"] if reviewed is None else int(bool(reviewed))
    with db.get_conn() as conn:
        conn.execute("UPDATE leaflet_versions SET code=?, title=?, topic=?, category=?, doc_version=?, source=?, "
                     "markdown=?, reviewed=? WHERE id=?",
                     (m["code"], m["title"], m["topic"], m["category"], m["doc_version"], m["source"],
                      compose(m, new_body), rev, version_id))
    return _draft_view(_row(version_id))


def discard_draft(version_id: int, actor: str) -> None:
    r = _row(version_id)
    if r["status"] != "draft":
        raise LeafletError("只能捨棄尚未上架的草稿")
    with db.get_conn() as conn:
        conn.execute("UPDATE leaflet_versions SET status='discarded' WHERE id=?", (version_id,))
    db.log_event("leaflet_discard", payload={"dept": r["dept"], "code": r["code"], "version_id": version_id},
                 actor=actor)


def versions(dept_id: str, code: str) -> list[dict]:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, doc_version, title, source_format, original_name, status, reviewed, created_by, "
            "created_at, published_by, published_at, note FROM leaflet_versions "
            "WHERE dept=? AND code=? AND status != 'discarded' ORDER BY id DESC", (dept_id, code.upper())).fetchall()
    return [dict(r) for r in rows]


def original_file(version_id: int) -> tuple[Path, str]:
    r = _row(version_id)
    p = _original_path(version_id, r["source_format"])
    if not p.exists():
        raise LookupError("原始檔不存在")
    return p, r["original_name"] or p.name


# ── 上架、停用、退回（會同步索引）──────────────────────────────
def _index_target():
    """要同步的向量集合與段落嵌入函式。測試會替換這個函式。"""
    from rag import retriever
    return retriever.collection, retriever.embedding_fn.embed_documents


def sync_index() -> dict:
    import kb
    kb.invalidate()   # CAG 的單張全文也要換成新版
    col, embed = _index_target()
    try:
        chunks, _ = index_vault.build_chunks(overlay_root=store_dir())
        return index_vault.sync_collection(col, chunks, embed=embed)
    except SystemExit as e:   # index_vault 對設定錯誤用 sys.exit
        raise LeafletError(f"索引同步失敗：{e}") from e


def _swap_overlay(dept_id: str, code: str, text: str | None) -> dict:
    """寫入（text）或刪除（None）覆蓋層檔案並同步索引；同步失敗時還原檔案。"""
    p = _overlay_path(dept_id, code)
    backup = p.read_text(encoding="utf-8") if p.exists() else None
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        if text is None:
            p.unlink(missing_ok=True)
        else:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(p)
        return sync_index()
    except Exception:
        if backup is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(backup, encoding="utf-8")
        try:
            sync_index()
        except Exception:
            pass
        raise


def _mark(dept_id: str, code: str, version_id: int | None, status: str, actor: str, note: str) -> None:
    """這個代碼原本上架中的版本改為 superseded，指定版本改為 status。"""
    with db.get_conn() as conn:
        conn.execute("UPDATE leaflet_versions SET status='superseded' WHERE dept=? AND code=? "
                     "AND status IN ('published','retired')", (dept_id, code))
        if version_id is not None:
            conn.execute("UPDATE leaflet_versions SET status=?, published_by=?, published_at=?, note=? WHERE id=?",
                         (status, actor, db._now(), note or None, version_id))


def publish(version_id: int, actor: str, reviewed: bool = False, note: str = "") -> dict:
    with _lock:
        r = _row(version_id)
        if r["status"] != "draft":
            raise LeafletError("這個版本不是草稿（可能已上架或已捨棄）")
        if reviewed and not r["reviewed"]:
            with db.get_conn() as conn:
                conn.execute("UPDATE leaflet_versions SET reviewed=1 WHERE id=?", (version_id,))
            r["reviewed"] = 1
        view = _draft_view(r)
        if view["preview"]["errors"]:
            raise LeafletError("；".join(view["preview"]["errors"]))
        if r["source_format"] == "pdf" and not r["reviewed"]:
            raise LeafletError("PDF 轉出的文字必須逐段核對後才能啟用（請勾選「已核對」）")
        dept_id, code = r["dept"], view["meta"]["code"]
        result = _swap_overlay(dept_id, code, compose(view["meta"], view["body"]))
        _mark(dept_id, code, version_id, "published", actor, note)
    db.log_event("leaflet_publish", payload={"dept": dept_id, "code": code, "version_id": version_id,
                                             "doc_version": view["meta"]["doc_version"], "note": note}, actor=actor)
    return {"code": code, "version_id": version_id, "sync": result}


def retire(dept_id: str, code: str, actor: str, note: str = "") -> dict:
    """停用：之後檢索不到這份單張。保留所有版本，可再退回。"""
    code = code.upper()
    with _lock:
        cur = current(dept_id, code)
        if not cur:
            raise LookupError("查無此單張")
        if not cur["fm"].get("rag_index"):
            raise LeafletError("這份單張已經是停用狀態")
        meta = _clean_meta({k: cur["fm"].get(k, "") for k in META_FIELDS} | {"code": code})
        stub = compose(meta, f"（{code} 已於管理後台停用）", rag_index=False)
        result = _swap_overlay(dept_id, code, stub)
        with db.get_conn() as conn:
            vid = conn.execute(
                "INSERT INTO leaflet_versions(dept, code, title, topic, category, doc_version, source, source_format, "
                "markdown, status, created_by, created_at) VALUES (?,?,?,?,?,?,?,'retire',?,'draft',?,?)",
                (dept_id, code, meta["title"], meta["topic"], meta["category"], meta["doc_version"], meta["source"],
                 stub, actor, db._now())).lastrowid
        _mark(dept_id, code, vid, "retired", actor, note)
    db.log_event("leaflet_retire", payload={"dept": dept_id, "code": code, "note": note}, actor=actor)
    return {"code": code, "sync": result}


def restore(dept_id: str, code: str, version_id: int | None, actor: str, note: str = "") -> dict:
    """退回：version_id = 某個曾上架的版本；None = 院內原始版（repo 裡的單張）。"""
    code = code.upper()
    with _lock:
        if version_id is None:
            if code not in _builtin(dept_id):
                raise LeafletError("這份單張沒有院內原始版可以退回")
            result = _swap_overlay(dept_id, code, None)
            _mark(dept_id, code, None, "", actor, note)
        else:
            r = _row(version_id)
            if r["dept"] != dept_id or r["code"] != code or r["source_format"] == "retire":
                raise LeafletError("這個版本不屬於這份單張，或不是可退回的內容版本")
            if r["published_at"] is None:
                raise LeafletError("只能退回曾經上架過的版本")
            result = _swap_overlay(dept_id, code, r["markdown"])
            _mark(dept_id, code, version_id, "published", actor, note)
    db.log_event("leaflet_restore", payload={"dept": dept_id, "code": code, "version_id": version_id,
                                             "note": note}, actor=actor)
    return {"code": code, "version_id": version_id, "sync": result}
