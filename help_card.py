# -*- coding: utf-8 -*-
"""图文读书伴 实时可视化帮助卡片（Pure-Pillow，零浏览器依赖）。

设计原则：
1. 单一数据源（Single Source of Truth）：
   - 同一份指令注册表与实时书架快照，同时驱动 PNG 可视化帮助卡片与 `/图文帮助 文字` 纯文本版。
2. 主题自动跟随网页书架 `ui_theme`：
   - `"modern"`（现代书店）：云白底 + 松石墨绿 + 清爽现代无衬线标题
   - `"xuanzhi"`（新中式纸墨）：宣纸暖米 + 黛墨 + 朱砂印泥红 + 「书伴」印章 + 衬线标题
3. 双版式支持：
   - `"wide"`（默认，1040px 瑞士双栏控制面板）
   - `"portrait"`（760px 手机一屏竖版圆角卡，发送 `/图文帮助 竖版` 临时切换）
4. 跨平台字体自动探测（Windows / macOS / Linux），遇到缺失字体安全逐级回退，绝不崩溃。
"""

from __future__ import annotations

import datetime
import io
import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

# ============================================================
# 单一数据源：聊天指令注册表 & 自然聊天自动能力
# ============================================================

COMMAND_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "tag": "书架",
        "title": "查看书架与进度",
        "desc": "列出全部书籍、阅读进度与共读状态",
        "cmd": "/图文书架",
        "highlight": True,
    },
    {
        "tag": "管理",
        "title": "开始或继续阅读",
        "desc": "不填书名则续读第一本未读完的书（管理员）",
        "cmd": "/图文读书 [书名]",
        "highlight": False,
    },
    {
        "tag": "管理",
        "title": "暂停后台阅读",
        "desc": "安全暂停当前正在进行的阅读任务（管理员）",
        "cmd": "/暂停图文读书",
        "highlight": False,
    },
    {
        "tag": "共读",
        "title": "防剧透共读开关",
        "desc": "屏蔽超前章节；不带参数查看当前共读状态",
        "cmd": "/共读 [书名] [章号|关]",
        "highlight": True,
    },
    {
        "tag": "慢读",
        "title": "查看慢读计划",
        "desc": "查看已开启的伴读节奏、定时与今日进度",
        "cmd": "/慢读计划",
        "highlight": False,
    },
    {
        "tag": "帮助",
        "title": "指令与书架帮助卡",
        "desc": "实时卡片；可加「竖版 / 纸墨 / 书店 / 文字」",
        "cmd": "/图文帮助 [选项]",
        "highlight": True,
    },
)

AI_CAPABILITIES: tuple[tuple[str, str, str], ...] = (
    ("自动回忆", "提到书名、作者或人物情节时自动浮现笔记", "auto_recall"),
    ("原文深查", "追问台词、细节、概念或公式时自动查原书", "bookshelf_search"),
    ("笔记总评", "聊全书观后感、某章笔记或目录时自动翻阅", "bookshelf_summary"),
    ("共读批注", "聊到精彩想法说一声「记下来」即存入书下", "bookshelf_note"),
    ("PDF 看图", "问 PDF 原页插图、图表或版面细节自动翻页", "bookshelf_page_view"),
)

# ============================================================
# 配色主题（与网页「图文书架」双主题一一对应）
# ============================================================

SWISS_THEMES: dict[str, dict[str, Any]] = {
    "modern": {
        "bg": (244, 246, 249),          # #F4F6F9 现代书店云白底
        "canvas": (244, 246, 249),
        "card": (255, 255, 255),        # #FFFFFF 纯白
        "primary": (30, 36, 44),        # #1E242C 墨炭主字
        "accent": (47, 93, 98),         # #2F5D62 松石墨绿
        "on_accent": (255, 255, 255),
        "beam": (47, 93, 98),
        "frame_line": (47, 93, 98),
        "kpi_bar": (47, 93, 98),
        "num_bg": (47, 93, 98),
        "on_num": (255, 255, 255),
        "tag_soft": (231, 241, 242),    # #E7F1F2 浅松石底
        "body": (48, 58, 70),
        "muted": (118, 128, 144),       # #7A8494
        "grid_light": (214, 222, 232),
        "row_sep": (234, 239, 245),
        "bar_track": (228, 235, 240),
        "ok": (45, 122, 86),            # #2D7A56 清翠绿
        "ok_bg": (234, 246, 240),
        "ok_line": (45, 122, 86),
        "warn": (179, 116, 38),         # #B37426 暖琥珀
        "warn_bg": (252, 243, 230),
        "eyebrow_badge": "HELP",
        "eyebrow_sub": "BOOK COMPANION // MODERN BOOKSTORE",
        "title": "图文读书伴 控制与指令面板",
        "title_font": "bold",
        "sec_font": "bold",
        "footer_l": "ASTRBOT BOOK COMPANION // MODERN BOOKSTORE · LIVE AUTO-RENDER",
        "paper_dots": None,
        "seal": None,
        "double_rule": False,
    },
    "xuanzhi": {
        "bg": (246, 241, 231),          # #F6F1E7 宣纸暖米
        "canvas": (246, 241, 231),
        "card": (252, 250, 245),        # #FCFAF5 宣纸白
        "primary": (43, 38, 34),        # #2B2622 黛墨
        "accent": (158, 62, 47),        # #9E3E2F 朱砂印泥红
        "on_accent": (255, 250, 245),
        "beam": (158, 62, 47),
        "frame_line": (68, 58, 50),
        "kpi_bar": (68, 58, 50),
        "num_bg": (158, 62, 47),
        "on_num": (255, 250, 245),
        "tag_soft": (242, 233, 220),
        "body": (54, 47, 41),
        "muted": (128, 116, 103),
        "grid_light": (222, 211, 194),
        "row_sep": (236, 228, 215),
        "bar_track": (234, 225, 212),
        "ok": (61, 107, 82),            # #3D6B52 雅竹青
        "ok_bg": (234, 242, 237),
        "ok_line": (61, 107, 82),
        "warn": (166, 106, 36),
        "warn_bg": (250, 240, 224),
        "eyebrow_badge": "书房指引",
        "eyebrow_sub": "BOOK COMPANION // XUANZHI EDITION",
        "title": "图文读书伴 · 指令与书架录",
        "title_font": "serif",
        "sec_font": "serif",
        "footer_l": "ASTRBOT BOOK COMPANION // XUANZHI INK · LIVE AUTO-RENDER",
        "paper_dots": (228, 218, 202),
        "seal": "书伴",
        "double_rule": True,
    },
}

PORTRAIT_THEMES: dict[str, dict[str, Any]] = {
    "modern": {
        "bg": (244, 246, 249),
        "card": (255, 255, 255),
        "card_soft": (247, 249, 252),
        "primary": (30, 36, 44),
        "accent": (47, 93, 98),
        "accent_soft": (231, 241, 242),
        "accent_fg": (36, 74, 78),
        "body": (54, 64, 76),
        "muted": (118, 128, 144),
        "border": (222, 228, 238),
        "ok": (45, 122, 86),
        "ok_bg": (234, 246, 240),
        "warn": (179, 116, 38),
        "warn_bg": (252, 243, 230),
        "code_bg": (235, 243, 244),
        "bar_track": (228, 234, 240),
        "white": (255, 255, 255),
        "eyebrow": "图文读书伴 · HELP",
        "title": "读书伴指令与书架速查",
        "title_font": "bold",
        "footer_l": "BOOK COMPANION // MODERN BOOKSTORE",
        "paper_dots": None,
        "seal": None,
    },
    "xuanzhi": {
        "bg": (246, 241, 231),
        "card": (252, 250, 245),
        "card_soft": (246, 240, 230),
        "primary": (43, 38, 34),
        "accent": (158, 62, 47),
        "accent_soft": (246, 231, 227),
        "accent_fg": (132, 49, 36),
        "body": (58, 50, 44),
        "muted": (128, 116, 103),
        "border": (224, 213, 196),
        "ok": (61, 107, 82),
        "ok_bg": (234, 242, 237),
        "warn": (166, 106, 36),
        "warn_bg": (250, 240, 224),
        "code_bg": (244, 234, 226),
        "bar_track": (234, 225, 212),
        "white": (255, 250, 245),
        "eyebrow": "图文读书伴 · 书房指引",
        "title": "读书伴指令与书架录",
        "title_font": "serif",
        "footer_l": "BOOK COMPANION // XUANZHI INK",
        "paper_dots": (228, 218, 202),
        "seal": "书伴",
    },
}


def normalize_theme(raw: Any) -> str:
    """将配置值或用户输入归一化为 'modern' 或 'xuanzhi'。"""
    s = str(raw or "").strip().lower()
    if any(k in s for k in ("纸墨", "宣纸", "xuanzhi", "paper", "ink", "中式")):
        return "xuanzhi"
    return "modern"


def normalize_layout(raw: Any) -> str:
    """将用户输入归一化为 'wide' 或 'portrait'。"""
    s = str(raw or "").strip().lower()
    if any(k in s for k in ("竖", "手机", "移动", "portrait", "mobile", "vertical")):
        return "portrait"
    return "wide"


def parse_help_args(raw_args: str, *, default_theme: str = "modern") -> tuple[bool, str, str]:
    """解析 `/图文帮助` 后的可选参数，返回 (text_only, theme, layout)。"""
    text = str(raw_args or "").strip().lower()
    tokens = [t for t in text.replace("，", " ").replace(",", " ").split() if t]

    text_only = False
    theme = normalize_theme(default_theme)
    layout = "wide"

    for tok in tokens:
        if tok in ("文字", "文本", "纯文本", "text", "txt", "plain"):
            text_only = True
        elif any(k in tok for k in ("竖", "手机", "移动", "portrait", "mobile")):
            layout = "portrait"
        elif any(k in tok for k in ("宽", "横", "电脑", "桌面", "wide", "desktop")):
            layout = "wide"
        elif any(k in tok for k in ("纸墨", "宣纸", "xuanzhi", "paper", "中式")):
            theme = "xuanzhi"
        elif any(k in tok for k in ("书店", "现代", "modern", "清爽")):
            theme = "modern"

    return text_only, theme, layout


# ============================================================
# 字体解析（跨 Windows / macOS / Linux）
# ============================================================

def _has_cjk(text: str) -> bool:
    return any(
        "\u2e80" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff" or "\uff00" <= ch <= "\uffef"
        for ch in text
    )


@lru_cache(maxsize=1)
def _resolve_font_paths() -> dict[str, str]:
    candidates: dict[str, list[Path]] = {"reg": [], "bold": [], "serif": [], "mono": [], "monob": []}

    if sys.platform == "win32":
        wf = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates["reg"] = [wf / "msyh.ttc", wf / "Deng.ttf", wf / "simhei.ttf", wf / "simsun.ttc"]
        candidates["bold"] = [wf / "msyhbd.ttc", wf / "Dengb.ttf", wf / "simhei.ttf", wf / "msyh.ttc"]
        candidates["serif"] = [wf / "STZHONGS.TTF", wf / "simsun.ttc", wf / "msyhbd.ttc", wf / "msyh.ttc"]
        candidates["mono"] = [wf / "consola.ttf", wf / "CascadiaMono.ttf", wf / "msyh.ttc"]
        candidates["monob"] = [wf / "consolab.ttf", wf / "CascadiaMono.ttf", wf / "msyhbd.ttc"]
    elif sys.platform == "darwin":
        candidates["reg"] = [
            Path("/System/Library/Fonts/PingFang.ttc"),
            Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
            Path("/System/Library/Fonts/STHeiti Medium.ttc"),
        ]
        candidates["bold"] = [
            Path("/System/Library/Fonts/PingFang.ttc"),
            Path("/System/Library/Fonts/STHeiti Medium.ttc"),
        ]
        candidates["serif"] = [
            Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
            Path("/System/Library/Fonts/PingFang.ttc"),
        ]
        candidates["mono"] = [Path("/System/Library/Fonts/Menlo.ttc")]
        candidates["monob"] = [Path("/System/Library/Fonts/Menlo.ttc")]
    else:
        candidates["reg"] = [
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
            Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
        candidates["bold"] = [
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ]
        candidates["serif"] = [
            Path("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc"),
            Path("/usr/share/fonts/noto-cjk/NotoSerifCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        ]
        candidates["mono"] = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        ]
        candidates["monob"] = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        ]

    found: dict[str, str] = {}
    for kind, paths in candidates.items():
        for p in paths:
            try:
                if p.is_file():
                    found[kind] = str(p)
                    break
            except OSError:
                continue

    reg = found.get("reg") or found.get("bold") or ""
    bold = found.get("bold") or reg
    serif = found.get("serif") or bold
    mono = found.get("mono") or reg
    monob = found.get("monob") or mono or bold
    return {"reg": reg, "bold": bold, "serif": serif, "mono": mono, "monob": monob}


@lru_cache(maxsize=96)
def _load_font(kind: str, size: int):
    from PIL import ImageFont

    paths = _resolve_font_paths()
    path = paths.get(kind) or paths.get("reg") or ""
    if path:
        try:
            return ImageFont.truetype(path, int(size))
        except Exception:  # noqa: BLE001
            pass
    return ImageFont.load_default()


def _pick_font(text: str, kind: str, size: int):
    if kind in ("mono", "monob") and _has_cjk(text):
        kind = "bold" if kind == "monob" else "reg"
    return _load_font(kind, size)


def _tw(text: str, kind: str, size: int) -> int:
    f = _pick_font(text, kind, size)
    try:
        return int(round(f.getlength(text)))
    except Exception:  # noqa: BLE001
        try:
            box = f.getbbox(text)
            return max(0, int(box[2] - box[0]))
        except Exception:  # noqa: BLE001
            return int(len(text) * size * 0.6)


def _fit(text: str, kind: str, size: int, max_w: int) -> str:
    s = str(text or "")
    if max_w <= 12:
        return ""
    if _tw(s, kind, size) <= max_w:
        return s
    ell = "…"
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _tw(s[:mid] + ell, kind, size) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (s[:lo] + ell) if lo > 0 else ell


def _draw_t(draw, x: float, y: float, text: str, kind: str, size: int, fill, anchor: str = "lt") -> None:
    s = str(text or "")
    draw.text((x, y), s, font=_pick_font(s, kind, size), fill=fill, anchor=anchor)


# ============================================================
# 示例书名与快捷示范构建
# ============================================================

def _build_examples(snapshot: dict[str, Any]) -> list[tuple[str, str, str]]:
    books = snapshot.get("books") or []
    sample_a = "百年孤独"
    sample_b = "三体"
    if books:
        t0 = str(books[0].get("raw_title") or books[0].get("title") or "").strip("《》 ")
        if t0:
            sample_a = t0[:8]
            sample_b = t0[:8]
        if len(books) >= 2:
            t1 = str(books[1].get("raw_title") or books[1].get("title") or "").strip("《》 ")
            if t1:
                sample_b = t1[:8]
    return [
        ("防剧透", f"/共读 {sample_a} 8", "只聊前 8 章，后续情节物理屏蔽"),
        ("解除锁定", f"/共读 {sample_a} 关", "关闭防剧透，恢复全书自由畅聊"),
        ("续读指定书", f"/图文读书 {sample_b}", "立刻从上次停下的章节继续阅读"),
    ]


# ============================================================
# 纯文本帮助（与 PNG 卡片同源）
# ============================================================

def format_text_help(snapshot: dict[str, Any]) -> str:
    """基于实时书架快照生成纯文本速查版（`/图文帮助 文字` 或渲染异常降级）。"""
    version = str(snapshot.get("version") or "v0.3.1")
    counts = snapshot.get("counts") or {}
    total = int(counts.get("total") or 0)
    done = int(counts.get("done") or 0)
    reading = int(counts.get("reading") or 0)
    pending = int(counts.get("pending") or 0)

    auto_recall = bool(snapshot.get("auto_recall", True))
    model_label = str(snapshot.get("model_label") or "跟随默认模型")
    co_summary = str(snapshot.get("co_read_summary") or "未开启")
    co_detail = str(snapshot.get("co_read_detail") or "")
    slow_summary = str(snapshot.get("slow_summary") or "未开启")

    lines = [
        f"📚 图文读书伴 指令与书架速查（{version}）",
        f"当前状态：藏书 {total} 本（已读 {done} · 在读 {reading} · 待读 {pending}）｜自动回忆：{'开' if auto_recall else '关'}",
        f"读书模型：{model_label}｜共读防剧透：{co_summary}" + (f"（{co_detail}）" if co_detail and co_summary != "未开启" else "") + f"｜慢读计划：{slow_summary}",
        "",
        "【聊天常用指令】",
    ]
    for item in COMMAND_REGISTRY:
        lines.append(f"· {item['cmd']} — {item['title']}：{item['desc']}")

    books = snapshot.get("books") or []
    if books:
        lines.append("")
        lines.append(f"【书架活跃快照（展示 {len(books)}/{total} 本）】")
        for b in books:
            pct = int(round(float(b.get("pct") or 0.0) * 100))
            lines.append(f"· [{b.get('badge', '书')}] {b.get('title', '')}（{pct}% · {b.get('progress_text', '')}）")

    lines.append("")
    lines.append("【直接聊天自动触发的 AI 能力】")
    for name, desc, _tag in AI_CAPABILITIES:
        lines.append(f"· {name}：{desc}")

    lines.append("")
    lines.append("提示：发送 /图文帮助 可生成可视化卡片（可附加「竖版 / 纸墨 / 书店」临时切换）；传书与详细设置请打开 AstrBot 面板 →「图文书架」。")
    return "\n".join(lines)


# ============================================================
# 宽版双栏瑞士网格渲染（1040px）
# ============================================================

def _render_wide(snapshot: dict[str, Any], theme_code: str) -> bytes:
    from PIL import Image, ImageDraw

    T = SWISS_THEMES.get(theme_code, SWISS_THEMES["modern"])
    W = 1040
    M = 32
    PAD = 28
    IX = M + PAD
    IW = W - 2 * (M + PAD)

    counts = snapshot.get("counts") or {}
    total_books = int(counts.get("total") or 0)
    done_books = int(counts.get("done") or 0)
    reading_books = int(counts.get("reading") or 0)
    pending_books = int(counts.get("pending") or 0)

    books = list(snapshot.get("books") or [])[:4]
    examples = _build_examples(snapshot)
    auto_recall = bool(snapshot.get("auto_recall", True))
    compact_inject = bool(snapshot.get("compact_inject", True))
    active_reading = int(snapshot.get("active_reading_count") or 0)
    version = str(snapshot.get("version") or "v0.3.1")
    today_str = str(snapshot.get("date") or datetime.date.today().strftime("%Y.%m.%d"))

    y_top = M + 8 + 26
    h_header = 82
    h_kpi = 92
    h_strip = 42

    col_gap = 24
    left_w = 514
    right_w = IW - left_w - col_gap

    cmd_row_h = 60
    left_01_h = 34 + len(COMMAND_REGISTRY) * cmd_row_h + 12
    ex_row_h = 52
    left_02_h = 34 + len(examples) * ex_row_h + 12
    left_total = left_01_h + 22 + left_02_h

    book_row_h = 66
    book_rows_for_h = max(3, len(books)) if books else 3
    right_03_h = 34 + book_rows_for_h * book_row_h + 36
    tool_row_h = 54
    right_04_h = 34 + len(AI_CAPABILITIES) * tool_row_h + 12
    right_total = right_03_h + 22 + right_04_h

    body_h = max(left_total, right_total)
    h_footer = 46
    H = y_top + h_header + 16 + h_kpi + 14 + h_strip + 24 + body_h + 24 + h_footer + M

    img = Image.new("RGB", (W, H), T["bg"])
    draw = ImageDraw.Draw(img)

    if T.get("paper_dots"):
        dot_c = T["paper_dots"]
        for py in range(10, H - 10, 18):
            for px in range(10, W - 10, 18):
                draw.point((px, py), fill=dot_c)

    draw.rectangle([M, M, W - M, H - M], fill=T["canvas"], outline=T["frame_line"], width=2)
    draw.rectangle([M, M, W - M, M + 8], fill=T["beam"])
    if T.get("double_rule"):
        draw.line([(M + 10, M + 13), (W - M - 10, M + 13)], fill=T["frame_line"], width=1)

    y = y_top

    # ---------------- HEADER ----------------
    badge_txt = T["eyebrow_badge"]
    bw = _tw(badge_txt, "bold", 13) + 22
    draw.rectangle([IX, y, IX + bw, y + 24], fill=T["accent"])
    _draw_t(draw, IX + bw // 2, y + 12, badge_txt, "bold", 13, T["on_accent"], anchor="mm")

    _draw_t(draw, IX + bw + 12, y + 12, T["eyebrow_sub"], "monob", 13, T["muted"], anchor="lm")
    _draw_t(draw, IX + IW, y + 12, f"SYS // {today_str} · {version}", "monob", 13, T["primary"], anchor="rm")

    title_y = y + 54
    title_x = IX
    if T.get("seal"):
        sz = 34
        sy0 = title_y - sz // 2
        draw.rounded_rectangle([IX, sy0, IX + sz, sy0 + sz], radius=4, fill=T["accent"])
        draw.rounded_rectangle([IX + 2, sy0 + 2, IX + sz - 2, sy0 + sz - 2], radius=3, outline=T["on_accent"], width=1)
        _draw_t(draw, IX + sz // 2, title_y, T["seal"], "serif", 14, T["on_accent"], anchor="mm")
        title_x = IX + sz + 12

    _draw_t(draw, title_x, title_y, T["title"], T["title_font"], 31, T["primary"], anchor="lm")

    if active_reading > 0:
        st_txt = f"后台阅读中 ({active_reading} 本) · 自动回忆{'开' if auto_recall else '关'}"
        st_bg, st_fg, st_line = T["warn_bg"], T["warn"], T["warn"]
    elif auto_recall:
        st_txt = "自动回忆: 开启 · 书架就绪"
        st_bg, st_fg, st_line = T["ok_bg"], T["ok"], T["ok_line"]
    else:
        st_txt = "自动回忆: 关闭 · 书架就绪"
        st_bg, st_fg, st_line = T["tag_soft"], T["muted"], T["grid_light"]

    stw = _tw(st_txt, "bold", 14) + 28
    st_x0 = IX + IW - stw
    draw.rectangle([st_x0, title_y - 16, IX + IW, title_y + 16], fill=st_bg, outline=st_line, width=1)
    _draw_t(draw, st_x0 + stw // 2, title_y, st_txt, "bold", 14, st_fg, anchor="mm")

    div_y = y + h_header
    draw.line([(IX, div_y), (IX + IW, div_y)], fill=T["frame_line"], width=1)

    # ---------------- 4 KPI CARDS ----------------
    y = div_y + 16
    kpi_gap = 12
    kpi_w = (IW - kpi_gap * 3) // 4
    kpis = [
        ("书架藏书", f"{total_books} 本", f"已读 {done_books} · 在读 {reading_books} · 待读 {pending_books}"),
        ("读书专用模型", str(snapshot.get("model_label") or "跟随默认模型"), str(snapshot.get("model_sub") or "可在网页书架随时切换")),
        ("共读防剧透", str(snapshot.get("co_read_summary") or "未开启"), str(snapshot.get("co_read_detail") or "发 /共读 书名 章号 可开启")),
        ("自动慢读计划", str(snapshot.get("slow_summary") or "未开启"), str(snapshot.get("slow_detail") or "网页书架中按书开启")),
    ]
    for i, (label, val, sub) in enumerate(kpis):
        kx0 = IX + i * (kpi_w + kpi_gap)
        kx1 = kx0 + kpi_w if i < 3 else IX + IW
        draw.rectangle([kx0, y, kx1, y + h_kpi], fill=T["card"], outline=T["grid_light"], width=1)
        bar_c = T["accent"] if i == 2 else T["kpi_bar"]
        draw.rectangle([kx0, y, kx0 + 4, y + h_kpi], fill=bar_c)
        _draw_t(draw, kx0 + 16, y + 20, label, "reg", 12, T["muted"], anchor="lm")
        _draw_t(draw, kx0 + 16, y + 48, _fit(val, "bold", 20, kpi_w - 26), "bold", 20, T["primary"], anchor="lm")
        _draw_t(draw, kx0 + 16, y + 74, _fit(sub, "reg", 12, kpi_w - 24), "reg", 12, T["muted"], anchor="lm")

    # ---------------- RUNTIME STRIP ----------------
    y += h_kpi + 14
    draw.rectangle([IX, y, IX + IW, y + h_strip], fill=T["card"], outline=T["grid_light"], width=1)
    strip_l = (
        f"自动回忆: {'开' if auto_recall else '关'}   |   "
        f"紧凑书架注入: {'开' if compact_inject else '关'}   |   "
        "支持格式: EPUB / AZW3 / MOBI / PDF / MD / TXT"
    )
    strip_r = "网页端管理: 面板 → 图文书架"
    _draw_t(draw, IX + 16, y + h_strip // 2, strip_l, "reg", 13, T["body"], anchor="lm")
    _draw_t(draw, IX + IW - 16, y + h_strip // 2, strip_r, "bold", 13, T["accent"], anchor="rm")

    # ---------------- TWO COLUMNS ----------------
    body_y = y + h_strip + 24
    lx = IX
    rx = IX + left_w + col_gap

    def draw_section_head(x0: int, sy: int, w: int, num: str, title: str, eng: str) -> int:
        nw = 30
        draw.rectangle([x0, sy, x0 + nw, sy + 24], fill=T["num_bg"])
        _draw_t(draw, x0 + nw // 2, sy + 12, num, "monob", 13, T["on_num"], anchor="mm")
        _draw_t(draw, x0 + nw + 10, sy + 12, title, T["sec_font"], 17, T["primary"], anchor="lm")
        _draw_t(draw, x0 + w, sy + 12, eng, "monob", 11, T["muted"], anchor="rm")
        draw.line([(x0, sy + 30), (x0 + w, sy + 30)], fill=T["frame_line"], width=2)
        return sy + 34

    # --- LEFT 01: CHAT COMMANDS ---
    cy = draw_section_head(lx, body_y, left_w, "01", "聊天常用指令", "CHAT COMMANDS")
    box_01_h = len(COMMAND_REGISTRY) * cmd_row_h + 12
    draw.rectangle([lx, cy, lx + left_w, cy + box_01_h], fill=T["card"], outline=T["grid_light"], width=1)

    for idx, item in enumerate(COMMAND_REGISTRY):
        ry = cy + 6 + idx * cmd_row_h
        if idx > 0:
            draw.line([(lx + 14, ry), (lx + left_w - 14, ry)], fill=T["row_sep"], width=1)
        tbw = 48
        if item["highlight"]:
            tbg, tfg = T["accent"], T["on_accent"]
        else:
            tbg, tfg = T["tag_soft"], T["primary"]
        draw.rectangle([lx + 14, ry + 16, lx + 14 + tbw, ry + 42], fill=tbg)
        _draw_t(draw, lx + 14 + tbw // 2, ry + 29, item["tag"], "bold", 12, tfg, anchor="mm")

        cmd_str = item["cmd"]
        cmd_w = _tw(cmd_str, "bold", 14)
        cmd_x = lx + left_w - 14
        _draw_t(draw, cmd_x, ry + 29, cmd_str, "bold", 14, T["accent"], anchor="rm")

        mid_x = lx + 14 + tbw + 12
        mid_max = max(80, (cmd_x - cmd_w - 12) - mid_x)
        _draw_t(draw, mid_x, ry + 20, _fit(item["title"], "bold", 15, mid_max), "bold", 15, T["body"], anchor="lm")
        _draw_t(draw, mid_x, ry + 42, _fit(item["desc"], "reg", 12, left_w - (mid_x - lx) - 16), "reg", 12, T["muted"], anchor="lm")

    # --- LEFT 02: QUICK EXAMPLES ---
    ex_head_y = cy + box_01_h + 22
    ey = draw_section_head(lx, ex_head_y, left_w, "02", "快捷用法示例", "QUICK EXAMPLES")
    box_02_h = (body_y + body_h) - ey
    draw.rectangle([lx, ey, lx + left_w, ey + box_02_h], fill=T["card"], outline=T["grid_light"], width=1)

    avail_ex_h = box_02_h - 12
    step_ex = avail_ex_h // len(examples)
    for idx, (lbl, sample_cmd, note) in enumerate(examples):
        ry = ey + 6 + idx * step_ex
        if idx > 0:
            draw.line([(lx + 14, ry), (lx + left_w - 14, ry)], fill=T["row_sep"], width=1)
        mid_y = ry + step_ex // 2
        lw = 74
        draw.rectangle([lx + 14, mid_y - 13, lx + 14 + lw, mid_y + 13], fill=T["tag_soft"])
        _draw_t(draw, lx + 14 + lw // 2, mid_y, lbl, "bold", 12, T["primary"], anchor="mm")
        _draw_t(draw, lx + 14 + lw + 12, mid_y - 9, _fit(sample_cmd, "bold", 14, left_w - lw - 44), "bold", 14, T["accent"], anchor="lm")
        _draw_t(draw, lx + 14 + lw + 12, mid_y + 11, _fit(note, "reg", 12, left_w - lw - 44), "reg", 12, T["muted"], anchor="lm")

    # --- RIGHT 03: LIVE BOOKSHELF ---
    by = draw_section_head(rx, body_y, right_w, "03", "当前书架快照", "LIVE BOOKSHELF")
    box_03_h = book_rows_for_h * book_row_h + 36
    draw.rectangle([rx, by, rx + right_w, by + box_03_h], fill=T["card"], outline=T["grid_light"], width=1)

    if books:
        for idx, b in enumerate(books):
            ry = by + 6 + idx * book_row_h
            if idx > 0:
                draw.line([(rx + 14, ry), (rx + right_w - 14, ry)], fill=T["row_sep"], width=1)

            bt = str(b.get("badge_type") or "muted")
            if bt == "accent":
                bbg, bfg = T["accent"], T["on_accent"]
            elif bt == "ok":
                bbg, bfg = T["ok_bg"], T["ok"]
            elif bt == "warn":
                bbg, bfg = T["warn_bg"], T["warn"]
            else:
                bbg, bfg = T["tag_soft"], T["muted"]

            tbw = 44
            draw.rectangle([rx + 14, ry + 13, rx + 14 + tbw, ry + 35], fill=bbg)
            _draw_t(draw, rx + 14 + tbw // 2, ry + 24, str(b.get("badge") or "书"), "bold", 11, bfg, anchor="mm")

            pct_val = max(0.0, min(1.0, float(b.get("pct") or 0.0)))
            pct_txt = f"{int(round(pct_val * 100))}%"
            _draw_t(draw, rx + right_w - 14, ry + 24, pct_txt, "monob", 13, T["primary"], anchor="rm")
            _draw_t(draw, rx + 14 + tbw + 10, ry + 24, _fit(str(b.get("title") or ""), "bold", 15, right_w - tbw - 86), "bold", 15, T["body"], anchor="lm")

            meta_y = ry + 48
            bar_w = 80
            bar_x0 = rx + right_w - 14 - bar_w
            bar_y0 = meta_y - 3
            draw.rectangle([bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + 6], fill=T["bar_track"])
            fill_w = max(4, int(round(bar_w * pct_val))) if pct_val > 0 else 0
            if fill_w > 0:
                bar_col = T["ok"] if pct_val >= 0.99 else T["accent"]
                draw.rectangle([bar_x0, bar_y0, bar_x0 + fill_w, bar_y0 + 6], fill=bar_col)

            meta_part = str(b.get("meta") or "").strip()
            prog_part = str(b.get("progress_text") or "").strip()
            info_txt = f"{meta_part} · {prog_part}" if meta_part and prog_part else (meta_part or prog_part)
            _draw_t(draw, rx + 14, meta_y, _fit(info_txt, "reg", 11, bar_x0 - (rx + 24)), "reg", 11, T["muted"], anchor="lm")
    else:
        mid_bx = rx + right_w // 2
        mid_by = by + (box_03_h - 32) // 2
        _draw_t(draw, mid_bx, mid_by - 14, "书架目前还是空的", "bold", 16, T["primary"], anchor="mm")
        _draw_t(draw, mid_bx, mid_by + 12, "打开 AstrBot 面板 → 左侧「图文书架」即可上传书籍", "reg", 12, T["muted"], anchor="mm")
        _draw_t(draw, mid_bx, mid_by + 34, "支持 EPUB / AZW3 / MOBI / PDF / MD / TXT", "reg", 12, T["accent"], anchor="mm")

    tip_y = by + box_03_h - 17
    draw.line([(rx + 14, tip_y - 14), (rx + right_w - 14, tip_y - 14)], fill=T["row_sep"], width=1)
    if total_books > len(books) and books:
        tip_text = f"展示最活跃的 {len(books)}/{total_books} 本 · 查看全部清单请发 /图文书架"
    elif books:
        tip_text = "实时同步你的真实书架 · 传书/看总评请前往「图文书架」面板"
    else:
        tip_text = "传完书后即可自动伴读，聊天时会自动浮现相关读书笔记"
    _draw_t(draw, rx + 14, tip_y, _fit(tip_text, "reg", 11, right_w - 28), "reg", 11, T["muted"], anchor="lm")

    # --- RIGHT 04: AI AUTO TOOLS ---
    t_head_y = by + box_03_h + 22
    ty = draw_section_head(rx, t_head_y, right_w, "04", "直接聊天即可触发的能力", "AI AUTO TOOLS")
    box_04_h = (body_y + body_h) - ty
    draw.rectangle([rx, ty, rx + right_w, ty + box_04_h], fill=T["card"], outline=T["grid_light"], width=1)

    avail_t_h = box_04_h - 12
    step_t = avail_t_h // len(AI_CAPABILITIES)
    for idx, (name, desc, tag_key) in enumerate(AI_CAPABILITIES):
        ry = ty + 6 + idx * step_t
        if idx > 0:
            draw.line([(rx + 14, ry), (rx + right_w - 14, ry)], fill=T["row_sep"], width=1)
        mid_y = ry + step_t // 2
        draw.rectangle([rx + 14, mid_y - 11, rx + 18, mid_y + 11], fill=T["accent"] if idx == 0 else T["kpi_bar"])
        _draw_t(draw, rx + 28, mid_y - 8, name, "bold", 14, T["body"], anchor="lm")

        if tag_key == "auto_recall":
            tag_label = "已开启" if auto_recall else "已关闭"
            rbg = T["ok_bg"] if auto_recall else T["tag_soft"]
            rfg = T["ok"] if auto_recall else T["muted"]
            tkind = "bold"
        else:
            tag_label = tag_key
            rbg, rfg = T["tag_soft"], T["muted"]
            tkind = "mono"
        rw = _tw(tag_label, tkind, 11) + 14
        r_x0 = rx + right_w - 14 - rw
        draw.rectangle([r_x0, mid_y - 18, rx + right_w - 14, mid_y - 1], fill=rbg)
        _draw_t(draw, r_x0 + rw // 2, mid_y - 9, tag_label, tkind, 11, rfg, anchor="mm")

        _draw_t(draw, rx + 28, mid_y + 11, _fit(desc, "reg", 12, right_w - 42), "reg", 12, T["muted"], anchor="lm")

    # ---------------- FOOTER ----------------
    fy = body_y + body_h + 24
    draw.line([(IX, fy), (IX + IW, fy)], fill=T["frame_line"], width=1)
    _draw_t(draw, IX, fy + 24, T["footer_l"], "monob", 12, T["muted"], anchor="lm")
    _draw_t(draw, IX + IW, fy + 24, "可附参数：/图文帮助 竖版 | 纸墨 | 书店 | 文字", "bold", 12, T["muted"], anchor="rm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ============================================================
# 手机一屏竖版圆角卡渲染（760px）
# ============================================================

def _render_portrait(snapshot: dict[str, Any], theme_code: str) -> bytes:
    from PIL import Image, ImageDraw

    T = PORTRAIT_THEMES.get(theme_code, PORTRAIT_THEMES["modern"])
    W = 760
    M = 20
    P = 22
    CW = W - 2 * M
    CX = M + P
    IW = CW - 2 * P

    counts = snapshot.get("counts") or {}
    total_books = int(counts.get("total") or 0)
    done_books = int(counts.get("done") or 0)
    reading_books = int(counts.get("reading") or 0)
    pending_books = int(counts.get("pending") or 0)

    books_show = list(snapshot.get("books") or [])[:3]
    auto_recall = bool(snapshot.get("auto_recall", True))
    active_reading = int(snapshot.get("active_reading_count") or 0)
    version = str(snapshot.get("version") or "v0.3.1")
    today_str = str(snapshot.get("date") or datetime.date.today().strftime("%Y.%m.%d"))

    header_h = 84
    kpi_h = 62
    kpi_gap = 10
    kpi_block_h = kpi_h * 2 + kpi_gap
    strip_h = 38

    cmd_card_h = 74
    cmd_gap = 10
    sec1_h = 30 + 3 * cmd_card_h + 2 * cmd_gap

    book_h = 56
    book_box_h = (len(books_show) * book_h + 12) if books_show else 94
    sec2_h = 30 + book_box_h

    tool_h = 58
    sec3_h = 30 + 3 * tool_h + 2 * 8
    footer_h = 46

    H = (
        M + 6 + P
        + header_h + 14
        + kpi_block_h + 12
        + strip_h + 20
        + sec1_h + 20
        + sec2_h + 20
        + sec3_h + 18
        + footer_h + M
    )

    img = Image.new("RGB", (W, H), T["bg"])
    draw = ImageDraw.Draw(img)

    if T.get("paper_dots"):
        dot_c = T["paper_dots"]
        for py in range(10, H - 10, 18):
            for px in range(10, W - 10, 18):
                draw.point((px, py), fill=dot_c)

    draw.rounded_rectangle([M, M, W - M, H - M], radius=16, fill=T["card"], outline=T["border"], width=1)
    draw.rounded_rectangle([M, M, W - M, M + 16], radius=16, fill=T["accent"])
    draw.rectangle([M, M + 6, W - M, M + 18], fill=T["card"])

    y = M + 6 + P

    # ---------------- HEADER ----------------
    eyebrow = T["eyebrow"]
    bw = _tw(eyebrow, "bold", 12) + 20
    draw.rounded_rectangle([CX, y, CX + bw, y + 24], radius=6, fill=T["accent_soft"])
    _draw_t(draw, CX + bw // 2, y + 12, eyebrow, "bold", 12, T["accent"], anchor="mm")
    _draw_t(draw, CX + IW, y + 12, f"{version}  ·  {today_str}", "monob", 12, T["muted"], anchor="rm")

    tx = CX
    if T.get("seal"):
        sz = 30
        sy0 = y + 54 - sz // 2
        draw.rounded_rectangle([CX, sy0, CX + sz, sy0 + sz], radius=4, fill=T["accent"])
        _draw_t(draw, CX + sz // 2, y + 54, T["seal"], "serif", 13, T["white"], anchor="mm")
        tx = CX + sz + 10
    _draw_t(draw, tx, y + 54, T["title"], T["title_font"], 26, T["primary"], anchor="lm")

    if active_reading > 0:
        st_txt = f"● 后台阅读中 ({active_reading} 本)"
        sbg, sfg = T["warn_bg"], T["warn"]
    elif auto_recall:
        st_txt = "● 自动回忆已开启"
        sbg, sfg = T["ok_bg"], T["ok"]
    else:
        st_txt = "○ 自动回忆已关闭"
        sbg, sfg = T["card_soft"], T["muted"]
    sw = _tw(st_txt, "bold", 12) + 22
    draw.rounded_rectangle([CX + IW - sw, y + 40, CX + IW, y + 68], radius=14, fill=sbg)
    _draw_t(draw, CX + IW - sw // 2, y + 54, st_txt, "bold", 12, sfg, anchor="mm")

    draw.line([(CX, y + header_h - 4), (CX + IW, y + header_h - 4)], fill=T["border"], width=1)

    # ---------------- 2x2 KPI ----------------
    y += header_h + 14
    kw = (IW - kpi_gap) // 2
    kpis = [
        ("书架藏书", f"{total_books} 本", f"已读 {done_books} · 在读 {reading_books} · 待读 {pending_books}", T["accent"]),
        ("读书模型", str(snapshot.get("model_label") or "跟随默认模型"), str(snapshot.get("model_sub") or "网页书架下拉随时切换"), T["ok"]),
        ("共读防剧透", str(snapshot.get("co_read_summary") or "未开启"), str(snapshot.get("co_read_detail") or "发 /共读 书名 章号 可开启"), T["warn"]),
        ("自动慢读计划", str(snapshot.get("slow_summary") or "未开启"), str(snapshot.get("slow_detail") or "网页书架按书开启"), T["accent"]),
    ]
    for i, (lbl, val, sub, bar_c) in enumerate(kpis):
        r, c = divmod(i, 2)
        kx0 = CX + c * (kw + kpi_gap)
        ky0 = y + r * (kpi_h + kpi_gap)
        draw.rounded_rectangle([kx0, ky0, kx0 + kw, ky0 + kpi_h], radius=10, fill=T["card_soft"], outline=T["border"], width=1)
        draw.rounded_rectangle([kx0 + 1, ky0 + 11, kx0 + 5, ky0 + kpi_h - 11], radius=2, fill=bar_c)
        _draw_t(draw, kx0 + 16, ky0 + 21, lbl, "bold", 13, T["muted"], anchor="lm")
        _draw_t(draw, kx0 + kw - 14, ky0 + 21, _fit(val, "bold", 16, kw - 110), "bold", 16, T["primary"], anchor="rm")
        _draw_t(draw, kx0 + 16, ky0 + 45, _fit(sub, "reg", 12, kw - 28), "reg", 12, T["muted"], anchor="lm")

    # ---------------- STATUS STRIP ----------------
    y += kpi_block_h + 12
    draw.rounded_rectangle([CX, y, CX + IW, y + strip_h], radius=8, fill=T["accent_soft"])
    _draw_t(draw, CX + 14, y + strip_h // 2, "支持传书：EPUB / AZW3 / MOBI / PDF / MD / TXT", "bold", 12, T["accent_fg"], anchor="lm")
    _draw_t(draw, CX + IW - 14, y + strip_h // 2, "网页面板 → 图文书架", "bold", 12, T["accent"], anchor="rm")

    def draw_p_head(sy: int, num: str, title: str, right_note: str = "") -> int:
        draw.rounded_rectangle([CX, sy, CX + 28, sy + 22], radius=6, fill=T["accent"])
        _draw_t(draw, CX + 14, sy + 11, num, "monob", 12, T["white"], anchor="mm")
        _draw_t(draw, CX + 36, sy + 11, title, "bold", 16, T["primary"], anchor="lm")
        if right_note:
            _draw_t(draw, CX + IW, sy + 11, right_note, "reg", 12, T["muted"], anchor="rm")
        return sy + 30

    # ---------------- 01 COMMANDS ----------------
    y += strip_h + 20
    cy = draw_p_head(y, "01", "聊天指令速查", f"共 {len(COMMAND_REGISTRY)} 条 · 随时可用")
    cw = (IW - cmd_gap) // 2
    for idx, item in enumerate(COMMAND_REGISTRY):
        r, c = divmod(idx, 2)
        x0 = CX + c * (cw + cmd_gap)
        y0 = cy + r * (cmd_card_h + cmd_gap)
        draw.rounded_rectangle([x0, y0, x0 + cw, y0 + cmd_card_h], radius=10, fill=T["card"], outline=T["border"], width=1)

        cmd_s = item["cmd"]
        cpw = min(cw - 76, _tw(cmd_s, "bold", 14) + 18)
        draw.rounded_rectangle([x0 + 12, y0 + 11, x0 + 12 + cpw, y0 + 37], radius=6, fill=T["code_bg"])
        _draw_t(draw, x0 + 12 + cpw // 2, y0 + 24, _fit(cmd_s, "bold", 14, cpw - 10), "bold", 14, T["accent_fg"], anchor="mm")

        tag = item["tag"]
        tw_b = _tw(tag, "bold", 11) + 14
        tbg = T["ok_bg"] if item["highlight"] else T["card_soft"]
        tfg = T["ok"] if item["highlight"] else T["muted"]
        draw.rounded_rectangle([x0 + cw - 12 - tw_b, y0 + 14, x0 + cw - 12, y0 + 34], radius=5, fill=tbg)
        _draw_t(draw, x0 + cw - 12 - tw_b // 2, y0 + 24, tag, "bold", 11, tfg, anchor="mm")

        _draw_t(draw, x0 + 12, y0 + 55, _fit(item["desc"], "reg", 12, cw - 24), "reg", 12, T["body"], anchor="lm")

    # ---------------- 02 LIVE BOOKSHELF ----------------
    y = cy + 3 * cmd_card_h + 2 * cmd_gap + 20
    right_b_note = f"展示最活跃 {len(books_show)}/{total_books} 本" if total_books > len(books_show) and books_show else "实时同步阅读与共读进度"
    by = draw_p_head(y, "02", "当前书架快照", right_b_note)
    draw.rounded_rectangle([CX, by, CX + IW, by + book_box_h], radius=10, fill=T["card_soft"], outline=T["border"], width=1)

    if books_show:
        for idx, b in enumerate(books_show):
            ry = by + 6 + idx * book_h
            if idx > 0:
                draw.line([(CX + 14, ry), (CX + IW - 14, ry)], fill=T["border"], width=1)
            bt = str(b.get("badge_type") or "muted")
            if bt == "accent":
                bbg, bfg = T["accent"], T["white"]
            elif bt == "ok":
                bbg, bfg = T["ok_bg"], T["ok"]
            elif bt == "warn":
                bbg, bfg = T["warn_bg"], T["warn"]
            else:
                bbg, bfg = T["card"], T["muted"]

            draw.rounded_rectangle([CX + 14, ry + 16, CX + 58, ry + 40], radius=6, fill=bbg)
            _draw_t(draw, CX + 36, ry + 28, str(b.get("badge") or "书"), "bold", 12, bfg, anchor="mm")

            bar_w = 104
            bx0 = CX + IW - 14 - bar_w
            pct_val = max(0.0, min(1.0, float(b.get("pct") or 0.0)))
            _draw_t(draw, CX + 68, ry + 19, _fit(str(b.get("title") or ""), "bold", 15, bx0 - (CX + 82)), "bold", 15, T["primary"], anchor="lm")

            meta_part = str(b.get("meta") or "").strip()
            prog_part = str(b.get("progress_text") or "").strip()
            info_txt = f"{meta_part} · {prog_part}" if meta_part and prog_part else (meta_part or prog_part)
            _draw_t(draw, CX + 68, ry + 40, _fit(info_txt, "reg", 12, bx0 - (CX + 82)), "reg", 12, T["muted"], anchor="lm")

            _draw_t(draw, CX + IW - 14, ry + 19, f"{int(round(pct_val * 100))}%", "monob", 13, T["accent"], anchor="rm")
            draw.rounded_rectangle([bx0, ry + 36, bx0 + bar_w, ry + 43], radius=3, fill=T["bar_track"])
            fw = max(6, int(round(bar_w * pct_val))) if pct_val > 0 else 0
            if fw > 0:
                draw.rounded_rectangle([bx0, ry + 36, bx0 + fw, ry + 43], radius=3, fill=T["ok"] if pct_val >= 0.99 else T["accent"])
    else:
        _draw_t(draw, CX + IW // 2, by + 34, "书架目前还是空的", "bold", 15, T["primary"], anchor="mm")
        _draw_t(draw, CX + IW // 2, by + 62, "打开 AstrBot 面板 →「图文书架」即可上传书籍开始伴读", "reg", 12, T["muted"], anchor="mm")

    # ---------------- 03 AI AUTO TOOLS ----------------
    y = by + book_box_h + 20
    ty = draw_p_head(y, "03", "自然聊天自动触发的能力", "无需敲指令 · 直接聊书就行")
    ex = _build_examples(snapshot)
    cards_03 = [
        (AI_CAPABILITIES[0][0], AI_CAPABILITIES[0][1]),
        (AI_CAPABILITIES[1][0], AI_CAPABILITIES[1][1]),
        (AI_CAPABILITIES[2][0], AI_CAPABILITIES[2][1]),
        (AI_CAPABILITIES[3][0], AI_CAPABILITIES[3][1]),
        (AI_CAPABILITIES[4][0], AI_CAPABILITIES[4][1]),
        ("防剧透示例", f"{ex[0][1]} 锁进度 · 改「关」即恢复"),
    ]
    for idx, (title, desc) in enumerate(cards_03):
        r, c = divmod(idx, 2)
        x0 = CX + c * (cw + cmd_gap)
        y0 = ty + r * (tool_h + 8)
        is_tip = idx == 5
        fill_c = T["accent_soft"] if is_tip else T["card"]
        draw.rounded_rectangle([x0, y0, x0 + cw, y0 + tool_h], radius=9, fill=fill_c, outline=T["border"], width=1)
        _draw_t(draw, x0 + 14, y0 + 20, title, "bold", 14, T["accent"] if is_tip else T["primary"], anchor="lm")
        _draw_t(draw, x0 + 14, y0 + 42, _fit(desc, "reg", 12, cw - 26), "reg", 12, T["accent_fg"] if is_tip else T["muted"], anchor="lm")

    # ---------------- FOOTER ----------------
    fy = ty + 3 * tool_h + 2 * 8 + 18
    draw.line([(CX, fy), (CX + IW, fy)], fill=T["border"], width=1)
    _draw_t(draw, CX, fy + 24, T["footer_l"], "monob", 11, T["muted"], anchor="lm")
    _draw_t(draw, CX + IW, fy + 24, "支持：/图文帮助 宽版 | 纸墨 | 书店 | 文字", "bold", 12, T["accent"], anchor="rm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_help_card(
    snapshot: dict[str, Any],
    *,
    theme: str = "modern",
    layout: str = "wide",
) -> bytes:
    """渲染 `/图文帮助` 实时 PNG 帮助卡片并返回字节流。"""
    t = normalize_theme(theme)
    l = normalize_layout(layout)
    if l == "portrait":
        return _render_portrait(snapshot, t)
    return _render_wide(snapshot, t)
