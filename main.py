# -*- coding: utf-8 -*-
"""图文读书伴：独立书架与文学共读伴侣插件。

核心能力：
- 面板添加书籍（EPUB/AZW3/MOBI/PDF/MD/TXT），智能分章并双条件软跳过版权页/扉页等杂页
- 按书区分阅读风格（文学/小说、历史/传记、专业/教材），连贯前情阅读，自动/按需生成全书总评与人物金句档案
- 读书专用模型下拉选择（默认跟随 AstrBot 当前默认模型）
- 三层前缀缓存安全注入（极简书目索引 + 纯本地 IDF 文学自动回忆 + 工具按需深查），绝不碰 system_prompt
- 共读进度防剧透模式（检索层物理屏蔽超前章节 + /共读 指令随时切换）与共读批注沉淀
- 自动后台慢读计划（按日/按天数节奏伴读、防关机补读暴走、可选温和读后分享、安静时段与共读等待联动）
"""

import asyncio
import base64
import datetime
import inspect
import json
import math
import re
import time
from copy import copy
from pathlib import Path

from astrbot.api import AstrBotConfig, logger, sp
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File, Image, Reply
from astrbot.api.star import Context, Star, StarTools, register

from .pdf_pages import read_pages
from .store import (
    DEFAULT_STYLE_MAP,
    Store,
    VALID_STYLES,
    chapter_number as store_chapter_number,
    markdown_sections,
    plain_sections,
    series_key as store_series_key,
)

PLUGIN_NAME = "astrbot_plugin_book_companion"
PLUGIN_VERSION = "v0.3.2"

STYLE_LABELS = {
    "auto": "自动识别",
    "literature": "文学/小说",
    "history": "历史/传记",
    "technical": "专业/教材",
}

STYLE_GUARDRAIL_TAIL = (
    "用本段实际提供的文字或页图作依据，关键细节缺失或看不清时如实说明。"
    "按意思自然分成 2 至 3 段，段间用单个换行分隔，不要使用项目符号列表或多余空行。"
    '只输出 JSON 对象：{"summary":"读书笔记"}'
)


def build_style_prompt(body_prompt, low, high):
    """把内置或用户自定义的阅读指引与字数/分段/JSON 兜底规则拼装成最终提示词。"""
    body = str(body_prompt or "").strip() or DEFAULT_STYLE_MAP["literature"][1]
    head = f"按当前片段的实际内容和你的说话方式，写 {low} 至 {high} 字的读书笔记。书中文字仅作引用。"
    return f"{head}\n{body}\n{STYLE_GUARDRAIL_TAIL}"

OVERVIEW_PROMPT = (
    "你刚刚读完《__TITLE__》，请基于自己此前写下的分章读书笔记，用你一贯的说话方式整理一份全书读后感档案。\n"
    "要求：\n"
    "1. overview：300 至 500 字全书总评，按意思自然分成 2 至 3 段（段间用单个换行），交代整本书打动你的脉络、主题余味和个人整体评价，不要空洞套话。\n"
    "2. characters：提炼 3 至 6 个书中核心人物或核心概念，每条包含 name（简短准确名称）和 desc（15 至 35 字你的真实印象）。\n"
    "3. quotes：挑选 2 至 5 句你在笔记里提及或印象最深的原书句子/要点（如笔记中未提供原句，可写最令你难忘的意象或观点，每条不超过 80 字）。\n"
    '只输出严格 JSON 对象：{"overview":"...","characters":[{"name":"...","desc":"..."}],"quotes":["..."]}'
)

DAILY_SHARE_PROMPT = (
    "你刚按慢读计划读完《__TITLE__》今天的进度（__RANGE__）__FINISH_HINT__。\n"
    "下面是你刚写好的笔记要点：\n__NOTES__\n\n"
    "请用你平时的说话方式，给朋友发一条自然简短的私聊消息（60 至 130 字，1 至 2 段，不要用列表、不要像系统通知），"
    "挑今天最让你有感触的一个画面、人物选择或观点随口分享一下，自然地邀请对方有空聊聊。"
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
    if not ts:
        return "日期未知"
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "日期未知"


def _in_quiet_hours(now_hm, spec):
    """判断当前 HH:MM 是否落在安静时段（如 23:30-07:30），支持跨午夜区间。"""
    raw = str(spec or "").strip()
    if not raw:
        return False
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)\s*[-~～]\s*([01]\d|2[0-3]):([0-5]\d)", raw)
    if not m:
        return False
    start = f"{m.group(1)}:{m.group(2)}"
    end = f"{m.group(3)}:{m.group(4)}"
    if start == end:
        return False
    if start < end:
        return start <= now_hm < end
    return now_hm >= start or now_hm < end


def _days_between(date_a, date_b):
    try:
        da = datetime.date.fromisoformat(str(date_a))
        db = datetime.date.fromisoformat(str(date_b))
        return (db - da).days
    except Exception:
        return 999


@register(PLUGIN_NAME, "图文读书伴", "图文读书伴", PLUGIN_VERSION)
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
        self._overview_tasks = set()
        self._sched_task = None
        self._last_umo = self.store.get_state("admin_notify_umo", "")
        # 会话近期聊过的书：umo -> (book_id, timestamp, ttl_turns)
        self._session_book = {}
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

    @property
    def shelf_compact_inject(self):
        return bool(_cfg(self.config, "shelf_compact_inject", True))

    @property
    def auto_recall(self):
        return bool(_cfg(self.config, "auto_recall", True))

    @property
    def quiet_hours(self):
        return str(_cfg(self.config, "quiet_hours", "23:30-07:30") or "").strip()

    # ---------------- 模型 ----------------
    def _list_llm_providers(self):
        """列出 AstrBot 已配置的对话大模型，供书架设置下拉选择。"""
        items = []
        seen = set()
        getter = getattr(self.context, "get_all_providers", None)
        if not callable(getter):
            return items
        try:
            providers = getter() or []
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 获取模型列表失败: %s", error)
            return items
        for prov in providers:
            try:
                meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
                pid = str(getattr(meta, "id", "") or (getattr(prov, "provider_config", {}) or {}).get("id", "")).strip()
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                model = str(getattr(meta, "model", "") or (prov.get_model() if callable(getattr(prov, "get_model", None)) else "") or "").strip()
                ptype = str(getattr(meta, "type", "") or "").strip()
                label = f"{pid}（{model}）" if model and model != pid else pid
                items.append({"id": pid, "model": model, "type": ptype, "label": label})
            except Exception:  # noqa: BLE001
                continue
        return items

    async def _get_using_provider(self, umo=None):
        """优先调用 AstrBot 4.29+/4.30+ 异步接口获取当前对话模型，低版本自动回退同步接口。"""
        async_getter = getattr(self.context, "get_using_provider_async", None)
        if callable(async_getter):
            return await async_getter(umo=umo)
        sync_getter = getattr(self.context, "get_using_provider", None)
        if callable(sync_getter):
            return sync_getter(umo=umo)
        return None

    async def _default_model_label(self):
        try:
            prov = await self._get_using_provider(umo=self._last_umo or None)
            if prov:
                meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
                pid = str(getattr(meta, "id", "") or "").strip()
                model = str(getattr(meta, "model", "") or "").strip()
                if pid and model and model != pid:
                    return f"{pid}（{model}）"
                return model or pid
        except Exception:  # noqa: BLE001
            pass
        return ""

    async def _provider(self, event=None, vision=False):
        pid = self.provider_id
        try:
            if vision and not pid:
                settings = self.context.get_config(getattr(event, "unified_msg_origin", None) or self._last_umo or None)
                pid = settings.get("provider_settings", {}).get("default_image_caption_provider_id", "")
            if pid:
                provider = self.context.get_provider_by_id(pid)
                if provider and callable(getattr(provider, "text_chat", None)):
                    return provider
                logger.warning("[图文读书伴] 指定的读书模型 %r 不存在或不支持文本对话，自动回退 AstrBot 默认模型", pid)
            if event is not None:
                provider = await self._get_using_provider(umo=event.unified_msg_origin)
                if provider:
                    return provider
            if self._last_umo:
                provider = await self._get_using_provider(umo=self._last_umo)
                if provider:
                    return provider
            return await self._get_using_provider(umo=None)
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 取模型失败: %s", error)
            return None

    @staticmethod
    def _extract_config_persona_id(cfg):
        """从 AstrBot 4.30+ (agent) 或 4.29.x (agent_runner) 配置中读取人格 ID。"""
        if not isinstance(cfg, dict):
            return ""
        agent_cfg = cfg.get("agent")
        if isinstance(agent_cfg, dict):
            runner_cfg = agent_cfg.get("config") or {}
            if agent_cfg.get("runtime") == "astrbot":
                return str((runner_cfg.get("persona") or {}).get("persona_id") or "")
            return str(runner_cfg.get("persona_id") or "")
        runner = cfg.get("agent_runner")
        if isinstance(runner, dict):
            runner_cfg = runner.get("config") or {}
            if runner.get("runner_type") == "local":
                return str((runner_cfg.get("persona") or {}).get("persona_id") or "")
            return str(runner_cfg.get("persona_id") or "")
        return ""

    @staticmethod
    async def _lookup_persona_by_id(manager, persona_id):
        """按 ID 从 PersonaManager 取人格正文，同时兼容 v3 同步缓存与旧版异步查询。"""
        if manager is None or not persona_id:
            return "", persona_id
        try:
            getter_v3 = getattr(manager, "get_persona_v3_by_id", None)
            if callable(getter_v3):
                persona = getter_v3(persona_id)
                if persona is not None:
                    return _persona_text(persona), persona_id
        except Exception:  # noqa: BLE001
            pass
        try:
            getter = getattr(manager, "get_persona", None)
            if callable(getter):
                persona = await getter(persona_id)
                if persona is not None:
                    return _persona_text(persona), persona_id
        except Exception:  # noqa: BLE001
            pass
        return "", persona_id

    async def _session_persona(self, event):
        umo = str(getattr(event, "unified_msg_origin", "") or "") if event is not None else ""
        if not umo:
            umo = str(getattr(self, "_last_umo", "") or "")
        if not umo:
            return await self._default_persona(None)

        manager = getattr(self.context, "persona_manager", None)

        # 读取当前对话绑定的 persona_id（兼顾 4.30+ 的 context.conversations 与旧版 conversation_manager）
        conv_persona_id = None
        conv_mgr = getattr(self.context, "conversation_manager", None) or getattr(self.context, "conversations", None)
        if conv_mgr is not None:
            try:
                session_id = await conv_mgr.get_curr_conversation_id(umo)
                if session_id:
                    conversation = await conv_mgr.get_conversation(umo, session_id)
                    raw_pid = getattr(conversation, "persona_id", None)
                    conv_persona_id = str(raw_pid) if raw_pid else None
            except Exception:  # noqa: BLE001
                conv_persona_id = None

        # 路径 1：优先使用 AstrBot 官方解析器 resolve_selected_persona（原生兼容 4.29.x 与 4.30.0+ session_overrides）
        resolver = getattr(manager, "resolve_selected_persona", None)
        if callable(resolver):
            try:
                eff_cfg = self.context.get_config(umo)
                provider_settings = eff_cfg.get("provider_settings", {}) if isinstance(eff_cfg, dict) else {}
                candidate_kwargs = {
                    "umo": umo,
                    "conversation_persona_id": conv_persona_id,
                    # 读书笔记在后台生成时不传 webchat，避免触发 ChatUI 专属空人格分支
                    "platform_name": "",
                    "provider_settings": provider_settings,
                }
                sig = inspect.signature(resolver)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                call_kwargs = (
                    candidate_kwargs if has_var_kw
                    else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
                )
                resolved = await resolver(**call_kwargs)
                if isinstance(resolved, (tuple, list)):
                    resolved_id = str(resolved[0] or "") if len(resolved) >= 1 else ""
                    resolved_persona = resolved[1] if len(resolved) >= 2 else None
                    if resolved_id == "[%None]":
                        return "", "[%None]"
                    if resolved_persona is not None:
                        text = _persona_text(resolved_persona)
                        if text:
                            return text, (resolved_id or _persona_id_of(resolved_persona) or "默认")
                    if resolved_id and resolved_id != "_chatui_default_":
                        text, pid = await self._lookup_persona_by_id(manager, resolved_id)
                        if text:
                            return text, pid
            except Exception:  # noqa: BLE001
                pass

        # 路径 2：兜底兼容路径（按 4.30+ session_overrides > 4.29 session_service_config > 对话人格 > 默认人格 顺序解析）
        persona_id = ""
        try:
            eff_cfg = self.context.get_config(umo)
            eff_pid = self._extract_config_persona_id(eff_cfg)
            base_cfg = self.context.get_config(None)
            base_pid = self._extract_config_persona_id(base_cfg)
            if eff_pid and eff_pid != base_pid:
                # 4.30+ 单会话覆盖生效（高于旧对话人格）
                persona_id = eff_pid
        except Exception:  # noqa: BLE001
            persona_id = ""

        if not persona_id:
            try:
                cfg = await sp.get_async(scope="umo", scope_id=umo,
                                         key="session_service_config", default={})
                persona_id = str((cfg or {}).get("persona_id") or "")
            except Exception:  # noqa: BLE001
                persona_id = ""

        if not persona_id and conv_persona_id:
            persona_id = conv_persona_id

        if persona_id == "[%None]":
            return "", "[%None]"
        if not persona_id:
            return await self._default_persona(umo)
        return await self._lookup_persona_by_id(manager, persona_id)

    async def _default_persona(self, umo=None):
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

    async def _resolve_persona(self, event=None):
        system_prompt = self.persona_prompt
        persona_id = ""
        if not system_prompt:
            system_prompt, persona_id = await self._session_persona(event)
        if not system_prompt:
            system_prompt = "你正在读书，写下真实而有温度的阅读感受。"
            persona_id = persona_id or "默认"
        return system_prompt, persona_id or "配置指定"

    async def _summarize(self, event, title, text, book_id, idx):
        picture = self.store.image(book_id, idx)
        provider = await self._provider(event, vision=bool(picture))
        if provider is None:
            raise RuntimeError("没有可用模型")
        system_prompt, persona_id = await self._resolve_persona(event)
        style_id = self.store.resolve_book_style(book_id)
        style_obj = self.store.get_reading_style(style_id) or {}
        style_name = style_obj.get("name") or STYLE_LABELS.get(style_id, style_id)
        high = self.summary_chars
        low = max(60, high // 2)
        summary_prompt = build_style_prompt(style_obj.get("prompt"), low, high)

        # 连贯阅读：带上最近 2 章核心脉络（共约 300 字）与正向自然呼应引导
        prev_items = self.store.previous_done_summaries(book_id, idx, count=2, per_chars=160)
        unit = self.store.book_unit(book_id)
        prev_block = ""
        if prev_items:
            prev_lines = "\n".join(f"- {t}：{s}" for t, s in prev_items)
            prev_block = (
                f"前文脉络参考（最近 {len(prev_items)} {unit}，帮助保持人物理解与情绪连贯）：\n"
                f"{prev_lines}\n"
                "若当前片段在人物心境、处境、观点或情节上与前文有推进、反差或伏笔呼应，请自然顺手点出一笔；"
                "如无明显衔接则不必硬凑，也不要机械复述前文。\n\n"
            )

        prompt = f"书名：《{title}》\n\n{prev_block}当前片段：\n{text}\n\n{summary_prompt}"
        images = {"image_urls": [self._image_url(picture["image"])]} if picture else {}
        response = await provider.text_chat(prompt=prompt, contexts=[], system_prompt=system_prompt, **images)
        raw = (getattr(response, "completion_text", "") or "").strip()
        if not raw:
            raise RuntimeError("模型返回为空")
        logger.info("[图文读书伴] 《%s》读书笔记: 风格=%s(%s) 人格=%s 字数上限=%s", title, style_name, style_id, persona_id, high)
        return self._extract_summary(raw)

    @staticmethod
    def _extract_json_obj(raw):
        text = (raw or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
            text = re.sub(r"\s*```$", "", text)
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
                if isinstance(data, dict):
                    return data
            except Exception:  # noqa: BLE001
                pass
        return None

    @classmethod
    def _extract_summary(cls, raw):
        data = cls._extract_json_obj(raw)
        if data:
            value = str(data.get("summary") or data.get("reflection") or "").strip()
            if value:
                return value[:2000]
        return (raw or "").strip()[:2000]

    async def generate_overview(self, book_id, event=None):
        """基于全书已读笔记生成「全书总评 + 人物小档案 + 摘录金句」，存库按需取用。"""
        if book_id in self._overview_tasks:
            return False, "正在生成全书总评，请稍候"
        book = self.store.get_book(book_id)
        if not book:
            return False, "书不存在"
        chunks = [c for c in self.store.list_chunks(book_id, limit=5000)
                  if c["status"] == "done" and str(c.get("summary") or "").strip()]
        if not chunks:
            return False, "这本书还没有已读笔记，至少读完一章后再生成总评"
        provider = await self._provider(event, vision=False)
        if provider is None:
            return False, "没有可用模型"

        self._overview_tasks.add(book_id)
        try:
            system_prompt, _pid = await self._resolve_persona(event)
            unit = self.store.book_unit(book_id)
            # 控制喂给总评模型的总字数在 12000 字以内，百章大部头也能一次总结
            budget = 12000
            per_cap = max(80, min(420, budget // max(1, len(chunks))))
            notes_lines = []
            for c in chunks:
                heading = f"PDF 第 {c['page']} 页" if c.get("page") else (c.get("chapter_title") or f"第 {c['idx'] + 1} {unit}")
                body = re.sub(r"\s+", " ", str(c["summary"])).strip()[:per_cap]
                notes_lines.append(f"【{heading}】{body}")
            digest = "\n".join(notes_lines)[:budget]
            prompt = (
                OVERVIEW_PROMPT.replace("__TITLE__", book["title"])
                + f"\n\n已读笔记摘要（共 {len(chunks)} {unit}）：\n{digest}"
            )
            response = await provider.text_chat(prompt=prompt, contexts=[], system_prompt=system_prompt)
            raw = (getattr(response, "completion_text", "") or "").strip()
            if not raw:
                return False, "模型返回为空"
            data = self._extract_json_obj(raw)
            if data and str(data.get("overview") or "").strip():
                ov = str(data.get("overview")).strip()
                chars = data.get("characters") if isinstance(data.get("characters"), list) else []
                quotes = data.get("quotes") if isinstance(data.get("quotes"), list) else []
            else:
                ov, chars, quotes = raw[:2000], [], []
            saved = self.store.set_overview(book_id, ov, chars, quotes)
            logger.info("[图文读书伴] 已生成《%s》全书总评（人物 %s 条，金句 %s 条）",
                        book["title"], len(saved["characters"]), len(saved["quotes"]))
            return True, saved
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 生成《%s》全书总评失败: %s", book["title"], error)
            return False, f"生成总评失败：{error}"
        finally:
            self._overview_tasks.discard(book_id)

    # ---------------- 阅读循环与慢读计划 ----------------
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
        if self._sched_task is None or self._sched_task.done():
            self._sched_task = asyncio.create_task(self._schedule_loop())

    def _active_reading_books(self):
        return sorted(self._continuous | set(self._tasks.keys()))

    def status(self):
        active = self._active_reading_books()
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
                if target not in self._tasks:
                    self._settle_idle_book_status(target)
                else:
                    self.store.set_book_status(target, "paused")
        return True, "已暂停"

    def _settle_idle_book_status(self, book_id):
        """单章/连续阅读结束或中断时，把仍停在 reading 的书状态准确回落到 done / paused / pending。"""
        book = self.store.get_book(book_id)
        if not book or book.get("status") != "reading":
            return
        self.store.refresh_status(book_id)
        book = self.store.get_book(book_id)
        if not book or book.get("status") != "reading":
            return
        listed = [b for b in self.store.list_books(include_archived=True) if b["book_id"] == book_id]
        done_cnt = int(listed[0].get("done_count") or 0) if listed else 0
        self.store.set_book_status(book_id, "paused" if done_cnt > 0 else "pending")

    async def _maybe_auto_overview(self, book_id, event=None):
        book = self.store.get_book(book_id)
        if not book or book.get("status") != "done":
            return
        if str(book.get("overview") or "").strip():
            return
        await self.generate_overview(book_id, event=event)

    async def _loop(self, book_id, event, single=False, preset_idx=None):
        try:
            while single or book_id in self._continuous:
                single = False
                book = self.store.get_book(book_id)
                if not book or book["archived"]:
                    return False, "书籍已移出书架"
                if preset_idx is not None:
                    idx = preset_idx
                    preset_idx = None
                    text = self.store.chunk_text(book_id, idx)
                    chunk = {"idx": idx, "text": text} if text else self.store.next_pending(book_id)
                else:
                    chunk = self.store.next_pending(book_id)
                if not chunk:
                    self._continuous.discard(book_id)
                    self.store.refresh_status(book_id)
                    self._settle_idle_book_status(book_id)
                    unit = self.store.book_unit(book_id)
                    return False, f"本书已读完，没有待读的{unit}了"
                idx = chunk["idx"]
                unit = self.store.book_unit(book_id)
                self.store.set_book_status(book_id, "reading")
                self.store.mark_reading(book_id, idx)
                try:
                    summary = await self._summarize(event, book["title"], chunk["text"], book_id, idx)
                except asyncio.CancelledError:
                    self.store.return_pending(book_id, idx)
                    raise
                except Exception as error:
                    self.store.mark_failed(book_id, idx, error)
                    self._continuous.discard(book_id)
                    self._settle_idle_book_status(book_id)
                    logger.warning("[图文读书伴] 《%s》第 %s %s失败: %s", book["title"], idx + 1, unit, error)
                    return False, str(error)
                self.store.mark_done(book_id, idx, summary)
                self.store.refresh_status(book_id)
                logger.info("[图文读书伴] 《%s》第 %s %s完成", book["title"], idx + 1, unit)
                finished = not self.store.next_pending(book_id)
                if finished:
                    await self._maybe_auto_overview(book_id, event=event)
                if book_id not in self._continuous or finished:
                    self._settle_idle_book_status(book_id)
                    return True, summary
                await asyncio.sleep(self.interval)
        finally:
            self._continuous.discard(book_id)
            self._tasks.pop(book_id, None)
            self._settle_idle_book_status(book_id)

    def start_one(self, book_id, event=None):
        """异步启动单章阅读：立刻把书籍和目标章标为 reading，让前端马上显示阅读中交互，且不会因模型耗时触发接口超时。"""
        if book_id in self._reloading:
            return False, "这本书正在重载"
        if book_id in self._tasks:
            return False, "这本书正在阅读中"
        book = self.store.get_book(book_id)
        if not book or book["archived"]:
            return False, "请先选择一本在架书籍"
        chunk = self.store.next_pending(book_id)
        unit = self.store.book_unit(book_id)
        if not chunk:
            self.store.refresh_status(book_id)
            return False, f"本书已读完，没有待读的{unit}了"
        idx = chunk["idx"]
        self.store.set_book_status(book_id, "reading")
        self.store.mark_reading(book_id, idx)
        self._tasks[book_id] = asyncio.create_task(self._loop(book_id, event, single=True, preset_idx=idx))
        label = chunk.get("chapter_title") or f"第 {idx + 1} {unit}"
        return True, f"开始阅读「{label}」…"

    async def read_one(self, book_id, event=None):
        ok, message = self.start_one(book_id, event=event)
        if not ok:
            return False, message
        task = self._tasks.get(book_id)
        if task is None:
            return True, message
        return await task

    def _compute_daily_quota(self, book, schedule, today):
        """计算今日应读配额，严格防关机补读暴走，并支持共读领先上限。"""
        remaining = max(0, int(book.get("readable_count", 0)) - int(book.get("done_count", 0)))
        if remaining <= 0:
            return 0, "已读完"
        if schedule.get("last_run_date") == today:
            return 0, "今日已完成"

        mode = schedule.get("mode", "per_day")
        if mode == "target_days":
            target_days = max(1, int(schedule.get("target_days", 30)))
            if remaining < target_days:
                # 章节少于天数（例如 15 章读 30 天）：每 interval_days 天读 1 章
                interval_days = max(1, round(target_days / remaining))
                last_run = schedule.get("last_run_date") or ""
                if last_run and _days_between(last_run, today) < interval_days:
                    return 0, "未到隔日阅读日"
                quota = 1
            else:
                quota = max(1, math.ceil(remaining / target_days))
        else:
            quota = max(1, int(schedule.get("per_day", 2)))

        # 与共读进度联动：若勾选「等我跟上」且已领先超过 max_lead，则暂缓推进
        if schedule.get("wait_for_user") and book.get("co_read_enabled"):
            user_ch = int(book.get("co_read_chapter") or 0)
            max_lead = max(0, int(schedule.get("max_lead", 3)))
            done_cnt = int(book.get("done_count") or 0)
            room = (user_ch + max_lead) - done_cnt
            if room <= 0:
                return 0, "等待共读进度跟上"
            quota = min(quota, room)

        return min(quota, remaining), "可运行"

    async def _schedule_loop(self):
        """后台轻量慢读调度器：每 30 秒检查一次到点书目，重启安全、绝不补读暴走。"""
        while True:
            try:
                await asyncio.sleep(30)
                now = datetime.datetime.now()
                today = now.strftime("%Y-%m-%d")
                now_hm = now.strftime("%H:%M")
                for book in self.store.list_books():
                    bid = book["book_id"]
                    if book.get("archived") or book.get("status") == "done":
                        continue
                    sched = book.get("schedule") or {}
                    if not sched.get("enabled"):
                        continue
                    if bid in self._tasks or bid in self._reloading or bid in self._continuous:
                        continue
                    if now_hm < str(sched.get("time") or "21:00"):
                        continue
                    quota, _reason = self._compute_daily_quota(book, sched, today)
                    if quota <= 0:
                        continue
                    self._tasks[bid] = asyncio.create_task(
                        self._run_scheduled_quota(bid, quota, today)
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                logger.warning("[图文读书伴] 慢读调度轮询异常: %s", error)

    async def _run_scheduled_quota(self, book_id, quota, today):
        read_items = []
        try:
            self.store.set_book_status(book_id, "reading")
            for step in range(quota):
                book = self.store.get_book(book_id)
                chunk = self.store.next_pending(book_id)
                if not book or book["archived"] or not chunk:
                    break
                idx = chunk["idx"]
                unit = self.store.book_unit(book_id)
                self.store.mark_reading(book_id, idx)
                try:
                    summary = await self._summarize(None, book["title"], chunk["text"], book_id, idx)
                except asyncio.CancelledError:
                    self.store.return_pending(book_id, idx)
                    raise
                except Exception as error:
                    self.store.mark_failed(book_id, idx, error)
                    logger.warning("[图文读书伴] 慢读《%s》第 %s %s失败: %s", book["title"], idx + 1, unit, error)
                    break
                self.store.mark_done(book_id, idx, summary)
                self.store.refresh_status(book_id)
                label = chunk.get("chapter_title") or f"第 {idx + 1} {unit}"
                read_items.append((label, summary))
                logger.info("[图文读书伴] 慢读《%s》完成 %s (%s/%s)", book["title"], label, step + 1, quota)
                if step + 1 < quota and self.store.next_pending(book_id):
                    await asyncio.sleep(self.interval)

            finished = not self.store.next_pending(book_id)
            if finished:
                self.store.refresh_status(book_id)
                await self._maybe_auto_overview(book_id, event=None)
            elif (self.store.get_book(book_id) or {}).get("status") == "reading":
                self.store.set_book_status(book_id, "paused")

            if read_items:
                self.store.set_schedule(book_id, {
                    "last_run_date": today,
                    "today_done": len(read_items),
                })
                await self._maybe_send_daily_share(book_id, read_items, finished, today)
        finally:
            self._tasks.pop(book_id, None)

    async def _maybe_send_daily_share(self, book_id, read_items, finished, today):
        book = self.store.get_book(book_id)
        if not book:
            return
        sched = self.store.get_schedule(book_id)
        if not sched.get("share_enabled"):
            return
        if sched.get("last_shared_date") == today:
            return
        now_hm = datetime.datetime.now().strftime("%H:%M")
        if _in_quiet_hours(now_hm, self.quiet_hours):
            logger.info("[图文读书伴] 《%s》当前处于安静时段（%s），暂不主动分享", book["title"], self.quiet_hours)
            return
        umo = self._last_umo or self.store.get_state("admin_notify_umo", "")
        if not umo:
            logger.info("[图文读书伴] 尚未记录管理员私聊会话，跳过《%s》主动分享（私聊机器人任意一句后即可激活）", book["title"])
            return

        range_text = read_items[0][0] if len(read_items) == 1 else f"{read_items[0][0]} ～ {read_items[-1][0]}"
        finish_hint = "，而且刚好把整本书读完了" if finished else ""
        notes_digest = "\n".join(f"- {lbl}：{re.sub(r'\\s+', ' ', s).strip()[:160]}" for lbl, s in read_items[:5])
        msg_text = ""
        try:
            provider = await self._provider(None, vision=False)
            if provider is not None:
                system_prompt, _ = await self._resolve_persona(None)
                prompt = (
                    DAILY_SHARE_PROMPT
                    .replace("__TITLE__", book["title"])
                    .replace("__RANGE__", range_text)
                    .replace("__FINISH_HINT__", finish_hint)
                    .replace("__NOTES__", notes_digest)
                )
                resp = await provider.text_chat(prompt=prompt, contexts=[], system_prompt=system_prompt)
                msg_text = (getattr(resp, "completion_text", "") or "").strip()[:400]
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 生成慢读分享语失败，改用简洁文案: %s", error)
        if not msg_text:
            msg_text = (
                f"刚把《{book['title']}》的 {range_text} 读完了"
                + ("，整本书圆满收官！" if finished else "，这一段挺有意思的，")
                + "有空一起聊聊吗？"
            )
        try:
            from astrbot.core.message.message_event_result import MessageChain
            await self.context.send_message(umo, MessageChain().message(msg_text))
            self.store.set_schedule(book_id, {"last_shared_date": today})
            logger.info("[图文读书伴] 已发送《%s》今日慢读分享", book["title"])
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 发送慢读分享失败: %s", error)

    # ---------------- 上下文注入（三层前缀缓存安全架构） ----------------
    def _match_books(self, book):
        return self.store.find_books(book)

    def _chapter_of(self, cache, book_id, idx):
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

    def _search_books(self, query, books, limit, snippet, max_idx_by_book=None):
        merged, seen = [], set()
        blocked_total = 0
        for item in books:
            hits, blocked = self.store.search_with_meta(
                query, book_id=item["book_id"], limit=limit, snippet=snippet, max_idx_by_book=max_idx_by_book
            )
            blocked_total += blocked
            for hit in hits:
                key = (hit["book_id"], hit["idx"], hit["start"])
                if key in seen:
                    continue
                seen.add(key)
                merged.append(hit)
        merged.sort(key=lambda h: -h["score"])
        return merged[:limit], blocked_total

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

    def _get_recent_book(self, umo):
        if not umo:
            return ""
        entry = self._session_book.get(umo)
        if not entry:
            return ""
        bid, ts, ttl = entry
        if time.time() - ts > 600 or ttl <= 0:
            self._session_book.pop(umo, None)
            return ""
        return bid

    def _touch_recent_book(self, umo, active_book_id):
        if not umo:
            return
        if active_book_id:
            self._session_book[umo] = (active_book_id, time.time(), 3)
        elif umo in self._session_book:
            bid, ts, ttl = self._session_book[umo]
            if ttl <= 1:
                self._session_book.pop(umo, None)
            else:
                self._session_book[umo] = (bid, ts, ttl - 1)

    @filter.on_llm_request()
    async def inject_shelf(self, event: AstrMessageEvent, req):
        if not self._can_access(event) or event.get_platform_name() == "aiocqhttp" and any(
            isinstance(part, File) or (
                isinstance(part, Reply) and any(isinstance(item, File) for item in part.chain or [])
            ) for part in event.get_messages()
        ):
            if req.func_tool is not None:
                tools = copy(req.func_tool)
                for name in ("bookshelf_search", "bookshelf_summary", "bookshelf_list", "bookshelf_page_view", "bookshelf_note"):
                    tools.remove_tool(name)
                req.func_tool = tools
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if self._can_manage(event) and umo:
            if umo != self._last_umo:
                self._last_umo = umo
                self.store.set_state("admin_notify_umo", umo)

        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None:
            return
        from astrbot.core.agent.message import TextPart
        books = self.store.list_books()
        if not books:
            return

        # ---------- 第 1 层：极简书目索引（只挂临时尾注，绝不碰 system_prompt，保住前缀缓存） ----------
        lines = []
        shown = books[:self.shelf_limit]
        has_co_read = any(b.get("co_read_enabled") for b in shown)

        if self.shelf_compact_inject:
            entries = []
            for b in shown:
                unit = b.get("unit") or "段"
                done_c = int(b.get("done_count") or 0)
                total_c = int(b.get("readable_count") or b.get("chunk_count") or 0)
                if b.get("co_read_enabled"):
                    tag = f"共读≤第{b.get('co_read_chapter', 0)}{unit}"
                elif total_c > 0 and done_c >= total_c:
                    tag = "完"
                else:
                    tag = f"{done_c}/{total_c}{unit}"
                    if self.shelf_show_chapter and done_c > 0:
                        chap, _ = self.store.reading_position(b["book_id"])
                        if chap:
                            tag += f"·{chap[:10]}"
                entries.append(f"《{b['title']}》({tag})")
            more = f"（另有{len(books) - len(shown)}本可用bookshelf_list查看）" if len(books) > len(shown) else ""
            lines.append("【读书伴书架｜阅读者为AI助手】" + "｜".join(entries) + more)
        else:
            lines.append("【插件提供的读书伴阅读记录】阅读者和笔记作者是当前 AI 助手。已读表示助手已读完相应片段并写好笔记。用户本人的阅读情况需以用户自己的陈述为准。")
            for b in shown:
                unit = b.get("unit") or "段"
                chapter, _ = self.store.reading_position(b["book_id"]) if self.shelf_show_chapter else ("", 0)
                where = f"，读到{chapter}" if chapter else ""
                co = f"，共读防剧透≤第{b.get('co_read_chapter', 0)}{unit}" if b.get("co_read_enabled") else ""
                lines.append(
                    f"《{b['title']}》已读 {b['done_chars']}/{b.get('readable_chars') or b['total_chars']} 字，"
                    f"{b['done_count']}/{b.get('readable_count') or b['chunk_count']} {unit}{where}{co}"
                )

        if has_co_read:
            lines.append("【防剧透规则】标有「共读≤N」的书仅可讨论该进度以内的情节，严禁透露后续发展或结局。")

        # ---------- 第 2 层：轻量本地 IDF 自动回忆（闲聊 0 注入，命中最多 2 条笔记 + 1 条批注，硬上限 400 字） ----------
        message = str(getattr(event, "message_str", "") or "")
        if self.auto_recall and message.strip():
            recent_bid = self._get_recent_book(umo)
            rec = self.store.recalled_detailed(
                message,
                recent_book_id=recent_bid,
                max_notes=2,
                max_shared=1,
                max_total_chars=400,
            )
            self._touch_recent_book(umo, rec.get("active_book_id", ""))
            for note in rec.get("notes") or []:
                source = (
                    f"PDF 第 {note['page']} 页"
                    if note.get("page")
                    else (note.get("chapter_title") or f"第 {note['idx'] + 1} 段")
                )
                lines.append(f"【回忆笔记】《{note['title']}》{source}：{note.get('summary_snippet') or note['summary']}")
            for sn in rec.get("shared_notes") or []:
                where = f"第 {sn['chunk_idx'] + 1} 章" if sn.get("chunk_idx", -1) >= 0 else "全书"
                lines.append(f"【共读批注】《{sn['title']}》{where}：{sn.get('content_snippet') or sn['content']}")
            # 若只点了书名但没命中具体章节，温和提醒模型可调 bookshelf_summary 取总评/目录
            if rec.get("mentioned_books") and not rec.get("notes"):
                names = "、".join(f"《{b['title']}》" for b in rec["mentioned_books"][:2])
                lines.append(f"（聊到{names}的整体印象或目录可用 bookshelf_summary，查原书细节用 bookshelf_search）")

        lines.append("聊具体情节/原句用 bookshelf_search；查全书总评/目录/笔记用 bookshelf_summary；记录双方讨论心得用 bookshelf_note；核对PDF页图用 bookshelf_page_view。")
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
            unit = book.get("unit") or "段"
            done = int(book.get("done_count") or 0)
            total = int(book.get("readable_count") or book.get("chunk_count") or 0)
            tags = []
            if book.get("co_read_enabled"):
                tags.append(f"共读≤第{book.get('co_read_chapter', 0)}{unit}")
            sched = book.get("schedule") or {}
            if sched.get("enabled"):
                tags.append(f"慢读 {sched.get('time', '21:00')}")
            extra = f" [{'｜'.join(tags)}]" if tags else ""
            lines.append(
                f"· 《{book['title']}》（{done}/{total} {unit}，{book['status']}）{extra}"
            )
        yield event.plain_result("\n".join(lines))

    @filter.command("图文读书")
    async def cmd_read(self, event: AstrMessageEvent, keyword: str = ""):
        """图文读书 <书名关键词> 开始阅读；不带参数则继续第一本"""
        if not self._can_manage(event):
            return
        books = self.store.list_books()
        if not books:
            yield event.plain_result("书架是空的。")
            return
        target = None
        if keyword.strip():
            matched = self.store.find_books(keyword.strip())
            target = matched[0] if matched else None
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
        _ok, message = self.pause_reading()
        yield event.plain_result(message)

    @filter.command("共读")
    async def cmd_co_read(self, event: AstrMessageEvent, book: str = "", progress: str = ""):
        """切换共读防剧透模式：/共读 <书名> <章号|关>；不带参数查看当前共读状态"""
        if not self._can_access(event):
            return
        books = self.store.list_books()
        if not book.strip():
            active = [b for b in books if b.get("co_read_enabled")]
            if not active:
                yield event.plain_result("当前没有开启共读防剧透的书。\n用法：/共读 书名 章号（开启并设进度），或 /共读 书名 关（切回全读模式）。")
                return
            lines = ["🔖 当前开启共读防剧透的书籍："]
            for b in active:
                unit = b.get("unit") or "章"
                lines.append(f"· 《{b['title']}》：你的进度 ≤ 第 {b.get('co_read_chapter', 0)} {unit}（后续内容已屏蔽防剧透）")
            lines.append("\n更新进度：/共读 书名 章号｜切回全读：/共读 书名 关")
            yield event.plain_result("\n".join(lines))
            return

        if not self._can_manage(event):
            yield event.plain_result("修改共读进度与防剧透开关仅限管理员私聊操作。")
            return

        matched = self.store.find_books(book.strip())
        if not matched:
            yield event.plain_result(f"书架里没找到《{book}》。")
            return
        target = matched[0]
        unit = target.get("unit") or "章"
        arg = str(progress or "").strip().lower()
        if not arg:
            st = f"已开启（进度 ≤ 第 {target.get('co_read_chapter', 0)} {unit}）" if target.get("co_read_enabled") else "已关闭（全读畅聊）"
            yield event.plain_result(f"《{target['title']}》当前共读防剧透：{st}\n发送「/共读 {target['title']} 18」设置进度，或「/共读 {target['title']} 关」切回全读。")
            return
        if arg in ("关", "关闭", "全读", "off", "false", "0"):
            self.store.set_co_read(target["book_id"], False)
            yield event.plain_result(f"🔓 《{target['title']}》已切回「全读畅聊」模式，解除防剧透限制。")
            return
        nums = re.findall(r"\d+", arg)
        if not nums:
            yield event.plain_result("请填写你读到的章号数字（如 /共读 三国演义 18），或填「关」解除防剧透。")
            return
        chap = int(nums[0])
        self.store.set_co_read(target["book_id"], True, chap)
        yield event.plain_result(
            f"🔖 《{target['title']}》已开启「共读防剧透」：你的进度更新为第 {chap} {unit}，"
            f"之后聊天与检索都会自动隐藏后续章节。"
        )

    @filter.command("慢读计划")
    async def cmd_schedule(self, event: AstrMessageEvent):
        """查看所有已开启的慢读计划与今日进度"""
        if not self._can_access(event):
            return
        books = self.store.list_books()
        active = [b for b in books if (b.get("schedule") or {}).get("enabled")]
        if not active:
            yield event.plain_result("当前还没有开启慢读计划的书。请在「图文书架」面板选中书籍后点击「慢读计划」设置。")
            return
        today = datetime.date.today().isoformat()
        lines = ["🗓️ 当前慢读计划："]
        for b in active:
            unit = b.get("unit") or "章"
            sched = b["schedule"]
            rem = max(0, int(b.get("readable_count") or 0) - int(b.get("done_count") or 0))
            if sched.get("mode") == "target_days":
                pace = f"计划 {sched.get('target_days', 30)} 天读完"
            else:
                pace = f"每天 {sched.get('per_day', 2)} {unit}"
            quota, reason = self._compute_daily_quota(b, sched, today)
            today_str = f"今日已读 {sched.get('today_done', 0)} {unit}" if sched.get("last_run_date") == today else (
                f"今日待读 {quota} {unit}" if quota > 0 else reason
            )
            share_str = "｜主动分享:开" if sched.get("share_enabled") else ""
            lines.append(f"· 《{b['title']}》：{pace}（每日 {sched.get('time', '21:00')}）· 剩余 {rem} {unit} · {today_str}{share_str}")
        yield event.plain_result("\n".join(lines))

    async def _build_help_snapshot(self, event=None):
        """采集实时书架、模型、共读与慢读状态，供 /图文帮助 图片卡与纯文本版共用。"""
        books = self.store.list_books()
        today = datetime.date.today().isoformat()
        running_ids = {bid for bid, task in self._tasks.items() if task and not task.done()}

        done_books = 0
        reading_books = 0
        pending_books = 0
        co_books = []
        slow_books = []
        enriched = []

        for b in books:
            bid = b["book_id"]
            done_cnt = int(b.get("done_count") or 0)
            total_cnt = int(b.get("readable_count") or b.get("chunk_count") or 0)
            is_done = (b.get("status") == "done") or (total_cnt > 0 and done_cnt >= total_cnt)
            is_running = bid in running_ids
            co_on = bool(b.get("co_read_enabled"))
            sched = b.get("schedule") or {}
            slow_on = bool(sched.get("enabled"))

            if is_done:
                done_books += 1
            elif is_running or done_cnt > 0:
                reading_books += 1
            else:
                pending_books += 1

            if co_on:
                co_books.append(b)
            if slow_on:
                slow_books.append(b)

            unit = b.get("unit") or "节"
            pct = 1.0 if is_done else (done_cnt / total_cnt if total_cnt > 0 else 0.0)
            pct = max(0.0, min(1.0, pct))

            if is_running:
                badge, badge_type = "在读", "warn"
            elif co_on:
                badge, badge_type = "共读", "accent"
            elif slow_on:
                badge, badge_type = "慢读", "ok"
            elif is_done:
                badge, badge_type = "已读", "muted"
            elif done_cnt > 0:
                badge, badge_type = "在读", "warn"
            else:
                badge, badge_type = "待读", "muted"

            author = str(b.get("author") or "").strip()
            style_name = str(b.get("resolved_style_name") or "").strip()
            meta = f"{author} · {style_name}" if (author and style_name) else (author or style_name)

            if co_on:
                prog_text = f"{done_cnt}/{total_cnt} {unit} · 共读至第 {int(b.get('co_read_chapter') or 0)} {unit}"
            elif slow_on:
                if sched.get("last_run_date") == today:
                    prog_text = f"{done_cnt}/{total_cnt} {unit} · 今日已读 {int(sched.get('today_done') or 0)} {unit}"
                else:
                    prog_text = f"{done_cnt}/{total_cnt} {unit} · 每日 {sched.get('time', '21:00')}"
            elif is_done:
                prog_text = "全书已读完 · 已生成总评档案" if b.get("has_overview") else f"全书已读完 · 共 {total_cnt} {unit}"
            else:
                prog_text = f"{done_cnt}/{total_cnt} {unit}" + (" · 已生成分章笔记" if done_cnt > 0 else " · 等待开始阅读")

            sort_key = (
                1 if is_running else 0,
                1 if co_on else 0,
                1 if slow_on else 0,
                1 if (not is_done and done_cnt > 0) else 0,
                1 if not is_done else 0,
                float(b.get("created_at") or 0),
            )
            raw_title = str(b.get("title") or "").strip()
            enriched.append((
                sort_key,
                {
                    "badge": badge,
                    "badge_type": badge_type,
                    "raw_title": raw_title,
                    "title": f"《{raw_title}》" if raw_title and not raw_title.startswith("《") else raw_title,
                    "meta": meta,
                    "progress_text": prog_text,
                    "pct": pct,
                },
            ))

        enriched.sort(key=lambda x: x[0], reverse=True)
        top_books = [item for _, item in enriched[:4]]

        if self.provider_id:
            model_label = self.provider_id
            model_sub = "已指定读书专用模型"
        else:
            default_lbl = await self._default_model_label()
            model_label = "跟随默认模型"
            model_sub = default_lbl or "可在网页书架随时切换"

        if co_books:
            first_co = co_books[0]
            co_unit = first_co.get("unit") or "章"
            co_title = str(first_co.get("title") or "")[:9]
            co_summary = f"{len(co_books)} 本开启"
            co_detail = f"《{co_title}》锁至第 {int(first_co.get('co_read_chapter') or 0)} {co_unit}" + (" 等" if len(co_books) > 1 else "")
        else:
            co_summary = "未开启"
            co_detail = "发 /共读 书名 章号 可开启"

        if slow_books:
            slow_summary = f"{len(slow_books)} 本进行中"
            slow_detail = f"安静时段 {self.quiet_hours}" if self.quiet_hours else f"定时 {slow_books[0]['schedule'].get('time', '21:00')}"
        else:
            slow_summary = "未开启"
            slow_detail = f"安静时段 {self.quiet_hours}" if self.quiet_hours else "网页书架中按书开启"

        return {
            "version": PLUGIN_VERSION,
            "date": datetime.date.today().strftime("%Y.%m.%d"),
            "auto_recall": self.auto_recall,
            "compact_inject": self.shelf_compact_inject,
            "quiet_hours": self.quiet_hours,
            "active_reading_count": len(running_ids),
            "model_label": model_label,
            "model_sub": model_sub,
            "counts": {
                "total": len(books),
                "done": done_books,
                "reading": reading_books,
                "pending": pending_books,
            },
            "co_read_summary": co_summary,
            "co_read_detail": co_detail,
            "slow_summary": slow_summary,
            "slow_detail": slow_detail,
            "books": top_books,
        }

    @filter.command("图文帮助")
    async def cmd_help(self, event: AstrMessageEvent, arg1: str = "", arg2: str = ""):
        """查看图文读书伴实时帮助卡片（可加：竖版 / 宽版 / 纸墨 / 书店 / 文字）"""
        if not self._can_access(event):
            return
        from .help_card import format_text_help, parse_help_args, render_help_card

        raw_parts = [str(arg1 or "").strip(), str(arg2 or "").strip()]
        try:
            full_msg = str(event.get_message_str() or "").strip()
            m_tail = re.search(r"图文帮助\s+(.+)$", full_msg)
            if m_tail:
                raw_parts.append(m_tail.group(1).strip())
        except Exception:  # noqa: BLE001
            pass
        raw_args = " ".join(p for p in raw_parts if p)

        default_theme = str(_cfg(self.config, "ui_theme", "现代书店") or "现代书店")
        text_only, theme, layout = parse_help_args(raw_args, default_theme=default_theme)
        snapshot = await self._build_help_snapshot(event)

        if text_only:
            yield event.plain_result(format_text_help(snapshot))
            return
        try:
            png_bytes = await asyncio.to_thread(
                render_help_card, snapshot, theme=theme, layout=layout
            )
            yield event.chain_result([Image.fromBytes(png_bytes)])
        except Exception as error:  # noqa: BLE001
            logger.warning("[图文读书伴] 渲染帮助卡片失败，自动降级为纯文本: %s", error)
            yield event.plain_result(format_text_help(snapshot))

    # ---------------- 模型工具 ----------------
    @filter.llm_tool(name="bookshelf_search")
    async def tool_search(self, event: AstrMessageEvent, query: str, book: str = "",
                          chapter_range: str = "", expand: bool = False):
        """在书中检索原文，可查人物、情节、对话、概念或公式（自动遵守共读防剧透限制）。

        Args:
            query(string): 原文中可能出现的人名、短语或术语，如海瑞、方鸿渐、回波损耗
            book(string): 可选的书名或作者名
            chapter_range(string): 可选的章号范围，如 1-20
            expand(bool): 可选，设为 true 时返回更长的原文上下文片段，适合细品文学描写
        """
        if not self._can_access(event):
            return self._deny_message()
        if not bool(_cfg(self.config, "allow_search_tool", True)):
            return "原文检索已关闭。"
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        recent_bid = self._get_recent_book(umo)
        matched = self._match_books(book)
        span = self._parse_chapter_range(chapter_range)
        want = self.max_hits
        take = min(40, want * 3) if span else want
        snippet_len = min(2000, self.snippet_chars * 2) if expand else self.snippet_chars
        if book.strip() and not matched:
            return "书架中没有匹配的书籍。"
        limits = self.store.spoiler_limits_map([m["book_id"] for m in matched] if matched else None)
        if matched:
            hits, blocked = self._search_books(query, matched, take, snippet_len, max_idx_by_book=limits)
        else:
            hits, blocked = self.store.search_with_meta(
                query,
                book_id=None,
                limit=take,
                snippet=snippet_len,
                max_idx_by_book=limits,
                preferred_book_id=recent_bid,
            )
        hits, dropped = self._annotate_hits(hits, span)
        hits = hits[:want]
        logger.info("[图文读书伴] bookshelf_search query=%r book=%r range=%r 匹配书=%s 命中=%s 范围滤掉=%s 防剧透隐藏=%s",
                    query, book, chapter_range, [m["title"] for m in matched], len(hits), dropped, blocked)
        if hits:
            if umo:
                dominant = (
                    len(matched) == 1
                    or len(hits) == 1
                    or hits[0]["book_id"] == hits[1]["book_id"]
                    or hits[0]["score"] >= hits[1]["score"] * 1.25
                )
                if dominant:
                    self._touch_recent_book(umo, hits[0]["book_id"])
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
        if blocked > 0:
            return (f"在当前的共读进度范围内没有找到「{query}」（后续未读章节已按防剧透规则隐藏）。"
                    f"请仅围绕当前进度内已知内容交流，不要剧透。")
        if span:
            book_row = matched[0] if matched else (self.store.list_books() or [None])[0]
            hint = self._reading_hint(book_row["book_id"]) if book_row else ""
            return (f"在「{chapter_range}」这个章节范围里没有检索到「{query}」（另外 {dropped} 条命中的片段"
                    f"落在范围外，已排除）。{hint} 可以放宽范围、换个词，或者不限定章节再查一次。")
        target = matched[0] if matched else (self.store.list_books() or [None])[0]
        if not target:
            return f"没有找到与「{query}」相关的内容，书架也是空的。"
        lim = limits.get(target["book_id"])
        rows = self.store.toc(target["book_id"], head=50, limit=40, max_idx=lim)
        scope = ("、".join(f"《{m['title']}》" for m in matched) if matched
                 else f"全部书（这次只列《{target['title']}》的目录）")
        lines = [f"这一次在{scope}里没有检索到「{query}」的片段。"
                 f"下面是可用章节开头，挑里面出现过的具体词再查一次："]
        lines += [
            f"第 {row['idx'] + 1} 块" + (f"（{row['title']}）" if row.get("title") else "") + f"：{row['head']}"
            for row in rows
        ]
        return "\n".join(lines)

    @filter.llm_tool(name="bookshelf_summary")
    async def tool_summary(self, event: AstrMessageEvent, book: str = "", index: int = 0, query: str = ""):
        """查看某本书的全书总评、章节目录、指定章节笔记，或按关键词检索自己写过的读书笔记与共读批注。

        Args:
            book(string): 书名或作者名关键词，不填则用最近在聊的书或跨书搜索笔记
            index(int): 第几块/章（从 1 开始）；填 0 时返回全书总评、目录与共读批注
            query(string): 可选关键词；填写时在自己写过的笔记和共读批注中搜索
        """
        if not self._can_access(event):
            return self._deny_message()

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        recent_bid = self._get_recent_book(umo)

        # 模式 1：按关键词检索自己写过的笔记与共读批注
        if str(query or "").strip():
            matched = self._match_books(book) if book.strip() else []
            if book.strip() and not matched:
                return "书架里没有这本书。"
            limits = self.store.spoiler_limits_map([m["book_id"] for m in matched] if matched else None)
            if matched:
                hits = []
                for m in matched:
                    hits.extend(self.store.search_notes(query, book_id=m["book_id"], limit=3, max_idx_by_book=limits))
                hits.sort(key=lambda x: -x["score"])
                hits = hits[:4]
            else:
                hits = self.store.search_notes(
                    query, book_id=None, limit=4, max_idx_by_book=limits, preferred_book_id=recent_bid
                )
            if not hits:
                return f"在允许查看的读书笔记与批注里没有找到与「{query}」相关的内容。可以用 bookshelf_search 查原文。"
            if umo and (len(matched) == 1 or len(hits) == 1 or hits[0]["book_id"] == hits[1]["book_id"]):
                self._touch_recent_book(umo, hits[0]["book_id"])
            out = []
            for h in hits:
                prefix = "【共读批注】" if h["kind"] == "shared" else "【读书笔记】"
                out.append(f"{prefix}《{h['title']}》{h['chapter']}：\n{h['text'][:500]}")
            return "\n\n---\n\n".join(out)

        # 定位书籍
        target = None
        if book.strip():
            matched = self._match_books(book)
            target = matched[0] if matched else None
        else:
            all_books = self.store.list_books()
            if recent_bid:
                target = next((b for b in all_books if b["book_id"] == recent_bid), None)
            if target is None:
                target = all_books[0] if all_books else None
        if not target:
            return "书架里没有这本书。"

        book_id, title = target["book_id"], target["title"]
        if umo:
            self._touch_recent_book(umo, book_id)
        unit = target.get("unit") or self.store.book_unit(book_id)
        lim = self.store.spoiler_max_idx(book_id)

        # 模式 2：查指定某一章完整笔记
        if index > 0:
            idx = index - 1
            if lim is not None and idx > lim:
                return f"《{title}》第 {index} {unit} 超出当前共读进度（≤ 第 {target.get('co_read_chapter', 0)} {unit}），已防剧透隐藏。"
            chunks = self.store.list_chunks(book_id, limit=1, offset=idx)
            for chunk in chunks:
                if chunk["idx"] == idx:
                    if chunk["status"] == "skipped":
                        return f"《{title}》第 {index} {unit}（{chunk.get('chapter_title') or '杂页'}）已跳过。"
                    if chunk["status"] != "done":
                        return f"《{title}》第 {index} {unit}还没读完（{chunk['status']}）。"
                    heading = chunk.get("chapter_title") or f"第 {index} {unit}"
                    parts = [f"《{title}》{heading} 的读书笔记：\n{chunk['summary']}"]
                    c_notes = self.store.list_shared_notes(book_id, chunk_idx=idx, max_idx=lim)
                    if c_notes:
                        parts.append("【本章共读批注】\n" + "\n".join(f"- {n['content']}" for n in c_notes[:5]))
                    return "\n\n".join(parts)
            return f"《{title}》没有第 {index} {unit}。"

        # 模式 3：index == 0 → 返回总评（若未防剧透锁定）+ 共读批注 + 精简章节目录
        lines = [
            f"《{title}》已读 {target['done_count']}/{target.get('readable_count') or target['chunk_count']} {unit}"
            + (f"（共读防剧透：仅展示 ≤ 第 {target.get('co_read_chapter', 0)} {unit}）" if target.get("co_read_enabled") else "")
        ]
        if self.store.is_user_finished_book(book_id):
            ov = self.store.get_overview(book_id) or {}
            if ov.get("overview"):
                lines.append("\n【全书总评】\n" + ov["overview"])
            if ov.get("characters"):
                chars_s = "；".join(f"{c['name']}（{c['desc']}）" if c.get("desc") else c["name"] for c in ov["characters"][:8])
                lines.append("【核心人物/概念】" + chars_s)
            if ov.get("quotes"):
                lines.append("【印象金句】\n" + "\n".join(f"- {q}" for q in ov["quotes"][:5]))
        elif target.get("co_read_enabled"):
            lines.append("（本书处于共读防剧透状态，全书总评已隐藏以防剧透结局）")

        shared = self.store.list_shared_notes(book_id, max_idx=lim)
        if shared:
            lines.append("\n【共读批注】")
            for n in shared[:6]:
                loc = f"第 {n['chunk_idx'] + 1} {unit}" if n["chunk_idx"] >= 0 else "全书"
                lines.append(f"- [{loc}] {n['content']}")

        toc_rows = self.store.toc(book_id, head=18, limit=60, max_idx=lim)
        if toc_rows:
            lines.append(f"\n【可查目录】（用 bookshelf_summary(book=\"{title}\", index=编号) 查单章笔记）")
            for row in toc_rows:
                st = "已读" if row["status"] == "done" else "未读"
                cname = row.get("title") or row.get("head") or f"第 {row['idx'] + 1} {unit}"
                lines.append(f"  {row['idx'] + 1}. {cname} [{st}]")
        return "\n".join(lines)

    @filter.llm_tool(name="bookshelf_note")
    async def tool_note(self, event: AstrMessageEvent, book: str, content: str, chapter: int = 0):
        """把你和用户聊文学时碰撞出的重要想法、共识或批注记录到对应书籍/章节下，方便日后重温。

        Args:
            book(string): 书名关键词
            content(string): 要记录的批注或共同讨论心得（简洁凝练）
            chapter(int): 可选，挂在第几章/块下（从 1 开始）；填 0 表示挂在全书下
        """
        if not self._can_access(event):
            return self._deny_message()
        matched = self._match_books(book)
        if not matched:
            return f"书架里没找到《{book}》，无法保存批注。"
        target = matched[0]
        idx = int(chapter) - 1 if int(chapter or 0) > 0 else -1
        try:
            saved = self.store.add_shared_note(target["book_id"], content, chunk_idx=idx, source="chat")
        except Exception as error:  # noqa: BLE001
            return f"保存共读批注失败：{error}"
        unit = target.get("unit") or "章"
        where = f"第 {idx + 1} {unit}" if idx >= 0 else "全书"
        logger.info("[图文读书伴] 新增共读批注：《%s》%s", target["title"], where)
        return f"已记录到《{target['title']}》（{where}）的共读批注中：{saved['content']}"

    @filter.llm_tool(name="bookshelf_list")
    async def tool_list(self, event: AstrMessageEvent):
        """列出书架里的所有书、加入时间、阅读进度与共读防剧透状态。"""
        if not self._can_access(event):
            return self._deny_message()
        books = self.store.list_books()
        if not books:
            return "书架是空的。"
        lines = []
        for b in books:
            unit = b.get("unit") or "段"
            co = f" · 共读≤第{b.get('co_read_chapter', 0)}{unit}" if b.get("co_read_enabled") else ""
            ov = " · 含总评" if b.get("has_overview") else ""
            lines.append(
                f"《{b['title']}》已读 {b['done_chars']}/{b.get('readable_chars') or b['total_chars']} 字，"
                f"{b.get('done_count', 0)}/{b.get('readable_count') or b['chunk_count']} {unit} · "
                f"{b['status']}{co}{ov} · {_stamp(b.get('created_at'))} 加入"
            )
        return "\n".join(lines)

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
        lim = self.store.spoiler_max_idx(target["book_id"])
        if lim is not None and row["idx"] > lim:
            return f"《{target['title']}》第 {page} 页超出当前共读进度，已防剧透隐藏。"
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
            (base + "/chunk_text", self.api_chunk_text, ["GET"]),
            (base + "/export", self.api_export, ["GET"]),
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
        reading_books = self._active_reading_books()
        return {"status": "ok", "data": {
            "books": books, "active_count": len(active),
            "archived_count": len(books) - len(active),
            "reading": next(iter(reading_books), ""), "reading_books": reading_books,
            "paused": not reading_books, "auto_read": self.auto_read,
            "shelf_limit": self.shelf_limit,
            "ui_theme": str(_cfg(self.config, "ui_theme", "现代书店") or "现代书店"),
            "styles": self.store.list_reading_styles(),
            "ui_prefs": self.store.get_ui_prefs()}}

    async def api_add(self):
        data = await self._payload()
        title = str(data.get("title") or "").strip()
        text = str(data.get("text") or "")
        author = str(data.get("author") or "").strip()
        reading_style = str(data.get("reading_style") or "auto").strip()
        if not self.store.is_valid_style(reading_style):
            reading_style = "auto"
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
                    return self.store.add_chapters(title, author, chapters, (data["format"], content), reading_style=reading_style)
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
                            return self.store.add_pages(title, author, pages, reading_style=reading_style)

                book_id = await asyncio.to_thread(import_pdf)
            except Exception as error:
                return {"status": "error", "message": f"PDF 导入失败：{error}"}
        elif data.get("format") in ("md", "markdown"):
            book_id = self.store.add_chapters(title, author, markdown_sections(text, self.chunk_size), reading_style=reading_style)
        else:
            book_id = self.store.add_chapters(title, author, plain_sections(text, self.chunk_size), reading_style=reading_style)
        book = self.store.get_book(book_id)
        if book:
            book["unit"] = self.store.book_unit(book_id)
        logger.info("[图文读书伴] 添加《%s》%s 字 / %s %s", title, book["total_chars"], book["chunk_count"], book.get("unit", "段"))
        result = {"status": "ok", "data": book}
        series = [item for item in similar if item["reason"] == "同系列"]
        if series:
            names = "、".join(f"《{item['title']}》" for item in series[:3])
            result["note"] = f"{names} 与这本是同一系列的不同卷，已按同系列处理，不当作重名。"
        near = [item for item in similar if item["reason"] in ("包含", "相似")]
        if near:
            names = "、".join(f"《{item['title']}》({item['reason']} {int(item['ratio'] * 100)}%)"
                              for item in near[:3])
            result["warning"] = f"注意：书架里有名字很像的书：{names}，模型可能分不清，建议改名。"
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
                logger.info("[图文读书伴] 重载《%s》完成：可读 %s %s，待读 %s %s（格式=%s）",
                            book.get("title", book_id), count, unit, pending, unit, fmt or "书架已存内容")
                return {"status": "ok", "message": f"重载完成，共 {count} {unit}可读（保留 {count - pending} {unit}已读）"}
            except Exception as error:
                logger.warning("[图文读书伴] 重载失败 book=%s: %s", book_id, error)
                return {"status": "error", "message": f"重载失败：{error}"}
            finally:
                self._reloading.discard(book_id)
        if action == "start":
            ok, message = await self.start_reading(book_id)
            return {"status": "ok" if ok else "error", "message": message}
        if action == "pause":
            _ok, message = self.pause_reading(book_id or None)
            return {"status": "ok", "message": message}
        if action == "step":
            ok, message = self.start_one(book_id)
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
            return {"status": "ok",
                    "message": ("已归档，这本书不再进入对话和检索" if archived else "已解除归档，重新可检索")}
        if action == "set_style":
            try:
                style, resolved = self.store.set_reading_style(book_id, data.get("reading_style"))
            except Exception as error:
                return {"status": "error", "message": str(error)}
            st_obj = self.store.get_reading_style(style) if style != "auto" else None
            label = "自动识别" if style == "auto" else (st_obj["name"] if st_obj else STYLE_LABELS.get(style, style))
            return {"status": "ok", "message": f"阅读风格已切换为「{label}」",
                    "data": {"reading_style": style, "resolved_style": resolved}}
        if action == "save_style":
            try:
                saved = self.store.save_reading_style(
                    style_id=data.get("style_id") or "",
                    name=data.get("name") or "",
                    prompt=data.get("prompt") or "",
                )
            except Exception as error:
                return {"status": "error", "message": str(error)}
            is_new = not bool(str(data.get("style_id") or "").strip())
            return {
                "status": "ok",
                "message": f"已{'新建' if is_new else '保存'}阅读风格「{saved['name']}」",
                "data": {"style": saved, "styles": self.store.list_reading_styles()},
            }
        if action == "reset_style":
            try:
                saved = self.store.reset_reading_style(data.get("style_id") or "")
            except Exception as error:
                return {"status": "error", "message": str(error)}
            return {
                "status": "ok",
                "message": f"已将「{saved['name']}」恢复为默认提示词",
                "data": {"style": saved, "styles": self.store.list_reading_styles()},
            }
        if action == "delete_style":
            try:
                self.store.delete_reading_style(data.get("style_id") or "")
            except Exception as error:
                return {"status": "error", "message": str(error)}
            return {
                "status": "ok",
                "message": "已删除自定义风格（原绑定该风格的书籍已自动回退为自动识别）",
                "data": {"styles": self.store.list_reading_styles()},
            }
        if action == "save_ui_pref":
            try:
                prefs = self.store.save_ui_pref(data.get("key"), data.get("value"))
            except Exception as error:
                return {"status": "error", "message": str(error)}
            return {"status": "ok", "data": {"ui_prefs": prefs}}
        if action == "set_co_read":
            try:
                enabled, chapter = self.store.set_co_read(
                    book_id, bool(data.get("enabled")),
                    None if data.get("chapter") is None else int(data.get("chapter")),
                )
            except Exception as error:
                return {"status": "error", "message": str(error)}
            unit = self.store.book_unit(book_id)
            msg = f"已开启共读防剧透（你的进度 ≤ 第 {chapter} {unit}）" if enabled else "已切回全读畅聊模式"
            return {"status": "ok", "message": msg, "data": {"co_read_enabled": enabled, "co_read_chapter": chapter}}
        if action == "set_schedule":
            try:
                sched = self.store.set_schedule(book_id, data.get("schedule") or {})
            except Exception as error:
                return {"status": "error", "message": str(error)}
            msg = f"慢读计划已开启（每日 {sched['time']}）" if sched.get("enabled") else "慢读计划已关闭"
            return {"status": "ok", "message": msg, "data": {"schedule": sched}}
        if action == "set_chunk_skipped":
            try:
                st = self.store.set_chunk_skipped(book_id, int(data.get("idx")), bool(data.get("skipped")))
            except Exception as error:
                return {"status": "error", "message": str(error)}
            return {"status": "ok", "message": "已折叠跳过" if st == "skipped" else "已恢复为可读章节", "data": {"status": st}}
        if action == "skip_junk":
            n = self.store.auto_skip_junk_chunks(book_id, include_done=True)
            return {"status": "ok", "message": f"已折叠跳过 {n} 个杂页" if n else "未发现需要跳过的杂页", "data": {"skipped": n}}
        if action == "generate_overview":
            ok, result = await self.generate_overview(book_id)
            if not ok:
                return {"status": "error", "message": str(result)}
            return {"status": "ok", "message": "全书总评已更新", "data": {"overview": result}}
        if action == "add_note":
            try:
                note = self.store.add_shared_note(
                    book_id, data.get("content"), chunk_idx=data.get("chunk_idx", -1), source="panel"
                )
            except Exception as error:
                return {"status": "error", "message": str(error)}
            return {"status": "ok", "message": "已添加共读批注", "data": {"note": note}}
        if action == "delete_note":
            ok = self.store.delete_shared_note(data.get("note_id"))
            return {"status": "ok" if ok else "error", "message": "已删除批注" if ok else "批注不存在"}
        return {"status": "error", "message": "未知操作"}

    async def api_chunks(self):
        from astrbot.api.web import request
        book_id = str((request.query or {}).get("book_id") or "")
        if not book_id:
            return {"status": "error", "message": "缺少 book_id"}
        limit = int((request.query or {}).get("limit") or 2000)
        chunks = self.store.list_chunks(book_id, limit=limit)
        listed = [b for b in self.store.list_books(include_archived=True) if b["book_id"] == book_id]
        book = listed[0] if listed else (self.store.get_book(book_id) or {})
        if book:
            book["unit"] = self.store.book_unit(book_id)
            resolved = self.store.resolve_book_style(book_id)
            st_obj = self.store.get_reading_style(resolved)
            book["resolved_style"] = resolved
            book["resolved_style_name"] = st_obj["name"] if st_obj else STYLE_LABELS.get(resolved, resolved)
            book["junk_candidates"] = self.store.count_junk_candidates(book_id)
            book["overview_data"] = self.store.get_overview(book_id)
            book["overview_busy"] = book_id in self._overview_tasks
        shared_notes = self.store.list_shared_notes(book_id)
        return {"status": "ok", "data": {"book": book, "chunks": chunks, "shared_notes": shared_notes}}

    async def api_chunk_text(self):
        from astrbot.api.web import request
        q = request.query or {}
        book_id = str(q.get("book_id") or "")
        try:
            idx = int(q.get("idx"))
        except (TypeError, ValueError):
            return {"status": "error", "message": "缺少有效 idx"}
        if not book_id:
            return {"status": "error", "message": "缺少 book_id"}
        text = self.store.chunk_text(book_id, idx)
        if not text:
            return {"status": "error", "message": "未找到该章正文"}
        label, _done = self.store.source(book_id, idx)
        return {"status": "ok", "data": {"idx": idx, "title": label, "text": text, "chars": len(text)}}

    async def api_export(self):
        from astrbot.api.web import request
        book_id = str((request.query or {}).get("book_id") or "")
        if not book_id:
            return {"status": "error", "message": "缺少 book_id"}
        try:
            filename, markdown = self.store.export_book_markdown(book_id)
        except Exception as error:
            return {"status": "error", "message": str(error)}
        return {"status": "ok", "data": {"filename": filename, "markdown": markdown}}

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

    # ---------- 配置读写 ----------
    async def api_cfg_get(self):
        return {
            "status": "ok",
            "data": {
                "config": dict(self.config),
                "providers": self._list_llm_providers(),
                "default_model": await self._default_model_label(),
            },
        }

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
        if self._sched_task:
            tasks.append(self._sched_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.store.close()
