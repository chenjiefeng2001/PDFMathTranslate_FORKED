# PDF 重排（Reflow / Relayout）实现审计报告

- 审计对象：magicpdf 解析/渲染链路中的 PDF 重排实现，重点是页级纵向重排 `_reflow_page_entries`、渲染前修正 `fixup_render_plan`、FlowText 自适应排版与 `_insert_text_wrapped` 回退路径。
- 代码基线：`a89fa8c0`（2026-12-22）
- 方法：静态代码审计 + 50 页真实渲染计划离线复算 + 最小化复现用例 + 定向测试。
- 定向测试：`python -m pytest -q tests/test_page_reflow.py tests/test_magicpdf_renderer.py tests/test_magicpdf_render_fix3.py tests/test_v3_render_takeover_fixup.py tests/test_newline_contract.py tests/test_flow_sidechannel.py tests/test_magicpdf_adaptive_layout.py tests/test_magicpdf_list_layout.py` → **93 passed**。

---

## 1. 结论摘要

页级重排的核心目标——“译文比源框高时把后继块向下推，而不是压上去”——在**单栏、以段落为主**的语料上是有效的：

| 指标（`doc/7p9-reflow-verify50`，当前代码离线重算） | 结果 |
|---|---|
| 叠印页（reflow OFF → ON） | 12 → **1** |
| 越界 span | 0 |
| 真实内容丢失 | 0（`audit.json`） |
| 被移动块 | 121（其中至少 8 个实际不会被绘制） |
| 触发上限的块 | 1 |
| `fit_shrunk` | 104 |

但当前实现**不是通用的版面重排引擎**，存在会影响真实文档正确性的结构性缺陷：

1. **完全忽略水平重叠**：双栏/并排块会被误判碰撞并被下推。
2. **不区分可移动块与保留块/空块**：`figure/formula/code/table` 等 `preserve_float` 块、空文本块也会被移动并参与级联，统计量也被虚增。
3. **阅读顺序可能被反转**：`fixup` 的碰撞盲下移 + `reflow` 按“当前顶边”重排，真实 50 页样本第 1/3 页标题行顺序已被颠倒。
4. **实际绘制范围建模不准确**：有预排命令的 flow 块按命令估高；标题/脚注等 legacy wrapped 块按源框估高。legacy 路径的真实字形下伸部超出估高，导致残留叠印（第 20 页“简介”压住正文）。
5. **页底夹取不是“显式失败”**：因页底余量而减少位移时不计入 `reflow_shift_clamped`，会静默留下重叠。
6. **存在两套互不接通的重排实现**：生产链路只用简化的 `_reflow_page_entries`；`semantic/layout` 下更完整的 `page_flow`/`page_shift`/`global_recovery`/`packer` 与 `v3/relayout_engine.py` 均未接入主链路（只被测试或实验路径引用）。

结论：**核心思路可用，但当前页级重排只适合单栏、以 FlowText 段落为主的受控语料；扩展到通用 PDF（尤其双栏论文、含公式/图表保留块、标题与脚注较多的文档）前必须先修复 F-01～F-05。**

---

## 2. 当前生产链路与数据流

主入口在 `pdf2zh/magicpdf_cli.py:1549-1586`：

```
magicpdf / MinerU / Marker 解析结果
   ↓ bridge.to_document_model / ingestion.bridge
DocumentModel（BlockModel: text + bbox + lines + metadata）
   ↓ translate_document()
   ├─ flow 段落：block_translation_unit → flow payload（仅 kind == "paragraph"）
   ├─ list / toc：结构化 payload
   └─ preserve：原文保留
   ↓ render_plan_from_model()                       (v3/document_model.py:770)
render_plan[]  {src_box, dst_box, translated, font_size, render_payload, ...}
   ↓ fixup_render_plan()                            (v3/render_takeover.py:149)
   ├─ preserve_float / preserve kinds → dst_box = src_box
   ├─ flow 已定版且 layout_ok → keep
   └─ 其余（主要是 heading）按字符宽度估算溢出，直接 shift_down
   ↓ render_plan_to_pdf()                           (v3/magicpdf_renderer.py:1297)
   1) show_pdf_page 原页作为背景层
   2) _erase_plan：按 src_box 画白矩形（一次性前置）
   3) _reflow_page_entries：按当前顶边排序、页级纵向重排 (line 1411)
   4) 分派绘制：
      - list/toc commands
      - flow commands（不重排，直接落笔）
      - legacy wrapped：_insert_text_wrapped（收缩/深缩/扩框/溢出/裁剪）
   5) audit_page_geometry：统计越界与 span 叠印
```

### 2.1 实际进入 FlowText 的块类型（50 页样本）

`render_plan_from_model` 只在 `_kind == "paragraph"` 时映射为 `flow`（`document_model.py:792`）。样本中：

| 块 kind | 数量 | render_payload 形态 | 走的排版路径 |
|---|---:|---|---|
| paragraph | 274 | flow + commands | FlowText / adaptive_layout |
| heading | 88 | heading，无 commands | legacy `_insert_text_wrapped` |
| toc | 27 | toc，无 commands（无结构化条目） | legacy wrapped |
| formula / code | 38 | preserve | 背景保留（仍被 reflow 计高/移动） |
| figure | 6 | figure | 背景保留 |
| references | 8 | references，无 commands | legacy wrapped |
| footnote | 7 | footnote，无 commands | legacy wrapped |
| abstract / list | 2 | 无 commands | legacy wrapped |

也就是说，**翻译后的 heading、footnote、abstract、references 全部绕过语义排版层**，走另一套独立的 shrink/expand 规则；两套规则对高度和字号的估计并不一致。

### 2.2 未接入主链路的重排模块

- `pdf2zh/semantic/layout/page_flow.py`：检测碰撞时检查 `h_overlap`、`u_top < l_top`、保留区域、内联包含（line 436-445）。
- `pdf2zh/semantic/layout/page_shift.py`：有界级联、preserved 不可移动、receiver-at-final floor、页底溢出保护。
- `pdf2zh/semantic/layout/global_recovery.py`：SHIFT_DOWN + 跨页 BREAK/continuation 的收敛循环。
- `pdf2zh/semantic/layout/packer.py`：空白压缩/重新锚定。
- `pdf2zh/v3/relayout_engine.py` + `render_adapter.py`：V6 RelayoutEngine / HTML-float 渲染器；仅被 `operators.py` / `transformation_pipeline.py` 引用，magicpdf CLI 不使用。

静态搜索结果：生产代码中没有任何非定义处调用 `global_recovery()`、`apply_packing()`、`apply_page_shifts()`；`_reflow_page_entries` 是唯一真正生效的页级重排。这是一个明显的“实现分叉/真相源不唯一”问题。

---

## 3. 核心算法细读

### 3.1 `_entry_extent`（`magicpdf_renderer.py:959`）

- 对带 `render_payload.commands` 的条目：`top = max(cmd.y)`，`bottom = min(cmd.y) - font_size`。
  - 命令 `y` 实际是 **box-top anchor**；渲染时基线为 `(page_height - y) + 0.85*fs`。因此真实字形范围约为 `[y-0.65fs, y-1.05fs]`。当前估算把顶部算高了 `0.65fs`（偏保守，可能制造额外空隙），底部多减了约 `0.05fs`。
- 对无 commands 的 wrapped/legacy 条目：`top = by1`，`bottom = by0 - (n-1)*fs*1.4`。
  - 假设“单行时占满整个源框高度”。真实渲染是基线下移 `0.85fs`，CJK 字体下伸部可能显著超出源框底部（见 F-04）。
- **没有过滤空文本/不绘制条目**：只要 box 合法就返回区间（第 36 个空块与 44 个 preserve 块也会参与重排与统计）。

### 3.2 `_reflow_page_entries`（`magicpdf_renderer.py:1014`）

算法：

1. 过滤出 `_entry_extent` 可计算的条目；少于 2 个直接返回。
2. 按 `top` 降序排序（`line 1056-1060`）。
3. 顺序扫描，维护 `limit` = 当前已占用区域的最低可用下沿；若 `top > limit - _REFLOW_MIN_GAP(1.0)` 则计算 `delta` 并 `_shift_entry_down`。
4. 位移夹取：
   - 若下移后会低于页底 `floor = _REFLOW_BOTTOM_MARGIN(2.0)`，则减少 `delta`（`line 1089-1090`）；
   - 若超过 `_REFLOW_MAX_SHIFT(120.0)`，截断并 `clamped += 1`（`line 1091-1093`）。
5. `_shift_entry_down` 只平移 `dst_box` 与 `render_payload.commands[*].y`，不修改 `src_box`；返回新列表/新字典（浅拷贝 + commands 新字典）。

关键缺口：

- 排序键只有纵向 `top`，**没有 x 轴/分栏判断**；
- 没有 `kind` / `render_fixup` / `_entry_text` 过滤；
- 不是按原始阅读顺序（plan 顺序）求解，而是按（可能已被 fixup 改变过的）当前顶边排序；
- 页底夹取减少位移时不计入 `clamped`；
- 不具备跨页断页能力，只能“往下挤”。

### 3.3 `fixup_render_plan`（`render_takeover.py:149`）

- `preserve_float` / preserve kinds → `dst_box = src_box`，不参与位移。
- 已定版且 `layout_ok=True` 的 flow → `keep`。
- 其他块（含所有 heading、无 commands 的 toc/list/footnote 等）用字符宽度估算行数：
  `est_height = max(fs, (est_lines - 1)*1.4fs + fs)`；若 `est_height > box_h * 1.25`，按 `overflow_lines * line_h` 直接整体下移。
- **没有碰撞检测/阅读顺序约束**；且估算忽略了：
  - 译文中的 `\n` 硬换行；
  - 后续 legacy renderer 的自动 shrink（可把多行压成一行）；
  - 实际绘制字体宽度与 `china-ss` 的差异。

### 3.4 两套 overflow 恢复策略

| 路径 | 触发 | 策略 | 代价 |
|---|---|---|---|
| FlowText（仅 paragraph） | 超出框高/宽 | WRAP → SHRINK（0.85 步长，最多 12 步，下限 5pt）→ CLIP | 长文可缩到 5pt 或截断 |
| Legacy wrapped（heading/toc/footnote/...） | 宽度放不下 | `_WRAP_SHRINK_STEPS` 0.55 下限 → `_WRAP_DEEP_SHRINK_STEPS` 到 5pt → 向下扩框（避让 `dst_box`）→ 显式溢出保留 → 页底裁剪 | 字号可缩到 5pt；扩框避让用的是**预重排旧坐标** |

`_CJK_BREAK_AFTER` / `_CJK_NO_LINE_START` 在 `magicpdf_renderer.py:670-672` 有定义但全文件未使用：中文断行的避头尾规则实际未实现，逐字断行会允许标点出现在行首/行尾。

### 3.5 交互顺序问题

`render_plan_to_pdf` 的实际顺序是：**擦除 → reflow → 绘制**。擦除使用 `src_box`，因此 reflow 不会影响擦除区域；但：

- `_insert_text_wrapped` 的 `avoid` 参数传入的是 `by_page[pno]`（`line 1615-1617`），即 **reflow 前的原始条目**，不是 `page_entries`。被 reflow 下推的块真实位置已经变化，legacy 块扩框时的避让框却是旧位置。
- `fixup` 已经下移过的块，在 reflow 中又被按新的 top 排序，进一步导致阅读顺序反转。

---

## 4. 量化验证与真实样本证据

### 4.1 50 页样本现状（`doc/7p9-reflow-verify50/output`）

当前代码重算：

```
stats: pages=50 blocks=879 glyphs=25815
reflow_shifted_blocks=121  reflow_pages=23  reflow_shift_clamped=1
fit_shrunk=104  fit_shrunk_deep=0  box_expanded=0  wrap_clipped_page=0
audit: spans_outside_page=0  pages_with_overlap=1 (page 20: 1 pair)
```

被移动的 121 个条目按 kind 分布：

| kind | 数量 |
|---|---:|
| paragraph | 60 |
| heading | 27 |
| toc | 23 |
| formula（preserve!） | 6 |
| footnote | 4 |
| code（preserve，空文本） | 1 |

按 fixup 状态：`keep=107`、`shift_down=7`、`preserve=7`。其中：
- **7 个 `render_fixup="preserve"` 的公式/代码块被移动**（如 `p32_1` 移动 55.55pt、`p32_3` 移动 43.49pt、`p44_11` 移动 29pt）；
- **1 个空段落 `p20_1` 被移动 74.72pt**；
- 因此 121 的“已移动块”计数中至少有 8 个实际不会被绘制。

### 4.2 真实文档中的错误行为

**（1）双栏/并排误判（F-01）**

当前计划中找出 4 对“纵向区间相交但水平完全不重叠”的块：

| 页 | pair | 纵向重叠 | 水平重叠 | 结果 |
|---|---|---:|---:|---|
| 4 | `p4_15`(list, x83..232) / `p4_17`(heading, x327..412) | 31pt | -95pt | `p4_17` 被下推 32pt |
| 20 | `p20_0`(heading) / `p20_1`(空段) | 6pt | -187pt | 空块与标题互相影响 |
| 38 | `p38_0`(heading) / `p38_1`(figure) | 24pt | -136pt | 无水平交集的块参与级联 |
| 44 | `p44_10`(formula) / `p44_11`(formula) | 12pt | -41pt | 公式编号被下推 29pt |

最小复现：左右两列相同顶边各放 2 行 10pt flow 块，调用 `_reflow_page_entries([a,b],666,{})` → `reflow_shifted_blocks=1`，右列被推 25pt。

**（2）preserve/空块被移动（F-02）**

最小复现：上方 flow 块与一个 `render_path="preserve_float"` 的 figure 块重叠 → `_reflow_page_entries` 把 figure 的 `dst_box` 下移 61pt（`reflow_shifted_blocks=1`）。在带背景模式下 figure 不被重画，源图仍留在原位，但它的“新下沿”会继续压迫下方所有块，制造无意义位移。

**（3）标题阅读顺序反转（F-03/F-08）**

真实样本第 1 页：

```
p1_0 "The Art of"        src [305,554,460,593]  → fixup 估计溢出 → dst [305,507.38,460,546.38]
p1_1 "Multiprocessor\nProgramming" src [237,482,461,557] → keep
```

`p1_0` 译文“《……的艺术》”被 fixup 估算为 2 行而整体下移 46.62pt；实际 legacy wrapped 路径把它收缩成 22pt 单行。随后 reflow 按 top 排序时 `p1_1`(557) 高于 `p1_0`(546.38)，把 `p1_0` 再推到 `[305,442,460,481]`，结果渲染后的中文顺序是：

```
"多处理器编程"      PDF y 103..143
"《……的艺术》"      PDF y 180.7..207.1   ← 本应在上一行，却跑到了下面
```

第 3 页同样复现。现有测试只检查叠印/内容存在，不检查阅读顺序。

**（4）legacy wrapped 估高不足导致残留叠印（F-04）**

第 20 页唯一残留叠印：

```
p20_0 heading "简介"   box [118,549,233,572], fs 24.56, 无 commands
p20_2 paragraph        src [118,394,456,476], commands top=476
```

reflow 把 `p20_0` 下移到 `top=490.28, bottom=467.28`，按 box 估算与 `p20_2`(top=476) 之间还有约 3.3pt 间隙；但 legacy wrapped 实际绘制基线在 `top+0.85*fs`，CJK 字体 span 的下伸部伸到 PDF y≈201.5，而 `p20_2` 首行从 y≈198.2 开始 → 真实叠印 3.3pt。`_entry_extent` 对这种块只看源框高度，无法预测真实渲染范围。

**（5）页底夹取静默失败（F-05）**

最小复现：页高 150，a 的区间 `140..88`，b 的区间 `130..22`，b 需要下移 43pt 但页底只允许 20pt。返回结果：`reflow_shifted_blocks=1`，b 变为 `110..2`，与 a 仍重叠（110 > 87），但 `reflow_shift_clamped` 缺失、无任何 warning。只有触发 120pt 上限才会计数（`line 1091-1093`）。

### 4.3 文本层残留问题

`show_pdf_page` 把整页源 PDF 作为背景 Form XObject 贴入，随后只画白色矩形覆盖 `src_box`。源文字对象仍留在内容流中：例如第 20 页输出 `get_text()` 的开头仍是原文 “Introduction / At the dawn of the twenty-first century...”，只是视觉上被白块遮住。后果：

- 搜索、复制、文本抽取、无障碍阅读器会同时看到原文与译文；
- 下游内容丢失审计必须显式 `ignore` 背景 span，否则 41 页被误报为叠印（实测无 ignore 时 `pages_with_overlap=41`，ignore 后为 1）；
- 未真正删除源文字，产物体积变大。

---

## 5. 缺陷清单

| ID | 严重度 | 位置 | 问题 | 证据/影响 | 建议 |
|---|---|---|---|---|---|
| F-01 | **高** | `magicpdf_renderer.py:1056-1101` | 重排完全不检查水平重叠/分栏 | 真实样本 4 对非水平重叠块被当碰撞；`p4_17` 被推 32pt；双栏论文会被整栏错位 | 复用 `detect_collisions_from_placements` 的 `h_overlap` 判定，先按列聚类；仅同列块参与级联 |
| F-02 | **高** | 同上 `1052-1101`；`_entry_extent` `959+` | preserve 块、空文本块、不绘制块都参与排序/移动/计数 | 真实样本 7 个 preserve + 1 个空段被移动；最小复现 figure 被移 61pt；统计虚增 8 条 | 只让“会被绘制且允许移动”的条目进入重排；preserve/overlay/空文本作为不可移动障碍或直接排除；分别统计 drawn/moved |
| F-03 | **高** | `render_takeover.py:149-300` + `magicpdf_renderer.py:1056` | fixup 盲移 + reflow 按当前 top 排序，反转阅读顺序 | 第 1/3 页标题行顺序颠倒（“多处理器编程”跑到“《……的艺术》”上方） | 以 plan/源阅读序为求解顺序；fixup 不做碰撞盲下移，或下移后按原始顺序处理且禁止块越过原本在下方的块 |
| F-04 | **高** | `magicpdf_renderer.py:1002-1011`、`_insert_text_wrapped` 绘制路径 | legacy wrapped 条目估高使用源框而非真实渲染范围（基线 0.85em + 字体下伸部） | 第 20 页残留叠印；真实样本仍有 1 页重叠；标题/脚注全部走此路径 | 所有会绘制的文本先统一走同一排版器生成最终行命令；或 `_entry_extent` 与 legacy 渲染共享同一“预测最终布局（含 shrink/扩框/字体度量）”函数 |
| F-05 | **中** | `magicpdf_renderer.py:1087-1093` | 页底夹取减少位移不计入 `clamped`，静默留下重叠 | 最小复现仍重叠却只有 `reflow_shifted_blocks=1` | 任何因 floor 导致的残余重叠都计入 `reflow_shift_clamped`/`reflow_unresolved` 并告警；考虑接跨页/断页策略 |
| F-06 | **中** | `semantic/layout/*`、`v3/relayout_engine.py` | 两套重排实现并存，生产只用缺少关键不变量的简化版 | `global_recovery`/`apply_packing`/`apply_page_shifts` 只在测试/导出；生产缺 h-overlap、preserve 屏障、receiver floor、页底溢出处理 | 选定唯一权威实现；把语义层的检测/执行器接入 `render_plan_to_pdf`，或把其不变量移植进 `_reflow_page_entries` 并删除/降级实验入口 |
| F-07 | **中** | `magicpdf_renderer.py:1608-1617` | legacy 扩框避让使用 `by_page[pno]`（reflow 前旧位置），且只取 `dst_box` 不取实际落笔范围 | reflow 后块 B 已下移，A 扩框仍按 B 旧位置/旧框判断 → 可能覆盖 B；反之也会过度拦避 | 传入 reflow 后的 `page_entries`，并使用实际绘制 extent（commands/预测行框）而非 `dst_box` |
| F-08 | **中** | `render_takeover.py:210-270` | fixup 溢出估算粗：忽略 `\n`、忽略后续 shrink、按 `font_size*1.4` 估算整行数、25% 容差 | `p1_0` 被误判 2 行下移 46.62pt，实际收缩成单行 22pt；造成 F-03 的上游诱因 | 把 heading/footnote 等也纳入统一 FlowText 排版后再决定是否 shift；至少用真实换行/字号收缩预测；fixup 与 reflow 合并为一次全局求解 |
| F-09 | **中** | `render_plan_to_pdf` `show_pdf_page` + `_erase_plan` | 原文只是被白矩形遮盖，文本层仍保留原文 | 第 20 页 `get_text()` 仍抽出完整英文；无 ignore 时审计从 1 页误报成 41 页 | 若要求文本层干净，改用 redaction/真正移除源文字对象；否则在产物契约和审计中明确“原文文本层保留”并隔离 |
| F-10 | **中低** | `magicpdf_renderer.py:397-470` | 深缩可把字缩到 5pt 绝对下限，无相对下限；legacy 路径只做收缩/扩框 | 文档记载 16.65pt→8.32pt、15.95pt→5.58pt；可读性显著下降 | 增加相对下限（如不低于原字号 60%~65%），优先扩框/分页，超限时显式标记 `readability_alert` |
| F-11 | **低** | `magicpdf_renderer.py:670-672,862-872`；`flow_sidechannel.py:63-125` | 断行避头尾常量定义但未使用；flow 命令 y=box-top、list/toc 命令 y 无 0.85 偏移，多套 y 语义并存；`_render_flow_commands` 返回 list 但注解 `-> None`；legacy `build_document_model` 的 `baseline=line.y0` 与 renderer 的 box-top 语义冲突 | 中文标点可能落在行首；跨路径推理容易出错；legacy pdfminer 路径首行可能整体下移 ~0.85em | 统一命令 schema 的 y 语义并加类型/集成测试；实现或删除避头尾常量；修正注解与 baseline 语义 |
| F-12 | **低** | `magicpdf_renderer.py:1215-1294` | 审计口径有限：`_OVERLAP_MIN_PT=3`、只统计 span bbox 交叠；不检测阅读顺序、栏保持、字号可读性、源文本残留；O(n²) | 第 1/3 页顺序颠倒未被审计发现；背景文本被忽略后 41→1 页 | 增加顺序反转、双栏保真、最小字号、文本层重复、残余重叠统计；输出按块归因而不只页数 |

---

## 6. 测试覆盖评估

### 已覆盖（且本次全部通过）

- `tests/test_page_reflow.py`：基本碰撞下推、级联、页底夹取、120pt 上限计数、输入不可变、水平几何不变、render 循环接线、所有行仍存在。
- `tests/test_magicpdf_render_fix3.py`：box-top 到 baseline 锚定、擦除用 `src_box` 且先于所有文字。
- `tests/test_newline_contract.py`：`\n` 不允许直接传入 `insert_text`。
- `tests/test_v3_render_takeover_fixup.py`：fixup 方向、`preserve_float`、commands co-shift。
- `tests/test_flow_sidechannel.py` / `test_magicpdf_adaptive_layout.py` / `test_magicpdf_list_layout.py`：FlowText / adaptive / list 路径。
- `tests/test_global_recovery_7f9.py`、`test_page_shift_7f8d.py`、`test_layout_packer_7g2.py` 等覆盖的是**未接入生产**的语义层实现。

### 明显缺口

1. 双栏/并排块不移动（F-01）；真实样本已存在反例。
2. `preserve_float` / `render_fixup="preserve"` 不可移动（F-02）。
3. 空文本块/不绘制块不参与重排（F-02）。
4. fixup 后阅读顺序不反转（F-03）。
5. legacy wrapped 真实绘制范围与 `_entry_extent` 一致（F-04）。
6. 页底夹取导致的残余重叠必须计数/告警（F-05）。
7. reflow 后 legacy 扩框避让使用最终几何（F-07）。
8. fixup 估算不产生 false shift（F-08）。
9. 多栏/标题/脚注丰富语料的端到端黄金测试，且把“残余叠印页”作为回归门槛（目前只锁定了目标书 50 页，且该语料是单栏教材）。
10. 审计指标对阅读顺序、字号下限、文本层重复的覆盖（F-12）。

---

## 7. 修复建议（按优先级）

### P0（正确性，必须先做）

1. **合并为单一求解阶段**：先生成所有可绘制块的最终行命令（flow、heading、footnote、abstract、references 等全部走统一 FlowText/adaptive，或至少统一成“最终行几何”模型），再执行一次页级碰撞求解。禁止“fixup 先盲移，reflow 再按新 top 排序”。
2. **重排过滤器**：
   - 只移动 `_entry_text` 非空且会被绘制的块；
   - `render_fixup == "preserve"` / `render_path == "preserve_float"`（figure/formula/code/table/image）作为不可移动障碍，不移动、不消耗 `reflow_shifted_blocks`；
   - `overlay` 路径按契约不参与正文流重排（或明确取消 overlay 语义）。
3. **碰撞判定加水平条件**：至少复制 `semantic/layout/page_flow.py:436-445` 的 `h_overlap` + `u_top < l_top` + inline containment 逻辑；进一步按列聚类，双栏文档分别重排各列。
4. **保持阅读顺序**：按源/plan 顺序（或源 top）求解，不允许一个块被推到原本位于其下方的块之后；fixup 的 `shift_down` 必须感知后继块，或将 shift 也并入全局求解。
5. **准确估高**：`_entry_extent` 与绘制出口共享同一函数；legacy wrapped 路径必须按真实基线（`top+0.85fs`）、字体下伸部、实际 shrink 后字号与换行行数计算；如有扩框/溢出，先得到最终布局再参与碰撞求解。
6. **残余重叠显式化**：页底 floor 减少位移或 120pt 上限截断统一记录 `reflow_shift_clamped` / `reflow_unresolved` 并 warning；验收口径改为“渲染后 `pages_with_overlap == 0` 或有明确 unresolved 记录”。

### P1（一致性/可维护性）

7. **统一重排实现**：对接 `semantic/layout/page_flow` + `page_shift` / `global_recovery`（已有测试），或将其核心不变量移植进 `magicpdf_renderer` 并删除/归档未用路径，避免两套真相源继续漂移。
8. **修正 `avoid` 几何**：`_occupied_translation_boxes` 接收 `page_entries`（reflow 后），并使用实际绘制 extent；`block_id` 去重改为条目身份。
9. **修正 fixup 溢出估算**：处理 `\n`、使用统一排版结果；对 heading 等不要再“估算后盲移”，先运行 renderer 同源布局；去掉或收紧 `box_h * 1.25` 容差。
10. **文本层策略**：如果产物要求可复制/可搜索文本干净，改用 redaction 移除源文本；如果保留背景文本层，把它写成显式契约并让所有审计/下游工具一致处理。
11. **可读性下限**：深缩增加相对原字号下限与 `readability_alert` 统计；优先扩框/跨页，避免 5pt 文本。

### P2（观测与细节）

12. 补齐 F-11/F-12：统一 command y schema、实现/删除 CJK 断行常量、修正返回类型注解、legacy baseline 路径；审计新增顺序反转/双栏保真/最小字号/文本层重复指标，优化 O(n²)。
13. 增加对应回归测试（见 §6 缺口 1-10），并把当前 50 页残余的第 20 页叠印作为必须修复的已知失败用例。

---

## 8. 复现命令（本次审计使用的核心复算）

```powershell
# 定向测试
python -m pytest -q tests/test_page_reflow.py tests/test_magicpdf_renderer.py `
  tests/test_magicpdf_render_fix3.py tests/test_v3_render_takeover_fixup.py `
  tests/test_newline_contract.py tests/test_flow_sidechannel.py `
  tests/test_magicpdf_adaptive_layout.py tests/test_magicpdf_list_layout.py

# 50 页计划重算：reflow 统计 + 真实渲染 audit
# （对 doc/7p9-reflow-verify50/output/**/*_render_plan.json 调用 _reflow_page_entries，
#   并调用 render_plan_to_pdf + audit_page_geometry）
```

审计结论：**当前 PDF 重排是一个有效但范围受限的页级下推原型；其核心假设（单栏、译文段落到行命令、无保留块参与）在生产样本中已被多个真实反例打破。建议按 P0 先修正碰撞维度、可移动性、顺序与真实绘制范围建模，再将其提升为通用 PDF 重排实现。**
