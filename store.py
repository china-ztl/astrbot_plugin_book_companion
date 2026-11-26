# -*- coding: utf-8 -*-
"""书架数据层：书籍、分块、技术笔记、原文检索。

只依赖标准库，线程内共享一个连接并加锁，够用且可控。
"""

import difflib
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    book_id     TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    author      TEXT NOT NULL DEFAULT '',
    total_chars INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ebook_sources (book_id TEXT PRIMARY KEY, format TEXT NOT NULL, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS chunks (
    book_id  TEXT NOT NULL,
    idx      INTEGER NOT NULL,
    start    INTEGER NOT NULL,
    "end"    INTEGER NOT NULL,
    text     TEXT NOT NULL,
    summary  TEXT NOT NULL DEFAULT '',
    status   TEXT NOT NULL DEFAULT 'pending',
    error    TEXT NOT NULL DEFAULT '',
    read_at  REAL,
    PRIMARY KEY (book_id, idx)
);
CREATE INDEX IF NOT EXISTS chunks_status ON chunks (status);
"""


def _now() -> float:
    return time.time()


CHAPTER_LINE = re.compile(
    r"^(?:第[零〇一二三四五六七八九十百千万两0-9]+[章回讲课幕]|(?:chapter|lecture|lesson)\s+(?:\d+|[ivxlcdm]+)\b)",
    re.IGNORECASE,
)

FRONT_BACK_LINE = re.compile(
    r"^(?:引子|楔子|序|序言|序章|前言|自序|代序|重印前记|导言|导论|绪论|尾声|后记|跋|结语|附录[零〇一二三四五六七八九十百0-9A-Za-z]*|番外[零〇一二三四五六七八九十百0-9]*)(?:[\s·:：\-—]+[^\s]{1,24})?$"
)

FALLBACK_SECTION_LINE = re.compile(
    r"^(?:第[零〇一二三四五六七八九十百千万两0-9]+[篇卷部节辑]|(?:part|section)\s+(?:\d+|[ivxlcdm]+)\b)",
    re.IGNORECASE,
)

NUMBERED_ITEM_LINE = re.compile(
    r"^(?:[（(][一二三四五六七八九十百零〇两0-9]{1,4}[）)]|[一二三四五六七八九十百零〇两]{1,4}[、.．]|0?[1-9][0-9]{0,2}[、.．])\s*\S+"
)

MD_HEADING_LINE = re.compile(r"^(#{1,3})[ \t]+(.+?)(?:[ \t]+#+)?\s*$")
MD_FENCE_LINE = re.compile(r"^\s*(```|~~~)")
PLAIN_SEGMENT_TITLE = re.compile(r"^第 \d+ 段$")


def chapter_heading(line):
    return bool(line) and len(line) <= 100 and bool(CHAPTER_LINE.match(line)) and not re.search(r"[。！？；]", line)


def _front_back_heading(line):
    return bool(line) and len(line) <= 40 and bool(FRONT_BACK_LINE.match(line)) and not re.search(r"[。！？；，,：:“”\"']", line)


def _fallback_section_heading(line):
    return bool(line) and len(line) <= 100 and bool(FALLBACK_SECTION_LINE.match(line)) and not re.search(r"[。！？；]", line)


def _numbered_item_heading(line):
    return bool(line) and len(line) <= 50 and bool(NUMBERED_ITEM_LINE.match(line)) and not re.search(r"[。！？；，,：:]", line)


def _scan_markdown_headings(text):
    headings = []
    pos = 0
    fence = None
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        fm = MD_FENCE_LINE.match(line)
        if fm:
            marker = fm.group(1)
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
            pos += len(line)
            continue
        if fence is None:
            hm = MD_HEADING_LINE.match(stripped)
            if hm:
                title = hm.group(2).strip()[:100]
                if title:
                    headings.append((pos, len(hm.group(1)), title))
        pos += len(line)
    return headings


def _pick_markdown_level(headings):
    counts = {1: 0, 2: 0, 3: 0}
    for _, level, _ in headings:
        counts[level] = counts.get(level, 0) + 1
    if counts[1] >= 2:
        return 1
    if counts[2] >= 2 or (counts[1] == 1 and counts[2] >= 1):
        return 2
    if counts[3] >= 2:
        return 3
    for lvl in (1, 2, 3):
        if counts[lvl] >= 1:
            return lvl
    return 0


def _split_by_positions(text, marks, size):
    sections = []
    start = 0
    name = ""
    for pos, title in marks:
        body = text[start:pos]
        if body.strip():
            sections.append((name, body))
        start, name = pos, title
    if text[start:].strip():
        sections.append((name, text[start:]))
    return sized_sections(sections, size)


def markdown_sections(text, size):
    text = text or ""
    headings = _scan_markdown_headings(text)
    target_level = _pick_markdown_level(headings)
    if not target_level:
        return plain_sections(text, size, allow_markdown=False)
    marks = [(pos, title) for pos, level, title in headings if level == target_level]
    # 如果全文开头只有一行「# 书名」紧跟着第一个「## 章节」，避免单独切成几字的空标题块
    if target_level > 1 and marks:
        first_pos = marks[0][0]
        preamble_lines = [ln.strip() for ln in text[:first_pos].splitlines() if ln.strip()]
        if len(preamble_lines) == 1 and MD_HEADING_LINE.match(preamble_lines[0]):
            marks[0] = (0, marks[0][1])
    return _split_by_positions(text, marks, size)


def plain_sections(text, size, allow_markdown=True):
    text = text or ""
    if allow_markdown:
        md_headings = _scan_markdown_headings(text)
        if len(md_headings) >= 2:
            return markdown_sections(text, size)

    tier1, tier2, tier3, numbered = [], [], [], []
    pos = 0
    prev_blank = True
    for line in text.splitlines(keepends=True):
        title = line.strip()
        if chapter_heading(title):
            tier1.append((pos, title))
        elif _front_back_heading(title) and prev_blank:
            tier2.append((pos, title))
        elif _fallback_section_heading(title):
            tier3.append((pos, title))
        elif _numbered_item_heading(title) and prev_blank:
            numbered.append((pos, title))
        prev_blank = not title
        pos += len(line)

    marks = []
    if len(tier1) >= 2:
        marks = sorted(tier1 + tier2, key=lambda item: item[0])
    elif len(tier3) >= 2:
        marks = sorted(tier1 + tier2 + tier3, key=lambda item: item[0])
    elif tier1:
        marks = sorted(tier1 + tier2, key=lambda item: item[0])
    elif len(numbered) >= 2:
        # 仅当相邻编号之间平均正文长度足够（>= 200 字）时才视为分篇，防止把正文里的短清单误切
        spans = [numbered[i + 1][0] - numbered[i][0] for i in range(len(numbered) - 1)]
        spans.append(len(text) - numbered[-1][0])
        if spans and (sum(spans) / len(spans)) >= 200:
            marks = sorted(numbered + tier2, key=lambda item: item[0])
    elif tier3:
        marks = sorted(tier3 + tier2, key=lambda item: item[0])

    if not marks:
        return sized_sections([("", text)], size)
    return _split_by_positions(text, marks, size)


def sized_sections(sections, size):
    result = []
    number = 0
    for name, body in sections:
        if name:
            result.append((name, body))
        else:
            for a, b in split_text(body, size):
                number += 1
                result.append((f"第 {number} 段", body[a:b]))
    return result


class Store:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._chapter_cache = {}
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            self._migrate()
            self._db.execute("CREATE TABLE IF NOT EXISTS page_images(book_id TEXT, idx INTEGER, page INTEGER, image BLOB, PRIMARY KEY(book_id,idx))")
            self._db.execute("UPDATE chunks SET status='pending' WHERE status='reading'")
            self._db.commit()

    def _migrate(self):
        """给老库补 archived 列。"""
        columns = [row[1] for row in self._db.execute("PRAGMA table_info(books)").fetchall()]
        if "chapter_title" not in {row[1] for row in self._db.execute("PRAGMA table_info(chunks)")}:
            self._db.execute("ALTER TABLE chunks ADD COLUMN chapter_title TEXT NOT NULL DEFAULT ''")
        if "archived" not in columns:
            self._db.execute(
                "ALTER TABLE books ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

    def close(self):
        with self._lock:
            self._db.close()

    # ---------- 书 ----------
    def add_book(self, title, text, author="", chunk_size=6000):
        title = (title or "").strip() or "未命名"
        text = text or ""
        chunks = split_text(text, chunk_size)
        return self._insert(title, author, [text[a:b] for a, b in chunks], [])
    
    def add_pages(self, title, author, pages):
        return self._insert(title, author, [text for _, text, _ in pages], pages)

    def add_chapters(self, title, author, chapters, source=None):
        return self._insert(title, author, [text for _, text in chapters], [],
                            [name for name, _ in chapters], source)

    def _insert(self, title, author, texts, pages, names=None, source=None):
        book_id = "book_" + uuid.uuid4().hex[:12]
        chunk_rows = []
        offset = 0
        for i, text in enumerate(texts):
            chunk_rows.append((book_id, i, offset, offset + len(text), text, names[i] if names else ""))
            offset += len(text)
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO books(book_id,title,author,total_chars,chunk_count,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (book_id, title[:120], (author or "")[:80], sum(len(t) for t in texts), len(texts), "pending", now, now))
            self._db.executemany(
                'INSERT INTO chunks(book_id,idx,start,"end",text,chapter_title,summary,status) VALUES(?,?,?,?,?,?,"","pending")',
                chunk_rows)
            if source:
                self._db.execute("INSERT INTO ebook_sources VALUES(?,?,?)", (book_id, *source))
            self._db.executemany("INSERT INTO page_images VALUES(?,?,?,?)",
                                 ((book_id, i, page, image.read_bytes() if isinstance(image, Path) else image)
                 for i, (page, _, image) in enumerate(pages)))
        return book_id

    def reload_book(self, book_id, size, supplied=None, text_source=None):
        from collections import defaultdict, deque
        with self._lock:
            saved = self._db.execute("SELECT format,content FROM ebook_sources WHERE book_id=?", (book_id,)).fetchone()
            rows = self._db.execute("SELECT * FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()
            pdf = self._db.execute("SELECT 1 FROM page_images WHERE book_id=? LIMIT 1", (book_id,)).fetchone()
        if not rows:
            raise ValueError("书籍不存在或没有正文")
        if pdf:
            if supplied or text_source is not None:
                raise ValueError("这本 PDF 按原页保存，请取消所选文件")
            return len(rows), 0
        clear_ebook_source = False
        if text_source is not None:
            fmt, raw_text = text_source
            if fmt in ("md", "markdown"):
                sections = markdown_sections(raw_text, size)
            else:
                sections = plain_sections(raw_text, size)
            clear_ebook_source = True
        elif supplied or saved:
            source = supplied or saved
            from .ebooks import read_ebook
            sections = read_ebook(source[1], source[0], size)
        elif any(row["chapter_title"] and not PLAIN_SEGMENT_TITLE.fullmatch(row["chapter_title"]) for row in rows):
            # Older chapter imports retained labels but discarded the ebook TOC.
            sections = []
            for row in rows:
                name = row["chapter_title"]
                parts = plain_sections(row["text"], size)
                if PLAIN_SEGMENT_TITLE.fullmatch(name or "") or not name:
                    sections.extend(parts)
                elif any(chapter_heading(title) for title, _ in parts):
                    for title, body in parts:
                        sections.append((name if PLAIN_SEGMENT_TITLE.fullmatch(title) else title, body))
                else:
                    sections.append((name, row["text"]))
        else:
            sections = plain_sections("".join(row["text"] for row in rows), size)
        if not sections:
            raise ValueError("没有可用于重载的正文")
        previous = defaultdict(deque)
        for row in rows:
            previous[row["text"]].append(row)
        updated = []
        offset = kept = 0
        for i, (title, body) in enumerate(sections):
            old = previous[body].popleft() if previous[body] else None
            done = old is not None and old["status"] == "done"
            kept += int(done)
            updated.append((book_id, i, offset, offset + len(body), body, title,
                            "done" if done else "pending", old["summary"] if done else "", old["read_at"] if done else None))
            offset += len(body)
        with self._lock, self._db:
            if not self.get_book(book_id):
                raise ValueError("书籍已删除")
            self._db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            self._db.executemany('INSERT INTO chunks(book_id,idx,start,"end",text,chapter_title,status,summary,read_at) VALUES(?,?,?,?,?,?,?,?,?)', updated)
            if supplied:
                self._db.execute("INSERT OR REPLACE INTO ebook_sources VALUES(?,?,?)", (book_id, *supplied))
            elif clear_ebook_source:
                self._db.execute("DELETE FROM ebook_sources WHERE book_id=?", (book_id,))
            self._db.execute("UPDATE books SET chunk_count=?,total_chars=?,status=?,updated_at=? WHERE book_id=?",
                             (len(updated), offset, "done" if kept == len(updated) else "paused", _now(), book_id))
            self._chapter_cache.pop(book_id, None)
        return len(updated), len(updated) - kept

    def image(self, book_id, idx):
        with self._lock:
            return self._db.execute("SELECT page,image FROM page_images WHERE book_id=? AND idx=?", (book_id, idx)).fetchone()

    def source(self, book_id, idx):
        with self._lock:
            row = self._db.execute("SELECT c.status,c.chapter_title,p.page FROM chunks c LEFT JOIN page_images p USING(book_id,idx) WHERE c.book_id=? AND c.idx=?", (book_id, idx)).fetchone()
        if not row:
            return "", False
        label = f"PDF 第 {row['page']} 页" if row["page"] else f"阅读稿第 {idx + 1} 块"
        return row["chapter_title"] or label, row["status"] == "done"

    def recalled(self, message):
        from .recall import rank_notes
        with self._lock:
            rows = self._db.execute("""SELECT b.title,c.idx,c.summary,p.page FROM chunks c
                JOIN books b USING(book_id) LEFT JOIN page_images p USING(book_id,idx)
                WHERE b.archived=0 AND c.status='done' AND c.summary!=''""").fetchall()
        return rank_notes(message, rows)

    def book_unit(self, book_id):
        """返回该书在界面中的展示单位：PDF 为「页」，按章切分为「章」，按字数分段为「段」。"""
        with self._lock:
            if self._db.execute("SELECT 1 FROM page_images WHERE book_id=? LIMIT 1", (book_id,)).fetchone():
                return "页"
            if self._db.execute(
                "SELECT 1 FROM chunks WHERE book_id=? AND chapter_title!='' AND chapter_title NOT GLOB '第 [0-9]* 段' LIMIT 1",
                (book_id,),
            ).fetchone():
                return "章"
        return "段"

    def list_books(self, include_archived=False):
        where = "" if include_archived else " WHERE b.archived=0"
        with self._lock:
            rows = self._db.execute(
                "SELECT b.*, COALESCE((SELECT format FROM ebook_sources s WHERE s.book_id=b.book_id), "
                "CASE WHEN EXISTS(SELECT 1 FROM page_images p WHERE p.book_id=b.book_id) THEN 'pdf' ELSE '' END) AS source_format, "
                "CASE WHEN EXISTS(SELECT 1 FROM page_images p WHERE p.book_id=b.book_id) THEN '页' "
                "WHEN EXISTS(SELECT 1 FROM chunks c WHERE c.book_id=b.book_id AND c.chapter_title!='' AND c.chapter_title NOT GLOB '第 [0-9]* 段') THEN '章' "
                "ELSE '段' END AS unit, "
                "(SELECT COALESCE(SUM(c.[end]-c.start),0) FROM chunks c WHERE c.book_id=b.book_id AND c.status='done') AS done_chars,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status='done') AS done_count,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status='failed') AS failed_count"
                " FROM books b" + where + " ORDER BY b.created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def set_archived(self, book_id, archived=True):
        """归档/解除归档。归档的书不参与任何对模型可见的调用。"""
        with self._lock:
            self._db.execute("UPDATE books SET archived=?, updated_at=? WHERE book_id=?",
                             (1 if archived else 0, _now(), book_id))
            self._db.commit()
        book = self.get_book(book_id)
        return bool(book and book.get("archived"))

    def find_books(self, keyword):
        """按书名/系列名找书，返回匹配到的书列表（同系列的多卷一起来的）。"""
        name = str(keyword or "").strip()
        if not name:
            return []
        target = normalize_title(name)
        target_series = series_key(name)
        matched = []
        for book in self.list_books():
            title = normalize_title(book["title"])
            if not title:
                continue
            if target and (target in title or title in target):
                matched.append(book)
                continue
            if target_series and target_series == series_key(book["title"]):
                matched.append(book)
        return matched

    def find_similar(self, title, cutoff=0.6):
        """找同名/近名的书，用于加书时提醒。返回 [{...book, reason, ratio}]。

        reason:
          - 同名    归一化后完全一样 → 拒绝
          - 同系列  只差「第N卷/上中下册」→ 同一本书分卷，正常情况，不提醒
          - 包含 / 相似 → 提醒改名
        """
        target = normalize_title(title)
        if not target:
            return []
        target_series = series_key(title)
        found = []
        for book in self.list_books(include_archived=True):
            other = normalize_title(book["title"])
            if not other:
                continue
            if target == other:
                found.append({**book, "reason": "同名", "ratio": 1.0})
                continue
            other_series = series_key(book["title"])
            if target_series and target_series == other_series:
                found.append({**book, "reason": "同系列", "ratio": 1.0})
                continue
            if target in other or other in target:
                longer = max(len(target), len(other))
                found.append({**book, "reason": "包含",
                              "ratio": round(min(len(target), len(other)) / longer, 2)})
                continue
            ratio = difflib.SequenceMatcher(None, target, other).ratio()
            if ratio >= cutoff:
                found.append({**book, "reason": "相似", "ratio": round(ratio, 2)})
        found.sort(key=lambda item: -item["ratio"])
        return found

    # ---------- 章节 ----------
    def chapters(self, book_id):
        """返回 (每块覆盖的章节 {idx: [章节名...]}, 全书章节名列表)。按 updated_at 缓存。"""
        book = self.get_book(book_id) or {}
        stamp = book.get("updated_at")
        cached = self._chapter_cache.get(book_id)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        with self._lock:
            rows = self._db.execute(
                "SELECT idx,text,chapter_title FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()
        per_chunk, titles, seen = {}, [], set()
        for row in rows:
            if row["chapter_title"]:
                per_chunk[row["idx"]] = [row["chapter_title"]]
                titles.append(row["chapter_title"])
                continue
            found = []
            for match in CHAPTER_HEAD.finditer(row["text"] or ""):
                name = match.group(0).strip()[:24]
                if name not in found:
                    found.append(name)
                if name not in seen:
                    seen.add(name)
                    titles.append(name)
            if found:
                per_chunk[row["idx"]] = found
        self._chapter_cache[book_id] = (stamp, per_chunk, titles)
        return per_chunk, titles

    def chapter_ranges(self, book_id):
        """{块 idx: (起始章号, 结束章号)}。

        落在某一章中间、自己那块没有章节标题的，按「上一章」继承，
        否则这类块既过滤不掉、也标不出「还没读到」。
        """
        per_chunk, _titles = self.chapters(book_id)
        with self._lock:
            idxs = [row[0] for row in self._db.execute(
                "SELECT idx FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()]
        out = {}
        last = None
        for idx in idxs:
            numbers = [n for n in (chapter_number(x) for x in (per_chunk.get(idx) or [])) if n]
            if numbers:
                out[idx] = (min(numbers), max(numbers))
                last = max(numbers)
            elif last is not None:
                out[idx] = (last, last)      # 章中间的无标题块 → 归到上一章
        # 开头那段还没有任何标题的块，退到后面第一个已知章号
        first = None
        for idx in idxs:
            if idx in out:
                first = out[idx][0] if first is None else first
                continue
            if first is not None:
                out[idx] = (first, first)
        return out

    def reading_position(self, book_id):
        """读到哪儿了：返回 (最后读完那块覆盖的最后一章, 全书章节数)。认不出章节就返回 (None, 0)。"""
        try:
            per_chunk, titles = self.chapters(book_id)
        except Exception:  # noqa: BLE001
            return None, 0
        if not titles:
            return None, 0
        numbered = [t for t in titles if re.match(r"^第[0-9一二三四五六七八九十百零两]+[章节回卷集部篇讲课幕辑]", t)]
        total = len(numbered) or len(titles)
        with self._lock:
            done = [row[0] for row in self._db.execute(
                "SELECT idx FROM chunks WHERE book_id=? AND status='done' ORDER BY idx",
                (book_id,)).fetchall()]
        if not done:
            return None, total
        for idx in sorted(done, reverse=True):
            if idx in per_chunk:
                return per_chunk[idx][-1], total
        return None, total

    def get_book(self, book_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
        return dict(row) if row else None

    def delete_book(self, book_id):
        with self._lock:
            self._db.execute("DELETE FROM ebook_sources WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM page_images WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM books WHERE book_id=?", (book_id,))
            self._db.commit()

    def refresh_status(self, book_id):
        with self._lock, self._db:
            remaining = self._db.execute("SELECT COUNT(*) FROM chunks WHERE book_id=? AND status!='done'", (book_id,)).fetchone()[0]
            if not remaining:
                self.set_book_status(book_id, "done")

    def set_book_status(self, book_id, status):
        with self._lock:
            self._db.execute("UPDATE books SET status=?, updated_at=? WHERE book_id=?",
                             (status, _now(), book_id))
            self._db.commit()

    # ---------- 块 ----------
    def list_chunks(self, book_id, limit=200, offset=0):
        with self._lock:
            rows = self._db.execute(
                'SELECT c.idx,c.chapter_title,c.start,c."end",c.summary,c.status,c.error,c.read_at,p.page FROM chunks c LEFT JOIN page_images p USING(book_id,idx) WHERE c.book_id=?'
                " ORDER BY c.idx LIMIT ? OFFSET ?", (book_id, limit, offset)).fetchall()
        return [dict(r) for r in rows]

    def chunk_text(self, book_id, idx):
        with self._lock:
            row = self._db.execute("SELECT text FROM chunks WHERE book_id=? AND idx=?",
                                   (book_id, idx)).fetchone()
        return row["text"] if row else ""

    def next_pending(self, book_id):
        with self._lock:
            row = self._db.execute(
                "SELECT idx,text FROM chunks WHERE book_id=? AND status='pending' ORDER BY idx LIMIT 1",
                (book_id,)).fetchone()
        return dict(row) if row else None

    def return_pending(self, book_id, idx):
        with self._lock, self._db:
            self._db.execute("UPDATE chunks SET status='pending' WHERE book_id=? AND idx=? AND status='reading'",
                             (book_id, idx))

    def mark_reading(self, book_id, idx):
        with self._lock:
            self._db.execute("UPDATE chunks SET status='reading',error='' WHERE book_id=? AND idx=?",
                             (book_id, idx))
            self._db.commit()

    def mark_done(self, book_id, idx, summary):
        with self._lock:
            self._db.execute(
                "UPDATE chunks SET status='done',summary=?,read_at=?,error='' WHERE book_id=? AND idx=?",
                (summary, _now(), book_id, idx))
            self._db.commit()

    def mark_failed(self, book_id, idx, error):
        with self._lock:
            self._db.execute("UPDATE chunks SET status='failed',error=? WHERE book_id=? AND idx=?",
                             (str(error)[:300], book_id, idx))
            self._db.commit()

    def reset_failed(self, book_id):
        with self._lock:
            n = self._db.execute(
                "UPDATE chunks SET status='pending',error='' WHERE book_id=? AND status='failed'",
                (book_id,)).rowcount
            self._db.commit()
        return n

    def reset_done(self, book_id, until_idx=None):
        """把已读完的块退回 pending，用于换提示词后重写技术笔记。until_idx 为闭区间上限。"""
        sql = ("UPDATE chunks SET status='pending',summary='',error='' "
               "WHERE book_id=? AND status='done'")
        args = [book_id]
        if until_idx is not None:
            sql += " AND idx<=?"
            args.append(int(until_idx))
        with self._lock:
            n = self._db.execute(sql, args).rowcount
            self._db.execute("UPDATE books SET status='pending', updated_at=? WHERE book_id=?",
                             (_now(), book_id))
            self._db.commit()
        return n

    # ---------- 检索 ----------
    def _chunk_rows(self, book_id=None):
        sql = ("SELECT c.book_id,c.idx,c.start,c.\"end\",c.text,b.title FROM chunks c"
               " JOIN books b ON b.book_id=c.book_id WHERE b.archived=0")
        args = []
        if book_id:
            sql += " AND c.book_id=?"
            args.append(book_id)
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def search(self, query, book_id=None, limit=8, snippet=400):
        """带权重的关键词检索，返回 [{book_id,title,idx,score,coverage,snippet,start,end}]。

        和旧版的区别：
        - 用文档频率做 idf，「她」「同学」这种满篇都是的词自动降权
        - **先算 df 再截断**：长问句不会因为前面的 4-gram 占满名额而丢掉后面真正命中的短词
        - 片段取命中密度最高的一段，并让窗口居中，不再把刚选中的密集区切掉半个
        - 一个词都命中不到就返回空，交给上层给出目录提示，不硬凑
        """
        terms = keyword_terms(query)
        if not terms:
            return []
        rows = self._chunk_rows(book_id)
        if not rows:
            return []
        total = len(rows)
        lowers = [row["text"].lower() for row in rows]

        weighted = []
        for term, base in terms:
            df = 0
            for low in lowers:
                if term in low:
                    df += 1
            if df == 0:
                continue
            idf = math.log((total + 1.0) / (df + 0.5)) + 1.0
            if total > 2 and df >= total * 0.6:
                idf *= 0.15  # 出现在六成以上块里，几乎没有区分度
            weighted.append((term, base * idf))
        if not weighted:
            return []
        total_terms = len(weighted)          # coverage 的分母：真正存在的候选词
        weights = sorted(weighted, key=lambda item: -item[1])[:40]

        hits = []
        for row, low in zip(rows, lowers):
            points = []
            score = 0.0
            matched = 0
            for term, weight in weights:
                first = low.find(term)
                if first < 0:
                    continue
                matched += 1
                count = low.count(term)
                score += weight * count
                pos = first
                for _ in range(min(count, 40)):
                    points.append((pos, weight))
                    pos = low.find(term, pos + 1)
                    if pos < 0:
                        break
            if score <= 0 or not points:
                continue
            text = row["text"]
            span = max(120, snippet)
            anchor = _densest_anchor(points, span)
            half = max(60, snippet // 2)
            center = anchor + span // 2      # 密集区居中，别把右半边切掉
            lo = max(0, min(center - half, max(0, len(text) - snippet)))
            hi = min(len(text), lo + max(snippet, 2 * half))
            hits.append({
                "book_id": row["book_id"], "title": row["title"], "idx": row["idx"],
                "score": round(score, 2),
                "coverage": round(matched / total_terms, 2),
                "start": row["start"] + lo, "end": row["start"] + hi,
                "snippet": text[lo:hi],
            })
        hits.sort(key=lambda item: (-item["score"], -item["coverage"]))
        return hits[:limit]

    def toc(self, book_id, head=50, limit=300):
        """每块开头几十字，检索不到时当目录给模型看，让它换词再查。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT idx,text FROM chunks WHERE book_id=? ORDER BY idx LIMIT ?",
                (book_id, limit)).fetchall()
        out = []
        for row in rows:
            text = (row["text"] or "").strip().replace("\n", " ")
            out.append({"idx": row["idx"], "head": text[:head]})
        return out


CJK = re.compile(r"[\u4e00-\u9fff]")
WORD = re.compile(r"[A-Za-z0-9]{2,}")
CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
CHAPTER = re.compile(r"第([0-9一二三四五六七八九十百两]{1,4})([章节回卷集部篇讲课幕辑])")
CHAPTER_HEAD = re.compile(
    r"(?:^|\n)\s*(第[0-9一二三四五六七八九十百零两]{1,6}[章节回卷集部篇讲课幕辑][^\n]{0,20}"
    r"|引子|楔子|序章|序言|前言|自序|导言|导论|绪论|尾声|后记|跋)\s*(?=\n|$)")
CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
            "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


TITLE_NOISE = re.compile(r"[《》〈〉「」『』【】()（）\[\]{}<>\s·・,，.。:：;；!！?？\"'“”‘’—\-_/\\|+*#~]+")
SERIES_TAIL = re.compile(r"(第[0-9一二三四五六七八九十百零两]{1,6}[卷册部集篇])$|[（(]?[上中下][册卷）)]?$")
EDITION_TAIL = re.compile(r"(全本|全集|完整版|完结版|未删减|无删减|精校版|修订版|新版|旧版)$")


def normalize_title(title):
    """书名归一化：去掉书名号、括号、空白、标点和「全本/完结版」这类版本后缀。"""
    cleaned = TITLE_NOISE.sub("", str(title or "")).lower()
    return EDITION_TAIL.sub("", cleaned) or cleaned


def series_key(title):
    """去掉卷册标记后的系列名：《X 第一卷》《X 下册》都归到同一个系列。"""
    return SERIES_TAIL.sub("", normalize_title(title))


def chapter_number(name):
    """从「第12章 xxx」里取出 12；认不出返回 None。"""
    match = CHAPTER.search(str(name or ""))
    if not match:
        return None
    return _cn_to_int(match.group(1))


def _cn_to_int(text):
    """中文数字转整数，识别不了返回 None。"""
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total, section = 0, 0
    for ch in text:
        if ch in CN_DIGIT:
            section = CN_DIGIT[ch]
        elif ch == "十":
            total += (section or 1) * 10
            section = 0
        elif ch == "百":
            total += (section or 1) * 100
            section = 0
        else:
            return None
    value = total + section
    return value or None


def _term_weight(term):
    """词越长越具体，权重越高。"""
    size = len(term)
    if size <= 1:
        return 0.0
    if size == 2:
        return 1.0
    if size == 3:
        return 1.8
    return 2.6


def keyword_terms(query, limit=120):
    """返回 [(词, 权重)]。中文取整段 + 2/3/4 字滑窗，英文按词，章节号补阿拉伯数字变体。

    注意：这里**不做紧截断**。词表越短越容易在长问句上漏掉真正命中的短词，所以只给一个
    宽松上限（120），真正的取舍交给 search() 用 df 过滤后再排序。
    """
    query = (query or "").strip()
    if not query:
        return []
    terms = []
    for match in WORD.finditer(query):
        terms.append((match.group(0).lower(), 1.5))
    for run in CJK_RUN.findall(query):
        if 2 <= len(run) <= 6:
            terms.append((run, _term_weight(run)))
        step = 1 if len(run) <= 32 else 2
        for size, weight in ((2, 1.0), (3, 1.8), (4, 2.6)):
            if len(run) < size:
                continue
            for i in range(0, len(run) - size + 1, step):
                terms.append((run[i:i + size], weight))
    # 章节号在整句上找：「第123章」中间夹阿拉伯数字，按 CJK 段切会切丢「章」
    for match in CHAPTER.finditer(query):
        value = _cn_to_int(match.group(1))
        if value:
            terms.append((f"第{value}{match.group(2)}", 3.0))
    seen, result = set(), []
    for term, weight in sorted(terms, key=lambda item: -item[1]):
        if len(term) < 2 or term in seen:
            continue  # 单字词一律丢掉：「跑」「她」会命中半个书，排序全乱
        seen.add(term)
        result.append((term, weight))
    return result[:limit] if limit else result


def keywords(query):
    """兼容旧调用：只要词。"""
    return [term for term, _weight in keyword_terms(query)]


def _densest_anchor(points, span):
    """在命中点里找权重和最大的一段 span，返回该段起点，用来截取片段。"""
    if not points:
        return 0
    if span <= 0:
        return points[0][0]
    points = sorted(points)
    best_pos, best_score = points[0][0], -1.0
    left, running = 0, 0.0
    for pos, weight in points:
        running += weight
        while left < len(points) - 1 and points[left][0] < pos - span:
            running -= points[left][1]
            left += 1
        if running > best_score:
            best_score, best_pos = running, points[left][0]
    return best_pos


def split_text(text, chunk_size=6000):
    """按段落/句子边界切块，返回 [(start,end)]。"""
    text = text or ""
    if not text:
        return []
    spans, start, n = [], 0, len(text)
    target = max(1000, int(chunk_size))
    limit, floor = int(target * 1.5), int(target * 0.6)
    while start < n:
        goal = start + target
        if goal >= n:
            spans.append((start, n))
            break
        lo, hi = start + floor, min(start + limit, n)
        window, rel = text[lo:hi], goal - lo
        end = goal
        for sep in ("\n\n", "\n", "。", "！", "？"):
            before, after = window.rfind(sep, 0, rel), window.find(sep, rel)
            picks = [i for i in (before, after) if i > 0]
            if picks:
                end = lo + min(picks, key=lambda i: abs((lo + i) - goal)) + len(sep)
                break
        if not text[start:end].strip():
            start = end
            continue
        spans.append((start, end))
        start = end
    return spans
