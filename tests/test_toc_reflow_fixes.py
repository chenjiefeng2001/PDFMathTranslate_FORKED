"""Regression tests for TOC-page reflow / layout fixes.

Covers:
- legacy toc_* metadata -> structured toc_entries bridge (TOC no longer
  translated-but-not-rendered)
- geometric page suffix stripping / unnumbered TOC lines in merged blocks
- per-command settled font size (TOC SHRINK honored by renderer)
- continuation lines start below wrapped title lines
- font-accurate TOC measurement / reflow baseline extents
"""

from __future__ import annotations

import pymupdf

from pdf2zh.semantic.layout.toc_layout import layout_toc_entry, toc_layout_commands
from pdf2zh.semantic.renderer.toc import TocRenderer
from pdf2zh.v3.canonical_page import (
    BlockModel,
    LineModel,
    PageModel,
    SpanModel,
    annotate_toc_scan,
)
from pdf2zh.v3.document_model import (
    DocumentModel,
    render_plan_from_model,
    translate_document,
)
from pdf2zh.v3.magicpdf_renderer import (
    _entry_extent,
    _reflow_page_entries,
    render_plan_to_pdf,
)
from pdf2zh.v3.render_takeover import fixup_render_plan
from pdf2zh.v3.toc_analyzer import split_merged_block, split_toc_blocks
from pdf2zh.v3.toc_render_sidechannel import (
    _default_toc_measure,
    build_block_toc_payload,
)
from pdf2zh.v3.toc_sidechannel import entry_from_legacy_block


def _measure(text: str, size: float = 10.0) -> float:
    w = 0.0
    for ch in text or "":
        if ch.isspace() or ch == ".":
            w += size * 0.3
        elif ord(ch) >= 0x2E80:
            w += size
        else:
            w += size * 0.5
    return w


def _line(text, x0, x1, y0, y1, spans=()):
    return LineModel(
        text=text,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        spans=[SpanModel(**s) for s in spans],
    )


def _legacy_toc_block(text, number, title, page, x0, x1, y0, y1, spans):
    b = BlockModel(
        text=text,
        kind="toc",
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        lines=[_line(text, x0, x1, y0, y1, spans)],
    )
    b.metadata.update(
        {
            "kind": "toc",
            "toc_number": number,
            "toc_title": title,
            "toc_page": page,
            "toc_confidence": 0.55,
            "toc_scan": True,
        }
    )
    return b


# ---------------------------------------------------------------------------
# Legacy metadata -> structured entries
# ---------------------------------------------------------------------------


def test_legacy_entry_cleans_glued_page_and_preserves_geometry():
    b = _legacy_toc_block(
        "1.2.2 The moral .9",
        "1.2.2",
        "The moral .9",
        "9",
        185.0,
        457.0,
        424.0,
        436.0,
        [
            {
                "text": "1.2.2 The moral .",
                "x0": 185.0,
                "x1": 260.0,
                "y0": 424,
                "y1": 436,
                "size": 10.96,
            },
            {
                "text": "9",
                "x0": 449.0,
                "x1": 457.0,
                "y0": 424,
                "y1": 436,
                "size": 10.96,
            },
        ],
    )
    e = entry_from_legacy_block(b, 540.0)
    assert e is not None
    assert e["number"] == "1.2.2"
    assert e["title_only"] == "The moral"
    assert e["page_number"] == "9"
    assert e["title_x"] == 185.0
    assert e["page_x"] == 449.0
    assert e["leader_present"] is True
    assert e["bbox"] == [185.0, 424.0, 457.0, 436.0]


def test_legacy_entry_strips_page_glued_to_title_without_leader():
    b = _legacy_toc_block(
        "1.4 The readers–writers problem11",
        "1.4",
        "The readers–writers problem11",
        "11",
        160.0,
        456.0,
        399.0,
        411.0,
        [
            {
                "text": "1.4 The readers–writers problem",
                "x0": 160.0,
                "x1": 303.0,
                "y0": 399,
                "y1": 411,
                "size": 11.96,
            },
            {
                "text": "11",
                "x0": 445.0,
                "x1": 456.0,
                "y0": 399,
                "y1": 411,
                "size": 9.96,
            },
        ],
    )
    e = entry_from_legacy_block(b, 540.0)
    assert e["title_only"] == "The readers–writers problem"
    assert e["number"] == "1.4"
    assert e["page_number"] == "11"
    assert e["page_x"] == 445.0
    assert e["leader_present"] is False


def test_annotate_toc_scan_enriches_legacy_block_with_structured_entry():
    page = PageModel(page_num=6, width=540.0, height=666.0)
    page.blocks.append(
        _legacy_toc_block(
            "1.2.1 Properties of a mutual exclusion protocol8",
            "1.2.1",
            "Properties of a mutual exclusion protocol8",
            "8",
            184.0,
            457.0,
            436.0,
            447.0,
            [
                {
                    "text": "1.2.1 Properties of a mutual exclusion protocol",
                    "x0": 184.0,
                    "x1": 380.0,
                    "y0": 436,
                    "y1": 447,
                    "size": 10.96,
                },
                {
                    "text": "8",
                    "x0": 449.0,
                    "x1": 457.0,
                    "y0": 436,
                    "y1": 447,
                    "size": 10.96,
                },
            ],
        )
    )
    annotate_toc_scan(page)
    md = page.blocks[0].metadata
    assert len(md["toc_entries"]) == 1
    assert (
        md["toc_entries"][0]["title_only"]
        == "Properties of a mutual exclusion protocol"
    )
    assert md["toc_entries"][0]["page_number"] == "8"


def test_annotate_toc_scan_detects_single_line_glued_page_via_geometry():
    line = LineModel(
        text="1.2.1 Properties of a mutual exclusion protocol8",
        x0=184.0,
        y0=436.0,
        x1=457.0,
        y1=447.0,
        spans=[
            SpanModel(
                text="1.2.1 Properties of a mutual exclusion protocol",
                x0=184.0,
                x1=380.0,
                size=10.96,
            ),
            SpanModel(text="8", x0=449.0, x1=457.0, size=10.96),
        ],
    )
    b = BlockModel(
        text=line.text,
        kind="paragraph",
        x0=184.0,
        y0=436.0,
        x1=457.0,
        y1=447.0,
        lines=[line],
    )
    page = PageModel(page_num=6, width=540.0, height=666.0)
    page.blocks.append(b)
    assert annotate_toc_scan(page) == 1
    assert b.kind == "toc"
    e = b.metadata["toc_entries"][0]
    assert e["title_only"] == "Properties of a mutual exclusion protocol"
    assert e["page_number"] == "8"
    assert e["page_x"] == 449.0


def test_annotate_toc_scan_does_not_mark_body_line_with_number():
    line = LineModel(
        text="1.5 times 3",
        x0=50.0,
        y0=400.0,
        x1=200.0,
        y1=412.0,
        spans=[SpanModel(text="1.5 times 3", x0=50.0, x1=200.0, size=10.0)],
    )
    b = BlockModel(
        text=line.text,
        kind="paragraph",
        x0=50.0,
        y0=400.0,
        x1=200.0,
        y1=412.0,
        lines=[line],
    )
    page = PageModel(page_num=6, width=540.0, height=666.0)
    page.blocks.append(b)
    assert annotate_toc_scan(page) == 0
    assert b.kind == "paragraph"


def test_fixup_keeps_settled_toc_commands_instead_of_estimating_shift():
    entry = {
        "block_id": "p6_toc",
        "page": 6,
        "kind": "toc",
        "text": "1.1 Title 3",
        "translated": "很长的目录标题文本" * 20,
        "render_path": "overlay",
        "src_box": [160.0, 460.0, 456.0, 472.0],
        "dst_box": [160.0, 460.0, 456.0, 472.0],
        "font_size": 10.96,
        "render_payload": {
            "kind": "toc",
            "commands": [
                {
                    "kind": "title",
                    "text": "很长的目录标题文本" * 20,
                    "x": 180.0,
                    "y": 466.0,
                    "font_size": 9.0,
                }
            ],
            "entries": [],
        },
    }
    fixed, stats = fixup_render_plan([entry])
    assert stats["shifted"] == 0
    assert fixed[0]["render_fixup"] == "keep"
    assert fixed[0]["dst_box"] == entry["src_box"]


# ---------------------------------------------------------------------------
# Merged block split: unnumbered + geometric page
# ---------------------------------------------------------------------------


def test_split_merged_references_block_with_unnumbered_toc_rows():
    rows = [
        ("Preface .xv", [("Preface .", 118, 155), ("xv", 443, 457)]),
        ("Acknowledgmentsxix", [("Acknowledgments", 118, 196), ("xix", 441, 457)]),
        (
            "Suggested ways to teach the art of multiprocessor programmingxxi",
            [
                (
                    "Suggested ways to teach the art of multiprocessor programming",
                    118,
                    376,
                ),
                ("xxi", 441, 457),
            ],
        ),
        (
            "CHAPTER 1 Introduction .1",
            [("CHAPTER 1 Introduction .", 118, 253), ("1", 450, 456)],
        ),
        (
            "1.1 Shared objects and synchronization3",
            [("1.1 Shared objects and synchronization", 160, 329), ("3", 450, 456)],
        ),
        ("1.2 A fable6", [("1.2 A fable", 160, 217), ("6", 449, 457)]),
    ]
    y = 524.0
    lines = []
    for text, spans in rows:
        span_models = [
            {"text": t, "x0": x0, "x1": x1, "y0": y - 10.0, "y1": y, "size": 10.96}
            for t, x0, x1 in spans
        ]
        lines.append(_line(text, 118.0, 457.0, y - 10.0, y, span_models))
        y -= 12.0
    block = BlockModel(
        text="\n".join(r[0] for r in rows),
        kind="references",
        x0=118.0,
        y0=y - 10.0,
        x1=457.0,
        y1=524.0,
        lines=lines,
    )
    entries = split_merged_block(block, 540.0)
    assert len(entries) == 6
    assert [e["title"] for e in entries[:3]] == [
        "Preface",
        "Acknowledgments",
        "Suggested ways to teach the art of multiprocessor programming",
    ]
    assert [e["page"] for e in entries[:3]] == ["xv", "xix", "xxi"]
    assert entries[3]["title"] == "CHAPTER 1 Introduction"
    assert entries[3]["page"] == "1"
    assert entries[4]["title"] == "Shared objects and synchronization"
    assert entries[4]["page"] == "3"
    assert entries[5]["title"] == "A fable"
    assert entries[5]["page"] == "6"

    page = PageModel(page_num=6, width=540.0, height=666.0)
    page.blocks.append(block)
    assert split_toc_blocks(page) == 1
    assert len(page.blocks) == 6
    assert all(b.kind == "toc" for b in page.blocks)
    assert all(b.metadata.get("toc_entries") for b in page.blocks)
    assert all(
        not b.metadata["toc_entries"][0]["title_only"].endswith(
            b.metadata["toc_entries"][0]["page_number"]
        )
        and b.metadata["toc_entries"][0]["title_only"]
        != b.metadata["toc_entries"][0]["page_number"]
        for b in page.blocks
    )


# ---------------------------------------------------------------------------
# TOC layout: continuation after wrapped title, command font_size
# ---------------------------------------------------------------------------


def test_continuation_starts_after_wrapped_title_lines():
    e = {
        "title": "A",
        "number": "",
        "title_only": "A",
        "level": 0,
        "page_number": "12",
        "title_x": 72.0,
        "page_x": 250.0,
        "indent": 72.0,
        "dot_leader": "...",
        "leader_present": True,
        "continuation": ["continuation"],
        "bbox": [72.0, 0.0, 250.0, 16.0],
    }
    r = layout_toc_entry(
        e,
        measure=_measure,
        size=10.0,
        y=700.0,
        line_height=14.0,
        translated_title=("word " * 40).strip(),
        translated_continuation=["continuation"],
    )
    n = len(r.title.lines)
    assert n >= 2
    assert r.continuation[0].bbox[1] == round(700.0 - n * 14.0, 2)
    ys = [c["y"] for c in toc_layout_commands(r) if c["kind"] == "title"]
    assert ys == sorted(ys, reverse=True)
    assert len(set(ys)) == len(ys)


def test_long_continuation_wraps_like_title_and_emits_all_lines():
    cont_text = " ".join(["continuation-word"] * 14)
    e = {
        "title": "Short title",
        "number": "1",
        "title_only": "Short title",
        "level": 1,
        "page_number": "12",
        "title_x": 72.0,
        "page_x": 260.0,
        "indent": 72.0,
        "dot_leader": "...",
        "leader_present": True,
        "continuation": [cont_text],
        "bbox": [72.0, 0.0, 260.0, 16.0],
    }
    r = layout_toc_entry(
        e,
        measure=_measure,
        size=10.0,
        y=700.0,
        line_height=14.0,
        translated_title="Short title",
        translated_continuation=[cont_text],
    )
    assert len(r.continuation) == 1
    c = r.continuation[0]
    assert len(c.lines) >= 2
    assert c.bbox[0] == 72.0 + 10.0  # continuation_x fallback preserved
    assert r.line_count >= 1 + len(c.lines)
    cont_cmds = [
        cdict
        for cdict in toc_layout_commands(r)
        if cdict["kind"] == "title" and cdict["y"] <= r.y - r.line_height
    ]
    assert len(cont_cmds) == len(c.lines)
    ys = [cdict["y"] for cdict in cont_cmds]
    assert ys == sorted(ys, reverse=True)


def test_entry_baselines_continue_below_last_block_line():
    from pdf2zh.v3.toc_render_sidechannel import _entry_baselines

    b = BlockModel(
        text="1 A\n2 B",
        kind="toc",
        x0=72.0,
        y0=700.0,
        x1=300.0,
        y1=712.0,
        lines=[LineModel(text="1 A", x0=72.0, y0=700.0, x1=300.0, y1=712.0)],
    )
    ys = _entry_baselines([{}, {}], b)
    assert ys[0] == 706.0
    assert ys[1] == 692.0
    assert ys[1] < ys[0]


def test_empty_continuation_does_not_consume_a_line_slot():
    e = {
        "title": "A",
        "number": "",
        "title_only": "A",
        "level": 0,
        "page_number": "12",
        "title_x": 72.0,
        "page_x": 250.0,
        "indent": 72.0,
        "dot_leader": "...",
        "leader_present": True,
        "continuation": ["", "cont"],
        "bbox": [72.0, 0.0, 250.0, 16.0],
    }
    r = layout_toc_entry(
        e,
        measure=_measure,
        size=10.0,
        y=700.0,
        line_height=14.0,
        translated_title="Title",
        translated_continuation=["", "cont"],
    )
    assert len(r.continuation) == 1
    assert r.continuation[0].bbox[1] == round(700.0 - 14.0, 2)


def test_settled_font_size_is_carried_by_commands_and_rendered():
    long_title = " ".join(["word"] * 30)
    e = {
        "title": "A " + long_title,
        "number": "",
        "title_only": "A " + long_title,
        "level": 0,
        "page_number": "12",
        "title_x": 72.0,
        "page_x": 300.0,
        "indent": 72.0,
        "dot_leader": "......",
        "leader_present": True,
        "continuation": [],
        "bbox": [72.0, 0.0, 300.0, 16.0],
    }
    r = layout_toc_entry(
        e, measure=_measure, size=10.0, y=700.0, translated_title=long_title
    )
    assert r.title.font_size < 10.0  # SHRINK engaged
    cmds = toc_layout_commands(r)
    title_cmd = next(c for c in cmds if c["kind"] == "title")
    assert title_cmd["font_size"] == round(r.title.font_size, 2)
    renderer = TocRenderer(measure_width=_measure, line_height=14.0)
    rendered_cmds = renderer.render(
        [e], ys=[700.0], size=10.0, translate=lambda s: long_title
    )
    plan = [
        {
            "page": 0,
            "block_id": "p0_toc",
            "kind": "toc",
            "text": e["title"],
            "translated": long_title,
            "render_path": "overlay",
            "src_box": [72.0, 650.0, 300.0, 720.0],
            "dst_box": [72.0, 650.0, 300.0, 720.0],
            "font_size": 10.0,
            "render_payload": {
                "kind": "toc",
                "commands": [c.to_dict() for c in rendered_cmds],
                "entries": [],
            },
        }
    ]
    pdf, _ = render_plan_to_pdf(plan, page_sizes={0: [400.0, 792.0]}, source_pdf=None)
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        spans = [
            sp
            for blk in doc[0].get_text("dict")["blocks"]
            if blk.get("type") == 0
            for ln in blk["lines"]
            for sp in ln["spans"]
            if (sp["text"] or "").strip()
        ]
        title_sizes = [round(sp["size"], 2) for sp in spans if "word" in sp["text"]]
        page_sizes = [
            round(sp["size"], 2) for sp in spans if sp["text"].strip() == "12"
        ]
        assert title_sizes and all(
            abs(s - round(r.title.font_size, 2)) < 0.05 for s in title_sizes
        )
        assert page_sizes and all(abs(s - 10.0) < 0.05 for s in page_sizes)
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Production legacy TOC block -> payload with actual metrics; no render drop
# ---------------------------------------------------------------------------


def test_build_block_toc_payload_uses_actual_metrics_and_has_no_overlap():
    b = BlockModel(
        text="CHAPTER 1 Introduction .1",
        kind="toc",
        x0=118.0,
        y0=460.0,
        x1=456.0,
        y1=472.0,
        lines=[
            _line(
                "CHAPTER 1 Introduction .1",
                118.0,
                456.0,
                460.0,
                472.0,
                [
                    {
                        "text": "CHAPTER 1 Introduction .",
                        "x0": 118.0,
                        "x1": 253.0,
                        "y0": 460,
                        "y1": 472,
                        "size": 10.0,
                    },
                    {
                        "text": "1",
                        "x0": 450.0,
                        "x1": 456.0,
                        "y0": 460,
                        "y1": 472,
                        "size": 10.0,
                    },
                ],
            )
        ],
    )
    b.metadata.update(
        {
            "kind": "toc",
            "toc_number": "",
            "toc_title": "CHAPTER 1 Introduction",
            "toc_page": "1",
            "toc_scan": True,
            "toc_entries": [
                {
                    "title": "CHAPTER 1 Introduction",
                    "number": "CHAPTER 1",
                    "title_only": "Introduction",
                    "level": 0,
                    "page_number": "1",
                    "destination_page": None,
                    "indent": 118.0,
                    "title_x": 118.0,
                    "page_x": 450.0,
                    "dot_leader": ".",
                    "leader_present": True,
                    "continuation": [],
                    "bbox": [118.0, 460.0, 456.0, 472.0],
                    "heading_ref": None,
                    "translated_title": "Introduction",
                }
            ],
        }
    )
    payload = build_block_toc_payload(b, translate=lambda s: s)
    cmds = payload["commands"]
    number = next(c for c in cmds if c["kind"] == "number")
    title = next(c for c in cmds if c["kind"] == "title")
    assert title["x"] >= number["x"] + number["width"]
    assert number["width"] > _measure("CHAPTER 1", 10.0)  # actual Helvetica width
    assert all("font_size" in c for c in cmds)


def test_end_to_end_legacy_toc_translates_title_only_and_renders():
    page = PageModel(page_num=6, width=540.0, height=666.0)
    b = _legacy_toc_block(
        "1.1 Shared objects and synchronization3",
        "1.1",
        "Shared objects and synchronization3",
        "3",
        160.0,
        456.0,
        460.0,
        472.0,
        [
            {
                "text": "1.1 Shared objects and synchronization",
                "x0": 160.0,
                "x1": 329.0,
                "y0": 460,
                "y1": 472,
                "size": 10.0,
            },
            {"text": "3", "x0": 450.0, "x1": 456.0, "y0": 460, "y1": 472, "size": 10.0},
        ],
    )
    page.blocks.append(b)
    annotate_toc_scan(page)
    model = DocumentModel()
    model.pages = [page]
    calls: list[str] = []

    def tr(s: str) -> str:
        calls.append(s)
        return "共享对象与同步"

    translate_document(model, tr)
    assert calls == ["Shared objects and synchronization"]
    assert not any(x in ("1.1", "3") for x in calls)
    plan = render_plan_from_model(model)
    fixed, _ = fixup_render_plan(plan)
    toc = next(e for e in fixed if e["kind"] == "toc")
    assert (toc.get("render_payload") or {}).get("commands")
    pdf, stats = render_plan_to_pdf(
        fixed, page_sizes={6: [540.0, 666.0]}, source_pdf=None
    )
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        text = doc[0].get_text()
        assert "共享对象与同步" in text
        assert "Shared objects and synchronization" not in text
        assert "3" in text
        assert stats.get("blocks", 0) >= 3
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Reflow extent for baseline commands: tight TOC lines stay put, wrapped pushes
# ---------------------------------------------------------------------------


def _toc_block_entry(bid, y, lines, fs=10.0, src_top=None):
    cmds = [
        {
            "kind": "title",
            "text": "line",
            "x": 100.0,
            "y": y - i * 14.0,
            "font_size": fs,
        }
        for i in range(lines)
    ]
    st = (y + 5.0) if src_top is None else src_top
    return {
        "block_id": bid,
        "page": 0,
        "kind": "toc",
        "text": "t",
        "translated": "t",
        "render_path": "overlay",
        "src_box": [100.0, st - 12.0, 400.0, st],
        "dst_box": [100.0, st - 12.0, 400.0, st],
        "font_size": fs,
        "render_payload": {"kind": "toc", "commands": cmds, "entries": []},
    }


def test_reflow_keeps_tight_toc_lines_and_pushes_after_wrapped_title():
    a = _toc_block_entry("a", 500.0, 1, fs=10.0, src_top=566.0)
    b = _toc_block_entry("b", 488.0, 1, fs=10.0, src_top=554.0)
    stats = {}
    out = _reflow_page_entries([a, b], 666.0, stats)
    assert out[0] is a and out[1] is b
    assert stats.get("reflow_shifted_blocks") in (None, 0)

    wrapped = _toc_block_entry("w", 500.0, 2, fs=10.0, src_top=566.0)
    follower = _toc_block_entry("f", 488.0, 1, fs=10.0, src_top=554.0)
    stats = {}
    out = _reflow_page_entries([wrapped, follower], 666.0, stats)
    ext_w = _entry_extent(out[0])
    ext_f = _entry_extent(out[1])
    assert ext_f[0] <= ext_w[1] - 1.0 + 1e-6
    assert stats.get("reflow_shifted_blocks") == 1
