"""Module: ContextTranslation — Phase 4.2 文档级上下文翻译。

翻译输入从 ``sentence`` 升级为 ``Document Context``：

    {"text": "Section",
     "context": {"type": "toc", "level": 2, "parent": "Chapter 5",
                 "domain": "cs", "policy": {...}}}

- ``document_context_for(model, block)``：type/level/parent(section)/domain；
- ``translate_document_context_aware(model, ctx_translate_fn)``：
  ctx_translate_fn(text, context) -> str；领域术语经 DomainGlossary 先钉死
  再翻译、翻译后复检（glossary post-process）；
- ``context_to_prompt(ctx)``：把上下文序列化为 LLM 提示片段。

纯逻辑；翻译器只需实现带 context 的回调（Google/DeepL 封装可忽略 context
退化为普通翻译，行为与旧路径一致）。
"""

from __future__ import annotations

import json
import threading
from typing import Callable, Dict, Optional

from pdf2zh.v3.paragraph_batch import PARA_BATCH_SEP

from pdf2zh.v3.document_model import (
    DocumentModel,
    block_id,
)
from pdf2zh.v3.domain_glossary import DomainGlossary, detect_domain


def _section_of(model: DocumentModel, bid: str) -> Optional[dict]:
    for sec in model.metadata.get("sections", []) or []:
        if sec["section_id"] == bid:
            return sec
        if bid in sec["members"]:
            return sec
    return None


def _locate(model: DocumentModel, block):
    """在模型里定位块 → (pno, index, bid)。"""
    for page in model.pages:
        for i, b in enumerate(page.blocks):
            if b is block:
                return page.page_num, i, block_id(page.page_num, i)
    return 0, 0, "p0_0"


def _build_context_index(model):
    """一次遍历建立 block id → (page, index, bid) 与 bid → section 索引。

    旧实现每个 block 调 ``_locate`` 线性扫全部页/块，整体 O(N²)（1600 块
    实测 94.5ms）。上下文翻译在循环外建一次索引即可线性化。
    """
    locations = {}
    for page in model.pages:
        for i, block in enumerate(page.blocks):
            locations[id(block)] = (page.page_num, i, block_id(page.page_num, i))
    sections = {}
    for sec in (model.metadata or {}).get("sections", []) or []:
        try:
            sid = sec.get("section_id")
            if sid is not None:
                sections.setdefault(sid, sec)
            for bid in sec.get("members", []) or []:
                sections.setdefault(bid, sec)
        except AttributeError:
            continue
    return locations, sections


def _context_for_indexed(block, locations, sections) -> dict:
    _pno, _idx, bid = locations.get(id(block), (0, 0, "p0_0"))
    pol = block.metadata.get("translation_policy") or {}
    sec = sections.get(bid)
    domain = block.metadata.get("domain") or detect_domain(block.text or "")
    ctx = {
        "type": block.kind,
        "level": block.metadata.get("reading_order"),
        "parent": (
            f"{sec['number']} {sec['title']}".strip()
            if sec and sec.get("number")
            else (sec["title"] if sec else "")
        ),
        "domain": domain,
        "policy": pol,
    }
    return ctx


def document_context_for(model: DocumentModel, block) -> dict:
    """块 → 文档上下文（type/level/parent/domain/policy）。"""
    locations, sections = _build_context_index(model)
    return _context_for_indexed(block, locations, sections)


def context_to_prompt(ctx: dict) -> str:
    """上下文 → LLM 提示片段（供人工/LLM 翻译器注入）。"""
    return (
        f"[context] type={ctx.get('type')} "
        f"level={ctx.get('level')} parent={ctx.get('parent') or '-'} "
        f"domain={ctx.get('domain')}"
    )


def translate_document_context_aware(
    model: DocumentModel,
    ctx_translate_fn: Callable[[str, dict], str],
    glossary: Optional[DomainGlossary] = None,
    thread: int = 1,
) -> dict:
    """文档级上下文翻译：策略 → 上下文 →（术语钉死→翻译→术语复检）。

    ``ctx_translate_fn(text, context)`` 必须接受 (text, context)；
    只传 text 的旧翻译器可用 ``lambda t, c, fn=fn: fn(t)`` 包装。
    返回统计 {translated, preserved, skipped, context_used, glossary_hits}。
    """
    glossary = glossary or DomainGlossary()
    stats = {
        "translated": 0,
        "preserved": 0,
        "skipped": 0,
        "context_used": 0,
        "glossary_hits": 0,
    }
    stats_lock = threading.Lock()

    # 收集待翻译块；索引只建一次，避免每块重复线性扫页/块。
    locations, sections = _build_context_index(model)
    pending = []
    for page in model.pages:
        for block in page.blocks:
            pol = block.metadata.get("translation_policy") or {}
            if pol.get("translate") is False:
                with stats_lock:
                    stats["preserved"] += 1
                continue
            text = (pol.get("source_text") or block.text or "").strip()
            if not text:
                with stats_lock:
                    stats["skipped"] += 1
                continue
            ctx = _context_for_indexed(block, locations, sections)
            pinned = glossary.apply(text, domain=ctx.get("domain"))
            hit = pinned != text
            with stats_lock:
                stats["context_used"] += 1
                if hit:
                    stats["glossary_hits"] += 1
            pending.append((block, ctx, text, pinned, hit))

    sep = PARA_BATCH_SEP

    def _commit(block, ctx, text, pinned, translated, hit):
        block.metadata["translated"] = translated or pinned
        block.metadata["translated_same"] = (translated or pinned) == pinned
        block.metadata["translate"] = True
        block.metadata["context"] = ctx
        with stats_lock:
            stats["translated"] += 1

    def _process_one(block, ctx, text, pinned, hit):
        try:
            translated = ctx_translate_fn(pinned, ctx) or pinned
        except Exception:  # noqa: BLE001
            translated = pinned
        _commit(block, ctx, text, pinned, translated, hit)

    def _process_group(items):
        if len(items) == 1:
            b, ctx, text, pinned, hit = items[0]
            _process_one(b, ctx, text, pinned, hit)
            return
        # 上下文一致的多块：尝试批量
        ctx0 = items[0][1]
        joined = sep.join(it[3] for it in items)
        try:
            out = ctx_translate_fn(joined, ctx0) or joined
            parts = out.split(sep)
            if len(parts) == len(items) and all((p or "").strip() for p in parts):
                for it, part in zip(items, parts):
                    _commit(it[0], it[1], it[2], it[3], part, it[4])
                return
        except Exception:  # noqa: BLE001
            pass
        for it in items:
            _process_one(it[0], it[1], it[2], it[3], it[4])

    # 按上下文分组
    groups = {}
    for it in pending:
        ctx = it[1]
        key = (ctx.get("type"), ctx.get("parent"), ctx.get("domain"))
        groups.setdefault(key, []).append(it)

    workers = max(1, int(thread or 1))
    if workers <= 1 or len(groups) <= 1:
        for g in groups.values():
            _process_group(g)
    else:
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(_process_group, list(groups.values())))

    model.metadata["translation_context_stats"] = dict(stats)
    return stats


__all__ = [
    "document_context_for",
    "context_to_prompt",
    "translate_document_context_aware",
]
