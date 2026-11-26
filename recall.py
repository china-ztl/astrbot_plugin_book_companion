# -*- coding: utf-8 -*-
"""第 2 层轻量自动回忆引擎（纯本地零 API 费用，毫秒级四步漏斗）。

四步漏斗：
1. 书名/简称识别 + 近期会话轻续航（锁定书范围）
2. 2-4 字中文词 + 英文词 + 人物档案专名提取，过滤口语停用词
3. 全书库 IDF（稀有度）打分，既放开「曹操/海瑞/围城/荔枝」等 2 字专名，又压制泛词防误触发
4. 硬门槛 + 最多 2 条笔记 + 1 条共读批注，整体严格不超过 400 字（默认）
"""

import math
import re

from .store import keyword_terms, normalize_title, series_key

# 保留专业书常见术语同义词映射，兼顾理工/社科书
ALIASES = (
    ("四分之一波长", "四分之一波长变换器", "λ/4", "quarter-wave", "quarter wave"),
    ("回波损耗", "return loss"),
    ("史密斯圆图", "史密斯图", "smith chart", "smith圆图"),
    ("特性阻抗", "characteristic impedance"),
    ("反射系数", "reflection coefficient"),
    ("驻波比", "vswr", "standing wave ratio"),
    ("散射参数", "s参数", "s-parameters"),
    ("单支节", "单枝节", "single stub", "single-stub"),
)

# 口语高频停用词：避免日常闲聊误触发自动回忆
STOPWORDS = frozenset({
    "我们", "你们", "他们", "她们", "它们", "自己", "大家", "别人", "人家",
    "觉得", "感觉", "认为", "以为", "知道", "明白", "理解", "发现", "希望",
    "什么", "怎么", "怎样", "如何", "为什么", "为何", "哪里", "哪个", "哪些",
    "可以", "能够", "应该", "必须", "需要", "想要", "愿意", "可能", "大概",
    "真的", "确实", "其实", "反正", "不过", "但是", "可是", "然而", "虽然",
    "因为", "所以", "如果", "要是", "只要", "只有", "即使", "虽然", "然后",
    "这个", "那个", "这些", "那些", "一个", "一些", "一点", "一下", "一样",
    "一直", "已经", "正在", "曾经", "刚刚", "马上", "现在", "以前", "以后",
    "今天", "明天", "昨天", "晚上", "早上", "中午", "下午", "刚才", "最近",
    "晚安", "早安", "午安", "你好", "您好", "谢谢", "感谢", "不好", "好的",
    "哈哈", "呵呵", "嗯嗯", "哦哦", "没事", "没有", "不是", "就是", "还是",
    "或者", "而且", "并且", "另外", "同时", "比较", "非常", "特别", "太好了",
    "有点", "有些", "很多", "不少", "全部", "所有", "各种", "时候", "时间",
    "东西", "事情", "问题", "地方", "方面", "原因", "结果", "过程", "情况",
    "喜欢", "讨厌", "好看", "不错", "意思", "有趣", "看看", "聊聊", "说说",
    "讲讲", "谈谈", "提到", "说起", "关于", "对于", "故事", "内容", "情节",
    "人物", "主角", "作者", "书里", "书中", "这本", "那本", "本书", "一本书",
    "这本书", "那本书", "读完", "看完", "看到", "读到", "前面", "后面", "里面",
    "上面", "下面", "之前", "之后", "开始", "结束", "最后", "后来", "原来",
    "怎么看", "怎么样", "有没有", "是不是", "能不能", "好不好", "干嘛", "吃饭",
    "睡觉", "天气", "下雨", "好冷", "好热", "好累", "上班", "下班", "周末",
    "what", "the", "how", "why", "who", "when", "where", "which", "that", "this",
    "with", "from", "have", "about", "book", "read", "chapter", "hello", "thanks",
})

ALIAS_SUFFIX_RE = re.compile(r"(?:那些事儿|那些事|演义|全传|传记|讲义|全集|选集|文集)$")


def _book_aliases(title):
    """为书名生成用于聊天识别的简称集合（仅保留长度 >= 2 且非停用词）。"""
    raw = str(title or "").strip()
    if not raw:
        return []
    candidates = set()
    # 去掉括号/冒号副标题
    head = re.split(r"[:：(\[（【]", raw, maxsplit=1)[0].strip()
    for base in (raw, head):
        norm = normalize_title(base)
        if len(norm) >= 2:
            candidates.add(norm)
        sk = series_key(base)
        if len(sk) >= 2:
            candidates.add(sk)
        trimmed = ALIAS_SUFFIX_RE.sub("", norm)
        if len(trimmed) >= 2 and trimmed != norm:
            candidates.add(trimmed)
    return sorted((a for a in candidates if len(a) >= 2 and a not in STOPWORDS), key=len, reverse=True)


def _crop_snippet(text, terms, max_len=175):
    """按命中词密集区裁剪精简笔记，尽量停在句末标点。"""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= max_len:
        return clean
    low = clean.lower()
    positions = []
    for term in terms:
        pos = low.find(term)
        if pos >= 0:
            positions.append(pos)
    if positions:
        anchor = min(positions)
        lo = max(0, anchor - max_len // 3)
        if lo > 0:
            # 尽量从前一个句号后开始
            for sep in ("。", "！", "？", "；"):
                prev = clean.rfind(sep, max(0, lo - 40), lo)
                if prev >= 0:
                    lo = prev + 1
                    break
    else:
        lo = 0
    hi = min(len(clean), lo + max_len)
    snippet = clean[lo:hi]
    if hi < len(clean):
        for sep in ("。", "！", "？", "；"):
            cut = snippet.rfind(sep)
            if cut >= max_len // 2:
                snippet = snippet[:cut + 1]
                break
        else:
            snippet = snippet.rstrip("，、, ") + "…"
    if lo > 0:
        snippet = "…" + snippet.lstrip("，、,。！？ ")
    return snippet


def rank_notes_detailed(
    message,
    rows,
    books=None,
    recent_book_id="",
    shared_notes=None,
    max_notes=2,
    max_shared=1,
    max_total_chars=400,
):
    """四步漏斗回忆：返回 {notes, shared_notes, mentioned_books, active_book_id}。"""
    raw_msg = str(message or "").strip()
    if not raw_msg:
        return {"notes": [], "shared_notes": [], "mentioned_books": [], "active_book_id": ""}

    query_low = raw_msg.lower()
    query_norm = normalize_title(raw_msg)
    books = list(books or [])
    book_by_id = {b["book_id"]: b for b in books if b.get("book_id")}

    # ---------- 第 1 步：识别明确提到的书名 + 人物专名 ----------
    mentioned_ids = []
    mentioned_aliases = set()
    for book in books:
        bid = book.get("book_id")
        if not bid:
            continue
        aliases = _book_aliases(book.get("title", ""))
        for alias in aliases:
            if alias in query_norm or alias in query_low:
                if bid not in mentioned_ids:
                    mentioned_ids.append(bid)
                mentioned_aliases.add(alias)
                break

    char_hits_by_book = {}
    for book in books:
        bid = book.get("book_id")
        if not bid:
            continue
        for ch in (book.get("characters") or []):
            cname = str((ch.get("name") if isinstance(ch, dict) else ch) or "").strip()
            if len(cname) >= 2 and cname not in STOPWORDS and cname.lower() in query_low:
                char_hits_by_book.setdefault(bid, set()).add(cname.lower())

    mentioned_books = [book_by_id[bid] for bid in mentioned_ids if bid in book_by_id]

    # ---------- 第 2 步：提取候选词（保留 2 字专名，剔除停用词与书名本身） ----------
    alias_groups = [group for group in ALIASES if any(term in query_low for term in group)]
    identifiers = re.findall(r"(?<![a-z0-9])s[1-9][1-9](?![a-z0-9])", query_low)

    raw_terms = keyword_terms(raw_msg, limit=80)
    query_terms = []
    for term, base in raw_terms:
        if term in STOPWORDS:
            continue
        # 去掉被已命中书名完全包含的片段，防止书名本身淹没具体情节词
        if mentioned_aliases and any(term in alias for alias in mentioned_aliases):
            continue
        query_terms.append((term, base))

    # 把命中的人物档案名显式加入高权重词
    all_char_terms = {name for names in char_hits_by_book.values() for name in names}
    existing_t = {t for t, _ in query_terms}
    for cname in all_char_terms:
        if cname not in existing_t:
            query_terms.insert(0, (cname, 3.0))

    # 锁定候选池：明确提了书名就只看那几本；否则全书库参与 IDF 竞争
    candidates = list(rows or [])
    if mentioned_ids:
        id_set = set(mentioned_ids)
        candidates = [r for r in candidates if r.get("book_id") in id_set]

    # ---------- 第 3 步：全书库 IDF（稀有度）打分 ----------
    all_rows = list(rows or [])
    corpus_size = len(all_rows)
    corpus_texts = [
        (str(r.get("chapter_title") or "") + "\n" + str(r.get("summary") or "")).lower()
        for r in all_rows
    ]

    weighted_terms = []
    for term, base in query_terms:
        if corpus_size == 0:
            break
        df = sum(1 for txt in corpus_texts if term in txt)
        if df == 0:
            continue
        ratio = df / max(1, corpus_size)
        is_char = term in all_char_terms
        # 2 字词必须具有足够区分度（只在少数笔记里出现），避免普通双字词误召回
        if len(term) == 2 and not is_char and corpus_size >= 5 and ratio > 0.22:
            continue
        idf = math.log((corpus_size + 1.5) / (df + 0.5)) + 0.5
        if not is_char and corpus_size >= 4 and ratio >= 0.35:
            idf *= 0.1
        weight = base * idf * (1.8 if is_char else 1.0)
        if weight >= 1.2:
            weighted_terms.append((term, weight))

    weighted_terms.sort(key=lambda item: -item[1])
    top_terms = weighted_terms[:24]

    ranked = []
    for row in candidates:
        bid = row.get("book_id", "")
        summary_low = str(row.get("summary") or "").lower()
        chap_low = str(row.get("chapter_title") or "").lower()
        content_score = 0.0
        matched = []

        for group in alias_groups:
            if any(term in summary_low or term in chap_low for term in group):
                content_score += 8.0
                matched.extend(t for t in group if t in summary_low)

        for ident in identifiers:
            if ident in summary_low or ident in chap_low:
                content_score += 6.0
                matched.append(ident)

        for term, weight in top_terms:
            in_sum = term in summary_low
            in_chap = bool(chap_low and term in chap_low)
            if not in_sum and not in_chap:
                continue
            matched.append(term)
            if in_sum:
                content_score += weight * (1.0 + 0.25 * min(summary_low.count(term) - 1, 3))
            if in_chap:
                content_score += weight * 1.4

        # 人物档案专名命中该书额外加分
        book_chars = char_hits_by_book.get(bid)
        if book_chars and any(c in summary_low or c in chap_low for c in book_chars):
            content_score += 4.5

        if content_score <= 0:
            continue

        total_score = content_score
        # 近期正在聊的书仅在有真实内容命中时加一点顺滑权重
        if recent_book_id and bid == recent_book_id and not mentioned_ids:
            total_score *= 1.35

        # 过硬门槛：提了书名/人物名门槛较温和（2.2），纯盲聊需高置信（4.2）
        threshold = 2.2 if (mentioned_ids or book_chars) else 4.2
        if total_score >= threshold:
            ranked.append((total_score, row, matched))

    ranked.sort(key=lambda item: -item[0])

    # ---------- 第 4 步：裁剪预算（≤2 条笔记 + ≤1 条共读批注，硬顶 max_total_chars） ----------
    selected_notes = []
    used_chars = 0
    per_note_cap = min(175, max(100, (max_total_chars - 80) // max(1, max_notes)))

    for score, row, matched in ranked[:max_notes]:
        remain = max_total_chars - used_chars
        if remain < 50:
            break
        snippet = _crop_snippet(row.get("summary", ""), matched, max_len=min(per_note_cap, remain))
        if not snippet:
            continue
        item = dict(row)
        item["summary_snippet"] = snippet
        item["score"] = round(score, 2)
        selected_notes.append(item)
        used_chars += len(snippet)

    # 决定本轮活跃书籍（供会话续聊与匹配共读批注）
    active_book_id = ""
    if mentioned_ids:
        active_book_id = mentioned_ids[0]
    elif selected_notes:
        active_book_id = selected_notes[0].get("book_id", "")
    elif char_hits_by_book:
        active_book_id = next(iter(char_hits_by_book.keys()))

    selected_shared = []
    if max_shared > 0 and shared_notes and active_book_id and (max_total_chars - used_chars) >= 40:
        book_shared = [n for n in shared_notes if n.get("book_id") == active_book_id]
        scored_shared = []
        for note in book_shared:
            low = str(note.get("content") or "").lower()
            sc = sum(w for term, w in top_terms if term in low)
            if mentioned_ids or sc > 0:
                scored_shared.append((sc + (0.5 if note.get("chunk_idx", -1) < 0 else 0.0), note))
        scored_shared.sort(key=lambda item: -item[0])
        for _sc, note in scored_shared[:max_shared]:
            remain = max_total_chars - used_chars
            if remain < 40:
                break
            text = _crop_snippet(note.get("content", ""), [t for t, _ in top_terms], max_len=min(120, remain))
            if text:
                item = dict(note)
                item["content_snippet"] = text
                selected_shared.append(item)
                used_chars += len(text)

    return {
        "notes": selected_notes,
        "shared_notes": selected_shared,
        "mentioned_books": mentioned_books,
        "active_book_id": active_book_id,
    }


def rank_notes(message, rows):
    """兼容旧调用：直接返回精简后的命中笔记列表。"""
    return rank_notes_detailed(message, rows).get("notes", [])
