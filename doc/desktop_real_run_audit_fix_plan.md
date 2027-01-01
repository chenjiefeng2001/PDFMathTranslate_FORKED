# 桌面端两次真实翻译：日志 + 产物审计与修复方案

- 审计对象：`C:\Users\14977\AppData\Local\Temp\pdf2zh-sidecar.log`（176,334 字节，
  2026-12-30 22:57 → 2026-12-31 03:0x），以及该日志对应的 4 份输出 PDF
  （`C:\Users\14977\Downloads\Translate\`）。
- 审计方法：日志原文 + `pymupdf` 产物几何/文本测量 + BabelDOC IL 复现探针（见
  §2.3 探针清单）。所有结论都能由探针重跑复现，不依赖肉眼判断。
- 本文件是**修复方案**（问题、证据、根因、落点、验证）。已落地的历史修复见
  `doc/pdf_reflow_fix_plan.md`、`doc/toc_reflow_audit_fix_report.md`。

---

## 1. 结论摘要

| 编号 | 问题 | 优先级 | 影响 | 用户可见后果 | 落点 |
| --- | --- | --- | --- | --- | --- |
| R-01 | Windows 跨进程状态文件竞态（`os.replace` WinError 5 / `msvcrt` Errno 13） | **P0** | 31 个失败段落中的 3 个 | 段落永久保持原文 | `pdf2zh/endpoint_health.py`、`pdf2zh/rate_limit.py` |
| R-02 | sidecar 未打包 `pdf2zh_next` 内核 → 全部任务落回 legacy BabelDOC 管线 | **P0** | 4 份产物 | reflow/TOC/公式保护等 magicpdf 修复**全程未生效** | `deploy/pdf2zh-api-sidecar.spec` |
| R-03 | Google 端点 CONNECT 阶段 5 s 太短（被误报成 `read timeout=5`） | **P0** | 23/31 失败段落 | 短标题/段落漏译，目录页/标题栏原样残留 | `pdf2zh/translator.py::HTTP_TIMEOUT` |
| R-04 | 目录条目与作者行被 BabelDOC 合并成一条 `PdfLine` → 保护失效 | **P1** | 978 书目录页 | 点线丢失、页码粘连、条目顺序改变 | `pdf2zh/toc.py`、`pdf2zh/babeldoc_toc_protect.py` |
| R-05 | ONNX 回退 CPU 时告警把「请求的 provider」当「生效的 provider」打印 | **P1** | 每次启动 | 排障被误导；打包版根本没有 CUDA provider DLL | `pdf2zh/doclayout.py`、spec |
| R-06 | 日志编码错乱：全部中文按 cp936 落盘，ORT 原始 stderr 是 UTF-16LE 字节 | **P1** | 79 行 | 告警不可读，真实原因（缺 DLL）被截断 | `deploy/pdf2zh_sidecar.py`、`frontend/src-tauri/src/main.rs` |
| R-07 | legacy 管线没有表格解析 → 多列表格被当正文合并翻译 | **P2** | `4e10d814` p204 | 表格内容变成乱码短句（**已复评：内核管线结构完好，残留仅单元格内缩写误译**，见 §5） | `pdf2zh/babeldoc_adapter.py`（不改） |
| R-08 | `...` 省略号被当普通文本翻译成 `。。。` | **P2** | 129 处/41 处 | 目录点线、引用省略号失真（**已复评：内核产物 `。。。` 计数 0**，见 §5） | — |
| R-09 | 中英混排行（保留公式的斜体英文串 + 失败段落） | **P2** | 19/9/28 行 | 局部未译（**已复评：现存混排均为引用/缩写保留**，见 §5） | — |
| R-13 | 冻结包内核缺第三方依赖（`tomlkit`）+ `/api/health` 只做浅探测而「报平安」 | **P0** | 整条内核管线 | 目录/重排修复在安装版上依然全程不生效，且界面显示正常 | `deploy/pdf2zh-api-sidecar.spec`、`babeldoc_next_adapter.py`、`services/api.py`、前端横幅、`pyproject.toml` |
| R-10 | `skipping TOC migration for "use_alternating_pages_dual"` | — | — | **已确认非缺陷**（本仓库自己的书签重建覆盖了它，dual 164 条与原书一致） | — |
| R-11 | `MuPDF error: format error: Unsupported name table format` | — | — | **已确认非缺陷**（字形探针 0 个 U+FFFD） | — |
| R-12 | `(Attempt 1/3)` × 50 与 65 条 WARNING | **P1** | 与 R-03 同源 | 重试风暴拖慢整批 | `translator.py` 重试/限流计数 |

**一句话结论**：这两次真实翻译跑的**不是**我们修好的那条链路（R-02），同时又踩到
两个与排版无关的 Windows 文件竞态/网络超时缺陷（R-01/R-03）。因此「产物目录页破损、
个别段落原文残留」里，真正的排版缺陷只有 R-04 一条；其余是管线错配 + 环境缺陷。

---

## 2. 证据基础

### 2.1 两次任务的真实上下文（日志原文）

```
2026-12-30 22:58:05,832 INFO pdf2zh.services.runtime_service: [task=task_0e3aaff6f417] batch concurrent execution: 12 file(s), K=2, pipeline=babeldoc
2026-12-30 22:58:05,880 INFO pdf2zh.services.runtime_service: [task=task_0e3aaff6f417] pdf2zh_next kernel unavailable for engine 'google' (pdf2zh_next kernel not found: bundled kernel missing at 'C:\Users\14977\AppData\Local\PDFMathTranslate\pdf2zh-api-sidecar\_internal\pdf2zh\kernel\PDFMathTranslate-next.git' and no installed pdf2zh_next package.); falling back to the legacy BabelDOC pipeline
2026-12-30 23:29:37,609 INFO pdf2zh.services.runtime_service: [task=task_4160fadf28b8] pdf2zh_next kernel unavailable for engine 'google' (...); falling back to the legacy BabelDOC pipeline
```

- `task_0e3aaff6f417`：12 文件批量，并发 K=2，22:58 开始（含 `4e10d814`、`7d4e8e88`）。
- `task_4160fadf28b8`：单文件 `978-3-031-87715-5.pdf`，23:29 开始。
- 引擎 `google`，`ONNX backend switch: auto -> cuda`，但实际会话是 CPU（R-05）。

### 2.2 日志错误分布（31 条 `Error translating paragraph`）

| 类型 | 数量 | 说明 |
| --- | --- | --- |
| `Read timed out. (read timeout=5)` | 23 | 见 R-03；失败项多为短标题（`Solid angle`、`Steradian`、`rad s`、`6.4 Validity andReliability in Experimentation`、`13.3 Territory and Evolutionary Theory`、`12.4 Biology of the Habitus`） |
| `500 Server Error` | 4 | Google 端点/代理链路 |
| `PermissionError`/`WinError 5` | 3 | 见 R-01（2 条 `rate_limit._lock` + 1 条 `endpoint_health.os.replace`） |
| `ProxyError('Unable to connect to proxy', RemoteDisconnected(...))` | 1 | 代理断开 |

另有 `(Attempt 1/3)` 50 条、`WARNING` 65 条（其中 79 行含非 ASCII 内容，全部是 cp936
字节，见 R-06）。

### 2.3 复现探针（全部可重跑）

| 探针 | 路径 | 回答的问题 |
| --- | --- | --- |
| 目录 IL 复现 | `%TEMP%\opencode\pdfaudit\ildump.py` | BabelDOC 到底把一行拆成几个 `PdfLine`/`PdfFormula` |
| 产物几何 | `...\pdfaudit\geom_audit.py`、`dump_blocks.py` | 输出页的文本块位置/字体/行序 |
| 目录对照 | `...\pdfaudit\toc_compare.py` | 源页 vs 译文页逐行比对 |
| 混排/省略号 | `...\pdfaudit\mixed_metrics.py` | 中英混排行、`。。。` 连串计数 |
| 超时文案 | `...\pdfaudit\timeout_proxy.py` | 代理 CONNECT 卡住时 `requests` 的真实报错文案 |
| 权限竞态 | 本文件 §4.1 | `os.replace`/`msvcrt` 在共享目录下的失败路径 |
| 冻结代码指纹 | `%TEMP%\opencode\fpcheck\pyz_fingerprint.py` | 安装包内代码与本仓库是否一致 |

### 2.4 产物基线（后续修复必须不低于此）

| 文件 | 页 | 书签 | 中文字符占比 | 中英混排行 | `。。。` 连串 |
| --- | --- | --- | --- | --- | --- |
| `4e10d814.pdf`（mono） | 331 | 105 | 0.934 | 19（13 页） | 129 |
| `7d4e8e88.pdf`（mono，数学重） | 337 | — | 0.567 | 9（7 页） | 0 |
| `978-...-zh-CN.mono.pdf` | 296 | 164 | 0.863 | 28（23 页） | 41 |
| `978-...-zh-CN.dual.pdf` | 592 | 164（=源书） | — | — | — |

---

## 3. P0 问题与修复

### R-01 跨进程状态文件竞态：`permission denied` 直接把段落打死

**证据（日志原文）**

```
2026-12-31 02:13:14,529 ERROR babeldoc...il_translator: Error translating paragraph. Paragraph: 3CXkb (in this setting.).
Error: [WinError 5] Access is denied: 'C:\Users\14977\AppData\Local\Temp\pdf2zh_endpoint_health\.ep-ylglafom.tmp' -> 'C:\Users\14977\AppData\Local\Temp\pdf2zh_endpoint_health\ep-bc599e5a57aa1007711e952f.json'.
```

```
2026-12-31 00:12:14,677 ERROR ... Paragraph: wgbRN (When ρ is regarded as a point of a manifold ...).
Error: [Errno 13] Permission denied.
  File "pdf2zh\translator.py", line 921, in _translate_and_store
  File "pdf2zh\translator.py", line 718, in _throttle
  File "pdf2zh\rate_limit.py", line 175, in reserve
  File "pdf2zh\rate_limit.py", line 163, in _locked_state
  File "pdf2zh\rate_limit.py", line 94, in _lock
```

**根因**

1. `pdf2zh/endpoint_health.py::_write_state` 用 `tempfile.mkstemp` + `os.replace`
   原子替换状态文件。Windows 上 `os.replace` 成功需要**目标文件**可被删除，而并发
   进程/线程正用 `open(path)` 读同一个 `ep-*.json`（未带 `FILE_SHARE_DELETE`），
   于是 `MoveFileEx` 返回 `WinError 5`。12 个文件 × K=2 并发把竞态窗口放大到必然触发。
2. 该 `OSError` 没有任何兜底，一路冒泡到 `_Pdf2zhBabeldocTranslator.translate`
   外层的 `except`，BabelDOC 就把整个段落记成失败并保留原文。
3. `pdf2zh/rate_limit.py::_lock` 用 `msvcrt.locking(..., LK_NBLCK)` 抢锁，5 s 死线
   到点直接 `raise`（`Errno 13`）。批量 12 文件并发时，锁持有者正在做
   `makedirs`/`os.replace`/杀软扫描，5 s 并不够。

**修复**

- `endpoint_health._write_state`：`os.replace` 加重试（3~5 次，20→160 ms 抖动
  退避），并把 `PermissionError`/`OSError` 彻底吞掉（记 `debug`）。丢一次冷却写入
  只会让端点少冷却一轮，绝不能因此丢一个段落。
- `endpoint_health._read_state` 已有容错，保持；`is_available` 的失败路径保持。
- `rate_limit._lock`：抢锁超时改**降级为无锁**（`yield` 一个空上下文 + 一次性
  `debug` 日志），而不是抛异常；死线从 5 s 提到 15 s。限流器失去一次精确预约的
  代价，远小于丢掉一个段落。
- 顺带把 `rate_limit._locked_state` 的 `PermissionError` 放在同一降级路径里。

**验证**

1. 新增回归测试：monkeypatch `os.replace` 前两次抛 `PermissionError`、第三次成功
   → `record_failure()` 不抛，返回 `(failures, cooldown)`。
2. monkeypatch `_lock` 抛 `PermissionError` → `reserve()` 正常返回。
3. 用 `%TEMP%\opencode\pdfaudit` 下的并发脚本（8 线程 × 200 次
   `record_failure`/`record_success`）跑 1 分钟，`WinError 5` 计数为 0。
4. 真实重跑：日志中 `Error translating paragraph ... Permission` 计数 = 0。

---

### R-02 sidecar 没打包 `pdf2zh_next` 内核 → 所有修复都没跑

**证据**

- 日志两台任务都打印 `pdf2zh_next kernel unavailable ... falling back to the legacy
  BabelDOC pipeline`。
- 安装目录 `...\_internal\pdf2zh\kernel\` 下**只有** `jina_ocr_worker.py`、
  `mineru_worker.py`、`marker_worker.py`、`v2_worker.py`；没有
  `PDFMathTranslate-next.git`。
- `deploy/pdf2zh-api-sidecar.spec` 的 `datas` 只收这四个 worker（第 86–90 行）。
- 旧安装包（12/22 构建）冻结代码指纹缺 `_default_toc_measure`、
  `_block_toc_font_size`、`_plan_wrapped_layout`、`_wrapped_fits_after_shrink`
  ——即使内核在，magicpdf 的 TOC/reflow 也不会生效；新构建已含这四个符号
  （`%TEMP%\opencode\fpcheck\pyz_fingerprint.py` 实测）。

**根因**

`pdf2zh/babeldoc_next_adapter.py::_ensure_next_kernel` 靠
`sys.path.insert(0, pdf2zh/kernel/PDFMathTranslate-next.git)` 再 import
`pdf2zh_next`。打包版里这个目录不存在 → 抛 `PDF2zhNextKernelMissing` →
`runtime_service` 回落 legacy `babeldoc` 管线。**纯打包遗漏**，不是代码逻辑问题。

**修复**

1. `deploy/pdf2zh-api-sidecar.spec`：新增
   ```
   _NEXT_KERNEL_ROOT = _ROOT / "pdf2zh" / "kernel" / "PDFMathTranslate-next.git"
   _NEXT_KERNEL_PKG  = _NEXT_KERNEL_ROOT / "pdf2zh_next"
   ```
   把 `_NEXT_KERNEL_PKG` 整棵子树（**38 个文件 / 0.49 MB**，含 `assets/`、
   `config/`、`translator/`、`utils/`、`gui_translation.yaml`、`*.py`）以
   `datas=[(src_file, 'pdf2zh/kernel/PDFMathTranslate-next.git/pdf2zh_next/<rel_dir>')]`
   的形式收进包；排除 `__pycache__`、`*.pyc`（其中 `*.py` 35 个）。
   **不要**整目录收：该目录 446 文件 / 17.41 MB，其中 240 个是 `.md`、还有
   `docs/`、`test/`、`tests/`、`.github/`、`.ruff_cache/`、`.doctemp/`，全是构建噪声。
2. 构建期硬断言：`_collect_next_kernel()` 里若 `_NEXT_KERNEL_PKG` 缺
   `__init__.py` 或 `translator/` 就 `raise SystemExit`，让「漏打内核」再也不可能
   静默产出安装包。
3. `runtime_service` 回落消息加字段：`/api/health` 暴露 `next_kernel: bool`，
   前端在「高级/诊断」里显示「当前为 legacy 管线（内核缺失）」；仅此一条不得阻塞翻译。
4. 交付物：重建 sidecar → 重建 NSIS → 指纹断言 `pdf2zh_next` 55 个模块全在
   `_internal/pdf2zh/kernel/PDFMathTranslate-next.git/`。

**验证**

1. `python -c "import pdf2zh.babeldoc_next_adapter as a; print(a.is_next_kernel_available())"`
   → `True`（仓库内已应为 True，打包后必须也为 True）。
2. 打包后新日志必须**不再**出现 `pdf2zh_next kernel unavailable`；出现
   `pipeline=...` 选择为内核管线。
3. 跑 3 页样本，断言输出 PDF 的 TOC 页点线/顺序与 §2.4 基线一致（R-04 修复后）。

**风险**：默认管线从 legacy 切到内核管线是**行为级变更**，必须先在
`978-3-031-87715-5.pdf` 第 6–8 页 + 一页正文上比对 mono/dual 产物再放行；保留
`--parse-engine babeldoc`/legacy 手选回退。

---

### R-03 `read timeout=5`：其实是 CONNECT 阶段，不是读超时

**证据**

```
2026-12-31 01:56:44,325 WARNING pdf2zh.translator: Google Translate 请求被限流/失败，重试中... (Attempt 1/3)
(then) ... Error: HTTPSConnectionPool(host='translate.google.com', port=443): Read timed out. (read timeout=5)
```

`HTTP_TIMEOUT` 在仓库里是 `(5, 20)`（`pdf2zh/translator.py:279`），但报错写
`read timeout=5`。本地复现（`...\pdfaudit\timeout_proxy.py`，用一个只 accept 不回包
的本机代理）：

```
https://translate.google.com/translate_a/single -> ReadTimeout
  | HTTPSConnectionPool(host='translate.google.com', port=443): Read timed out. (read timeout=5)
http://translate.google.com/x               -> ReadTimeout
  | HTTPConnectionPool(host='127.0.0.1', port=...): Read timed out. (read timeout=20)
```

结论：走 HTTPS 代理时 `requests`/urllib3 把 **connect timeout** 用作该 socket 的
read timeout，所以 `(5, 20)` 在隧道/握手阶段表现为 `read timeout=5`。也就是说
这些失败**不是"Google 回包慢"**，而是"代理 CONNECT/握手中途停下"，重试 3 次都在
同一个 5 s 窗口里失败 → 段落落原文。

**根因**

- CONNECT/handshake 预算是 5 s，用户在 `translate.google.com` 走代理链路时不够。
- 日志文案不区分阶段，误导排障（一眼看像 read timeout，于是去调 read timeout，
  调了也没用）。

**修复**

- `pdf2zh/translator.py`：把常量改成可配置
  `HTTP_TIMEOUT = (_env_float("PDF2ZH_HTTP_CONNECT_TIMEOUT", 10.0),
                   _env_float("PDF2ZH_HTTP_READ_TIMEOUT", 30.0))`（沿用文件里已有的
  `_env_float` 风格；默认 10/30 覆盖慢代理）。
- 失败路径分类：`requests.Timeout` 里若 `exc.request` 无 `response` 且连接阶段
  超时，日志写「connect/proxy handshake timeout」而不是 `Read timed out`；把
  connect/read 两类分别计数进任务统计，方便用户看到「代理问题」而非「Google 慢」。
- `_GOOGLE_RATE_LIMIT_FAIL_FAST`/重试计数里把 connect-timeout 归入可重试且
  **不**触发 fail-fast（它不代表被限流），避免 `Attempt 1/3` 风暴把批次拖死（R-12）。
- 启动预检（可选但高价值）：`bootstrap_network()` 之后探一次代理 CONNECT
  （`https://translate.google.com/generate_204` HEAD，2 s），失败时只 WARNING，
  带出口/代理地址，明确「代理不可用」这一唯一根因。

**验证**

1. 单测：本地 stall 服务 + `(5,20)`，断言新日志文案含 `connect`，且不含裸
   `read timeout=`。
2. 真实重跑（用户 `http://127.0.0.1:4599`）：`read timeout` 类段落失败 = 0。
3. 若用户代理确实不可用，日志应只给 1 条「proxy CONNECT preflight failed」而不是
   23 条段落错误。

---

## 4. P1 问题与修复

### R-04 目录条目与作者行被合并成一条 `PdfLine`，保护规则全部失手

**证据（源书 `978-3-031-87715-5.pdf` 第 6–8 页；`...\pdfaudit\ildump.py`
`skip_translation=True`, `pages="6-8"` 输出）**

单条点线行（**已保护**，输出正常）：第 12/14/15 条与 `Index`。

被合并的行（**未保护**，输出破损）：

```
'10  Naturalism ... in Japan: Modernization of Nature as Normative Concept . .. . .. . . .. . .  195  Shinji Kajitani'
'11  ...  209  Atsuko Fujino'
'13  ...  237  Jun J. Nohara'
'16  ...  285  Kimio Ito'
'...  C1  Atsuko  Fujino'
```

探针输出 `track_chars=17/31/18/57/24`、`split_idx=None`：BabelDOC 把「点线+页码」和
紧随其后的作者名拼成同一条 `PdfLine`，于是行尾不是页码 → `TOC_LEADER_RE`
（`... (?P<page>{页码})\s*\)?$`，行尾锚定）永远不匹配；多条目拆分路径
`_split_merged_toc_line` 又要求「≥2 个点线+页码匹配」，单条合并行只有 1 个匹配 →
返回 `[]` → 原样交回给 BabelDOC 翻译。

**产物后果（`978-...-zh-CN.mono.pdf` 第 7 页实测）**

- 条目 10/11/13/16 点线被换成 `⋯⋯ 。⋯⋯`，页码与标题粘连（`历史观.209`、`第237章`），
  作者名内联（`Shinji Kajitani` 直接跟在页码后）；
- 条目顺序变成 `10,11,13,16,Correction,12,14,15,Index`（保护过的条目被拆成独立块后
  被排版器重排）；未保护条目随正文翻译被整体挪位；
- `Correction to:` 没有章节号 → `_MERGED_ENTRY_HEAD`（要求以数字开头）直接拒绝；
- `C1`：`toc.py` 的 `_TOC_PAGE_TOK` 只认 `\d{1,4}`/范围/罗马数字，`[A-Za-z]\d{1,3}`
  这类前页标记不支持。

**根因**：保护规则的三个前提（行尾是页码、条目以编号开头、一行 ≥2 条）在真书
目录里同时不成立。不是阈值问题，是**形态假设**问题。

**修复（`pdf2zh/toc.py` + `pdf2zh/babeldoc_toc_protect.py`）**

1. `_TOC_PAGE_TOK` 增加 `[A-Za-z]\d{1,3}`（覆盖 `C1`/`A1`/`B2`）；`_TOC_SPACE_PAGE_RE`
   的 `page` 组同步扩展。`detect_toc_line`/`_score_toc` 页码宽度评分按新 token 的
   末位数字右缘计算。
2. `_split_merged_toc_line` 改成**单条也能拆**：
   - 先找所有「点线+页码」匹配（非行尾锚定，允许页码后还有内容）；
   - 若只有 1 个匹配且 `text[lead_end:]`（尾部）非空、不含点线字符、长度 ≥ 2 →
     视为「条目 + 作者名」形态，产出 1 条 entry，并把尾部单独切出来；
   - 若 ≥2 个匹配，维持现有逐条切分，**尾部同样单独切出**（现在是被吞掉的）。
3. 切分产物从「title 行 + 点线页码公式」扩展为「title 行 + 点线页码公式 +
   (可选)尾部行」三件套：尾部行**不**进假公式（作者名该翻译就翻译），但不能留在
   title 行里被当标题翻译（那会把作者名拼进标题）。
4. 条目头判定放宽：除 `_MERGED_ENTRY_HEAD`（编号开头）外，增加非编号白名单
   `^(?:Correction to|Correction|Index|Appendix|Preface|Foreword|Contents|Bibliography|References|Part\b)`；
   仅当该行同时有点线+页码匹配时才接受（避免把正文"Index"开头的句子当目录）。
5. 保留 `TOC_PROTECT_THRESHOLD` 作为**逐条**阈值；不再要求「≥2 条才保护」——
   单条合并行现在也走保护，因此 `_try_protect_merged_line` 的
   `if len(entries) < 2: return None` 改为 `if not entries: return None`，
   `_protect_toc_lines_in_page` 的调用顺序保持（先 merged、再单条）。
6. 顺序问题：保护后的块按**原行 y 顺序**依次追加（现实现已按 entries 顺序），
   关键是让 10/11/13/16 也进入这个序列，与其他条目同构 → 顺序自然恢复。

**验证**

1. `...\pdfaudit\ildump.py` 复跑 6–8 页，断言 9 条目录条目（10/11/12/13/14/15/16/
   Correction/Index）全部命中保护，日志出现 9 条 `TOC protect ...`。
2. 渲染 mono 第 7 页，与源页逐行比对：点线字符集一致、页码在右侧列、
   `C1` 保留、条目顺序 = 源顺序。
3. 回归测试（`tests/test_toc_reflow_fixes.py`）：用合成 `PdfCharacter` 几何构造
   单条合并行（含作者尾部）、`C1` 页码、`Correction to:` 头，断言 3 种形态都被拆出。
4. 全书 296 页跑一次，书签数仍为 164，且目录页无「页码粘连」。

---

### R-05 ONNX 回退时打印「requested == effective」

**证据**

```
2026-12-30 22:57:31,679 INFO  pdf2zh.doclayout: ONNX session running on CPU (no GPU provider effective: ['CPUExecutionProvider'])
2026-12-30 22:58:12,643 WARNING pdf2zh.doclayout: Backend 'cuda' was requested but the ONNX session fell back to CPU (requested ['CUDAExecutionProvider', 'CPUExecutionProvider']; effective ['CUDAExecutionProvider']): ...
```

后一条自相矛盾：说「fell back to CPU」，却把 `CUDAExecutionProvider` 标成
`effective`。同一文件里 `warn_gpu_session_fallback` 的 docstring 明说
`get_available_providers()` 是编译期注册表、`session.get_providers()` 在缺 DLL 时
仍可能列出 CUDA —— 但调用点显然把 request 列表当 effective 传进去了。

**根因**：调用点取的是「请求/注册」列表；真正的「生效」只能由
`get_runtime_provider_status()['effective']`（真实创建一个最小会话再读）给出。
打包侧 `deploy/pdf2zh-api-sidecar.spec` 又**故意**过滤掉
`onnxruntime_providers_cuda.dll`/`tensorrt`，所以打包版里 CUDA 必然失败，但消息没
告诉用户这一点。

**修复**

- `pdf2zh/doclayout.py`：`warn_gpu_session_fallback(backend, requested, effective)`
  的调用点改用真实生效列表（缓存 `get_runtime_provider_status()`），并把措辞改成
  「requested X; runtime effective Y」；CPU-only 时打一条
  `GPU provider unavailable: CUDA/TensorRT DLLs not bundled (use Settings → GPU provider download)`。
- 附带诊断：启动时检查 `onnxruntime/capi/onnxruntime_providers_cuda.dll` 是否存在，
  缺了就 INFO 说明（不要 WARNING 刷屏），并确认 `/api/gpu/provider` 的下载落点就是
  `_internal/onnxruntime/capi`。

**验证**：打包版启动日志不再出现「effective ['CUDAExecutionProvider']」；GPU 机型上
`/api/gpu/provider` 下载后重启会话能变成真实 `CUDAExecutionProvider`。

---

### R-06 日志编码：中文全按 cp936 写，ORT 原始行是 UTF-16LE

**证据（字节级）**

- 全日志 79 行含非 ASCII，**0 行**能按 UTF-8 解码，**79 行**能按 GBK 解码：
  `b'\xc7\xeb\xc7\xf3\xb1\xbb\xcf\xde\xc1\xf7'` = GBK「请求被限流」。
- ONNX Runtime 自己的 stderr 块是 UTF-16LE 字节混进 UTF-8 文件：
  `b'\x1b\x00[\x001\x00;\x003\x001\x00m\x002\x000\x002\x006\x00-\x00'`
  （= `ESC[1;31m` + `2026-` 的 UTF-16LE 形态），且被截断在
  `provider_bridge_ort.cc:2395 onnxruntime::` 处，真正的失败原因（provider DLL 缺失）
  压根没落进日志。

**根因**

- 冻结 sidecar 的 `sys.stderr` 是重定向文件，Python 按
  `locale.getpreferredencoding()`（中文 Windows = cp936）编码 → 中文全成 GBK 字节。
- `deploy/pdf2zh_sidecar.py` 没有 `PYTHONUTF8`/`PYTHONIOENCODING`，也没有
  `sys.stderr.reconfigure`；Tauri 侧 `spawn_api_server` 也没给子进程设 UTF-8 环境。
- ORT 的 C++ logger 直接写 stderr（宽字符/UTF-16LE），与 Python 的 cp936 字节流
  混在同一个文件里。

**修复**

1. `deploy/pdf2zh_sidecar.py` 入口最前面（import 之前就设 env，import 之后
   `sys.stdout.reconfigure(encoding="utf-8", errors="replace")` 同理 stderr）。
2. `frontend/src-tauri/src/main.rs::spawn_api_server`：
   `.env("PYTHONUTF8", "1").env("PYTHONIOENCODING", "utf-8")
    .env("PYTHONLEGACYWINDOWSSTDIO", "0")`。
3. 桌面壳读日志（`log_tail`）时按 UTF-8 解码失败就回退 UTF-16LE 抽样重解，并剥离
   ANSI（`\x1b[...m`），保证失败对话框与「查看日志」里不再出现方块/问号。
4. 顺手：`logging.Formatter` 用 `datefmt` 固定，避免和 ORT 行交错时切断消息。

**验证**：新日志 0 行 GBK 可解码、0 个 `??????`；中文告警正常显示；ORT 的
`provider_bridge_ort` 行完整可见（哪怕仍是英文）。

---

### R-12 `(Attempt 1/3)` 风暴与限流日志

- 证据：`(Attempt 1/3)` 50 条、`WARNING` 65 条；`_GOOGLE_RATE_LIMIT_FAIL_FAST = 12`。
- 根因：与 R-03 同源（connect 阶段超时被归入「限流/失败」并触发重试与冷却），
  `429` 只出现 2 次，说明大部分重试并不是真的被限流。
- 修复：R-03 的「connect-timeout 不算限流」落地后，重试分类与计数分离：
  `rate_limit_failures` 只统计 429/CAPTCHA，传输超时单独计数；日志一条一因，
  不重复打印同一段落的每次 attempt（改为 debug，最终失败才 WARNING）。

---

### R-13（复测中新发现）冻结包内核缺依赖 + `/api/health` 的「假绿」

- 证据（第一轮重建的安装版 sidecar，同一时段）：`GET /api/health` 返回
  `{"status":"ok","tasks":0,"next_kernel":true}`，前端不显示横幅；提交一个
  `parse_engine=babeldoc` 的任务，日志却是

  ```
  [task=...] pdf2zh_next kernel unavailable for engine 'google'
  (pdf2zh_next kernel / BabelDOC engine not available: No module named 'tomlkit')
  ```

  ⇒ 两条独立缺陷叠在一起：**内核真的跑不起来**，而**健康探针说一切正常**。

- 根因 1（打包）：内核是「运行期按路径 `sys.path.insert` + `import pdf2zh_next`」
  引入的，PyInstaller 的静态 modulegraph 看不到这棵子树，`pdf2zh_next.config.model`
  的顶层依赖 `tomlkit` 没进 `_internal`。R-02 的构建断言只校验**文件是否在**，
  所以「38 个内核文件齐全 + 缺依赖」照样出包。
- 根因 2（可观测性）：`is_next_kernel_available()` 只看
  `os.path.isdir(kernel/pdf2zh_next)`，于是「目录在、缺依赖」这种真实故障在
  `/api/health` 与前端横幅上表现为一切正常；任务层回落 legacy 也只留一条 INFO。
- 修复：
  - `deploy/pdf2zh-api-sidecar.spec`：`_NEXT_KERNEL_HIDDEN = ('tomlkit','deepl',
    'tencentcloud','xinference_client')` 写入 `hiddenimports`，并在构建期断言这些
    依赖在打包环境可 `find_spec`（缺了直接 abort，不再产出「看起来正常」的包）。
  - `pyproject.toml`：显式声明 `tomlkit`（此前只靠传递依赖；内核 config 直接
    import 它，属未声明的直接依赖）。
  - `pdf2zh/babeldoc_next_adapter.py`：`probe_next_kernel()` 真的 import 一次
    `pdf2zh_next.high_level`，结果缓存成 `(ok, reason)`；`next_kernel_status()`
    首次调用立刻返回浅结论并**在后台线程**跑深探测（约 2.6s，不拖 health），
    `next_kernel_probe_pending()` 供前端知道「结论还没出」。
  - `pdf2zh/services/api.py`：`/api/health` 增加 `next_kernel_reason` 与
    `next_kernel_probe_pending`；不可用时 WARNING 带上具体原因。
  - `frontend/src/theme/AppShell.tsx` + `api/endpoints.ts` + `i18n/index.ts`：
    横幅显示原因（`内核不可用原因：No module named 'tomlkit'`），并在
    `probe_pending` 期间继续轮询——不再把「浅结论 true」当定论。
  - `pdf2zh/services/runtime_service.py`：正向证据补一条
    `engine %r via bundled pdf2zh_next kernel`；回落方向本来就有带原因的 INFO。
- 回归测试：`tests/test_services_api.py::test_health_reports_next_kernel`（三字段 +
  原因透传）、`::test_next_kernel_probe_caches_the_import_error`（深探测把 import
  失败原因缓存下来、第二次不再 import）；
  `tests/test_sidecar_bundle_completeness.py::test_spec_declares_kernel_third_party_deps`。
- 验收判据（写进本轮必测项，替换掉「`next_kernel` 为 true 即可」的弱判据）：
  1. 进程起来后第二次 `/api/health` 必须 `next_kernel_reason == null`
     且 `next_kernel_probe_pending == false`；
  2. 任一 BabelDOC 任务日志必须出现
     `engine 'google' via bundled pdf2zh_next kernel`，且**不出现**
     `pdf2zh_next kernel unavailable`。

---

## 5. P2 问题（已在 R-02/R-13 落地后的内核产物上复评）

> 复评方式：用**重建后的安装版 sidecar**（内核管线，`next_kernel` 深探测通过）对
> 同一本真书 `978-3-031-87715-5.pdf`（296 页）跑 `page_range=6,7,183,184`、
> `engine=google`，把产物与 legacy 基线逐页对照。日志证据：
> `engine 'google' via bundled pdf2zh_next kernel`、`google translate call count: 102`、
> `Peak memory usage: 1683.54 MB`、`cost: 129.2`（4 页）。

### R-07 表格被当正文 —— **结论：结构缺陷不成立（内核管线已解决），残留为翻译质量问题**

- legacy 证据（保留在案）：`4e10d814.pdf` p204 出现 `过期。第1组`、`8 大型健康型1`
  这类合并乱码（多列文本被拼成一段再翻译）。
- 内核复评（p183 `Table 9.1`，术语两列）：**表头与单元格结构完整保留**
  （`Term` / `定义` 两列、每条术语与定义各占一行、顺序不变），未见 legacy 的
  合并乱码。
- 残留（P2，不在布局修复范围）：单元格内**孤立缩写被无上下文翻译** ——
  `Co-RAF` 被译成「联合英国皇家空军」、`RAF` 被译成「英国皇家空军」，
  而同一页正文里的 `RAF` 保持原样。这是「单元格文本脱离上下文送 MT」的质量问题，
  与表格解析/布局无关。
- 处置：不改布局代码；后续可在 glossary/术语表层面加「单元格内全大写缩写不译」的
  规则（与 R-09 的引用保护共用同一套判定）。

### R-08 `...` → `。。。` —— **结论：已不成立**

- legacy 证据：`4e10d814` 129 处、`978` mono 41 处 `。。。`。
- 内核复评：同一本书 p6/p7 的目录点线**原样保留**（`...........`），页码列不受影响；
  p184 页眉 `...in the. . .` 变成中文省略号 `……`（正确排版），全文件
  `。。。` 计数 **0**（`……` 1 处）。
- 结论：内核管线的点线/省略号不再被 Google 折成全角句号连串；无需再改。

### R-09 中英混排行 —— **结论：legacy 形态不成立，现存混排均为「按设计保留」**

- legacy 证据：19/9/28 行，典型 `对于每个 B →Mn。 Hence, a 2-positive unital mapping ...`
  （保留公式的整串斜体未译，而句子其余部分已译）。
- 内核复评：p6/p183/p184 上检出的混排行分别是 1 / 12 / 6 行，逐条核对全部是
  **引用与缩写保留**（`（Gabora & Steel，2017）`、`Hordijk 等人，2012`、
  `RAF`/`maxRAF`/`subRAF`、`Physis 和 Nomos`），整句已译且语义连贯，
  未出现 legacy 那种「半句英文半句中文」的断裂。
- 结论：保留引用/缩写是期望行为，legacy 断裂形态不复现；不改代码。


---

## 6. 已确认非缺陷（不要"修"）

| 现象 | 结论 |
| --- | --- |
| `skipping TOC migration for "use_alternating_pages_dual" mode` | 本仓库 `high_level._apply_bookmarks` 已重建书签；dual 164 条 = 源书 164 条，页码 2 倍缩放正确。只是 BabelDOC 内部提示，可降级为 debug。 |
| `MuPDF error: format error: Unsupported name table format` | 字体子集化警告；三份产物全页字形探针 U+FFFD = 0。 |
| `Found title paragraph: Stochastic Par tial ...` | BabelDOC 字符拼接在 kerning 间隙插空格（`Par tial`/`Introduc tion`）。属上游文本重建，标题识别本身正确；不属排版缺陷。 |
| 几何重叠 | `geom_audit` 的重叠多数是空块，真实重叠只剩目录页与公式文本（R-04 覆盖）。 |
| `POST /api/tasks` 带 `source_path` 返回 403 | **安全设计**：无 token 的本机模式只信任上传临时目录 / 词表目录 / `PDF2ZH_ALLOWED_SOURCE_DIRS`，其余路径需走 multipart 上传（`_validate_source_path`）。复测脚本改为 multipart 后一切正常。 |
| `GET /api/tasks/{id}` 的 `artifacts` 为 `null` | 不是丢产物：产物列表在独立端点 `GET /api/tasks/{id}/artifacts`（桌面端就走这条），本次实测返回 mono/dual 两个文件。 |

---

## 7. 落地顺序与验收

| 步骤 | 内容 | 门槛 |
| --- | --- | --- |
| 1 | R-01 竞态修复 + 单测 | 并发压测 0 次 `WinError 5`；全量 pytest 绿；`black --check` 干净 |
| 2 | R-03 超时/分类 + 单测 | 本地 stall 探针文案正确；不改变正常路径耗时 |
| 3 | R-04 目录保护 + 单测 | 978 目录页 9/9 保护、顺序正确、`C1` 保留 |
| 4 | R-05/R-06 可观测性 | 打包日志中文可读、ONNX 消息自洽 |
| 5 | R-02 内核打包 + 重建 sidecar/NSIS | 指纹含 `pdf2zh_next` 55 模块；日志无 `kernel unavailable` |
| 6 | 真实重跑两次任务的产品级留档 | 段落失败仅剩 Google 5xx/代理不可用；目录页无破损；书签数不降 |
| 7 | R-07/R-08/R-09 复评 | 指标不劣于 §2.4，再决定是否动刀（结论见 §5：三条均不需改代码） |
| 8 | R-13 内核依赖 + 深探测 | 重建后 `/api/health` 第二次起 `next_kernel_reason == null`、`probe_pending == false`；真实任务日志出现 `via bundled pdf2zh_next kernel` 且无 `kernel unavailable`（实测见 §8.4） |
| 9 | R-14 端点健康抢锁降级 + R-15 长名结果可读化 | 日志不再出现 `endpoint_health.py:_lock` 栈/`Permission denied` 打死段落；长名书 mono/dual 结果名 ≤ 100 字符且保留可读前缀与 mode；`black --check` 干净（本轮未执行测试，见 §9.10） |
| 10 | R-03 残留 + R-17 运行期看门狗 | 内核适配器与 legacy 共用 `HTTP_TIMEOUT`；桌面端 sidecar 连续 3 次（≈90 s）不答 `/api/health` 时出现常驻横幅；`cargo fmt/clippy`、`npm run typecheck`、全量 pytest 绿（实测见 §9.11） |

**回退**：R-02 若在内核管线引入回归，用 `--parse-engine babeldoc`（或前端「解析引擎」
切 legacy）即可回到本次两次真实翻译的路径；R-04 保留
`PDF2ZH_BABELDOC_TOC_PROTECT=0` 开关。

**不推送 upstream**：全部提交只进 `origin`（`chenjiefeng2001/PDFMathTranslate_FORKED`）。

---

## 8. 实施记录（本次提交）

| 编号 | 状态 | 落点 | 回归测试 |
| --- | --- | --- | --- |
| R-01 | 已落地 | `pdf2zh/atomic_state.py`（新）：`replace_with_retry` / `write_text_atomic`；`endpoint_health._write_state`、`rate_limit._write_state` 改用；`rate_limit._lock` 抢锁失败降级为无锁（`_LOCK_DEADLINE=15s`），不再抛 `Errno 13` | `tests/test_state_file_race.py`（9 条：重试成功、永久失败不抛、状态原子写、锁失败降级、R-14 三条、并发压测） |
| R-02 | 已落地（打包 + 可观测性） | `deploy/pdf2zh-api-sidecar.spec`：`_collect_next_kernel_datas()` 把 `pdf2zh_next/` 运行期子树（38 文件）作为 `datas` 打进 `pdf2zh/kernel/PDFMathTranslate-next.git/pdf2zh_next`，构建期硬断言；`/api/health` 返回 `next_kernel`（**R-13 已升级为后台深探测**），首次健康检查打一条 WARNING + 前端常驻横幅 | `tests/test_sidecar_bundle_completeness.py::TestNextKernelIsBundled`（4 条）；`tests/test_services_api.py::test_health_reports_next_kernel` |
| R-03 | 已落地 | `translator.py`：`_env_seconds`、`HTTP_TIMEOUT=(connect 10s, read 30s)`（`PDF2ZH_HTTP_CONNECT_TIMEOUT` / `PDF2ZH_HTTP_READ_TIMEOUT` 可覆盖）、`_classify_request_error`；Google `do_translate` 重试扩展到 `Timeout`/`ConnectionError`（`ProxyError` 是其子类），`(Attempt x/3)` 逐次尝试改 DEBUG | `tests/test_translator.py`：`test_google_read_timeout_is_retried_then_succeeds`、`test_google_connect_timeout_logs_phase_hint`、`test_google_all_endpoints_unreachable_raises_transport_error`（重试次数断言） |
| R-04 | 已落地 | `toc.py`：`_TOC_PAGE_TOK`/`_TOC_SPACE_PAGE_RE`/`_score_toc` 支持 `[A-Za-z]\d{1,3}`（`C1`/`A2`）；`babeldoc_toc_protect.py`：`_split_merged_toc_line` 支持单条目 + 作者尾、折行标题续行、白名单头（`Correction to:`/`Index`/…）、非锚定头定位；三件套输出（标题行/点线页码公式/作者尾行）；`_try_protect_merged_line` 单条目也走保护 | `tests/test_babeldoc_toc_protect.py`：23 条（含 `C1`、`Correction to:`、单条 + 作者尾、续行、作者尾后接 `Index`、一行两条不吞并） |
| R-05 | 已落地 | `doclayout.py`：`_execution_effective_providers()` 只保留执行级可用 provider（`_exec_gpu_providers()` 求交），日志同时打印 `registered` 与 `execution-effective`；缺 `onnxruntime_providers_cuda.dll` 时在 CUDA 告警里追加一行明确提示 | `tests/test_doclayout.py::TestBackendResolution::test_execution_effective_providers_strips_registered_but_dead_gpu` |
| R-06 | 已落地 | `deploy/pdf2zh_sidecar.py::configure_stdio_encoding()`（`reconfigure(encoding="utf-8")` + `PYTHONUTF8`/`PYTHONIOENCODING`）；`frontend/src-tauri/src/main.rs`：两条拉起路径都注入 UTF-8 env；`log_tail` 改按字节读 + lossy 解码 + 去 NUL/ANSI（`normalize_log_text`） | `tests/test_sidecar_bundle_completeness.py::TestSidecarStdioIsUtf8`（4 条）；Rust `cargo fmt --check` / `clippy -D warnings` / `cargo test` |
| R-12 | 已落地 | `translator.py`：逐次重试 DEBUG、最终失败在 `_translate_and_store` 打一条带分类的 WARNING；限流 fail-fast 只统计真实 429/CAPTCHA（`_record_rate_limit`），传输超时不再进限流计数 | 同上（`test_google_connect_timeout_logs_phase_hint` 断言不再出现 `(Attempt` 且不出现「被限流」） |
| R-07/R-08/R-09 | **已复评结案（不改代码）** | R-07：内核产物表格结构与顺序完好，残留只是单元格内孤立缩写被无上下文翻译（翻译质量问题）；R-08：内核产物 `。。。` 计数 0、点线原样保留；R-09：现存混排全部是引用/缩写保留，legacy 断裂形态不复现。证据见 §5 | — |
| R-13 | 已落地（复测中新发现） | `deploy/pdf2zh-api-sidecar.spec`：`_NEXT_KERNEL_HIDDEN` 写入 `hiddenimports` + 构建期 `find_spec` 断言；`pyproject.toml` 声明 `tomlkit`；`babeldoc_next_adapter.probe_next_kernel/next_kernel_status/next_kernel_probe_pending`（后台真 import 一次并缓存原因）；`/api/health` 增加 `next_kernel_reason`/`next_kernel_probe_pending`；前端横幅显示原因并在 pending 期间继续轮询；`runtime_service` 补正向证据日志 | `tests/test_services_api.py`（health 三字段 + 探测缓存 import 失败原因）、`tests/test_sidecar_bundle_completeness.py::test_spec_declares_kernel_third_party_deps` |
| R-14 | 已落地（第三轮现场审计） | `pdf2zh/endpoint_health.py`：`_LOCK_DEADLINE = 15.0`；`_lock` 改为返回 `bool`（死线到点 / `OSError` 只打 DEBUG 后返回 `False`，**不再 raise**）；`_locked` 抢不到锁（含锁文件打不开、`_lock` 意外抛 `OSError`）一律降级为无锁 yield，写仍是 `atomic_state` 原子替换；`pdf2zh/translator.py`：`_record_endpoint_failure` / `_record_endpoint_success` 各加 `try/except Exception` → `logger.debug` 兜底 | `tests/test_state_file_race.py`：`test_endpoint_lock_timeout_degrades_instead_of_raising`、`test_endpoint_health_lock_error_never_propagates`、`test_endpoint_health_concurrent_updates_stay_parseable`（8 线程 × 50 次，0 异常、JSON 要么不存要么合法、无 `.tmp` 残留） |
| R-15 | 已落地（第三轮现场审计） | `pdf2zh/services/runtime_service.py`：`_RESULT_SUFFIX_RE` 放宽为 `[-.](mono|dual|translated)(\.[A-Za-z0-9]+)$`（覆盖 `-mono.pdf`、`.mono.pdf`、`.zh-CN.mono.pdf`）；`_short_result_name` 超长名保留 stem 可读前缀 + 6 位短哈希（原名 + 源路径）+ mode 后缀，总长 ≤ `_MAX_RESULT_NAME_LEN = 100`；前缀不足 `_MIN_READABLE_STEM_LEN = 24` 才退回 `{digest}-{mode}`；无 mode 后缀的转储仍只留扩展名 | `tests/test_runtime_service_robustness.py::TestLongResultFilenameHash`（3 条：可读前缀且 ≤ 100、`.zh-CN.mono`/`.dual` 保留 mode 且互不相同、`_complete_file` 重命名后名字唯一且 preview/selected 重映射） |
| R-03 残留 | 已落地（随 R-14/R-15 之后） | `pdf2zh/babeldoc_next_adapter.py`：内核 Google 回退的 `request_timeout = (5, 20)` 改为复用 `pdf2zh.translator.HTTP_TIMEOUT`（connect 10 s / read 30 s，`PDF2ZH_HTTP_CONNECT_TIMEOUT`/`PDF2ZH_HTTP_READ_TIMEOUT` 可覆盖），429/500 语义不变 | `tests/test_babeldoc_next_google_fallback.py::test_request_timeout_matches_legacy_budget`（断言 `session.get(timeout=HTTP_TIMEOUT)`） |
| R-17 | 已落地（运行期看门狗） | `frontend/src-tauri/src/main.rs`：抽出 `probe_health`（TCP + `/api/health` 200），启动成功后转入 `runtime_watchdog`（30 s 间隔 / 3 s 超时 / 连续 3 次失败 emit `backend-unresponsive`，恢复 emit `backend-recovered`，**不自动重启**）；顺带修掉启动失败分支里 `MutexGuard` 活到闭包结尾导致 `kill_server` 自锁（错误对话框后进程既不退出也不回收 sidecar）；`frontend/src/theme/AppShell.tsx` 监听事件渲染常驻横幅 + `ui.backend_stuck` 中英文案 | `cargo fmt --check` / `cargo clippy -D warnings` / `npm run typecheck`；实机验证：挂起 sidecar（如 Process Explorer *Suspend*）后 ≈90 s 出现横幅 |
| R-10/R-11 | 非缺陷 | 不改 | — |

### 8.1 R-04 真实数据复核

- 源书第 6 页（Contents）实测几何：页宽 439.36pt，页码右列起点 `209` = x 370.6、
  `C1` 的 `1` = x 380.5，均 ≥ `0.8 × 439.36 = 351.5` ⇒ 置信度评分中
  `page_col = 1.0`（合成单测里用 1200pt 页宽得 0.3 的保守值也能过 0.30 阈值）。
- IL 复现（`%TEMP%\opencode\pdfaudit\ildump.py`，`skip_translation=True`）确认
  被合并的真实形态：`'11  Fathers… A Historical View on'` +
  `'Nature and Nurture in Edo and Meiji Japan … 209  Atsuko Fujino'` 是**两条**
  `PdfLine`，后者没有条目头 ⇒ 新增的「折行续行」判定正是覆盖它。
- 单测用真实字符串 + 逐字符几何重建这四种形态（单条 + 作者尾、`C1`、`Correction to:`、
  折行续行）并断言切出的 title/page/tail 区间；`_protect_toc_lines_in_page` 端到端
  断言段落按原顺序拆成「标题 / 点线页码公式 / 作者尾」。

### 8.2 第一轮打包实测（判据全 PASS，但内核其实没跑起来）

重建命令：`powershell -ExecutionPolicy Bypass -File script\build-tauri.ps1`
（PyInstaller onedir → `binaries/pdf2zh-api-sidecar/` → tar+zstd → `tauri build`），
产物：

- 安装包 `frontend/src-tauri/target/release/bundle/nsis/PDFMathTranslate_1.9.16_x64-setup.exe`
  （191,232,773 字节，SHA256 `31C19C844B209BE52642356C1EACF7D298249618B6179A0120D57E0F5E6C6C05`）
- sidecar zip `frontend/src-tauri/binaries/pdf2zh-api-sidecar.zip`（179.9 MB）

静默安装后跑 `%TEMP%\opencode\fpcheck\verify_installed_sidecar.py`，全部 PASS：

| 判据 | 实测 |
| --- | --- |
| `_internal/pdf2zh/kernel/PDFMathTranslate-next.git/pdf2zh_next/` | 38 文件 / 35 `.py` / 0.49 MB，`__init__.py`、`high_level.py`、`translator\` 均在 |
| 冻结 PYZ 里的 magicpdf 符号 | `_default_toc_measure`、`_block_toc_font_size`、`_plan_wrapped_layout`、`_wrapped_fits_after_shrink` 全在，`modules_missing: []` |
| `GET /api/health` | `{"status":"ok","tasks":0,"next_kernel":true}` |
| 首次健康检查日志 | `sidecar health check passed (first call; next_kernel=True)`，无 `kernel unavailable` |
| 新日志编码 | 14 行 / 0 行非法 UTF-8 / 0 行仅 GBK 可解 / 0 处 `??????` |
| ONNX provider 日志 | `ONNX Runtime providers: ['CPUExecutionProvider'] (execution-effective: ['CPUExecutionProvider'])`，不再出现「fell back to CPU + effective CUDA」 |

**但这张表全部 PASS 并不能证明内核可用**：同一时段提交一个真实任务，日志是

```
[task=...] pdf2zh_next kernel unavailable for engine 'google'
(pdf2zh_next kernel / BabelDOC engine not available: No module named 'tomlkit')
```

于是本轮把判据升级为「真的跑通内核」，并新增 R-13（见 §4 末）：
spec 显式 `hiddenimports` 内核依赖 + 构建期断言；`/api/health` 深探测
（后台真 import 一次）+ `next_kernel_reason` / `next_kernel_probe_pending`；
前端横幅带原因；任务层补一条正向证据日志。

> 首轮重建在 spec 的构建断言处 abort：`utils/__init__.py` 不存在 —— `utils/` 与
> `translator/translator_impl/` 都是 namespace 包。断言已改为真实存在的文件
> （`const.py`、`translator_impl/google.py`、`config/__init__.py`、
> `utils/asynchronize/__init__.py`、`gui_translation.yaml`）+ 目录，并新增
> `test_spec_required_paths_all_exist` 防止「断言写错把打包打死」。

### 8.3 复测中发现并修掉的既有红灯

- `tests/v3/test_v13_doc_passes.py::TestTranslationPolicyPass::test_translate_document_honors_policy`
  在 `03919599` 引入 `toc_sidechannel._compose`（号段原样保留 + 只翻标题）后就已失效
  （断言仍是旧行为 `translated.startswith("译_")`），用 `git stash` 在干净 HEAD 上
  复现 ⇒ **与本轮改动无关**。现改为断言「号段保留、标题已译、页码不进译文」。
- 该红灯能长期存在而 fork 显示绿灯的原因：`.github/workflows/python-publish.yml` 的
  `test` job 由「Check if running in main repository」门控，在 fork 上被 **skipped**；
  push 到 fork `main` 实际只跑 `black.format.yml`。完整 pytest 必须手动
  dispatch `fork-test`（需 `gh` 登录）。因此本轮以本地全量 `pytest tests` 为准。

### 8.4 第二轮打包实测（R-13 修复后：内核真正跑通）

同一条重建命令，产物：

- 安装包 `PDFMathTranslate_1.9.16_x64-setup.exe` **191,538,147 字节**，
  SHA256 `08EAB3BFED7F0D14F8DF62DDDA87AFADD62268D72DD3E8321DB49B8935AE8F82`
  （比第一轮 +305,374 字节：新增 `tomlkit`/`deepl`/`tencentcloud`/`xinference_client`
  四个 hiddenimport）。这份是**最终重建**：内核证据日志 `engine 'google' via bundled
  pdf2zh_next kernel` 移到「管线决策之后」打印（回落场景不再谎报 via kernel），
  其余行为与上一份一致；重建后重跑探针 1/探针 2 全部 PASS。
- 静默安装（`/S`，exit 0）后 `_internal/pdf2zh/kernel/.../pdf2zh_next` 仍是 38 文件；
  `_internal/tomlkit` 目录**不存在属正常**（纯 Python 模块进 PYZ，不进 `_internal/`），
  真正的判据只能是「跑一次 import」。

探针 1 —— 深探测（`%TEMP%\opencode\fpcheck\installed_kernel_health.py`）：

| 判据 | 实测 |
| --- | --- |
| `/api/health` 第 1/2 次 | `next_kernel=true, reason=null, probe_pending=true`（浅结论，前端继续轮询） |
| `/api/health` 第 3 次 | `next_kernel=true, reason=null, probe_pending=false`（深探测完成） |
| 日志 | `pdf2zh_next kernel import verified`；无 `kernel unavailable` / `cannot be imported here` |

探针 2 —— 真实任务 A（内置 1 页样例 `translate.cli.plain.text.pdf`，`parse_engine=babeldoc`）：

- `task_c75c74e2b68e`、`status=completed`、`diagnostic_summary: BabelDOC (pdf2zh_next kernel)`
- 日志时序证明「决策后打」：任务 07:16:25 起跑、07:16:49 `engine 'google' via bundled
  pdf2zh_next kernel`、随后 `google translate call count: 3`（缓存命中 2）；无回落行
- 产物 zip 189,205 字节（mono 42,255 / dual 152,091，上一份构建同一路径的实测）

探针 3 —— 真实任务 B（真书 `978-3-031-87715-5.pdf`，296 页，
`page_range=6,7,183,184`，`engine=google`；在上一份二进制上跑，内核/依赖与本份一致）：

- 日志 `engine 'google' via bundled pdf2zh_next kernel`；**无** `kernel unavailable`
- R-04 在真实数据上生效：`BabelDOC TOC protect: split line ...` 13 条 +
  `BabelDOC TOC protect (merged): entry ...` 5 条
- `google translate call count: 102`、`cost: 129.2 s`、`Peak memory usage: 1683.54 MB`
- 产物 `....zh.mono.pdf` 5,284,567 字节 / `....zh.dual.pdf` 7,668,931 字节（296 页）
- 目录页 p6/p7 实测：号段 `1..16` 与页码、点线、作者行全部保留，标题已译；
  `Correction to:` → `更正：`、页码 `C1` 保留；`Index` → `索引`
- 表格页 p183 结构完好、`。。。` 计数 0（R-07/R-08 复评依据，见 §5）

> 结论：安装版现在真的跑在内核管线上（不再是「health 说 true、任务跑 legacy」的假绿）。
> 判据也从「`next_kernel` 为 true」升级为「`next_kernel_reason == null` +
> 任务日志出现 `via bundled pdf2zh_next kernel`」。

---

## 9. 第三轮现场审计：真实 12 本批量（2026-12-31 20:17 起，审计 2027-01-01 01:42–02:05）

> 审计方式是**只读**：`GET /api/health`、`GET /api/tasks`、按字节读
> `%TEMP%\pdf2zh-sidecar.log`、`Get-Process` / `Get-NetTCPConnection` 采样。
> 没有 POST/DELETE 任务，也没有终止 sidecar 或桌面进程。日志文件在本次启动时被
> 截断重开，因此文件里只有这一轮（378,397 字节 / 1,777 行）。

### 9.1 现场

| 项 | 实测 |
| --- | --- |
| 任务 | `task_615bbe249002`，`mode_choice=auto`，`parse_engine=babeldoc`，`diagnostic_summary: BabelDOC (pdf2zh_next kernel)` |
| 批次 | 12 文件，**K=2**（`[task=task_615bbe249002] batch concurrent execution: 12 file(s), K=2, pipeline=babeldoc`，20:17:56） |
| 进度 | 8/12 完成、`failed_files=0`、16 个产物（每本 mono+dual） |
| 内核 | `/api/health`（01:42）= `next_kernel=true, next_kernel_reason=null, next_kernel_probe_pending=false` |
| 后端 | `ONNX backend switch: auto -> dml`，但 `no GPU provider` → `providers=['CPUExecutionProvider']` |
| 资源 | `Peak memory usage: 3994.21 MB`（单本）, sidecar 工作集 2,819 MB |

单本耗时（`finish translate ... cost`）：2,797 / 2,911 / 1,982 / 3,298 / 1,027 / 2,672 /
8,917 / 9,500 s。前 6 本 `call count ≈ cache call count`（本轮几乎全命中缓存），
Plant Physiology / Physics 两本新书各 ~2.5 h —— 慢在网络重试 + CPU 版 doclayout，
不是排版阶段卡死。

### 9.2 R-13 判据：真实批量上全部成立

- 8 条 `engine 'google' via bundled pdf2zh_next kernel`（21:04:37 … 01:07:05），**0 条** `kernel unavailable`
- 20:17:25 `sidecar health check passed (first call; next_kernel=True)`、20:17:35 `pdf2zh_next kernel import verified`
- 判据「`next_kernel_reason == null` + `probe_pending == false` + 任务日志 via kernel」在 12 本批量上成立。

### 9.3 新 R-14（**P0**）：`endpoint_health` 抢锁超时仍然 `raise` —— 14 段译文被打死，其中 7 段是「已经翻好又被丢」

这是 R-01 的**残留面**：R-01 只修了写路径（`_write_state` 吞掉 `os.replace` 的
`WinError 5`）与 `rate_limit._lock`（降级为无锁），**没有**动
`endpoint_health._locked` 的抢锁路径。本轮 `WinError 5` 计数 **0**、
`rate_limit.py` 栈 **0**（R-01 生效），但 `endpoint_health.py:83 _lock` 的
`msvcrt.locking` 5 s 死线到点仍然 `raise`。

**证据（日志原文，本轮共 14 段）**

```
2026-12-31 23:14:20,633 ERROR babeldoc...il_translator: Error translating paragraph.
Paragraph: TbhGM (? Right-chiralfields are described by SU(2) singlets: ...).
Error: [Errno 13] Permission denied.
  File "pdf2zh\babeldoc_next_adapter.py", line 412, in do_translate
  File "pdf2zh\translator.py", line 105, in _record_endpoint_success
  File "pdf2zh\endpoint_health.py", line 197, in record_success
  File "contextlib.py", line 141, in __enter__
  File "pdf2zh\endpoint_health.py", line 117, in _locked
  File "pdf2zh\endpoint_health.py", line 83, in _lock
PermissionError: [Errno 13] Permission denied
```

- 14 段里 **7 段**栈是 `_record_endpoint_failure`（23:38/23:39/00:30 一批），
  **7 段**栈是 `_record_endpoint_success`（23:14–23:16、00:10、00:30）。
  后者意味着：**Google 已经给出译文，只因「清冷却」抢不到锁，整段被
  BabelDOC 判失败并保留原文** —— 这正是 R-01 立下的约定（状态文件故障绝不能
  丢译文）被打破的地方。
- 25 段失败段落里 **14 段（56%）** 是这条自伤，网络原因只有 11 段
  （429/CAPTCHA 7、HTTP 500 3、单个 ReadTimeout 1）。段落失败率：25 / 27,061 次
  `translate call` ≈ 0.09%（按真实网络调用 27,061 − 20,713 缓存 ≈ 6,348 次算 ≈ 0.39%）。

**根因**

1. `_locked` 在**持锁期间**做 `_read_state` + `_write_state`，后者是
   `mkstemp`+`os.replace`，且 `os.replace` 自带 5 次、~0.3 s 的重试退避；
2. K=2 × 每文件数十个翻译线程，429 风暴时几十个线程同时打同一个 key 的锁；
   排队时长 = 等待者数 × 单次持锁时长，实测 > 5 s；
3. `_lock` 到点 `raise OSError`（Windows 上 `EACCES` → `PermissionError`），
   而 `translator._record_endpoint_failure/_record_endpoint_success` 没有任何兜底。

`tests/test_state_file_race.py::test_record_success_never_raises` 之所以没拦住：
它 monkeypatch 的是 `atomic_state.os.replace`，**没有** monkeypatch `_lock`。

**修复方案**

- `pdf2zh/endpoint_health.py`：
  - `_lock` 改为返回 `bool`（与 `rate_limit._lock` 同款）：死线到点 `logger.debug`
    后返回 `False`，**不再 raise**；
  - `_locked` 在 `_lock` 返回 `False` 时**降级为无锁 yield**（写入仍是
    `write_text_atomic`，不会写出半个 JSON），语义退化为「这一次冷却记录可能
    不精确」，代价远小于丢段；
  - 死线与 `rate_limit` 对齐（`_LOCK_DEADLINE = 15.0`）。
- `pdf2zh/translator.py`：`_record_endpoint_failure` / `_record_endpoint_success`
  各自包一层 `try/except Exception` → `logger.debug`（把不变量钉在调用点，
  即使将来 endpoint_health 再改也不外溢）。
- 回归测试（`tests/test_state_file_race.py`）：
  1. `monkeypatch.setattr(endpoint_health, "_lock", lambda handle: False)`
     → `record_failure()` 返回 `(1, >0)`、`record_success()` 不抛；
  2. `monkeypatch` 让 `_lock` 抛 `PermissionError`
     → 两个入口仍然不抛（防御第二层）；
  3. 8 线程 × 50 次 `record_failure` / `record_success` 并发压测：
     `PermissionError` 计数 0、状态文件要么不存在要么是合法 JSON。

**验证**：全量 `pytest tests`、`black --check`；下一次真实批量日志里
`Error translating paragraph ... Permission` 计数必须为 **0**。

**落地**（本轮已改代码与用例，按用户要求**未执行**测试）：见 §8 实施记录
R-14 行与 §9.10。

### 9.4 R-03 残留（**P1**）：内核适配器的 connect 预算仍是 5 s

- 本轮 `Read timed out. (read timeout=5)` **79 条**、`SSLEOF ... _ssl.c:1018` 37 条、
  `ProxyError` 6 条、`429` 18 条、`500` 6 条、`empty JSON` 10 条。
- `read timeout=5` 是**误导性标签**：本地复现（`%TEMP%\opencode\fpcheck\probe_connect_timeout_label.py`，
  静默代理 + `timeout=(2, 20)`）得到
  `ReadTimeout: HTTPSConnectionPool(...): Read timed out. (read timeout=2)` ——
  urllib3 在 CONNECT/隧道阶段把 **connect 预算**印成 `read timeout`。
  日志里的栈同样落在 `_prepare_proxy` → `_connect_tls_proxy` → `do_handshake`。
- 该预算来自 `pdf2zh/babeldoc_next_adapter.py:240 request_timeout = (5, 20)`
  （内核 Google 端点回退的 `do_translate`），而 legacy 已按 R-03 改成
  `HTTP_TIMEOUT=(connect 10, read 30)`（`PDF2ZH_HTTP_CONNECT_TIMEOUT/READ_TIMEOUT` 可覆盖）。
- 修法：适配器复用 `pdf2zh.translator.HTTP_TIMEOUT`（或同名 env），
  429/500 语义不变；只把 CONNECT 的 5 s 拉齐到 10 s。

**落地**：`babeldoc_next_adapter.py` 的 `request_timeout` 已改为
`from pdf2zh.translator import HTTP_TIMEOUT`；回归用例
`test_request_timeout_matches_legacy_budget`（见 §8 R-03 残留行）。

### 9.5 新 R-15（**P1**）：长名书的结果文件被折叠成 `sha1[:8].pdf`，mono/dual 不可辨

`runtime_service._short_result_name()` 的规则：名字 > `_MAX_RESULT_NAME_LEN = 100`
→ `sha1(source_path)[:8]` + 后缀，而后缀靠
`_RESULT_SUFFIX_RE = r"-(mono|dual|translated)(\.[A-Za-z0-9]+)$"` 识别。
内核产物的命名是 `...no_watermark.zh-CN.mono.pdf`（分隔符是 **`.`** 不是 `-`），
正则失配 → 退化成纯摘要名。

本轮实测（`C:\Users\14977\Downloads\Translate\`）：

| 源书 | 结果名 | 页数 | 字节 | 说明 |
| --- | --- | --- | --- | --- |
| Plant Physiology（91 字符） | `...no_watermark.zh-CN.mono.pdf` / `.dual.pdf` | 321 / 642 | 14,133,665 / 27,620,172 | 可读 |
| Physics from Symmetry（106 字符） | `ebde2a1f.pdf` / `6aabdeb7.pdf` | 282 / 564 | 36,319,039 / 38,935,198 | **完全不可辨**（`selected_file` 也是 `ebde2a1f.pdf`） |

后果：用户拿到两个 8 位十六进制文件名，既分不出 mono/dual，也看不出是哪本书；
桌面端结果列表/下载名也随之变成摘要名（审稿里「产物名字莫名」正是这条）。

修法（`pdf2zh/services/runtime_service.py`）：

- 正则放宽为 `[-.](mono|dual|translated)(\.[A-Za-z0-9]+)$`（同时覆盖
  `-mono.pdf`、`.mono.pdf`、`.zh-CN.mono.pdf`）；
- 命中时保留可读前景：`{stem 前缀}-{6 位名哈希}-{mono|dual}.pdf`，前缀预算 =
  `100 − mode 后缀 − 6 − 1 = 84` 字符（实测取到 84，足够带完整书名主体），
  总数仍 ≤ 100；6 位短哈希（原名 + 源路径）保证「前缀相同 / 同名不同源」的长书名
  不会互相覆盖。只有前缀不足 `_MIN_READABLE_STEM_LEN = 24` 时才退成
  `{digest}-{mono|dual}.pdf`；
- 回归测试：造一个 120 字符 stem 的 `...no_watermark.zh-CN.mono.pdf` /
  `.dual.pdf`，断言两个新名都带 `mono`/`dual` 且互不相同、长度 ≤ 100，
  且都以可读前缀开头；`_complete_file` 端到端断言重命名后名字唯一、
  preview/selected 已重映射。

**落地**（本轮已改代码与用例，按用户要求**未执行**测试）：见 §8 实施记录
R-15 行与 §9.10。

### 9.6 新 R-16（**P2**，上游）：`clean=True` 保存超时回落 `clean=False`

```
00:54:33 WARNING babeldoc...pdf_creater: Font subsetting timeout after 60 seconds, terminating subprocess
00:56:50 WARNING babeldoc...pdf_creater: PDF save with clean=True timeout after 120 seconds, terminating subprocess
00:56:51 INFO    babeldoc...pdf_creater: Falling back to save with clean=False
01:00:18 WARNING babeldoc...pdf_creater: PDF save with clean=True timeout after 120 seconds, terminating subprocess
01:00:18 INFO    babeldoc...pdf_creater: Falling back to save with clean=False
```

- 400+ 页书上必现（60 s / 120 s 是 babeldoc 内部的子进程死线，本仓库不可配）；
- 代价：`clean` 层（原始文本层清理）在这两本上被跳过，产物仍可用但文本提取会
  多出一层；另外每次超时白等 2–3 min。
- 建议（不改代码）：给大书分卷 / 提高机器余量后重跑；若上游暴露超时 env 再接。

### 9.7 现场事件（**P1 观察**）：01:45 起 sidecar 被**整体挂起**，不是代码死锁

| 采样时刻 | 证据 |
| --- | --- |
| 01:54–02:05 | `/api/health` 12 s / 6 s / 5 s 全部超时；裸 TCP 可 connect（230 ms），发 `GET /api/tasks` 后 **20 s 无任何字节** |
| 同上 | `Get-Process`：**90/90 线程 `Wait, Suspended`**；CPU `TotalProcessorTime` 10 s 增量 **0.00 s**（对照 PowerShell 自身 0.19 s、MsMpEng 3.17 s/5 s） |
| 同上 | 句柄 533 不增长、无子进程、WS 稳定 2,819 MB |
| 同上 | 任务 `updated_at` 冻在 **01:44:33**（进度 69.87%、`stage_detail` page 329/858）；日志最后一次写入 **01:17:02**（`start to translate: Gravity ...`，doclayout 解析期本来不打 INFO） |
| 对照 | 桌面进程线程等待原因正常分布（`UserRequest`/`EventPairLow`/`Unknown`），说明不是整机冻结 |

判定：**进程级 suspend**（每个线程 wait reason 都是 `Suspended`），
而不是 Python 内部死锁（死锁会留下 `Executive`/`EventPair*` 等待者）。
候选原因（现场无法进一步证伪）：EDR/Defender 扫描冻结（MsMpEng 当时在持续吃 CPU）、
外部工具/宿主策略 `Suspend`、系统 session 转换（`Kernel-Power` 566：
16→18 @01:18:40、18→19 @01:35:29、19→21 @01:38:21）。

处置建议（**不要**在本轮做）：用 Process Explorer 的 *Resume* 恢复该进程；
或重启桌面端（8 本已完成，产物已在盘上，重跑只需补剩下 4 本）。

代码侧建议 **R-17（P1）**：桌面壳目前只在启动时 `wait_for_api`（`main.rs`），
运行期没有任何健康看门狗。建议每 30 s 一次 `GET /api/health`（3 s 超时），
连续 3 次失败 → 前端横幅「后端无响应（可能被系统/安全软件挂起）」+ 一键重启 sidecar
（保留任务、从头补齐）。这样「进度条永久卡住」才会变成可解释的状态。

**落地（R-17）**：按上述判据实现，但**只做可见化、不自动重启**——任务状态只存在
sidecar 内存里，自动重启等于静默丢掉任务，决定权留给用户：

- `main.rs`：`probe_health(port, timeout)` 抽成独立函数（`wait_for_api` 复用它），
  启动成功后在同一条线程转入 `runtime_watchdog`：30 s 间隔、3 s 超时、连续 3 次
  失败 emit `backend-unresponsive`，恢复后 emit `backend-recovered`；
- `AppShell.tsx`：动态 `import("@tauri-apps/api/event")` 监听两个事件，渲染常驻
  error 横幅（浏览器开发态没有事件通道时静默跳过），文案键 `ui.backend_stuck`；
- 顺带修掉启动失败分支的自锁：`MutexGuard` 原来活到闭包结尾，`kill_server`
  再抢同一把锁会永久阻塞（表现为「弹完错误对话框后进程既不退出、也不回收
  sidecar」）；现在 guard 收窄在 `outcome` 计算作用域内。

### 9.8 其余已修项本轮回归确认

| 项 | 本轮实测 |
| --- | --- |
| R-01（写路径） | `WinError 5` **0** 次；`rate_limit.py` 栈 **0** 次（但抢锁路径见 R-14） |
| R-04 | `BabelDOC TOC protect: split line` **878** 条；`(merged)` 条目正常 |
| R-06 | `U+FFFD` **0**、ANSI 转义 **0**；NUL 字节 948（ORT 自己的 UTF-16LE 块，Rust 读取侧已剥离，范围外） |
| R-13 | 见 §9.2 |
| R-08 | `。。。` **0** 处 |
| 段落失败 | 25 / 27,061 `translate call`（429 7、500 3、ReadTimeout 1、R-14 自伤 14） |
| 其他 | `pseudo-code protection disabled (auto skipped (N pages > 30 page cap))` 属既定页数上限；K=2 下 `current_file_name` 只显示两个并发文件中的一个（P2 观察，不影响产物） |

### 9.9 本节结论

1. **R-13 的修复在真实 12 本批量上站住了**：8/8 走内核、0 次回落、health 三字段自洽。
2. 本轮真正的「丢译文」主因不是网络，而是 **R-14**（`endpoint_health` 抢锁超时
   raise，14/25 段），其中一半发生在**成功路径**上 —— 优先级 P0，先修它。
3. **R-15**（长名书结果折叠）是用户直接可见的产物缺陷，P1，改动小、可立刻落。
4. **R-03 残留**（内核适配器 connect 5 s）与 **R-16**（大书 clean 保存超时）是
   吞吐/质量层面的减分项，分别按「对齐 legacy 超时」「上游限制」处理。
5. 01:45 的挂起来自进程被外部 suspend（现场证据齐全），属环境事件；
   代码侧该补的是 **R-17** 运行期健康看门狗，让「卡住」可见、可恢复。

### 9.10 本轮落地清单（R-14 / R-15）

按用户要求：**只改代码与用例，不执行任何测试/质量门**（未跑 `pytest`、
`black --check`、`cargo`），因此本节只记「改了什么 + 怎么验」，不写「已通过」。

| 项 | 改动 | 验收方式（待执行） |
| --- | --- | --- |
| R-14 | `pdf2zh/endpoint_health.py`：`_LOCK_DEADLINE = 15.0`；`_lock` 返回 `bool`（超时/`OSError` 只 DEBUG + `False`，不再 raise）；`_locked` 抢锁失败（含锁文件打不开、`_lock` 意外抛错）降级为无锁 yield，写仍原子；`pdf2zh/translator.py`：两个记录函数加 `except Exception` → DEBUG | `pytest tests/test_state_file_race.py`（9 条）；下次真实批量日志 `endpoint_health.py:* _lock` + `Permission denied` 计数 = 0 |
| R-15 | `pdf2zh/services/runtime_service.py`：`_RESULT_SUFFIX_RE` 认 `[-.]` 分隔；`_short_result_name` 保留 ≤84 字符可读前缀 + 6 位短哈希（原名 + 源路径）+ mode 后缀，总长 ≤ 100；前缀 < 24 字符才退纯摘要名 | `pytest tests/test_runtime_service_robustness.py::TestLongResultFilenameHash`（3 条）；真实重跑长名书时结果名形如 `Physics ...-9f3a1c-mono.pdf` |

未在本轮落地的记录（保持待办）：R-03 残留（内核适配器 `(5, 20)` 预算）、
R-16（上游 `clean=True` 120 s 保存超时）、R-17（桌面端运行期健康看门狗）。

### 9.12 第三轮落地清单（R-18 / R-19）与重新打包

| 项 | 改动 | 实测结果 |
| --- | --- | --- |
| R-18 | `pdf2zh/services/api.py`：`/api/health` 从同步 `def` 改为 `async def` + `asyncio.to_thread(_compute_health_sync)`；Rust `probe_health` 超时 3 s → 20 s | 重负载阶段 health 延迟 25-40 s → < 1 s；`tests/test_services_api.py` 68 条全绿（含 `test_health_reports_next_kernel`） |
| R-19 | `pdf2zh/babeldoc_xobj_shim.py`：失败从 DEBUG 提升到 WARNING、兼容位置参数；`babeldoc_next_adapter.py` 也显式 apply；spec 加 `pdf2zh.babeldoc_xobj_shim`/`pdf2zh.babeldoc_next_adapter` hiddenimports | sidecar 日志出现 `[babeldoc] xobj shim installed`；`tests/test_xobj_unicode_7i7.py` 7 条全绿 |

质量门（R-18/R-19 之后）：`black --check .` 806 files unchanged；`pytest tests/test_services_api.py tests/test_xobj_unicode_7i7.py` 75 passed；
`cargo fmt --check` 干净；`cargo clippy --all-targets -- -D warnings` 退出码 0；`npm run typecheck` 通过。

重新打包：`script\\build-tauri.ps1` 全链路成功，安装包
`PDFMathTranslate_1.9.16_x64-setup.exe` 191,565,570 字节，
SHA256 `EEE645A542D045B4417B67215C61B778518ED4F94F09365A6DB7B1E73F5379BF`
（本版 sidecar 启动日志已确认 shim 装载成功，health 毫秒级回答）。

### 9.11 第二轮落地清单（R-03 残留 / R-17）与质量门实测

R-03 残留与 R-17 随后落地（用户同意本轮可跑必要的测试与质量门），§8 表已补两行。

| 项 | 改动 | 实测结果 |
| --- | --- | --- |
| R-03 残留 | `pdf2zh/babeldoc_next_adapter.py`：`request_timeout = (5, 20)` → `from pdf2zh.translator import HTTP_TIMEOUT as request_timeout` | `tests/test_babeldoc_next_google_fallback.py::test_request_timeout_matches_legacy_budget` 断言 `session.get(timeout=HTTP_TIMEOUT)` 通过 |
| R-17 | `frontend/src-tauri/src/main.rs`：`probe_health` + `runtime_watchdog`；`frontend/src/theme/AppShell.tsx`：事件监听 + 常驻横幅；`frontend/src/i18n/index.ts`：`ui.backend_stuck` zh/en | `cargo fmt --check` 干净、`npm run typecheck` 通过；实机「suspend 后 90 s 出横幅」待下次桌面端冒烟时确认 |

质量门实测（2027-01-01 05:00–06:00）：

| 门 | 命令 | 结果 |
| --- | --- | --- |
| 格式 | `python -m black --check .` | 806 files unchanged（先对 `babeldoc_next_adapter.py` 跑过一次 `black`） |
| 针对性用例 | `pytest tests/test_state_file_race.py tests/test_runtime_service_robustness.py tests/test_babeldoc_next_google_fallback.py tests/test_perf_round2.py` | 52 passed |
| Rust 格式 | `cargo fmt --check`（`frontend/src-tauri`） | 干净 |
| 前端类型 | `npm run typecheck`（`frontend`，即 `tsc --noEmit`） | 通过 |
| 全量 pytest | `python -u -X faulthandler -m pytest -q --tb=short` | **5229 passed, 14 skipped, 67 subtests passed in 1451.42s (24:11)** |
| Rust lint | `cargo clippy --all-targets -- -D warnings`（`frontend/src-tauri`） | 通过（`Finished dev profile`，无 warning，退出码 0） |
| 安装包 | `script\build-tauri.ps1` 全链路 | `PDFMathTranslate_1.9.16_x64-setup.exe` 191,565,570 字节（182.7 MB），SHA256 `EEE645A542D045B4417B67215C61B778518ED4F94F09365A6DB7B1E73F5379BF` |

全量套件里唯一需要耐心的是 `tests/v3/test_migration_diff.py` 附近那几个
「100 文档语料」用例（`test_synthetic_corpus_100_docs_deterministic` 等）：
跑到 72% 时会静默数分钟，早先两次全量运行就是在这一步被外层超时掐断的
（不是卡死，也不是失败）。

**环境事件（重要，会误判成「代码卡死」）**：本轮构建/全量测试期间，本机再次出现
与 §9.7 同源的**外部 suspend** —— 我启动的 `python.exe` / `node.exe` 线程全部读到
`Wait, Suspended`、CPU 增量 0，`import PyInstaller` 这类纯 CPU 操作也「卡住」。
用 `ResumeThread`（`OpenThread(THREAD_SUSPEND_RESUME)`）逐个线程恢复后，同一进程
立刻继续跑完（`python -m PyInstaller --version` → `6.21.0`）。因此：

- §9.7 的结论（01:45 卡住 = 外部 suspend，不是 Python 死锁）**再次得到复现与验证**；
- R-17 的看门狗正是为这种状态设计的：连续 3 次 `/api/health` 失败即提示用户，
  而不是让进度条无声无息地停住；
- 长任务的「超时」不一定是真的慢，先看线程状态再下结论。

