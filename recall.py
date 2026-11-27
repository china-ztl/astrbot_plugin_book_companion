# -*- coding: utf-8 -*-
"""第 2 层轻量自动回忆引擎（纯本地零 API 费用，毫秒级四步漏斗）。

四步漏斗：
1. 书名/简称 + 作者名识别 + 人物档案专名识别 + 近期会话轻续航（锁定书范围）
2. 剥离已命中书名与作者名，提取 2-4 字中文词 + 英文词 + 人物专名，过滤口语停用词
3. 分模式（锁书 / 盲召回）IDF（稀有度）打分，压制通用 2 字泛词防误触发与凑数
4. 同书聚类防串书（单书主导截断）+ 硬门槛 + 最多 2 条笔记 + 1 条共读批注，严控总字数
"""

import math
import re

from .store import extract_author_aliases, keyword_terms, normalize_title, series_key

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

# 口语高频停用词与提问套话：避免日常闲聊和元讨论词误触发自动回忆
STOPWORDS = frozenset({
    "我们", "你们", "他们", "她们", "它们", "自己", "大家", "别人", "人家",
    "觉得", "感觉", "认为", "以为", "知道", "明白", "理解", "发现", "希望",
    "什么", "怎么", "怎样", "如何", "为什么", "为何", "哪里", "哪个", "哪些",
    "可以", "能够", "应该", "必须", "需要", "想要", "愿意", "可能", "大概",
    "真的", "确实", "其实", "反正", "不过", "但是", "可是", "然而", "虽然",
    "因为", "所以", "如果", "要是", "只要", "只有", "即使", "然后", "接着",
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
    "评价", "评级", "点评", "分析", "总结", "概括", "介绍", "印象", "看法",
    "观点", "角色", "配角", "反派", "桥段", "片段", "原话", "台词", "描写",
    "细节", "个人", "这个人", "那个人", "问一下", "请问", "帮我", "给我",
    "我的", "你的", "他的", "她的", "它的", "咱们", "这样", "那样", "这里", "那里",
    "what", "the", "how", "why", "who", "when", "where", "which", "that", "this",
    "with", "from", "have", "about", "book", "read", "chapter", "hello", "thanks",
})

# 高频结构助词与代词：用于识别被「的/我/和/里」包壳的伪 3 字词（如「的母亲」「和老师」）
EDGE_PARTICLES = frozenset("的了着吗呢吧啊呀哇哦嗯嘛把被在这那我你他她它很太")
WRAP_PARTICLES = EDGE_PARTICLES | frozenset("里和与跟给对有是不没又也还就")
WRAP_PARTICLES_STR = "".join(WRAP_PARTICLES)


def _build_char_masks(text):
    """标记原句中属于停用词/助词与通用 2 字泛词的字符区间，识别跨词拼接的伪专词（如「母亲的性格」）。"""
    n = len(text)
    stop_mask = [(ch in WRAP_PARTICLES or ch.isspace()) for ch in text]
    generic_mask = [False] * n
    low = text.lower()
    for word in STOPWORDS:
        if len(word) < 2:
            continue
        start = 0
        while True:
            pos = low.find(word, start)
            if pos < 0:
                break
            for i in range(pos, pos + len(word)):
                stop_mask[i] = True
            start = pos + 1
    for word in GENERIC_2CHAR_WORDS:
        start = 0
        while True:
            pos = low.find(word, start)
            if pos < 0:
                break
            for i in range(pos, pos + len(word)):
                generic_mask[i] = True
            start = pos + 1
    return stop_mask, generic_mask


def _span_flags(term, text_low, stop_mask, generic_mask):
    """判断词项在原句中的所有出现是否完全落入停用词/助词或通用泛词区间。"""
    tlen = len(term)
    spans = []
    start = 0
    while True:
        pos = text_low.find(term, start)
        if pos < 0:
            break
        spans.append((pos, pos + tlen))
        start = pos + 1
    if not spans:
        return False, False
    all_stop = all(all(stop_mask[i] for i in range(a, b)) for a, b in spans)
    all_generic = all(all(stop_mask[i] or generic_mask[i] for i in range(a, b)) for a, b in spans)
    return all_stop, all_generic

# 通用 2 字高频泛词（亲属称谓、泛指人物、宽泛文学主题）：
# - 已通过书名/作者锁定书籍时，允许正常参与书内章节排序（如「李娟的母亲」）；
# - 未锁书的跨书盲召回时严格压制权重，绝不允许单靠此类泛词误触发闲聊或跨书凑数。
GENERIC_2CHAR_WORDS = frozenset({
    # 亲属与家庭称谓
    "母亲", "父亲", "妈妈", "爸爸", "父母", "外婆", "外公", "奶奶", "爷爷",
    "儿子", "女儿", "孩子", "妻子", "丈夫", "夫妻", "家人", "亲戚", "家庭",
    "哥哥", "弟弟", "姐姐", "妹妹", "兄弟", "姐妹", "叔叔", "阿姨", "舅舅",
    "姑姑", "大爷", "大妈", "婆婆", "公公", "老婆", "老公", "闺女", "媳妇",
    # 泛指社会身份与人群
    "老师", "学生", "同学", "朋友", "同事", "老板", "领导", "邻居", "医生",
    "警察", "记者", "作家", "画家", "商人", "农民", "工人", "士兵", "将军",
    "皇帝", "皇后", "太子", "王爷", "大臣", "官员", "县令", "知府", "书生",
    "和尚", "道士", "百姓", "平民", "女人", "男人", "女孩", "男孩", "少女",
    "少年", "青年", "老人", "老头", "老太", "小孩", "姑娘", "小伙", "孩子",
    # 宽泛主题与抽象高频词
    "性格", "形象", "命运", "结局", "下场", "经历", "身世", "关系", "感情",
    "爱情", "婚姻", "生活", "人生", "成长", "选择", "心理", "想法", "做法",
    "态度", "表现", "变化", "矛盾", "冲突", "社会", "时代", "历史", "世界",
    "国家", "城市", "乡村", "故乡", "村庄", "战争", "死亡", "自由", "孤独",
    "幸福", "痛苦", "苦难", "梦想", "秘密", "回忆", "金钱", "权力", "理想",
    "现实", "人性", "善恶", "尊严", "信念", "信仰", "勇气", "悲剧", "喜剧",
    "冬天", "夏天", "春天", "秋天", "夜晚", "白天", "雨水", "阳光", "风景",
})

ALIAS_SUFFIX_RE = re.compile(r"(?:那些事儿|那些事|演义|全传|传记|讲义|全集|选集|文集)$")


def _is_ascii_alias(alias):
    return bool(alias) and all(ord(ch) < 128 for ch in alias)


def _alias_in_query(alias, query_low, query_norm, raw_msg="", require_brackets_for_generic=False):
    """判断书名或作者别名是否命中聊天内容（英文按词边界，避免短词子串误命中）。"""
    if not alias:
        return False
    if require_brackets_for_generic and alias in GENERIC_2CHAR_WORDS:
        # 书名恰好叫《母亲》《朋友》等通用 2 字词时，必须带书名号才当书名锁定，防止日常聊天误触发
        return f"《{alias}》" in raw_msg or f"〈{alias}〉" in raw_msg or f"「{alias}」" in raw_msg
    if _is_ascii_alias(alias):
        if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", query_low):
            return True
        compact = re.sub(r"[^a-z0-9]+", "", alias)
        if len(compact) >= 5 and compact != alias:
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(compact)}(?![a-z0-9])", query_low))
        return False
    return alias in query_norm or alias in query_low


def _strip_matched_aliases(raw_msg, matched_aliases):
    """从原始问句中剥离已命中的书名/作者名，避免书名与跨界碎片稀释真正的内容词。"""
    text = str(raw_msg or "")
    if not text or not matched_aliases:
        return text
    for alias in sorted(matched_aliases, key=len, reverse=True):
        if not alias:
            continue
        if _is_ascii_alias(alias):
            text = re.sub(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", " ", text, flags=re.IGNORECASE)
        else:
            # 允许原句字符间夹杂间隔号/空格（如「我的·阿勒泰」）
            flex = r"[\s·・•\-—_]*".join(re.escape(ch) for ch in alias)
            text = re.sub(flex, " ", text, flags=re.IGNORECASE)
    return text


def _book_aliases(title):
    """为书名生成用于聊天识别的简称集合（保留长度 >= 2 且非停用词）。"""
    raw = str(title or "").strip()
    if not raw:
        return []
    candidates = set()
    # 去掉括号/冒号/破折号副标题（如「我的阿勒泰 - 李娟」「围城（典藏版）」）
    head = re.split(r"[:：(\[（【]|\s+[-—–]\s+", raw, maxsplit=1)[0].strip()
    for base in (raw, head):
        if not base:
            continue
        if all(ord(ch) < 128 for ch in base):
            clean_en = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9.\-'\s]+", " ", base)).strip().lower()
            if len(clean_en) >= 2:
                candidates.add(clean_en)
        norm = normalize_title(base)
        if len(norm) >= 2:
            candidates.add(norm)
        sk = series_key(base)
        if len(sk) >= 2:
            candidates.add(sk)
        trimmed = ALIAS_SUFFIX_RE.sub("", norm)
        if len(trimmed) >= 2 and trimmed != norm and trimmed not in GENERIC_2CHAR_WORDS:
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

    # ---------- 第 1 步：识别明确提到的书名 + 作者名 + 人物档案专名 ----------
    title_mentioned_ids = []
    mentioned_aliases = set()
    for book in books:
        bid = book.get("book_id")
        if not bid:
            continue
        for alias in _book_aliases(book.get("title", "")):
            if _alias_in_query(alias, query_low, query_norm, raw_msg=raw_msg, require_brackets_for_generic=True):
                if bid not in title_mentioned_ids:
                    title_mentioned_ids.append(bid)
                mentioned_aliases.add(alias)
                break

    title_mentioned_set = set(title_mentioned_ids)

    # 作者名识别：把命中作者的书归组；若同作者下已有明确书名命中，则尊重更精确的书名，不扩到同作者其他书
    author_hits_by_alias = {}
    author_stop = STOPWORDS | GENERIC_2CHAR_WORDS
    for book in books:
        bid = book.get("book_id")
        if not bid:
            continue
        for alias in extract_author_aliases(book.get("author", ""), extra_stopwords=author_stop):
            if _alias_in_query(alias, query_low, query_norm, raw_msg=raw_msg):
                author_hits_by_alias.setdefault(alias, []).append(bid)
                mentioned_aliases.add(alias)
                break

    mentioned_ids = list(title_mentioned_ids)
    extra_author_only_ids = []
    matched_author_groups = []
    for _alias, bids in author_hits_by_alias.items():
        if any(bid in title_mentioned_set for bid in bids):
            continue
        matched_author_groups.append(bids)
        for bid in bids:
            if bid not in mentioned_ids:
                mentioned_ids.append(bid)
            if bid not in extra_author_only_ids:
                extra_author_only_ids.append(bid)

    is_locked = bool(mentioned_ids)
    mentioned_id_set = set(mentioned_ids)

    # 人物档案专名识别：
    # - 盲召回模式排除通用 2 字词（防止角色表里写着「母亲」「外婆」导致日常聊天误触发）
    # - 锁书模式允许该书内的角色名参与加权，但不再把已剥离的作者/书名重新塞回内容词
    char_hits_by_book = {}
    for book in books:
        bid = book.get("book_id")
        if not bid:
            continue
        if is_locked and bid not in mentioned_id_set:
            continue
        for ch in (book.get("characters") or []):
            cname = str((ch.get("name") if isinstance(ch, dict) else ch) or "").strip()
            clow = cname.lower()
            if len(cname) < 2 or clow in STOPWORDS:
                continue
            if clow in mentioned_aliases or normalize_title(cname) in mentioned_aliases:
                continue
            if (not is_locked) and clow in GENERIC_2CHAR_WORDS:
                continue
            if _alias_in_query(clow, query_low, query_norm, raw_msg=raw_msg):
                char_hits_by_book.setdefault(bid, set()).add(clow)

    mentioned_books = [book_by_id[bid] for bid in mentioned_ids if bid in book_by_id]

    # ---------- 第 2 步：剥离书名与作者名，提取真正的内容关键词 ----------
    alias_groups = [group for group in ALIASES if any(term in query_low for term in group)]
    identifiers = re.findall(r"(?<![a-z0-9])s[1-9][1-9](?![a-z0-9])", query_low)

    content_msg = _strip_matched_aliases(raw_msg, mentioned_aliases)
    content_low = content_msg.lower()
    stop_mask, generic_mask = _build_char_masks(content_msg)
    raw_terms = keyword_terms(content_msg, limit=80)
    all_char_terms = {name for names in char_hits_by_book.values() for name in names}
    # 元组：(term, base, is_generic_span)
    query_terms = []
    for term, base in raw_terms:
        if term in STOPWORDS:
            continue
        if mentioned_aliases and any(term in alias for alias in mentioned_aliases):
            continue
        is_generic_span = False
        if term not in all_char_terms:
            if len(term) == 2 and (term[0] in EDGE_PARTICLES or term[-1] in EDGE_PARTICLES):
                continue
            core = term.strip(WRAP_PARTICLES_STR)
            if len(core) < 2 or core in STOPWORDS:
                continue
            all_stop, all_generic = _span_flags(term, content_low, stop_mask, generic_mask)
            if all_stop:
                continue
            is_generic_span = all_generic or (term in GENERIC_2CHAR_WORDS) or (core in GENERIC_2CHAR_WORDS)
        query_terms.append((term, base, is_generic_span))

    existing_t = {t for t, _, _ in query_terms}
    for cname in all_char_terms:
        if cname not in existing_t:
            query_terms.insert(0, (cname, 3.0, False))

    # 锁定候选池：明确提了书名或作者就只看对应书籍；否则全书库参与 IDF 竞争
    all_rows = list(rows or [])
    candidates = [r for r in all_rows if r.get("book_id") in mentioned_id_set] if is_locked else list(all_rows)

    # ---------- 第 3 步：分模式 IDF（稀有度）打分 ----------
    ref_rows = candidates if is_locked else all_rows
    corpus_size = len(ref_rows)
    corpus_texts = [
        (str(r.get("chapter_title") or "") + "\n" + str(r.get("summary") or "")).lower()
        for r in ref_rows
    ]
    corpus_bids = [r.get("book_id", "") for r in ref_rows]

    # 元组结构：(term, weight, is_specific, is_high_spec)
    weighted_terms = []
    for term, base, is_generic_span in query_terms:
        if corpus_size == 0:
            break
        hit_books = set()
        df = 0
        for txt, rbid in zip(corpus_texts, corpus_bids):
            if term in txt:
                df += 1
                hit_books.add(rbid)
        if df == 0:
            continue
        ratio = df / max(1, corpus_size)
        book_df = len(hit_books)
        is_char = term in all_char_terms
        is_generic = is_generic_span and (not is_char)

        if is_locked:
            # 锁书模式：用户已明确指向书/作者，通用 2 字词（如「母亲」）保留正常区分度用于书内挑章
            idf = math.log((corpus_size + 2.0) / (df + 0.5)) + 1.1
            weight = base * idf * (1.5 if is_char else 1.0)
            is_specific = is_char or (not is_generic)
            is_high_spec = is_char or (not is_generic and (len(term) >= 3 or ratio <= 0.25))
            if weight >= 0.6:
                weighted_terms.append((term, weight, is_specific, is_high_spec))
        else:
            # 跨书盲召回模式：严防高频泛词误触发与跨书凑数
            if len(term) == 2 and not is_char and corpus_size >= 5 and ratio > 0.22:
                continue
            idf = math.log((corpus_size + 1.5) / (df + 0.5)) + 0.5
            if not is_char and corpus_size >= 4 and ratio >= 0.35:
                idf *= 0.1
            weight = base * idf * (1.8 if is_char else 1.0)
            if is_generic and not is_char:
                # 通用 2 字泛词在盲召回下严格封顶，只能做同书辅助排序，不能独自过门槛
                capped = min(weight * 0.30, 0.85)
                if capped >= 0.30:
                    weighted_terms.append((term, capped, False, False))
                continue
            if weight >= 1.2:
                is_high_spec = bool(
                    is_char
                    or (len(term) >= 3 and (book_df <= 2 or ratio <= 0.15))
                    or (len(term) == 2 and book_df <= 2 and (ratio <= 0.12 or df <= 2))
                )
                weighted_terms.append((term, weight, True, is_high_spec))

    weighted_terms.sort(key=lambda item: -item[1])
    top_terms = weighted_terms[:24]

    ranked = []
    for row in candidates:
        bid = row.get("book_id", "")
        summary_low = str(row.get("summary") or "").lower()
        chap_low = str(row.get("chapter_title") or "").lower()
        content_score = 0.0
        matched = []
        spec_matched = set()
        high_spec_matched = set()

        for group in alias_groups:
            if any(term in summary_low or term in chap_low for term in group):
                content_score += 8.0
                hits_g = [t for t in group if t in summary_low or t in chap_low]
                matched.extend(hits_g)
                spec_matched.update(hits_g)
                high_spec_matched.update(hits_g)

        for ident in identifiers:
            if ident in summary_low or ident in chap_low:
                content_score += 6.0
                matched.append(ident)
                spec_matched.add(ident)
                high_spec_matched.add(ident)

        for term, weight, is_specific, is_high_spec in top_terms:
            in_sum = term in summary_low
            in_chap = bool(chap_low and term in chap_low)
            if not in_sum and not in_chap:
                continue
            matched.append(term)
            if is_specific:
                spec_matched.add(term)
            if is_high_spec:
                high_spec_matched.add(term)
            contrib = 0.0
            if in_sum:
                contrib += weight * (1.0 + 0.25 * min(summary_low.count(term) - 1, 3))
            if in_chap:
                contrib += weight * 1.4
            if (not is_locked) and (not is_specific):
                contrib = min(contrib, 1.3)
            content_score += contrib

        book_chars = char_hits_by_book.get(bid)
        if book_chars:
            hit_chars = [c for c in book_chars if c in summary_low or c in chap_low]
            if hit_chars:
                content_score += 4.5
                spec_matched.update(hit_chars)
                high_spec_matched.update(hit_chars)

        if content_score <= 0:
            continue

        # 盲召回硬纪律：至少命中 1 个高区分度/非泛指词，绝不靠纯通用 2 字泛词（母亲/老师/朋友等）强行注入
        if (not is_locked) and (not spec_matched):
            continue

        total_score = content_score
        if recent_book_id and bid == recent_book_id and not is_locked:
            total_score *= 1.35

        # 过硬门槛：锁书后门槛温和（1.6），命中人物专名（2.2），纯盲聊需高置信（4.2）
        threshold = 1.6 if is_locked else (2.2 if book_chars else 4.2)
        if total_score >= threshold:
            ranked.append((total_score, row, matched, spec_matched, high_spec_matched))

    ranked.sort(key=lambda item: -item[0])

    # ---------- 第 4 步：同书聚类防串书（单书主导截断）+ 预算裁剪 ----------
    explicit_multi_book = (
        len(title_mentioned_ids) >= 2
        or len(matched_author_groups) >= 2
        or (bool(title_mentioned_ids) and bool(extra_author_only_ids))
    )

    chosen = []
    if ranked:
        if explicit_multi_book:
            # 用户明确点名了多本书/多组作者：先尽量各取 1 条最相关笔记，剩余名额按分补齐
            seen_books = set()
            used_keys = set()
            for entry in ranked:
                if len(chosen) >= max_notes:
                    break
                rbid = entry[1].get("book_id", "")
                if rbid in seen_books:
                    continue
                seen_books.add(rbid)
                used_keys.add((rbid, entry[1].get("idx")))
                chosen.append(entry)
            for entry in ranked:
                if len(chosen) >= max_notes:
                    break
                key = (entry[1].get("book_id", ""), entry[1].get("idx"))
                if key in used_keys:
                    continue
                used_keys.add(key)
                chosen.append(entry)
        else:
            top = ranked[0]
            primary_bid = top[1].get("book_id", "")
            top_score = top[0]
            top_matched = set(top[2])
            same_book_others = [e for e in ranked[1:] if e[1].get("book_id", "") == primary_bid]
            chosen.append(top)

            for cand in ranked[1:]:
                if len(chosen) >= max_notes:
                    break
                cbid = cand[1].get("book_id", "")
                if cbid == primary_bid:
                    chosen.append(cand)
                    continue
                # 跨书竞争者严格把关：未显式点名多本书时，宁缺毋滥，绝不让无关书靠弱词/泛词串书
                cscore = cand[0]
                cspec = cand[3]
                chigh = cand[4]
                if is_locked:
                    # 同一作者有多本书时：只有主书无第 2 条备选且他书得分极其接近，才允许跨入第 2 条
                    if (not same_book_others) and cscore >= max(3.5, top_score * 0.80) and (chigh or cscore >= top_score * 0.90):
                        chosen.append(cand)
                else:
                    if not cspec:
                        continue
                    # 独立高区分度专词（如「曹操和海瑞」分别命中两本书的独立专名）
                    indep_high = chigh - top_matched
                    allow_independent = bool(indep_high) and cscore >= max(5.5, top_score * 0.50)
                    # 两本专业/同主题书在同一强专词上势均力敌且主书无第 2 条
                    allow_tie = (not same_book_others) and bool(chigh) and cscore >= max(7.5, top_score * 0.85)
                    if allow_independent or allow_tie:
                        chosen.append(cand)

    selected_notes = []
    used_chars = 0
    per_note_cap = min(175, max(100, (max_total_chars - 80) // max(1, max_notes)))

    for score, row, matched, _spec, _high in chosen:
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

    # 决定本轮活跃书籍（优先取实际命中的主书，其次单书锁定，最后人物档案命中）
    active_book_id = ""
    if selected_notes:
        active_book_id = selected_notes[0].get("book_id", "")
    elif mentioned_ids:
        active_book_id = mentioned_ids[0]
    elif char_hits_by_book:
        active_book_id = next(iter(char_hits_by_book.keys()))

    selected_shared = []
    if max_shared > 0 and shared_notes and active_book_id and (max_total_chars - used_chars) >= 40:
        book_shared = [n for n in shared_notes if n.get("book_id") == active_book_id]
        scored_shared = []
        for note in book_shared:
            low = str(note.get("content") or "").lower()
            sc = sum(w for term, w, _sp, _hi in top_terms if term in low)
            if mentioned_ids or sc > 0:
                scored_shared.append((sc + (0.5 if note.get("chunk_idx", -1) < 0 else 0.0), note))
        scored_shared.sort(key=lambda item: -item[0])
        for _sc, note in scored_shared[:max_shared]:
            remain = max_total_chars - used_chars
            if remain < 40:
                break
            text = _crop_snippet(note.get("content", ""), [t for t, _, _, _ in top_terms], max_len=min(120, remain))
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
