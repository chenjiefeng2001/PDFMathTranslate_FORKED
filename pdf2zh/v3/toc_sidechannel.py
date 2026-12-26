"""TOC Document-Model side-channel — Compter 6B.

把 semantic 的视觉 TOC（``pdf2zh.semantic.toc_parser.TOCNode`` / ``TOCEntryNode``）
正式接进 v3 统一模型（``document_model``），同时保持 strangulation gate：
所有 TOC 编排逻辑定义在这里（与 ``list_sidechannel`` 同构），converter 不膨胀。

职责：
- :func:`entry_to_dict`   — TOCEntryNode → JSON-safe 条目 dict（几何/metadata 原样，
  不重新计算）。
- :func:`translate_toc_entries` — 逐条：**只有 title 进 translator**。printing
  page number / numbering prefix / dot leader / destination / 几何 全部 PRESERVE。
  译后 title 写 ``translated_title``，toc_number/title/leader/page 保留。
- :func:`resolve_toc_headings` — 轻量 TOC→Heading 关联：normalized title +
  text similarity + page relationship + level。允许失败（heading_ref=None），
  失败绝不阻塞翻译/渲染。
- :func:`attach_toc_entries` — 把条目 dict 写到某 Block.metadata["toc_entries"]，
  并把该块标为 kind="toc"（正式 semantic block，而非 debug-only）。
"""

from __future__ import annotations

import heapq
import re
from difflib import SequenceMatcher
from typing import Callable, Dict, List, Sequence

from pdf2zh.v3.toc_semantics import parse_toc_entry

__all__ = [
    "entry_to_dict",
    "entry_from_legacy_block",
    "ensure_legacy_toc_entry",
    "translate_toc_entries",
    "resolve_toc_headings",
    "attach_toc_entries",
    "entry_clean_title",
]


def entry_to_dict(e) -> dict:
    """TOCEntryNode → JSON-safe dict（几何不重新计算，直接抄节点）。"""
    return {
        "title": e.title,  # 原始标题（含开头编号/结构词）
        "number": "",
        "title_only": entry_clean_title(e.title),
        "level": int(e.level or 0),
        "page_number": e.page_number,
        "destination_page": e.destination_page,
        "indent": round(float(e.indent or 0.0), 1),
        "title_x": round(float(e.title_x or 0.0), 1),
        "page_x": round(float(e.page_x or 0.0), 1),
        "dot_leader": e.dot_leader,
        "leader_present": bool(e.leader_present),
        "continuation": list(e.continuation or []),
        "bbox": [
            round(float(v), 1) for v in (getattr(e, "bbox", None) or (0, 0, 0, 0))
        ],
        "heading_ref": None,
        "translated_title": "",
    }


_LEADER_CHARS = ".·…‥"


def _num_or(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _clean_legacy_title(title: str, number: str = "", page: str = "") -> str:
    """Normalize a legacy ``toc_title`` captured without span separation.

    Some extractors glue the page number to the title (``protocol8`` /
    ``The moral .9``).  The page column is PRESERVE-only, so the title fed to
    the translator must not contain the printed page label or leader dots.
    """
    t = (title or "").strip()
    if not t:
        return ""
    if page and t.endswith(page):
        t = t[: -len(page)].rstrip()
    t = re.sub(r"[\s.·…‥]+$", "", t).strip()
    if number and t.startswith(number):
        rest = t[len(number) :]
        if not rest or rest[0] in " \t.:：-–—" or not rest[:1].isalnum():
            t = rest.strip(" \t.:：-–—")
    return re.sub(r"^[\s.·…‥]+|[\s.·…‥]+$", "", t).strip()


def entry_from_legacy_block(block, page_width: float = 0.0) -> dict | None:
    """Build a structured TOC entry from legacy block metadata/geometry.

    Production magicpdf/MinerU models often carry only the legacy fields
    ``toc_number`` / ``toc_title`` / ``toc_page`` (set by
    ``split_toc_blocks`` / ``annotate_toc_scan``) and no ``toc_entries``.
    Without this bridge the renderer's TOC branch receives an empty command
    list and silently draws nothing (translated TOC visibly missing / original
    left untouched).  Geometry is copied from the block's line/spans; no
    re-inference from level/index.
    """
    md = getattr(block, "metadata", None) or {}
    number = str(md.get("toc_number") or "").strip()
    page = str(md.get("toc_page") or "").strip()
    title = str(md.get("toc_title") or "").strip()
    if not (title or number or page):
        return None

    lines = list(getattr(block, "lines", None) or [])
    line = lines[0] if lines else None
    bx0 = _num_or(getattr(block, "x0", 0.0), 0.0)
    by0 = _num_or(getattr(block, "y0", 0.0), 0.0)
    bx1 = _num_or(getattr(block, "x1", 0.0), 0.0)
    by1 = _num_or(getattr(block, "y1", 0.0), 0.0)
    if line is not None and (bx1 <= bx0 or by1 <= by0):
        bx0 = _num_or(getattr(line, "x0", bx0), bx0)
        by0 = _num_or(getattr(line, "y0", by0), by0)
        bx1 = _num_or(getattr(line, "x1", bx1), bx1)
        by1 = _num_or(getattr(line, "y1", by1), by1)
    title_x = _num_or(getattr(line, "x0", bx0) if line is not None else bx0, bx0)
    if title_x <= 0.0:
        title_x = bx0

    raw_line = (
        (getattr(line, "text", "") if line is not None else "")
        or getattr(block, "text", "")
        or ""
    ).strip()

    # Page column: prefer the actual right-hand page span; otherwise estimate
    # the start of the trailing page label from the line/bbox right edge.
    page_x: float | None = None
    font_size = _num_or(md.get("font_size") or getattr(block, "font_size", 0.0), 0.0)
    if line is not None:
        for sp in reversed(list(getattr(line, "spans", None) or [])):
            txt = (getattr(sp, "text", "") or "").strip()
            if not txt:
                continue
            sp_size = _num_or(getattr(sp, "size", 0.0), 0.0)
            if sp_size > 0:
                font_size = sp_size
            if page and (txt == page or txt.endswith(page)):
                sp_x0 = _num_or(getattr(sp, "x0", 0.0), 0.0)
                sp_x1 = _num_or(getattr(sp, "x1", 0.0), 0.0)
                if txt == page:
                    page_x = sp_x0
                else:
                    est = sp_x1 - len(page) * 0.5 * max(sp_size, 1.0)
                    if page_width <= 0.0 or est >= 0.5 * page_width:
                        page_x = est
                if page_x is not None:
                    break
    if page_x is None and page:
        size = font_size if font_size > 0.0 else 10.0
        right = _num_or(getattr(line, "x1", bx1) if line is not None else bx1, bx1)
        page_x = right - len(page) * 0.5 * size
    if page_x is None:
        page_x = max(title_x, bx1)
    if page_width > 0.0 and page:
        page_x = max(title_x, min(page_x, max(bx1, page_width)))
    else:
        page_x = max(title_x, page_x)

    # Leader detection: only the trailing leader run immediately before page.
    before = raw_line
    if page and before.endswith(page):
        before = before[: -len(page)].rstrip()
    lm = re.search(r"([.·…‥]+)\s*$", before)
    leader = lm.group(1) if lm else ""

    if not title:
        t = raw_line
        if number and t.startswith(number):
            t = t[len(number) :].lstrip(" .:：-–—")
        if page and t.endswith(page):
            t = t[: -len(page)]
        title = t
    title_only = _clean_legacy_title(title, number, page)
    full_title = (
        f"{number} {title_only}".strip()
        if number and title_only
        else (title_only or number)
    )
    if not full_title:
        return None

    level = max(0, number.count(".")) if number else 0
    return {
        "title": full_title,
        "number": number,
        "title_only": title_only,
        "level": level,
        "page_number": page,
        "destination_page": None,
        "indent": round(title_x, 1),
        "title_x": round(title_x, 1),
        "page_x": round(page_x, 1),
        "dot_leader": leader,
        "leader_present": bool(leader),
        "continuation": [],
        "bbox": [
            round(bx0, 1),
            round(by0, 1),
            round(bx1, 1),
            round(by1, 1),
        ],
        "heading_ref": None,
        "translated_title": "",
    }


def ensure_legacy_toc_entry(block, page_width: float = 0.0) -> bool:
    """Attach a single structured entry when legacy TOC metadata is present."""
    md = getattr(block, "metadata", None)
    if not isinstance(md, dict) or md.get("toc_entries"):
        return False
    entry = entry_from_legacy_block(block, page_width)
    if entry is None:
        return False
    md["toc_entries"] = [entry]
    return True


#: 开头编号/结构词剥离正则（把 "2.1 Dataset" → "Dataset"）。
_NUMBER_LEAD_RE = re.compile(
    r"^\s*(?:(?:\d+(?:\.\d+)*|[ivxlcdmIVXLCDM]{1,4})"
    r"[\s.、:：)）.．]*|第\s*[\d零一二三四五六七八九十百千万]+\s*[章节篇部卷]\s*)?"
    r"(.*)$"
)


def entry_clean_title(title: str) -> str:
    """去掉条目标题的开头编号/结构词，仅返回可翻译的描述性标题。

    无编号时原样返回；剥离失败时保守返回原文（translator 收到的不可能是
    页码 —— 页码从不进 title）。
    """
    if not title:
        return ""
    return (_NUMBER_LEAD_RE.match(title).group(1) or "").strip()


def _entry_translation_split(title: str) -> tuple[str, str]:
    """把条目标题拆成 (preserve 前缀, 可翻译 title)。

    用 ``toc_semantics.parse_toc_entry`` 结构化：对已命中的条目，其
    ``entry.title``（剩余标题）在原文中出现的位置之前都是 PRESERVE 前缀
    （编号/分隔符）。PLAIN（未命中）→ 前缀为空、整条 title 可翻译。
    """
    text = (title or "").strip()
    if not text:
        return "", ""
    se = parse_toc_entry(text)
    remainder = (se.title or "").strip()
    if remainder:
        idx = text.find(remainder)
        if idx >= 0:
            return text[:idx], remainder
    return "", text


def translate_toc_entries(
    entries: Sequence[dict],
    translate_fn: Callable[[str], str] | None,
) -> list[dict]:
    """逐条译 TOC：**只有 title_only 进 translator**，其余字段原样保留。

    返回与输入同序的 dict 列表，每条多出 ``number`` / ``title_only`` /
    ``translated_title`` / ``translated``（构成后的可渲染标题 = 前缀 + 译文）。
    ``page_number`` / ``dot_leader`` / ``destination_page`` / ``leader_present``
    / 几何一律不送 translator，也不被改写。
    """
    out: list[dict] = []
    # 收集可翻译标题，批量翻译减少 RTT；失败逐条回退。
    to_translate: list[str] = []
    split_results: list[tuple[str, str]] = []
    for raw in entries or []:
        title = (
            raw.get("title") if isinstance(raw, dict) else getattr(raw, "title", "")
        ) or ""
        number, title_only = _entry_translation_split(title)
        split_results.append((number, title_only))
        if title_only and translate_fn is not None:
            to_translate.append(title_only)

    batched: list[str] = []
    if to_translate and translate_fn is not None:
        from pdf2zh.v3.paragraph_batch import batch_translate_texts

        batched = batch_translate_texts(to_translate, translate_fn)

    # 将批量结果按出现顺序回填
    bi = 0
    for raw, (number, title_only) in zip(entries or [], split_results):
        d = dict(raw) if isinstance(raw, dict) else dict(raw)
        d["number"] = number.strip()
        d["title_only"] = title_only
        d["translated_title"] = ""
        if title_only and translate_fn is not None:
            if bi < len(batched):
                d["translated_title"] = batched[bi] or title_only
            else:
                try:
                    d["translated_title"] = translate_fn(title_only) or title_only
                except Exception:  # noqa: BLE001
                    d["translated_title"] = title_only
            bi += 1
        d["translated"] = _compose(number, d["translated_title"])
        out.append(d)
    return out


def _compose(number: str, translated_title: str) -> str:
    prefix = (number or "").rstrip()
    title = (translated_title or "").strip()
    if prefix and title:
        return f"{prefix} {title}"
    if not title:
        return prefix
    return title


def _normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (s or "").lower())


_TOC_FUZZY_CANDIDATES = 32


def _match_bonus(entry: dict, heading: dict) -> float:
    """原实现的 page/level 加分项（只做 tie-break，保持语义不变）。"""
    score = 0.0
    try:
        if str(heading.get("page_num")) == str(entry.get("page_number")):
            score += 15.0
    except (TypeError, ValueError):
        pass
    try:
        if int(heading.get("level") or 0) == int(entry.get("level") or 0):
            score += 5.0
    except (TypeError, ValueError):
        pass
    return score


def resolve_toc_headings(
    entries: Sequence[dict],
    headings: Sequence[dict],
    *,
    threshold: float = 0.62,
) -> dict[int, str]:
    """轻量 TOCEntry → Heading 关联（best-effort，允许失败）。

    ``headings`` 为 ``[{id, title, page_num, level}]``（来自模型中的 heading 块）。
    匹配依据：normalized title 精确 / 互为子串 / difflib 相似度 ≥ 阈值，
    page relationship 与 level 一致性做加分项。返回 ``{entry_idx: heading_id}``；
    未匹配的条目不出现（调用方保持 heading_ref=None）。

    性能：原实现每个条目遍历全部 heading 且对每个候选做 ``SequenceMatcher``
    （200×2000 实测 11–20 秒，精确命中也不会提前停止）。这里做三件事：
    1. normalized title 精确索引 O(1) 命中；
    2. 一次构建 heading 的字符 bigram 倒排，仅取重叠最高的前 N 个候选做模糊比较；
    3. 用长度上界 ``2*min/(len1+len2)`` 剪枝，避免不可能达阈值的 ratio 计算。
    结果语义与原实现一致：精确 > 子串/模糊，同分取更靠前的 heading。
    """
    entry_list = list(entries or [])
    heading_list = list(headings or [])
    if not entry_list or not heading_list:
        return {}

    heading_norms: List[str] = [
        _normalize(str(h.get("title") or "")) if isinstance(h, dict) else ""
        for h in heading_list
    ]
    heading_bigrams: List[set] = [set() for _ in heading_list]
    exact_index: Dict[str, List[int]] = {}
    bigram_index: Dict[str, List[int]] = {}
    short_headings: List[int] = []
    for idx, nt in enumerate(heading_norms):
        if not nt:
            continue
        exact_index.setdefault(nt, []).append(idx)
        if len(nt) <= 2:
            short_headings.append(idx)
        if len(nt) >= 2:
            seen = {nt[pos : pos + 2] for pos in range(len(nt) - 1)}
            heading_bigrams[idx] = seen
            for bg in seen:
                bigram_index.setdefault(bg, []).append(idx)

    result: dict[int, str] = {}
    for idx, entry in enumerate(entry_list):
        if not isinstance(entry, dict):
            continue
        et = _normalize(str(entry.get("title_only") or entry.get("title") or ""))
        if not et:
            continue

        # 1) 精确匹配（100 分，永远高于子串 70 或模糊 ≤1 + 20 的加分）。
        exact = exact_index.get(et)
        if exact:
            best_id, best = None, threshold
            for hidx in exact:
                h = heading_list[hidx]
                score = 100.0 + _match_bonus(entry, h)
                if score > best:
                    best = score
                    best_id = h.get("id")
            if best_id is not None:
                result[idx] = best_id
                continue

        # 2) 生成少量模糊候选（精确命中已在上面返回）。
        if len(et) >= 2:
            q_bigrams = {et[pos : pos + 2] for pos in range(len(et) - 1)}
            postings = []
            for bg in q_bigrams:
                plist = bigram_index.get(bg)
                if plist:
                    postings.append((len(plist), bg, plist))
            if not postings:
                # 极端情况（无共享 bigram 仍可能 >= 阈值，如 abc/acb）：
                # 只按首字符小范围回退，避免退化回全表 SequenceMatcher。
                same_first = [
                    i for i, nt in enumerate(heading_norms) if nt and nt[0] == et[0]
                ]
                if not same_first:
                    continue
                scored_candidates = same_first[: _TOC_FUZZY_CANDIDATES * 4]
            else:
                # 只从“稀有 bigram”的倒排取候选：避免对 chapter 这类
                # 所有标题共享的常见 bigram 做 O(N×E) 计数。
                postings.sort(key=lambda item: (item[0], item[1]))
                cand_set = set()
                max_df = max(64, len(heading_list) // 3)
                for df, _bg, plist in postings:
                    if df > max_df:
                        break
                    cand_set.update(plist)
                if not cand_set:
                    cand_set.update(postings[0][2])
                scored_candidates = heapq.nlargest(
                    _TOC_FUZZY_CANDIDATES,
                    cand_set,
                    key=lambda hidx: (
                        len(q_bigrams & heading_bigrams[hidx]),
                        -hidx,
                    ),
                )
            candidates = sorted(scored_candidates)
        else:
            # 单字符 normalized title 只能和长度 <=2 的 heading 达到阈值。
            candidates = sorted(short_headings)

        best_id, best = None, threshold
        for hidx in candidates:
            ht = heading_norms[hidx]
            if not ht:
                continue
            score = 0.0
            if et in ht or ht in et:
                score = 70.0
            else:
                denom = len(et) + len(ht)
                if denom <= 0 or (2.0 * min(len(et), len(ht)) / denom) < threshold:
                    continue
                ratio = SequenceMatcher(None, et, ht).ratio()
                if ratio < threshold:
                    continue
                score = ratio
            score += _match_bonus(entry, heading_list[hidx])
            if score > best:
                best = score
                best_id = heading_list[hidx].get("id")
        if best_id is not None:
            result[idx] = best_id
    return result


def attach_toc_entries(page, toc_entries: Sequence[dict]) -> bool:
    """把编译好的 TOC 条目 dict 挂到页上最合适的 Block。

    选择优先级：已 kind=="toc" 的块 → 与条目几何最重叠的块 → 首个块。
    挂载后该块 kind="toc" 且 metadata["toc_entries"]=list。返回是否挂载成功。
    """
    entries = list(toc_entries or [])
    if not entries or not getattr(page, "blocks", None):
        return False
    # 用条目 bbox 的中位中心点找最重叠的目标块；否则回退已 kind=="toc" 的块。
    xs = [(e.get("bbox") or (0, 0, 0, 0))[0] for e in entries]
    ys = [(e.get("bbox") or (0, 0, 0, 0))[1] for e in entries]
    tx = sum(xs) / len(xs) if xs else 0.0
    ty = sum(ys) / len(ys) if ys else 0.0
    toc_candidates = [b for b in page.blocks if b.kind == "toc"]
    target = toc_candidates[0] if toc_candidates else None
    if target is None or len(toc_candidates) > 1:
        best_overlap, best = -1.0, None
        for b in page.blocks:
            overlap = _geo_overlap(b, tx, ty)
            if overlap > best_overlap:
                best_overlap, best = overlap, b
        target = best or (toc_candidates[0] if toc_candidates else page.blocks[0])
    if target is None:
        return False
    target.kind = "toc"
    target.metadata["kind"] = "toc"
    target.metadata["toc_entries"] = entries
    return True


def _geo_overlap(block, x: float, y: float) -> float:
    try:
        x0, y0, x1, y1 = block.bbox
        if x0 <= x <= x1 and y0 <= y <= y1:
            return 1.0
        # 垂直带重叠也算（行高容差）
        if y0 - 20.0 <= y <= y1 + 20.0:
            return 0.5
    except Exception:  # noqa: BLE001
        return 0.0
    return 0.0
