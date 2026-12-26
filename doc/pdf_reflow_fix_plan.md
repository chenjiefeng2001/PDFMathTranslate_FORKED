# PDF 重排修复方案与落地报告

- 依据：`doc/pdf_reflow_audit_report.md`
- 基线：`a89fa8c0`
- 状态：**已实施并通过回归验证**

---

## 1. 修复目标与不变量

本次修复把页级重排从一个“只按当前顶边排序、无差别下推”的启发式，收敛为有明确不变量的求解器：

1. **只移动该移动的块**：`preserve_float` / `preserve` 块是不可移动障碍；空文本及不会被绘制的条目完全忽略。
2. **碰撞必须同时满足水平重叠**：不同栏/并排块永不互相下推。
3. **阅读顺序由源几何决定**：重排按 `src_box` 顶边排序，`fixup` 的 `dst` 平移不能改变块的前后顺序。
4. **实际占高与绘制同源**：legacy wrapped 块的估高直接复用 `_insert_text_wrapped` 的换行/收缩计划，并计入真实基线与字形上下余量。
5. **失败必须显式**：页底 margin 或 120pt 上限导致的残余碰撞计入 `reflow_shift_clamped` / `reflow_unresolved_blocks` 并告警。
6. **无静默副作用**：不修改调用方原始 plan；`render_payload.commands`、`list_items`、`toc_commands` 同步平移且不污染输入。
7. **避免错误下移**：`fixup` 对非命令块先预测 legacy renderer 的收缩结果；能靠收缩装下则保持 `keep`，不再误移标题。

---

## 2. 缺陷 → 修复映射

| 审计项 | 修复措施 | 状态 |
|---|---|---|
| F-01 忽略水平重叠/双栏误推 | `_reflow_page_entries` 维护已放置块矩形；仅当水平重叠 > `_REFLOW_X_OVERLAP_PT(0.5)` 时才参与下推计算 | ✅ 已修复 |
| F-02 preserve/空块被移动、统计虚增 | 新增 `_is_preserved_entry` / `_is_drawable_reflow_entry`；preserve 块作为不可移动障碍，不计入 `reflow_shifted_blocks`；空块、无 commands 的 list/toc、带背景时未翻译 legacy 块排除 | ✅ 已修复 |
| F-03 fixup+reflow 反转阅读顺序 | 重排排序键改为源几何顶边 `_entry_source_top`（稳定保持 plan 顺序）；后续块必须排在前块实际下沿之后，即使它因 fixup 暂时位于更上方 | ✅ 已修复 |
| F-04 legacy wrapped 估高不足 | 抽取 `_wrap_text_lines` / `_wrap_stack_height` / `_plan_wrapped_layout` 作为唯一布局源；`_entry_extent` 复用同一 shrink 计划，并用 `top + 0.15fs` / `baseline - 0.25fs` 覆盖真实字形范围 | ✅ 已修复 |
| F-05 页底夹取静默失败 | 统一以 `delta = min(required, bottom-floor, 120)` 计算；任何 `delta < required` 都计入 `reflow_shift_clamped`，并同时累计 `reflow_unresolved_blocks` + warning | ✅ 已修复 |
| F-06 两套重排实现分叉 | 生产重排现已具备语义层 `page_flow/page_shift` 的关键不变量（h-overlap、preserve 屏障、顺序、显式 unresolved）；语义层保留为实验/参考路径，不再作为隐式真相源 | ✅ 生产口径统一（的后续清理见 §5） |
| F-07 扩框避让使用旧坐标 | 渲染循环把 `page_entries`（reflow 后）传给 `_occupied_translation_boxes`；新增 `use_extent=True` 使用真实绘制范围，`exclude_entry` 按对象身份排除自身 | ✅ 已修复 |
| F-08 fixup 粗估误移标题 | 新增 `_estimate_translated_lines` 处理 `\n`；新增 `_wrapped_fits_after_shrink` 复用 legacy renderer 收缩预测，命中则 `keep` 不下移 | ✅ 已修复 |
| F-09 原文文本层残留 | **保留既有契约**（`tests/test_magicpdf_render_fix3.py` 明确锁定背景原文仍在文本层，仅视觉覆盖）；在文档/审计口径中继续显式说明 | ⚠️ 按既有契约保留 |
| F-10 深缩可读到 5pt | 不改变既有 `fit_shrunk_deep` / best-effort 契约（`test_wrap_no_drop.py` 锁定），作为后续可读性策略单独评估 | ⚠️ 保持兼容，后续项 |
| F-11 命令 y 语义/注解/断行细节 | 修正 `_render_flow_commands` 返回类型注解；兼容字段 `list_items` / `toc_commands` 随重排同步平移；其余跨路径 y 语义保持既有测试契约 | ✅ 部分修复 |
| F-12 审计可观测性 | 新增 `reflow_unresolved_blocks` 指标；残余碰撞与 clamp 均有 warning；配合原有 `audit_page_geometry` 使用 | ✅ 改进 |

---

## 3. 关键实现细节

### 3.1 统一 wrapped 布局预测

`pdf2zh/v3/magicpdf_renderer.py` 新增：

- `_wrap_text_lines(text, max_w, effective_font, fs)`：纯换行计算。
- `_wrap_stack_height(n_lines, fs)`：`0.85fs + (n-1)*1.4fs`。
- `_plan_wrapped_layout(...)`：返回 `draw_fs / lines / shrink_mode / stack_height`，完整复刻原有 shrink → deep shrink → best-effort → degenerate 语义；`_insert_text_wrapped` 现在只消费这份计划并负责绘制/stats/log。

`_entry_extent(entry, fontname="china-ss")` 的 wrapped 分支：

- 若计划能装进声明框：`top = by1 + 0.15*draw_fs`，`bottom = by1 - 0.85*draw_fs - (n-1)*1.4*draw_fs - 0.25*draw_fs`；
- 若缩到底仍装不下：回到声明框下沿，让 renderer 自己按 `avoid` 决策扩框/显式溢出（避免把邻居提前推走而破坏 `test_wrap_no_drop` 的扩框阻塞契约）。

### 3.2 新页级重排求解器

`_reflow_page_entries(entries, page_height, stats=None, *, fontname="china-ss", has_source=False)`：

1. 过滤：只保留 `_is_drawable_reflow_entry` 且几何可算的条目；不足 2 个直接返回原列表。
2. 排序：按源几何顶边降序（稳定保留 plan 顺序）。
3. 扫描：对每个条目计算它与已放置块中“水平重叠且需要在其下方”的最大位移 `required`。
4. 可移动块：`delta = min(required, bottom-floor, 120)`；下移后更新 `top/bottom`，计入 `reflow_shifted_blocks`。
5. 不可移动 preserve 块：不移动，只记为 unresolved。
6. `delta < required`：计入 `reflow_shift_clamped` 和 `reflow_unresolved_blocks`。
7. `dst_box` 与 commands 同步平移；`list_items` / `toc_commands` 的命令副本也同步平移并深拷贝命令字典，input 不受污染。

### 3.3 fixup 防误移

`pdf2zh/v3/render_takeover.py`：

- `_estimate_translated_lines`：按段落 `\n` 分别估算行数。
- `_wrapped_fits_after_shrink`：懒加载调用 `magicpdf_renderer._plan_wrapped_layout`，如果非命令块经收缩后能装在 `dst_box` 内则 `keep`。
- 已定版 flow（`layout_ok=True` 且无 overflow）继续 keep；真正溢出的 flow/文本仍按既有 `shift_down` 逻辑处理，并保持 commands 同步平移。

---

## 4. 测试与验证结果

### 4.1 新增回归测试

新增 `tests/test_page_reflow_fixes.py`（13 项），覆盖：

- 并排/贴边块不下推（F-01）
- preserve 块不可移动 + 后续块绕开；空块、无 commands TOC 不参与（F-02）
- fixup 下移上块后仍保持源阅读顺序（F-03）
- wrapped 标题真实下伸部进入 extent 并推开下方段落（F-04）
- 页底夹取计入 clamped + unresolved（F-05）
- 兼容命令副本同步平移且不改输入（F-11）
- avoid 使用 post-reflow 条目 + 真实 extent（F-07）
- fixup 不再误移可收缩标题（F-08）
- 端到端渲染后标题中文顺序正确（F-03/F-08）

### 4.2 测试运行结果

- 核心回归（2026-12-26）：
  - `pytest`（page_reflow、fixes、magicpdf_renderer/fix3、fixup、newline、wrap_no_drop、cjk_line_wrapping、flow_sidechannel、adaptive/list layout、ocr_scan_defects、flight_recorder）：**204 passed, 65 subtests passed**
  - 架构/语义/布局相关 19 个测试文件：**352 passed**
  - 合并定向回归（不重复计数）：全部通过
- 真实 50 页计划离线复算（`doc/7p9-reflow-verify50`）：
  - 对**旧 fixup 输出计划**直接渲染：`pages_with_overlap: 0`、`spans_outside_page: 0`、`reflow_shifted_blocks=82`、`reflow_pages=20`、`reflow_shift_clamped=1`、`reflow_unresolved_blocks=7`
  - 对**还原为 fixup 前**的计划重新走 `fixup_render_plan → render_plan_to_pdf`：
    - `fixup: shifted=0, overflowed=0, preserved=44`
    - `pages_with_overlap: 0`、`spans_outside_page: 0`
    - `reflow_shifted_blocks=70`、`reflow_pages=17`、`reflow_shift_clamped=1`、`reflow_unresolved_blocks=7`
    - 第 1/3 页标题顺序恢复为源顺序（《……的艺术》在“多处理器编程”上方）

> 注：`reflow_unresolved_blocks=7` 来自 preserve 背景区域（公式/代码）与上方译文块的源几何重叠；这些块不可移动，指标已显式告警而非静默吞掉。后续如需消除，应进入跨页/重排策略（保留区域避让或分页）而非移动 preserved 块。

---

## 5. 后续建议（非本次阻断项）

1. **清理双实现**：将 `semantic/layout/global_recovery.py` / `packer.py` 与生产 `_reflow_page_entries` 统一，或在模块文档中明确“未接入生产”并删除未使用入口，避免后续维护再次分叉。
2. **文本层清理策略**：若产品要求复制/搜索只得到译文，需要另开需求引入真正的 redaction，而不是白矩形覆盖；当前按既有测试契约保留背景原文文本层。
3. **可读性策略**：深缩至 5pt 的绝对下限保持不变；建议新增相对原字号下限/可读性告警，并优先扩框或跨页。
4. **跨页恢复**：接入 `page_break_executor` / `global_recovery` 的跨页 continuation 能力，处理页底夹取后的残余碰撞。
