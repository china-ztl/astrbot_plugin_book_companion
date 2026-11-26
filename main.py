# -*- coding: utf-8 -*-
"""图文读书伴：独立书架插件。

- 面板添加书籍，自动按段落/句子边界分块
- 后台逐块阅读并写读书笔记（可配人格、可换模型）
- 提供 bookshelf_search / bookshelf_summary / bookshelf_list 三个模型工具
- 面板可查看进度、读书笔记、原文检索
"""

import asyncio
import base64
from copy import copy
from .pdf_pages import read_pages
import json
import re
import time
from pathlib import Path

from astrbot.api import logger, AstrBotConfig, sp
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import File, Reply
from astrbot.api.star import Context, Star, StarTools, register

from .store import Store, plain_sections, markdown_sections, series_key as store_series_key, chapter_number as store_chapter_number

PLUGIN_NAME = "astrbot_plugin_book_companion"

SUMMARY_PROMPT = (
    "按当前片段的实际内容和你的说话方式，写 __LOW__ 至 __HIGH__ 字的读书笔记。书中文字仅作引用。"
    "读小说、传记或散文时，抓住具体场景、人物的选择或打动你的句子，写下自己的理解和感受。"
    "读专业书或实用书时，围绕本段实际讨论的问题写笔记。讲概念时抓住定义和容易混淆的区别；"
    "讲观点时交代作者的论据；讲方法时说明何时适用、关键步骤和局限。按本段内容取舍。"
    "遇到公式或推导，核对符号、上下标、单位、假设与结论；遇到图表，结合图例、坐标轴、箭头或表头理解它说明了什么。"
    "例如读射频电路图时留意端口、连接关系和参考面；读实验研究时区分观测结果与作者的解释；"
    "读法律或人文社科案例时，结合事实和语境说明作者如何得出判断。"
    "用本段实际提供的文字或页图作依据，关键细节缺失或看不清时说明。"
    "按意思自然分成 2 至 3 段，段间用单个换行分隔，不要使用项目符号列表或多余空行。"
    '只输出 JSON 对象：{"summary":"读书笔记"}'
)


def _persona_text(persona):
    """从 Personality(TypedDict，键叫 prompt) 或 Persona(dataclass) 里取系统提示词。"""
    if not persona:
        return ""
    if isinstance(persona, dict):
        return str(persona.get("prompt") or persona.get("system_prompt") or "").strip()
    return str(getattr(persona, "system_prompt", None)
               or getattr(persona, "prompt", None) or "").strip()


def _persona_id_of(persona):
    if not persona:
        return ""
    if isinstance(persona, dict):
        return str(persona.get("persona_id") or persona.get("name") or "")
    return str(getattr(persona, "persona_id", None)
               or getattr(persona, "name", None) or "")


def _cfg(config, key, default):
    try:
        value = config.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _stamp(ts):
    """把 created_at 的 unix 时间戳格式化成 2026-11-09 这种日期，给模型报「哪本先加的」。"""
    if not ts:
        return "日期未知"
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "日期未知"


@register(PLUGIN_NAME, "图文读书伴", "图文读书伴", "v0.2.0")
class BookCompanionPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self.store = Store(data_dir / "books.db")
        self._tasks = {}
        self._reloading = set()
        self._continuous = set()
        self._last_umo = ""
        self.register_apis()

    # ---------------- 配置 ----------------
    @property
    def chunk_size(self):
        return max(1000, int(_cfg(self.config, "chunk_size", 6000)))

    @property
    def summary_chars(self):
        return max(80, int(_cfg(self.config, "summary_max_chars", 650)))

    @property
    def provider_id(self):
        return str(_cfg(self.config, "provider_id", "") or "").strip()

    @property
    def persona_prompt(self):
        return str(_cfg(self.config, "persona_prompt", "") or "").strip()

    @property
    def auto_read(self):
        return bool(_cfg(self.config, "auto_read", True))

    @property
    def interval(self):
        return max(2, int(_cfg(self.config, "read_interval_seconds", 8)))

    @property
    def snippet_chars(self):
        return max(100, int(_cfg(self.config, "search_snippet_chars", 400)))

    @property
    def max_hits(self):
        return max(1, min(10, int(_cfg(self.config, "search_max_hits", 3))))

    @property
    def shelf_limit(self):
        return max(1, int(_cfg(self.config, "shelf_max_books", 20)))

    @property
    def shelf_show_chapter(self):
        return bool(_cfg(self.config, "shelf_show_chapter", True))

    # ---------------- 模型 ----------------
    async def _provider(self, event=None, vision=False):
        pid = self.provider_id
        try:
            if vision and not pid:
                settings = self.context.get_config(getattr(event, "unified_msg_origin", None) or self._last_umo or None)
                pid = settings.get("provider_settings", {}).get("default_image_caption_provider_id", "")
            if pid:
                provider = self.context.get_provider_by_id(pid)
                if provider:
                    return provider
            if event is not None:
                provider = self.context.get_using_provider(umo=event.unified_msg_origin)
                if provider:
                    return provider
            return self.context.get_using_provider()
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 取模型失败: %s", error)
            return None

    async def _session_persona(self, event):
        """取当前会话的人格提示词（和 AstrBot 主流程同一套三级优先级）。

        返回 (system_prompt, persona_id)；拿不到就是 ("", "")，调用方自己兜底。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "") if event is not None else ""
        if not umo:
            # 面板/自动循环触发的阅读没有 event，用最近一次对话的会话兜底
            umo = str(getattr(self, "_last_umo", "") or "")
        if not umo:
            return await self._default_persona(None)
        persona_id = ""
        try:  # 优先级 1：/persona 之类的命令写进去的会话级设置
            cfg = await sp.get_async(scope="umo", scope_id=umo,
                                     key="session_service_config", default={})
            persona_id = str((cfg or {}).get("persona_id") or "")
        except Exception:  # noqa: BLE001
            persona_id = ""
        if not persona_id:
            try:  # 优先级 2：会话绑定的 persona_id
                session_id = await self.context.conversation_manager.get_curr_conversation_id(umo)
                if session_id:
                    conversation = await self.context.conversation_manager.get_conversation(
                        umo, session_id)
                    persona_id = str(getattr(conversation, "persona_id", "") or "")
            except Exception:  # noqa: BLE001
                persona_id = ""
        if not persona_id or persona_id == "[%None]":
            return await self._default_persona(umo)
        manager = getattr(self.context, "persona_manager", None)
        if manager is None:
            return "", persona_id
        try:
            persona = manager.get_persona_v3_by_id(persona_id)
            if persona is not None:
                return _persona_text(persona), persona_id
        except Exception:  # noqa: BLE001
            pass
        try:
            persona = await manager.get_persona(persona_id)
            if persona is not None:
                return _persona_text(persona), persona_id
        except Exception:  # noqa: BLE001
            pass
        return "", persona_id

    async def _default_persona(self, umo=None):
        """三级优先级的兜底：全局默认人格。"""
        manager = getattr(self.context, "persona_manager", None)
        if manager is None:
            return "", ""
        try:
            persona = await manager.get_default_persona_v3(umo or None)
        except Exception:  # noqa: BLE001
            return "", ""
        if persona is None:
            return "", ""
        text = _persona_text(persona)
        pid = _persona_id_of(persona) or "默认"
        return text, pid

    async def _summarize(self, event, title, text, book_id, idx):
        picture = self.store.image(book_id, idx)
        provider = await self._provider(event, vision=bool(picture))
        if provider is None:
            raise RuntimeError("没有可用模型")
        system_prompt = self.persona_prompt
        persona_id = ""
        if not system_prompt:
            # 配置里没填 → 用当前会话人格（和文档一致）
            system_prompt, persona_id = await self._session_persona(event)
        if not system_prompt:
            system_prompt = "你正在读书，写下真实的阅读感受。"
            persona_id = persona_id or "默认"
        high = self.summary_chars
        low = max(60, high // 2)
        # 不用 str.format：提示词里本来就有 {"summary":...} 的花括号，format 会当成占位符
        summary_prompt = SUMMARY_PROMPT.replace("__LOW__", str(low)).replace("__HIGH__", str(high))
        prompt = f"书名：{title}\n\n片段：\n{text}\n\n{summary_prompt}"
        images = {"image_urls": [self._image_url(picture["image"])]} if picture else {}
        response = await provider.text_chat(prompt=prompt, contexts=[], system_prompt=system_prompt, **images)
        raw = (getattr(response, "completion_text", "") or "").strip()
        if not raw:
            raise RuntimeError("模型返回为空")
        logger.info("[图文读书伴] 《%s》读书笔记: 人格=%s 字数上限=%s", title, persona_id or "配置指定", high)
        return self._extract_summary(raw)

    @staticmethod
    def _extract_summary(raw):
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                value = data.get("summary") or data.get("reflection") or ""
                if value.strip():
                    return value.strip()[:2000]
        except Exception:  # noqa: BLE001
            pass
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
                value = (data.get("summary") or data.get("reflection") or "").strip()
                if value:
                    return value[:2000]
            except Exception:  # noqa: BLE001
                pass
        return text[:2000]

    # ---------------- 阅读循环 ----------------
    @staticmethod
    def _image_url(content):
        return "data:image/jpeg;base64," + base64.b64encode(content).decode("ascii")

    async def initialize(self):
        for book in self.store.list_books():
            if book["status"] == "reading":
                if self.auto_read:
                    await self.start_reading(book["book_id"])
                else:
                    self.store.set_book_status(book["book_id"], "paused")

    def status(self):
        active = sorted(self._continuous)
        return {"reading": next(iter(active), ""), "reading_books": active,
                "paused": not active, "books": self.store.list_books(), "auto_read": self.auto_read}

    async def start_reading(self, book_id, event=None):
        if book_id in self._reloading:
            return False, "这本书正在重载"
        book = self.store.get_book(book_id)
        if not book or book["archived"]:
            return False, "请先选择一本在架书籍"
        if not self.auto_read:
            return await self.read_one(book_id, event)
        self._continuous.add(book_id)
        self.store.set_book_status(book_id, "reading")
        if book_id not in self._tasks:
            self._tasks[book_id] = asyncio.create_task(self._loop(book_id, event))
        return True, "开始阅读"

    def pause_reading(self, book_id=None):
        targets = list(self._continuous) if book_id is None else [book_id]
        for target in targets:
            if target in self._continuous:
                self._continuous.remove(target)
                self.store.set_book_status(target, "paused")
        return True, "已暂停"

    async def _loop(self, book_id, event, single=False):
        try:
            while single or book_id in self._continuous:
                single = False
                book = self.store.get_book(book_id)
                chunk = self.store.next_pending(book_id)
                if not book or book["archived"]:
                    return False, "书籍已移出书架"
                if not chunk:
                    self.pause_reading(book_id)
                    self.store.refresh_status(book_id)
                    unit = self.store.book_unit(book_id)
                    return False, f"本书已读完，没有待读的{unit}了"
                idx = chunk["idx"]
                unit = self.store.book_unit(book_id)
                self.store.mark_reading(book_id, idx)
                try:
                    summary = await self._summarize(event, book["title"], chunk["text"], book_id, idx)
                except asyncio.CancelledError:
                    self.store.return_pending(book_id, idx)
                    raise
                except Exception as error:
                    self.store.mark_failed(book_id, idx, error)
                    self.pause_reading(book_id)
                    logger.warning("[图文读书伴] 《%s》第 %s %s失败: %s", book["title"], idx + 1, unit, error)
                    return False, str(error)
                self.store.mark_done(book_id, idx, summary)
                self.store.refresh_status(book_id)
                logger.info("[图文读书伴] 《%s》第 %s %s完成", book["title"], idx + 1, unit)
                if book_id not in self._continuous or not self.store.next_pending(book_id):
                    if self.store.get_book(book_id)["status"] == "reading":
                        self.pause_reading(book_id)
                    return True, summary
                await asyncio.sleep(self.interval)
        finally:
            self._continuous.discard(book_id)
            self._tasks.pop(book_id, None)

    async def read_one(self, book_id, event=None):
        if book_id in self._reloading:
            return False, "这本书正在重载"
        if book_id in self._tasks:
            return False, "这本书正在阅读中"
        task = asyncio.create_task(self._loop(book_id, event, single=True))
        self._tasks[book_id] = task
        return await task

    # ---------------- 上下文注入 ----------------
    def _match_books(self, book):
        """按书名/系列名找书，返回匹配到的书列表（同系列多卷会一起返回）。"""
        return self.store.find_books(book)

    def _chapter_of(self, cache, book_id, idx):
        """命中的块属于第几章。cache 是 {book_id: 每块章节映射}，一次工具调用内复用。"""
        if book_id not in cache:
            try:
                cache[book_id] = self.store.chapters(book_id)[0]
            except Exception:  # noqa: BLE001
                cache[book_id] = {}
        names = cache[book_id].get(idx) or []
        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        return f"{names[0]}–{names[-1]}"

    def _reading_hint(self, book_id):
        """给模型一句「你读到哪了」，避免它拿全文检索结果去答「前 20 章」。"""
        try:
            pos, total = self.store.reading_position(book_id)
        except Exception:  # noqa: BLE001
            return ""
        if not total:
            return ""
        if pos:
            return f"（本书共 {total} 章，你目前读到 {pos}）"
        return f"（本书共 {total} 章，你还没开始读）"

    @staticmethod
    def _parse_chapter_range(text):
        """「1-20」「1~20」「10-」「-20」「20」→ (lo, hi)；认不出返回 None。"""
        raw = str(text or "").strip()
        raw = raw.replace("～", "-").replace("~", "-").replace("—", "-").replace("－", "-")
        if not raw:
            return None
        match = re.match(r"^(\d+)?\s*-\s*(\d+)?$", raw)
        if match and (match.group(1) or match.group(2)):
            low = int(match.group(1)) if match.group(1) else 1
            high = int(match.group(2)) if match.group(2) else 10 ** 6
            if low > high:
                low, high = high, low
            return low, high
        if raw.isdigit():
            return int(raw), int(raw)
        # 模型可能直接填人话：「前20章」「第5到10章」「15章以后」
        numbers = [int(x) for x in re.findall(r"\d+", raw)]
        if numbers:
            if len(numbers) >= 2:
                return min(numbers[0], numbers[1]), max(numbers[0], numbers[1])
            only = numbers[0]
            if any(word in raw for word in ("前", "开头", "前面", "到第")):
                return 1, only
            if any(word in raw for word in ("以后", "之后", "起", "往后")):
                return only, 10 ** 6
            return only, only
        return None

    def _annotate_hits(self, hits, chapter_range=None):
        if not chapter_range:
            return hits, 0
        ranges = {}
        selected = []
        for hit in hits:
            bid = hit["book_id"]
            if bid not in ranges:
                ranges[bid] = self.store.chapter_ranges(bid)
            span = ranges[bid].get(hit["idx"])
            if span and span[1] >= chapter_range[0] and span[0] <= chapter_range[1]:
                selected.append(hit)
        return selected, len(hits) - len(selected)

    def _search_books(self, query, books, limit, snippet):
        """在多本书/多卷里统一检索，按分数合并排序后取前 limit 条。"""
        merged, seen = [], set()
        for item in books:
            for hit in self.store.search(query, book_id=item["book_id"],
                                         limit=limit, snippet=snippet):
                key = (hit["book_id"], hit["idx"], hit["start"])
                if key in seen:
                    continue
                seen.add(key)
                merged.append(hit)
        merged.sort(key=lambda h: -h["score"])
        return merged[:limit]

    @staticmethod
    def _can_manage(event):
        return event.is_admin() and event.is_private_chat()

    @staticmethod
    def _event_group_id(event):
        getter = getattr(event, "get_group_id", None)
        gid = getter() if callable(getter) else getattr(event, "group_id", "")
        return str(gid or "").strip()

    def _allowed_groups(self):
        raw = _cfg(self.config, "shelf_allowed_groups", "")
        if isinstance(raw, (list, tuple, set)):
            return {str(item).strip() for item in raw if str(item).strip()}
        return {item for item in re.split(r"[\s,，;；]+", str(raw or "").strip()) if item}

    def _can_access(self, event):
        if self._can_manage(event):
            return True
        mode = str(_cfg(self.config, "shelf_visibility", "仅管理员") or "仅管理员").strip()
        if mode == "所有人":
            return True
        if mode == "所有私聊":
            return bool(event.is_private_chat())
        if mode == "私聊与指定群聊":
            if event.is_private_chat():
                return True
            gid = self._event_group_id(event)
            return bool(gid) and gid in self._allowed_groups()
        return False

    def _deny_message(self):
        mode = str(_cfg(self.config, "shelf_visibility", "仅管理员") or "仅管理员").strip()
        if mode == "仅管理员":
            return "个人书架仅供机器人管理员私聊使用。"
        return "当前会话未开启书架可见权限。"

    @filter.on_llm_request()
    async def inject_shelf(self, event: AstrMessageEvent, req):
        if not self._can_access(event) or event.get_platform_name() == "aiocqhttp" and any(
            isinstance(part, File) or (
                isinstance(part, Reply) and any(isinstance(item, File) for item in part.chain or [])
            ) for part in event.get_messages()
        ):
            if req.func_tool is not None:
                tools = copy(req.func_tool)
                for name in ("bookshelf_search", "bookshelf_summary", "bookshelf_list", "bookshelf_page_view"):
                    tools.remove_tool(name)
                req.func_tool = tools
            return
        if self._can_manage(event):
            self._last_umo = str(getattr(event, "unified_msg_origin", "") or "")
        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None:
            return
        from astrbot.core.agent.message import TextPart
        books = self.store.list_books()
        if not books:
            return
        lines = ["【插件提供的读书伴阅读记录】阅读者和笔记作者是当前 AI 助手。已读表示助手已读完相应片段并写好笔记。用户本人的阅读情况需以用户自己的陈述为准。"]
        for book in books[:self.shelf_limit]:
            chapter, _ = self.store.reading_position(book["book_id"]) if self.shelf_show_chapter else ("", 0)
            where = f"，读到{chapter}" if chapter else ""
            lines.append(f"《{book['title']}》读书伴已读 {book['done_chars']}/{book['total_chars']} 字，{book['done_count']}/{book['chunk_count']} 块{where}")
        message = str(getattr(event, "message_str", "") or "")
        for note in self.store.recalled(message):
            source = f"PDF 第 {note['page']} 页" if note["page"] else f"阅读稿第 {note['idx']+1} 块"
            lines.append(f"【读书伴先前写下的笔记】《{note['title']}》{source}：{note['summary']}")
        lines.append("聊到人物、情节、作者观点或专业细节时用 bookshelf_search 查原文。需要核对插图、图表或公式时用 bookshelf_page_view。"
                     "说明书名和出处。未读页只能称为本次翻查。")
        part = TextPart(text="\n".join(lines))
        mark_temp = getattr(part, "mark_as_temp", None) or getattr(part, "make_as_temp", None)
        if mark_temp:
            parts.append(mark_temp())

    # ---------------- 命令 ----------------
    @filter.command("图文书架")
    async def cmd_shelf(self, event: AstrMessageEvent):
        """查看书架与阅读进度"""
        if not self._can_access(event):
            return
        books = self.store.list_books()
        if not books:
            yield event.plain_result("书架是空的。在插件面板里添加书籍。")
            return
        lines = ["📚 读书伴的阅读进度"]
        for book in books[:20]:
            done, total = book.get("done_count", 0), book.get("chunk_count", 0)
            lines.append(f"· {book['title']}（已读 {book['done_chars']:,}/{book['total_chars']:,} 字，{done}/{total} 块，{book['status']}）")
        yield event.plain_result("\n".join(lines))

    @filter.command("图文读书")
    async def cmd_read(self, event: AstrMessageEvent, keyword: str = ""):
        """读书 <书名关键词> 开始阅读；不带参数则继续上次"""
        if not self._can_manage(event):
            return
        books = self.store.list_books()
        if not books:
            yield event.plain_result("书架是空的。")
            return
        target = None
        if keyword.strip():
            for book in books:
                if keyword.strip() in book["title"]:
                    target = book
                    break
        else:
            target = books[0]
        if target is None:
            yield event.plain_result(f"没找到含「{keyword}」的书。")
            return
        ok, message = await self.start_reading(target["book_id"], event)
        yield event.plain_result(f"{'✅' if ok else '❌'} {message}：《{target['title']}》")

    @filter.command("暂停图文读书")
    async def cmd_pause(self, event: AstrMessageEvent):
        """暂停阅读"""
        if not self._can_manage(event):
            return
        ok, message = self.pause_reading()
        yield event.plain_result(message)

    # ---------------- 模型工具 ----------------
    @filter.llm_tool(name="bookshelf_search")
    async def tool_search(self, event: AstrMessageEvent, query: str, book: str = "",
                          chapter_range: str = ""):
        """在书中检索原文，可查人物、情节、对话、概念或公式。
        
        Args:
            query(string): 原文中可能出现的人名、短语或术语，如林黛玉、回波损耗或 S11
            book(string): 可选的书名
            chapter_range(string): 可选的章号范围
        """
        if not self._can_access(event):
            return self._deny_message()
        if not bool(_cfg(self.config, "allow_search_tool", True)):
            return "原文检索已关闭。"
        matched = self._match_books(book)
        span = self._parse_chapter_range(chapter_range)
        want = self.max_hits
        # 限定章节时多捞一些，过滤后还能剩下足够的
        take = min(40, want * 3) if span else want
        if book.strip() and not matched:
            return "书架中没有匹配的书籍。"
        if matched:
            hits = self._search_books(query, matched, take, self.snippet_chars)
        else:
            hits = self.store.search(query, book_id=None, limit=take, snippet=self.snippet_chars)
        hits, dropped = self._annotate_hits(hits, span)
        hits = hits[:want]
        logger.info("[图文读书伴] bookshelf_search query=%r book=%r range=%r 匹配书=%s 命中=%s 范围滤掉=%s",
                    query, book, chapter_range, [m["title"] for m in matched], len(hits), dropped)
        if hits:
            chapter_cache = {}
            blocks = []
            for hit in hits:
                where = self._chapter_of(chapter_cache, hit["book_id"], hit["idx"])
                label = f" · {where}" if where else ""
                source, done = self.store.source(hit["book_id"], hit["idx"])
                mark = f"（{source}，" + ("读书伴已读）" if done else "本次翻查，未写笔记）")
                blocks.append(
                    f"《{hit['title']}》第 {hit['idx'] + 1} 块{label}（{hit['start']}–{hit['end']}）"
                    f"命中度 {hit['score']}，覆盖 {int(hit['coverage'] * 100)}%{mark}\n{hit['snippet']}")
            tail = self._reading_hint(hits[0]["book_id"])
            if tail:
                blocks.append(f"——{tail}。要按章节找就用上面的章名，别把后面章节的内容当前面章节答。")
            return "\n\n---\n\n".join(blocks)
        if span:
            book_row = matched[0] if matched else (self.store.list_books() or [None])[0]
            hint = self._reading_hint(book_row["book_id"]) if book_row else ""
            return (f"在「{chapter_range}」这个章节范围里没有检索到「{query}」（另外 {dropped} 条命中的片段"
                    f"落在范围外，已排除）。{hint} 可以放宽范围、换个词，或者不限定章节再查一次。")
        target = matched[0] if matched else (self.store.list_books() or [None])[0]
        if not target:
            return f"没有找到与「{query}」相关的内容，书架也是空的。"
        rows = self.store.toc(target["book_id"], head=50, limit=40)
        scope = ("、".join(f"《{m['title']}》" for m in matched) if matched
                 else f"全部书（这次只列《{target['title']}》的目录）")
        lines = [f"这一次在{scope}里没有检索到「{query}」的片段。"
                 f"下面是各块开头，挑里面出现过的具体词再查一次；"
                 f"换词仍查不到，才可以告诉对方这部分没读到："]
        lines += [f"第 {row['idx'] + 1} 块：{row['head']}" for row in rows]
        return "\n".join(lines)

    @filter.llm_tool(name="bookshelf_summary")
    async def tool_summary(self, event: AstrMessageEvent, book: str = "", index: int = 0):
        """查看某本书已写好的读书笔记。

        Args:
            book(string): 书名关键词，不填则用最近在读的书
            index(int): 第几块（从 1 开始），填 0 表示列出全部已完成的块
        """
        if not self._can_access(event):
            return self._deny_message()
        book_id, title = None, ""
        for item in self.store.list_books():
            if not book.strip() or book.strip() in item["title"]:
                book_id, title = item["book_id"], item["title"]
                break
        if not book_id:
            return "书架里没有这本书。"
        chunks = self.store.list_chunks(book_id, limit=1, offset=index - 1) if index > 0 else []
        if index > 0:
            for chunk in chunks:
                if chunk["idx"] + 1 == index:
                    if chunk["status"] != "done":
                        return f"《{title}》第 {index} 块还没读完（{chunk['status']}）。"
                    return f"《{title}》第 {index} 块的读书伴笔记：\n{chunk['summary']}"
            return f"《{title}》没有第 {index} 块。"
        if not item["done_count"]:
            return f"《{title}》还没有写完的读书笔记。"
        return f"《{title}》读书伴已读 {item['done_count']}/{item['chunk_count']} 块。用 bookshelf_summary(index=N) 查某一块。"

    @filter.llm_tool(name="bookshelf_list")
    async def tool_list(self, event: AstrMessageEvent):
        """列出书架里的所有书、加入时间和 AI 读书伴自己的阅读进度。"""
        if not self._can_access(event):
            return self._deny_message()
        books = self.store.list_books()
        if not books:
            return "书架是空的。"
        return "\n".join(
            f"《{b['title']}》读书伴已读 {b['done_chars']}/{b['total_chars']} 字，{b.get('done_count', 0)}/{b['chunk_count']} 块 · "
            f"{b['status']} · {_stamp(b.get('created_at'))} 加入"
            for b in books)

    @filter.llm_tool(name="bookshelf_page_view")
    async def page_view(self, event: AstrMessageEvent, book: str, page: int, question: str):
        """翻看书籍的 PDF 原页，核对文字、插图、图表或公式。
        
        Args:
            book(string): 书籍名
            page(int): PDF 物理页码，从 1 开始
            question(string): 需要从原页核对的问题
        """
        if not self._can_access(event):
            return self._deny_message()
        books = self.store.find_books(book) if book.strip() else []
        exact = [b for b in books if b["title"] == book]
        matches = exact or books
        if len(matches) != 1:
            return "请提供唯一匹配的书籍名。"
        target = matches[0]
        with self.store._lock:
            row = self.store._db.execute("SELECT idx,image FROM page_images WHERE book_id=? AND page=?",
                                         (target["book_id"], page)).fetchone()
        if row is None:
            return "该书未导入这张 PDF 原页。"
        provider = await self._provider(event, vision=True)
        if provider is None:
            return "没有可用读图模型。"
        result = await provider.text_chat(prompt="依据所附原页回答，看不清请明确说明。问题：" + question,
                                          contexts=[], image_urls=[self._image_url(row["image"])])
        label, done = self.store.source(target["book_id"], row["idx"])
        return f"《{target['title']}》{label}（{'已写笔记' if done else '本次翻查'}）：{result.completion_text}"

    # ---------------- 面板 API ----------------
    def register_apis(self):
        base = "/astrbot_plugin_book_companion"
        table = (
            (base + "/books", self.api_books, ["GET"]),
            (base + "/add", self.api_add, ["POST"]),
            (base + "/action", self.api_action, ["POST"]),
            (base + "/chunks", self.api_chunks, ["GET"]),
            (base + "/search", self.api_search, ["POST"]),
            (base + "/cfg", self.api_cfg_get, ["GET"]),
            (base + "/cfg", self.api_cfg_put, ["POST"]),
        )
        for route, handler, methods in table:
            try:
                self.context.register_web_api(route, handler, methods, "图文读书伴面板接口")
            except Exception as error:  # noqa: BLE001
                logger.warning("[图文读书伴] 注册接口失败 %s: %s", route, error)

    @staticmethod
    async def _payload():
        from astrbot.api.web import request
        try:
            raw = await request.body()
        except Exception:  # noqa: BLE001
            return {}
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    async def api_books(self):
        books = self.store.list_books(include_archived=True)
        active = [book for book in books if not book.get("archived")]
        return {"status": "ok", "data": {
            "books": books, "active_count": len(active),
            "archived_count": len(books) - len(active),
            "reading": next(iter(self._continuous), ""), "reading_books": sorted(self._continuous),
            "paused": not self._continuous, "auto_read": self.auto_read,
            "shelf_limit": self.shelf_limit,
            "ui_theme": str(_cfg(self.config, "ui_theme", "现代书店") or "现代书店")}}

    async def api_add(self):
        data = await self._payload()
        title = str(data.get("title") or "").strip()
        text = str(data.get("text") or "")
        author = str(data.get("author") or "").strip()
        if not title:
            return {"status": "error", "message": "请填写书名"}
        pdf = data.get("pdf")
        ebook = data.get("ebook")
        if not pdf and not ebook and len(text.strip()) < 50:
            return {"status": "error", "message": "正文太短（至少 50 字）"}
        limit = max(1, int(_cfg(self.config, "max_books", 50)))
        if len(self.store.list_books(include_archived=True)) >= limit:
            return {"status": "error", "message": f"最多保留 {limit} 本书，请先删除或归档"}
        similar = self.store.find_similar(title)
        same = [item for item in similar if item["reason"] == "同名"]
        if same and not bool(data.get("force")):
            return {"status": "error",
                    "message": f"书架里已经有同名的《{same[0]['title']}》了。"
                               f"确实要再建一本就改个名字，或者勾选强制添加。",
                    "data": {"similar": same}}
        if ebook:
            def import_ebook():
                from .ebooks import read_ebook
                content = base64.b64decode(ebook, validate=True)
                chapters = read_ebook(content, data.get("format"), self.chunk_size)
                with self.store._lock:
                    books = self.store.list_books(include_archived=True)
                    if len(books) >= limit:
                        raise ValueError("已达到书架数量上限")
                    if not data.get("force") and any(b["title"] == title for b in books):
                        raise ValueError("书架里已经有同名书籍")
                    return self.store.add_chapters(title, author, chapters, (data["format"], content))
            try:
                book_id = await asyncio.to_thread(import_ebook)
            except Exception as error:
                return {"status": "error", "message": f"电子书导入失败：{error}"}
        elif pdf:
            try:
                content = base64.b64decode(pdf, validate=True)
                def import_pdf():
                    with read_pages(content, int(data.get("first") or 1), int(data.get("last") or 0)) as pages:
                        with self.store._lock:
                            if any(b["title"] == title for b in self.store.list_books(include_archived=True)):
                                raise ValueError("同名书籍已存在，如需另存请修改书名。")
                            return self.store.add_pages(title, author, pages)

                book_id = await asyncio.to_thread(import_pdf)
            except Exception as error:
                return {"status": "error", "message": f"PDF 导入失败：{error}"}
        elif data.get("format") in ("md", "markdown"):
            book_id = self.store.add_chapters(title, author, markdown_sections(text, self.chunk_size))
        else:
            book_id = self.store.add_chapters(title, author, plain_sections(text, self.chunk_size))
        book = self.store.get_book(book_id)
        if book:
            book["unit"] = self.store.book_unit(book_id)
        logger.info("[图文读书伴] 添加《%s》%s 字 / %s %s", title, book["total_chars"], book["chunk_count"], book.get("unit", "段"))
        result = {"status": "ok", "data": book}
        series = [item for item in similar if item["reason"] == "同系列"]
        if series:
            names = "、".join(f"《{item['title']}》" for item in series[:3])
            result["note"] = f"{names} 与这本是同一系列的不同卷，已按同系列处理，不当作重名。"
            logger.info("[图文读书伴] 《%s》与 %s 判定为同系列", title, names)
        near = [item for item in similar if item["reason"] in ("包含", "相似")]
        if near:
            names = "、".join(f"《{item['title']}》({item['reason']} {int(item['ratio'] * 100)}%)"
                              for item in near[:3])
            result["warning"] = f"注意：书架里有名字很像的书：{names}，模型可能分不清，建议改名。"
            logger.warning("[图文读书伴] 《%s》与已有书近名：%s", title, names)
        return result

    async def api_action(self):
        data = await self._payload()
        action = str(data.get("action") or "")
        book_id = str(data.get("book_id") or "")
        if book_id in self._reloading:
            return {"status": "error", "message": "这本书正在重载"}
        if action == "reload":
            if data.get("confirmed") is not True:
                return {"status": "error", "message": "请先确认重载"}
            self._reloading.add(book_id)
            try:
                source = None
                text_source = None
                fmt = str(data.get("format") or "").strip().lower()
                if data.get("ebook"):
                    source = (fmt, base64.b64decode(data["ebook"], validate=True))
                elif data.get("text") is not None and str(data.get("text")).strip():
                    text_source = (fmt or "txt", str(data.get("text")))
                await self._stop_book(book_id)
                count, pending = await asyncio.to_thread(
                    self.store.reload_book, book_id, self.chunk_size, source, text_source)
                book = self.store.get_book(book_id) or {}
                unit = self.store.book_unit(book_id)
                logger.info("[图文读书伴] 重载《%s》完成：共 %s %s，待读 %s %s（格式=%s）",
                            book.get("title", book_id), count, unit, pending, unit, fmt or "书架已存内容")
                return {"status": "ok", "message": f"重载完成，共 {count} {unit}（保留 {count - pending} {unit}已读）"}
            except Exception as error:
                logger.warning("[图文读书伴] 重载失败 book=%s: %s", book_id, error)
                return {"status": "error", "message": f"重载失败：{error}"}
            finally:
                self._reloading.discard(book_id)
        if action == "start":
            ok, message = await self.start_reading(book_id)
            return {"status": "ok" if ok else "error", "message": message}
        if action == "pause":
            ok, message = self.pause_reading(book_id or None)
            return {"status": "ok", "message": message}
        if action == "step":
            ok, message = await self.read_one(book_id)
            return {"status": "ok" if ok else "error", "message": message}
        if action == "delete":
            await self._stop_book(book_id)
            self.store.delete_book(book_id)
            return {"status": "ok", "message": "已删除"}
        if action == "reset_failed":
            count = self.store.reset_failed(book_id)
            unit = self.store.book_unit(book_id)
            return {"status": "ok", "message": f"已重置 {count} {unit}"}
        if action == "reset_done":
            until = data.get("until_idx")
            count = self.store.reset_done(book_id, until_idx=until)
            unit = self.store.book_unit(book_id)
            logger.info("[图文读书伴] 重置已读 %s %s（book=%s until=%s）", count, unit, book_id, until)
            return {"status": "ok", "message": f"已把 {count} {unit}退回待读，可以重新生成读书笔记"}
        if action in ("archive", "unarchive"):
            archived = action == "archive"
            if not self.store.get_book(book_id):
                return {"status": "error", "message": "书不存在"}
            if archived:
                await self._stop_book(book_id)
            self.store.set_archived(book_id, archived)
            book = self.store.get_book(book_id) or {}
            logger.info("[图文读书伴] %s《%s》", "已归档" if archived else "已解除归档", book.get("title", ""))
            return {"status": "ok",
                    "message": ("已归档，这本书不再进入对话和检索" if archived else "已解除归档，重新可检索")}
        return {"status": "error", "message": "未知操作"}

    async def api_chunks(self):
        from astrbot.api.web import request
        book_id = str((request.query or {}).get("book_id") or "")
        if not book_id:
            return {"status": "error", "message": "缺少 book_id"}
        limit = int((request.query or {}).get("limit") or 2000)
        chunks = self.store.list_chunks(book_id, limit=limit)
        book = self.store.get_book(book_id) or {}
        if book:
            book["unit"] = self.store.book_unit(book_id)
        return {"status": "ok", "data": {"book": book, "chunks": chunks}}

    async def api_search(self):
        data = await self._payload()
        query = str(data.get("query") or "")
        book_id = str(data.get("book_id") or "") or None
        if not query.strip():
            return {"status": "error", "message": "请输入关键词"}
        hits = self.store.search(query, book_id=book_id, limit=10, snippet=self.snippet_chars)
        chapter_cache = {}
        for hit in hits:
            hit["chapter"] = self._chapter_of(chapter_cache, hit["book_id"], hit["idx"])
        return {"status": "ok", "data": hits}

    # ---------- 配置读写（面板设置区用；走桥只能 GET/POST，所以不用 dashboard 的 config 接口）----------
    async def api_cfg_get(self):
        return {"status": "ok", "data": {"config": dict(self.config)}}

    async def api_cfg_put(self):
        data = await self._payload()
        incoming = data.get("config")
        if not isinstance(incoming, dict):
            return {"status": "error", "message": "缺少 config 对象"}
        merged = dict(self.config)
        merged.update({str(k): v for k, v in incoming.items()})
        try:
            self.config.clear()
            self.config.update(merged)
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 保存配置失败: %s", error)
            return {"status": "error", "message": f"保存失败: {error}"}
        logger.info("[图文读书伴] 面板已保存配置: %s", sorted(merged.keys()))
        return {"status": "ok", "message": "已保存", "data": {"config": dict(self.config)}}

    async def _stop_book(self, book_id):
        self.pause_reading(book_id)
        task = self._tasks.get(book_id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._tasks.pop(book_id, None)

    async def terminate(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.store.close()
