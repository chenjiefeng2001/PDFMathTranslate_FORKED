# 目录页（TOC）重排实现审计与迭代修复报告

- 依据：`doc/pdf_reflow_audit_report.md` / `doc/pdf_reflow_fix_plan.md`
- 基线：`a89fa8c0` + 上一轮页级重排修复
- 状态：**已完成审计并实施修复，回归通过**

---

## 1. 审计结论

目录页在当前生产链路（magicpdf/MinerU → DocumentModel → render_plan → fixup → render）中存在一条**结构性断链**：

1. `split_toc_blocks` / `annotate_toc_scan` 只写入 legacy 字段
   `toc_number / toc_title / toc_page / toc_scan`，**不写 `metadata["toc_entries"]`**；
2. `render_plan_from_model` 只要看到 `block.kind == "toc"`，就把 payload 固定成
   `kind="toc"` + 空 commands（因为 `toc_commands` 为空）；
3. 渲染器 `magicpdf_renderer` 进入 `payload_kind == "toc"` 分支后调用
   `_render_toc_commands([])` —— **一笔不画**；`_erases_source_region` 又因
   命令为空返回 False，于是背景原目录保留、翻译后的目录文字全部丢失。

在真实 50 页样本的 page 6 上复核：

- 27 个 `kind="toc"` 块全部 `render_payload.commands == []`；
- 该页实际新绘 span 只有 7 条（来自 heading "Contents" 与一个 references 块兜底），
  27 个 TOC 块的译文没有任何一条落笔；
- 同时发现下列目录页专属缺陷：

| ID | 严重度 | 问题 |
|---|---|---|
| TOC-01 | **高** | legacy TOC 元数据无 structured `toc_entries` → TOC 分支空命令，译文不落笔 |
| TOC-02 | **高** | legacy `toc_title` 与页码粘连（`protocol8` / `The moral .9`），页码会进入翻译器/重复 |
| TOC-03 | **高** | 合并 TOC 块中的无编号/罗马页码条目无法切分（`Preface .xv`、`Acknowledgmentsxix`），整块被当 references 普通段落翻译渲染 |
| TOC-04 | **高** | TOC SHRINK 的 settled 字号未进入命令、渲染器也不读 command `font_size` → 仍按块字号绘制，溢出/叠压页码列 |
| TOC-05 | **中** | 多行标题换行后，continuation 行仍从 `y-lh` 开始，与第 2 行标题重叠 |
| TOC-06 | **中** | TOC 布局默认用 0.5em 估算宽度，真实渲染用 Helvetica/中文字体实际度量 → `CHAPTER 1` 等编号与标题重叠、leader 起点偏移 |
| TOC-07 | **中** | TOC 命令的 `y` 是 baseline，但 `_entry_extent` 按 flow 的“box-top anchor”算高度 → 紧排 TOC 行被 reflow 误判碰撞并整体下推 |
| TOC-08 | **低** | 生产 TOC 未按源行高限制推断字号，紧排行距下大字号会与相邻条目 span 叠压 |
| TOC-09 | **高** | 单行 TOC 块（无 3+ 点 leader、页码与标题粘连或空列）不会进入 `annotate_toc_scan` 自扫描，仍按普通段落翻译页码 |
| TOC-10 | **中** | `fixup_render_plan` 对已定版 list/toc 命令仍做整块文本长度估算，可能把整条 TOC 块误判溢出并整体下移 |
| TOC-11 | **低** | continuation 列表中的空字符串会占用行号槽位，导致非空 continuation 多下移一行 |

---

## 2. 修复方案与落地

### TOC-01：legacy metadata → structured entry 桥接

`pdf2zh/v3/toc_sidechannel.py` 新增：

- `entry_from_legacy_block(block, page_width)`：
  - 从 `toc_number / toc_title / toc_page` 构建标准条目 schema；
  - `title_x` 取块/首行 x0；`page_x` 优先取右侧页码 span 的 x0，否则按右缘与页码字数估算；
  - 检测标题与页码之间的 leader 字符；
  - `bbox / indent / level / page_number` 全部来自既有几何/metadata，不重推 level 几何。
- `ensure_legacy_toc_entry(block, page_width)`：仅在无 `toc_entries` 时补一条条目。

接入点：

- `canonical_page.annotate_toc_scan`：已有 `toc_number`/`toc_title` 的块补条目；新识别块也补；
- `canonical_page.annotate_toc`：legacy toc dump 标注后同样补条目；
- `toc_analyzer.split_toc_blocks`：拆分后立即为每个新块补条目。

后续 `translate_toc_entries` 只翻译 `title_only`，页码/编号/leader/几何全部 PRESERVE；
`render_payload` 获得非空 commands，TOC 分支真正落笔。

### TOC-02：标题清理

- `_clean_legacy_title(title, number, page)`：
  - 去掉与标题粘连的尾部页码 label；
  - 清除尾部 leader 点符/空白；
  - 若标题仍带开头编号且与 `number` 重复则剥离；
  - 保证 `title_only` 不含页码（样本 `The moral .9` → `The moral`、`protocol8` → `protocol`）。

### TOC-03：几何页码 + 无编号 TOC 行

`pdf2zh/v3/toc_analyzer.py`：

- `_span_geometric` 页码列支持数字与罗马数字（`xv/xix/xxi`）；
- `split_merged_block`：
  - 逐行取 `geo_page`；当文本解析未带页码但几何列命中时，补 `page` 并从标题中剥离尾部页码；
  - 对 `kind in ("toc", "references")` 的块允许无编号但具备几何页码列的行成为条目（`Preface .xv`、`Acknowledgmentsxix` 等）；
  - 保留 `test_split_with_non_numbered_preface_rows` 的 legacy 行为（该测试走 `split_merged_toc_paragraphs`，不受影响）；
  - `split_toc_blocks` 按 `ent["line"]` 精确定位源 `LineModel`，保留 spans 几何，并调用 `ensure_legacy_toc_entry`。

### TOC-04：SHRINK 字号贯通

- `semantic/layout/toc_layout.py::toc_layout_commands` 为每条命令写入 settled
  `font_size`（title 用 `res.title.font_size`，number/leader/page 用各自 LayoutResult）；
- `semantic/renderer/list.py::RenderCommand` 增加可选 `font_size`，`to_dict` 在 >0 时输出；
- `magicpdf_renderer._render_list_commands` 优先使用每条 command 的 `font_size`，
  否则回退块级字号 → TOC/LIST 的 SHRINK 真正在 PDF 生效。

### TOC-05：continuation 行垂直位置

`semantic/layout/toc_layout.py`：

- continuation 行改为 `y - (title_lines + k) * line_height`，多行标题换行后继续排在标题最后一行之下，不再覆盖第二行标题。

### TOC-06：字体准确度量

`pdf2zh/v3/toc_render_sidechannel.py`：

- 新增 `_default_toc_measure`：纯 Latin 用 `helv` 实际度量，含 CJK 用 `china-ss` 实际度量，镜像渲染器 `_resolve_effect_font`；
- `build_block_toc_payload` 默认使用该 measurer；`TocRenderer` 的默认估算行为保持不变（既有 `test_toc_default_measurement_equivalent_to_estimate` 契约）；
- `build_block_toc_payload` 的 `size` 缺省从块 metadata/首行行高推断，不再一律固定 10pt。

### TOC-07：TOC baseline 的 reflow extent

`pdf2zh/v3/magicpdf_renderer.py::_entry_extent`：

- 对 `payload.kind in ("list", "toc")`，command `y` 是 baseline（`page_height - y` 落笔），改为：
  - `top = max(y + 0.75 * cmd_font_size)`
  - `bottom = min(y - 0.15 * cmd_font_size)`
- 紧排的普通 TOC 行不再被误判碰撞；多行换行后的 TOC 条目仍会推开后续条目。

### TOC-08：按源行高限制 TOC 字号

- `_block_toc_font_size` 推断字号后按源首行高度 `0.85 * line_height` 封顶，避免紧排行距下字体度量 span 垂直互压。

### TOC-09：单行 TOC 块几何兜底扫描

`canonical_page.annotate_toc_scan` 在原有 3+ 点 leader 正则未命中时增加几何兜底：

- 要求首行存在右列页码 span（`_span_geometric`，数字或罗马数字），普通正文行（如 `1.5 times 3` 且无右列页码）不会误判；
- 用 `parse_entry_text` 解析编号/标题/页码；支持页码粘连标题、空列页码；
- 对 `kind in ("toc","references")` 的单个无编号行也支持（如 `Preface .xv`）；
- 解析后写入 `toc_*` 并立即 `ensure_legacy_toc_entry` 生成结构化条目。

### TOC-10：fixup 尊重已定版 TOC/LIST 命令

`fixup_render_plan` 将带 commands 的 `payload.kind=="toc"` / `"list"` 视为专用布局层已定版结果（与 flow `layout_ok=True` 同级），直接 `keep`，不再按 `translated` 整段长度粗估导致整块 TOC 被误下移。

### TOC-11：空 continuation 不占行号

continuation 行号按实际发射序号递增，空字符串被跳过且不消耗垂直槽位。

---

## 3. 回归与验证

新增 `tests/test_toc_reflow_fixes.py`（13 项），覆盖：

1. legacy 粘连页码清理 + 几何透传；
2. 无 leader 粘连页码清理；
3. `annotate_toc_scan` 自动补 `toc_entries`；
4. 混合无编号/罗马页码/编号的 references 合并块切分为 6 条 TOC；
5. 多行标题后的 continuation 从标题最后一行下方开始；
6. settled SHRINK 字号进入命令并在真实 PDF 中按缩小字号渲染；
7. `build_block_toc_payload` 使用实际字体度量，`CHAPTER 1` 编号与标题不重叠；
8. legacy TOC 端到端：翻译器只收到标题（不含编号/页码），PDF 中译文与页码都出现；
9. TOC baseline extent：紧排 TOC 行保持原位；标题换行后 follower 被正确下推；
10. 单行粘连页码 TOC 块经几何兜底被识别为 toc；
11. 普通编号正文行不会被几何兜底误判；
12. fixup 不对已定版 TOC commands 做整块粗估下移；
13. 空 continuation 不占用行号槽位。

测试结果：

- TOC + 页级重排 + magicpdf 渲染相关 28 个测试文件：**395 passed, 65 subtests passed**
- 文档模型 / 架构契约 / flight recorder 等 4 个文件：**66 passed**
- 含 TOC 的上一轮全景相关测试（197 项）与定向 TOC 测试（28 项）全部通过。

---

## 4. 第二轮补充修复（持续审计）

| ID | 严重度 | 问题 | 修复 |
|---|---|---|---|
| TOC-12 | **中** | continuation 使用 FixedAnchor（SHRINK）不换行；`toc_layout_commands` 又只发射 `lines[0]`，长 continuation 会压到 page 列或丢行 | continuation 改用 `adaptive_layout(target="title")` 走 WRAP→SHRINK→PRESERVE 阶梯；命令按 `_push_lines` 发射全部行；后续 continuation 按实际占用行数继续下移 |
| TOC-13 | **中** | 宿主块条目数多于 `block.lines` 时，`_entry_baselines` 回退到绝对 `i * 14`（跳到页底附近） | 条目多于行时从末行中线继续向下步进；无行时从块顶向下估算 |
| TOC-14 | **低** | preserve 的窄行内公式（x 宽度 < 同块 75% 且完全包含）被当作普通阻塞碰撞，产生 7 条误报 unresolved；<1pt 的盒贴边噪声也计 unresolved | 行内公式按 inline containment 跳过碰撞；preserved 残余碰撞仅 required > 1pt 时计入 |
| TOC-15 | **低** | `build_page_toc_payload` 仍使用默认估算宽度，与块级生产路径不一致 | 默认注入 `_default_toc_measure` 实际字体度量 |

- 50 页真实计划复算：`reflow_unresolved_blocks` 从 7 降到 **2**（1 条 clamp + 1 条同宽 display formula 真实残余），其余 5 条为行内公式误报消除。
- 新增回归测试：`test_toc_reflow_fixes.py` 15 项 + `test_page_reflow_fixes.py` 15 项（共 30 项）。
- 回归结果：核心 TOC/重排测试集合 **264 passed**；black 格式检查通过。

---

## 5. 桌面壳启动失败：根因与修复

### 5.1 现象

双击打包中间产物 `frontend/src-tauri/target/release/pdf2zh-desktop.exe`（或安装后从非仓库目录启动）时，主窗口不出现，只弹「PDFMathTranslate 启动失败」；而控制面板里的已安装版本 `C:\Users\<user>\AppData\Local\PDFMathTranslate` 一切正常。

### 5.2 根因

`spawn_api_server` 的 sidecar 解析顺序有两条分支：

1. 可执行文件同级有 `pdf2zh-api-sidecar/pdf2zh-api-sidecar.exe`（安装形态，onedir 资源）→ 直接拉起；
2. 否则退回开发态 `python -m pdf2zh.pdf2zh --api --port N`。

`target/release/` 下**没有** `pdf2zh-api-sidecar/` 资源目录（那是 `bundle` 阶段才拷进去的），于是走第 2 条分支。而这条分支既没有固定工作目录也没有注入 `PYTHONPATH`，双击启动时 cwd 是 exe 所在目录（甚至用户目录），`python -m pdf2zh.pdf2zh` 因此解析到**全局 site-packages 里的旧版 pdf2zh**（`C:\Python313\Lib\site-packages\pdf2zh`）。该版本尚无 `--port` 参数，sidecar 以

```
error: unrecognized arguments: --port
```

立即退出。壳层只看到子进程秒退，弹出通用失败弹窗，且弹窗只给日志路径不给日志内容，真实错误（那一行 argparse 报错）藏在 `%TEMP%\pdf2zh-sidecar.log` 里，排障时完全丢失。

### 5.3 修复（`frontend/src-tauri/src/main.rs`）

| 变更 | 说明 |
|---|---|
| `find_repo_root(start)` | 从任意起点向上逐级查找同时含 `pdf2zh/pdf2zh.py` 与 `pyproject.toml` 的目录 |
| 后备分支锚定源码树 | 命中仓库根后 `cmd.current_dir(&root)`，并把根目录前置进 `PYTHONPATH`（保留既有值，Windows 用 `;` 分隔） |
| `log_tail(path, max_lines)` | 读取日志末尾 25 行（单条超长时截到末 1500 字符） |
| 失败弹窗带日志尾巴 | 「启动失败」弹窗现在直接展示日志尾部；空日志显示 `<empty>` |
| 模块文档 `PDF2ZH_API_URL` 列表缩进 | 修正 clippy `doc_overindented_list_items`（`-D warnings` 下为硬错误） |

### 5.4 验证

- `cargo build --release` 通过；`cargo fmt --check` 无差异；`cargo clippy --all-targets -- -D warnings` 通过；`cargo test` 通过。
- 以 **cwd = exe 自身目录**（模拟双击）启动未安装的 release exe：进程存活，窗口标题 `PDFMathTranslate`，12 个 `msedgewebview2` 子进程；sidecar 命令行确认为 `"python" -m pdf2zh.pdf2zh --api --port 63440`，日志出现 `Uvicorn running on http://127.0.0.1:63440` 且前端健康检查持续返回 `GET /api/health 200 OK` —— 说明解析到的是仓库源码而非全局旧版。
- 已安装形态（自带 `pdf2zh-api-sidecar/` 资源目录）不受影响，仍走第 1 条分支。

## 6. 结论

目录页重排链路现已补齐：

- 翻译阶段：只翻译 TOC 标题，编号/点线/页码/几何保持；
- 布局阶段：真实字体度量、SHRINK 字号随命令传递、多行标题 continuation 正确下移；
- 渲染阶段：结构化条目生成非空 commands，TOC 不再“翻了但没画”；
- 页级重排：TOC 行按 baseline 正确估高，不会把紧排目录整体推散，同时保留换行后的避让能力。
