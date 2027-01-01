/**
 * i18n：直接消费 Phase A 导出的 locale 资产（pdf2zh/gui/assets/generated/locales），
 * 与 Gradio 端共享同一文案源，杜绝双端漂移。
 */

import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import zhCN from "../../../pdf2zh/gui/assets/generated/locales/zh-CN.json";
import en from "../../../pdf2zh/gui/assets/generated/locales/en.json";

export type Lang = "zh-CN" | "en";
const STORAGE_KEY = "pdf2zh.lang";

/**
 * SPA 专属文案 overlay：generated 资产与 Gradio 端共享，不直接改写；
 * 这里仅在运行时合并桌面端新增的键（ui.* 命名空间），避免双端漂移。
 */
const SPA_OVERLAY = {
  "zh-CN": {
    ui: {
      header_settings: "设置",
      settings_appearance: "外观",
      settings_theme: "主题",
      settings_language: "界面语言",
      settings_engines: "翻译引擎凭据",
      settings_engines_hint:
        "凭据来自环境变量或用户级配置文件；配置后重启服务生效。",
      settings_engines_loading: "正在读取引擎列表…",
      settings_engines_failed: "引擎列表读取失败，请检查服务是否已启动。",
      settings_engines_none: "当前没有需要凭据的引擎。",
      settings_engines_select_ph: "选择要配置凭据的引擎",
      engine_select: "选择翻译引擎",
      engine_loading: "正在读取引擎列表…",
      engine_none: "没有可用的翻译引擎",
      engine_google: "谷歌翻译",
      engine_bing: "必应翻译",
      engine_deepl: "DeepL",
      engine_deeplx: "DeepLX（自建）",
      engine_ollama: "Ollama（本地）",
      engine_xinference: "Xinference（本地）",
      engine_azure_openai: "Azure OpenAI",
      engine_openai: "OpenAI",
      engine_zhipu: "智谱 AI",
      engine_modelscope: "魔搭社区",
      engine_silicon: "硅基流动",
      engine_gemini: "Google Gemini",
      engine_anthropic: "Anthropic Claude",
      engine_azure: "Azure 翻译",
      engine_tencent: "腾讯翻译",
      engine_baidu: "百度千帆",
      engine_youdao: "有道翻译",
      engine_volcano: "火山方舟",
      engine_cohere: "Cohere",
      engine_dify: "Dify",
      engine_anythingllm: "AnythingLLM",
      engine_argos: "Argos（本地）",
      engine_libretranslate: "LibreTranslate（自建）",
      engine_grok: "Grok",
      engine_groq: "Groq",
      engine_deepseek: "深度求索",
      engine_minimax: "MiniMax",
      engine_moonshot: "月之暗面 Kimi",
      engine_mistral: "Mistral",
      engine_openailiked: "OpenAI 兼容接口",
      engine_qwen_mt: "通义千问 MT",
      engine_302ai: "302.AI",
      engine_opencode: "OpenCode",
      settings_glossaries: "专业词表库",
      settings_glossaries_hint:
        "导入 CSV 词表（表头：source,target[,tgt_lng]），提交任务时可直接按名称引用。",
      settings_glossary_import: "导入 CSV",
      settings_glossary_empty: "暂无词表，点击上方按钮导入",
      settings_glossary_entries: "{{count}} 条词条",
       settings_advanced: "高级",
       settings_api_base: "API 地址覆盖",
       settings_api_base_hint:
         "留空使用默认地址（桌面版自动注入）。修改后需刷新页面生效。",
       settings_save_reload: "保存并刷新",
       settings_translation: "翻译限速",
       settings_translation_hint:
         "限制翻译请求速率。并发线程越多请求越快，匿名翻译端点（Google/Bing 网页版）会按出口 IP 限流并返回验证码页，整本书可能因此翻译失败。匿名端点建议 60 RPM（约每秒 1 次）；带 Key 的 API 通常无需限速。",
       settings_translation_interval: "请求间隔（秒）",
       settings_translation_zero: "不限速",
       settings_translation_rpm: "每分钟请求数（RPM）",
       settings_translation_rpm_zero: "不限速",
       settings_translation_rpm_preset: "常用",
       settings_translation_rpm_recommended: "60（匿名 Google/Bing 安全值）",
       settings_translation_save: "保存",
       settings_translation_saved: "已保存，新的翻译任务立即生效",
      settings_translation_max_hint: "最多 {{max}} 秒；留空表示不限速。",
      settings_translation_rpm_max_hint:
        "最多 {{max}} RPM；留空 = 使用引擎默认值（匿名端点 60，其他引擎不限速）。",
      settings_translation_current: "当前生效：{{value}} 秒/次（约 {{rpm}} RPM）",
      settings_translation_none: "用户未设置限速",
      settings_translation_default_rpm:
        "Google/Bing 匿名端点默认 {{value}} RPM；其他引擎默认不限速。",
      settings_translation_bad_format: "请求间隔只能是非负数字，例如 0 或 0.7",
      settings_translation_out_of_range: "请求间隔最多 {{max}} 秒",
      settings_translation_rpm_bad_format: "RPM 只能是非负整数，例如 60",
      settings_translation_rpm_out_of_range: "RPM 最多 {{max}}",
      settings_translation_env_note: "环境变量 PDF2ZH_MIN_REQUEST_INTERVAL 仍作为后备生效。",
      settings_translation_env_active:
        "当前由环境变量 PDF2ZH_MIN_REQUEST_INTERVAL 控制（{{value}} 秒）；在此保存可覆盖它。",
      settings_translation_rpm_env_note:
        "环境变量 PDF2ZH_MAX_REQUESTS_PER_MINUTE 作为 RPM 的后备；RPM 填 0 可显式关闭包括默认值在内的所有限速。",
      settings_translation_rpm_env_active:
        "RPM 当前由环境变量 PDF2ZH_MAX_REQUESTS_PER_MINUTE 控制（{{value}}）；在此保存可覆盖它。",
      settings_translation_fallback_hint:
        "备用引擎：主引擎失败（限流/网络/5xx/凭据错误）时按顺序自动切换，失败引擎冷却 60 秒。留空 = 不启用。",
      settings_translation_fallback_ph: "选择备用引擎（可多选）",
      settings_translation_fallback_env:
        "环境变量 PDF2ZH_FALLBACK_ENGINES={{value}} 也会生效；此处保存的配置优先。",
      task_history: "任务历史",
      stage_label: "阶段",
      engine_label: "解析引擎",
      engine_label_magicpdf: "解析引擎（MinerU）",
      current_file: "当前文件",
      progress_detail: "{{stage}}：{{current}}/{{total}}",
      sse_live: "SSE · 实时",
      sse_disconnected: "SSE · 已断开（进度可能滞后）",
      unit_page: "页",
      unit_paragraph: "段",
      unit_term: "词条",
      unit_batch: "批",
      unit_component: "组件",
      upload_selected_prefix: "已选择：",
      preview_unavailable: "预览不可用（文件缺失或非 PDF）",
      settings_credentials_edit: "凭据",
      settings_credentials_save: "保存",
      settings_credentials_saved: "凭据已保存，提交翻译任务时立即生效",
      settings_credentials_hint: "输入新值覆盖原凭据；仅修改填写的项，其余保持不变。",
      settings_credential_missing_ph: "未配置 —— 请输入",
      settings_credential_overwrite_ph: "已配置 {{mask}}，输入新值可覆盖",
      settings_credential_clear: "清除",
      settings_credential_will_clear: "将清除",
      settings_provider_test: "测试连接",
      settings_provider_test_ok: "连接成功 · {{ms}}ms · {{sample}}",
      settings_provider_test_fail: "连接失败：{{error}}",
      settings_cache: "翻译缓存",
      settings_cache_stats: "当前 {{rows}} 行（v2），旧库约 {{legacy}} 行，约 {{mb}} MB",
      settings_cache_loading: "正在读取缓存状态…",
      settings_cache_keep_rows: "保留行数",
      settings_cache_prune: "裁剪",
      settings_cache_pruned: "已删除 {{n}} 行旧缓存",
      settings_cache_vacuum: "裁剪后回收磁盘空间（VACUUM，大库较慢）",
      settings_cache_clear: "清空缓存",
      settings_cache_cleared: "已清空 {{n}} 行缓存",
      settings_cache_rows_bad: "保留行数必须是非负整数",
      settings_cache_migrate: "迁移旧缓存",
      settings_cache_migrate_progress: "迁移中…已处理 {{n}} 行",
      settings_cache_migrate_done: "迁移完成：{{n}} 行",
      settings_cache_migrate_running: "迁移已在进行中",
      upload_formats_hint:
        "支持 PDF / DOCX，可拖入或点击选择；选中后可在下方列表移除或再次选择进行替换。",
      batch_count: "批量 {{count}} 个文件",
      download_all_zip: "全部下载（ZIP）",
      batch_failed_files: "{{count}} 个文件翻译失败",
      settings_models: "版面分析模型",
      settings_models_hint:
        "doclayout ONNX 模型用于版面分析（GPU 加速为可选项，CPU 解析同样需要它），按需下载到本地缓存（~/.cache/babeldoc），不随安装包分发。首次翻译前建议先下载。",
      settings_models_download: "下载模型",
      settings_models_downloading: "下载中…",
      settings_models_ready: "已就绪",
      settings_models_invalid: "已存在但校验失败，请重新下载",
      settings_models_missing: "未下载",
      settings_models_failed: "下载失败",
      settings_gpu_provider: "GPU 布局加速（CUDA 执行器）",
      settings_gpu_provider_hint:
        "CUDA 执行器不随安装包分发：需要 NVIDIA GPU 加速版面分析时再点击下载，将从 PyPI 获取与内置 onnxruntime 同版本的组件并安装到应用目录；未安装或本机缺少 CUDA 运行时则自动回退 CPU，不影响翻译。",
      settings_gpu_provider_download: "下载并启用 CUDA",
      settings_gpu_provider_downloading: "下载中… {{percent}}%",
      settings_gpu_provider_active: "已安装 · 还需在「ONNX 加速后端」选 CUDA 才会生效",
      settings_gpu_provider_installed: "已安装（等待生效）",
      settings_gpu_provider_missing: "未安装（CPU 推理）",
      settings_gpu_provider_remove: "移除",
      settings_gpu_provider_failed: "下载失败",
      parse_engine_unavailable: "未安装（桌面版不内置，需本地部署 magic-pdf/MinerU）",
      config_output_dir: "输出目录（下载存放位置）",
      config_output_dir_hint: "翻译结果 mono/dual PDF 的保存位置；留空使用源文件所在目录。修改后自动记住。",
      config_mineru_vram: "MinerU 显存预算 (GB)",
      config_mineru_vram_info:
        "MinerU GPU 推理的显存预算（对应 MINERU_VIRTUAL_VRAM_SIZE）：留空自动按显存保守估算（8GB 卡 → 6，batch 减半防 OOM）；小显存卡建议设 4–6，大显存卡可设 8+。",
      config_mineru_window: "MinerU 每批页数",
      config_mineru_window_info:
        "MinerU 处理窗口页数（对应 MINERU_PROCESSING_WINDOW_SIZE）：留空用引擎默认 64；小显存卡建议设 8–16 进一步降低显存峰值。",
      config_mineru_auto: "自动",
      config_mineru_follow_ocr: "跟随上方 OCR 开关",
      config_mineru_auto_no_ocr: "自动（不使用 OCR）",
      config_mineru_ocr: "强制 OCR",
      config_mineru_txt: "纯文本",
      config_mineru_default_pipeline: "默认（Pipeline）",
      config_mineru_pipeline: "Pipeline（本地模型）",
      config_mineru_hybrid: "Hybrid（混合）",
      config_mineru_vlm: "VLM（视觉语言模型）",
      config_mineru_parse_method: "MinerU 解析方法",
      config_mineru_parse_method_info:
        "显式切换 MinerU 解析方法（对应 do_parse parse_method）：auto=常规文本解析，ocr=强制 OCR（扫描件），txt=纯文本。留空=由上方的「MinerU OCR 开关」决定。",
      config_mineru_backend: "MinerU 解析后端",
      config_mineru_backend_info:
        "显式切换 MinerU 解析后端：pipeline=本地模型（默认），hybrid=混合，vlm=视觉语言模型（需对应服务/模型就绪）。留空用 pipeline。",
      config_ingest_backend: "摄入后端（MinerU / Marker / Jina）",
      config_ingest_backend_info:
        "PDF 理解（ingestion）后端：auto=自动选择，mineru=MinerU，marker=Marker，jina=Jina OCR。Jina 权重为 CC BY-NC 4.0，商业使用需另行取得授权。",
      config_ingest_auto: "自动选择",
      config_ingest_mineru: "MinerU",
      config_ingest_marker: "Marker",
      config_ingest_jina: "Jina OCR",
      config_jina_default: "使用默认",
      config_jina_model: "Jina 模型",
      config_jina_model_info: "Jina OCR 模型 ID；留空使用后端默认模型。",
      config_jina_revision: "Jina 模型版本",
      config_jina_revision_info: "模型版本或提交哈希；留空使用后端默认版本。",
      config_jina_prompt: "Jina 提示词",
      config_jina_prompt_info: "传给 Jina 文档解析器的指令；留空使用官方默认提示词。",
      config_jina_device: "Jina 推理设备（仅 Jina OCR）",
      config_jina_device_info: "auto 自动选择，cpu 仅使用 CPU，cuda 使用 NVIDIA GPU。",
      config_jina_device_auto: "自动",
      config_jina_device_cpu: "CPU",
      config_jina_device_cuda: "CUDA",
      config_jina_dpi: "Jina 渲染 DPI",
      config_jina_dpi_info: "PDF 页面渲染 DPI；数值越高图像越清晰，但内存和处理时间也会增加。",
      config_jina_max_pixels: "Jina 每页最大像素",
      config_jina_max_pixels_info: "每页渲染图像的最大像素数。",
      config_jina_max_new_tokens: "Jina 最大生成 tokens",
      config_jina_max_new_tokens_info: "Jina OCR 单次生成的最大 token 数。",
      config_jina_timeout: "Jina 超时时间（秒）",
      config_jina_timeout_info: "Jina OCR 任务的最长等待时间，单位为秒。",
      config_jina_cache_dir: "Jina 缓存目录",
      config_jina_cache_dir_info: "Jina OCR 的本地结果缓存目录；留空关闭磁盘缓存。",
      config_jina_min_coverage: "Jina 最低覆盖率",
      config_jina_min_coverage_info: "结果覆盖率低于此阈值时判定为失败。",
      config_jina_offline: "Jina 离线模式",
      config_jina_offline_info: "仅使用本地已缓存的模型和依赖，不访问网络。",
      settings_mineru: "MinerU / magic-pdf 高级解析",
      settings_mineru_hint:
        "桌面安装包因体积上限不内置 MinerU 与 torch。点击「一键安装 MinerU」即可在用户数据目录构建隔离环境（torch 等重依赖与应用目录分离，需本机有 Python 3.10–3.13）；也可在独立 Python 环境执行下方命令。模型在首次解析时自动下载到用户缓存。",
      settings_mineru_ready: "本机已检测到，magicpdf 链路可用",
      settings_mineru_install: "一键安装 MinerU",
      settings_mineru_installing: "正在安装 MinerU（下载 torch 等，请稍候）",
      settings_mineru_cuda_enable: "启用 MinerU GPU",
      settings_mineru_cuda_enabling: "正在安装 CUDA torch（~2GB，请稍候）",
      settings_mineru_cuda_ready: "MinerU GPU 已启用",
      settings_mineru_cuda_cpu: "MinerU 当前为 CPU 推理",
      settings_jina: "Jina OCR 隔离环境",
      settings_jina_hint:
        "Jina 模型运行在独立 Python 环境中；安装依赖后，首次使用 Jina 时模型权重会下载到本机缓存。",
      settings_jina_ready: "Jina OCR 环境已就绪",
      settings_jina_install: "一键安装 Jina 环境",
      settings_jina_installing: "正在安装 Jina 环境（下载 torch 等，请稍候）",
      settings_copy: "复制命令",
      settings_copied: "已复制",
      download_done: "已下载",
      download_failed: "下载失败",
      download_folder_batch: "保存到文件夹…",
      download_folder_pick_title: "选择保存位置",
      connecting: "正在连接本地翻译服务…",
      connect_failed: "连接本地翻译服务失败。请重启应用；若反复出现，请查看 %TEMP%\\pdf2zh-sidecar.log",
      connect_retry: "重试",
      legacy_pipeline:
        "当前运行在 legacy BabelDOC 管线（内置 pdf2zh_next 内核不可用）：目录/重排/公式保护增强不会生效。请更新到最新安装包。",
      legacy_pipeline_reason: "内核不可用原因：{{reason}}",
      backend_unreachable:
        "本地翻译服务不可达（HTTP {{status}}）。请确认 API 服务正在运行；桌面版可重启应用后重试。",
      backend_stuck:
        "本地翻译服务连续 90 秒无响应（可能被系统或安全软件挂起）。进度可能已停滞：已完成的结果文件仍在磁盘上，必要时重启应用后补齐剩余文件。",
      download_save_as: "另存为…",
      download_preview_action: "预览",
      preview_pick_hint: "点击文件行在下方预览 · 行内图标单独保存",
    },
  },
  en: {
    ui: {
      header_settings: "Settings",
      settings_appearance: "Appearance",
      settings_theme: "Theme",
      settings_language: "Language",
      settings_engines: "Engine credentials",
      settings_engines_hint:
        "Credentials come from environment variables or user-level config; restart the service after changing them.",
      settings_engines_loading: "Loading the engine list…",
      settings_engines_failed:
        "Could not load the engine list. Check whether the service is running.",
      settings_engines_none: "No engine needs credentials.",
      settings_engines_select_ph: "Select an engine to configure",
      engine_select: "Select a translation engine",
      engine_loading: "Loading the engine list…",
      engine_none: "No translation engine available",
      engine_google: "Google Translate",
      engine_bing: "Microsoft Translator",
      engine_deepl: "DeepL",
      engine_deeplx: "DeepLX (self-hosted)",
      engine_ollama: "Ollama (local)",
      engine_xinference: "Xinference (local)",
      engine_azure_openai: "Azure OpenAI",
      engine_openai: "OpenAI",
      engine_zhipu: "Zhipu AI",
      engine_modelscope: "ModelScope",
      engine_silicon: "SiliconFlow",
      engine_gemini: "Google Gemini",
      engine_anthropic: "Anthropic Claude",
      engine_azure: "Azure Translator",
      engine_tencent: "Tencent Translator",
      engine_baidu: "Baidu Qianfan",
      engine_youdao: "Youdao",
      engine_volcano: "Volcano Ark",
      engine_cohere: "Cohere",
      engine_dify: "Dify",
      engine_anythingllm: "AnythingLLM",
      engine_argos: "Argos (local)",
      engine_libretranslate: "LibreTranslate (self-hosted)",
      engine_grok: "Grok",
      engine_groq: "Groq",
      engine_deepseek: "DeepSeek",
      engine_minimax: "MiniMax",
      engine_moonshot: "Moonshot Kimi",
      engine_mistral: "Mistral",
      engine_openailiked: "OpenAI-compatible endpoint",
      engine_qwen_mt: "Qwen-MT",
      engine_302ai: "302.AI",
      engine_opencode: "OpenCode",
      settings_glossaries: "Glossary store",
      settings_glossaries_hint:
        "Import glossary CSVs (header: source,target[,tgt_lng]) and reference them by name when submitting tasks.",
      settings_glossary_import: "Import CSV",
      settings_glossary_empty: "No glossaries yet. Import one above.",
      settings_glossary_entries: "{{count}} entries",
       settings_advanced: "Advanced",
       settings_api_base: "API base override",
       settings_api_base_hint:
         "Leave empty for the default (auto-injected in the desktop shell). Reload to apply.",
       settings_save_reload: "Save & reload",
       settings_translation: "Translation throttling",
       settings_translation_hint:
         "Caps the translation request rate. More threads mean more requests, and anonymous endpoints (Google/Bing web) rate-limit by IP and answer with a CAPTCHA page — a throttled run can fail the whole document. 60 RPM (about one request per second) is a safe value for anonymous engines; keyed APIs usually need no limit.",
       settings_translation_interval: "Request interval (s)",
       settings_translation_zero: "No throttle",
       settings_translation_rpm: "Requests per minute (RPM)",
       settings_translation_rpm_zero: "Unlimited",
       settings_translation_rpm_preset: "Presets",
       settings_translation_rpm_recommended: "60 (safe for anonymous Google/Bing)",
       settings_translation_save: "Save",
       settings_translation_saved: "Saved. New translation tasks pick it up immediately.",
      settings_translation_max_hint: "Up to {{max}} s; empty means no throttle.",
      settings_translation_rpm_max_hint:
        "Up to {{max}} RPM; empty = engine default (60 for anonymous engines, unlimited otherwise).",
      settings_translation_current: "Effective now: {{value}} s/request (~{{rpm}} RPM)",
      settings_translation_none: "No user-configured throttle",
      settings_translation_default_rpm:
        "Anonymous Google/Bing endpoints default to {{value}} RPM; other engines are unlimited by default.",
      settings_translation_bad_format:
        "The interval must be a non-negative number, e.g. 0 or 0.7",
      settings_translation_out_of_range: "The interval must be at most {{max}} s",
      settings_translation_rpm_bad_format:
        "RPM must be a non-negative integer, e.g. 60",
      settings_translation_rpm_out_of_range: "RPM must be at most {{max}}",
      settings_translation_env_note:
        "The PDF2ZH_MIN_REQUEST_INTERVAL env var still applies as a fallback.",
      settings_translation_env_active:
        "Currently governed by the PDF2ZH_MIN_REQUEST_INTERVAL env var ({{value}} s); saving here overrides it.",
      settings_translation_rpm_env_note:
        "The PDF2ZH_MAX_REQUESTS_PER_MINUTE env var is the RPM fallback; set RPM to 0 to explicitly disable all throttling, including defaults.",
      settings_translation_rpm_env_active:
        "RPM is currently governed by PDF2ZH_MAX_REQUESTS_PER_MINUTE ({{value}}); saving here overrides it.",
      settings_translation_fallback_hint:
        "Fallback engines: when the primary engine fails (rate limit, network, 5xx, bad key) the next one is used automatically; a failed engine cools down for 60 s. Empty = disabled.",
      settings_translation_fallback_ph: "Select fallback engines (multiple)",
      settings_translation_fallback_env:
        "PDF2ZH_FALLBACK_ENGINES={{value}} also applies; the value saved here takes precedence.",
      task_history: "Tasks",
      stage_label: "Stage",
      engine_label: "Engine",
      engine_label_magicpdf: "Parse engine (MinerU)",
      current_file: "Current file",
      progress_detail: "{{stage}}: {{current}}/{{total}}",
      sse_live: "SSE · live",
      sse_disconnected: "SSE · disconnected (progress may be stale)",
      unit_page: "pages",
      unit_paragraph: "paragraphs",
      unit_term: "terms",
      unit_batch: "batches",
      unit_component: "components",
      upload_selected_prefix: "Selected: ",
      preview_unavailable: "Preview unavailable (file missing or not a PDF)",
      settings_credentials_edit: "Credentials",
      settings_credentials_save: "Save",
      settings_credentials_saved:
        "Credentials saved. Applied to the next translation task.",
      settings_credentials_hint:
        "Enter a new value to overwrite; only filled fields are changed.",
      settings_credential_missing_ph: "Not configured — enter a value",
      settings_credential_overwrite_ph: "Configured {{mask}}; enter to overwrite",
      settings_credential_clear: "Clear",
      settings_credential_will_clear: "will be cleared",
      settings_provider_test: "Test connection",
      settings_provider_test_ok: "Connected · {{ms}}ms · {{sample}}",
      settings_provider_test_fail: "Connection failed: {{error}}",
      settings_cache: "Translation cache",
      settings_cache_stats: "{{rows}} rows (v2), legacy ~{{legacy}}, ~{{mb}} MB",
      settings_cache_loading: "Reading cache status…",
      settings_cache_keep_rows: "Keep rows",
      settings_cache_prune: "Prune",
      settings_cache_pruned: "Removed {{n}} old rows",
      settings_cache_vacuum: "Reclaim disk space after prune (VACUUM, slow on large DBs)",
      settings_cache_clear: "Clear cache",
      settings_cache_cleared: "Cleared {{n}} rows",
      settings_cache_rows_bad: "Keep rows must be a non-negative integer",
      settings_cache_migrate: "Migrate legacy cache",
      settings_cache_migrate_progress: "Migrating… {{n}} rows",
      settings_cache_migrate_done: "Migration done: {{n}} rows",
      settings_cache_migrate_running: "Migration already running",
      upload_formats_hint:
        "Accepts PDF / DOCX. Drag & drop or click to select; remove or replace the file in the list below.",
      batch_count: "Batch · {{count}} files",
      download_all_zip: "Download all (ZIP)",
      batch_failed_files: "{{count}} file(s) failed",
      settings_models: "Layout analysis model",
      settings_models_hint:
        "The doclayout ONNX model powers layout analysis. GPU acceleration is optional — CPU parsing needs this model too. It is downloaded on demand into the local cache (~/.cache/babeldoc) and is not shipped with the installer.",
      settings_models_download: "Download model",
      settings_models_downloading: "Downloading…",
      settings_models_ready: "Ready",
      settings_models_invalid: "Present but verification failed — re-download",
      settings_models_missing: "Not downloaded",
      settings_models_failed: "Download failed",
      settings_gpu_provider: "GPU layout acceleration (CUDA EP)",
      settings_gpu_provider_hint:
        "The CUDA execution provider is not bundled with the installer: download it on demand for NVIDIA GPU-accelerated layout analysis. It is fetched from PyPI matching the bundled onnxruntime version and installed into the app directory; if missing or the machine lacks a CUDA runtime, translation safely falls back to CPU.",
      settings_gpu_provider_download: "Download & enable CUDA",
      settings_gpu_provider_downloading: "Downloading… {{percent}}%",
      settings_gpu_provider_active: "Installed · also pick CUDA as the ONNX backend to actually use it",
      settings_gpu_provider_installed: "Installed (awaiting effect)",
      settings_gpu_provider_missing: "Not installed (CPU inference)",
      settings_gpu_provider_remove: "Remove",
      settings_gpu_provider_failed: "Download failed",
      parse_engine_unavailable:
        "Not installed (not bundled with the desktop build; deploy magic-pdf/MinerU locally)",
      config_output_dir: "Output directory (download location)",
      config_output_dir_hint:
        "Where translated mono/dual PDFs are saved; empty = the source file's folder. Remembered across sessions.",
      config_mineru_vram: "MinerU VRAM budget (GB)",
      config_mineru_vram_info:
        "VRAM budget for MinerU GPU inference (MINERU_VIRTUAL_VRAM_SIZE): empty = auto conservative estimate (8GB card → 6, halved batch to avoid OOM); small cards: 4–6, large cards: 8+.",
      config_mineru_window: "MinerU pages per batch",
      config_mineru_window_info:
        "MinerU processing window size (MINERU_PROCESSING_WINDOW_SIZE): empty = engine default 64; small cards: 8–16 to lower VRAM peaks.",
      config_mineru_auto: "Auto",
      config_mineru_follow_ocr: "Follow the OCR switch above",
      config_mineru_auto_no_ocr: "Auto (never OCR)",
      config_mineru_ocr: "Force OCR",
      config_mineru_txt: "Plain text",
      config_mineru_default_pipeline: "Default (Pipeline)",
      config_mineru_pipeline: "Pipeline (local models)",
      config_mineru_hybrid: "Hybrid",
      config_mineru_vlm: "VLM (vision-language)",
      config_mineru_parse_method: "MinerU parse method",
      config_mineru_parse_method_info:
        "Explicit MinerU parse method (do_parse parse_method): auto=normal text parse, ocr=force OCR (scanned), txt=plain text. Empty = decided by the MinerU OCR switch above.",
      config_mineru_backend: "MinerU backend",
      config_mineru_backend_info:
        "Explicit MinerU backend: pipeline=local models (default), hybrid, vlm (needs a ready VLM service/models). Empty uses pipeline.",
      config_ingest_backend: "Ingestion backend (MinerU / Marker / Jina)",
      config_ingest_backend_info:
        "PDF-understanding backend: auto selects automatically; mineru, marker, and jina are explicit. Jina weights are CC BY-NC 4.0; commercial use requires separate permission.",
      config_ingest_auto: "Automatic selection",
      config_ingest_mineru: "MinerU",
      config_ingest_marker: "Marker",
      config_ingest_jina: "Jina OCR",
      config_jina_default: "Use default",
      config_jina_model: "Jina model",
      config_jina_model_info: "Jina OCR model ID; leave empty to use the backend default.",
      config_jina_revision: "Jina model revision",
      config_jina_revision_info: "Model revision or commit hash; leave empty to use the backend default.",
      config_jina_prompt: "Jina prompt",
      config_jina_prompt_info: "Instruction passed to the Jina document parser; empty uses the official default.",
      config_jina_device: "Jina inference device (Jina OCR only)",
      config_jina_device_info: "auto selects automatically, cpu uses CPU only, and cuda uses an NVIDIA GPU.",
      config_jina_device_auto: "Auto",
      config_jina_device_cpu: "CPU",
      config_jina_device_cuda: "CUDA",
      config_jina_dpi: "Jina render DPI",
      config_jina_dpi_info: "PDF page rendering DPI; higher values improve image detail but increase memory use and processing time.",
      config_jina_max_pixels: "Jina max pixels per page",
      config_jina_max_pixels_info: "Maximum pixels for each rendered page.",
      config_jina_max_new_tokens: "Jina max generated tokens",
      config_jina_max_new_tokens_info: "Maximum number of tokens generated by one Jina OCR request.",
      config_jina_timeout: "Jina timeout (seconds)",
      config_jina_timeout_info: "Maximum time to wait for a Jina OCR task, in seconds.",
      config_jina_cache_dir: "Jina cache directory",
      config_jina_cache_dir_info: "Local result cache for Jina OCR; leave empty to disable disk caching.",
      config_jina_min_coverage: "Jina minimum coverage",
      config_jina_min_coverage_info: "Results with coverage below this threshold are treated as failures.",
      config_jina_offline: "Jina offline mode",
      config_jina_offline_info: "Use only locally cached models and dependencies without network access.",
      settings_mineru: "MinerU / magic-pdf advanced parsing",
      settings_mineru_hint:
        "The desktop installer cannot bundle MinerU and torch due to size limits. Click \"Install MinerU (one-click)\" to build an isolated env in the user data dir (heavy deps like torch stay separate from the app; a local Python 3.10–3.13 is required); or run the command below in a separate Python env. Models auto-download into the user cache on first parse.",
      settings_mineru_ready: "Detected on this machine — magicpdf chain available",
      settings_mineru_install: "Install MinerU (one-click)",
      settings_mineru_installing: "Installing MinerU (downloading torch etc., please wait)",
      settings_mineru_cuda_enable: "Enable MinerU GPU",
      settings_mineru_cuda_enabling: "Installing CUDA torch (~2GB, please wait)",
      settings_mineru_cuda_ready: "MinerU GPU enabled",
      settings_mineru_cuda_cpu: "MinerU runs on CPU",
      settings_jina: "Jina OCR isolated environment",
      settings_jina_hint:
        "Jina runs in a separate Python environment. After installing dependencies, the model weights download into the local cache on first use.",
      settings_jina_ready: "Jina OCR environment ready",
      settings_jina_install: "Install Jina environment",
      settings_jina_installing: "Installing Jina environment (downloading torch, please wait)",
      settings_copy: "Copy command",
      settings_copied: "Copied",
      download_done: "Downloaded",
      download_failed: "Download failed",
      download_folder_batch: "Save to folder…",
      download_folder_pick_title: "Choose destination folder",
      connecting: "Connecting to the local translation service…",
      connect_failed:
        "Failed to reach the local translation service. Please restart the app; if it persists, check %TEMP%\\pdf2zh-sidecar.log",
      connect_retry: "Retry",
      legacy_pipeline:
        "Running on the legacy BabelDOC pipeline (bundled pdf2zh_next kernel unusable): TOC/reflow/formula-protection enhancements are inactive. Please update to the latest installer.",
      legacy_pipeline_reason: "Kernel unavailable because: {{reason}}",
      backend_unreachable:
        "The local translation service is unreachable (HTTP {{status}}). Make sure the API is running, or restart the desktop app and retry.",
      backend_stuck:
        "The local translation service has not answered for 90 seconds (it may be suspended by the system or security software). Progress may be frozen: finished result files stay on disk, so restart the app and finish the remaining files when needed.",
      download_save_as: "Save as…",
      download_preview_action: "Preview",
      preview_pick_hint: "Click a row to preview · use row icons to save",
    },
  },
} as const;

function mergeOverlay(
  base: Record<string, unknown>,
  overlay: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = { ...base };
  for (const [ns, patch] of Object.entries(overlay)) {
    out[ns] = {
      ...((out[ns] as Record<string, unknown>) ?? {}),
      ...(patch as Record<string, unknown>),
    };
  }
  return out;
}

/**
 * generated 资产中 stage.* 的值是 `[中文, English]` 双语数组（Gradio 端按下标
 * 取用）。i18next 无法渲染数组，会报 "returned an object instead of string"；
 * 在装载时按目标语言展平为字符串。
 */
function flattenBilingualArrays(
  base: Record<string, unknown>,
  langIndex: 0 | 1,
): void {
  const stage = base.stage;
  if (!stage || typeof stage !== "object") return;
  for (const [key, value] of Object.entries(stage as Record<string, unknown>)) {
    if (Array.isArray(value)) {
      (stage as Record<string, unknown>)[key] =
        String(value[langIndex] ?? value[0] ?? key);
    }
  }
}

function detectLang(): Lang {
  try {
    const stored = window.localStorage.getItem(STORAGE_KEY);
    if (stored === "zh-CN" || stored === "en") return stored;
  } catch {
    /* ignore */
  }
  return navigator.language.startsWith("zh") ? "zh-CN" : "en";
}

const zhResource = mergeOverlay(
  zhCN as Record<string, unknown>,
  SPA_OVERLAY["zh-CN"],
);
flattenBilingualArrays(zhResource, 0);
const enResource = mergeOverlay(en as Record<string, unknown>, SPA_OVERLAY.en);
flattenBilingualArrays(enResource, 1);

void i18n.use(initReactI18next).init({
  resources: {
    "zh-CN": { translation: zhResource },
    en: { translation: enResource },
  },
  lng: detectLang(),
  fallbackLng: "en",
  interpolation: { escapeValue: false },
});

// 首帧就同步一次 <html lang>：switchLang 只在用户点击时才跑，而语言是
// 从 localStorage 恢复的（见下方 init），首帧必须自己对齐。
if (typeof document !== "undefined") {
  document.documentElement.lang = (i18n.language as Lang) || "zh-CN";
}

export function switchLang(lang: Lang): void {
  void i18n.changeLanguage(lang);
  // <html lang> 必须跟随：index.html 里硬编码了 zh-CN 且此前无人更新，
  // 读屏软件于是用中文语音念英文界面（反之亦然）。
  if (typeof document !== "undefined") {
    document.documentElement.lang = lang;
  }
  try {
    window.localStorage.setItem(STORAGE_KEY, lang);
  } catch {
    /* ignore */
  }
}

export function currentLang(): Lang {
  return (i18n.language as Lang) || "zh-CN";
}

export default i18n;
