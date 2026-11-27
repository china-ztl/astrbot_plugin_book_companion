# -*- coding: utf-8 -*-
"""书架数据层：书籍、分块、阅读风格、杂页软跳过、共读防剧透、总评档案、共读批注、慢读计划与检索。

只依赖标准库，线程内共享一个连接并加锁，保持向后兼容平滑迁移。
"""

import difflib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    book_id             TEXT PRIMARY KEY,
    title               TEXT NOT NULL,
    author              TEXT NOT NULL DEFAULT '',
    total_chars         INTEGER NOT NULL DEFAULT 0,
    chunk_count         INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'pending',
    archived            INTEGER NOT NULL DEFAULT 0,
    reading_style       TEXT NOT NULL DEFAULT 'auto',
    co_read_enabled     INTEGER NOT NULL DEFAULT 0,
    co_read_chapter     INTEGER NOT NULL DEFAULT 0,
    overview            TEXT NOT NULL DEFAULT '',
    characters_json     TEXT NOT NULL DEFAULT '',
    quotes_json         TEXT NOT NULL DEFAULT '',
    overview_updated_at REAL,
    schedule_json       TEXT NOT NULL DEFAULT '',
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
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
CREATE TABLE IF NOT EXISTS shared_notes (
    note_id    TEXT PRIMARY KEY,
    book_id    TEXT NOT NULL,
    chunk_idx  INTEGER NOT NULL DEFAULT -1,
    content    TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'chat',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS shared_notes_book ON shared_notes (book_id, chunk_idx);
CREATE TABLE IF NOT EXISTS plugin_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS reading_styles (
    style_id   TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    prompt     TEXT NOT NULL,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 100,
    updated_at REAL NOT NULL
);
"""

VALID_STYLES = ("auto", "literature", "history", "technical")

DEFAULT_READING_STYLES = (
    (
        "literature",
        "文学/小说",
        "聚焦具体场景、人物微妙的心理与抉择、命运反差、文笔节奏，以及真正打动你的细节，自然写出你的理解和感受。"
        "如果有特别惊艳或有余味的句子，可自然化用或简短引用 1 至 2 句，不必生硬罗列。",
        1,
    ),
    (
        "history",
        "历史/传记",
        "聚焦时代语境、人物所处的制度与现实局限、关键事件因果以及作者的叙事视角，结合具体史实或细节写出你的理解与感慨。",
        2,
    ),
    (
        "technical",
        "专业/教材",
        "围绕本段实际讨论的问题展开：讲概念时抓住定义和容易混淆的边界；讲观点时交代作者的论据；讲方法时说明适用条件、关键步骤与局限。"
        "遇到公式或推导，核对符号、上下标、单位、假设与结论；遇到图表，结合图例、坐标轴、箭头或表头说明它揭示了什么；"
        "遇到法律或社科案例时，结合事实与规范说明作者如何得出判断。",
        3,
    ),
)
DEFAULT_STYLE_MAP = {sid: (name, prompt, order) for sid, name, prompt, order in DEFAULT_READING_STYLES}

DEFAULT_SCHEDULE = {
    "enabled": False,
    "mode": "per_day",       # per_day | target_days
    "per_day": 2,
    "target_days": 30,
    "time": "21:00",
    "share_enabled": False,
    "wait_for_user": False,
    "max_lead": 3,
    "last_run_date": "",
    "today_done": 0,
    "last_shared_date": "",
}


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

# 杂页双重判定：标题命中的纯出版元信息页 + 正文长度与特征核对（宁可漏过，绝不误杀正文）
JUNK_TITLE_RE = re.compile(
    r"^(?:版权页|版權頁|版权信息|版權信息|版权声明|版權聲明|版权说明|版权所有|版权|"
    r"扉页|扉頁|书名页|書名頁|内封|内封页|封面|封底|封底页|书脊|前勒口|后勒口|勒口|"
    r"出版信息|出版说明|出版后记|出版後記|图书在版编目|在版编目|cip数据|编目数据|"
    r"制作信息|制作说明|电子书制作|电子版说明|免责声明|致谢声明|"
    r"copyright(?:\s*page)?|title\s*page|half\s*title|colophon|imprint|cover|back\s*cover|front\s*cover|about\s*the\s*publisher)$",
    re.IGNORECASE,
)

JUNK_BODY_MARKERS = re.compile(
    r"(?:ISBN|图书在版编目|CIP|出版社|出版发行|出版时间|印刷厂|印次|版次|开本|印张|字数|"
    r"版权所有|著作权|侵权必究|未经.*许可|翻印必究|仅供个人学习|下载后.*删除|禁止.*商用|"
    r"排版制作|排版|校对|责任编辑|装帧设计|策划编辑|电子书制作|All\s+rights\s+reserved|"
    r"Copyright\s*©?|Published\s+by|©\s*\d{4})",
    re.IGNORECASE,
)

JUNK_STRONG_MARKERS = re.compile(
    r"(?:ISBN|图书在版编目|CIP|版权所有|著作权|侵权必究|未经.*许可|翻印必究|"
    r"仅供个人学习|下载后.*删除|禁止.*商用|责任编辑|印次|版次|出版发行|All\s+rights\s+reserved|Published\s+by)",
    re.IGNORECASE,
)

TECH_TITLE_RE = re.compile(
    r"(?:讲义|教材|原理|导论|教程|指南|算法|工程|设计|电路|微波|射频|通信|编程|代码|开发|"
    r"法学|刑法|民法|宪法|行政法|商法|经济学|金融学|统计学|概率|微积分|线性代数|数学|物理|化学|医学|"
    r"手册|实务|源码|架构|系统|网络|数据库|机器学习|深度学习|人工智能|手册|考纲|解析|真题)",
    re.IGNORECASE,
)

HISTORY_TITLE_RE = re.compile(
    r"(?:历史|通史|简史|断代史|思想史|文明史|艺术史|科学史|金融史|传记|年谱|实录|帝国|王朝|兴衰|"
    r"那些事|十五年|民国|明朝|宋朝|唐朝|清朝|汉朝|秦朝|魏晋|战国|春秋|罗马|希腊|欧洲史|中国史|"
    r"社会学|人类学|政治学|战略|战争|战役|回忆录|自传|评传|大传|别传|列传|本纪)",
    re.IGNORECASE,
)


def is_junk_section(title, body, idx=0, total=1):
    """精准双条件判定版权页、扉页、封底等无正文杂页。

    安全红线：
    - 超过 900 字绝不误杀
    - 正文常见章回/序跋标题绝不误杀
    """
    clean_title = re.sub(r"[\s·•:：\-—_【】\[\]()（）《》]+", " ", str(title or "")).strip()
    compact_title = clean_title.replace(" ", "")
    clean_body = re.sub(r"\s+", " ", str(body or "")).strip()
    body_len = len(clean_body)
    if not clean_body:
        return True
    if body_len > 900:
        return False
    if clean_title and (chapter_heading(clean_title) or _front_back_heading(clean_title)):
        return False

    # 条件 1：标题明确命中杂页词（如「版权信息」「扉页」「封底」「Copyright」）
    if clean_title and (JUNK_TITLE_RE.fullmatch(clean_title) or JUNK_TITLE_RE.fullmatch(compact_title)):
        if body_len <= 240:
            return True
        if len(JUNK_BODY_MARKERS.findall(clean_body)) >= 1:
            return True
        return False

    # 条件 2：位于全书首尾（前 3 块或后 2 块）且短小并含多重强出版元信息特征
    near_edge = idx <= 2 or (total > 0 and idx >= total - 2)
    if near_edge and body_len <= 480:
        strong_hits = {m.group(0).lower() for m in JUNK_STRONG_MARKERS.finditer(clean_body)}
        if len(strong_hits) >= 2:
            return True
    return False


def infer_reading_style(title, source_format="", sample_text=""):
    """按书名、格式与少量样例推断阅读风格：literature / history / technical。"""
    t = str(title or "").strip()
    fmt = str(source_format or "").strip().lower()
    if TECH_TITLE_RE.search(t):
        return "technical"
    if HISTORY_TITLE_RE.search(t):
        return "history"
    sample = str(sample_text or "")[:1500]
    if fmt == "pdf":
        tech_hits = len(re.findall(r"(?:定理|引理|推论|公式|方程|矩阵|阻抗|频谱|法条|构成要件|判例|定义\s*\d|图\s*\d+\.\d+|表\s*\d+\.\d+)", sample))
        if tech_hits >= 2:
            return "technical"
    if re.search(r"(?:公元|年号|皇帝|朝廷|宰相|诏书|奏折|史料|史记|资治通鉴)", sample) and len(re.findall(r"(?:公元|朝廷|皇帝|奏折|史料|宰相)", sample)) >= 3:
        return "history"
    return "literature"


def normalize_schedule(raw):
    """规范化慢读计划配置字典，保证字段齐全且在安全范围内。"""
    data = dict(DEFAULT_SCHEDULE)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                raw = parsed
            else:
                raw = {}
        except Exception:
            raw = {}
    if isinstance(raw, dict):
        data["enabled"] = bool(raw.get("enabled", data["enabled"]))
        mode = str(raw.get("mode") or data["mode"]).strip()
        data["mode"] = mode if mode in ("per_day", "target_days") else "per_day"
        try:
            data["per_day"] = max(1, min(50, int(raw.get("per_day", data["per_day"]))))
        except (TypeError, ValueError):
            pass
        try:
            data["target_days"] = max(1, min(365, int(raw.get("target_days", data["target_days"]))))
        except (TypeError, ValueError):
            pass
        tm = str(raw.get("time") or data["time"]).strip()
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", tm):
            data["time"] = tm
        data["share_enabled"] = bool(raw.get("share_enabled", data["share_enabled"]))
        data["wait_for_user"] = bool(raw.get("wait_for_user", data["wait_for_user"]))
        try:
            data["max_lead"] = max(0, min(50, int(raw.get("max_lead", data["max_lead"]))))
        except (TypeError, ValueError):
            pass
        for key in ("last_run_date", "last_shared_date"):
            val = str(raw.get(key) or "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                data[key] = val
        try:
            data["today_done"] = max(0, int(raw.get("today_done", data["today_done"])))
        except (TypeError, ValueError):
            pass
    return data


def _parse_json_list(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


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
            self._ensure_builtin_styles()
            self._db.execute("CREATE TABLE IF NOT EXISTS page_images(book_id TEXT, idx INTEGER, page INTEGER, image BLOB, PRIMARY KEY(book_id,idx))")
            self._db.execute("UPDATE chunks SET status='pending' WHERE status='reading'")
            self._db.commit()

    def _ensure_builtin_styles(self):
        now = _now()
        for sid, name, prompt, order in DEFAULT_READING_STYLES:
            self._db.execute(
                "INSERT OR IGNORE INTO reading_styles(style_id,name,prompt,is_builtin,sort_order,updated_at) "
                "VALUES(?,?,?,1,?,?)",
                (sid, name, prompt, order, now),
            )

    def _migrate(self):
        """平滑迁移老库，只增量补列与建表，绝不清空原有书籍和笔记。"""
        book_cols = {row[1] for row in self._db.execute("PRAGMA table_info(books)").fetchall()}
        chunk_cols = {row[1] for row in self._db.execute("PRAGMA table_info(chunks)").fetchall()}
        if "chapter_title" not in chunk_cols:
            self._db.execute("ALTER TABLE chunks ADD COLUMN chapter_title TEXT NOT NULL DEFAULT ''")
        add_book_cols = (
            ("archived", "INTEGER NOT NULL DEFAULT 0"),
            ("reading_style", "TEXT NOT NULL DEFAULT 'auto'"),
            ("co_read_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("co_read_chapter", "INTEGER NOT NULL DEFAULT 0"),
            ("overview", "TEXT NOT NULL DEFAULT ''"),
            ("characters_json", "TEXT NOT NULL DEFAULT ''"),
            ("quotes_json", "TEXT NOT NULL DEFAULT ''"),
            ("overview_updated_at", "REAL"),
            ("schedule_json", "TEXT NOT NULL DEFAULT ''"),
        )
        for col, spec in add_book_cols:
            if col not in book_cols:
                self._db.execute(f"ALTER TABLE books ADD COLUMN {col} {spec}")

    def close(self):
        with self._lock:
            self._db.close()

    # ---------- 插件运行态键值 ----------
    def get_state(self, key, default=""):
        with self._lock:
            row = self._db.execute("SELECT value FROM plugin_state WHERE key=?", (str(key),)).fetchone()
        return row["value"] if row else default

    def set_state(self, key, value):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO plugin_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value or "")),
            )

    def get_ui_prefs(self):
        raw = self.get_state("ui_prefs_json", "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_ui_pref(self, key, value):
        k = str(key or "").strip()[:60]
        if not k:
            raise ValueError("缺少偏好键名")
        prefs = self.get_ui_prefs()
        if value is None:
            prefs.pop(k, None)
        else:
            prefs[k] = value
        self.set_state("ui_prefs_json", json.dumps(prefs, ensure_ascii=False))
        return prefs

    # ---------- 阅读风格管理（内置可改/恢复 + 自定义新建/删除） ----------
    def list_reading_styles(self):
        with self._lock:
            rows = self._db.execute(
                "SELECT style_id,name,prompt,is_builtin,sort_order,updated_at FROM reading_styles "
                "ORDER BY is_builtin DESC, sort_order ASC, updated_at ASC"
            ).fetchall()
        out = []
        for r in rows:
            sid = r["style_id"]
            default_info = DEFAULT_STYLE_MAP.get(sid)
            def_name = default_info[0] if default_info else ""
            def_prompt = default_info[1] if default_info else ""
            is_builtin = bool(r["is_builtin"])
            is_modified = is_builtin and default_info is not None and (
                r["name"] != def_name or r["prompt"] != def_prompt
            )
            out.append({
                "style_id": sid,
                "name": r["name"],
                "prompt": r["prompt"],
                "is_builtin": is_builtin,
                "is_modified": is_modified,
                "default_name": def_name,
                "default_prompt": def_prompt,
                "sort_order": r["sort_order"],
                "updated_at": r["updated_at"],
            })
        return out

    def get_reading_style(self, style_id):
        sid = str(style_id or "").strip()
        if not sid:
            return None
        with self._lock:
            r = self._db.execute(
                "SELECT style_id,name,prompt,is_builtin,sort_order,updated_at FROM reading_styles WHERE style_id=?",
                (sid,),
            ).fetchone()
        if not r:
            return None
        default_info = DEFAULT_STYLE_MAP.get(sid)
        return {
            "style_id": r["style_id"],
            "name": r["name"],
            "prompt": r["prompt"],
            "is_builtin": bool(r["is_builtin"]),
            "default_name": default_info[0] if default_info else "",
            "default_prompt": default_info[1] if default_info else "",
        }

    def is_valid_style(self, style_id):
        sid = str(style_id or "").strip()
        if sid == "auto":
            return True
        return self.get_reading_style(sid) is not None

    def save_reading_style(self, style_id="", name="", prompt=""):
        sid = str(style_id or "").strip()
        clean_name = str(name or "").strip()[:30]
        clean_prompt = str(prompt or "").strip()[:1500]
        if not clean_name:
            raise ValueError("风格名称不能为空")
        if len(clean_prompt) < 6:
            raise ValueError("阅读提示词太短（至少 6 个字）")
        now = _now()
        with self._lock, self._db:
            if sid:
                existing = self._db.execute(
                    "SELECT is_builtin, sort_order FROM reading_styles WHERE style_id=?", (sid,)
                ).fetchone()
                if not existing:
                    raise ValueError("要编辑的风格不存在")
                self._db.execute(
                    "UPDATE reading_styles SET name=?, prompt=?, updated_at=? WHERE style_id=?",
                    (clean_name, clean_prompt, now, sid),
                )
            else:
                sid = "custom_" + uuid.uuid4().hex[:8]
                self._db.execute(
                    "INSERT INTO reading_styles(style_id,name,prompt,is_builtin,sort_order,updated_at) "
                    "VALUES(?,?,?,0,100,?)",
                    (sid, clean_name, clean_prompt, now),
                )
        return self.get_reading_style(sid)

    def reset_reading_style(self, style_id):
        sid = str(style_id or "").strip()
        default_info = DEFAULT_STYLE_MAP.get(sid)
        if not default_info:
            raise ValueError("只有内置风格支持恢复默认")
        name, prompt, order = default_info
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO reading_styles(style_id,name,prompt,is_builtin,sort_order,updated_at) "
                "VALUES(?,?,?,1,?,?)",
                (sid, name, prompt, order, _now()),
            )
        return self.get_reading_style(sid)

    def delete_reading_style(self, style_id):
        sid = str(style_id or "").strip()
        if sid in DEFAULT_STYLE_MAP:
            raise ValueError("内置风格不可删除，如需还原请点击「恢复默认」")
        with self._lock, self._db:
            cur = self._db.execute("DELETE FROM reading_styles WHERE style_id=? AND is_builtin=0", (sid,))
            if cur.rowcount == 0:
                raise ValueError("自定义风格不存在")
            self._db.execute("UPDATE books SET reading_style='auto', updated_at=? WHERE reading_style=?", (_now(), sid))
        return True

    # ---------- 书 ----------
    def add_book(self, title, text, author="", chunk_size=6000, reading_style="auto"):
        title = (title or "").strip() or "未命名"
        text = text or ""
        chunks = split_text(text, chunk_size)
        return self._insert(title, author, [text[a:b] for a, b in chunks], [], reading_style=reading_style)

    def add_pages(self, title, author, pages, reading_style="auto"):
        return self._insert(title, author, [text for _, text, _ in pages], pages, reading_style=reading_style)

    def add_chapters(self, title, author, chapters, source=None, reading_style="auto"):
        return self._insert(title, author, [text for _, text in chapters], [],
                            [name for name, _ in chapters], source, reading_style=reading_style)

    def _insert(self, title, author, texts, pages, names=None, source=None, reading_style="auto"):
        book_id = "book_" + uuid.uuid4().hex[:12]
        style = str(reading_style or "auto").strip()
        if not self.is_valid_style(style):
            style = "auto"
        total = len(texts)
        is_pdf = bool(pages)
        skip_flags = [
            (not is_pdf) and is_junk_section(names[i] if names else "", texts[i], i, total)
            for i in range(total)
        ]
        # 保护：绝不把整本书所有块全部跳过
        if total > 0 and all(skip_flags):
            skip_flags = [False] * total

        chunk_rows = []
        offset = 0
        for i, text in enumerate(texts):
            status = "skipped" if skip_flags[i] else "pending"
            chunk_rows.append((book_id, i, offset, offset + len(text), text, names[i] if names else "", status))
            offset += len(text)
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO books(book_id,title,author,total_chars,chunk_count,status,reading_style,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (book_id, title[:120], (author or "")[:80], sum(len(t) for t in texts), len(texts), "pending", style, now, now))
            self._db.executemany(
                'INSERT INTO chunks(book_id,idx,start,"end",text,chapter_title,summary,status) VALUES(?,?,?,?,?,?,"",?)',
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
        total = len(sections)
        skip_flags = [is_junk_section(title, body, i, total) for i, (title, body) in enumerate(sections)]
        if total > 0 and all(skip_flags):
            skip_flags = [False] * total

        updated = []
        offset = kept = skipped = 0
        for i, (title, body) in enumerate(sections):
            old = previous[body].popleft() if previous[body] else None
            done = old is not None and old["status"] == "done" and not skip_flags[i]
            if skip_flags[i]:
                st = "skipped"
                skipped += 1
                summary, read_at = (old["summary"] if old else ""), (old["read_at"] if old else None)
            elif done:
                st = "done"
                kept += 1
                summary, read_at = old["summary"], old["read_at"]
            else:
                st = "pending"
                summary, read_at = "", None
            updated.append((book_id, i, offset, offset + len(body), body, title, st, summary, read_at))
            offset += len(body)
        readable = total - skipped
        with self._lock, self._db:
            if not self.get_book(book_id):
                raise ValueError("书籍已删除")
            self._db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            self._db.executemany('INSERT INTO chunks(book_id,idx,start,"end",text,chapter_title,status,summary,read_at) VALUES(?,?,?,?,?,?,?,?,?)', updated)
            if supplied:
                self._db.execute("INSERT OR REPLACE INTO ebook_sources VALUES(?,?,?)", (book_id, *supplied))
            elif clear_ebook_source:
                self._db.execute("DELETE FROM ebook_sources WHERE book_id=?", (book_id,))
            new_status = "done" if readable > 0 and kept == readable else "paused"
            self._db.execute("UPDATE books SET chunk_count=?,total_chars=?,status=?,updated_at=? WHERE book_id=?",
                             (len(updated), offset, new_status, _now(), book_id))
            self._chapter_cache.pop(book_id, None)
        return readable, readable - kept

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

    def book_unit(self, book_id):
        """返回该书在界面中的展示单位：PDF 为「页」，按章切分为「章」，按字数分段为「段」。"""
        with self._lock:
            if self._db.execute("SELECT 1 FROM page_images WHERE book_id=? LIMIT 1", (book_id,)).fetchone():
                return "页"
            if self._db.execute(
                "SELECT 1 FROM chunks WHERE book_id=? AND status!='skipped' AND chapter_title!='' AND chapter_title NOT GLOB '第 [0-9]* 段' LIMIT 1",
                (book_id,),
            ).fetchone():
                return "章"
        return "段"

    def resolve_book_style(self, book_id):
        """返回生效的阅读风格 ID（内置或用户自定义风格）。"""
        book = self.get_book(book_id)
        if not book:
            return "literature"
        style = str(book.get("reading_style") or "auto").strip()
        if style and style != "auto" and self.get_reading_style(style) is not None:
            return style
        with self._lock:
            fmt_row = self._db.execute(
                "SELECT COALESCE((SELECT format FROM ebook_sources WHERE book_id=?), "
                "CASE WHEN EXISTS(SELECT 1 FROM page_images WHERE book_id=?) THEN 'pdf' ELSE '' END)",
                (book_id, book_id),
            ).fetchone()
            chunk_row = self._db.execute(
                "SELECT text FROM chunks WHERE book_id=? AND status!='skipped' ORDER BY idx LIMIT 1",
                (book_id,),
            ).fetchone()
        return infer_reading_style(
            book.get("title", ""),
            fmt_row[0] if fmt_row else "",
            chunk_row["text"] if chunk_row else "",
        )

    def set_reading_style(self, book_id, style):
        style = str(style or "auto").strip()
        if not self.is_valid_style(style):
            raise ValueError("不支持的阅读风格")
        with self._lock, self._db:
            self._db.execute("UPDATE books SET reading_style=?, updated_at=? WHERE book_id=?",
                             (style, _now(), book_id))
        return style, self.resolve_book_style(book_id)

    def set_co_read(self, book_id, enabled, chapter=None):
        book = self.get_book(book_id)
        if not book:
            raise ValueError("书不存在")
        en = 1 if enabled else 0
        ch = int(book.get("co_read_chapter") or 0) if chapter is None else max(0, int(chapter))
        with self._lock, self._db:
            self._db.execute(
                "UPDATE books SET co_read_enabled=?, co_read_chapter=?, updated_at=? WHERE book_id=?",
                (en, ch, _now(), book_id),
            )
        return bool(en), ch

    def get_overview(self, book_id):
        book = self.get_book(book_id)
        if not book:
            return None
        return {
            "overview": str(book.get("overview") or ""),
            "characters": _parse_json_list(book.get("characters_json")),
            "quotes": _parse_json_list(book.get("quotes_json")),
            "updated_at": book.get("overview_updated_at"),
        }

    def set_overview(self, book_id, overview, characters=None, quotes=None):
        clean_chars = []
        for item in (characters or []):
            if isinstance(item, dict) and str(item.get("name") or "").strip():
                clean_chars.append({
                    "name": str(item.get("name")).strip()[:30],
                    "desc": str(item.get("desc") or "").strip()[:120],
                })
        clean_quotes = [str(q).strip()[:200] for q in (quotes or []) if str(q).strip()][:8]
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "UPDATE books SET overview=?, characters_json=?, quotes_json=?, overview_updated_at=?, updated_at=? WHERE book_id=?",
                (str(overview or "").strip()[:2400],
                 json.dumps(clean_chars, ensure_ascii=False),
                 json.dumps(clean_quotes, ensure_ascii=False),
                 now, now, book_id),
            )
        return self.get_overview(book_id)

    def get_schedule(self, book_id):
        book = self.get_book(book_id)
        return normalize_schedule(book.get("schedule_json") if book else None)

    def set_schedule(self, book_id, patch):
        current = self.get_schedule(book_id)
        if isinstance(patch, dict):
            current.update(patch)
        normalized = normalize_schedule(current)
        with self._lock, self._db:
            self._db.execute(
                "UPDATE books SET schedule_json=?, updated_at=? WHERE book_id=?",
                (json.dumps(normalized, ensure_ascii=False), _now(), book_id),
            )
        return normalized

    # ---------- 共读批注 ----------
    def add_shared_note(self, book_id, content, chunk_idx=-1, source="chat"):
        text = str(content or "").strip()
        if not text:
            raise ValueError("批注内容不能为空")
        if not self.get_book(book_id):
            raise ValueError("书不存在")
        note_id = "note_" + uuid.uuid4().hex[:12]
        idx = -1 if chunk_idx is None else int(chunk_idx)
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO shared_notes(note_id,book_id,chunk_idx,content,source,created_at) VALUES(?,?,?,?,?,?)",
                (note_id, book_id, idx, text[:1200], str(source or "chat")[:20], now),
            )
        return {"note_id": note_id, "book_id": book_id, "chunk_idx": idx,
                "content": text[:1200], "source": str(source or "chat")[:20], "created_at": now}

    def list_shared_notes(self, book_id, chunk_idx=None, max_idx=None):
        sql = "SELECT note_id,book_id,chunk_idx,content,source,created_at FROM shared_notes WHERE book_id=?"
        args = [book_id]
        if chunk_idx is not None:
            sql += " AND chunk_idx=?"
            args.append(int(chunk_idx))
        if max_idx is not None:
            # -1 为全书批注：仅当进度 > 0 时允许，否则连全书批注也防剧透；章节批注必须 <= max_idx
            if max_idx < 0:
                return []
            sql += " AND (chunk_idx=-1 OR chunk_idx<=?)"
            args.append(int(max_idx))
        sql += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def delete_shared_note(self, note_id):
        with self._lock, self._db:
            n = self._db.execute("DELETE FROM shared_notes WHERE note_id=?", (str(note_id),)).rowcount
        return n > 0

    # ---------- 防剧透进度映射 ----------
    def spoiler_max_idx(self, book_id):
        """若书开启共读防剧透，返回允许模型/回忆看到的最高 chunk idx；未开启返回 None；0 进度返回 -1。"""
        book = self.get_book(book_id)
        if not book or not book.get("co_read_enabled"):
            return None
        ch = int(book.get("co_read_chapter") or 0)
        if ch <= 0:
            return -1
        with self._lock:
            rows = self._db.execute(
                "SELECT idx, status FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)
            ).fetchall()
        if not rows:
            return -1
        ranges = self.chapter_ranges(book_id)
        numbered = [(idx, span) for idx, span in ranges.items() if span and span[0] > 0]
        if numbered:
            # 允许所有结束章号 <= ch 的块，绝不放行包含第 ch+1 章的块
            allowed = [idx for idx, span in numbered if span[1] <= ch]
            if allowed:
                return max(allowed)
        # 无明确数字章号时，按非跳过可读顺序取前 ch 块
        readable = [r["idx"] for r in rows if r["status"] != "skipped"]
        if not readable:
            return -1
        pick = min(ch, len(readable)) - 1
        return readable[pick]

    def spoiler_limits_map(self, book_ids=None):
        """返回 {book_id: max_idx}，只包含开启了共读防剧透的书。"""
        limits = {}
        books = self.list_books() if book_ids is None else [self.get_book(bid) for bid in book_ids]
        for book in books:
            if not book:
                continue
            lim = self.spoiler_max_idx(book["book_id"])
            if lim is not None:
                limits[book["book_id"]] = lim
        return limits

    def is_user_finished_book(self, book_id):
        """判断是否未开防剧透，或用户共读进度已覆盖全书最后一章（用于决定能否展示全书总评）。"""
        lim = self.spoiler_max_idx(book_id)
        if lim is None:
            return True
        if lim < 0:
            return False
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(idx) FROM chunks WHERE book_id=? AND status!='skipped'", (book_id,)
            ).fetchone()
        max_readable = row[0] if row and row[0] is not None else -1
        return max_readable >= 0 and lim >= max_readable

    # ---------- 杂页管理 ----------
    def set_chunk_skipped(self, book_id, idx, skipped=True):
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT summary, status FROM chunks WHERE book_id=? AND idx=?", (book_id, int(idx))
            ).fetchone()
            if not row:
                raise ValueError("章节不存在")
            if skipped:
                new_status = "skipped"
            else:
                new_status = "done" if str(row["summary"] or "").strip() else "pending"
            self._db.execute(
                "UPDATE chunks SET status=?, error='' WHERE book_id=? AND idx=?",
                (new_status, book_id, int(idx)),
            )
        self.refresh_status(book_id, reopen_if_pending=True)
        return new_status

    def count_junk_candidates(self, book_id):
        with self._lock:
            if self._db.execute("SELECT 1 FROM page_images WHERE book_id=? LIMIT 1", (book_id,)).fetchone():
                return 0
            rows = self._db.execute(
                "SELECT idx, chapter_title, text, status FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)
            ).fetchall()
        total = len(rows)
        return sum(
            1 for r in rows
            if r["status"] != "skipped" and is_junk_section(r["chapter_title"], r["text"], r["idx"], total)
        )

    def auto_skip_junk_chunks(self, book_id, include_done=True):
        with self._lock:
            if self._db.execute("SELECT 1 FROM page_images WHERE book_id=? LIMIT 1", (book_id,)).fetchone():
                return 0
            rows = self._db.execute(
                "SELECT idx, chapter_title, text, status FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)
            ).fetchall()
        total = len(rows)
        targets = []
        for r in rows:
            if r["status"] == "skipped":
                continue
            if not include_done and r["status"] == "done":
                continue
            if is_junk_section(r["chapter_title"], r["text"], r["idx"], total):
                targets.append(r["idx"])
        # 绝不跳过全书所有块
        readable_left = sum(1 for r in rows if r["status"] != "skipped" and r["idx"] not in targets)
        if not targets or readable_left <= 0:
            return 0
        with self._lock, self._db:
            self._db.executemany(
                "UPDATE chunks SET status='skipped', error='' WHERE book_id=? AND idx=?",
                [(book_id, i) for i in targets],
            )
            self._db.execute("UPDATE books SET updated_at=? WHERE book_id=?", (_now(), book_id))
        self.refresh_status(book_id, reopen_if_pending=True)
        return len(targets)

    # ---------- 回忆 ----------
    def recalled_detailed(self, message, recent_book_id="", max_notes=2, max_shared=1, max_total_chars=400):
        from .recall import rank_notes_detailed
        books = self.list_books()
        if not books:
            return {"notes": [], "shared_notes": [], "mentioned_books": [], "active_book_id": ""}
        limits = self.spoiler_limits_map([b["book_id"] for b in books])
        with self._lock:
            raw_rows = self._db.execute(
                """SELECT b.book_id, b.title, c.idx, c.chapter_title, c.summary, p.page
                   FROM chunks c
                   JOIN books b USING(book_id)
                   LEFT JOIN page_images p USING(book_id,idx)
                   WHERE b.archived=0 AND c.status='done' AND c.summary!=''"""
            ).fetchall()
            raw_shared = self._db.execute(
                """SELECT n.note_id, n.book_id, b.title, n.chunk_idx, n.content, n.source
                   FROM shared_notes n
                   JOIN books b USING(book_id)
                   WHERE b.archived=0
                   ORDER BY n.created_at DESC"""
            ).fetchall()

        filtered_rows = []
        for row in raw_rows:
            bid = row["book_id"]
            if bid in limits and row["idx"] > limits[bid]:
                continue
            filtered_rows.append(dict(row))

        filtered_shared = []
        for row in raw_shared:
            bid = row["book_id"]
            if bid in limits:
                if limits[bid] < 0:
                    continue
                if row["chunk_idx"] >= 0 and row["chunk_idx"] > limits[bid]:
                    continue
            filtered_shared.append(dict(row))

        return rank_notes_detailed(
            message,
            filtered_rows,
            books=books,
            recent_book_id=recent_book_id,
            shared_notes=filtered_shared,
            max_notes=max_notes,
            max_shared=max_shared,
            max_total_chars=max_total_chars,
        )

    def recalled(self, message):
        """向后兼容旧接口：返回命中的笔记行列表。"""
        return self.recalled_detailed(message).get("notes", [])

    def list_books(self, include_archived=False):
        where = "" if include_archived else " WHERE b.archived=0"
        with self._lock:
            rows = self._db.execute(
                "SELECT b.*, COALESCE((SELECT format FROM ebook_sources s WHERE s.book_id=b.book_id), "
                "CASE WHEN EXISTS(SELECT 1 FROM page_images p WHERE p.book_id=b.book_id) THEN 'pdf' ELSE '' END) AS source_format, "
                "CASE WHEN EXISTS(SELECT 1 FROM page_images p WHERE p.book_id=b.book_id) THEN '页' "
                "WHEN EXISTS(SELECT 1 FROM chunks c WHERE c.book_id=b.book_id AND c.status!='skipped' AND c.chapter_title!='' AND c.chapter_title NOT GLOB '第 [0-9]* 段') THEN '章' "
                "ELSE '段' END AS unit, "
                "(SELECT COALESCE(SUM(c.[end]-c.start),0) FROM chunks c WHERE c.book_id=b.book_id AND c.status='done') AS done_chars,"
                "(SELECT COALESCE(SUM(c.[end]-c.start),0) FROM chunks c WHERE c.book_id=b.book_id AND c.status!='skipped') AS readable_chars,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status='done') AS done_count,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status!='skipped') AS readable_count,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status='skipped') AS skipped_count,"
                "(SELECT COUNT(*) FROM chunks c WHERE c.book_id=b.book_id AND c.status='failed') AS failed_count,"
                "(SELECT COUNT(*) FROM shared_notes n WHERE n.book_id=b.book_id) AS shared_note_count"
                " FROM books b" + where + " ORDER BY b.created_at DESC").fetchall()
        style_map = {s["style_id"]: s["name"] for s in self.list_reading_styles()}
        result = []
        for r in rows:
            item = dict(r)
            item["has_overview"] = bool(str(item.get("overview") or "").strip())
            item["characters"] = _parse_json_list(item.get("characters_json"))
            item["quotes"] = _parse_json_list(item.get("quotes_json"))
            item["schedule"] = normalize_schedule(item.get("schedule_json"))
            raw_style = str(item.get("reading_style") or "auto").strip()
            item["reading_style"] = raw_style if (raw_style == "auto" or raw_style in style_map) else "auto"
            resolved = (
                raw_style if (raw_style != "auto" and raw_style in style_map)
                else infer_reading_style(item.get("title", ""), item.get("source_format", ""))
            )
            item["resolved_style"] = resolved
            item["resolved_style_name"] = style_map.get(resolved, resolved)
            item["co_read_enabled"] = bool(item.get("co_read_enabled"))
            item["co_read_chapter"] = int(item.get("co_read_chapter") or 0)
            result.append(item)
        return result

    def set_archived(self, book_id, archived=True):
        with self._lock:
            self._db.execute("UPDATE books SET archived=?, updated_at=? WHERE book_id=?",
                             (1 if archived else 0, _now(), book_id))
            self._db.commit()
        book = self.get_book(book_id)
        return bool(book and book.get("archived"))

    def find_books(self, keyword):
        name = str(keyword or "").strip()
        if not name:
            return []
        target = normalize_title(name)
        target_series = series_key(name)
        all_books = self.list_books()
        matched = []
        for book in all_books:
            title = normalize_title(book["title"])
            if not title:
                continue
            if target and (target in title or title in target):
                matched.append(book)
                continue
            if target_series and target_series == series_key(book["title"]):
                matched.append(book)
        if matched:
            return matched
        # 书名未命中时，兜底按作者名匹配（支持「李娟」「马尔克斯」等写法）
        query_low = name.lower()
        for book in all_books:
            aliases = extract_author_aliases(book.get("author", ""))
            if not aliases:
                continue
            for alias in aliases:
                if alias == target or alias == query_low:
                    matched.append(book)
                    break
                if len(alias) >= 2 and not all(ord(c) < 128 for c in alias):
                    if alias in target or (len(target) >= 2 and target in alias):
                        matched.append(book)
                        break
                elif len(alias) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", query_low):
                    matched.append(book)
                    break
        return matched

    def find_similar(self, title, cutoff=0.6):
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
        book = self.get_book(book_id) or {}
        stamp = book.get("updated_at")
        cached = self._chapter_cache.get(book_id)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        with self._lock:
            rows = self._db.execute(
                "SELECT idx,text,chapter_title,status FROM chunks WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()
        per_chunk, titles, seen = {}, [], set()
        for row in rows:
            if row["status"] == "skipped":
                continue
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
        per_chunk, _titles = self.chapters(book_id)
        with self._lock:
            idxs = [row[0] for row in self._db.execute(
                "SELECT idx FROM chunks WHERE book_id=? AND status!='skipped' ORDER BY idx", (book_id,)).fetchall()]
        out = {}
        last = None
        for idx in idxs:
            numbers = [n for n in (chapter_number(x) for x in (per_chunk.get(idx) or [])) if n]
            if numbers:
                out[idx] = (min(numbers), max(numbers))
                last = max(numbers)
            elif last is not None:
                out[idx] = (last, last)
        first = None
        for idx in idxs:
            if idx in out:
                first = out[idx][0] if first is None else first
                continue
            if first is not None:
                out[idx] = (first, first)
        return out

    def reading_position(self, book_id):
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
            self._db.execute("DELETE FROM shared_notes WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM ebook_sources WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM page_images WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM books WHERE book_id=?", (book_id,))
            self._db.commit()

    def refresh_status(self, book_id, reopen_if_pending=False):
        with self._lock, self._db:
            remaining = self._db.execute(
                "SELECT COUNT(*) FROM chunks WHERE book_id=? AND status NOT IN ('done','skipped')",
                (book_id,),
            ).fetchone()[0]
            readable = self._db.execute(
                "SELECT COUNT(*) FROM chunks WHERE book_id=? AND status!='skipped'",
                (book_id,),
            ).fetchone()[0]
            if readable > 0 and not remaining:
                self.set_book_status(book_id, "done")
            elif reopen_if_pending and remaining > 0:
                book = self.get_book(book_id)
                if book and book.get("status") == "done":
                    done = self._db.execute(
                        "SELECT COUNT(*) FROM chunks WHERE book_id=? AND status='done'", (book_id,)
                    ).fetchone()[0]
                    self.set_book_status(book_id, "paused" if done > 0 else "pending")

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

    def previous_done_summaries(self, book_id, idx, count=2, per_chars=160):
        """取当前块之前最近 count 块已读笔记（按顺序返回），供连贯阅读带前情脉络。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT idx, chapter_title, summary FROM chunks "
                "WHERE book_id=? AND idx<? AND status='done' AND summary!='' ORDER BY idx DESC LIMIT ?",
                (book_id, int(idx), max(1, int(count))),
            ).fetchall()
        if not rows:
            return []
        items = []
        for row in reversed(rows):
            summary = re.sub(r"\s+", " ", str(row["summary"] or "")).strip()
            if len(summary) > per_chars:
                cut = summary[:per_chars]
                for sep in ("。", "！", "？", "；"):
                    pos = cut.rfind(sep)
                    if pos >= per_chars // 2:
                        cut = cut[:pos + 1]
                        break
                summary = cut
            title = str(row["chapter_title"] or f"第 {row['idx'] + 1} 段")
            items.append((title, summary))
        return items

    def previous_done_summary(self, book_id, idx, max_chars=220):
        """兼容单条前情调用：取最近 1 块已读笔记。"""
        items = self.previous_done_summaries(book_id, idx, count=1, per_chars=max_chars)
        return items[0] if items else ("", "")

    def next_pending(self, book_id):
        with self._lock:
            row = self._db.execute(
                "SELECT idx,text,chapter_title FROM chunks WHERE book_id=? AND status='pending' ORDER BY idx LIMIT 1",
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
        sql = ("UPDATE chunks SET status='pending',summary='',error='' "
               "WHERE book_id=? AND status='done'")
        args = [book_id]
        if until_idx is not None:
            sql += " AND idx<=?"
            args.append(int(until_idx))
        with self._lock:
            n = self._db.execute(sql, args).rowcount
            if until_idx is None:
                self._db.execute(
                    "UPDATE books SET status='pending', overview='', characters_json='', quotes_json='', "
                    "overview_updated_at=NULL, updated_at=? WHERE book_id=?",
                    (_now(), book_id),
                )
            else:
                self._db.execute("UPDATE books SET status='pending', updated_at=? WHERE book_id=?",
                                 (_now(), book_id))
            self._db.commit()
        return n

    # ---------- 检索 ----------
    def _chunk_rows(self, book_id=None):
        sql = ("SELECT c.book_id,c.idx,c.start,c.\"end\",c.text,c.chapter_title,b.title,b.author FROM chunks c"
               " JOIN books b ON b.book_id=c.book_id WHERE b.archived=0 AND c.status!='skipped'")
        args = []
        if book_id:
            sql += " AND c.book_id=?"
            args.append(book_id)
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    @staticmethod
    def _query_book_hints(query, rows):
        """跨书检索时，检测查询词是否隐含某本书的书名或作者名，用于温和排序加权（不屏蔽他书）。"""
        raw = str(query or "").strip()
        if not raw:
            return set()
        q_low = raw.lower()
        q_norm = normalize_title(raw)
        hints = set()
        seen = {}
        for row in rows:
            bid = row["book_id"]
            if bid not in seen:
                seen[bid] = (row["title"], row["author"] if "author" in row.keys() else "")
        for bid, (title, author) in seen.items():
            tnorm = normalize_title(title)
            if len(tnorm) >= 2 and (tnorm in q_norm or tnorm in q_low):
                hints.add(bid)
                continue
            for alias in extract_author_aliases(author):
                if all(ord(c) < 128 for c in alias):
                    if len(alias) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", q_low):
                        hints.add(bid)
                        break
                elif alias in q_norm or alias in q_low:
                    hints.add(bid)
                    break
        return hints

    def search_with_meta(self, query, book_id=None, limit=8, snippet=400, max_idx_by_book=None, preferred_book_id=""):
        """带权重原文检索，支持防剧透物理拦截、精确短语加权与近期会话温和偏置。"""
        terms = keyword_terms(query)
        if not terms:
            return [], 0
        all_rows = self._chunk_rows(book_id)
        if not all_rows:
            return [], 0
        limits = max_idx_by_book or {}
        rows = []
        blocked_rows = []
        for row in all_rows:
            bid = row["book_id"]
            if bid in limits and row["idx"] > limits[bid]:
                blocked_rows.append(row)
            else:
                rows.append(row)

        exact_phrases = _query_phrases(query)
        query_hints = set() if book_id else self._query_book_hints(query, rows)

        def _rank(subset):
            if not subset:
                return []
            total = len(subset)
            lowers = [row["text"].lower() for row in subset]
            title_lowers = [str(row["chapter_title"] or "").lower() for row in subset]

            weighted = []
            for term, base in terms:
                df = 0
                for low, tlow in zip(lowers, title_lowers):
                    if term in low or (tlow and term in tlow):
                        df += 1
                if df == 0:
                    continue
                idf = math.log((total + 1.0) / (df + 0.5)) + 1.0
                if total > 2 and df >= total * 0.6:
                    idf *= 0.15
                weighted.append((term, base * idf))
            if not weighted:
                return []
            total_terms = len(weighted)
            weights = sorted(weighted, key=lambda item: -item[1])[:40]

            # 为精确短语（如冷门小角色全名、具体台词）计算稀有度加权，防止单字/二字高频子串淹没精确命中
            phrase_weights = []
            for ph in exact_phrases:
                pdf = 0
                for low, tlow in zip(lowers, title_lowers):
                    if ph in low or (tlow and ph in tlow):
                        pdf += 1
                if pdf == 0:
                    continue
                pidf = math.log((total + 1.0) / (pdf + 0.5)) + 1.0
                if total > 2 and pdf >= total * 0.6:
                    pidf *= 0.2
                pbase = 3.2 if len(ph) >= 3 else 1.6
                phrase_weights.append((ph, pbase * pidf))

            hits = []
            for row, low, tlow in zip(subset, lowers, title_lowers):
                points = []
                score = 0.0
                matched = 0
                for term, weight in weights:
                    in_body = low.find(term)
                    in_title = bool(tlow and term in tlow)
                    if in_body < 0 and not in_title:
                        continue
                    matched += 1
                    if in_title:
                        score += weight * 2.2
                    if in_body >= 0:
                        count = low.count(term)
                        # 对数词频：多次出现有合理增益，但不至于让单一常见词反复刷分盖过精确全名
                        tf = 1.0 + 0.85 * math.log1p(min(count, 40) - 1)
                        score += weight * tf
                        pos = in_body
                        for _ in range(min(count, 40)):
                            points.append((pos, weight))
                            pos = low.find(term, pos + 1)
                            if pos < 0:
                                break
                for ph, pweight in phrase_weights:
                    in_body = low.find(ph)
                    in_title = bool(tlow and ph in tlow)
                    if in_body < 0 and not in_title:
                        continue
                    if in_title:
                        score += pweight * 1.6
                    if in_body >= 0:
                        pcount = low.count(ph)
                        score += pweight * (1.0 + 0.5 * math.log1p(min(pcount, 20) - 1))
                        pos = in_body
                        for _ in range(min(pcount, 20)):
                            points.append((pos, pweight * 1.4))
                            pos = low.find(ph, pos + 1)
                            if pos < 0:
                                break
                if score <= 0:
                    continue
                coverage = matched / total_terms
                score *= (0.75 + 0.50 * coverage)
                if not book_id:
                    bid = row["book_id"]
                    if bid in query_hints:
                        score *= 1.45
                    elif preferred_book_id and bid == preferred_book_id:
                        score *= 1.22
                text = row["text"]
                span = max(120, snippet)
                if points:
                    anchor = _densest_anchor(points, span)
                    half = max(60, snippet // 2)
                    center = anchor + span // 2
                    lo = max(0, min(center - half, max(0, len(text) - snippet)))
                else:
                    lo = 0
                hi = min(len(text), lo + max(snippet, 2 * max(60, snippet // 2)))
                hits.append({
                    "book_id": row["book_id"], "title": row["title"], "idx": row["idx"],
                    "score": round(score, 2),
                    "coverage": round(coverage, 2),
                    "start": row["start"] + lo, "end": row["start"] + hi,
                    "snippet": text[lo:hi],
                })
            hits.sort(key=lambda item: (-item["score"], -item["coverage"]))
            return hits[:limit]

        hits = _rank(rows)
        blocked_count = 0
        if not hits and blocked_rows:
            # 仅统计是否被防剧透藏住，绝不泄露任何正文
            q_terms = list(dict.fromkeys(exact_phrases + [t for t, _ in terms[:24]]))
            for row in blocked_rows:
                low = row["text"].lower()
                if any(t in low for t in q_terms):
                    blocked_count += 1
        return hits, blocked_count

    def search(self, query, book_id=None, limit=8, snippet=400, max_idx_by_book=None, preferred_book_id=""):
        hits, _blocked = self.search_with_meta(
            query,
            book_id=book_id,
            limit=limit,
            snippet=snippet,
            max_idx_by_book=max_idx_by_book,
            preferred_book_id=preferred_book_id,
        )
        return hits

    def search_notes(self, query, book_id=None, limit=5, max_idx_by_book=None, preferred_book_id=""):
        """检索机器人已写好的读书笔记和共读批注（严格遵守防剧透上限，支持近期书温和加权）。"""
        terms = keyword_terms(query)
        if not terms:
            return []
        limits = max_idx_by_book or {}
        sql = (
            "SELECT c.book_id, b.title, b.author, c.idx, c.chapter_title, c.summary, p.page "
            "FROM chunks c JOIN books b ON b.book_id=c.book_id "
            "LEFT JOIN page_images p USING(book_id,idx) "
            "WHERE b.archived=0 AND c.status='done' AND c.summary!=''"
        )
        args = []
        if book_id:
            sql += " AND c.book_id=?"
            args.append(book_id)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
            nsql = (
                "SELECT n.note_id, n.book_id, b.title, b.author, n.chunk_idx, n.content, n.source "
                "FROM shared_notes n JOIN books b ON b.book_id=n.book_id WHERE b.archived=0"
            )
            nargs = []
            if book_id:
                nsql += " AND n.book_id=?"
                nargs.append(book_id)
            note_rows = self._db.execute(nsql, nargs).fetchall()

        docs = []
        for r in rows:
            bid = r["book_id"]
            if bid in limits and r["idx"] > limits[bid]:
                continue
            docs.append({
                "kind": "summary",
                "book_id": bid,
                "title": r["title"],
                "author": r["author"],
                "idx": r["idx"],
                "chapter": r["chapter_title"] or (f"PDF 第 {r['page']} 页" if r["page"] else f"第 {r['idx'] + 1} 段"),
                "text": r["summary"],
            })
        for r in note_rows:
            bid = r["book_id"]
            if bid in limits:
                if limits[bid] < 0:
                    continue
                if r["chunk_idx"] >= 0 and r["chunk_idx"] > limits[bid]:
                    continue
            docs.append({
                "kind": "shared",
                "book_id": bid,
                "title": r["title"],
                "author": r["author"],
                "idx": r["chunk_idx"],
                "chapter": f"第 {r['chunk_idx'] + 1} 章批注" if r["chunk_idx"] >= 0 else "全书共读批注",
                "text": r["content"],
            })
        if not docs:
            return []
        query_hints = set() if book_id else self._query_book_hints(query, docs)
        total = len(docs)
        lowers = [(d["chapter"] + "\n" + d["text"]).lower() for d in docs]
        weighted = []
        for term, base in terms:
            df = sum(1 for low in lowers if term in low)
            if df == 0:
                continue
            idf = math.log((total + 1.0) / (df + 0.5)) + 1.0
            if total > 3 and df >= total * 0.5:
                idf *= 0.2
            weighted.append((term, base * idf))
        if not weighted:
            return []
        weighted.sort(key=lambda item: -item[1])
        top_w = weighted[:30]
        scored = []
        for doc, low in zip(docs, lowers):
            score = 0.0
            for term, w in top_w:
                if term in low:
                    cnt = low.count(term)
                    score += w * (1.0 + 0.75 * math.log1p(min(cnt, 12) - 1))
            if score > 0:
                if not book_id:
                    bid = doc["book_id"]
                    if bid in query_hints:
                        score *= 1.45
                    elif preferred_book_id and bid == preferred_book_id:
                        score *= 1.22
                out_doc = {k: v for k, v in doc.items() if k != "author"}
                scored.append((round(score, 2), out_doc))
        scored.sort(key=lambda item: -item[0])
        return [{**doc, "score": sc} for sc, doc in scored[:limit]]

    def toc(self, book_id, head=50, limit=300, max_idx=None):
        sql = "SELECT idx,chapter_title,text,status FROM chunks WHERE book_id=? AND status!='skipped'"
        args = [book_id]
        if max_idx is not None:
            sql += " AND idx<=?"
            args.append(int(max_idx))
        sql += " ORDER BY idx LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        out = []
        for row in rows:
            text = (row["text"] or "").strip().replace("\n", " ")
            out.append({
                "idx": row["idx"],
                "title": row["chapter_title"] or "",
                "status": row["status"],
                "head": text[:head],
            })
        return out

    # ---------- 导出 Markdown 读书手账 ----------
    def export_book_markdown(self, book_id):
        book = self.get_book(book_id)
        if not book:
            raise ValueError("书不存在")
        unit = self.book_unit(book_id)
        resolved_style = self.resolve_book_style(book_id)
        style_obj = self.get_reading_style(resolved_style)
        style_label = style_obj["name"] if style_obj else resolved_style
        chunks = self.list_chunks(book_id, limit=5000)
        notes = self.list_shared_notes(book_id)
        by_chunk = {}
        whole_notes = []
        for n in notes:
            if n["chunk_idx"] < 0:
                whole_notes.append(n)
            else:
                by_chunk.setdefault(n["chunk_idx"], []).append(n)

        readable = [c for c in chunks if c["status"] != "skipped"]
        done = [c for c in readable if c["status"] == "done"]
        lines = [f"# 《{book['title']}》读书手账", ""]
        meta = []
        if book.get("author"):
            meta.append(f"- **作者**：{book['author']}")
        meta.append(f"- **阅读风格**：{style_label}")
        meta.append(f"- **阅读进度**：已读 {len(done)} / {len(readable)} {unit}")
        meta.append(f"- **导出时间**：{time.strftime('%Y-%m-%d %H:%M')}")
        lines.extend(meta)
        lines.append("")

        ov = self.get_overview(book_id) or {}
        if ov.get("overview"):
            lines.extend(["## 全书总评", "", ov["overview"], ""])
        if ov.get("characters"):
            lines.append("### 人物小档案")
            lines.append("")
            for ch in ov["characters"]:
                desc = f"：{ch['desc']}" if ch.get("desc") else ""
                lines.append(f"- **{ch['name']}**{desc}")
            lines.append("")
        if ov.get("quotes"):
            lines.append("### 摘录金句")
            lines.append("")
            for q in ov["quotes"]:
                lines.append(f"> {q}")
                lines.append("")

        if whole_notes:
            lines.extend(["## 全书共读批注", ""])
            for n in reversed(whole_notes):
                stamp = time.strftime("%Y-%m-%d", time.localtime(n["created_at"])) if n.get("created_at") else ""
                lines.append(f"- {n['content']}" + (f"（{stamp}）" if stamp else ""))
            lines.append("")

        lines.extend(["## 分章读书笔记", ""])
        if not done:
            lines.append("（本书还没有写完的读书笔记）")
        else:
            for c in done:
                heading = (
                    f"PDF 第 {c['page']} 页"
                    if c.get("page")
                    else (c.get("chapter_title") or f"第 {c['idx'] + 1} {unit}")
                )
                lines.append(f"### {heading}")
                lines.append("")
                for para in re.split(r"\r?\n+", str(c.get("summary") or "").strip()):
                    para = para.strip()
                    if para:
                        lines.append(para)
                        lines.append("")
                c_notes = by_chunk.get(c["idx"]) or []
                if c_notes:
                    lines.append("**共读批注：**")
                    lines.append("")
                    for n in reversed(c_notes):
                        lines.append(f"- {n['content']}")
                    lines.append("")

        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", book["title"]).strip() or "book"
        return f"《{safe_name}》读书手账.md", "\n".join(lines).strip() + "\n"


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
EDITION_TAIL = re.compile(r"(全本|全集|完整版|完结版|未删减|无删减|精校版|修订版|增订版|典藏版|珍藏版|新版|旧版|第二版|第一版|第三版)$")

AUTHOR_BRACKET_RE = re.compile(r"(?:\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）|〔[^〕]*〕|〈[^〉]*〉|<[^>]*>)")
AUTHOR_SPLIT_RE = re.compile(r"(?:[，、；;/｜|]+|\s+(?:and|与|和|及)\s+|\s*&\s*)", re.IGNORECASE)
AUTHOR_ROLE_TAIL_RE = re.compile(
    r"(?:\s*(?:原著|编著|合著|主编|编撰|编译|译著|整理|注释|评注|校注|口述|撰稿|绘著|著|编|译|绘|续|校|注|撰|辑))+$"
)
AUTHOR_TRANSLATOR_ONLY_RE = re.compile(r"(?:译|校|注|绘|审订|审校)$")
AUTHOR_ORG_SUFFIX_RE = re.compile(r"(?:出版社|编辑部|编委会|委员会|工作室|编译组|编写组|课题组|研究院|研究所|学会)$")
AUTHOR_PLACEHOLDERS = frozenset({
    "佚名", "未知", "无名", "无名氏", "不详", "未知作者", "群作者", "作者", "编者", "主编",
    "译者", "编委会", "编辑部", "出版社", "工作室", "团队", "网友", "网络", "整理",
    "unknown", "anonymous", "anon", "none", "null", "n/a", "various", "admin", "editor", "author",
    "epub", "pdf", "txt", "mobi", "azw3",
})
QUERY_PHRASE_SPLIT_RE = re.compile(r"[，,。！？?!；;：:、（）()《》“”\"'【】\[\]\s]+")


def normalize_title(title):
    cleaned = TITLE_NOISE.sub("", str(title or "")).lower()
    return EDITION_TAIL.sub("", cleaned) or cleaned


def series_key(title):
    return SERIES_TAIL.sub("", normalize_title(title))


def extract_author_aliases(author, extra_stopwords=None):
    """从 books.author 提取可用于书目识别的干净作者名别名列表。

    自动清理国籍/朝代括号（如 [美]、(清)）、署名角色后缀（著/编/续），
    过滤佚名/机构/译者等干扰项，并为外文译名补充姓氏简称（如「马尔克斯」「海明威」）。
    """
    raw = str(author or "").strip()
    if not raw:
        return []
    stop = set(AUTHOR_PLACEHOLDERS)
    if extra_stopwords:
        stop.update(extra_stopwords)

    raw_segments = [seg.strip() for seg in AUTHOR_SPLIT_RE.split(raw) if seg.strip()]
    primary_segs = []
    translator_segs = []
    for seg in raw_segments:
        # 仅在去掉括号后仍有正文时剥离括号标签（如「[美] 海明威」）；若整段都在括号内则保留括号里的姓名
        stripped = AUTHOR_BRACKET_RE.sub(" ", seg).strip()
        if not stripped:
            stripped = re.sub(r"[\[\]【】()（）〔〕〈〉<>]", " ", seg).strip()
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if not stripped:
            continue
        is_trans_only = bool(AUTHOR_TRANSLATOR_ONLY_RE.search(stripped)) and not re.search(r"(?:编译|译著|著)$", stripped)
        cleaned = AUTHOR_ROLE_TAIL_RE.sub("", stripped).strip()
        if not cleaned:
            continue
        if is_trans_only:
            translator_segs.append(cleaned)
        else:
            primary_segs.append(cleaned)

    chosen_segs = primary_segs or translator_segs
    aliases = set()
    for seg in chosen_segs:
        if AUTHOR_ORG_SUFFIX_RE.search(seg):
            continue
        has_cjk = bool(CJK.search(seg))
        if has_cjk:
            norm = normalize_title(seg)
            if len(norm) >= 2 and norm not in stop:
                aliases.add(norm)
            # 外文音译名（如「欧内斯特·海明威」「加西亚·马尔克斯」）：补充末段姓氏
            parts = [p for p in re.split(r"[·・•\.\-\s]+", seg) if p]
            if len(parts) >= 2:
                last = normalize_title(parts[-1])
                if len(last) >= 2 and last not in stop:
                    aliases.add(last)
        else:
            clean_en = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9.\-'\s]+", " ", seg)).strip().lower()
            if len(clean_en) >= 3 and clean_en not in stop:
                aliases.add(clean_en)
            words = [w for w in re.split(r"[\s.]+", clean_en) if w]
            if len(words) >= 2 and len(words[-1]) >= 4 and words[-1] not in stop:
                aliases.add(words[-1])
    return sorted(aliases, key=len, reverse=True)


def _query_phrases(query, limit=6):
    """从查询串拆出保留完整顺序的短语（长度 >= 2），用于精确匹配冷门人名与台词。"""
    raw = str(query or "").strip().lower()
    if not raw:
        return []
    out = []
    seen = set()
    for seg in QUERY_PHRASE_SPLIT_RE.split(raw):
        seg = seg.strip()
        if len(seg) < 2 or seg in seen:
            continue
        seen.add(seg)
        out.append(seg)
        if len(out) >= limit:
            break
    return out


def chapter_number(name):
    match = CHAPTER.search(str(name or ""))
    if not match:
        return None
    return _cn_to_int(match.group(1))


def _cn_to_int(text):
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
    size = len(term)
    if size <= 1:
        return 0.0
    if size == 2:
        return 1.0
    if size == 3:
        return 1.8
    return 2.6


def keyword_terms(query, limit=120):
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
    for match in CHAPTER.finditer(query):
        value = _cn_to_int(match.group(1))
        if value:
            terms.append((f"第{value}{match.group(2)}", 3.0))
    seen, result = set(), []
    for term, weight in sorted(terms, key=lambda item: -item[1]):
        if len(term) < 2 or term in seen:
            continue
        seen.add(term)
        result.append((term, weight))
    return result[:limit] if limit else result


def keywords(query):
    return [term for term, _weight in keyword_terms(query)]


def _densest_anchor(points, span):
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
