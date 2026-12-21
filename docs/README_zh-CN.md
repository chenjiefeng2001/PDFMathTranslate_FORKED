<div align="center">

[English](../README.md) | 简体中文 | [繁體中文](README_zh-TW.md) | [日本語](README_ja-JP.md)

<img src="./images/banner.png" width="320px"  alt="PDF2ZH"/>  

<h2 id="title">PDFMathTranslate</h2>

<p>
  <!-- PyPI -->
  <a href="https://pypi.org/project/pdf2zh/">
    <img src="https://img.shields.io/pypi/v/pdf2zh"/></a>
  <a href="https://pepy.tech/projects/pdf2zh">
    <img src="https://static.pepy.tech/badge/pdf2zh"></a>
  <a href="https://hub.docker.com/repository/docker/byaidu/pdf2zh">
    <img src="https://img.shields.io/docker/pulls/byaidu/pdf2zh"></a>
  <!-- License -->
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/Byaidu/PDFMathTranslate"/></a>
  <a href="https://huggingface.co/spaces/reycn/PDFMathTranslate-Docker">
    <img src="https://img.shields.io/badge/%F0%9F%A4%97-Online%20Demo-FF9E0D"/></a>
  <a href="https://www.modelscope.cn/studios/AI-ModelScope/PDFMathTranslate">
    <img src="https://img.shields.io/badge/ModelScope-Demo-blue"></a>
  <a href="https://github.com/Byaidu/PDFMathTranslate/pulls">
    <img src="https://img.shields.io/badge/contributions-welcome-green"/></a>
  <a href="https://gitcode.com/Byaidu/PDFMathTranslate/overview">
    <img src="https://gitcode.com/Byaidu/PDFMathTranslate/star/badge.svg"></a>
  <a href="https://t.me/+Z9_SgnxmsmA5NzBl">
    <img src="https://img.shields.io/badge/Telegram-2CA5E0?style=flat-squeare&logo=telegram&logoColor=white"/></a>
</p>

<a href="https://trendshift.io/repositories/12424" target="_blank"><img src="https://trendshift.io/api/badge/repositories/12424" alt="Byaidu%2FPDFMathTranslate | Trendshift" style="width: 250px; height: 55px;" width="250" height="55"/></a>

</div>

科学 PDF 文档翻译及双语对照工具

- 📊 保留公式、图表、目录和注释 *([预览效果](#preview))*
- 🌐 支持 [多种语言](./ADVANCED.md#language) 和 [诸多翻译服务](./ADVANCED.md#services)
- 🤖 提供 [命令行工具](#usage)，[图形交互界面](#gui)，以及 [容器化部署](#docker)
- 🛡️ 长时间运行可靠性：任务自愈看门狗、有限重试、队列活性看门狗、按线程隔离的连接池，保证大文档翻译不悬挂、不连接风暴
- 🔄 可切换解析引擎：内置 BabelDOC / legacy（pdfminer），可选 MinerU/magic-pdf（`--parse-engine magicpdf`）用于扫描件与损坏文本层，引擎不可用时自动降级 legacy 内核
- ⚡ 并行页面处理：worker 进程隔离、GPU 后端传播、worker 崩溃自动降级 CPU
- 📚 并发批处理：多文件任务同时翻译多个文档（`PDF2ZH_BATCH_CONCURRENCY`，默认 2、上限 4），总体进度单调平滑、逐文件记录结果与失败——单个文件失败不会中断整批

欢迎在 [GitHub Issues](https://github.com/Byaidu/PDFMathTranslate/issues) 或 [Telegram 用户群](https://t.me/+Z9_SgnxmsmA5NzBl)

有关如何贡献的详细信息，请查阅 [贡献指南](https://github.com/Byaidu/PDFMathTranslate/wiki/Contribution-Guide---%E8%B4%A1%E7%8C%AE%E6%8C%87%E5%8D%97)

<h2 id="updates">更新</h2>
- [2026年8月24日] 并发批处理：多文件任务按并发度并行处理文件（`PDF2ZH_BATCH_CONCURRENCY`，默认 2、钳制 1–4；设 1 恢复严格串行语义），总体进度线性聚合、逐文件结果加锁入账不互丢
- [2026年8月17日] 可切换解析引擎：以 MinerU/magic-pdf 作为可选 PDF 解析层（`--parse-engine magicpdf`、`--magicpdf-ocr`、`--magicpdf-render`），自动生成配置 + 权重预检 + legacy 熔断降级；BabelDOC OCR 三态开关（`--babeldoc-ocr`）；GPU 后端传播到 BabelDOC 内部 doclayout ONNX 会话（`PDF2ZH_BABELDOC_BACKEND`）
- [2026年8月13日] 可靠性加固：翻译重试止损（`PDF2ZH_TRANSLATE_RETRY`）、终态任务自动清理（`PDF2ZH_TASK_RETENTION_SECONDS`）、GUI 队列活性看门狗、控制按钮直连（取消/暂停/继续/跳过/下载不再排队）
- [2026年8月13日] 并行引擎：worker 进程隔离 + GPU 后端传播（`--backend`）、worker 崩溃自动降级 CPU、失败分块增量重试 + 串行补跑、主进程模型预热 + 原子化优化缓存发布
- [2026年8月13日] 翻译传输层加固：按线程连接池（32）消除 "Connection pool is full" 连接风暴；Google 429/CAPTCHA 快速失败并给出可操作提示；超长文本（>4000 字符）分段翻译，修复静默截断；请求超时防黑洞悬挂
- [2026年8月13日] 无文本文档透传：扫描件/纯矢量/纯图片 PDF 直接透传，不再嵌入数 MB 字体（此前 603KB 输入膨胀至 ~10MB 输出）；CLI 自动创建输出目录并正确支持并行参数

- [2026年3月23日] 实验性支持 v2.0 翻译内核，使用隔离环境运行（`--mode precise`）。（由[@reycn](https://github.com/reycn) 提交）

- [2026年3月22日] 支持 MiniMax（由[@octo-patch](https://github.com/octo-patch) 提交的PR）

- [2026年3月22日] 修复与 OpenAI 相关的问题（由[@samqin123](https://github.com/samqin123) 提交的PR）

- [2026年3月22日] 修复与 HTTP 相关的问题（由[@soukouki](https://github.com/soukouki) 提交的PR）

- [2026年3月22日] 在 mac 和 OONX 平台上加快模型加载速度，GUI 启动，版本打印和持续集成。（由[@reycn](https://github.com/reycn) 提交）
- [2025 年 2 月 22 日] 更好的发布 CI 和精心打包的 windows-amd64 exe (由 [@awwaawwa](https://github.com/awwaawwa) 提供)
- [2024 年 12 月 24 日] 翻译器现在支持在 [Xinference](https://github.com/xorbitsai/inference) 上使用本地模型 _(由 [@imClumsyPanda](https://github.com/imClumsyPanda) 提供)_

<h2 id="preview">预览</h2>
<div align="center">
<img src="./images/preview.gif" width="80%"/>
</div>

<h2 id="demo">在线演示 🌟</h2>

<h2 id="demo">在线服务 🌟</h2>

您可以通过以下演示尝试我们的应用程序：

- [公共免费服务](https://pdf2zh.com/) 在线使用，无需安装 _(推荐)_。
- [沉浸式翻译 - BabelDOC](https://app.immersivetranslate.com/babel-doc/) 每月免费 1000 页 _(推荐)_
- [在 HuggingFace 上托管的演示](https://huggingface.co/spaces/reycn/PDFMathTranslate-Docker)
- [在 ModelScope 上托管的演示](https://www.modelscope.cn/studios/AI-ModelScope/PDFMathTranslate) 无需安装。

请注意演示的计算资源有限，请避免滥用它们。
<h2 id="install">安装和使用</h2>

### 方法

针对不同的使用案例，我们提供不同的方法来使用我们的程序：

<details open>
  <summary>1. UV 安装</summary>

1. 安装 Python (3.11 <= 版本 <= 3.12)
2. 安装我们的包：

   ```bash
   pip install uv
   uv tool install --python 3.12 pdf2zh
   ```

3. 执行翻译，文件生成在 [当前工作目录](https://chatgpt.com/share/6745ed36-9acc-800e-8a90-59204bd13444)：

   ```bash
   pdf2zh document.pdf
   ```

</details>

<details>
  <summary>2. Windows exe</summary>

1. 从 [发布页面](https://github.com/Byaidu/PDFMathTranslate/releases) 下载 pdf2zh-version-win64.zip

2. 解压缩并双击 `pdf2zh.exe` 运行。

</details>

<details>
  <summary id="gui">3. 图形用户界面</summary>
1. 安装 Python (3.11 <= 版本 <= 3.12)
2. 安装我们的包：

```bash
pip install pdf2zh
```

3. 在浏览器中开始使用：

   ```bash
   pdf2zh -i
   ```

4. 如果您的浏览器没有自动启动，请访问

   ```bash
   http://localhost:7860/
   ```

   <img src="./images/gui.gif" width="500"/>

GUI 支持基于 SSE 的实时事件流（`Last-Event-ID` 断线重连恢复）、带 ETA 的实时进度、多文件队列与逐个文件的暂停/继续/跳过，上传大小限制可配置（`--max-file-size`，默认 100 MB）。

有关更多详细信息，请参阅 [GUI 文档](./README_GUI.md)。

</details>

<details>
  <summary id="docker">4. Docker</summary>

1. 拉取并运行：

   ```bash
   docker pull byaidu/pdf2zh
   docker run -d -p 7860:7860 byaidu/pdf2zh
   ```

2. 在浏览器中打开：

   ```
   http://localhost:7860/
   ```

对于云服务上的 docker 部署：

<div>
<a href="https://www.heroku.com/deploy?template=https://github.com/Byaidu/PDFMathTranslate">
  <img src="https://www.herokucdn.com/deploy/button.svg" alt="部署" height="26"></a>
<a href="https://render.com/deploy">
  <img src="https://render.com/images/deploy-to-render-button.svg" alt="部署到 Koyeb" height="26"></a>
<a href="https://zeabur.com/templates/5FQIGX?referralCode=reycn">
  <img src="https://zeabur.com/button.svg" alt="在 Zeabur 上部署" height="26"></a>
<a href="https://template.sealos.io/deploy?templateName=pdf2zh">
  <img src="https://sealos.io/Deploy-on-Sealos.svg" alt="在 Sealos 上部署" height="26"></a>
<a href="https://app.koyeb.com/deploy?type=git&builder=buildpack&repository=github.com/Byaidu/PDFMathTranslate&branch=main&name=pdf-math-translate">
  <img src="https://www.koyeb.com/static/images/deploy/button.svg" alt="部署到 Koyeb" height="26"></a>
</div>

</details>

<details>
  <summary>5. Zotero 插件</summary>

有关更多细节，请参见 [Zotero PDF2zh](https://github.com/guaguastandup/zotero-pdf2zh)。

</details>

<details>
  <summary>6. 命令行</summary>

1. 已安装 Python（3.11 <= 版本 <= 3.12）
2. 安装我们的包：

   ```bash
   pip install pdf2zh
   ```

3. 执行翻译，文件生成在 [当前工作目录](https://chatgpt.com/share/6745ed36-9acc-800e-8a90-59204bd13444):

   ```bash
   pdf2zh document.pdf
   ```

</details>

> [!TIP]
>
> - 如果你使用 Windows 并在下载后无法打开文件，请安装 [vc_redist.x64.exe](https://aka.ms/vs/17/release/vc_redist.x64.exe) 并重试。
>
> - 如果你无法访问 Docker Hub，请尝试在 [GitHub 容器注册中心](https://github.com/Byaidu/PDFMathTranslate/pkgs/container/pdfmathtranslate) 上使用该镜像。
> ```bash
> docker pull ghcr.io/byaidu/pdfmathtranslate
> docker run -d -p 7860:7860 ghcr.io/byaidu/pdfmathtranslate
> ```

### 无法安装？

当前程序在工作前需要一个 AI 模型 (`wybxc/DocLayout-YOLO-DocStructBench-onnx`)，一些用户由于网络问题无法下载。如果你在下载此模型时遇到问题，我们提供以下环境变量的解决方法：

```shell
set HF_ENDPOINT=https://hf-mirror.com
```

对于 PowerShell 用户：

```shell
$env:HF_ENDPOINT = https://hf-mirror.com
```

如果此解决方案对您无效或您遇到其他问题，请参阅 [常见问题解答](https://github.com/Byaidu/PDFMathTranslate/wiki#-faq--%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98)。


<h2 id="usage">高级选项</h2>

在命令行中执行翻译命令，在当前工作目录下生成译文文档 `example-mono.pdf` 和双语对照文档 `example-dual.pdf`，默认使用 Google 翻译服务，更多支持的服务在[这里](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#services))。

<img src="./images/cmd.explained.png" width="580px"  alt="cmd"/>  

在下表中，我们列出了所有高级选项供参考：

| 选项         | 功能                                                                                                          | 示例                                           |
| ------------ | ------------------------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| files        | 本地文件                                                                                                     | `pdf2zh ~/local.pdf`                           |
| links        | 在线文件                                                                                                     | `pdf2zh http://arxiv.org/paper.pdf`            |
| `-i`         | [进入 GUI](#gui)                                                                                            | `pdf2zh -i`                                    |
| `-p`         | [部分文档翻译](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#partial)                | `pdf2zh example.pdf -p 1`                      |
| `-li`        | [源语言](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#languages)                    | `pdf2zh example.pdf -li en`                    |
| `-lo`        | [目标语言](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#languages)                  | `pdf2zh example.pdf -lo zh`                    |
| `-s`         | [翻译服务](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#services)                   | `pdf2zh example.pdf -s deepl`                  |
| `-t`         | [多线程](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#threads)                      | `pdf2zh example.pdf -t 1`                      |
| `-o`         | 输出目录                                                                                                     | `pdf2zh example.pdf -o output`                 |
| `-f`, `-c`   | [异常](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#exceptions)                     | `pdf2zh example.pdf -f "(MS.*)"`               |
| `-cp`        | 兼容模式                                                                                                     | `pdf2zh example.pdf --compatible`              |
| `--share`    | 公开链接                                                                                                     | `pdf2zh -i --share`                            |
| `--authorized` | [授权](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#auth)                         | `pdf2zh -i --authorized users.txt [auth.html]` |
| `--prompt`   | [自定义提示](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#prompt)                   | `pdf2zh --prompt [prompt.txt]`                 |
| `--onnx`     | [使用自定义 DocLayout-YOLO ONNX 模型]                                                                        | `pdf2zh --onnx [onnx/model/path]`              |
| `--serverport` | [使用自定义 WebUI 端口]                                                                                    | `pdf2zh --serverport 7860`                     |
| `--dir`      | [批量翻译]                                                                                                   | `pdf2zh --dir /path/to/translate/`             |
| `--config`   | [配置文件](https://github.com/Byaidu/PDFMathTranslate/blob/main/docs/ADVANCED.md#cofig)                       | `pdf2zh --config /path/to/config/config.json`  |
| `--serverport` | [自定义 gradio 服务器端口]                                                                                 | `pdf2zh --serverport 7860`                     |
| `--mode`   | 翻译模式：`fast`（默认，v1）或 `precise`（v2，实验性，需要 pdf2zh_next 子模块）                                | `pdf2zh --mode precise example.pdf`            |
| `--babeldoc`| 使用实验性后端 [BabelDOC](https://funstory-ai.github.io/BabelDOC/) 翻译 |`pdf2zh --babeldoc` -s openai example.pdf|
| `--parse-engine` | PDF 解析/排版引擎：`auto`（默认）、`legacy`、`babeldoc`、`magicpdf`（以 MinerU/magic-pdf 作为解析层；引擎不可用时自动降级 legacy） | `pdf2zh --parse-engine magicpdf example.pdf` |
| `--magicpdf-ocr` | 在 magicpdf 解析引擎中强制开启 OCR（magic-pdf 1.x `pipe_ocr_merge`），扫描件推荐 | `pdf2zh --parse-engine magicpdf --magicpdf-ocr scan.pdf` |
| `--magicpdf-render` / `--no-magicpdf-render` | 将 magicpdf 解析结果渲染为译后 mono PDF（默认开启）；`--no-magicpdf-render` 仅保留 JSON 转储 | `pdf2zh --parse-engine magicpdf --no-magicpdf-render example.pdf` |
| `--babeldoc-ocr` | BabelDOC 排版引擎的扫描件/OCR 处理三态开关：`auto`（默认）、`on`、`off` | `pdf2zh --babeldoc-ocr on example.pdf` |
| `--mcp`     | 启用 MCP STDIO 模式                                                                                            | `pdf2zh --mcp`                                 |
| `--sse`     | 启用 MCP SSE 模式                                                                                              | `pdf2zh --mcp --sse`                           |
| `--parallel-workers` | 并行页面处理 worker 进程数（默认 4），内存受限机器可调低                             | `pdf2zh example.pdf --parallel-workers 2`      |
| `--no-parallel` | 禁用并行页面处理（串行兜底）                                                                                | `pdf2zh example.pdf --no-parallel`             |
| `--backend` | ONNX Runtime 执行提供方：`auto`、`cpu`、`cuda`、`dml`；同时作用于 pdf2zh 与 BabelDOC 内部版面 ONNX 推理| `pdf2zh example.pdf --backend cuda`            |
| `--proxy`   | 翻译请求使用的 HTTP(S) 代理，如 `http://127.0.0.1:7890`                                                         | `pdf2zh example.pdf --proxy http://127.0.0.1:7890` |
| `--max-file-size` | WebUI 上传大小限制（MB，默认 100）                                                                        | `pdf2zh -i --max-file-size 200`                |

有关详细说明，请参阅我们的文档 [高级用法](./ADVANCED.md)，以获取每个选项的完整列表。

<h2 id="reliability">可靠性配置</h2>

长时间运行的任务由多个自愈机制保护，所有开关均为环境变量：

| 变量 | 默认值 | 作用 |
| ---- | ------ | ---- |
| `PDF2ZH_TRANSLATE_RETRY` | `3` | 每次翻译调用的有限重试次数（非正数或非法值回退为 3）。防止无限重试导致任务永久卡住。 |
| `PDF2ZH_TASK_RETENTION_SECONDS` | `3600` | 终态任务（已完成/已取消/失败）超过该时长后从内存中清理。 |
| `PDF2ZH_SWEEP_INTERVAL` | `60` | 后台内存清扫间隔（最小 10）秒。 |
| `PDF2ZH_BATCH_CONCURRENCY` | `2` | 多文件任务内并行处理的文件数（钳制 1–4；非法值回退 2）。设 `1` 保持原先的严格串行逐文件执行。 |
| `PDF2ZH_BABELDOC_PSEUDO_PROTECT` | `auto` | BabelDOC 伪代码保护三态开关：`auto` 仅对页数 ≤ `PDF2ZH_BABELDOC_PSEUDO_PROTECT_MAX_PAGES`（默认 30）的文档启用；`on` 强制开启；`off` 关闭。保护会使每页版面推理成本翻倍，大文档下是主要耗时来源。 |
| `PDF2ZH_PARALLEL_WORKERS` / `PDF2ZH_NO_PARALLEL` / `PDF2ZH_PARALLEL` | — | 对应 `--parallel-workers` / `--no-parallel` 的环境变量形式。 |
| `PDF2ZH_PROXY` | — | 对应 `--proxy` 的环境变量形式。 |
| `PDF2ZH_RATE_CROSS_PROCESS` | `1` | 每引擎请求限速跨进程共享（文件锁），并行页 worker 不再成倍放大实际 RPM；设 `0` 回退进程内限速。 |
| `PDF2ZH_FALLBACK_ENGINES` | — | 逗号/竖线分隔的备用引擎（`bing,deepl`）。主引擎失败（限流/网络/5xx/凭据错误）时自动切换，失败引擎冷却 60s。也可用配置项 `fallback_engines`。 |
| `PDF2ZH_CACHE_MAX_ROWS` | `200000` | 翻译缓存自动保留上限：超过后按 id 区间淘汰最旧行（`0` 关闭）。每 256 次写入才检查一次，热路径不扫描全表。 |
| `PDF2ZH_CHUNK_PAGES` | `16` | 并行分块目标页数（至少保证每 worker 一块；`0` 回退旧版 `pages // workers`）。块更小可改善负载均衡与重试粒度。 |
| `PDF2ZH_WORKER_SOURCE_CACHE_MB` | `64` | 每个 worker 缓存共享源 PDF 字节的上限（按单文件大小判定；`0` 关闭），避免同一 worker 每个 chunk 重读整份 PDF。 |
| `PDF2ZH_WARM_POOL_IDLE` | `0` | 暖池空闲多少秒后释放（仅在没有任务持有时；`0` 表示一直保留）。长时间空闲的桌面端可借此归还 worker 的模型内存。 |
| `PDF2ZH_PARAGRAPH_BATCH_WAIT` | `0.025` | 动态段落打包的攒批窗口（秒，最大 0.5）。高并发匿名端点可调大，LLM 这类对延迟敏感的引擎可调小。 |
| `PDF2ZH_INFLIGHT_CROSS_PROCESS` | `0` | 跨并行 worker 进程合并相同的在途翻译（共享锁 + 结果文件）。Windows 实测每次未命中约 12ms，故默认关闭；网络/批量任务可设 `1` 开启。进程内合并始终开启。 |
| `PDF2ZH_INFLIGHT_DIR` | 系统临时目录/pdf2zh_inflight | 跨进程翻译合并的共享状态目录。 |
| `PDF2ZH_INFLIGHT_TIMEOUT` | `60` | 等待其它进程在途译文的最长秒数，超时后自行翻译。 |
| `PDF2ZH_INFLIGHT_TTL` | `600` | 已发布的合并结果可复用的最长时间。 |
| `PDF2ZH_CONFIG_DIR` | ~/.config/PDFMathTranslate | `config.json`（凭据、节流设置）所在目录。测试指向临时目录，绝不修改用户真实配置。 |
| `PDF2ZH_ENDPOINT_HEALTH_DIR` | 系统临时目录/pdf2zh_endpoint_health | 端点熔断状态共享目录：API 主进程、并行 worker 与 next 内核共用，写入采用原子替换。 |
| `PDF2ZH_METRICS_DIR` | 系统临时目录/pdf2zh_metrics | worker 结束 chunk 时将引擎指标快照写入该目录，API 的 `/api/engines/{name}/metrics` 汇总所有进程。 |
| `PDF2ZH_MAX_FILE_SIZE` | — | 对应 `--max-file-size`（MB）的环境变量形式。 |
| `PDF2ZH_BABELDOC_BACKEND` | 跟随 `--backend` | BabelDOC 内部 ONNX 推理（版面分析）的独立后端开关：`auto`/`cpu`/`cuda`/`dml`。默认 `auto` 保持 BabelDOC 原生 CPU 行为；设 `cuda`/`dml` 时即使 pdf2zh 主链路用 CPU 也可单独让 BabelDOC 走 GPU（需安装 `onnxruntime-gpu`/`onnxruntime-directml`）。 |
| PDF2ZH_BABELDOC_SPLIT_LIST_ITEMS | 1 | BabelDOC 数字编号列表项（`1. XXX` / `2. XXX`…）段落拆分开关：默认 1 开启，把 doclayout 误并为单一段落的连续列表项拆成独立段落、逐项翻译排版；设 0/off 关闭并恢复 BabelDOC 原生行为。 |
| `HF_ENDPOINT` | — | 模型下载的 HuggingFace 镜像（如 `https://hf-mirror.com`）。 |

**并行引擎。** 超过 5 页的文档由隔离的 worker 进程处理（`--parallel-workers`，默认 4）。每个 worker 只加载一次布局模型，并使用 `--backend` 指定的执行提供方；若 worker 崩溃（如 GPU session 冲突），引擎自动先用一半 worker 重试，必要时降级到 CPU 而不是让整个文档失败。失败的分块会增量重试，仅剩余分块走串行补跑——已完成页面绝不重复翻译。

**批处理并发。** 任务包含多个文件时，最多 K 个文件同时走完整单文件管线（`PDF2ZH_BATCH_CONCURRENCY`，默认 2、钳制 1–4）。总体进度取各文件百分比的平均值（单调不回退），结果与失败逐文件加锁入账、并发完成不互丢；单个文件失败只记入 per-file 失败列表，其余文件照常完成。设 `1` 恢复严格串行执行。

**翻译传输层。** 连接池按 worker 线程隔离（32）以避免 "discarding connection" 连接风暴，每个线程持有独立的 `requests.Session`。Google 429/CAPTCHA 封禁快速失败并给出可操作提示（更换代理/IP 或稍后重试），不再空耗重试；瞬时网络错误仍按指数退避重试。超过 4000 字符的文本按自然边界分段翻译，同时修复了原先 5000 字符静默截断的问题。

**无文本文档。** 扫描件/纯矢量/纯图片 PDF（无可提取文本）会被提前识别并原样透传——不嵌入字体、不翻译，输出体积与输入相当，不再膨胀 10–20 倍。

<h3 id="parse-engine">4.3 可选解析引擎（MinerU / magic-pdf）</h3>

除了内置的 BabelDOC / legacy（pdfminer）引擎外，pdf2zh 还可以用 **MinerU / magic-pdf** 作为 PDF *解析层*，翻译、排版与渲染仍走 pdf2zh 自有的 v3 管线：

```bash
# 安装可选引擎（Python 3.10–3.12 优先 mineru 2.x；Python 3.13 兜底 magic-pdf 1.3.12）
uv pip install -e ".[magicpdf]"   # 推荐 uv（仓库内置依赖覆写，自动化解 pymupdf 冲突）；pip 用法见 docs/ADVANCED.md

# 用 MinerU/magic-pdf 解析并渲染译后 mono PDF（默认开启渲染）
pdf2zh --parse-engine magicpdf example.pdf

# 解析时强制 OCR（magic-pdf 1.x pipe_ocr_merge），扫描件推荐
pdf2zh --parse-engine magicpdf --magicpdf-ocr scan.pdf

# 仅保留 JSON 转储，不渲染
pdf2zh --parse-engine magicpdf --no-magicpdf-render example.pdf
```

工作原理：

- **`--parse-engine {auto,legacy,babeldoc,magicpdf}`**——`auto` 保持历史行为（`--babeldoc` → YADT，否则 legacy 内核）；`magicpdf` 走 `MagicPdfAdapter` → v3 IR 桥接 → 翻译 → RenderTakeover 渲染 mono PDF。引擎或模型不可用时自动降级 legacy 内核。
- **模型下载。** magic-pdf 不会自动下载 PDF-Extract-Kit 权重，首次使用请下载到 `~/.cache/magic-pdf/models`：

  ```
  pip install modelscope
  python -c "from modelscope import snapshot_download; snapshot_download('opendatalab/PDF-Extract-Kit-1.0', local_dir=r'~/.cache/magic-pdf/models')"
  ```

  pdf2zh 在解析前会预检 layout/MFD/MFR 权重，缺失时秒级报错并给出上述提示，而不是空跑数十个空批次。
- **扫描件 / 损坏文本层。** 当文本层质量预检（多信号融合）命中扫描/损坏信号时，pdf2zh 可自动切换到 `--parse-engine magicpdf --magicpdf-ocr`；若 magic-pdf 不可用，则降级回 legacy 引擎。
- **GPU 加速。** `--backend {auto,cpu,cuda,dml}` 选择 pdf2zh 版面推理的 ONNX 执行提供方，并通过 `PDF2ZH_BABELDOC_BACKEND` 同步作用于 BabelDOC 内部 doclayout ONNX 会话（`auto` 保持 BabelDOC 原生 CPU 行为）。`cuda` 需 `pip install pdf2zh[cuda]`（`onnxruntime-gpu`）；`dml` 需 `pip install pdf2zh[dml]`（`onnxruntime-directml`）。当请求的提供方无法真正初始化（如缺少 CUDA 运行库 DLL）时会回退 CPU 并记录告警。
- **magic-pdf GPU（独立执行设备）。** magic-pdf 解析引擎的设备与 BabelDOC 的 ONNX 后端相互独立：其 torch 模型（MFD/MFR/OCR/layoutreader）与 ONNX 模型（doclayout_yolo）统一读取 `~/magic-pdf.json` 的 `device-mode`。启用 GPU 的**硬前提是安装 CUDA 版 PyTorch**（光装 `onnxruntime-gpu` 不够）：

  ```bash
  python -m pip install -U "torch" --index-url https://download.pytorch.org/whl/cu126  # 按本机 CUDA 选 cu121/cu124/cu126
  python -c "import torch; print(torch.cuda.is_available())"                            # 必须输出 True
  pdf2zh --parse-engine magicpdf --backend cuda example.pdf
  ```

  torch 为 CPU 版时 `torch.cuda.is_available()` 为 `False`，pdf2zh 会把 `device-mode` 回退 `cpu`（日志告警说明缺失项）。装好 CUDA torch 后，`--backend cuda`（或 GUI 后端选 CUDA）会自动把已存在的 `~/magic-pdf.json` 的 `device-mode` 升级为 `cuda`（其余用户设置保留）。`dml`（DirectML）只加速 ONNX，对 magic-pdf 的 torch 模型无效。CLI 解析前会打印 `[magicpdf] device status: ...`，GUI 状态面板也会显示「MagicPDF 解析设备」一行，一眼看出实际执行设备。

- **GUI。** 配置面板提供「解析引擎」单选（auto/legacy/babeldoc/magicpdf）、MagicPDF OCR 复选框、后端单选（auto/cpu/cuda/dml）、BabelDOC OCR 模式单选，以及实时 ONNX 后端状态面板。


<h2 id="downstream">二次开发 (API)</h2>

程序化访问有两条路径：

- **当前 HTTP API（推荐）**：`pdf2zh --api` 启动的 FastAPI 服务（默认端口 `11009`，
  命名空间 `/api/*`），**不需要 Redis / Celery**，也是桌面版与内置前端实际使用的服务。
  完整端点、参数、错误码与鉴权约定见 [API 详细信息](./APIS.md#api-http)。
- **Python API**：`from pdf2zh import translate, translate_stream`，见
  [Python API](./APIS.md#api-python)。

已弃用的是旧的 Flask + Celery 服务（`pdf2zh --flask`，端口 `11008`，`/v1/*`）：
仅保留兼容、不再修复，详见 [Legacy HTTP API](./APIS.md#api-http-legacy)。

<h2 id="todo">待办事项</h2>

- [ ] 使用基于 DocLayNet 的模型解析布局，[PaddleX](https://github.com/PaddlePaddle/PaddleX/blob/17cc27ac3842e7880ca4aad92358d3ef8555429a/paddlex/repo_apis/PaddleDetection_api/object_det/official_categories.py#L81)，[PaperMage](https://github.com/allenai/papermage/blob/9cd4bb48cbedab45d0f7a455711438f1632abebe/README.md?plain=1#L102)，[SAM2](https://github.com/facebookresearch/sam2)

- [ ] 修复页面旋转、目录、列表格式

- [ ] 修复旧论文中的像素公式

- [ ] 异步重试，除了 KeyboardInterrupt

- [ ] 针对西方语言的 Knuth–Plass 算法

- [ ] 支持非 PDF/A 文件

- [ ] [Zotero](https://github.com/zotero/zotero) 和 [Obsidian](https://github.com/obsidianmd/obsidian-releases) 的插件

<h2 id="acknowledgement">致谢</h2>

- [Immersive Translation](https://immersivetranslate.com) 为此项目的活跃贡献者提供每月的专业会员兑换码，详细信息请查看：[CONTRIBUTOR_REWARD.md](https://github.com/funstory-ai/BabelDOC/blob/main/docs/CONTRIBUTOR_REWARD.md)

- 文档合并：[PyMuPDF](https://github.com/pymupdf/PyMuPDF)

- 文档解析：[Pdfminer.six](https://github.com/pdfminer/pdfminer.six)

- 文档提取：[MinerU](https://github.com/opendatalab/MinerU)

- 文档预览：[Gradio PDF](https://github.com/freddyaboulton/gradio-pdf)

- 多线程翻译：[MathTranslate](https://github.com/SUSYUSTC/MathTranslate)

- 布局解析：[DocLayout-YOLO](https://github.com/opendatalab/DocLayout-YOLO)

- 文档标准：[PDF Explained](https://zxyle.github.io/PDF-Explained/)，[PDF Cheat Sheets](https://pdfa.org/resource/pdf-cheat-sheets/)

- 多语言字体：[Go Noto Universal](https://github.com/satbyy/go-noto-universal)

<h2 id="contrib">贡献者</h2>

<a href="https://github.com/Byaidu/PDFMathTranslate/graphs/contributors">
  <img src="https://opencollective.com/PDFMathTranslate/contributors.svg?width=890&button=false" />
</a>

![Alt](https://repobeats.axiom.co/api/embed/dfa7583da5332a11468d686fbd29b92320a6a869.svg "Repobeats analytics image")

<h2 id="star_hist">星标历史</h2>

<a href="https://star-history.com/#Byaidu/PDFMathTranslate&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Byaidu/PDFMathTranslate&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Byaidu/PDFMathTranslate&type=Date" />
   <img alt="星标历史图表" src="https://api.star-history.com/svg?repos=Byaidu/PDFMathTranslate&type=Date"/>
 </picture>
</a>
