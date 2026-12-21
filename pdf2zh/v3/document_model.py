"""Module: DocumentModel — 文档统一模型（V11：多页树 + Relations + 图桥接）。

``canonical_page`` 给出单页树（Page → Block → Line → Span → Glyph）。
本模块把它升级为**整份文档的唯一模型**：

    DocumentModel
     ├── pages[]          （PageModel 树）
     ├── relations[]      （FOLLOWS 阅读序 / TOC_CHILD_OF 层级 / CAPTION_OF）
     └── metadata         （page_order / 统计 / 标注摘要）

所有后续 Pass（TOC / Formula / Role / Translation / Render）只写各节点的
``metadata``，不再各自重新解析页面。模型是唯一数据源；需要与既有 v3
生态对接时，``to_graph`` 把它投影为 ``DocumentGraph``（节点 = Block，
边 = Relations），再经 ``view_as_ir`` 得到序列化视图 —— **不新增第二套 IR**。

    LTChar 流
       │
       ▼
    build_document_model  （逐页：结构恢复 + 标注 Pass）
       │
       ├── to_dict()              JSON 可序列化（诊断/落盘）
       ├── annotate_*             TOC/公式/角色/翻译/渲染 只写 metadata
       └── to_graph()  →  DocumentGraph  →  view_as_ir（既有生态）
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

#: 非空白字符。用于估 LaTeX 在文本里的占比。
NONSPACE = re.compile(r"\S")

log = logging.getLogger(__name__)


# ── 7I-1 termination / diagnostic checkpoint ────────────────────────────
# 默认关闭：只有 logging DEBUG 级启用时才计时。纯诊断 instrument，不改任何
# 行为/输出。用于定位 build_document_model 对复杂 PDF 的 First Non-\
# Terminating Stage（F2 这类缺陷的对应物）：逐页逐 stage 记录 elapsed，
# 卡住时最后一条 checkpoint 正是非终止点。
def _checkpoint(ctx, page, stage) -> None:
    if not log.isEnabledFor(logging.DEBUG):
        return
    t = time.monotonic()
    last = ctx.get("last_ts")
    dt = (t - last) if last is not None else 0.0
    ctx["last_ts"] = t
    ctx.setdefault("count", 0)
    ctx["count"] += 1
    block_cnt = len(getattr(page, "blocks", []) or [])
    log.debug(
        "dm[%s] stage=%s blocks=%s elapsed_since_prev=%.3f cumulative=%.3f",
        ctx.get("label", "?"),
        stage,
        block_cnt,
        dt,
        t - ctx["t0"],
    )


class _TimerBox(dict):
    """同 dict 的 checkpoint 上下文，附加 t0 原点和 label。"""

    def __init__(self, label: str):
        super().__init__()
        self["label"] = label
        self["t0"] = time.monotonic()


# Relations（与 v3.graph.EdgeType 对齐的子集）
REL_FOLLOWS = "follows"
REL_TOC_CHILD_OF = "contains"
REL_CAPTION_OF = "caption_of"

# kind → v3 NodeType 映射（to_graph 用）
_KIND_TO_NODE_TYPE = {
    "toc": "toc_entry",
    "heading": "heading",
    "caption": "caption",
    "footnote": "footnote",
    "formula": "formula",
    "citation": "citation",
    "header": "header",
    "footer": "footer",
    "paragraph": "paragraph",
}


def block_id(page_num: int, index: int) -> str:
    return f"p{page_num}_{index}"


@dataclass
class Relation:
    type: str = REL_FOLLOWS
    source: str = ""
    target: str = ""

    def to_dict(self) -> dict:
        return {"type": self.type, "source": self.source, "target": self.target}


@dataclass
class DocumentModel:
    pages: List[object] = field(default_factory=list)
    relations: List[Relation] = field(default_factory=list)
    metadata: Dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "pages": [p.to_dict() for p in self.pages],
            "relations": [r.to_dict() for r in self.relations],
            "metadata": dict(self.metadata),
            "stats": self.stats(),
        }

    def stats(self) -> dict:
        glyphs = sum(p.stats().get("glyphs", 0) for p in self.pages)
        return {
            "pages": len(self.pages),
            "blocks": sum(len(p.blocks) for p in self.pages),
            "glyphs": glyphs,
            "relations": len(self.relations),
            "page_order": self.metadata.get("page_order", []),
        }

    # ── 追加页 + 页内 Relations ──────────────────────────────────────

    def add_page(self, page_model) -> None:
        """追加一页；重建页内/页间 Relations 与 page_order。"""
        self.pages.append(page_model)
        self._rebuild_page_relations(page_model)
        order = sorted(p.page_num for p in self.pages)
        self.metadata["page_order"] = order

    def _rebuild_page_relations(self, page_model) -> None:
        pno = page_model.page_num
        blocks = page_model.blocks
        # 1) 阅读序：FOLLOWS 链
        for i in range(1, len(blocks)):
            self.relations.append(
                Relation(REL_FOLLOWS, block_id(pno, i - 1), block_id(pno, i))
            )
        # 2) TOC 层级：按块 metadata.toc_number 前缀包含
        toc = [
            (i, b)
            for i, b in enumerate(blocks)
            if b.metadata.get("kind") == "toc" and b.metadata.get("toc_number")
        ]
        for i, (idx, b) in enumerate(toc):
            parent = None
            for j in range(i - 1, -1, -1):
                pnum = toc[j][1].metadata["toc_number"]
                if _number_prefix(pnum, b.metadata["toc_number"]):
                    parent = toc[j][0]
                    break
            if parent is not None:
                self.relations.append(
                    Relation(
                        REL_TOC_CHILD_OF, block_id(pno, idx), block_id(pno, parent)
                    )
                )
        # 3) 题注 → 宿主（同页最近的 figure/table 块，best-effort）
        for idx, b in enumerate(blocks):
            if b.metadata.get("role") != "caption" and b.kind != "caption":
                continue
            host = None
            for j in range(idx - 1, -1, -1):
                if blocks[j].kind in ("figure", "table") or blocks[j].metadata.get(
                    "role"
                ) in ("figure", "table"):
                    host = j
                    break
            if host is not None:
                self.relations.append(
                    Relation(REL_CAPTION_OF, block_id(pno, idx), block_id(pno, host))
                )

    # ── 投影到既有 v3 生态 ───────────────────────────────────────────

    def to_graph(self):
        """把模型投影为 DocumentGraph（Block → DocumentNode，Relation → Edge）。

        供既有 Processor / IR 视图（view_as_ir）消费 —— 唯一数据源，不复制。
        """
        from pdf2zh.v3.graph import DocumentGraph, DocumentNode, Edge, EdgeType

        g = DocumentGraph()
        index_of: Dict[tuple, int] = {}
        for page in self.pages:
            pno = page.page_num
            for i, b in enumerate(page.blocks):
                nid = block_id(pno, i)
                index_of[(pno, i)] = nid
                ntype = (
                    _KIND_TO_NODE_TYPE.get(b.kind, "paragraph")
                    if b.kind != "paragraph"
                    else (
                        "paragraph"
                        if not b.metadata.get("role")
                        else _KIND_TO_NODE_TYPE.get(b.metadata["role"], "paragraph")
                    )
                )
                g.add_node(
                    DocumentNode(
                        id=nid,
                        node_type=ntype,
                        bbox=b.bbox,
                        text=b.text,
                        page_num=pno,
                        font_size=_node_font_size(b),
                        metadata=dict(b.metadata),
                    )
                )
        edge_map = {
            REL_FOLLOWS: EdgeType.FOLLOWS,
            REL_TOC_CHILD_OF: EdgeType.CONTAINS,
            REL_CAPTION_OF: EdgeType.CAPTION_OF,
        }
        # Phase 4.1 语义边：belongs_to → CONTAINS，mentions → REFERENCE
        from pdf2zh.v3.semantic_graph import REL_BELONGS_TO, REL_MENTIONS

        edge_map.update(
            {
                REL_BELONGS_TO: EdgeType.CONTAINS,
                REL_MENTIONS: EdgeType.REFERENCE,
            }
        )
        for r in self.relations:
            etype = edge_map.get(r.type)
            if etype is None:
                continue
            g.add_edge(Edge(r.source, r.target, etype))
        return g


def _number_prefix(a: str, b: str) -> bool:
    """a 是否为 b 的编号前缀（5.2 是 5.2.1 的前缀）。"""
    sa, sb = a.split("."), b.split(".")
    return len(sa) < len(sb) and sb[: len(sa)] == sa


def _node_font_size(block) -> float:
    """消费 Font Resolution 结果（major-font），无则回退原 font_size。

    Layout/Render 取块字号时统一走这里，避免混入大字 span 把整块抬高
    （font_size=max 的级联根因之一）。
    """
    md = block.metadata or {}
    resolved = md.get("font_size")
    if isinstance(resolved, (int, float)) and resolved > 0:
        return round(float(resolved), 2)
    return round(float(block.font_size or 0.0), 2) or 12.0


def _build_flow_payload(block) -> dict:
    """Commit 7E-1: plain paragraph block → FlowText LayoutResult payload.

    Only ``paragraph`` blocks (mapped to ``flow`` kind) come through here; code /
    List / TOC / preserve blocks keep their own render paths.  Geometry and font
    size are copied verbatim from the block; layout fitting is done by
    ``lay_out`` (never re-judged downstream).  Any failure returns a
    ``layout_ok=False`` dict so the renderer falls back to a legacy path
    observably.
    """
    try:
        from pdf2zh.v3.flow_sidechannel import build_block_flow_payload

        return build_block_flow_payload(block)
    except Exception:  # noqa: BLE001 -- side-channel failure never blocks
        return {
            "kind": "flow",
            "commands": [],
            "lines": [],
            "line_widths": [],
            "overflow": False,
            "policy": "wrap",
            "font_size": _node_font_size(block),
            "layout_ok": False,
        }


class _NodeProxy:
    """BlockModel → analyzer._RuleParagraphAdapter 所需的最小节点视图。"""

    def __init__(self, block):
        self.text = block.text or ""
        self.bbox = block.bbox
        self.font_size = block.font_size
        self.metadata = block.metadata


# ── 标注 Pass（文档级，只写 metadata） ───────────────────────────────────


def annotate_roles(page, classifier=None) -> int:
    """Role Pass：块级角色（heading/caption/formula/footnote/toc/citation…）。

    复用 structure.StructureClassifier 规则流（与 analyzer 融合同源），
    结果写 ``Block.kind``（映射角色）与 ``metadata.role/role_confidence``。
    返回标角色块数。
    """
    try:
        from pdf2zh.v3.analyzer import _RuleParagraphAdapter
        from pdf2zh.v3.structure import StructureClassifier
    except Exception:  # noqa: BLE001
        return 0
    classifier = classifier or StructureClassifier()
    body_size = _estimate_body_size(page)
    type_map = {
        "heading": "heading",
        "caption": "caption",
        "footnote": "footnote",
        "formula": "formula",
        "citation": "citation",
        "toc_entry": "toc",
        "header": "header",
        "footer": "footer",
        # 7H-2C：语义策略层角色 → kind（CODE 等 PRESERVE 类别在模型层定型，
        # 桥接同源，使 forensic/build_document_model 主路径也保护代码）。
        "code": "code",
        "command": "command",
        "filename": "filename",
        "identifier": "identifier",
    }
    hits = 0
    for block in page.blocks:
        if block.kind != "paragraph" or not (block.text or "").strip():
            continue
        # P2 守卫：LaTeX 主导的块是**公式**，不是标题。
        #
        # 实测 mp2e page 36 的因果链（doc/7p2_locate_formula.py 可复现）：
        #   1. MinerU 把行间公式塞进某个 **span 的 content**（block 级 text 里没有，
        #      两者不一致 —— 只扫 block text 会漏掉这一层）；
        #   2. 该 span 的框高 16.0pt，明显高于同页正文的 9~11pt；
        #   3. 字号校准把这个框高如实映射成 15.95pt（**这一步是对的**，源 PDF 确实
        #      有这一档，是公式本身比正文高）；
        #   4. ``apply_layout_splits`` 把这一行单独拆成块；
        #   5. ``StructureClassifier`` 见字号远大于正文 → 判成 ``heading``。
        # 于是公式冒充标题被送去翻译，再被当成标题塞回 16pt 的框里：P1 只能把它缩到
        # 5.58pt 才放下。根因在第 5 步，不在渲染。
        if _is_latex_dominated(block.text):
            block.kind = "formula"
            block.metadata["kind"] = "formula"
            block.metadata["role"] = "formula"
            block.metadata["role_confidence"] = 1.0
            block.metadata["latex"] = block.text
            block.metadata["latex_source"] = "mineru_span_content"
            hits += 1
            continue
        try:
            classified = classifier.classify_paragraph(
                _RuleParagraphAdapter(_NodeProxy(block)),
                page=None,
                body_font_size=body_size,
            )
        except Exception:  # noqa: BLE001
            continue
        role = classified.role
        conf = classified.confidence
        block.metadata["role"] = role.value
        block.metadata["role_confidence"] = round(conf, 4)
        mapped = type_map.get(role.value)
        if mapped is not None and conf >= 0.65:
            block.kind = mapped
            block.metadata["kind"] = mapped
            hits += 1
    return hits


#: 行内即成形的 LaTeX 结构。
#:
#: 刻意用**显式白名单**而不是 ``\\[a-zA-Z]+``。后者会把 ``\n``（转义换行，mineru
#: 输出里很常见）、``\t``、``\r`` 也当成 LaTeX 命令 —— 于是"公式区域"从一个 ``\n``
#: 一路跨到块尾，正文块的存在一个反斜杠就被整段吞掉（实测某块 174 个非空白字符里
#: 有 6 个在 ``\prime``、其余 129 个在 ``\n`` 之后，尾段占比算成 0.78，整段正文被判
#: 成公式、整段不翻译）。命令白名单里每个都 ≥3 个字母，天然排除单字母转义。
_LATEX_STRUCTURE = re.compile(
    r"\\(?:begin|end|frac|dfrac|tfrac|sqrt|sum|prod|int|lim|left|right|cdot|times"
    r"|leq|geq|neq|approx|infty|partial|nabla|alpha|beta|gamma|delta|epsilon|theta"
    r"|lambda|sigma|omega|mu|pi|rho|tau|phi|psi|ldots|cdots|binom|overline|underline"
    r"|hat|vec|mathbb|mathbf|mathrm|operatorname|log|ln|exp|sin|cos|tan|max|min"
    r"|cup|cap|subset|supset|rightarrow|leftarrow|Rightarrow|bullet|prime)\b"
)
#: 判定"公式主导"用：LaTeX 源码里高频、而**_running prose 里几乎不会出现**的字符。
#:
#: 真正的信号不是"首末标记之间有多大" —— 实测某正文块里有**两处** ``\prime``（一前一后），
#: 于是"从第一个标记到最后一个标记"的区域横跨整段 174 字符的散文，占比算成 0.78，整段
#: 被误判成公式。跨度这个指标只对"一段连续公式"有效，对"散落着行内公式的散文"完全失效。
#:
#: 可靠信号是**字符构成**：公式 OCR 的输出是 ``C a c h e M i s s = \frac { N ^ { \bullet } }
#: { N + 1 0 }`` —— 逐字符用空格隔开、满是花括号/反斜杠/上下标/数字。散文不会长这样。
#:
#: 实测两个真实样本正好落在两侧（mp2e page 36，doc/7p2_locate_formula.py 可复现）：
#: - 公式块：公式区字符密度 **≈0.45** → 判为公式；
#: - 夹两个 ``M ^ { \prime }`` 的正文块：**≈0.03** → 判为正文。
_LATEX_FORMULA_CHARS = re.compile(r"[{}\\^_=+\-*/0-9]")
#: **带花括号参数的** LaTeX 命令（``\frac{..}{..}`` / ``\begin{..}`` / ``\sqrt{..}`` …）。
#:
#: 这是必要的**结构**信号，用来把两种"都含反斜杠、字符密度都不低"的情况分开：
#: - ``\frac{a}{b}`` —— 命令带参数，是公式源码；
#: - ``M ^ { \prime }`` —— 命令**没有**参数，它只是某个字母的上标，整个区域只有 7 个
#:   非空白字符，纯靠密度判必然误判（实测 0.29 > 0.25，被错判成公式，整段正文不翻译）。
_LATEX_BRACED = re.compile(
    r"\\(?:begin|end|frac|dfrac|tfrac|sqrt|binom|overline|underline|hat|vec"
    r"|mathbb|mathbf|mathrm|operatorname|left|right|lim|max|min|log|ln|exp"
    r"|sin|cos|tan)\s*\{"
)
#: 公式区里 :data:`_LATEX_FORMULA_CHARS` 的占比门槛。0.25 是两个真实样本（0.45 / 0.03）
#: 之间的宽裕中位。
_LATEX_DOMINANCE = 0.25


def _is_latex_dominated(text: str, threshold: float = _LATEX_DOMINANCE) -> bool:
    """这段文本是不是「一段连续的 LaTeX 源码」？

    两个**同时**成立的条件：

    1. **结构**：公式区里有带花括号参数的 LaTeX 命令（:data:`_LATEX_BRACED`）；
    2. **密度**：公式区里 :data:`_LATEX_FORMULA_CHARS` 占非空白字符 ≥ 门槛。

    两个都不能省：只看反斜杠会把行内上标误伤成公式（整段正文不翻译）；只看密度会把
    ``M ^ { \\prime }`` 这种 7 字符的小尾巴算成"高密度公式"；只看结构会把散落着行内公式
    的长散文算成公式（实测某块首末标记横跨 174 字符散文）。

    Args:
        text: 块文本。
        threshold: 公式区字符密度的占比门槛。
    """
    if not text or "\\" not in text:
        return False
    marks = list(_LATEX_STRUCTURE.finditer(text))
    if not marks:
        return False
    start = text.rfind("\\", 0, marks[0].start() + 1)
    if start < 0:
        start = marks[0].start()
    # 区域右端取「最后一个标记」与「最后一个 ``}``」中更靠后的：``\frac{a}{b}`` 这种，
    # 公式本体在命令名**之后**（``{a}{b}``），只看命令名的长度会漏判。
    end = max(marks[-1].end(), text.rfind("}") + 1)
    region = text[start:end]
    if _LATEX_BRACED.search(region) is None:
        return False
    dense = len(NONSPACE.findall(region))
    if dense <= 0:
        return False
    return len(_LATEX_FORMULA_CHARS.findall(region)) / dense >= threshold


def _estimate_body_size(page) -> float:
    sizes = [b.font_size for b in page.blocks if b.font_size and (b.text or "").strip()]
    if not sizes:
        return 12.0
    sizes.sort()
    return sizes[len(sizes) // 2]


def annotate_translation(page, translations: Dict[str, str]) -> int:
    """Translation Pass：把译后文本写进 Block.metadata.translated。

    ``translations`` 为 {block_id 或 "p{page}_{i}": translated}。
    返回标注块数。
    """
    hits = 0
    for i, block in enumerate(page.blocks):
        nid = block_id(page.page_num, i)
        t = (translations or {}).get(nid) or (translations or {}).get(str(i))
        if t is None:
            continue
        block.metadata["translated"] = t
        block.metadata["translated_same"] = t == (block.text or "")
        hits += 1
    return hits


def annotate_render(page) -> int:
    """Render Pass：按 kind/role 给出渲染路径（Renderer 只读 Document）。

    路径与 render_advisor 一致：toc/header/footer → overlay；
    figure/image/table/formula → preserve_float；其余 → translate_refit。
    返回标注块数。
    """
    overlay = {"toc", "header", "footer"}
    preserve = {
        "figure",
        "image",
        "table",
        "formula",
        "formula_inline",
        "code",
        "command",
        "filename",
        "identifier",
    }
    hits = 0
    for block in page.blocks:
        kind = block.kind
        if kind in overlay:
            path = "overlay"
        elif kind in preserve:
            path = "preserve_float"
        else:
            path = "translate_refit"
        block.metadata["render_path"] = path
        hits += 1
    return hits


# ── 构建入口 ─────────────────────────────────────────────────────────────


def build_document_model(
    ltpages: Sequence,
    annotate_toc_entries: Optional[Dict[int, Sequence[dict]]] = None,
    classifier=None,
) -> DocumentModel:
    """从 LTChar 流构建文档统一模型（逐页：结构恢复 + 全部标注 Pass）。

    - 每页：build_page_model（树）→ annotate_roles / annotate_formulas /
      annotate_style / annotate_toc_scan / annotate_render；
    - 可选 ``annotate_toc_entries``（{page_num: toc_dump 条目}）做 gate
      记录匹配标注（legacy 检测成功路径）；
    - 页级 Relations（FOLLOWS / TOC_CHILD_OF / CAPTION_OF）自动重建。
    """
    from pdf2zh.v3.canonical_page import (
        annotate_formulas,
        annotate_style,
        annotate_toc,
        annotate_toc_scan,
        apply_layout_splits,
        build_page_model,
    )

    model = DocumentModel()
    _t = _TimerBox("build_document_model")
    for ltpage in ltpages or []:
        pno = getattr(ltpage, "pageid", 0)
        _checkpoint(_t, None, f"page:{pno}:enter")
        try:
            page = build_page_model(ltpage, page_num=pno)
        except Exception as e:  # noqa: BLE001
            log.debug("document_model: page %s failed: %s", pno, e)
            continue
        _checkpoint(_t, page, "build_page_model")
        # Lv3/Lv4：Font Resolution + 对齐标注 → Lv2 段内拆块（标题并入正文
        # 的排版级联修复）。先于 Role 标注，使角色判定在拆分后的块上进行。
        try:
            annotate_style(page)
            apply_layout_splits(page)
        except Exception as e:  # noqa: BLE001
            log.debug("document_model: layout passes page %s failed: %s", pno, e)
        _checkpoint(_t, page, "style+splits")
        annotate_roles(page, classifier=classifier)
        _checkpoint(_t, page, "roles")
        annotate_formulas(page)
        _checkpoint(_t, page, "formulas")
        try:
            from pdf2zh.v3.toc_analyzer import split_toc_blocks

            split_toc_blocks(page)
        except Exception as e:  # noqa: BLE001
            log.debug("document_model: split_toc_blocks page %s failed: %s", pno, e)
        _checkpoint(_t, page, "split_toc")
        annotate_toc_scan(page)
        _checkpoint(_t, page, "toc_scan")
        for entry in (annotate_toc_entries or {}).get(pno, []) or []:
            annotate_toc(page, [entry])
        _checkpoint(_t, page, "toc_entries")
        annotate_render(page)
        _checkpoint(_t, page, "render")
        model.add_page(page)
    return model


# ── 模型消费：Translation / Render Plan / TOC 记录 ───────────────────────


_KEEP_KINDS = frozenset(
    {
        "formula",
        "figure",
        "image",
        "table",
        "code",
        "command",
        "filename",
        "identifier",
        "header",
        "footer",
    }
)


def _heading_candidates(model) -> list[dict]:
    """模型内所有 heading 块（kind=="heading" 或 role=="heading")作为关联池。"""
    heads: list[dict] = []
    for page in model.pages:
        pno = page.page_num
        for i, b in enumerate(page.blocks):
            if b.kind == "heading" or b.metadata.get("role") == "heading":
                heads.append(
                    {
                        "id": block_id(pno, i),
                        "title": b.text,
                        "page_num": pno,
                        "level": int(b.metadata.get("level", 0) or 0),
                    }
                )
    return heads


def _translate_workers(thread: int = 0) -> int:
    """翻译并发度（``thread`` 显式值 > ``PDF2ZH_PARAGRAPH_BATCH_THREADS`` > 4）。

    刻意复用 :func:`pdf2zh.v3.paragraph_batch._translate_threads` 的同一个环境变量：
    两条引擎路径（legacy / magicpdf）共用一个旋钮，而不是各认一个。
    """
    if thread and thread > 0:
        return max(1, int(thread))
    from pdf2zh.v3.paragraph_batch import _translate_threads

    return max(1, _translate_threads())


def translate_document(
    model: DocumentModel,
    translate_fn,
    lang_out: str = "zh-CN",
    thread: int = 0,
    cache_get: Optional[Callable[[str], Optional[str]]] = None,
    cache_set: Optional[Callable[[str, str, str], None]] = None,
) -> dict:
    """Translation Pass：按翻译策略（TranslationPolicyPass 产出）翻译。

    - policy.translate=False（formula/figure/table/code/header/footer…）
      → 原样保留；
    - policy.partial（toc：仅描述标题；caption：保留编号）→ 只翻
      ``source_text``；
    - 无策略时按 kind 兜底。``translate_fn(text) -> str`` 缺省恒等。
    返回统计 {translated, preserved, skipped, toc_translated}。

    ``thread`` > 1 时按块并发（7P1）
    --------------------------------
    实测（``doc/7p0_real_load_report.md`` §4）：``--thread 4`` 在本函数上**完全无效**。
    服务串行延迟 9.7s/块、585 块跑了 5280s = 9.0s/块，有效并发 1.07×；4 线程本应
    ~24 分钟。原因是这里原本是纯串行 for 循环，而线程池在
    :mod:`pdf2zh.v3.paragraph_batch` 里、只被 legacy ``converter.py`` 引用。

    并发粒度是**块**，不是 unit 内部：
    - 每个块的 unit 只写自己的 ``block.metadata``，块间无写冲突；
    - unit 内部对 ``translate_fn`` 的调用次数是数据决定的（list 逐 item、toc 逐
      entry、flow 一次），按调用并发需要预知序列，会把「失败回退原文」的语义搞坏；
    - ``_heading_candidates(model)`` 只读，不受影响。

    因此语义与串行版**逐字一致**：统计按块序累加（不是按完成序），异常仍由 unit
    内部吞掉并回落原文。``translate_fn`` 自身必须线程安全 —— 翻译缓存自带锁，
    而 :func:`pdf2zh.magicpdf_cli` 里的计数器用锁保护。
    """
    stats = {"translated": 0, "preserved": 0, "skipped": 0, "toc_translated": 0}

    workers = _translate_workers(thread)
    # 并发路径下把 translate_fn 包一层动态打包：多个块的请求合并成一次调用。
    # 静态打包（``paragraph_batch.batch_translate_paragraphs``）只服务 legacy
    # ``converter.py``；本函数是 magicpdf / GUI 的必经之路，此前一直是"一块一"
    # 请求"，请求次数直接就是被限流的 RPM。只在 workers>1 时包 —— 串行时无从
    # 攒批，包上去只会凭空多出攒批窗口的延迟。
    if workers > 1 and len(model.pages) > 0:
        from pdf2zh.v3.paragraph_batch import (
            _batch_chars_budget,
            _batch_enabled,
            make_batching_translate_fn,
        )

        if _batch_enabled():
            translate_fn = make_batching_translate_fn(
                translate_fn,
                max_chars=_batch_chars_budget(),
                cache_get=cache_get,
                cache_set=cache_set,
            )

    # 先按文档序收集待译块：并发只作用于 translate_fn，块的遍历与统计仍是串行的。
    work: List[Tuple[Any, int, Any]] = []
    for page in model.pages:
        for i, block in enumerate(page.blocks):
            if (block.text or "").strip():
                work.append((page, i, block))

    if workers > 1 and len(work) > 1:
        import concurrent.futures

        from pdf2zh.v3.render_payload import block_translation_unit as _unit

        def _unit_for(item):
            _page, _i, blk = item
            try:
                return _unit(blk, translate_fn, model=model)
            except Exception:  # noqa: BLE001 -- 单元失败按 flow 回落，绝不中断整篇
                log.debug("translation unit failed under concurrency", exc_info=True)
                return None

        # ``ex.map`` 保序：返回列表与 ``work`` 同序。这是刻意的 —— 按完成序
        # 收集会让每个块拿到别人的 unit（见测试
        # test_toc_heavy_statistics_survive_concurrency）。
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            units = list(ex.map(_unit_for, work))
    else:
        units = None

    cursor = 0
    for page in model.pages:
        for i, block in enumerate(page.blocks):
            text = (block.text or "").strip()
            if not text:
                stats["skipped"] += 1
                continue
            # Commit 7A：统一 TranslationUnit 分派（preserve/list/toc/flow）。
            # 所有结构化载荷（list_items / toc_entries / toc_commands）由
            # block_translation_unit 编译并写回 metadata，行为与旧特判等价。
            #
            # 并发路径下 unit 已在上一步算好（``work`` 与本循环同序，``cursor``
            # 逐块推进）；串行路径（workers<=1 或只有一块）就地计算。
            if units is not None:
                unit = units[cursor]
                cursor += 1
                if unit is None:
                    # 单元异常已回落：按 flow 处理，translated 用原文。
                    block.metadata["translated"] = text
                    block.metadata["translated_same"] = True
                    block.metadata["translate"] = False
                    stats["skipped"] += 1
                    continue
            else:
                from pdf2zh.v3.render_payload import block_translation_unit

                unit = block_translation_unit(block, translate_fn, model=model)
            kind = unit["kind"]
            if kind == "skip":
                stats["skipped"] += 1
                continue
            block.metadata["translated"] = unit["translated"]
            block.metadata["translated_same"] = unit["translated_same"]
            block.metadata["translate"] = unit["translate"]
            payload = unit.get("payload") or {}
            if kind == "list":
                block.metadata["list_items"] = payload
                stats["translated"] += 1
            elif kind == "toc":
                block.metadata["toc_entries"] = payload.get("entries") or []
                block.metadata["toc_commands"] = {
                    "commands": payload.get("commands") or [],
                    "translated_calls": [],
                }
                stats["translated"] += 1
                stats["toc_translated"] += 1
            elif kind == "preserve":
                stats["preserved"] += 1
            else:  # flow
                stats["translated"] += 1
                if block.kind == "toc":
                    stats["toc_translated"] += 1
    model.metadata["translation_stats"] = dict(stats)
    return stats


def render_plan_from_model(model: DocumentModel, trace=None) -> List[dict]:
    """Render Plan：为每个 Block 给出渲染决策（Renderer 只读 Document）。

    每块输出 {block_id, page, kind, text, translated, render_path,
    src_box, dst_box, font_size}。dst_box 初始等于源 bbox（后续由
    RenderTakeover 的 shift/block 决策修正）。纯数据，无 I/O。

    ``trace``（可选）：FlightRecorder —— 每块发射 ``plan.flow`` 事件，携带
    语义化坐标（v3 y-up，y1=box_top）与已定版布局载荷（recovery / lines /
    overflow），供 trace_rules 消费（MECH-4 教训：数值必须声明 meaning）。
    """
    plan: List[dict] = []
    for page in model.pages:
        pno = page.page_num
        for i, block in enumerate(page.blocks):
            # Commit 7A：统一 render_payload（显式 kind + commands + entries），
            # 渲染端按 kind 分派；旧字段（list_items/toc_*）保留兼容。
            from pdf2zh.v3.render_payload import build_render_payload

            # 统一 payload kind：paragraph → flow（与 TranslationUnit 分派对齐）；
            # 语义 kind（list/toc/preserve…）原样透传。
            _kind = block.kind
            if _kind == "paragraph":
                _kind = "flow"
            # ``translate=False`` 有两种来路：parse 时的保留 kind（code/公式/表格…），
            # 以及翻译失败/回退为原文的 flow 块。两者语义相同：原样保留，不做拟合。
            # 少了这条，fallback 英文块会带着 CJK 估算走 translate_refit 被当成
            # 「已译文」重排 —— mp2e p46 的 Helvetica 叠印正是这么来的。
            _preserve = block.metadata.get("translate") is False
            unit = {
                "kind": ("preserve" if _preserve else _kind),
                "payload": (
                    block.metadata.get("list_items")
                    if block.kind == "list"
                    else (
                        {
                            "entries": block.metadata.get("toc_entries") or [],
                            "commands": (block.metadata.get("toc_commands") or {}).get(
                                "commands"
                            )
                            or [],
                        }
                        if block.kind == "toc"
                        else (
                            None
                            if _preserve
                            else (
                                _build_flow_payload(block) if _kind == "flow" else None
                            )
                        )
                    )
                ),
            }
            # 对齐 fixup_render_plan 的保留判据（render_path == preserve_float）：
            # 只把本来要走 translate_refit 的块收过来，overlay/preserve_float 不动。
            render_path = block.metadata.get("render_path", "translate_refit")
            if _preserve and render_path == "translate_refit":
                render_path = "preserve_float"
            bid = block_id(pno, i)
            entry = {
                "block_id": bid,
                "page": pno,
                "kind": block.kind,
                "text": block.text,
                "translated": block.metadata.get("translated", block.text),
                "render_path": render_path,
                "src_box": [round(v, 2) for v in block.bbox],
                "dst_box": [round(v, 2) for v in block.bbox],
                "font_size": _node_font_size(block),
                "render_payload": build_render_payload(unit),
                "list_items": block.metadata.get("list_items"),
                "toc_entries": block.metadata.get("toc_entries"),
                "toc_commands": block.metadata.get("toc_commands"),
            }
            plan.append(entry)
            if trace is not None and getattr(trace, "enabled", False):
                # FlightRecorder：plan 层事件。y 语义显式声明 —— v3 y-up 的
                # dst_box.y1 是 box_top（MECH-4 的运行时不变量输入）。
                rp = entry.get("render_payload") or {}
                trace.emit(
                    "plan.flow",
                    trace.ctx(pno, bid, "plan"),
                    {
                        "kind": entry["kind"],
                        "text": (entry.get("text") or "")[:200],
                        "translated": (entry.get("translated") or "")[:200],
                        "render_path": entry.get("render_path"),
                        "src_box": entry.get("src_box"),
                        "dst_box": entry.get("dst_box"),
                        "font_size": entry.get("font_size"),
                        "overflow": rp.get("overflow"),
                        "layout_ok": rp.get("layout_ok"),
                        "policy": rp.get("policy"),
                        "lines": list(rp.get("lines") or [])[:20],
                        "recovery": rp.get("recovery") or {},
                        "commands": [
                            {
                                "x": c.get("x"),
                                "y": c.get("y"),
                                "y_meaning": "box_top",
                                "font_size": c.get("font_size"),
                                "text": (c.get("text") or "")[:80],
                                "is_last": c.get("is_last"),
                                "overflow": c.get("overflow"),
                            }
                            for c in (rp.get("commands") or [])[:20]
                        ],
                    },
                )
    return plan


def toc_records_from_model(model: DocumentModel) -> List[dict]:
    """Document Tree → TOC IR 记录（与 toc_to_ir_records schema 一致）。

    从模型的 toc 块（toc_number/toc_title/toc_page/toc_scan/…）产出
    {raw, kind, level, number, title, page, leader, matched,
    title_remainder, translated_title, page_num, block_id}。
    """
    records: List[dict] = []
    for page in model.pages:
        pno = page.page_num
        for i, block in enumerate(page.blocks):
            md = block.metadata
            if md.get("kind") != "toc":
                continue
            nid = block_id(pno, i)
            # Commit 6B：结构化 toc_entries（每 entry 一条记录，page_number 与
            # destination_page 是两个独立字段）。
            entries = md.get("toc_entries")
            if entries:
                for e in entries:
                    num = str(e.get("number") or e.get("title") or "")
                    title = e.get("title_only") or e.get("title") or ""
                    page = e.get("page_number") or ""
                    records.append(
                        {
                            "raw": e.get("title", ""),
                            "kind": (
                                "section"
                                if "." in (e.get("number") or "")
                                else ("chapter" if e.get("number") else "plain")
                            ),
                            "level": int(e.get("level") or 0),
                            "number": e.get("number") or num,
                            "title": title,
                            "page": page,
                            "leader": e.get("dot_leader") or "",
                            "matched": True,
                            "title_remainder": e.get("title_only") or "",
                            "translated_title": e.get("translated_title") or "",
                            "page_number": page,
                            "destination_page": e.get("destination_page"),
                            "indent": e.get("indent"),
                            "title_x": e.get("title_x"),
                            "page_x": e.get("page_x"),
                            "heading_ref": e.get("heading_ref"),
                            "page_num": pno,
                            "block_id": nid,
                        }
                    )
                continue
            # legacy：无结构化条目时按 toc_number 单条记录。
            if not md.get("toc_number"):
                continue
            records.append(
                {
                    "raw": block.text,
                    "kind": "section" if "." in md["toc_number"] else "chapter",
                    "level": md["toc_number"].count(".") + 1,
                    "number": md["toc_number"],
                    "title": md.get("toc_title", ""),
                    "page": md.get("toc_page", ""),
                    "leader": "",
                    "matched": True,
                    "title_remainder": md.get("toc_title", ""),
                    "translated_title": md.get("translated", ""),
                    "page_num": pno,
                    "block_id": nid,
                }
            )
    return records


def annotate_translation_from_records(page, records: Sequence[dict]) -> int:
    """按文本匹配把 gate 记录的译后文本写进块 metadata（best-effort）。

    ``records`` 为 ``_gate_records``（text/translated）。gate 文本可能是
    剥离后的 TOC 余量（converter 把号段拆走）—— 兼容：块为 toc 且余量
    等于块内 ``toc_title`` 时也标注。返回标注块数。
    """
    hits = 0
    for rec in records or []:
        src = str(rec.get("text", "")).strip()
        dst = str(rec.get("translated", "") or src)
        if not src:
            continue
        for i, block in enumerate(page.blocks):
            block_text = (block.text or "").strip()
            toc_title = str(block.metadata.get("toc_title", "")).strip()
            matched = (
                block_text == src
                or (src and block_text.endswith(src))
                or (toc_title and (src == toc_title or src in toc_title))
            )
            if not matched:
                continue
            block.metadata["translated"] = dst
            block.metadata["translated_same"] = dst == src
            block.metadata["translate"] = True
            hits += 1
            break
    return hits


__all__ = [
    "REL_FOLLOWS",
    "REL_TOC_CHILD_OF",
    "REL_CAPTION_OF",
    "block_id",
    "Relation",
    "DocumentModel",
    "annotate_roles",
    "annotate_translation",
    "annotate_render",
    "build_document_model",
    "_number_prefix",
    "translate_document",
    "render_plan_from_model",
    "toc_records_from_model",
    "annotate_translation_from_records",
]
