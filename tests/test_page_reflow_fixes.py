"""Regression tests for the PDF reflow audit fixes (F-01 .. F-11).

Covers:
- F-01: horizontal overlap / multi-column blocks are never treated as collisions
- F-02: preserve/background barriers are immovable, empty/non-drawn blocks ignored
- F-03: reading order follows source geometry even after fixup shifts
- F-04: wrapped/legacy extents include the real baseline + glyph descent
- F-05: page-bottom clamped shifts are explicitly counted as unresolved
- F-07: wrapper avoid boxes use post-reflow geometry and real extents
- F-08: fixup does not shift a heading that the wrapped renderer shrinks to fit
"""

from __future__ import annotations

import pytest

import pdf2zh.v3.magicpdf_renderer as R
from pdf2zh.v3.magicpdf_renderer import (
    _entry_extent,
    _occupied_translation_boxes,
    _reflow_page_entries,
    render_plan_to_pdf,
)
from pdf2zh.v3.render_takeover import fixup_render_plan


def _flow(bid, x, top, n=2, fs=10.0, page=0, src_top=None):
    step = fs * 1.4
    cmds = [
        {
            "kind": "flow-text",
            "text": f"line{i}",
            "x": x,
            "y": top - i * step,
            "line": i,
            "font_size": fs,
        }
        for i in range(n)
    ]
    st = top if src_top is None else src_top
    return {
        "block_id": bid,
        "page": page,
        "kind": "paragraph",
        "text": "source",
        "translated": "译文",
        "render_path": "translate_refit",
        "src_box": [x, st - 40, x + 100, st],
        "dst_box": [x, top - 40, x + 100, top],
        "font_size": fs,
        "render_payload": {
            "kind": "flow",
            "commands": cmds,
            "lines": ["x"] * n,
            "font_size": fs,
        },
    }


def _heading(bid, box, text, fs, page=0):
    return {
        "block_id": bid,
        "page": page,
        "kind": "heading",
        "text": "heading",
        "translated": text,
        "render_path": "translate_refit",
        "src_box": list(box),
        "dst_box": list(box),
        "font_size": fs,
        "render_payload": {"kind": "heading", "commands": [], "entries": []},
    }


# ---------------------------------------------------------------------------
# F-01 horizontal / multi-column
# ---------------------------------------------------------------------------


def test_side_by_side_blocks_are_not_treated_as_collisions():
    left = _flow("left", 50.0, 500.0)
    right = _flow("right", 320.0, 500.0)
    stats = {}
    out = _reflow_page_entries([left, right], 666.0, stats)
    assert out[0] is left and out[1] is right
    assert stats.get("reflow_shifted_blocks") in (None, 0)


def test_touching_columns_do_not_cause_a_push():
    # x ranges just touch (232 / 232) with zero overlap: not a collision
    left = _flow("left", 50.0, 500.0)  # x 50..150
    right = _flow("right", 150.0, 500.0)  # x 150..250
    stats = {}
    out = _reflow_page_entries([left, right], 666.0, stats)
    assert out[1] is right
    assert stats.get("reflow_shifted_blocks") in (None, 0)


# ---------------------------------------------------------------------------
# F-02 preserve / empty / non-drawn
# ---------------------------------------------------------------------------


def test_preserved_block_is_an_immovable_barrier():
    above = _flow("above", 50.0, 320.0, n=6)
    figure = {
        "block_id": "fig",
        "page": 0,
        "kind": "figure",
        "text": "",
        "translated": "",
        "render_path": "preserve_float",
        "render_fixup": "preserve",
        "src_box": [50.0, 200.0, 300.0, 300.0],
        "dst_box": [50.0, 200.0, 300.0, 300.0],
        "font_size": 12.0,
        "render_payload": {"kind": "preserve", "commands": []},
    }
    below = _flow("below", 50.0, 205.0, n=1)
    stats = {}
    out = _reflow_page_entries([above, figure, below], 666.0, stats)
    fig_out = next(e for e in out if e["block_id"] == "fig")
    assert fig_out is figure, "preserve block must not be replaced/moved"
    assert fig_out["dst_box"] == figure["dst_box"]
    assert out[0] is above
    # below is pushed out of the immovable figure barrier
    below_out = next(e for e in out if e["block_id"] == "below")
    assert below_out.get("reflow_shift_pt", 0.0) > 0.0
    assert below_out["dst_box"][3] <= 200.0 - 1.0 + 1e-6
    assert stats.get("reflow_shifted_blocks") == 1
    assert stats.get("reflow_unresolved_blocks", 0) >= 1


def test_empty_non_drawn_block_does_not_push_real_content():
    empty = {
        "block_id": "empty",
        "page": 0,
        "kind": "paragraph",
        "text": "",
        "translated": "",
        "render_path": "translate_refit",
        "src_box": [50.0, 560.0, 400.0, 600.0],
        "dst_box": [50.0, 560.0, 400.0, 600.0],
        "font_size": 12.0,
        "render_payload": {
            "kind": "flow",
            "commands": [{"text": "", "x": 50.0, "y": 600.0, "font_size": 12.0}],
        },
    }
    real = _flow("real", 50.0, 550.0)
    stats = {}
    out = _reflow_page_entries([empty, real], 666.0, stats)
    assert out[1] is real
    assert stats.get("reflow_shifted_blocks") in (None, 0)
    assert stats.get("reflow_unresolved_blocks") in (None, 0)


def test_toc_without_commands_is_not_drawn_or_moved():
    toc = {
        "block_id": "toc",
        "page": 0,
        "kind": "toc",
        "text": "1.2 Title 13",
        "translated": "1.2 标题 13",
        "render_path": "overlay",
        "src_box": [80.0, 400.0, 400.0, 420.0],
        "dst_box": [80.0, 400.0, 400.0, 420.0],
        "font_size": 10.0,
        "render_payload": {"kind": "toc", "commands": [], "entries": []},
    }
    above = _flow("above", 80.0, 420.0, n=4)
    stats = {}
    out = _reflow_page_entries([above, toc], 666.0, stats)
    toc_out = next(e for e in out if e["block_id"] == "toc")
    assert toc_out is toc
    assert toc_out["dst_box"] == toc["dst_box"]


# ---------------------------------------------------------------------------
# F-03 reading order
# ---------------------------------------------------------------------------


def _preserved_formula(box):
    return {
        "block_id": "formula",
        "page": 0,
        "kind": "formula",
        "text": "",
        "translated": "",
        "render_path": "preserve_float",
        "render_fixup": "preserve",
        "src_box": list(box),
        "dst_box": list(box),
        "font_size": 12.0,
        "render_payload": {"kind": "preserve", "commands": []},
    }


def test_inline_preserved_formula_does_not_count_as_unresolved_collision():
    body = _flow("body", 50.0, 320.0, n=4)
    inline_formula = _preserved_formula([70.0, 260.0, 120.0, 290.0])
    stats = {}
    _reflow_page_entries([body, inline_formula], 666.0, stats)
    assert stats.get("reflow_unresolved_blocks") in (None, 0)
    assert stats.get("reflow_shifted_blocks") in (None, 0)


def test_width_matching_display_formula_remains_an_unresolved_barrier():
    body = _flow("body", 50.0, 320.0, n=4)
    display_formula = _preserved_formula([50.0, 260.0, 150.0, 290.0])
    stats = {}
    _reflow_page_entries([body, display_formula], 666.0, stats)
    assert stats.get("reflow_unresolved_blocks") == 1


def test_source_order_is_preserved_when_fixup_shifted_upper_block_down():
    upper = _flow("upper", 50.0, 540.0, n=1, src_top=600.0)
    lower = _flow("lower", 50.0, 560.0, n=1, src_top=560.0)
    stats = {}
    out = _reflow_page_entries([upper, lower], 666.0, stats)
    up, lo = out
    assert up is upper  # upper untouched; lower is pushed below it
    assert lo["dst_box"][3] == pytest.approx(_entry_extent(up)[1] - 1.0, abs=0.01)
    assert up["dst_box"][3] > lo["dst_box"][3], "reading order inverted"


# ---------------------------------------------------------------------------
# F-04 wrapped extent accuracy
# ---------------------------------------------------------------------------


def test_wrapped_heading_extent_includes_glyph_descent():
    heading = _heading("h", [118.0, 549.0, 233.0, 572.0], "简介", 24.56)
    top, bottom = _entry_extent(heading)
    # real baseline is top - 0.85fs and the span descends ~0.25fs below it
    assert top > 572.0
    assert bottom < 549.0, "extent must include the real glyph descent below the box"


def test_reflow_pushes_neighbour_clear_of_wrapped_heading_ink():
    heading = _heading("h", [118.0, 549.0, 233.0, 572.0], "简介", 24.56)
    btop = 545.0  # sits just below the heading's declared box bottom (549)
    para = _flow("p", 118.0, btop, n=1)
    stats = {}
    out = _reflow_page_entries([heading, para], 666.0, stats)
    h_ext = _entry_extent(out[0])
    p_top = _entry_extent(out[1])[0]
    assert p_top <= h_ext[1] - 1.0 + 1e-6, (p_top, h_ext)
    assert stats.get("reflow_shifted_blocks") == 1


# ---------------------------------------------------------------------------
# F-05 page-bottom clamp accounting
# ---------------------------------------------------------------------------


def test_page_bottom_clamp_is_counted_as_clamped_and_unresolved():
    a = _flow("a", 50.0, 140.0, n=4)
    b = _flow("b", 50.0, 130.0, n=8)
    stats = {}
    out = _reflow_page_entries([a, b], 150.0, stats)
    ext_b = _entry_extent(out[1])
    assert ext_b[1] == pytest.approx(2.0, abs=0.01)
    assert ext_b[0] > _entry_extent(out[0])[1] - 1.0, "still overlapping"
    assert stats.get("reflow_shift_clamped") == 1
    assert stats.get("reflow_unresolved_blocks") == 1


# ---------------------------------------------------------------------------
# F-07 avoid / compat geometry
# ---------------------------------------------------------------------------


def test_compat_command_copies_shift_without_mutating_input():
    above = _flow("above", 50.0, 400.0, n=10)
    list_items = {
        "commands": [{"kind": "list-text", "text": "item", "x": 50.0, "y": 320.0}]
    }
    entry = {
        "block_id": "list",
        "page": 0,
        "kind": "list",
        "text": "item",
        "translated": "项目",
        "render_path": "translate_refit",
        "src_box": [50.0, 300.0, 300.0, 320.0],
        "dst_box": [50.0, 300.0, 300.0, 320.0],
        "font_size": 10.0,
        "render_payload": {
            "kind": "list",
            "commands": [{"kind": "list-text", "text": "item", "x": 50.0, "y": 320.0}],
        },
        "list_items": list_items,
    }
    out = _reflow_page_entries([above, entry], 666.0, {})
    moved = next(e for e in out if e["block_id"] == "list")
    delta = 320.0 - moved["render_payload"]["commands"][0]["y"]
    assert delta > 0.0
    assert moved["list_items"]["commands"][0]["y"] == pytest.approx(320.0 - delta)
    # input untouched
    assert list_items["commands"][0]["y"] == 320.0


def test_avoid_helper_uses_real_extent_and_post_reflow_positions(monkeypatch):
    heading = _heading("h", [60.0, 500.0, 300.0, 520.0], "标题内容", 16.0)
    plain = _occupied_translation_boxes([heading], 792.0)
    with_extent = _occupied_translation_boxes(
        [heading], 792.0, use_extent=True, fontname="china-ss"
    )
    assert with_extent and plain
    assert with_extent[0] != plain[0], "extent box must include glyph margins"

    # integration: render loop passes post-reflow entries to avoid builder
    above = _flow("above", 60.0, 600.0, n=8)
    wrapped = _heading(
        "wrapped", [60.0, 520.0, 300.0, 560.0], "需要扩展的标题内容" * 5, 14.0
    )
    seen = []
    real = R._occupied_translation_boxes

    def spy(entries, page_height, exclude_id=None, **kw):
        seen.append([e.get("dst_box", [None])[3] for e in entries])
        return real(entries, page_height, exclude_id, **kw)

    monkeypatch.setattr(R, "_occupied_translation_boxes", spy)
    render_plan_to_pdf([above, wrapped], page_sizes={0: [360.0, 666.0]})
    assert seen, "wrapped path never called avoid builder"
    # wrapped block was moved down by reflow; seen dst top must be the new one
    assert any(top != 560.0 for top in seen[0])


# ---------------------------------------------------------------------------
# F-08 fixup false shift / end-to-end reading order
# ---------------------------------------------------------------------------


def test_fixup_keeps_heading_that_shrinks_to_fit_instead_of_shifting_down():
    plan = [
        _heading("p1_0", [305.0, 554.0, 460.0, 593.0], "《……的艺术》", 33.3, page=1),
        _heading("p1_1", [237.0, 482.0, 461.0, 557.0], "多处理器编程", 33.3, page=1),
    ]
    fixed, stats = fixup_render_plan(plan, page_height={1: 666.0})
    assert stats["shifted"] == 0
    for e in fixed:
        assert e["render_fixup"] == "keep"
        assert e["dst_box"] == e["src_box"]


def test_rendered_title_order_matches_source_after_fixup_and_reflow():
    import pymupdf

    plan = [
        _heading("p1_0", [305.0, 554.0, 460.0, 593.0], "《……的艺术》", 33.3, page=0),
        _heading("p1_1", [237.0, 482.0, 461.0, 557.0], "多处理器编程", 33.3, page=0),
    ]
    fixed, _ = fixup_render_plan(plan, page_height={0: 666.0})
    pdf, stats = render_plan_to_pdf(fixed, page_sizes={0: [540.0, 666.0]})
    assert stats.get("reflow_shifted_blocks") in (None, 0)
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        ys = {}
        for blk in doc[0].get_text("dict")["blocks"]:
            if blk.get("type") != 0:
                continue
            for line in blk["lines"]:
                for sp in line["spans"]:
                    t = sp["text"].strip()
                    if t in ("《⋯⋯的艺术》", "《……的艺术》", "多处理器编程"):
                        ys[t] = sp["bbox"][1]
        art = next(v for k, v in ys.items() if "艺术" in k)
        multi = ys["多处理器编程"]
        assert art < multi, f"title order inverted: {ys}"
    finally:
        doc.close()
