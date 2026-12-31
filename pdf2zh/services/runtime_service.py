"""Unified RuntimeService — Multi-End Service Layer for V4/V5 Kernel.

Purpose:
  Provides a single, thread-safe service that wraps RuntimeFacade for
  Gradio UI, Flask REST API, and MCP Server.

Lifecycle:
    service = RuntimeService()
    task_id = service.submit_task(TranslationRequest(...))
    for event in service.subscribe_events(task_id):
        print(event.stage, event.progress)
    state = service.get_task_state(task_id)
    service.cancel_task(task_id)
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from asyncio import CancelledError
from pathlib import Path
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from pdf2zh.pdf_validity import (
    UnusableSourceError,
    ensure_readable,
    ensure_source_usable,
)
from pdf2zh.v3.ingestion.config import (
    BACKEND_JINA,
    BACKEND_MARKER,
    JINA_DEFAULT_DPI,
    JINA_DEFAULT_MAX_NEW_TOKENS,
    JINA_DEFAULT_MAX_PIXELS,
    JINA_DEFAULT_TIMEOUT,
    JINA_MIN_COVERAGE,
    JINA_MODEL_ID,
    JINA_PROMPT,
    JINA_REVISION,
    normalize_ingest_backend,
    normalize_jina_device,
    normalize_parse_engine,
    normalize_user_page_indices,
)

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    """Read a float env var with a safe fallback ('' / garbage -> default)."""
    try:
        rawnum = os.environ.get(name) or ""
        return float(rawnum) if rawnum.strip() else default
    except (TypeError, ValueError):
        return default


# 自愈策略映射：诊断 issue code -> 修复动作（与 v3/repair_engine 策略一致）。
_HEAL_ACTIONS = {
    "unicode_error": "Unicode 修复 (OCR 计划)",
    "toc_merged_lines": "TOC 拆分重切 (TOCSplitRepair)",
    "toc_low_confidence": "TOC 拆分重切 (TOCSplitRepair)",
    "formula_low_confidence": "公式重建 (MathRecoveryRepair)",
    "translation_overflow": "溢出重排 (EmptyBlockRepair)",
    "font_uncertain": "字体归一化",
    "empty_block": "空块清理",
}

# ── 引擎翻译模式预设 ─────────────────────────────────────────────────────────
#
# GUI「引擎模式」下拉的每个模式 → 具体管线。每个模式是 ServiceConfig 字段的
# 覆盖集合；"auto" 表示保持调用方配置（语义上等价于默认模式）。
# 落地管线只有两条（都是完整实现、可验证的路径）：
#   - legacy：``translate_stream`` 经典管线（auto / quick / standard / quality）
#   - babeldoc：``_execute_babeldoc``（BabelDOC 排版引擎）
# 不再暴露 V4 引擎模式（v3/v4）：V4 RuntimeFacade 仍是占位原型（placeholder
# 翻译 + 占位渲染），且曾因 DocumentGraph 迭代死锁导致任务卡死、队列锁死。
MODE_PRESETS: Dict[str, Dict[str, Any]] = {
    # auto 自动：保持调用方配置（默认完整 legacy 管线，见 ServiceConfig）
    "auto": {},
    # quick 快速：经典管线 + 关闭全部现代 side-channel（最快、干预最少）
    "quick": {
        "use_v4_engine": False,
        "use_v4_translator": False,
        "use_v4_layout": False,
        "use_v4_repair": False,
        "use_v4_fix_validate_loop": False,
        "use_v4_gate": False,
        "run_evaluation": False,
        "emit_ir": False,
        "relink_links": False,
        "image_engine": False,
        "content_preservation": False,
        "processor_channels": False,
    },
    # standard 标准：经典管线 + 全部现代 side-channel + 文档模型（生产默认）
    "standard": {
        "use_v4_engine": False,
        "use_v4_translator": False,
        "use_v4_layout": False,
        "use_v4_repair": False,
        "use_v4_fix_validate_loop": False,
        "use_v4_gate": False,
        "run_evaluation": False,
        "emit_ir": True,
        "relink_links": True,
        "image_engine": True,
        "content_preservation": True,
        "processor_channels": True,
    },
    # quality 高质量：标准 + 文档级评测 + 写回门控 + QA/渲染接管/几何簇
    "quality": {
        "use_v4_engine": False,
        "use_v4_translator": False,
        "use_v4_layout": False,
        "use_v4_repair": False,
        "use_v4_fix_validate_loop": False,
        "use_v4_gate": True,
        "run_evaluation": True,
        "emit_ir": True,
        "relink_links": True,
        "image_engine": True,
        "content_preservation": True,
        "processor_channels": True,
    },
    # babeldoc BabelDOC 排版引擎：独立执行路径（runtime_service._execute_babeldoc），
    # 不叠加任何 legacy/V4 预设 —— 空 preset 使 resolve_mode_config 原样返回 base。
    "babeldoc": {},
}

#: 引擎模式 → 执行管线。所有模式都映射到完整实现的管线；V4 占位引擎
#: （use_v4_engine）不再由任何 GUI 模式触发。
MODE_PIPELINES: Dict[str, str] = {
    "auto": "legacy",
    "quick": "legacy",
    "standard": "legacy",
    "quality": "legacy",
    "babeldoc": "babeldoc",
}

#: MinerU 超长文档提示阈值（页）：MinerU pipeline 本地解析约 0.5–2 秒/页且
#: 默认 CPU，超过该页数时在解析启动前给用户「改用 BabelDOC / 页码范围分批」
#: 的可操作提示（修复 #5：1262 页书被误判「假死」的预防性提示）。
_MINERU_LONG_DOC_PAGES = 300

#: 结果文件名长度上限（字符）。下载文件名 = 磁盘 basename：源文件名超长
#: （如几百字的长标题）时 ``{stem}-mono.pdf`` 会超过浏览器/OS 的文件名上限，
#: 导致下载完全不可用。超过此上限的结果文件在 ``_complete_file`` 时改写为
#: ``{可读前缀}-{短哈希}-{suffix}``（前缀太短时才退成 ``{hash}-{suffix}``），
#: 短名保持可读原样，不影响正常命名与既有测试。
_MAX_RESULT_NAME_LEN = 100

#: 改写长名时至少保留的可读 stem 前缀长度（字符）。真实审计里
#: ``ebde2a1f.pdf`` / ``6aabdeb7.pdf`` 这种纯哈希名让用户完全分不清是哪本书，
#: 因此优先保留前缀。前缀放不下（≤此长度）时才退回纯哈希命名。
_MIN_READABLE_STEM_LEN = 24

#: 结果文件「特殊命名」后缀模式（``-mono`` / ``-dual`` / ``-translated``，也认
#: ``.zh-CN.mono`` 这种点分隔写法），hash 化时保留。
_RESULT_SUFFIX_RE = re.compile(r"[-.](mono|dual|translated)(\.[A-Za-z0-9]+)$")

#: 每任务事件历史上限（P1-2）。progress/notice/log 事件无上限时,长任务
#: （BabelDOC 0.2s 节流约 5 事件/秒≈6.7 分钟写满）会使内存与 SSE 重连
#: 重放无限膨胀。超限后丢弃最旧事件;SSE 端 seq 单调递增,前端去重不受
#: 影响,断线续传窗口远小于该阈值。
_EVENT_RING_SIZE = 2000

# ── 「全部下载」ZIP 下载名 ────────────────────────────────────────────────────
#: ZIP 下载名中 stem 的长度上限；超长时截断并附加源名稳定短哈希
#: （与 _short_result_name 同思路，避免超长标题撑爆另存为对话框）。
_MAX_ZIP_STEM_LEN = 80

#: stem 侧的「特殊命名」后缀（无扩展名版）。
_ZIP_STEM_SUFFIX_RE = re.compile(r"-(mono|dual|translated)$", re.IGNORECASE)


def _sanitize_zip_stem(raw: str) -> str:
    """把结果 stem 清洗为 zip 下载名的安全可读成分；空 stem 返回空串。"""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(raw or "")).strip(". ")
    if not stem:
        return ""
    if len(stem) <= _MAX_ZIP_STEM_LEN:
        return stem
    digest = hashlib.sha1(stem.encode("utf-8", "replace")).hexdigest()[:8]
    return f"{stem[:_MAX_ZIP_STEM_LEN - 9]}_{digest}"


def result_zip_download_name(state: "TaskState") -> str:
    """按 ``{stem}-translated-{yyyymmdd_hhmmss}.zip`` 组合防重复下载名。

    stem 取第一个结果文件名并剥离 ``-mono`` / ``-dual`` / ``-translated``
    特殊后缀（即源文档名）；时间戳到秒，不同批次 / 不同任务天然不同名；
    同一任务重复下载得到同一名（由浏览器 / OS 另存为语义自然处理覆盖）。
    无结果文件时回退 ``pdf2zh``。
    """
    stem = ""
    for rf in state.result_files or []:
        name = (rf.get("name") or "").strip()
        if not name:
            continue
        stem = _ZIP_STEM_SUFFIX_RE.sub("", os.path.splitext(name)[0])
        break
    stem = _sanitize_zip_stem(stem) or "pdf2zh"
    return f"{stem}-translated-{time.strftime('%Y%m%d_%H%M%S')}.zip"


# ── 引擎健康熔断 ─────────────────────────────────────────────────────────────
#
# BabelDOC 每次任务（或批量任务的每个文件）都会做一次 translator 健康检查
# （next 内核 ``get_translator`` → ``translate("Hello")``）。当翻译服务被限流
# （HTTP 429 / reCAPTCHA 挑战，例如 Google 对某些 IP/代理的临时封锁）时，健康
# 检查会持续失败数分钟；若不做熔断，批量任务会对每一个文件重复 health check
# 并反复失败，表现为"任务一直刷屏失败 / 看似卡死"。这里用一个进程级冷却表：
# 限流类失败后，冷却期内同一 (engine, lang_in, lang_out, envs) 的 BabelDOC
# 任务直接快速失败，不再重复探测，直到冷却期结束再尝试。
_ENGINE_COOLDOWN_SECONDS = 60.0


def _unwrap_retry_error(exc: Any) -> Any:
    """Return tenacity's underlying exception, if this is a ``RetryError``.

    ``str(RetryError)`` only renders the future (``RetryError[<Future ...
    raised HTTPError>]``), so the embedded 429/CAPTCHA message never reaches
    the message-based cooldown heuristic.
    """
    last_attempt = getattr(exc, "last_attempt", None)
    if last_attempt is None:
        return exc
    try:
        inner = last_attempt.exception()
    except Exception:  # noqa: BLE001 -- heuristic must never raise
        return exc
    return inner if inner is not None else exc


def _is_rate_limited_error(exc: Any) -> bool:
    """Heuristic: is this a translation-service rate-limit / CAPTCHA failure?

    BabelDOC fast-fails deterministic service blocks (HTTP 429 / reCAPTCHA
    challenge) through ``TranslateEngineSettingError`` / ``RateLimitedError``
    with self-describing messages. We match on the message so both the
    next-kernel and the legacy adapter error paths are covered without
    importing their internals.
    """
    text = str(_unwrap_retry_error(exc))
    lowered = text.lower()
    return (
        "rate-limited" in lowered
        or "rate limited" in lowered
        or "captcha" in lowered
        or "too many requests" in lowered
        or "http 429" in lowered
    )


def resolve_pipeline(mode_choice: Optional[str]) -> str:
    """Map a GUI engine-mode value to the concrete execution pipeline.

    Returns ``"legacy"`` (``translate_stream``) or ``"babeldoc"``
    (``_execute_babeldoc``). Unknown/empty modes fall back to ``"legacy"``
    so a future flag never leaves a task without a working pipeline.
    """
    mode = (mode_choice or "auto").strip().lower() or "auto"
    return MODE_PIPELINES.get(mode, "legacy")


#: legacy 模式注入 translate_stream 的额外模态 kwargs（babeldoc 模式不走此表）。
MODE_LEGACY_KWARGS: Dict[str, Dict[str, Any]] = {
    "quick": {
        "document_model": False,
        "toc_split": True,
        "render_takeover": False,
        "translation_qa": False,
        "geometry_cluster": False,
        "observability": False,
        "pipeline_dump": False,
    },
    "standard": {"document_model": True, "toc_split": True},
    "quality": {
        "document_model": True,
        "toc_split": True,
        "render_takeover": True,
        "translation_qa": True,
        "geometry_cluster": True,
    },
}

# ── V1.24 工作量模型（Work Graph）─────────────────────────────────────────────
#
# 阶段权重（第六原则：Pipeline Progress）：进度 = 阶段权重 × 阶段内完成度，
# 不再是魔法数字 10/30/40/50/70/85/95。各阶段累计值刻意与历史检查点一致：
#
#     parsing [0,10] analyzing [10,30] planning [30,40] translating [40,70]
#     layouting [70,85] rendering [85,95] evaluating [95,100]
#
# 文档页数已知后（_update_aggregator_weights）会按页数重排 translating /
# layouting / rendering 权重（页数越多翻译占比越高），进度始终来自工作量模型。
_STAGE_WEIGHTS: Dict[str, float] = {
    "parsing": 10.0,
    "analyzing": 20.0,
    "planning": 10.0,
    "translating": 30.0,
    "layouting": 15.0,
    "rendering": 10.0,
    "evaluating": 5.0,
}

#: 阶段顺序（决定累计区间）。
_STAGE_ORDER: List[str] = list(_STAGE_WEIGHTS.keys())

_STAGE_BOUNDS: Dict[str, Tuple[float, float]] = {}
_cum = 0.0
for _stage_name in _STAGE_ORDER:
    _w = _STAGE_WEIGHTS[_stage_name]
    _STAGE_BOUNDS[_stage_name] = (_cum, _cum + _w)
    _cum += _w


def resolve_mode_config(
    mode_choice: Optional[str],
    base: ServiceConfig,
) -> ServiceConfig:
    """Resolve an engine-mode preset onto a ``ServiceConfig``.

    Unknown/empty modes and ``auto`` return the base config unchanged
    (auto-selection keeps the caller-provided defaults). Unknown preset
    keys are filtered so a future flag never breaks resolution.
    """
    preset = MODE_PRESETS.get((mode_choice or "auto").strip() or "auto")
    if not preset:
        return base
    overrides = {k: v for k, v in preset.items() if hasattr(base, k)}
    return dataclasses.replace(base, **overrides)


def legacy_mode_kwargs(mode_choice: Optional[str]) -> Dict[str, Any]:
    """Extra ``translate_stream`` kwargs for legacy engine modes."""
    return dict(
        MODE_LEGACY_KWARGS.get((mode_choice or "auto").strip() or "auto", {}) or {}
    )


def _parse_page_range_to_indices(page_range: Optional[str]) -> Optional[List[int]]:
    """把 1-based 用户页码转成 legacy 链路的 0-based 页号列表。"""
    return normalize_user_page_indices(page_range)


#: magicpdf OCR 三态合法取值（与 CLI ``--magicpdf-ocr-mode`` 一致）。
_VALID_MAGICPDF_OCR_MODES = ("auto", "on", "off")


def resolve_magicpdf_ocr_mode(request: "TranslationRequest") -> str:
    """Resolve the magicpdf-link OCR tri-state, kept separate from BabelDOC's.

    ``extra_config["ocr_mode"]`` is **BabelDOC's** OCR switch (CLI
    ``--babeldoc-ocr``); it must not drive the magicpdf link. Reading it here
    used to shadow the GUI's dedicated "MagicPDF OCR" radio: the GUI always
    populates ``ocr_mode`` with one of ``auto``/``on``/``off`` (never falsy), so
    ``request.magicpdf_ocr_mode`` was unreachable — picking ``off`` in the UI
    silently degraded to ``auto`` and the preflight could still force OCR back
    on, while a BabelDOC ``off`` suppressed the magicpdf auto-switch.

    Precedence (highest first):

    1. ``extra_config["magicpdf_ocr_mode"]`` — dedicated advanced-option key;
    2. ``request.magicpdf_ocr_mode`` — the request field the GUI/API set;
    3. ``extra_config["ocr_mode"]`` — legacy fallback for pre-split callers
       that only had the single ``ocr_mode`` field. Only consulted when the
       dedicated sources are both at their ``auto`` default, and warned about
       so the cross-wiring stays visible.
    """
    extra = request.extra_config or {}

    raw = str(extra.get("magicpdf_ocr_mode") or "").strip().lower()
    if raw:
        if raw not in _VALID_MAGICPDF_OCR_MODES:
            logger.warning(
                "[ocr] Ignoring invalid extra_config['magicpdf_ocr_mode']=%r "
                "(expected one of %s); falling back to the request field",
                raw,
                list(_VALID_MAGICPDF_OCR_MODES),
            )
        else:
            return raw

    raw = str(getattr(request, "magicpdf_ocr_mode", "") or "").strip().lower()
    if raw in ("on", "off"):
        return raw
    if raw and raw not in _VALID_MAGICPDF_OCR_MODES:
        logger.warning(
            "[ocr] Ignoring invalid magicpdf_ocr_mode=%r (expected one of %s)",
            raw,
            list(_VALID_MAGICPDF_OCR_MODES),
        )

    # Legacy single-field callers: only reached when nothing dedicated was set.
    legacy = str(extra.get("ocr_mode") or "").strip().lower()
    if legacy in ("on", "off"):
        logger.warning(
            "[ocr] extra_config['ocr_mode']=%r is BabelDOC's OCR switch; "
            "using it as a legacy fallback for the magicpdf link. Pass "
            "extra_config['magicpdf_ocr_mode'] (or TranslationRequest."
            "magicpdf_ocr_mode) to set the magicpdf OCR mode explicitly.",
            legacy,
        )
        return legacy

    return "auto"


# ── Data Models ──────────────────────────────────────────────────────────────


class TaskStage(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    PARSING = "parsing"
    NORMALIZING = "normalizing"
    ANALYZING = "analyzing"
    PLANNING = "planning"
    TRANSLATING = "translating"
    LAYOUTING = "layouting"
    RENDERING = "rendering"
    EVALUATING = "evaluating"
    REPAIRING = "repairing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


#: 终态集合：一旦进入即不可被后续写入改写（吸收态）。
#: 取消、完成、失败可能由不同线程几乎同时写入；没有这层保护时，
#: 「取消」会被迟到的 worker 覆写成 completed（或反之被 cancel 覆盖成功），
#: 表现为用户点了取消却仍显示成功。
TERMINAL_STATUSES = frozenset(
    {
        TaskStage.COMPLETED.value,
        TaskStage.CANCELLED.value,
        TaskStage.FAILED.value,
    }
)


@dataclass
class TranslationRequest:
    """Strong-typed request replacing the 21-parameter tuple pattern.

    ``files`` (batch mode) takes precedence over the legacy single-file
    ``source_path``. Both may be provided for compatibility; ``resolved_files()``
    returns the effective list of files to process.
    """

    source_path: str = ""
    files: List[str] = field(default_factory=list)
    target_lang: str = "zh-CN"
    source_lang: str = "auto"
    engine: str = "google"
    output_formats: List[str] = field(default_factory=lambda: ["pdf"])
    enable_repair: bool = True
    page_range: Optional[str] = None
    vfont: str = ""
    vchar: str = ""
    threads: int = 4
    skip_subset_fonts: bool = False
    ignore_cache: bool = False
    backend: str = "auto"
    """ONNX 版面分析推理后端（auto/cpu/cuda/dml），每次任务开始时按此值应用。

    与 CLI ``--backend`` 语义一致：``auto`` 保持调用方/默认行为（CPU 优先），
    ``cuda``/``dml`` 显式开启 GPU 加速，GPU 不可用或崩溃时自动回退 CPU。
    """

    output_dir: str = ""
    """结果文件输出目录（用户自定义下载位置）。空串回落到
    ``ServiceConfig.output_dir``，再回落到源文件所在目录。"""
    parse_engine: str = "auto"
    """解析引擎（auto/legacy/babeldoc/magicpdf），与 CLI ``--parse-engine`` 一致。

    ``auto`` 保持历史语义（mode_choice 决定 legacy/babeldoc）；``magicpdf``
    走 MinerU/magic-pdf 解析链路（引擎缺失时自动熔断降级 legacy）。
    """

    magicpdf_ocr: bool = False
    """magicpdf 解析是否强制开启 OCR（对应 CLI ``--magicpdf-ocr``，等价
    ``magicpdf_ocr_mode="on"``）。保留以兼容旧调用方。"""

    magicpdf_ocr_mode: str = "auto"
    """magicpdf 解析的 OCR 三态（auto/on/off，对应 CLI ``--magicpdf-ocr-mode``）。

    ``auto``（默认）预检命中扫描/损坏信号才自动开启 OCR；``on`` 强制开启；
    ``off`` 用户显式关闭 OCR，预检命中也绝不强制开启。``magicpdf_ocr``
    （bool）为 ``True`` 时等价 ``on`` 并优先于本字段。
    """

    glossary_files: List[str] = field(default_factory=list)
    """专业词表 CSV 路径列表（babeldoc 解析链路生效，格式 source,target[,tgt_lng]）。

    与 CLI ``--glossary-files`` / API ``glossaries`` 上传字段一致；批量任务
    经 ``dataclasses.replace`` 自动携带到每个子请求。legacy/magicpdf 链路
    当前忽略该字段（Phase 3 接入 legacy 后处理钉死）。
    """

    mineru_vram_size: str = ""
    """MinerU 显存预算（GB，对应 ``MINERU_VIRTUAL_VRAM_SIZE``）。

    空 = auto：worker 按物理显存自动保守估算（8GB 卡 → 6GB，batch_ratio=2），
    规避 8GB 小显存卡的激进 batch 策略 OOM。显式设置（如 ``4``/``8``）覆盖。
    """

    mineru_window_size: str = ""
    """MinerU 处理窗口页数（对应 ``MINERU_PROCESSING_WINDOW_SIZE``）。

    空 = 引擎默认（64）。显式设置（如 ``8``）控制每批页数，进一步降显存峰值。
    """

    mineru_parse_method: str = ""
    """MinerU 显式解析方法（auto / ocr / txt，空=跟随 OCR 开关）。

    显式选择后不再受 ``magicpdf_ocr_mode`` 影响，直接传给 do_parse 的
    ``parse_method``。"""

    mineru_backend: str = ""
    """MinerU 解析后端（pipeline / hybrid / vlm，空=pipeline 本地后端）。

    与 do_parse 的 ``backend`` 对应；vlm/hybrid 需对应服务/模型就绪。"""

    ingest_backend: str = "auto"
    """摄入后端选择（auto/mineru/marker/jina），magicpdf 解析引擎生效。

    ``jina`` 使用隔离环境中的 Jina-OCR-v1 生成文本，并复用 MinerU 页面几何。"""

    extra_config: Dict[str, Any] = field(default_factory=dict)
    jina_model: str = JINA_MODEL_ID
    jina_revision: str = JINA_REVISION
    jina_prompt: str = JINA_PROMPT
    jina_device: str = "auto"
    jina_dpi: int = JINA_DEFAULT_DPI
    jina_max_pixels: int = JINA_DEFAULT_MAX_PIXELS
    jina_max_new_tokens: int = JINA_DEFAULT_MAX_NEW_TOKENS
    jina_timeout: float = JINA_DEFAULT_TIMEOUT
    jina_cache_dir: str = ""
    jina_min_coverage: float = JINA_MIN_COVERAGE
    jina_offline: bool = False

    def __post_init__(self) -> None:
        self.ingest_backend = normalize_ingest_backend(self.ingest_backend)
        self.parse_engine = normalize_parse_engine(self.parse_engine)
        self.jina_device = normalize_jina_device(self.jina_device)
        if self.page_range not in (None, ""):
            normalize_user_page_indices(self.page_range)

    def resolved_files(self) -> List[str]:
        """Return the effective list of files to translate (batch or single)."""
        files = [f for f in (self.files or []) if f and f.strip()]
        if not files and self.source_path and self.source_path.strip():
            files = [self.source_path]
        return files

    def to_dict(self) -> Dict[str, Any]:
        data = dict(self.extra_config or {})
        data.update(
            {
                "lang_in": self.source_lang,
                "lang_out": self.target_lang,
                "service": self.engine,
                "vfont": self.vfont,
                "vchar": self.vchar,
                "thread": self.threads,
                "pages": self.page_range,
                "skip_subset_fonts": self.skip_subset_fonts,
                "ignore_cache": self.ignore_cache,
                "parse_engine": self.parse_engine,
                "ingest_backend": self.ingest_backend,
                "jina_model": self.jina_model,
                "jina_revision": self.jina_revision,
                "jina_prompt": self.jina_prompt,
                "jina_device": self.jina_device,
                "jina_dpi": self.jina_dpi,
                "jina_max_pixels": self.jina_max_pixels,
                "jina_max_new_tokens": self.jina_max_new_tokens,
                "jina_timeout": self.jina_timeout,
                "jina_cache_dir": self.jina_cache_dir,
                "jina_min_coverage": self.jina_min_coverage,
                "jina_offline": self.jina_offline,
            }
        )
        return data


@dataclass
class TaskProgressEvent:
    """Real-time progress event from RuntimeKernel EventBus."""

    task_id: str
    stage: str
    progress: float
    current_node_count: int = 0
    diagnostics_count: int = 0
    message: str = ""
    #: 当前任务状态（paused/running/...）。随事件搭车下发，使前端仅靠增量
    #: progress 帧即可刷新 status（初始 state 快照之后不再重发），暂停/恢复
    #: 必须靠此传播到 UI 的「继续」按钮逻辑。
    status: str = ""
    #: V1.24：预计剩余秒数（ProgressAggregator 按已完工权重速率外推，0=未知）。
    eta: float = 0.0
    #: 细粒度进度细节（可选）：{"engine","raw_stage","unit","current","total",
    #: "component"}——BabelDOC 页级/段落级计数、magicpdf Batch 计数等。
    #: 旧前端忽略未知键，协议向后兼容。见 doc/granular_progress_feasibility_report.md。
    detail: Optional[Dict[str, Any]] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "stage": self.stage,
            "progress": self.progress,
            "current_node_count": self.current_node_count,
            "diagnostics_count": self.diagnostics_count,
            "message": self.message,
            "status": self.status,
            "eta": self.eta,
            "detail": self.detail,
            "timestamp": self.timestamp,
        }


@dataclass
class RuntimeNoticeEvent:
    """Structured runtime notice (severity/title/detail/tip).

    Orthogonal to the progress channel: notices describe *process-level*
    health (backend degradation, cache migration, fallback decisions, ...)
    and are never clamped/smoothed by the monotonic progress semantics.
    Delivered through the same listener pipeline as ``TaskProgressEvent``.
    """

    task_id: str
    severity: str = "info"
    """info | warning | error"""
    title: str = ""
    detail: str = ""
    tip: str = ""
    message: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "tip": self.tip,
            "message": self.message,
            "timestamp": self.timestamp,
        }


@dataclass
class TaskLogEvent:
    """Task-scoped log line with metadata — the fine-grained log channel.

    Orthogonal to progress events: never throttled by the monotonic progress
    semantics and never remapped through stage weights.  Carries enough
    metadata (ts / level / engine / kind) for the frontend log panel to tag
    and colour lines and to filter by engine.

    - ``kind=engine``: a MinerU/BabelDOC pipeline log line forwarded from the
      engine's own loggers or subprocess output;
    - ``kind=detail``: structured fine-grained counts (page/paragraph level)
      surfaced as readable log lines;
    - ``kind=system``: service-authored log lines.
    """

    task_id: str
    level: str = "info"
    engine: str = ""
    kind: str = "system"
    message: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "level": self.level,
            "engine": self.engine,
            "kind": self.kind,
            "message": self.message,
            "timestamp": self.timestamp,
        }


@dataclass
class _BatchContext:
    """Per-task aggregation state for multi-file (batch) translation.

    Tracks how many files completed / failed so per-file progress events can
    be folded into one smooth overall progress for the whole task.

    并发批处理（``PDF2ZH_BATCH_CONCURRENCY>1``）时 ``progress_map`` 记录每个
    已开始文件的最新百分比（完成/失败记 100），总体进度 = Σ(map)/total；
    ``lock`` 保护 map 与 completed/failed 计数的读改写。
    """

    total_files: int
    completed_files: int = 0
    failed_files: int = 0
    current_file: str = ""
    progress_map: Dict[str, float] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class TaskState:
    """Type-safe task state replacing bare dict (20+ fields)."""

    task_id: str
    status: str = TaskStage.PENDING.value
    progress: float = 0.0
    message: str = ""
    stage: str = ""
    mode_choice: str = ""
    """用户选择的引擎模式（auto/v0/v1/v2/v3/v4），用于可观测与模式解析。"""
    parse_engine: str = ""
    """最终生效的解析引擎（legacy/babeldoc/magicpdf；auto-switch 与模式预设
    归一化后的实际值）。修复「选择 ≠ 实际」盲区：/api/tasks 与前端进度面板
    直接显示任务实际使用的解析引擎。"""
    file_progress: float = 0.0
    total_progress: float = 0.0
    current_file_name: str = ""
    file_list: List[str] = field(default_factory=list)
    total_files: int = 0
    completed_files: int = 0
    failed_files: int = 0
    file_failures: List[Dict[str, Any]] = field(default_factory=list)
    result_files: List[Dict[str, str]] = field(default_factory=list)
    selected_file: Optional[str] = None
    result_zip: Optional[str] = None
    result_zip_name: Optional[str] = None
    """「全部下载」ZIP 的下载文件名（{stem}-translated-{时间戳}.zip），
    打包时由 result_zip_download_name() 确定并与磁盘路径（result_zip）分离。"""
    preview_path: Optional[str] = None
    diagnostic_summary: Optional[str] = None
    quality_scores: Optional[Dict[str, float]] = None
    node_overview: Optional[Dict[str, int]] = None
    """文档智能分析概况（pages/paragraphs/headings/figures/formulas 节点计数）。"""
    eta: float = 0.0
    """V1.24：预计剩余秒数（0 = 未知/已完成）。"""
    diagnostic_report: Optional[Dict[str, Any]] = None
    """结构化诊断报告：legacy 为 errors/warnings/admissible/issues，
    V4 为 evaluator 的 records/pass_rate 记录。"""
    heal_status: Optional[Dict[str, Any]] = None
    """自愈行程摘要（ran/iterations/before_errors/after_errors/improved）。"""
    repair_records: Optional[List[Dict[str, Any]]] = None
    """自愈处置记录：每个 issue -> {code, node_id, page, severity, message, action, status}。"""
    confidence_stats: Optional[Dict[str, float]] = None
    """文档置信度统计（annotated/avg/min/max）。"""
    ir_snapshots: Optional[Dict[str, Any]] = None
    """V8.3: 主链路产出的 DocumentIR 快照（pageid -> snapshot dict）。"""
    gate_verdicts: Optional[Dict[str, Any]] = None
    """V8.4: 写回门控裁决（pageid -> GatedResult.to_dict()）。"""
    processor_reports: Optional[Dict[str, Any]] = None
    """V9.0: Processor 语义通道报告（pageid -> PipelineReport.to_dict()）。"""
    toc_ir_records: Optional[Dict[str, Any]] = None
    """V9.0: 目录条目 IR 结构化记录（pageid -> toc_to_ir_records 输出）。"""
    error_message: Optional[str] = None
    #: 细粒度进度快照（最新一次 detail，见 TaskProgressEvent.detail）：
    #: /api/tasks/{id} 轮询与 SSE 重连后可恢复「第几页/共几页」级显示。
    stage_detail: Optional[Dict[str, Any]] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    #: 摘要模式下剔除的「全文档快照」巨字段:每个字段都含 per-page 大字典,
    #: 列表端点（每任务全量）与 15s 历史轮询会反复递归序列化,造成显著的
    #: CPU/内存/带宽开销（P0-1）。详情字段保留在 ``GET /api/tasks/{id}``
    #: 与 SSE state 快照帧中,前端诊断面板需要的字段不在此列。
    _SUMMARY_EXCLUDED = (
        "ir_snapshots",
        "processor_reports",
        "gate_verdicts",
        "toc_ir_records",
    )

    def to_dict(self, summary: bool = False) -> Dict[str, Any]:
        raw = {
            "task_id": self.task_id,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "stage": self.stage,
            "mode_choice": self.mode_choice,
            "parse_engine": self.parse_engine,
            "file_progress": self.file_progress,
            "total_progress": self.total_progress,
            "current_file_name": self.current_file_name,
            "file_list": self.file_list,
            "total_files": self.total_files,
            "completed_files": self.completed_files,
            "failed_files": self.failed_files,
            "file_failures": self.file_failures,
            "result_files": self.result_files,
            "selected_file": self.selected_file,
            "result_zip": self.result_zip,
            "result_zip_name": self.result_zip_name,
            "preview_path": self.preview_path,
            "diagnostic_summary": self.diagnostic_summary,
            "quality_scores": self.quality_scores,
            "node_overview": self.node_overview,
            "eta": self.eta,
            "diagnostic_report": self.diagnostic_report,
            "heal_status": self.heal_status,
            "repair_records": self.repair_records,
            "confidence_stats": self.confidence_stats,
            "ir_snapshots": self.ir_snapshots,
            "gate_verdicts": self.gate_verdicts,
            "processor_reports": self.processor_reports,
            "toc_ir_records": self.toc_ir_records,
            "error_message": self.error_message,
            "stage_detail": self.stage_detail,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if summary:
            for key in self._SUMMARY_EXCLUDED:
                raw[key] = None
        return raw


@dataclass
class ServiceConfig:
    max_concurrency: int = 4
    use_v4_engine: bool = False
    use_v4_translator: bool = False
    use_v4_layout: bool = False
    use_v4_repair: bool = False
    use_v4_fix_validate_loop: bool = False
    """V4：Fix-Validate 修复自愈循环（pipeline 内最多 max_repair_passes 轮）。"""
    max_repair_passes: int = 2
    run_evaluation: bool = False
    """翻译完成后对输出 mono PDF 运行文档级评测（几何/结构/翻译/渲染）。"""
    # V8.3: legacy 主链路直接产出 DocumentIR（side-channel，不影响渲染）
    emit_ir: bool = False
    # V8.4: legacy 内容流写回前的主链路重排版门控
    use_v4_gate: bool = False
    # V8.5: 译文页面超链接 /Rect 重定位（默认开，side-channel 数据缺失时自动跳过）
    relink_links: bool = True
    # V8.6: 图片翻译决策层（独立 side-channel，不影响 legacy 主链路渲染在前台默认关闭）
    image_engine: bool = False
    content_preservation: bool = False
    # V8.6: 是否把图片决策回传 task state / v3_output（side-channel）
    emit_preservation: bool = True
    # V9.0: Processor 层（RAW/SEMANTIC 语义通道 + TOC 结构化记录）挂主链路
    # v1.6 双轨对比（开/关输出恒等）后默认翻转开
    processor_channels: bool = True
    # P1: 评测 <90 分自动留存的报告目录（report_dir/<basename>/）
    evaluation_report_dir: str = ""
    output_dir: str = ""
    #: 服务端运行日志落盘文件（默认随 PDF2ZH_LOG_FILE env，可被覆盖）。
    log_file: str = ""
    #: magicpdf 引擎的 v3 flight-recorder trace 默认开关（任务可经
    #: extra_config trace_enabled/trace_dir 覆盖；默认关闭不产出 trace/audit）。
    trace_enabled: bool = False
    trace_dir: str = ""


# ── Thread-Safe Task Store ───────────────────────────────────────────────────


class _TaskStore:
    """Thread-safe in-memory task store."""

    def __init__(self) -> None:
        # Condition 兼作互斥锁（with 语义兼容 Lock）:add_event 后 notify 唤醒
        # 阻塞在 SSE 泵上的线程,空闲时不再 0.4s 忙轮询（P2-3）。
        self._lock = threading.Condition()
        self._tasks: Dict[str, TaskState] = {}
        self._events: Dict[str, List[TaskProgressEvent]] = {}
        #: 因环形上限被裁剪丢弃的事件数(每任务),用于 get_events 游标校正。
        self._dropped: Dict[str, int] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._pause_events: Dict[str, threading.Event] = {}

    def create_task(self, task_id: str) -> TaskState:
        state = TaskState(task_id=task_id)
        with self._lock:
            self._tasks[task_id] = state
            self._events[task_id] = []
            self._cancel_events[task_id] = threading.Event()
            self._pause_events[task_id] = threading.Event()
        return state

    def get_task(self, task_id: str) -> Optional[TaskState]:
        with self._lock:
            return self._tasks.get(task_id)

    def list_task_ids(self) -> List[str]:
        """Task ids in creation order (oldest first)."""
        with self._lock:
            return list(self._tasks.keys())

    def update_task(self, task_id: str, **kwargs: Any) -> Optional[TaskState]:
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None:
                return None
            for key, value in kwargs.items():
                if hasattr(state, key):
                    setattr(state, key, value)
            state.updated_at = time.time()
            return state

    def set_status(self, task_id: str, status: str, **kwargs: Any) -> bool:
        """Atomically set a task's status. Terminal states are absorbing.

        Returns True when the transition was applied, False when the task is
        unknown or already terminal (i.e. the write was rejected). Callers use
        the return value to drop late completions / failures instead of
        overwriting a cancellation the user just requested.
        """
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None:
                return False
            if state.status in TERMINAL_STATUSES:
                return False
            state.status = status
            for key, value in kwargs.items():
                if hasattr(state, key):
                    setattr(state, key, value)
            state.updated_at = time.time()
            return True

    def terminal_status(self, task_id: str) -> Optional[str]:
        """Return the task's status if it is terminal, else None."""
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None or state.status not in TERMINAL_STATUSES:
                return None
            return state.status

    def add_event(self, task_id: str, event: TaskProgressEvent) -> None:
        with self._lock:
            if task_id not in self._events:
                return
            ring = self._events[task_id]
            ring.append(event)
            if len(ring) > _EVENT_RING_SIZE:
                drop = len(ring) - _EVENT_RING_SIZE
                del ring[:drop]
                self._dropped[task_id] = self._dropped.get(task_id, 0) + drop
            # P2-3: 唤醒 SSE 泵（等待中的线程即刻返回,不必等 0.4s 轮询）。
            self._lock.notify_all()

    def get_events(self, task_id: str, since: int = 0) -> List[TaskProgressEvent]:
        with self._lock:
            events = self._events.get(task_id, [])
            dropped = self._dropped.get(task_id, 0)
            # since 为全局绝对序号;若客户端游标已被裁剪,回退到最早可用事件。
            start = max(since - dropped, 0)
            return events[start:]

    def get_events_with_cursor(
        self, task_id: str, since: int = 0
    ) -> Tuple[List[TaskProgressEvent], int]:
        """Read new events and the absolute cursor to use for the next read.

        ``since`` is an absolute index into the logical (never-trimmed) event
        stream. Callers must advance with the returned cursor rather than
        ``cursor += len(events)``: once the ring trimmed old entries, the
        retained slice no longer starts at ``since``, so the naive increment
        re-delivers the tail events on every poll.
        """
        with self._lock:
            events = self._events.get(task_id, [])
            dropped = self._dropped.get(task_id, 0)
            start = max(since - dropped, 0)
            batch = events[start:]
            return batch, dropped + start + len(batch)

    def wait_signal(self, task_id: str, timeout: float) -> None:
        """P2-3: 阻塞等待新事件（或超时）。由 add_event 的 notify 唤醒。"""
        with self._lock:
            self._lock.wait(timeout)

    def is_cancelled(self, task_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(task_id)
            return ev is not None and ev.is_set()

    def cancel_task(self, task_id: str, message: Optional[str] = None) -> bool:
        """Signal the cancel event and move the task to CANCELLED atomically.

        Returns False when the task is unknown or already terminal, so a
        worker that finished first wins the race and the cancel is a no-op
        instead of overwriting a real result.
        """
        with self._lock:
            ev = self._cancel_events.get(task_id)
            if ev:
                ev.set()
            state = self._tasks.get(task_id)
            if state is None or state.status in TERMINAL_STATUSES:
                return False
            state.status = TaskStage.CANCELLED.value
            if message is not None:
                state.message = message
            state.updated_at = time.time()
            return True

    def remove_task(self, task_id: str) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)
            self._events.pop(task_id, None)
            self._dropped.pop(task_id, None)
            self._cancel_events.pop(task_id, None)
            self._pause_events.pop(task_id, None)

    def get_cancel_event(self, task_id: str) -> Optional[threading.Event]:
        """Return the per-task cancel Event (None when the task is unknown).

        The event is signalled by ``cancel_task``/``skip_task``, giving the
        translation pipeline a real interruptible cancellation hook.
        """
        with self._lock:
            return self._cancel_events.get(task_id)

    def get_pause_event(self, task_id: str) -> Optional[threading.Event]:
        """Return the per-task pause Event (None when the task is unknown).

        Signalled by ``pause_task`` and cleared by ``resume_task``; the
        translation worker blocks on it so a paused task truly halts progress.
        """
        with self._lock:
            return self._pause_events.get(task_id)

    def prune_terminated(self, max_age: float, now: float) -> int:
        """Remove terminal-state tasks older than ``max_age`` seconds.

        Bounds the in-memory task store, per-task event list and cancel
        events so long-running service processes do not accumulate
        unbounded memory across many translation jobs (S2).

        Returns the number of removed tasks.
        """
        return len(self.prune_terminated_ids(max_age, now))

    def prune_terminated_ids(self, max_age: float, now: float) -> List[str]:
        """Same as :meth:`prune_terminated` but returns the pruned task ids.

        The sweeper needs the ids to clean up per-task side artifacts (result
        ZIPs). Deriving them from a separate pre-scan is racy: a task refreshed
        by ``update_task`` between the scan and the prune would survive in the
        store while its download was already deleted.
        """
        with self._lock:
            stale = [
                tid
                for tid, st in self._tasks.items()
                if st.status in TERMINAL_STATUSES and (now - st.updated_at) > max_age
            ]
            for tid in stale:
                self._tasks.pop(tid, None)
                self._events.pop(tid, None)
                self._dropped.pop(tid, None)
                self._cancel_events.pop(tid, None)
                self._pause_events.pop(tid, None)
            return stale

    def pause_task(self, task_id: str) -> None:
        with self._lock:
            state = self._tasks.get(task_id)
            if state:
                state.message = "Paused"

    def resume_task(self, task_id: str) -> None:
        with self._lock:
            state = self._tasks.get(task_id)
            if state:
                state.message = "Resumed"

    def skip_task(self, task_id: str) -> None:
        with self._lock:
            ev = self._cancel_events.get(task_id)
            if ev:
                ev.set()
            state = self._tasks.get(task_id)
            if state:
                state.message = "Skipped"


# ── RuntimeService ───────────────────────────────────────────────────────────


class RuntimeService:
    """Unified multi-end service layer over RuntimeFacade.

    Thread-safe. Shared across Gradio UI, Flask REST API, and MCP Server.
    """

    def __init__(self, config: Optional[ServiceConfig] = None) -> None:
        self.config = config or ServiceConfig()
        self._store = _TaskStore()
        #: S2: 终态任务保留时长（秒）；超龄任务由 sweeper 定期清理。
        # 下限 60s：保留期为 0（或极小）时，正在收尾打包的任务会在写入
        # 终态的瞬间被清掉，用户看到「任务不存在」且下载丢失。
        self._retention_seconds = max(
            60.0, _env_float("PDF2ZH_TASK_RETENTION_SECONDS", 3600.0)
        )
        #: S2: 后台清扫线程间隔（秒）。
        self._sweep_interval = max(10.0, _env_float("PDF2ZH_SWEEP_INTERVAL", 60.0))
        self._lock = threading.Lock()
        self._active_count = 0
        #: Per-task batch aggregation state (only for multi-file tasks).
        self._batch_ctx: Dict[str, _BatchContext] = {}
        # 并发批处理：worker 线程本地槽（task_id, path），进度事件据此路由到
        # 对应文件的批量聚合，而不是任务级 stage 聚合器（后者假设串行单文件）。
        self._batch_file_local = threading.local()
        self._batch_ctx_lock = threading.Lock()
        #: External callbacks invoked on every emitted ``TaskProgressEvent``
        #: (Observer pattern -- the service stays fully decoupled from the
        #: GUI: listeners receive low-level records only).
        self._event_listeners: List[Callable[[TaskProgressEvent], None]] = []
        self._listeners_lock = threading.Lock()
        #: Per-task last emitted progress (throttle for smooth parallel reports).
        self._last_progress: Dict[str, float] = {}
        self._progress_lock = threading.Lock()
        #: V1.24：每个任务一个 ProgressAggregator（权重式工作量模型）。
        #: 仅 submit_task 创建的真实任务启用；测试直连 _emit_event 的路径
        #: 不经过聚合器，保持历史行为。
        self._aggregators: Dict[str, Any] = {}
        self._aggregator_lock = threading.Lock()
        #: 任务日志通道（TaskLogEvent）：逐任务行数上限 + 连续去重。
        self._log_lines: Dict[str, int] = {}
        self._log_last: Dict[str, tuple] = {}
        self._log_lock = threading.Lock()
        #: 引擎日志桥：把 MinerU/BabelDOC 的 logger 输出按任务转发为日志行。
        #: 仅在 API 服务内安装；CLI 直接跑 magicpdf 时保持原 console 行为。
        try:
            from pdf2zh.services.engine_log_bridge import install_engine_log_bridge

            install_engine_log_bridge(self._forward_engine_log)
        except Exception:  # noqa: BLE001 -- 日志桥失败不影响服务
            pass
        #: 服务端运行日志落盘（可选）：PDF2ZH_LOG_FILE / config.log_file。
        try:
            from pdf2zh.logging_setup import install_log_file, resolve_log_file

            log_file = (self.config.log_file or "").strip() or (
                resolve_log_file() or ""
            )
            if log_file:
                install_log_file(log_file)
        except Exception:  # noqa: BLE001 -- 日志落盘失败不影响服务
            pass
        #: 每个任务当前的阶段权重表（文档页数已知后重排 translating 等）。
        self._task_stage_weights: Dict[str, Dict[str, float]] = {}
        self._stage_weights_lock = threading.Lock()
        #: 引擎健康熔断：限流类失败（HTTP 429 / CAPTCHA）后进入冷却期；冷却期
        #: 内同一引擎组合的 BabelDOC 任务直接快速失败，避免批量任务对每个文件
        #: 重复 health check 反复失败刷屏。见 ``_ENGINE_COOLDOWN_SECONDS``。
        self._engine_cooldown_until: Dict[Tuple[Any, ...], float] = {}
        self._engine_cooldown_error_cache: Dict[Tuple[Any, ...], str] = {}
        self._engine_cooldown_lock = threading.Lock()

        #: 提交层幂等去重（不改变多线程框架）：同一请求指纹（文件集 + 关键参数）
        #: 在 ``_SUBMIT_DEDUP_WINDOW`` 秒窗口内的重复提交返回已有 task_id，而不是
        #: 再建一个任务。前端快速连点/事件重放/网络重试只会触发一次真正执行。
        #: 指纹 -> (首次提交时间戳, task_id)。窗口短，不会吞掉用户刻意的新任务。
        self._submit_dedup: Dict[str, Tuple[float, str]] = {}
        self._submit_dedup_lock = threading.Lock()

        #: S2: 后台清扫线程（终态任务内存清理；daemon 不阻塞退出）。
        self._shutdown_event = threading.Event()
        self._sweeper = threading.Thread(
            target=self._sweeper_loop,
            name="pdf2zh-task-sweeper",
            daemon=True,
        )
        self._sweeper.start()

    # ── Event listener API (Worker -> EventBus bridge) ───────────────────────

    def add_event_listener(self, listener: Callable[[TaskProgressEvent], None]) -> None:
        """Register a callback invoked on every emitted ``TaskProgressEvent``."""
        with self._listeners_lock:
            if listener not in self._event_listeners:
                self._event_listeners.append(listener)

    def remove_event_listener(
        self, listener: Callable[[TaskProgressEvent], None]
    ) -> None:
        """Unregister a previously added callback."""
        with self._listeners_lock:
            if listener in self._event_listeners:
                self._event_listeners.remove(listener)

    def clear_event_listeners(self) -> None:
        """Remove all registered event listeners."""
        with self._listeners_lock:
            self._event_listeners.clear()

    @staticmethod
    def _fingerprint_value(value: Any, key: str = "") -> Any:
        lowered = str(key or "").lower()
        if re.search(r"(api[_-]?key|token|secret|password|credential)", lowered):
            raw = str(value or "").encode("utf-8", "replace")
            return {
                "configured": bool(value),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        if isinstance(value, dict):
            return {
                str(item_key): RuntimeService._fingerprint_value(
                    item_value, str(item_key)
                )
                for item_key, item_value in sorted(
                    value.items(), key=lambda item: str(item[0])
                )
            }
        if isinstance(value, (list, tuple)):
            return [RuntimeService._fingerprint_value(item) for item in value]
        if isinstance(value, (set, frozenset)):
            return sorted(
                (RuntimeService._fingerprint_value(item) for item in value),
                key=repr,
            )
        return value

    @staticmethod
    def _submit_fingerprint(request: TranslationRequest) -> str:
        """同一任务请求的稳定指纹（文件集排序 + 全部关键参数）。

        ``extra_config``（mode_choice / ocr_mode / prompt 等）按键排序纳入，
        保证「相同文件 + 相同配置」的重放请求命中同一指纹。
        """
        import json as _json

        file_identities = []
        for path in sorted(request.resolved_files()):
            try:
                stat = os.stat(path)
                file_identities.append(
                    {
                        "path": path,
                        "size": int(stat.st_size),
                        "mtime_ns": int(
                            getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))
                        ),
                    }
                )
            except OSError:
                file_identities.append({"path": path})
        extras = RuntimeService._fingerprint_value(request.extra_config or {})
        payload = {
            "files": file_identities,
            "target_lang": request.target_lang,
            "source_lang": request.source_lang,
            "engine": request.engine,
            "threads": request.threads,
            "page_range": request.page_range,
            "vfont": request.vfont,
            "vchar": request.vchar,
            "skip_subset_fonts": request.skip_subset_fonts,
            "ignore_cache": request.ignore_cache,
            "backend": request.backend,
            "parse_engine": request.parse_engine,
            "ingest_backend": request.ingest_backend,
            "mineru_vram_size": request.mineru_vram_size,
            "mineru_window_size": request.mineru_window_size,
            "mineru_parse_method": request.mineru_parse_method,
            "mineru_backend": request.mineru_backend,
            "jina_model": request.jina_model,
            "jina_revision": request.jina_revision,
            "jina_prompt": request.jina_prompt,
            "jina_device": request.jina_device,
            "jina_dpi": request.jina_dpi,
            "jina_max_pixels": request.jina_max_pixels,
            "jina_max_new_tokens": request.jina_max_new_tokens,
            "jina_timeout": request.jina_timeout,
            "jina_cache_dir": request.jina_cache_dir,
            "jina_min_coverage": request.jina_min_coverage,
            "jina_offline": request.jina_offline,
            "magicpdf_ocr": request.magicpdf_ocr,
            "magicpdf_ocr_mode": request.magicpdf_ocr_mode,
            "output_dir": request.output_dir,
            "glossary_files": sorted(request.glossary_files or []),
            "extra_config": dict(sorted(extras.items())),
        }
        return _json.dumps(payload, sort_keys=True, ensure_ascii=False)

    def submit_task(self, request: TranslationRequest) -> str:
        """Submit a translation task; returns task_id.

        Supports both single-file requests (legacy ``source_path``) and
        multi-file batch requests (``files``). Batch tasks are executed
        sequentially with aggregate progress reporting.
        """
        dedup_key = self._submit_fingerprint(request)
        with self._submit_dedup_lock:
            hit = self._submit_dedup.get(dedup_key)
            if hit is not None:
                existing = self._store.get_task(hit[1])
                if existing is not None and existing.status not in TERMINAL_STATUSES:
                    logger.info(
                        "submit dedup: request fingerprint %s already in flight "
                        "as %s (status=%s); reusing instead of creating a duplicate",
                        dedup_key[:16],
                        hit[1],
                        existing.status,
                    )
                    return hit[1]
            task_id = f"task_{uuid.uuid4().hex[:12]}"
            self._submit_dedup[dedup_key] = (time.time(), task_id)
            # Publish the task INSIDE the dedup lock: creating it after the
            # lock is released leaves a window where a second identical submit
            # sees the fingerprint, finds no task, and starts a duplicate job.
            self._store.create_task(task_id)
        self._store.update_task(
            task_id,
            mode_choice=(request.extra_config or {}).get("mode_choice") or "auto",
        )
        with self._progress_lock:
            self._last_progress[task_id] = -1.0
        self._init_aggregator(task_id)
        files = request.resolved_files()
        if not files:
            self._store.set_status(
                task_id,
                TaskStage.FAILED.value,
                error_message="No source files provided",
                message="Error: No source files provided",
            )
            return task_id
        filenames = [os.path.basename(f) for f in files]
        self._store.update_task(
            task_id,
            current_file_name=filenames[0],
            file_list=filenames,
            total_files=len(files),
        )
        # Cancelled between create_task and here: the terminal write already
        # happened, so do not queue a worker for a task nobody will finish.
        if not self._store.set_status(task_id, TaskStage.PENDING.value):
            logger.info(
                "[task=%s] already terminal at submit; not starting worker", task_id
            )
            return task_id
        if len(files) > 1:
            with self._batch_ctx_lock:
                self._batch_ctx[task_id] = _BatchContext(total_files=len(files))
        thread = threading.Thread(
            target=self._execute_task,
            args=(task_id, request),
            daemon=True,
        )
        thread.start()
        return task_id

    def submit_batch(self, request: TranslationRequest) -> str:
        """Submit a multi-file batch translation; returns task_id.

        Semantically equivalent to ``submit_task`` (which already detects
        batch requests via ``request.files``); kept as an explicit API for
        batch-oriented callers.
        """
        return self.submit_task(request)

    def get_task_state(self, task_id: str) -> Optional[TaskState]:
        return self._store.get_task(task_id)

    def list_task_ids(self) -> List[str]:
        """Task ids in creation order (oldest first) -- single source of truth
        for GUI task recovery (refresh / new session after a submit)."""
        return self._store.list_task_ids()

    def update_task_state(self, task_id: str, **kwargs: Any) -> Optional[TaskState]:
        """Update arbitrary task-state fields (e.g. the GUI output selection)."""
        return self._store.update_task(task_id, **kwargs)

    def cancel_task(self, task_id: str) -> bool:
        if not self._store.cancel_task(task_id, message="Cancelled by user"):
            return False
        # 立即下发一次终态事件：SSE 泵下一轮即退出并向客户端发 done 帧，
        # 前端无需等协作式排空的流水线跑到检查点就能感知到「已取消」。
        # 终态阶段绕过工作量聚合器，事件携带 status=cancelled 供前端停刷。
        self._emit_event(
            task_id,
            TaskStage.CANCELLED.value,
            100.0,
            "Cancelled by user",
        )
        return True

    def pause_task(self, task_id: str) -> bool:
        """Pause a running task and surface the paused status to clients.

        Sets the task status to ``paused`` (so the SSE stream carries it and the
        UI switches to a Resume button) and signals the per-task pause event so
        the translation worker actually halts between progress reports.
        """
        state = self._store.get_task(task_id)
        if state is None:
            return False
        if state.status in (
            TaskStage.COMPLETED.value,
            TaskStage.CANCELLED.value,
            TaskStage.FAILED.value,
        ):
            return False
        pe = self._store.get_pause_event(task_id)
        if pe is not None:
            pe.set()
        self._store.update_task(
            task_id, status=TaskStage.PAUSED.value, message="Paused by user"
        )
        # Re-emit a progress frame carrying status=paused so the frontend (which
        # only refreshes status from incremental SSE frames) learns to show the
        # Resume button.
        cur = self._store.get_task(task_id)
        self._emit_event(
            task_id,
            cur.stage if cur else TaskStage.PAUSED.value,
            cur.progress if cur else 0.0,
            "Paused by user",
        )
        return True

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task."""
        state = self._store.get_task(task_id)
        if state is None:
            return False
        if state.status != TaskStage.PAUSED.value:
            return False
        pe = self._store.get_pause_event(task_id)
        if pe is not None:
            pe.clear()
        self._store.update_task(
            task_id, status=TaskStage.RUNNING.value, message="Resumed"
        )
        cur = self._store.get_task(task_id)
        self._emit_event(
            task_id,
            cur.stage if cur else TaskStage.RUNNING.value,
            cur.progress if cur else 0.0,
            "Resumed",
        )
        return True

    def _pause_guard(self, task_id: str) -> bool:
        """Block while the task is paused; return True if cancelled meanwhile.

        Called from progress callbacks so a paused translation genuinely halts
        between progress reports instead of running to completion in the
        background (which would make the Resume button a no-op).
        """
        pe = self._store.get_pause_event(task_id)
        if pe is None:
            return False
        while pe.is_set():
            if self._store.is_cancelled(task_id):
                return True
            time.sleep(0.25)
        return False

    def skip_task(self, task_id: str) -> bool:
        """Skip the current file in a task."""
        state = self._store.get_task(task_id)
        if state is None:
            return False
        if state.status in (
            TaskStage.COMPLETED.value,
            TaskStage.CANCELLED.value,
            TaskStage.FAILED.value,
        ):
            return False
        self._store.skip_task(task_id)
        self._store.update_task(task_id, message="Skipping current file...")
        return True

    def subscribe_events(
        self, task_id: str, poll_interval: float = 0.5
    ) -> Iterator[TaskProgressEvent]:
        """Generator yielding new events as they arrive (for Gradio streaming)."""
        last_index = 0
        while True:
            state = self._store.get_task(task_id)
            if state is None:
                break
            events, last_index = self._store.get_events_with_cursor(
                task_id, since=last_index
            )
            for event in events:
                yield event
            if state.status in TERMINAL_STATUSES:
                break
            time.sleep(poll_interval)

    def get_task_events(self, task_id: str, since: int = 0) -> List[TaskProgressEvent]:
        """按游标读取任务事件（REST/SSE 层 Last-Event-ID 断线续传用）。

        ``since`` 为已消费事件数；返回 ``events[since:]``。与
        ``subscribe_events`` 的内部游标语义一致。
        """
        return self._store.get_events(task_id, since=since)

    def get_task_events_with_cursor(
        self, task_id: str, since: int = 0
    ) -> Tuple[List[TaskProgressEvent], int]:
        """读新事件并返回下一次应使用的绝对游标（见 store 注释）。"""
        return self._store.get_events_with_cursor(task_id, since=since)

    def wait_task_signal(self, task_id: str, timeout: float) -> None:
        """P2-3: 阻塞等待该任务产生新事件（或超时）。

        SSE 泵从 0.4s 忙轮询改为事件驱动唤醒 + 超时兜底。其它网关
        （Gradio 轮询）不受影响。
        """
        self._store.wait_signal(task_id, timeout)

    def _apply_request_backend(self, task_id: str, request: TranslationRequest) -> None:
        """Apply the requested ONNX layout-inference backend for this task.

        The backend preference is process-global (the same knob as the CLI
        ``--backend`` flag). When the requested value differs from the currently
        active one we call ``set_backend`` (which also syncs the choice to
        BabelDOC's internal ONNX sessions) and reset the cached ``ModelInstance``
        singleton so the next load rebuilds the session with the new providers
        (``resolve_providers`` auto-falls-back to CPU when a GPU provider is
        unavailable, so an explicit cuda/dml request never hard-fails).
        """
        from pdf2zh.doclayout import (  # noqa: PLC0415
            get_backend,
            release_model_instance,
            set_backend,
        )

        wanted = (request.backend or "auto").strip().lower() or "auto"
        if wanted not in ("auto", "cpu", "cuda", "dml"):
            wanted = "auto"
        current = get_backend() or "auto"
        if current != wanted:
            logger.info(
                "[task=%s] ONNX backend switch: %s -> %s (applied on next model load)",
                task_id,
                current,
                wanted,
            )
            set_backend(wanted)
            # 全局已缓存的 ONNX session 基于旧 provider 构建；重置后
            # _execute_legacy/_execute_babeldoc 会按新后端重新加载模型。
            # release_model_instance 额外做 gc.collect + CUDA empty_cache，
            # 确保旧 provider 的 native/GPU 内存在重载前确定释放。
            release_model_instance()
            # 8.2.1 Warm Process Pool：worker 后端在建池时固定（initializer
            # 只在建池时执行一次）；后端切换后旧池的 worker 仍持有旧 provider，
            # 必须重建池。未启用时 shutdown 为幂等空操作。
            try:
                from pdf2zh.parallel.pool import shutdown_shared_pool  # noqa: PLC0415

                shutdown_shared_pool()
            except Exception:  # noqa: BLE001 -- 池清理失败不阻断任务
                logger.debug(
                    "[task=%s] warm pool shutdown on backend switch failed",
                    task_id,
                )

    def _warn_unreadable_source(self, task_id: str, request) -> None:
        """源 PDF 的入口闸门：不能处理就立刻报错，能处理但浏览器会拒绝就告警。

        刻意**不改写用户输入**：源文件属于用户。存在的意义是给「Chrome 打不开」
        一个明确归因，并让**真正无法处理**的输入在任务开头就失败，而不是跑到
        一半才在某个深层模块里抛一个语焉不详的异常。

        已知形态一：无效的混合引用文件（``/Encrypt`` 只挂在 XRef 流上、传统
        trailer 缺 ``/Encrypt``）—— MuPDF/pikepdf 宽松所以本工具能读，浏览器拒绝。
        已知形态二：``/AcroForm`` 等 Catalog 键指向数组而非字典 —— 旧版 PDFium
        容忍、Edge 155 直接拒绝整档（实测报「We can't open this file」、``0 of 0``）。

        代价是每任务一次 PDFium 试开（实测约 6ms），失败静默。
        """
        try:
            src = getattr(request, "source_path", "") or ""
            if not src or not os.path.isfile(src):
                return
            verdict = ensure_source_usable(src, label=f"[task={task_id}] source")
        except UnusableSourceError as exc:
            # 真·无法处理：立刻失败，别把用户拖进一次注定失败的翻译。
            # _execute_task 自带的 `except Exception` 会把任务置为 FAILED 并带上
            # 这条消息，所以这里只需记录 + 重新抛出。
            logger.error("[task=%s] %s", task_id, exc)
            raise
        except Exception:  # noqa: BLE001 -- 诊断路径，永不阻断翻译
            return
        if verdict.severity != "warn":
            return
        logger.warning("[task=%s] %s", task_id, verdict.message)
        self._emit_event(task_id, TaskStage.PARSING.value, 6.0, verdict.message)

    def _execute_task(self, task_id: str, request: TranslationRequest) -> None:
        """Internal: run translation in background thread."""
        # V3-6：每个新任务开始前清空中断旗标。GUI 的 on_translate 也会做，
        # 但 API/sidecar 路径不经 GUI，必须在此兜底——否则上一次任务遗留的
        # Ctrl+C 旗标会让 coordinator 在新任务一开始即抛出 KeyboardInterrupt，
        # 表现为「某个文件出错/取消后，后续所有文件都不再翻译」。
        try:
            from pdf2zh.parallel.interrupt import reset_interrupt_flag

            reset_interrupt_flag()
        except Exception:  # noqa: BLE001 -- 清理失败绝不阻断翻译
            pass
        try:
            if not self._store.set_status(task_id, TaskStage.RUNNING.value):
                # Cancelled before the worker got scheduled: do not resurrect
                # the task and do not start any engine work.
                logger.info(
                    "[task=%s] already terminal before start; skipping", task_id
                )
                return
            self._emit_event(task_id, TaskStage.PARSING.value, 5.0, "Starting...")
            if self._store.is_cancelled(task_id):
                return
            self._warn_unreadable_source(task_id, request)
            # 损坏源文件在这里被自动修复成副本（原件不动），引擎随后读到的是
            # 副本。必须在 _warn_unreadable_source 之后：那条闸门负责判定
            # 「真的读不了」并抛错，可修的 warn 级问题交给这条链路。
            self._repair_sources_if_needed(task_id, request)
            # 按用户选择的 ONNX 推理后端初始化版面分析（auto/cpu/cuda/dml）。
            # 必须在模型加载（ModelInstance）之前生效：后端变化时重置全局单例，
            # 使本任务按新 provider 重建 ONNX session（GPU 不可用自动回退 CPU）。
            self._apply_request_backend(task_id, request)

            mode = (request.extra_config or {}).get("mode_choice") or "auto"
            self._store.update_task(task_id, mode_choice=mode)
            task_config = resolve_mode_config(mode, self.config)
            self._sync_feature_flags(task_id, task_config)
            files = request.resolved_files()
            cancel_event = self._store.get_cancel_event(task_id)
            # 解析引擎路由（--parse-engine 语义）：magicpdf 优先于 mode_choice；
            # babeldoc 显式值等价 mode_choice=babeldoc，保持历史行为不变。
            parse_engine = (getattr(request, "parse_engine", "auto") or "auto").lower()
            if request.ingest_backend == BACKEND_JINA and parse_engine != "magicpdf":
                self._emit_event(
                    task_id,
                    TaskStage.PARSING.value,
                    6.0,
                    "[路由] Jina OCR 需要 MinerU 提供页面几何，已切换到 magicpdf 解析引擎",
                )
                parse_engine = "magicpdf"

            # Auto-switch: 当 parse_engine=auto 且用户未显式关闭 OCR 时，
            # 对 PDF 文件做扫描预检——命中扫描/损坏信号且 MinerU 可用则
            # 自动切换 magicpdf+OCR（与 CLI _try_auto_switch_magicpdf 同构）。
            # 修复「选了 BabelDOC 却走 MinerU」路由陷阱：mode_choice=babeldoc
            # 是用户对引擎的显式选择，auto 预检不得覆盖——auto-switch 仅在
            # 「parse_engine=auto 且模式未显式指向 BabelDOC」时生效。
            explicit_babeldoc = resolve_pipeline(mode) == "babeldoc"
            if parse_engine == "auto" and not explicit_babeldoc:
                if self._try_auto_switch_magicpdf_for_api(request, files) == "magicpdf":
                    parse_engine = "magicpdf"
                    # 显著提示：auto-switch 历史上是无声的——用户只看到任务
                    # 走了 MinerU 却不知为何。消息经事件流透传到 UI 日志面板。
                    self._emit_event(
                        task_id,
                        TaskStage.PARSING.value,
                        6.0,
                        "[路由] 检测到扫描/损坏文本层，已自动切换 MinerU"
                        "(magicpdf)+OCR 解析（解析引擎=auto；如需固定 BabelDOC"
                        " 请在「解析引擎」中显式选择）",
                    )
            # 修复 #4（可观测）：把最终生效的解析引擎持久化到任务记录——
            # auto（未切换）按路由结果落 legacy/babeldoc，前端 /api/tasks
            # 可直接显示「实际引擎」，消除「选择 ≠ 实际」盲区。
            if parse_engine == "auto":
                parse_engine = "babeldoc" if explicit_babeldoc else "legacy"
            self._store.update_task(task_id, parse_engine=parse_engine)
            if parse_engine == "magicpdf":
                # MinerU/magic-pdf 解析引擎独立执行路径（引擎缺失熔断降级 legacy）。
                self._execute_magicpdf(task_id, request, task_config)
            elif parse_engine == "babeldoc" or resolve_pipeline(mode) == "babeldoc":
                # BabelDOC 布局引擎独立执行路径：单文件直跑，批量走 _execute_batch
                # （其 per-file 分发同样识别 babeldoc 模式）。
                if len(files) > 1:
                    self._execute_batch(
                        task_id, request, files, task_config, cancel_event
                    )
                else:
                    self._execute_babeldoc(task_id, request, task_config)
            elif len(files) > 1:
                self._execute_batch(task_id, request, files, task_config, cancel_event)
            elif task_config.use_v4_engine:
                self._execute_v4(task_id, request, task_config)
            else:
                self._execute_legacy(task_id, request, task_config, cancel_event)
        except KeyboardInterrupt:
            # V3-4：Ctrl+C 中断（GUI 场景由 parallel.interrupt 旗标桥接）。
            # 按“用户取消”语义落终态 —— 绝不打印线程级未处理异常
            # （threading.excepthook），也绝不进入任何串行兜底。
            logger.info("[task=%s] interrupted by Ctrl+C; task cancelled", task_id)
            if self._store.set_status(
                task_id,
                TaskStage.CANCELLED.value,
                error_message="Interrupted by user",
                message="Cancelled by user",
            ):
                self._emit_event(
                    task_id, TaskStage.CANCELLED.value, 100.0, "Cancelled by user"
                )
        except CancelledError:
            # 协作式取消：high_level 抛 asyncio.CancelledError，Py3.8+ 属
            # BaseException，不会被下面的 `except Exception` 捕获 —— 不接住
            # 的话任务线程会静默退出，任务永远停在 running。
            logger.info("[task=%s] cancelled during translation", task_id)
            if self._store.set_status(
                task_id,
                TaskStage.CANCELLED.value,
                error_message="Cancelled by user",
                message="Cancelled by user",
            ):
                self._emit_event(
                    task_id, TaskStage.CANCELLED.value, 100.0, "Cancelled by user"
                )
        except Exception as exc:
            logger.error("Task %s failed: %s", task_id, exc, exc_info=True)
            if self._store.set_status(
                task_id,
                TaskStage.FAILED.value,
                error_message=str(exc),
                message=f"Error: {exc}",
            ):
                self._emit_event(
                    task_id, TaskStage.FAILED.value, 100.0, f"Failed: {exc}"
                )
        finally:
            # 修复副本在任务落终态后回收。放在 finally 里是因为成功、失败、
            # 取消三条路径都会留下临时目录 —— 而修复只对确实损坏的源触发，
            # 漏回收就是每次任务白留一个目录。
            self._release_repaired_sources(request)
            # 缓存写入是攒批提交的：任务结束前落盘，避免最后不足一批的
            # 译文在长驻 sidecar 里一直悬着（进程不退出，atexit 不会触发）。
            try:
                from pdf2zh.cache import flush_translation_cache

                flush_translation_cache()
            except Exception:  # noqa: BLE001 -- 缓存落盘失败不影响任务
                pass
            # V3-5：任务已落终态（COMPLETED/CANCELLED/FAILED，含单/批量/v4 全路径）——
            # 此后无活动任务。GUI cancel_only 模式下“下一次 Ctrl+C 即关闭应用”
            # （翻译运行中的第一次 Ctrl+C 只取消任务、不退出；任务结束后空闲态
            #  用户再按一次即视为主动关闭，无需连续按两次）。新任务提交时
            # on_translate 会 reset_interrupt_flag() 清除该标记，恢复运行中语义。
            state = self._store.get_task(task_id)
            if state and state.status in TERMINAL_STATUSES:
                try:
                    from pdf2zh.parallel.interrupt import mark_exit_pending

                    mark_exit_pending()
                except Exception:  # noqa: BLE001 -- 仅为标记，绝不干扰任务落终态
                    pass

    @staticmethod
    def _reset_shared_layout_model() -> None:
        """回收进程级版面模型单例（失败路径专用）。

        ``translate_stream`` 在串行模式 / 并行 worker 崩溃后的串行回填中会复用
        进程级 ``ModelInstance.value``（一次加载、全程复用）。若某次执行因
        native 崩溃 / 闭包仍持有 InferenceSession 引用等原因使该会话进入不可
        用状态，且不主动回收，则同批次或后续任务会复用同一个损坏的会话，导致
        **「某个文件出错后，后续所有文件都不再翻译」**。失败路径在此重置单例，
        确保下一个文件（或下一次翻译任务）重新加载干净的模型。回收失败绝不
        阻断批处理（best-effort）。
        """
        try:
            from pdf2zh.doclayout import release_model_instance

            release_model_instance()
        except Exception:  # noqa: BLE001 -- 回收失败不阻断翻译
            pass

    def _repair_sources_if_needed(
        self, task_id: str, request: "TranslationRequest"
    ) -> None:
        """源 PDF 损坏时自动修复，并把引擎要读的路径换成修复副本。

        为什么需要这一层
        ----------------
        入口闸门（:meth:`_warn_unreadable_source`）对「能读但严格阅读器读不了」
        只告警、不改写 —— 那是**刻意**的：源文件属于用户。可是下游引擎并不都是
        MuPDF：MinerU 的 PDFium 后端拿**同一份原始字节**就会崩在
        ``open_pdfium_document``（实测 325 页混合引用文件）。于是出现「告警说能继续」
        与「引擎根本打不开」的矛盾。

        这里补上中间那一档：探测 → 逐级 pikepdf 修复 → 用**同一个闸门**复检 →
        采用副本（:mod:`pdf2zh.pdf_repair`）。原文件永远不动。

        两条硬约束
        ----------
        1. **产物命名不能变**。结果文件名由源 stem 派生，
           ``_shorten_result_entries`` 用结果文件自己的路径算稳定哈希。所以副本
           沿用原文件名（见 ``pdf_repair.repair_copy``），否则同一份输入每次会
           得到不同的下载名。
        2. **副本必须在任务结束时回收**，否则每个任务留一个临时目录。

        ``TranslationRequest.enable_repair`` 在此真正生效 —— 它此前是个从未被
        读取过的死字段。
        """
        try:
            from pdf2zh.pdf_repair import repair_copy
        except Exception:  # noqa: BLE001 -- 修复链路不可用不该拦住翻译
            logger.debug("[task=%s] pdf_repair unavailable", task_id)
            return

        files = request.resolved_files()
        if not files:
            return

        enabled = bool(getattr(request, "enable_repair", True))
        copies: List[str] = []
        replacements: Dict[str, str] = {}

        for src in files:
            try:
                outcome = repair_copy(src, enabled=enabled)
            except Exception:  # noqa: BLE001 -- 诊断链路，绝不阻断翻译
                logger.debug(
                    "[task=%s] repair raised for %s", task_id, src, exc_info=True
                )
                continue
            if outcome.healthy:
                continue
            if outcome.repaired:
                copies.append(outcome.path)
                replacements[src] = outcome.path
                msg = outcome.summary()
                level = logging.WARNING if outcome.pages_lost else logging.INFO
                logger.log(level, "[task=%s] %s", task_id, msg)
                if outcome.pages_lost:
                    # 丢页必须让用户看见：译文会少掉对应内容。
                    msg = (
                        f"{msg}; {outcome.pages_lost} page(s) could not be "
                        "recovered and will be missing from the translation"
                    )
                self._emit_event(task_id, TaskStage.PARSING.value, 4.0, msg)
            else:
                logger.warning(
                    "[task=%s] %s -> repair found damage but could not fix it; "
                    "continuing with the original so the engine reports its own "
                    "error",
                    task_id,
                    os.path.basename(src),
                )

        if not replacements:
            return

        if request.files:
            request.files = [replacements.get(f, f) for f in request.files]
        if request.source_path:
            request.source_path = replacements.get(
                request.source_path, request.source_path
            )
        # 记录副本路径以便回收；放在 extra_config 里随请求走完整个任务。
        extra = request.extra_config if request.extra_config is not None else {}
        request.extra_config = extra
        extra["_repair_copies"] = list(copies)

    def _release_repaired_sources(self, request: "TranslationRequest") -> None:
        """回收 :meth:`_repair_sources_if_needed` 产出的副本与临时目录。"""
        extra = getattr(request, "extra_config", None) or {}
        copies = list(extra.pop("_repair_copies", []) or [])
        if not copies:
            return
        try:
            from pdf2zh.pdf_repair import release_repair

            for path in copies:
                release_repair(path)
        except Exception:  # noqa: BLE001 -- 清理失败不影响任务结果
            logger.debug("releasing repaired source copies failed", exc_info=True)

    def _execute_batch(
        self,
        task_id: str,
        request: TranslationRequest,
        files: List[str],
        config: ServiceConfig,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Execute a multi-file batch, aggregating overall progress.

        ``PDF2ZH_BATCH_CONCURRENCY``（默认 2，上限 4）> 1 且文件数 > 1 时按
        有界并发处理多个文件；否则保持原串行语义（逐文件、stage 权重平滑）。
        并发路径的进度模型是线性的「Σ(每文件百分比)/total」——stage 聚合器
        假设任务内同时只有一个活动文件，与多文件并发天然冲突，故绕过。
        """
        mode = (request.extra_config or {}).get("mode_choice") or "auto"
        ctx = self._batch_ctx.get(task_id)
        if ctx is None:
            ctx = _BatchContext(total_files=len(files))
            with self._batch_ctx_lock:
                self._batch_ctx[task_id] = ctx
        total = ctx.total_files
        try:
            concurrency = max(
                1, min(4, int(os.environ.get("PDF2ZH_BATCH_CONCURRENCY", "2") or "2"))
            )
        except ValueError:
            concurrency = 2

        if concurrency > 1 and len(files) > 1:
            self._execute_batch_concurrent(
                task_id,
                request,
                files,
                config,
                ctx,
                cancel_event,
                concurrency,
                mode,
            )
            return

        for path in files:
            if self._store.is_cancelled(task_id):
                return
            ctx.current_file = os.path.basename(path)
            # Reset to running state (a previous file may have ended in FAILED).
            self._reset_aggregator(task_id)
            self._store.update_task(
                task_id,
                status=TaskStage.PARSING.value,
                current_file_name=ctx.current_file,
                file_progress=0.0,
                total_progress=self._agg(ctx, 0.0),
                progress=self._agg(ctx, 0.0),
                message=f"Processing {ctx.current_file}",
            )
            sub_request = dataclasses.replace(
                request,
                source_path=path,
                files=[],
                output_dir=self._isolated_batch_output(
                    task_id, request, config, path, files
                ),
            )
            try:
                # 路由必须与 _execute_task 完全一致：parse_engine 显式值优先，
                # 否则按 mode_choice 的管线预设。此前这里只看 mode_choice——
                # 批量任务默认 mode_choice="auto" 时，即使 GUI/CLI 显式选择了
                # parse_engine="babeldoc"，逐文件也会被错误路由到 legacy 管线，
                # 导致扫描 PDF 的 OCR 走了 legacy/magic-pdf 而不是 BabelDOC
                # 本身的扫描检测 + OCR workaround 管线。
                parse_engine = (
                    getattr(request, "parse_engine", "auto") or "auto"
                ).lower()
                if parse_engine == "babeldoc" or resolve_pipeline(mode) == "babeldoc":
                    self._execute_babeldoc(task_id, sub_request, config)
                elif config.use_v4_engine:
                    self._execute_v4(task_id, sub_request, config)
                else:
                    self._execute_legacy(task_id, sub_request, config, cancel_event)
            except Exception as exc:
                logger.error(
                    "[task=%s] file %s failed: %s",
                    task_id,
                    path,
                    exc,
                    exc_info=True,
                )
                # 失败后回收进程级版面模型单例，避免损坏会话污染后续文件
                # （表现为「某文件出错后后续文件都不再翻译」）。
                self._reset_shared_layout_model()
                self._fail_file(task_id, exc, total_files=total)
            # Defensive: if the per-file executor left the task in FAILED
            # (some legacy error paths update status directly), record it as a
            # file failure but keep the batch going.
            state = self._store.get_task(task_id)
            if (
                state is not None
                and state.status == TaskStage.FAILED.value
                and not self._file_failure_recorded(task_id, ctx)
            ):
                self._fail_file(
                    task_id, state.error_message or "File failed", total_files=total
                )
        if self._store.is_cancelled(task_id):
            return
        self._finish_batch(task_id, ctx)

    def _route_parse_pipeline(self, request: TranslationRequest, mode: str) -> str:
        """与 _execute_task 一致的管线路由（显式 parse_engine 优先）。"""
        parse_engine = (getattr(request, "parse_engine", "auto") or "auto").lower()
        if parse_engine == "babeldoc" or resolve_pipeline(mode) == "babeldoc":
            return "babeldoc"
        return "legacy"

    def _execute_batch_concurrent(
        self,
        task_id: str,
        request: TranslationRequest,
        files: List[str],
        config: ServiceConfig,
        ctx: _BatchContext,
        cancel_event: Optional[threading.Event],
        concurrency: int,
        mode: str,
    ) -> None:
        """有界并发批处理：K 个文件同时跑完整单文件管线。

        进度经线程槽路由到 ``progress_map``（线性聚合）；stage 聚合器在此
        模式下停用。结果/失败记录沿用 _complete_file/_fail_file（已加锁）。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # 停用任务级 stage 聚合器：并发下其「单活动文件」假设不成立。
        with self._aggregator_lock:
            self._aggregators.pop(task_id, None)

        route = self._route_parse_pipeline(request, mode)
        logger.info(
            "[task=%s] batch concurrent execution: %d file(s), K=%d, pipeline=%s",
            task_id,
            len(files),
            concurrency,
            route,
        )
        self._store.update_task(
            task_id,
            status=TaskStage.PARSING.value,
            message=f"Processing {len(files)} files ({concurrency} parallel)",
        )

        def _run_one(path: str) -> None:
            if self._store.is_cancelled(task_id):
                return
            sub_request = dataclasses.replace(
                request,
                source_path=path,
                files=[],
                output_dir=self._isolated_batch_output(
                    task_id, request, config, path, files
                ),
            )
            ctx.current_file = os.path.basename(path)
            self._slot_begin(task_id, path, ctx)
            try:
                if route == "babeldoc":
                    self._execute_babeldoc(task_id, sub_request, config)
                elif config.use_v4_engine:
                    self._execute_v4(task_id, sub_request, config)
                else:
                    self._execute_legacy(task_id, sub_request, config, cancel_event)
            except Exception as exc:
                logger.error(
                    "[task=%s] file %s failed: %s",
                    task_id,
                    path,
                    exc,
                    exc_info=True,
                )
                # 失败后回收进程级版面模型单例，避免损坏会话污染后续文件
                # （表现为「某文件出错后后续文件都不再翻译」）。
                self._reset_shared_layout_model()
                self._fail_file(
                    task_id,
                    exc,
                    total_files=ctx.total_files,
                    file_path=path,
                )
            finally:
                # 成功路径：执行器内部的 _complete_file 不携带 file_path，
                # 无法入账 100；在此统一把该文件标记为已消费（成功/失败/
                # 意外异常一视同仁），保证 Σ(progress_map)/total 能走满。
                with ctx.lock:
                    ctx.progress_map[path] = 100.0
                self._slot_end()

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [pool.submit(_run_one, path) for path in files]
            for future in as_completed(futures):
                future.result()

        if self._store.is_cancelled(task_id):
            return
        self._finish_batch(task_id, ctx)

    def _finish_batch(self, task_id: str, ctx: _BatchContext) -> None:
        """Terminal wrap-up for a batch task after every file was processed."""
        with ctx.lock:
            failed = ctx.failed_files
            completed = ctx.completed_files
        total = ctx.total_files
        if failed >= total:
            if not self._store.set_status(
                task_id,
                TaskStage.FAILED.value,
                progress=100.0,
                total_progress=100.0,
                message="All files failed",
                error_message="All files failed",
            ):
                logger.info(
                    "[task=%s] already terminal; dropping batch failure", task_id
                )
                return
            self._emit_event(task_id, TaskStage.FAILED.value, 100.0, "All files failed")
            return
        msg = f"Completed {total - failed}/{total} file(s)"
        if failed:
            msg += f", {failed} failed"
        zip_path = self._build_batch_zip(task_id)
        state = self._store.get_task(task_id)
        if not self._store.set_status(
            task_id,
            TaskStage.COMPLETED.value,
            progress=100.0,
            total_progress=100.0,
            file_progress=100.0,
            message=msg,
            completed_files=completed,
            failed_files=failed,
            result_zip=zip_path,
            result_files=list(state.result_files or []) if state else [],
        ):
            logger.info(
                "[task=%s] already terminal; dropping batch completion", task_id
            )
            return
        self._emit_event(task_id, TaskStage.COMPLETED.value, 100.0, msg)

    def _file_failure_recorded(self, task_id: str, ctx: _BatchContext) -> bool:
        """True when the current file was already recorded as failed by _fail_file."""
        state = self._store.get_task(task_id)
        if state is None or not state.file_failures:
            return False
        return any(f.get("file") == ctx.current_file for f in state.file_failures)

    def _agg(self, ctx: _BatchContext, file_progress: float) -> float:
        """Aggregate a per-file progress (0-100) into overall task progress (0-100)."""
        f = min(max(float(file_progress), 0.0), 100.0)
        if ctx.total_files <= 0:
            return f
        return (ctx.completed_files + f / 100.0) / ctx.total_files * 100.0

    def _emit_batch_progress(
        self, task_id: str, ctx: _BatchContext, message: str = ""
    ) -> None:
        """Persist aggregate batch progress and broadcast a low-level event.

        并发模式：总体 = Σ(progress_map)/total；串行模式：completed/total。
        """
        with ctx.lock:
            if ctx.progress_map:
                agg = min(
                    100.0, sum(ctx.progress_map.values()) / max(1, ctx.total_files)
                )
            else:
                agg = self._agg(ctx, 0.0)
            # Counters must be snapshotted under the same lock that guards their
            # increments, otherwise a concurrent per-file completion can write a
            # newer value and this thread then regresses completed/failed_files.
            completed_snapshot = ctx.completed_files
            failed_snapshot = ctx.failed_files
            message = message or f"Completed {ctx.current_file}"
        self._store.update_task(
            task_id,
            stage=TaskStage.RENDERING.value,
            progress=agg,
            total_progress=agg,
            file_progress=100.0,
            completed_files=completed_snapshot,
            failed_files=failed_snapshot,
            message=message,
        )
        event = TaskProgressEvent(
            task_id=task_id,
            stage=TaskStage.RENDERING.value,
            progress=agg,
            message=message,
        )
        self._store.add_event(task_id, event)
        self._notify_event_listeners(event)

    def _batch_total(self, task_id: str) -> int:
        """Total files of a batch task (1 for single-file tasks)."""
        ctx = self._batch_ctx.get(task_id)
        return ctx.total_files if ctx else 1

    def _isolated_batch_output(
        self,
        task_id: str,
        request: TranslationRequest,
        config: Optional[ServiceConfig],
        path: str,
        files: List[str],
    ) -> str:
        counts: Dict[str, int] = {}
        for item in files:
            stem = os.path.splitext(os.path.basename(item))[0].casefold()
            counts[stem] = counts.get(stem, 0) + 1
        stem = os.path.splitext(os.path.basename(path))[0].casefold()
        if counts.get(stem, 0) <= 1:
            return request.output_dir
        base_dir = (
            self._resolve_out_dir(request, config)
            or os.path.dirname(path)
            or os.getcwd()
        )
        os.makedirs(base_dir, exist_ok=True)
        return tempfile.mkdtemp(
            prefix=f"pdf2zh-{task_id}-{stem[:24]}-",
            dir=base_dir,
        )

    # ── 并发批处理：线程槽与总体进度 ─────────────────────────────────
    def _slot_begin(self, task_id: str, path: str, ctx: _BatchContext) -> None:
        self._batch_file_local.task_id = task_id
        self._batch_file_local.path = path
        with ctx.lock:
            ctx.progress_map.setdefault(path, 0.0)

    def _slot_end(self) -> None:
        self._batch_file_local.task_id = None
        self._batch_file_local.path = None

    def _slot_active(self) -> tuple[Optional[str], Optional[str]]:
        task_id = getattr(self._batch_file_local, "task_id", None)
        path = getattr(self._batch_file_local, "path", None)
        return task_id, path

    @staticmethod
    def _short_result_name(old_name: str, source_path: str) -> str:
        """Rewrite an over-long result filename to ``{readable}-{hash}-{suffix}``.

        The name served for download is the on-disk basename, so a result
        file derived from a very long source title (``{stem}-mono.pdf`` etc.)
        can exceed browser/OS filename limits and become completely
        undownloadable. Names above ``_MAX_RESULT_NAME_LEN`` are rewritten to
        a bounded name: a readable stem prefix plus a short deterministic hash
        of the original name and source path, keeping the special ``-mono`` /
        ``-dual`` / ``-translated`` suffix (``-mono.pdf`` or
        ``.zh-CN.mono.pdf`` alike). The prefix is dropped only when it cannot
        fit (``_MIN_READABLE_STEM_LEN``); dumps without a special suffix keep
        just the extension. Short names are returned unchanged.

        A pure hash name (``ebde2a1f.pdf``) was the old behaviour and became
        unusable for downloads of several books at once: the user cannot tell
        which artifact is which. Keeping the prefix restores that hint while
        the hash keeps names unique and deterministic.

        Args:
            old_name: current result basename (``name`` entry).
            source_path: origin used to derive the stable hash for the
                hash-only fallback (the result file's own path — unique per
                source file, so same input always maps to the same name).

        Returns:
            The (possibly rewritten) basename.
        """
        if len(old_name) <= _MAX_RESULT_NAME_LEN:
            return old_name
        digest = hashlib.sha1(source_path.encode("utf-8", "replace")).hexdigest()[:8]
        m = _RESULT_SUFFIX_RE.search(old_name)
        if m:
            mode_suffix = f"-{m.group(1)}{m.group(2)}"
            stem = old_name[: m.start()]
            # 短哈希取「原名 + 源路径」：同名前缀的两本长书名互不覆盖，同一输入
            # 仍然稳定（重试/缓存友好）。
            identity = f"{old_name}|{source_path}"
            short = hashlib.sha1(identity.encode("utf-8", "replace")).hexdigest()[:6]
            budget = _MAX_RESULT_NAME_LEN - len(mode_suffix) - len(short) - 1
            prefix = stem[:budget].rstrip(" .-_")
            if len(prefix) >= _MIN_READABLE_STEM_LEN:
                return f"{prefix}-{short}{mode_suffix}"
            return f"{digest}{mode_suffix}"
        return f"{digest}{os.path.splitext(old_name)[1] or ''}"

    def _shorten_result_entries(
        self,
        result_files: List[Dict[str, str]],
        extra: Dict[str, Any],
    ) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
        """Rename over-long result files to short hash names on disk.

        Applied at the single ``_complete_file`` chokepoint so every pipeline
        (legacy / v4 / babeldoc / magicpdf / batch) gets bounded, hash-based
        download names. The on-disk file is renamed in place (same directory,
        atomic); ``extra``'s ``preview_path`` and ``selected_file`` are
        remapped to the new paths/names so previews and the output selector
        keep pointing at the same artifact. Never raises; any rename failure
        falls back to the original entry.
        """
        if not result_files:
            return result_files, extra
        renamed: List[Dict[str, str]] = []
        path_map: Dict[str, str] = {}
        name_map: Dict[str, str] = {}
        for rf in result_files:
            old_path = rf.get("path") or ""
            old_name = rf.get("name") or os.path.basename(old_path) or ""
            new_name = self._short_result_name(old_name, old_path or old_name)
            if new_name != old_name and old_path and os.path.exists(old_path):
                new_path = os.path.join(os.path.dirname(old_path), new_name)
                try:
                    if new_path != old_path and not os.path.exists(new_path):
                        os.rename(old_path, new_path)
                    if os.path.exists(new_path):
                        path_map[old_path] = new_path
                        name_map[old_name] = new_name
                        renamed.append({"name": new_name, "path": new_path})
                        continue
                except OSError:
                    logger.warning(
                        "Failed to rename result file %s -> %s",
                        old_path,
                        new_name,
                    )
            renamed.append(rf)
        if path_map:
            extra = dict(extra)
            pv = extra.get("preview_path")
            if isinstance(pv, str) and pv in path_map:
                extra["preview_path"] = path_map[pv]
            sel = extra.get("selected_file")
            if isinstance(sel, str) and sel in name_map:
                extra["selected_file"] = name_map[sel]
        return renamed, extra

    def _complete_file(
        self,
        task_id: str,
        result_files: List[Dict[str, str]],
        *,
        total_files: int = 1,
        message: str = "Completed",
        file_path: Optional[str] = None,
        **extra: Any,
    ) -> None:
        """Record a per-file completion.

        Single-file tasks complete the whole task here (existing behaviour);
        batch tasks accumulate ``result_files`` and bump the aggregate progress.
        Over-long result filenames are rewritten to short hash names first
        (``_shorten_result_entries``) so downloads never expose unusable
        basenames derived from the source title.
        """
        if not result_files:
            self._fail_file(
                task_id,
                "pipeline produced no output files",
                total_files=total_files,
            )
            return
        result_files, extra = self._shorten_result_entries(result_files, extra)
        if total_files <= 1 or task_id not in self._batch_ctx:
            if self._store.is_cancelled(task_id):
                # Single-file task cancelled by the user: drop the late completion
                # so a worker finishing after the cancel cannot resurrect the
                # task (CANCELLED -> COMPLETED).
                logger.info("[task=%s] cancelled; dropping late completion", task_id)
                return
            # The ZIP is built from the stored result_files below; a caller
            # supplied result_zip (commonly a bare mono/dual PDF path) would
            # surface as a bogus "Download All (ZIP)" target, so drop it.
            extra.pop("result_zip", None)
            # Publish the artifacts BEFORE the terminal transition: the sweeper
            # prunes terminal tasks older than the retention window, so a task
            # that is already completed while the ZIP is still being packaged
            # can be dropped mid-build and lose its download.
            self._store.update_task(
                task_id,
                result_files=result_files,
                selected_file=(
                    extra.pop("selected_file", None)
                    or (result_files[0]["name"] if result_files else None)
                ),
                # 单文件任务此前只写 result_files 就返回，``completed_files``
                # 留在初值 0 —— 于是 completed + completed_files=0 同时出现，
                # 前端进度环与文案自相矛盾（实测「完成 0/1」）。这里显式置 1。
                completed_files=1,
                message=message,
                **extra,
            )
            self._ensure_result_zip(task_id)
            if not self._store.set_status(
                task_id,
                TaskStage.COMPLETED.value,
                progress=100.0,
                total_progress=100.0,
                file_progress=100.0,
            ):
                # Cancelled while packaging: keep the cancellation terminal.
                logger.info(
                    "[task=%s] cancelled during packaging; dropping completion",
                    task_id,
                )
                return
            self._emit_event(task_id, TaskStage.COMPLETED.value, 100.0, message)
            return
        ctx = self._batch_ctx[task_id]
        # 并发批处理下 result_files 的读改写必须与 progress_map 同锁，否则
        # 两个文件同时完成时会互相丢结果。
        with ctx.lock:
            ctx.completed_files += 1
            if file_path:
                ctx.progress_map[file_path] = 100.0
            state = self._store.get_task(task_id)
            prev = list(state.result_files or []) if state else []
            used_names = {str(item.get("name") or "") for item in prev}
            unique_results: List[Dict[str, str]] = []
            name_map: Dict[str, str] = {}
            for item in result_files:
                entry = dict(item)
                original_name = str(
                    entry.get("name") or os.path.basename(entry.get("path") or "")
                )
                name = original_name
                if name in used_names:
                    stem, ext = os.path.splitext(name)
                    digest = hashlib.sha1(
                        str(entry.get("path") or name).encode("utf-8", "replace")
                    ).hexdigest()[:8]
                    name = f"{stem}-{digest}{ext}"
                entry["name"] = name
                name_map[original_name] = name
                used_names.add(name)
                unique_results.append(entry)
            upd: Dict[str, Any] = {
                "result_files": prev + unique_results,
                "file_progress": 100.0,
                "completed_files": ctx.completed_files,
                "message": f"Completed {file_path or ctx.current_file}",
            }
            if extra.get("selected_file"):
                selected = str(extra.pop("selected_file"))
                upd["selected_file"] = name_map.get(selected, selected)
            for key in (
                "diagnostic_summary",
                "quality_scores",
                "node_overview",
                "ir_snapshots",
                "gate_verdicts",
                "processor_reports",
                "toc_ir_records",
                "diagnostic_report",
                "heal_status",
                "repair_records",
                "confidence_stats",
            ):
                if extra.get(key) is not None:
                    upd[key] = extra.pop(key)
            self._store.update_task(task_id, **upd)
        self._emit_batch_progress(
            task_id, ctx, f"Completed {file_path or ctx.current_file}"
        )

    def _fail_file(
        self,
        task_id: str,
        exc: Any,
        *,
        total_files: int = 1,
        message: Optional[str] = None,
        file_path: Optional[str] = None,
    ) -> None:
        """Record a per-file failure.

        Single-file tasks transition to FAILED immediately (existing behaviour);
        batch tasks record the failure and continue with the next file.
        """
        error = str(exc)
        if total_files <= 1 or task_id not in self._batch_ctx:
            if self._store.is_cancelled(task_id):
                # Single-file task cancelled by the user: keep the terminal state
                # set by the canceller instead of overwriting it with a failure
                # report (CANCELLED -> FAILED).
                logger.info(
                    "[task=%s] cancelled; dropping late failure report", task_id
                )
                return
            if not self._store.set_status(
                task_id,
                TaskStage.FAILED.value,
                error_message=error,
                message=message or f"Error: {error}",
            ):
                logger.info(
                    "[task=%s] already terminal; dropping late failure report", task_id
                )
                return
            self._emit_event(task_id, TaskStage.FAILED.value, 100.0, f"Failed: {error}")
            return
        ctx = self._batch_ctx[task_id]
        failed_name = file_path or ctx.current_file
        with ctx.lock:
            ctx.failed_files += 1
            if failed_name:
                # 失败文件视为已消费（记 100），保证总体进度能走满。
                ctx.progress_map[failed_name] = 100.0
            state = self._store.get_task(task_id)
            failures = list(getattr(state, "file_failures", None) or [])
            failures.append({"file": failed_name, "error": error})
            self._store.update_task(
                task_id,
                failed_files=ctx.failed_files,
                file_failures=failures,
                message=f"Failed {failed_name}",
            )
        self._emit_batch_progress(task_id, ctx, f"Failed {failed_name}: {error}")

    def _build_batch_zip(self, task_id: str) -> Optional[str]:
        """Package all completed result files into a single zip.

        Used by batch tasks at finish time AND by single-file tasks
        (``_ensure_result_zip``) so the "Download All (ZIP)" button always
        serves a genuine ZIP archive, never a bare mono/dual PDF.
        """
        import tempfile
        import zipfile

        state = self._store.get_task(task_id)
        if state is None or not state.result_files:
            return None
        zip_path = os.path.join(tempfile.gettempdir(), f"pdf2zh_task_{task_id}.zip")
        try:
            written = 0
            used_arcnames: set[str] = set()
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for rf in state.result_files:
                    p = rf.get("path") or ""
                    try:
                        valid = bool(p and os.path.isfile(p) and os.path.getsize(p) > 0)
                    except OSError:
                        valid = False
                    if not valid:
                        continue
                    arcname = os.path.basename(p)
                    if arcname in used_arcnames:
                        stem, ext = os.path.splitext(arcname)
                        digest = hashlib.sha1(
                            os.path.abspath(p).encode("utf-8", "replace")
                        ).hexdigest()[:8]
                        arcname = f"{stem}-{digest}{ext}"
                    used_arcnames.add(arcname)
                    zf.write(p, arcname=arcname)
                    written += 1
            if written == 0:
                try:
                    os.unlink(zip_path)
                except OSError:
                    pass
                return None
            # 打包成功即确定下载名（前端经 /api/tasks/{id} 的
            # result_zip_name 字段读取，Content-Disposition 同步使用）。
            self._store.update_task(
                task_id, result_zip_name=result_zip_download_name(state)
            )
            return zip_path
        except Exception:
            logger.exception("Failed to build result zip for task %s", task_id)
            return None

    def _ensure_result_zip(self, task_id: str) -> Optional[str]:
        """Guarantee ``result_zip`` points at a real ZIP of the outputs.

        Builds the archive from the stored ``result_files``; if packaging
        fails, falls back to the first existing result file so the download
        button still has something to serve. Never raises.
        """
        zip_path = self._build_batch_zip(task_id)
        state = self._store.get_task(task_id)
        if state is None:
            return None
        if zip_path is None:

            def _valid_result_path(path: str) -> bool:
                try:
                    return bool(
                        path and os.path.isfile(path) and os.path.getsize(path) > 0
                    )
                except OSError:
                    return False

            zip_path = next(
                (
                    rf.get("path")
                    for rf in (state.result_files or [])
                    if _valid_result_path(rf.get("path") or "")
                ),
                "",
            )
        self._store.update_task(task_id, result_zip=zip_path)
        return zip_path

    def _sync_feature_flags(
        self, task_id: str, config: Optional[ServiceConfig] = None
    ) -> None:
        """V8.2：把 ServiceConfig.use_v4_* 同步到 v3 FeatureFlags 单例，
        并记录回退遥测（use_v4_engine=False 即 legacy 回退事件）。

        使用任务的解析后配置（引擎模式 preset 已折叠）而不是服务全局配置。
        """
        cfg = config or self.config
        try:
            from pdf2zh.v3.feature_flags import (
                FallbackTelemetry,
                get_feature_flags,
                set_feature_flags,
            )

            flags = get_feature_flags()
            flags.use_v4_engine = cfg.use_v4_engine
            flags.use_v4_translator = cfg.use_v4_translator
            flags.use_v4_layout = cfg.use_v4_layout
            flags.use_v4_repair = cfg.use_v4_repair
            flags.use_v4_gate = cfg.use_v4_gate
            flags.relink_links = cfg.relink_links
            flags.use_v4_image_engine = cfg.image_engine
            flags.use_v4_content_preservation = cfg.content_preservation
            flags.use_v4_processor_channels = cfg.processor_channels
            if hasattr(flags, "use_v4_fix_validate_loop"):
                flags.use_v4_fix_validate_loop = cfg.use_v4_fix_validate_loop
            if hasattr(flags, "max_repair_passes"):
                flags.max_repair_passes = cfg.max_repair_passes
            if not cfg.use_v4_engine:
                flags.use_v4_engine = False
                flags.use_v4_translator = flags.use_v4_translator or False
            flags.telemetry = FallbackTelemetry()
            flags.record_fallback(
                {
                    "reason": (
                        "legacy_mainline" if not cfg.use_v4_engine else "v4_enabled"
                    ),
                    "task_id": task_id,
                    "run_evaluation": cfg.run_evaluation,
                    "emit_ir": cfg.emit_ir,
                    "use_v4_gate": cfg.use_v4_gate,
                    "mode_choice": getattr(
                        self._store.get_task(task_id), "mode_choice", ""
                    )
                    or "",
                }
            )
            set_feature_flags(flags)
        except Exception:
            logger.debug("feature flag sync skipped", exc_info=True)

    def _resolve_out_dir(
        self, request: TranslationRequest, config: Optional[ServiceConfig]
    ) -> str:
        """输出目录优先级：请求级 output_dir > 服务级 config > 源文件目录。"""
        cfg = config or self.config
        custom = (getattr(request, "output_dir", "") or "").strip()
        if custom:
            return custom
        if cfg.output_dir:
            return cfg.output_dir
        return os.path.dirname(request.source_path)

    def _execute_v4(
        self,
        task_id: str,
        request: TranslationRequest,
        config: Optional[ServiceConfig] = None,
    ) -> None:
        """Execute with V4 RuntimeFacade pipeline."""
        from pdf2zh.v3.runtime import RuntimeFacade

        config = config or self.config
        total_files = self._batch_total(task_id)
        # Initialize diagnostics early to avoid NameError in error paths
        diagnostic_summary = ""
        quality_scores = {}
        diag_report: Optional[Dict[str, Any]] = None

        # V4 翻译运行时自身只会用 MockLLMProvider 占位。这里把用户选中的
        # 真实引擎接进去：否则「开启 V4 引擎」会把 "[gpt-4o] 原文" 当成译文
        # 写进文档并标记成功（审计发现的假译文路径）。
        from pdf2zh.translator import build_translator
        from pdf2zh.v3.translator import CallableLLMProvider

        _extra = request.extra_config or {}
        v4_engine = build_translator(
            request.engine,
            request.source_lang,
            request.target_lang,
            envs=dict(_extra.get("envs") or {}),
            prompt=_extra.get("prompt"),
            ignore_cache=request.ignore_cache,
        )

        def _v4_translate(_node_id: str, text: str) -> str:
            return v4_engine.translate(text)

        self._emit_event(task_id, TaskStage.PARSING.value, 10.0, "Parsing PDF...")
        rt = RuntimeFacade(
            config={
                "lang_in": request.source_lang,
                "lang_out": request.target_lang,
                "llm_provider": CallableLLMProvider(
                    v4_engine.translate, provider_name=request.engine
                ),
                "translate_fn": _v4_translate,
            }
        )
        rt.load(request.source_path)
        if self._store.is_cancelled(task_id):
            return
        self._emit_event(task_id, TaskStage.ANALYZING.value, 30.0, "Analyzing...")
        rt.analyze()
        node_overview = self._collect_node_overview(rt)
        if node_overview:
            self._store.update_task(task_id, node_overview=node_overview)
        # V1.24：页数已知 -> 重排阶段权重（页数越多翻译占比越高）
        self._update_aggregator_weights(task_id, node_overview or {})
        self._emit_event(task_id, TaskStage.PLANNING.value, 40.0, "Planning...")
        rt.plan()
        if self._store.is_cancelled(task_id):
            return
        self._emit_event(task_id, TaskStage.TRANSLATING.value, 50.0, "Translating...")
        if config.use_v4_translator:
            from pdf2zh.v3.translation_runtime import TranslationRuntime

            tr = TranslationRuntime()
            if rt.plans:
                # rt.plans 是 {node_id: TranslationPlan}，合并为单 plan 后执行；
                # 不能把整个 dict 当作 TranslationPlan 传入
                # （历史 bug：'dict' object has no attribute 'node_ids'）。
                from pdf2zh.v3.planner import TranslationPlan

                plan = TranslationPlan(node_ids=list(rt.plans.keys()))
                translation_results = tr.execute(
                    rt.graph, plan, translate_fn=_v4_translate
                )
                failed_nodes = [
                    node_id
                    for node_id, result in translation_results.items()
                    if str(
                        getattr(
                            getattr(result, "status", ""),
                            "value",
                            getattr(result, "status", ""),
                        )
                    ).lower()
                    == "failed"
                ]
                if failed_nodes:
                    self._fail_file(
                        task_id,
                        f"V4 translation failed for {len(failed_nodes)} node(s): "
                        + ", ".join(failed_nodes[:5]),
                        total_files=total_files,
                    )
                    return
        else:
            rt.translate()
            session = getattr(getattr(rt, "translator", None), "session", None)
            translation_errors = dict(getattr(session, "errors", {}) or {})
            if translation_errors:
                self._fail_file(
                    task_id,
                    f"V4 translation failed for {len(translation_errors)} node(s): "
                    + "; ".join(
                        str(item) for item in list(translation_errors.values())[:3]
                    ),
                    total_files=total_files,
                )
                return
        if self._store.is_cancelled(task_id):
            return
        self._emit_event(task_id, TaskStage.LAYOUTING.value, 70.0, "Laying out...")
        rt.layout()
        if self._store.is_cancelled(task_id):
            return
        self._emit_event(task_id, TaskStage.RENDERING.value, 85.0, "Rendering...")
        output = rt.pipeline(request.source_path)
        if not output:
            self._fail_file(
                task_id,
                "V4 pipeline produced no output",
                total_files=total_files,
            )
            return

        self._emit_event(task_id, TaskStage.EVALUATING.value, 95.0, "Evaluating...")
        # -- V4 Diagnostic Data Collection --
        diagnostic_summary = ""
        quality_scores = {}
        try:
            from pdf2zh.v3.evaluator import QualityEvaluator

            ev = QualityEvaluator()
            report = ev.evaluate(rt.graph)
            if isinstance(report, dict) and isinstance(report.get("scores"), dict):
                quality_scores = {
                    k: float(v)
                    for k, v in report["scores"].items()
                    if isinstance(v, (int, float))
                }
                issues = []
                for cat, sc in quality_scores.items():
                    issues.append(str(cat) + ": " + str(int(sc)) + "/100")
                col = quality_scores.get("collision_score", 100)
                if col < 90:
                    issues.append("Overlap")
                ts = quality_scores.get("translation_score", 100)
                if ts < 80:
                    issues.append("Low quality")
                diagnostic_summary = (
                    " | ".join(issues) if issues else "All checks passed"
                )
            diag_src = getattr(ev, "_diagnostic", None)
            if diag_src is not None and hasattr(diag_src, "to_dict"):
                try:
                    drill = diag_src.to_dict()
                    if drill and drill.get("total"):
                        diag_report = drill
                except Exception:
                    diag_report = None
        except Exception:
            diagnostic_summary = "Diagnostics unavailable"

        out_dir = self._resolve_out_dir(request, config)
        basename = os.path.splitext(os.path.basename(request.source_path))[0]
        os.makedirs(out_dir, exist_ok=True)
        result_path = os.path.join(out_dir, f"{basename}-translated.pdf")
        if output:
            with open(result_path, "wb") as f:
                f.write(output)
            # V4 的 PDFRenderer 目前吐的是纯文本桩（``%PDF-page num=...``，
            # 无 xref/trailer/%%EOF）—— 以 .pdf 命名能通过 isfile+size 检查，
            # 但任何阅读器都打不开。这里明确记录，避免它被当成正常产物交付。
            if not ensure_readable(result_path, label=f"[task={task_id}] V4 output"):
                logger.error(
                    "[task=%s] V4 output %s is not a loadable PDF (the V4 "
                    "PDFRenderer still emits a plain-text stub); it is kept on "
                    "disk but will not open in a reader",
                    task_id,
                    result_path,
                )
                self._emit_event(
                    task_id,
                    TaskStage.DONE.value,
                    100.0,
                    f"注意：V4 产物不是有效 PDF，无法在阅读器中打开（{basename}-translated.pdf）",
                )

        result_files = [{"name": f"{basename}-translated.pdf", "path": result_path}]
        # Preserve diagnostic data from evaluator (set above); fallback messages if empty
        try:
            diagnostic_summary
        except NameError:
            diagnostic_summary = ""
        if not diagnostic_summary:
            diagnostic_summary = "Completed via V4 pipeline"
        try:
            quality_scores
        except NameError:
            quality_scores = {}

        self._complete_file(
            task_id,
            result_files,
            total_files=total_files,
            selected_file=result_files[0]["name"],
            diagnostic_summary=diagnostic_summary,
            quality_scores=quality_scores,
            node_overview=node_overview or None,
            diagnostic_report=diag_report,
            preview_path=result_path if os.path.exists(result_path) else "",
            message="Completed (V4)",
        )

    def _collect_node_overview(self, rt) -> Optional[Dict[str, int]]:
        """Extract the document node overview from a V4 runtime graph.

        Pure side-channel: any failure falls back to ``None`` (the UI then
        renders the idle overview). Never raises.
        """
        try:
            graph = getattr(rt, "graph", None)
            if graph is None:
                return None
            pages = 0
            counts: Dict[str, int] = {
                "paragraphs": 0,
                "headings": 0,
                "figures": 0,
                "formulas": 0,
            }
            for node in getattr(graph, "nodes", None) or ():
                kind = str(getattr(node, "kind", "") or "").lower()
                ntype = str(getattr(node, "type", "") or "").lower()
                tag = f"{kind}:{ntype}"
                if not pages and ("doc" in tag or "page" in tag):
                    pages += 1
                if "paragraph" in tag:
                    counts["paragraphs"] += 1
                elif "heading" in tag or "title" in tag:
                    counts["headings"] += 1
                elif "figure" in tag or "image" in tag or "table" in tag:
                    counts["figures"] += 1
                elif "formula" in tag or "equation" in tag:
                    counts["formulas"] += 1
            if pages:
                counts["pages"] = pages
            if any(v for k, v in counts.items() if k != "pages"):
                return counts
            return None
        except Exception:
            return None

    def _execute_legacy(
        self,
        task_id: str,
        request: TranslationRequest,
        config: Optional[ServiceConfig] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Execute with Legacy translate_stream pipeline."""
        from pdf2zh.high_level import translate_stream
        from pdf2zh.doclayout import (  # noqa: PLC0415
            ModelInstance,
            OnnxModel,
            is_cpu_degraded,
            release_model_instance,
            try_rearm_gpu,
        )

        config = config or self.config
        total_files = self._batch_total(task_id)

        extra_config = dict(request.extra_config or {})
        extra_config.pop("mode_choice", None)
        reserved_extra = {
            "stream",
            "pages",
            "lang_in",
            "lang_out",
            "service",
            "thread",
            "vfont",
            "vchar",
            "callback",
            "cancellation_event",
            "model",
            "emit_ir",
            "relayout_gate",
            "v3_output",
            "relink_links",
            "image_engine",
            "content_preservation",
            "emit_preservation",
            "processor_channels",
            "progress_cb",
            "parse_engine",
            "ingest_backend",
            "jina_model",
            "jina_revision",
            "jina_prompt",
            "jina_device",
            "jina_dpi",
            "jina_max_pixels",
            "jina_max_new_tokens",
            "jina_timeout",
            "jina_cache_dir",
            "jina_min_coverage",
            "jina_offline",
        }
        conflicts = sorted(reserved_extra.intersection(extra_config))
        if conflicts:
            raise ValueError(
                "extra_config cannot override runtime parameters: "
                + ", ".join(conflicts)
            )

        # Ensure layout model is loaded before translation
        if is_cpu_degraded():
            rearmed = try_rearm_gpu()
            if rearmed:
                logger.warning(
                    "[task=%s] Process backend was CPU-degraded (previous GPU worker "
                    "crash); auto-rearming GPU for this task (transient fault retry). "
                    "A second crash will keep the backend on CPU for this session.",
                    task_id,
                )
                # GPU session 在崩溃后已重置；显式回收确保重载前旧 native/GPU
                # 内存确定释放（异常路径可能有闭包仍持有 InferenceSession 引用）。
                release_model_instance()
            else:
                logger.warning(
                    "[task=%s] Process backend is CPU-degraded (previous GPU worker crash); "
                    "layout inference will run on CPU for this task. Restart the service or "
                    "re-run with --backend auto (pdf2zh CLI) to retry GPU.",
                    task_id,
                )
                self._emit_notice(
                    task_id,
                    "warning",
                    "Process backend is CPU-degraded",
                    "A previous GPU-backed parallel worker crash degraded layout inference "
                    "to CPU for this task.",
                    "Restart the service or re-run with --backend auto to retry GPU.",
                )
        if ModelInstance.value is None:
            try:
                ModelInstance.value = OnnxModel.load_available()
            except Exception as e:
                logger.error("Failed to load doclayout model: %s", e)
                raise

        # Initialize diagnostics early to avoid NameError in error paths
        diagnostic_summary = ""
        quality_scores = {}

        self._emit_event(task_id, TaskStage.PARSING.value, 10.0, "Parsing (Legacy)...")
        with open(request.source_path, "rb") as f:
            file_bytes = f.read()
        if self._store.is_cancelled(task_id):
            return
        # V1.24：按页数预置阶段权重（翻译占比随页数上调）
        self._prime_legacy_weights(task_id, request.source_path)
        self._emit_event(task_id, TaskStage.TRANSLATING.value, 50.0, "Translating...")
        logger.info("[task=%s] Translation phase starting...", task_id)
        # V8.3/V8.4: 主链路 IR 产出 + 写回前门控（side-channel）
        v3_output: Dict[str, Any] = {}

        # 并行进度回调：translate_stream 按已完成的页面分块回报（0-100），
        # 映射到翻译窗口 30→70（阶段权重 translating=[40,70]；经聚合器
        # 按权重折算 + 指数平滑后推给 UI），避免并行下进度条跳变。
        def _progress_cb(pct: float, msg: str) -> None:
            if self._pause_guard(task_id):
                return
            self._emit_smooth(
                task_id,
                TaskStage.TRANSLATING.value,
                30.0 + max(0.0, min(100.0, float(pct))) * 0.40,
                msg,
            )

        try:
            mode = (request.extra_config or {}).get("mode_choice") or "auto"
            doc_dual, doc_mono = translate_stream(
                file_bytes,
                pages=_parse_page_range_to_indices(request.page_range),
                lang_in=request.source_lang,
                lang_out=request.target_lang,
                service=request.engine,
                vfont=request.vfont,
                vchar=request.vchar,
                thread=request.threads,
                skip_subset_fonts=request.skip_subset_fonts,
                ignore_cache=request.ignore_cache,
                model=ModelInstance.value,
                cancellation_event=cancel_event,
                emit_ir=config.emit_ir,
                relayout_gate=(self._make_gate if config.use_v4_gate else None),
                v3_output=v3_output,
                relink_links=config.relink_links,
                image_engine=config.image_engine,
                content_preservation=config.content_preservation,
                emit_preservation=config.emit_preservation,
                processor_channels=config.processor_channels,
                progress_cb=_progress_cb,
                **legacy_mode_kwargs(mode),
                **extra_config,
            )
        except KeyboardInterrupt:
            # V3-4：Ctrl+C 中断 —— 绝不当作“翻译失败”（不写 FAILED 终态），
            # 传播给 _execute_task 统一按“用户取消”落终态。
            raise
        except Exception as tx_exc:
            if self._store.is_cancelled(task_id):
                # User cancel: the pipeline raised CancelledError (or similar);
                # keep the terminal state already set.
                logger.info(
                    "[task=%s] cancelled during translation; aborting pipeline",
                    task_id,
                )
                return
            logger.error(
                "[task=%s] translate_stream failed: %s", task_id, tx_exc, exc_info=True
            )
            # 失败后回收进程级版面模型单例：串行/降级回填会复用该会话，若其
            # 因本次失败进入不可用状态，不回收会让同批次或后续任务复用损坏
            # 会话，表现为「某文件出错后后续文件都不再翻译」。
            self._reset_shared_layout_model()
            self._fail_file(task_id, tx_exc, total_files=total_files)
            return
        if self._store.is_cancelled(task_id):
            return
        translation_errors = v3_output.get("translation_errors") or {}
        if translation_errors.get("count"):
            samples = "; ".join(
                str(item) for item in translation_errors.get("samples", [])[:3]
            )
            self._fail_file(
                task_id,
                f"legacy translation failed for {translation_errors['count']} segment(s)"
                + (f": {samples}" if samples else ""),
                total_files=total_files,
            )
            return
        logger.info("[task=%s] translate_stream complete, merging output...", task_id)
        self._emit_event(task_id, TaskStage.RENDERING.value, 80.0, "Merging pages...")
        if not doc_mono or not doc_dual:
            logger.error("Page merging failed: translate_stream returned empty output")
            self._fail_file(
                task_id,
                "translate_stream returned empty output",
                total_files=total_files,
            )
            return
        self._emit_event(
            task_id, TaskStage.RENDERING.value, 82.0, "Subsetting fonts..."
        )
        # Track merge progress: subset_fonts + write can take minutes for large PDFs.
        # translate_stream handles the merge internally; we poll with short sleeps
        # to allow the UI to receive periodic progress updates.
        self._emit_event(
            task_id, TaskStage.RENDERING.value, 85.0, "Writing output files..."
        )
        out_dir = self._resolve_out_dir(request, config)
        basename = os.path.splitext(os.path.basename(request.source_path))[0]
        os.makedirs(out_dir, exist_ok=True)
        logger.info(
            "[task=%s] Merge OK: mono=%d bytes, dual=%d bytes",
            task_id,
            len(doc_mono),
            len(doc_dual),
        )

        mono_path = os.path.join(out_dir, f"{basename}-mono.pdf")
        dual_path = os.path.join(out_dir, f"{basename}-dual.pdf")
        logger.info(
            "[task=%s] Writing mono (%d bytes) and dual (%d bytes)...",
            task_id,
            len(doc_mono),
            len(doc_dual),
        )
        import sys as _sys_write

        _sys_write.stdout.flush()
        with open(mono_path, "wb") as f:
            f.write(doc_mono)
        with open(dual_path, "wb") as f:
            f.write(doc_dual)
        logger.info("[task=%s] Output file write complete.", task_id)
        # 严格阅读器闸门：legacy 链路是最重的 PDF 手术（garbage=4 +
        # insert_file + subset_fonts），落盘后必须确认 Chrome/Edge 能打开。
        ensure_readable(mono_path, label=f"[task={task_id}] mono")
        ensure_readable(dual_path, label=f"[task={task_id}] dual")
        result_files = [
            {"name": f"{basename}-mono.pdf", "path": mono_path},
            {"name": f"{basename}-dual.pdf", "path": dual_path},
        ]
        # 文档级评测（阶段九）：源 PDF vs mono 译文
        if config.run_evaluation:
            try:
                from pdf2zh.evaluate import evaluate_translation

                self._emit_event(
                    task_id, TaskStage.EVALUATING.value, 92.0, "Evaluating output..."
                )
                eval_report = evaluate_translation(
                    request.source_path,
                    mono_path,
                    target_lang=request.target_lang,
                    report_dir=config.evaluation_report_dir or None,
                    report_threshold=90.0,
                )
                quality_scores = {
                    "overall": float(eval_report.overall_score),
                    "geometry_score": float(
                        eval_report.geometry.get("geometry_score", 0)
                    ),
                    "structure_score": float(
                        eval_report.structure.get("structure_score", 0)
                    ),
                    "translation_score": float(
                        eval_report.translation.get("translation_score", 0)
                    ),
                    "rendering_score": float(
                        eval_report.rendering.get("rendering_score", 0)
                    ),
                    "collision_rate": float(
                        eval_report.rendering.get("collision_rate", 0)
                    ),
                    "overflow_rate": float(
                        eval_report.rendering.get("overflow_rate", 0)
                    ),
                    "residue_estimate": float(
                        eval_report.translation.get("residue_estimate", 0)
                    ),
                }
                diag_parts = []
                for k in (
                    "geometry_score",
                    "structure_score",
                    "translation_score",
                    "rendering_score",
                ):
                    diag_parts.append(f"{k}: {int(quality_scores[k])}/100")
                if quality_scores["collision_rate"] > 0.05:
                    diag_parts.append("Overlap")
                if quality_scores["overflow_rate"] > 0.05:
                    diag_parts.append("Overflow")
                if quality_scores["residue_estimate"] > 0.15:
                    diag_parts.append("Original residue")
                diagnostic_summary = (
                    " | ".join(diag_parts) if diag_parts else "All checks passed"
                )
                self._emit_event(
                    task_id,
                    TaskStage.EVALUATING.value,
                    98.0,
                    f"Evaluated: {eval_report.summary()}",
                )
            except Exception as ev_exc:
                logger.warning("[task=%s] evaluation failed: %s", task_id, ev_exc)
        # 确保 diagnostic_summary 和 quality_scores 至少有一个默认值
        if "diagnostic_summary" not in dir() or not diagnostic_summary:
            diagnostic_summary = "Legacy pipeline - V4 diagnostics not available"
        if "quality_scores" not in dir() or not quality_scores:
            quality_scores = {}

        # V8.3/V8.4: 收集主链路 side-channel（IR 快照 + 写回门控裁决）
        ir_snapshots = v3_output.get("ir_snapshots") or None
        gate_verdicts = v3_output.get("gate_verdicts") or None
        if gate_verdicts:
            blocked = [
                str(p)
                for p, v in gate_verdicts.items()
                if not v.get("writeback_allowed", True)
            ]
            if blocked:
                diag_extra = f"Gate {len(blocked)} page(s) blocked write-back: {','.join(blocked)}"
                diagnostic_summary = (
                    f"{diagnostic_summary} | {diag_extra}"
                    if diagnostic_summary
                    else diag_extra
                )
        # V9.0: Processor 语义通道（处理器报告 + TOC 结构化记录）回传 task state
        processor_reports = v3_output.get("processor_reports") or None
        toc_ir_records = v3_output.get("toc_ir_records") or None

        # 文档智能概况（side-channel）：优先 document_model 节点统计，退化到页数
        node_overview = self._collect_legacy_overview(v3_output, request.source_path)
        if node_overview:
            self._store.update_task(task_id, node_overview=node_overview)
        # 诊断报告 + 置信度统计 + 自愈行程（side-channel 模型，纯只读分析之外会
        # 在模型副本上运行修复闭环以产出 before/after 证据；渲染不受影响）。
        diag_report, heal_status, repair_records, confidence_stats = (
            self._collect_legacy_diagnostics(v3_output)
        )
        if diag_report and heal_status:
            errs = int(diag_report.get("errors") or 0)
            warns = int(diag_report.get("warnings") or 0)
            heal = f"Heal: {heal_status.get('before_errors', '?')}→{heal_status.get('after_errors', '?')} (runs={heal_status.get('iterations', '?')})"
            diag_extra = f"Errors={errs} Warnings={warns} {heal}"
            if diagnostic_summary and "Errors=" not in diagnostic_summary:
                diagnostic_summary = f"{diagnostic_summary} | {diag_extra}"
            elif diagnostic_summary in (
                "",
                "Legacy pipeline - V4 diagnostics not available",
            ):
                diagnostic_summary = diag_extra

        self._complete_file(
            task_id,
            result_files,
            total_files=total_files,
            selected_file=result_files[0]["name"],
            diagnostic_summary=diagnostic_summary,
            quality_scores=quality_scores,
            node_overview=node_overview or None,
            ir_snapshots=ir_snapshots,
            gate_verdicts=gate_verdicts,
            processor_reports=processor_reports,
            toc_ir_records=toc_ir_records,
            diagnostic_report=diag_report,
            heal_status=heal_status,
            repair_records=repair_records,
            confidence_stats=confidence_stats,
            preview_path=dual_path if os.path.exists(dual_path) else mono_path,
            message="Completed (Legacy)",
        )
        logger.info("[task=%s] Output files written successfully", task_id)

    @staticmethod
    def _try_auto_switch_magicpdf_for_api(
        request: TranslationRequest, files: list[str]
    ) -> str:
        """auto 模式扫描预检：扫描 PDF 时自动切换 magicpdf+OCR。

        与 CLI ``_try_auto_switch_magicpdf`` 同构，适配 API 路径：
        - 检查环境变量 ``PDF2ZH_AUTO_SWITCH_MAGICPDF=0`` 可关闭；
        - 用户显式关闭 OCR（magicpdf OCR 模式 = off）时不切换；
        - 对每个 PDF 跑 ``preflight_scan_check``，命中扫描/损坏信号且
          MinerU 可用时返回 ``"magicpdf"``，否则保持 ``"auto"``。
        """
        if os.environ.get("PDF2ZH_AUTO_SWITCH_MAGICPDF", "1") == "0":
            return "auto"
        # 只认 magicpdf 自己的开关：BabelDOC 的 ocr_mode 不再交叉接线
        # （见 _resolve_magicpdf_ocr_mode）。
        if resolve_magicpdf_ocr_mode(request) == "off":
            return "auto"
        from pdf2zh.engine_env import available_backend

        try:
            backend, ok = available_backend()
        except Exception:  # noqa: BLE001
            return "auto"
        if not ok:
            return "auto"
        from pdf2zh.scanned_detection import preflight_scan_check

        for f in files:
            if not f.lower().endswith(".pdf"):
                continue
            try:
                decision = preflight_scan_check(f)
            except Exception as exc:  # noqa: BLE001 -- 预检失败不阻断
                logger.debug("[auto-switch] preflight skipped %s: %s", f, exc)
                continue
            if decision.is_scanned:
                reasons = "; ".join(decision.reasons) or "unknown"
                logger.warning(
                    "[task] %s scanned detected (%s); auto-switching to "
                    "magicpdf with OCR",
                    f,
                    reasons,
                )
                return "magicpdf"
        return "auto"

    def _execute_magicpdf(
        self,
        task_id: str,
        request: TranslationRequest,
        config: Optional[ServiceConfig] = None,
    ) -> None:
        """MinerU/magic-pdf 解析引擎执行路径（--parse-engine magicpdf）。

        把 TranslationRequest 映射为 CLI 风格 Namespace（用 pdf2zh.parse_args
        补齐全部默认字段，保证引擎缺失时 run_magicpdf_main 的熔断降级
        ``_run_legacy_kernel`` 拿到完整字段）：解析→桥接→翻译→转储。
        进度经事件流上报；异常落 FAILED 终态。

        多文件时逐文件调用 run_magicpdf_main，单文件失败不阻断其余文件
        （与 _execute_batch 的逐文件隔离模式一致）。
        """
        from pdf2zh.magicpdf_cli import (
            EXIT_PARTIAL,
            MagicPdfDegradeError,
            run_magicpdf_main,
        )
        from pdf2zh.pdf2zh import parse_args

        files = request.resolved_files()
        total = len(files)
        if not files:
            self._fail_file(task_id, "No source file provided", total_files=0)
            return
        # 矛盾配置可观测：parse_engine=magicpdf（显式选 MinerU）与
        # mode_choice=babeldoc（显式选 BabelDOC 模式）同时生效时，magicpdf
        # 路径优先（引擎选择层级高于模式预设）。若 MinerU 不可用/解析失败，
        # 尊重模式降级到 BabelDOC 而非静默 legacy —— 否则用户「看着 BabelDOC
        # 却跑 legacy 且无逐页进度 → 直接卡死」。
        mode_babeldoc = (
            (request.extra_config or {}).get("mode_choice") or ""
        ).lower() == "babeldoc"
        if mode_babeldoc:
            logger.warning(
                "[task=%s] 解析引擎=magicpdf 与模式=BabelDOC 组合：magicpdf "
                "优先；MinerU 不可用/解析失败将按模式降级 BabelDOC",
                task_id,
            )
            self._emit_event(
                task_id,
                TaskStage.PARSING.value,
                7.0,
                "[路由] 解析引擎=magicpdf 覆盖模式=BabelDOC（magicpdf 优先）；"
                "MinerU 不可用/解析失败时将自动切换 BabelDOC 引擎",
            )
        try:
            ns = parse_args([files[0]])
        except Exception as exc:  # noqa: BLE001 -- 参数构造失败直接落失败
            logger.error("[task=%s] magicpdf args build failed: %s", task_id, exc)
            self._fail_file(task_id, f"magicpdf args error: {exc}", total_files=total)
            return
        out_dir = self._resolve_out_dir(request, config) or os.path.dirname(
            os.path.abspath(files[0])
        )
        ns.output = out_dir
        artifact_baseline = self._magicpdf_artifact_snapshot(out_dir, files[0])
        ns.backend = request.backend or "auto"
        extra = request.extra_config or {}
        # OCR 模式：magicpdf 链路自己的三态开关，与 BabelDOC 的 ocr_mode 解耦
        # （extra_config['ocr_mode'] 属 BabelDOC，见 resolve_magicpdf_ocr_mode）。
        ocr_mode_raw = resolve_magicpdf_ocr_mode(request)
        ns.magicpdf_ocr_mode = ocr_mode_raw
        ns.magicpdf_ocr = ocr_mode_raw == "on" or bool(request.magicpdf_ocr)
        # v1.1 trace 开关与目录：extra_config（前端高级选项）优先，回落到
        # ServiceConfig 默认（默认关闭 —— 开启才产出 flight-recorder trace）。
        ns.trace = bool(
            extra.get("trace_enabled", bool(getattr(config, "trace_enabled", False)))
        )
        ns.trace_dir = str(
            extra.get("trace_dir") or (getattr(config, "trace_dir", "") or "")
        ).strip()
        ns.service = request.engine or "google"
        ns.lang_in = request.source_lang or "auto"
        ns.lang_out = request.target_lang or "zh-CN"
        ns.pages = normalize_user_page_indices(request.page_range)
        ns.thread = request.threads
        ns.vfont = request.vfont or ""
        ns.vchar = request.vchar or ""
        ns.skip_subset_fonts = request.skip_subset_fonts
        ns.ignore_cache = request.ignore_cache
        ns.prompt = extra.get("prompt") or ""
        ns.mineru_vram_size = getattr(request, "mineru_vram_size", "") or ""
        ns.mineru_window_size = getattr(request, "mineru_window_size", "") or ""
        ns.mineru_parse_method = getattr(request, "mineru_parse_method", "") or ""
        ns.mineru_backend = getattr(request, "mineru_backend", "") or ""
        ingest_backend = normalize_ingest_backend(request.ingest_backend)
        ns.ingest_backend = ingest_backend
        ns.jina_model = request.jina_model
        ns.jina_revision = request.jina_revision
        ns.jina_prompt = request.jina_prompt
        ns.jina_device = request.jina_device
        ns.jina_dpi = request.jina_dpi
        ns.jina_max_pixels = request.jina_max_pixels
        ns.jina_max_new_tokens = request.jina_max_new_tokens
        ns.jina_timeout = request.jina_timeout
        ns.jina_cache_dir = request.jina_cache_dir
        ns.jina_min_coverage = request.jina_min_coverage
        ns.jina_offline = request.jina_offline
        self._emit_event(
            task_id, TaskStage.PARSING.value, 10.0, "magic-pdf/MinerU parsing..."
        )
        # 修复 #5（超长文档提示）：MinerU pipeline 本地解析约 0.5–2 秒/页且
        # 默认 CPU，数百页文档动辄十几分钟起步。解析启动前给出可操作的替代
        # 路径，避免「看起来卡死」的误判。
        long_doc_pages = 0
        try:
            import pymupdf as _fitz

            with _fitz.open(files[0]) as _doc:
                long_doc_pages = int(_doc.page_count)
        except Exception:  # noqa: BLE001 -- 页数拿不到就不提示
            long_doc_pages = 0
        if long_doc_pages >= _MINERU_LONG_DOC_PAGES:
            hint = (
                f"超长文档（{long_doc_pages} 页）：MinerU 本地解析预计需要较长时间"
                "（约 0.5–2 秒/页）；建议改用 BabelDOC 引擎，或用「页码范围」分批翻译"
            )
            logger.warning("[task=%s] %s", task_id, hint)
            self._emit_event(task_id, TaskStage.PARSING.value, 8.0, hint)

        progress_engine = (
            request.ingest_backend
            if request.ingest_backend in {BACKEND_JINA, BACKEND_MARKER}
            else "mineru"
        )

        def _forward_magicpdf_progress(
            stage: str, pct: float, msg: str, detail: Optional[Dict[str, Any]] = None
        ) -> None:
            if self._pause_guard(task_id):
                return
            self._emit_smooth(task_id, stage, pct, msg, detail=detail)
            if detail:
                try:
                    self._maybe_detail_log(
                        task_id, detail, stage, engine=progress_engine
                    )
                except Exception:  # noqa: BLE001 -- 日志失败不影响解析
                    pass

        # 多文件逐文件隔离：单文件失败不阻断其余文件（与 _execute_batch 一致）。
        if total > 1:
            self._execute_magicpdf_batch(
                task_id,
                request,
                files,
                ns,
                config,
                total,
                _forward_magicpdf_progress,
            )
            return

        # 单文件直跑
        ns.files = files
        from pdf2zh.services.engine_log_bridge import engine_task

        try:
            with engine_task(task_id, progress_engine):
                rc = run_magicpdf_main(
                    ns,
                    progress_cb=_forward_magicpdf_progress,
                    degrade_to="babeldoc" if mode_babeldoc else None,
                )
        except MagicPdfDegradeError as exc:
            # 尊重模式降级：MinerU 不可用/失败 → 按 BabelDOC 模式重路由，
            # 让用户选择的引擎真正兜底，而不是静默跑 legacy（无进度 → 假死）。
            logger.warning("[task=%s] magicpdf degrade -> babeldoc: %s", task_id, exc)
            self._emit_smooth(
                task_id,
                TaskStage.PARSING.value,
                8.0,
                f"[降级] {exc} —— 按模式（BabelDOC）切换 BabelDOC 引擎重试",
            )
            self._execute_babeldoc(task_id, request, config)
            return
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[task=%s] magicpdf engine failed: %s", task_id, exc, exc_info=True
            )
            self._fail_file(
                task_id, f"magicpdf engine failed: {exc}", total_files=total
            )
            return
        if rc not in (0, EXIT_PARTIAL):
            self._fail_file(
                task_id, f"magicpdf engine returned {rc}", total_files=total
            )
            return
        if rc == EXIT_PARTIAL:
            # 产物已渲染，仅部分块翻译失败（HTTP 429 / 超时等）。照常收集
            # 产物，只挂一条警告 —— 一次瞬时错误不该让整份文件不可用。
            logger.warning(
                "[task=%s] magicpdf 部分块翻译失败，已保留其余译文与产物",
                task_id,
            )
        self._collect_magicpdf_results(
            task_id,
            out_dir,
            total,
            source_path=files[0],
            baseline=artifact_baseline,
        )

    def _execute_magicpdf_batch(
        self,
        task_id: str,
        request: TranslationRequest,
        files: list[str],
        ns: Any,
        config: Optional[ServiceConfig],
        total: int,
        progress_cb: Any,
    ) -> None:
        """magicpdf 引擎的多文件逐文件执行：单文件失败不阻断批量。

        每个文件独立调用 run_magicpdf_main，失败时回收版面模型并记录
        文件失败，继续处理下一个文件。全部文件处理完毕后汇总结果。
        """
        from pdf2zh.magicpdf_cli import (
            EXIT_PARTIAL,
            MagicPdfDegradeError,
            run_magicpdf_main,
        )

        mode_babeldoc = (
            (request.extra_config or {}).get("mode_choice") or ""
        ).lower() == "babeldoc"
        progress_engine = (
            request.ingest_backend
            if request.ingest_backend in {BACKEND_JINA, BACKEND_MARKER}
            else "mineru"
        )

        ctx = self._batch_ctx.get(task_id)
        if ctx is None:
            ctx = _BatchContext(total_files=total)
            with self._batch_ctx_lock:
                self._batch_ctx[task_id] = ctx

        import copy

        os.makedirs(str(ns.output), exist_ok=True)
        for index, path in enumerate(files):
            if self._store.is_cancelled(task_id):
                return
            ctx.current_file = os.path.basename(path)
            self._reset_aggregator(task_id)
            self._store.update_task(
                task_id,
                status=TaskStage.PARSING.value,
                current_file_name=ctx.current_file,
                file_progress=0.0,
                total_progress=self._agg(ctx, 0.0),
                progress=self._agg(ctx, 0.0),
                message=f"Processing {ctx.current_file}",
            )
            file_output = ""
            handled_by_babeldoc = False
            try:
                file_output = tempfile.mkdtemp(
                    prefix=f"pdf2zh-{task_id}-{index:04d}-", dir=str(ns.output)
                )
                file_ns = copy.copy(ns)
                file_ns.output = file_output
                file_ns.files = [path]
                from pdf2zh.services.engine_log_bridge import engine_task

                with engine_task(task_id, progress_engine):
                    rc = run_magicpdf_main(
                        file_ns,
                        progress_cb=progress_cb,
                        degrade_to="babeldoc" if mode_babeldoc else None,
                    )
                if rc not in (0, EXIT_PARTIAL):
                    logger.warning(
                        "[task=%s] magicpdf returned %d for %s",
                        task_id,
                        rc,
                        path,
                    )
                    self._reset_shared_layout_model()
                    self._fail_file(
                        task_id,
                        f"magicpdf returned {rc}",
                        total_files=total,
                        file_path=path,
                    )
                    continue
                partial_note = ""
                if rc == EXIT_PARTIAL:
                    partial_note = " (部分块翻译失败，已保留其余译文)"
                    logger.warning(
                        "[task=%s] magicpdf 部分块翻译失败：%s",
                        task_id,
                        path,
                    )
                # 必须传 source_path：不传时 stem 为空，`matches_source`
                # 恒真，会把 file_output 里任意 `-mono.`/`-dual.` 收成本次
                # 产物（曾经因此交付过 stem 不同的陈旧文件）。
                result_files = self._magicpdf_result_entries(
                    file_output, source_path=path
                )
                if not result_files:
                    self._fail_file(
                        task_id,
                        "magicpdf engine produced no output artifacts "
                        f"(expected under {file_output}{os.sep}magicpdf); check server logs",
                        total_files=total,
                        file_path=path,
                    )
                    continue
                self._complete_file(
                    task_id,
                    result_files,
                    total_files=total,
                    file_path=path,
                    selected_file=result_files[0]["name"],
                    preview_path=result_files[0]["path"],
                    message="Completed (MagicPDF)" + partial_note,
                )
            except MagicPdfDegradeError as exc:
                logger.warning(
                    "[task=%s] file %s degrade -> babeldoc: %s",
                    task_id,
                    path,
                    exc,
                )
                self._emit_smooth(
                    task_id,
                    TaskStage.PARSING.value,
                    8.0,
                    f"[降级] {exc} —— 按模式（BabelDOC）切换 BabelDOC 引擎重试",
                )
                fallback_request = dataclasses.replace(
                    request,
                    source_path=path,
                    files=[],
                    output_dir=file_output or self._resolve_out_dir(request, config),
                )
                self._execute_babeldoc(task_id, fallback_request, config)
                handled_by_babeldoc = True
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "[task=%s] file %s failed: %s",
                    task_id,
                    path,
                    exc,
                    exc_info=True,
                )
                self._reset_shared_layout_model()
                self._fail_file(
                    task_id,
                    exc,
                    total_files=total,
                    file_path=path,
                )
            if handled_by_babeldoc:
                continue
            state = self._store.get_task(task_id)
            if (
                state is not None
                and state.status == TaskStage.FAILED.value
                and not self._file_failure_recorded(task_id, ctx)
            ):
                self._fail_file(
                    task_id,
                    state.error_message or "File failed",
                    total_files=total,
                    file_path=path,
                )

        self._finish_batch(task_id, ctx)

    def _magicpdf_result_entries(
        self,
        out_dir: str,
        source_path: Optional[str] = None,
        baseline: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> List[Dict[str, str]]:
        result_files: List[Dict[str, str]] = []
        stem = os.path.splitext(os.path.basename(source_path))[0] if source_path else ""

        def matches_source(name: str) -> bool:
            # 刻意**不做** `not stem or ...`：空 stem 时该表达式恒真，于是
            # `_execute_magicpdf_batch`（不传 source_path）会把 out_dir 里
            # 任意一个 `-mono.`/`-dual.` PDF 当成本次任务的产物交付 ——
            # 实测因此交付过两个 stem 不同的陈旧文件，且退出码 0。宁可不收，
            # 也不能收错：调用方对空产物已有明确的 FAILED 分支。
            if not stem:
                return False
            return name.startswith((f"{stem}_", f"{stem}-"))

        def add_entry(name: str, path: str) -> None:
            try:
                stat = os.stat(path)
                if not os.path.isfile(path) or stat.st_size <= 0:
                    return
                signature = (
                    int(stat.st_size),
                    int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))),
                )
            except OSError:
                return
            if (
                baseline is not None
                and baseline.get(os.path.abspath(path)) == signature
            ):
                return
            # 严格阅读器闸门：st_size > 0 不代表 Chrome/Edge 能打开。开不了会先
            # 尝试原地规范化修复，并始终交付产物（详见 pdf2zh.pdf_validity）。
            ensure_readable(path, label=f"magicpdf {name}")
            result_files.append({"name": name, "path": path})

        magic_dir = os.path.join(out_dir, "magicpdf")
        try:
            if os.path.isdir(magic_dir):
                for name in sorted(os.listdir(magic_dir)):
                    if not name.endswith(".pdf") or not matches_source(name):
                        continue
                    path = os.path.join(magic_dir, name)
                    if os.path.isfile(path):
                        add_entry(name, path)
        except OSError:
            pass
        if result_files:
            return result_files
        try:
            for name in sorted(os.listdir(out_dir)):
                low = name.lower()
                if (
                    not name.endswith(".pdf")
                    or not matches_source(name)
                    or not ("-mono." in low or "-dual." in low)
                ):
                    continue
                path = os.path.join(out_dir, name)
                if os.path.isfile(path):
                    add_entry(name, path)
        except OSError:
            pass
        return result_files

    def _magicpdf_artifact_snapshot(
        self, out_dir: str, source_path: Optional[str]
    ) -> Dict[str, Tuple[int, int]]:
        snapshot: Dict[str, Tuple[int, int]] = {}
        for entry in self._magicpdf_result_entries(out_dir, source_path=source_path):
            try:
                stat = os.stat(entry["path"])
            except OSError:
                continue
            snapshot[os.path.abspath(entry["path"])] = (
                int(stat.st_size),
                int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))),
            )
        return snapshot

    def _collect_magicpdf_results(
        self,
        task_id: str,
        out_dir: str,
        total: int,
        *,
        source_path: Optional[str] = None,
        baseline: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> None:
        """收集 magicpdf 产物（PDF 产物 + 可选 JSON 转储）并落 COMPLETE 终态。

        P1-1:JSON 转储（*_magicpdf.json / *_document.json / *_render_plan.json
        等大文件）不再列入 result_files,避免:① 前端下载列表出现巨型 JSON;
        ② artifacts 列表随之膨胀。JSON 保留在磁盘(供排查取证),仅 PDF 产物
        进入下载/预览。
        """
        result_files = self._magicpdf_result_entries(
            out_dir, source_path=source_path, baseline=baseline
        )
        if result_files and not source_path:
            # 兜底路径（无 source_path → stem 为空）现在不可能收进任何东西；
            # 若仍非空，说明 matches_source 的过滤被绕过，那是交付错文件，
            # 比空产物严重得多：显式失败并把实际收到的名字写进消息。
            logger.error(
                "[task=%s] magicpdf 产物收集在无 source_path 下返回 %s —— "
                "拒绝交付无法确认归属的文件",
                task_id,
                [f["name"] for f in result_files],
            )
            self._fail_file(
                task_id,
                "magicpdf artifact collection returned unverified files "
                f"({[f['name'] for f in result_files]}); refusing to deliver "
                "output that cannot be attributed to this task",
                total_files=total,
            )
            return
        if not result_files:
            # 空产物绝不落 COMPLETED 终态：静默的"完成但没有任何输出"会掩盖
            # 解析/回退链路的真实故障（用户不可见失败）。这里显式置 FAILED 并
            # 给出排查指引。
            self._fail_file(
                task_id,
                "magicpdf engine produced no output artifacts "
                f"(expected under {out_dir}{os.sep}magicpdf); check server logs",
                total_files=total,
            )
            return
        pdf_entry = result_files[0]
        self._complete_file(
            task_id,
            result_files,
            total_files=total,
            selected_file=pdf_entry["name"],
            preview_path=pdf_entry["path"],
            message="Completed (MagicPDF)",
        )
        logger.info("[task=%s] magicpdf engine complete", task_id)

    # ── 引擎健康熔断辅助 ───────────────────────────────────────────────────────

    def _engine_key(self, request: TranslationRequest) -> Tuple[Any, ...]:
        """Identity key for the engine-cooldown table.

        Includes the env overrides so a user switching API keys / proxies (e.g.
        a per-task env line) is not blocked by an unrelated recent failure.
        """
        envs = sorted((request.extra_config or {}).get("envs", {}).items())
        return (
            (request.engine or "google").lower(),
            request.source_lang or "auto",
            request.target_lang or "zh-CN",
            tuple(envs),
        )

    def _engine_cooldown_error(self, key: Tuple[Any, ...]) -> Optional[str]:
        """Return the cached rate-limit error while an engine is cooling down.

        ``None`` means the engine is not in cooldown (healthy or past the
        cooldown window) and a normal health-check attempt may proceed.
        """
        with self._engine_cooldown_lock:
            until = self._engine_cooldown_until.get(key, 0.0)
            if until > time.time():
                return self._engine_cooldown_error_cache.get(
                    key, "translation service is temporarily unavailable"
                )
        return None

    def _mark_engine_unavailable(self, key: Tuple[Any, ...], error: Any) -> None:
        """Enter engine cooldown after a rate-limit / CAPTCHA failure."""
        with self._engine_cooldown_lock:
            self._engine_cooldown_until[key] = time.time() + _ENGINE_COOLDOWN_SECONDS
            self._engine_cooldown_error_cache[key] = str(error)

    #: 走 LLM 提示词/生成式接口的引擎（翻译段墙钟 ≈ 段落数 ÷ qps × 单请求
    #: 延迟）：大文档 + 低 qps 时给出调高并发的可操作提示（纯日志）。
    _LLM_ENGINES = frozenset(
        {
            "openai",
            "openai-compatible",
            "azure_openai",
            "azureopenai",
            "deepseek",
            "zhipu",
            "modelscope",
            "silicon",
            "siliconflow",
            "gemini",
            "groq",
            "grok",
            "qwen",
            "aliyun",
            "aliyun-dashscope",
            "ollama",
            "xinference",
            "anythingllm",
            "dify",
            "claude",
        }
    )

    def _hint_babeldoc_qps(self, task_id: str, request: TranslationRequest) -> None:
        """大文档 + LLM 引擎 + 低 qps 的一次性提速提示（P0-4，纯日志）。"""
        try:
            name = (getattr(request, "engine", "") or "").split(":", 1)[0]
            name = name.strip().lower()
            qps = max(1, int(getattr(request, "threads", 0) or 4))
            pages = None
            source = getattr(request, "source_path", "") or ""
            if source.lower().endswith(".pdf") and os.path.exists(source):
                try:
                    import pymupdf  # noqa: PLC0415

                    with pymupdf.open(source) as doc:
                        pages = int(doc.page_count)
                except Exception:  # noqa: BLE001 -- 页数未知就跳过提示
                    return
            if (
                name in self._LLM_ENGINES
                and qps < 8
                and pages is not None
                and pages >= 60
            ):
                logger.info(
                    "[task=%s] large document (%d pages) with LLM engine %r at "
                    "qps=%d: paragraph translation dominates wall time; raise "
                    "the threads/QPS setting to speed up (free engines stay "
                    "rate-limited by their providers)",
                    task_id,
                    pages,
                    name,
                    qps,
                )
        except Exception:  # noqa: BLE001 -- 提示绝不影响任务
            logger.debug("babeldoc qps hint failed", exc_info=True)

    def _execute_babeldoc(
        self,
        task_id: str,
        request: TranslationRequest,
        config: Optional[ServiceConfig] = None,
    ) -> None:
        """Execute with the BabelDOC (YADT) layout engine (mode='babeldoc').

        Prefers the modified pdf2zh_next kernel pipeline (engine settings are
        mapped onto a ``pdf2zh_next.SettingsModel`` and driven through
        ``create_babeldoc_config`` + BabelDOC ``async_translate``). When the
        kernel is missing or the selected engine has no kernel mapping, falls
        back to the legacy ``build_translator``-wrapper pipeline. Progress
        events are forwarded through the work-graph aggregator; cancellation
        is cooperative (BabelDOC aborts at its next checkpoint).
        """
        import asyncio

        from pdf2zh.babeldoc_adapter import (
            BabeldocNotInstalledError,
            run_babeldoc_translation,
        )

        try:
            from pdf2zh.babeldoc_next_adapter import (
                BabeldocNextUnavailableError,
                run_babeldoc_next_translation,
            )
        except Exception:  # noqa: BLE001 -- next-kernel import is best effort
            BabeldocNextUnavailableError = None
            run_babeldoc_next_translation = None
        # P0 #3（RSS 泄积治理）：PDF2ZH_BABELDOC_SUBPROCESS=1 时每任务跑在
        # 一次性子进程里（进程退出归还全部原生内存）；签名/契约与进程内
        # 版本一致。默认仍走进程内路径（行为不变）。
        _next_runner = run_babeldoc_next_translation
        if run_babeldoc_next_translation is not None and os.environ.get(
            "PDF2ZH_BABELDOC_SUBPROCESS", ""
        ) in ("1", "true", "True"):
            try:
                from pdf2zh.babeldoc_next_adapter import (
                    run_babeldoc_next_translation_subprocess as _next_runner,
                )
            except Exception:  # noqa: BLE001 -- runner 缺失时保持进程内
                logger.warning(
                    "babeldoc subprocess runner unavailable; using in-process kernel"
                )

        config = config or self.config
        total_files = self._batch_total(task_id)
        engine_key = self._engine_key(request)
        cooldown_error = self._engine_cooldown_error(engine_key)
        if cooldown_error is not None:
            # 引擎正处于限流冷却期：直接快速失败，不再重复 health check。
            # 批量任务因此只失败一次（首个文件触发冷却），后续文件秒级跳过。
            logger.warning(
                "[task=%s] engine %s recently rate-limited (%s); fast-failing "
                "instead of re-running the translator health check",
                task_id,
                request.engine,
                cooldown_error,
            )
            self._fail_file(
                task_id,
                "Translation engine is temporarily unavailable "
                f"({cooldown_error}). Please retry later or switch to another "
                "translation engine / proxy.",
                total_files=total_files,
            )
            return

        self._emit_event(
            task_id, TaskStage.PARSING.value, 5.0, "BabelDOC engine starting..."
        )
        self._hint_babeldoc_qps(task_id, request)
        if self._store.is_cancelled(task_id):
            return

        extra = request.extra_config or {}
        envs = dict(extra.get("envs") or {})
        prompt = extra.get("prompt")
        ocr_mode = extra.get("ocr_mode")
        glossary_files = list(request.glossary_files or [])
        out_dir = self._resolve_out_dir(request, config)

        def _forward_progress(
            stage: str, pct: float, msg: str, detail: Optional[Dict[str, Any]] = None
        ) -> None:
            if self._pause_guard(task_id):
                return
            # _emit_smooth throttles the 0.2s BabelDOC event cadence into
            # monotone progress steps while still forwarding stage msgs;
            # detail（页级/段落级计数）随事件搭车透传到前端。
            self._emit_smooth(task_id, stage, pct, msg, detail=detail)
            if detail:
                try:
                    self._maybe_detail_log(task_id, detail, stage, engine="babeldoc")
                except Exception:  # noqa: BLE001 -- 日志失败不影响翻译
                    pass

        from pdf2zh.services.engine_log_bridge import engine_task

        try:
            result_files = None
            engine_label = "BabelDOC (pdf2zh_next kernel)"
            used_kernel = False
            if _next_runner is not None:
                try:
                    with engine_task(task_id, "babeldoc"):
                        result_files = _next_runner(
                            source_path=request.source_path,
                            lang_in=request.source_lang,
                            lang_out=request.target_lang,
                            service=request.engine,
                            pages=request.page_range or None,
                            envs=envs,
                            prompt=prompt,
                            ignore_cache=request.ignore_cache,
                            qps=request.threads or 4,
                            output_dir=out_dir,
                            progress_cb=_forward_progress,
                            cancelled_check=lambda: self._store.is_cancelled(task_id),
                            debug=bool(getattr(config, "debug", False)),
                            ocr_mode=ocr_mode,
                            glossary_files=glossary_files,
                        )
                except BabeldocNextUnavailableError as exc:
                    logger.info(
                        "[task=%s] pdf2zh_next kernel unavailable for engine "
                        "%r (%s); falling back to the legacy BabelDOC pipeline",
                        task_id,
                        request.engine,
                        exc,
                    )
                    result_files = None
                else:
                    used_kernel = result_files is not None
            if result_files is None:
                engine_label = "BabelDOC (legacy layout engine)"
                with engine_task(task_id, "babeldoc"):
                    result_files = run_babeldoc_translation(
                        source_path=request.source_path,
                        lang_in=request.source_lang,
                        lang_out=request.target_lang,
                        service=request.engine,
                        pages=request.page_range or None,
                        envs=envs,
                        prompt=prompt,
                        ignore_cache=request.ignore_cache,
                        qps=request.threads or 4,
                        output_dir=out_dir,
                        progress_cb=_forward_progress,
                        cancelled_check=lambda: self._store.is_cancelled(task_id),
                        debug=bool(getattr(config, "debug", False)),
                        ocr_mode=ocr_mode,
                        glossary_files=glossary_files,
                    )
            # 「到底跑了哪条管线」的唯一直接证据：两条路径的日志前缀不同
            # （pdf2zh_next.* vs pdf2zh.high_level），内核静默失败时只看日志很容易
            # 误判成「修复没生效」。这行放在**决策之后**打，才不会在回落场景里
            # 谎报 via kernel。
            if used_kernel:
                logger.info(
                    "[task=%s] engine %r via bundled pdf2zh_next kernel",
                    task_id,
                    request.engine,
                )
        except BabeldocNotInstalledError as exc:
            self._fail_file(task_id, exc, total_files=total_files)
            return
        except asyncio.CancelledError:
            return  # cooperative cancel already left the task in CANCELLED
        except Exception as exc:
            if self._store.is_cancelled(task_id):
                return  # user cancelled during the run; keep terminal state
            if _is_rate_limited_error(exc):
                # 确定性服务端封锁（HTTP 429 / CAPTCHA）：进入冷却期，后续
                # 文件/任务直接快速失败，不再逐文件重复 health check 刷屏。
                self._mark_engine_unavailable(engine_key, exc)
                logger.warning(
                    "[task=%s] BabelDOC engine %s rate-limited: %s",
                    task_id,
                    request.engine,
                    exc,
                )
            else:
                logger.error(
                    "[task=%s] BabelDOC failed: %s", task_id, exc, exc_info=True
                )
            self._fail_file(task_id, exc, total_files=total_files)
            return
        if self._store.is_cancelled(task_id):
            return
        if not result_files:
            self._fail_file(
                task_id,
                "BabelDOC produced no output files",
                total_files=total_files,
            )
            return
        if _next_runner is run_babeldoc_next_translation:
            # 进程内路径的 RSS 缓解（子进程模式随进程退出自动归还）：
            # babeldoc 内核任务结束后做一次全代回收，尽早释放可回收的
            # ONNX/缓存引用。无法根治泄积（见基准报告 Bug #4），根治靠
            # PDF2ZH_BABELDOC_SUBPROCESS=1。
            import gc as _gc

            _gc.collect()
        dual = next(
            (f["path"] for f in result_files if "dual" in f["name"]),
            result_files[0]["path"],
        )
        self._complete_file(
            task_id,
            result_files,
            total_files=total_files,
            selected_file=result_files[0]["name"],
            preview_path=dual if os.path.exists(dual) else result_files[0]["path"],
            diagnostic_summary=engine_label,
            message="Completed (BabelDOC)",
        )

    def _collect_legacy_overview(
        self,
        v3_output: Dict[str, Any],
        source_path: str,
    ) -> Optional[Dict[str, int]]:
        """Build the document overview for the legacy pipeline.

        Uses the V11 document model node counts when available; otherwise
        falls back to the source page count. Pure side-channel, never raises.
        """
        try:
            dm = v3_output.get("document_model")
            counts: Dict[str, int] = {}
            pages = 0
            for node in dm:
                kind = str(getattr(node, "kind", "") or "").lower()
                if "page" in kind or "doc" in kind:
                    pages += 1
                elif "paragraph" in kind:
                    counts["paragraphs"] = counts.get("paragraphs", 0) + 1
                elif "heading" in kind or "title" in kind:
                    counts["headings"] = counts.get("headings", 0) + 1
                elif "figure" in kind or "table" in kind or "image" in kind:
                    counts["figures"] = counts.get("figures", 0) + 1
                elif "formula" in kind or "equation" in kind:
                    counts["formulas"] = counts.get("formulas", 0) + 1
            if pages:
                counts["pages"] = pages
            if counts:
                return counts
            if source_path and os.path.exists(source_path):
                import pymupdf as _fitz

                with _fitz.open(source_path) as src:
                    return {"pages": src.page_count}
            return None
        except Exception:
            try:
                if source_path and os.path.exists(source_path):
                    import pymupdf as _fitz

                    with _fitz.open(source_path) as src:
                        return {"pages": src.page_count}
            except Exception:
                pass
            return None

    def _collect_legacy_diagnostics(self, v3_output: Dict[str, Any]) -> tuple:
        """Collect legacy diagnostic report, confidence stats and self-heal summary.

        Pure side-channel: reads the V11 ``document_model`` (already annotated
        with analyze_document/annotate_confidence during the mainline). When
        error-level issues exist, runs the repair engine over the model to
        derive a before/after healing record. Never raises.
        """
        E_NOT_FOUND: tuple = (None, None, None, None)
        dm = None
        if v3_output:
            for key in ("document_model", "ir_model"):
                candidate = v3_output.get(key)
                if candidate is not None:
                    dm = candidate
                    break
        if dm is None:
            return E_NOT_FOUND
        meta = getattr(dm, "metadata", None) or {}
        diag = meta.get("diagnostics")
        if not isinstance(diag, dict):
            diag = None
        conf = meta.get("confidence_stats")
        if not isinstance(conf, dict) or not conf:
            conf = None
        issues = (diag or {}).get("issues") or []
        records: List[Dict[str, Any]] = []
        for i in issues:
            if not isinstance(i, dict):
                continue
            code = str(i.get("code") or "")
            records.append(
                {
                    "code": code,
                    "node_id": str(i.get("node_id") or ""),
                    "page": int(i.get("page") or i.get("page_num") or 0),
                    "severity": str(i.get("severity") or "warning"),
                    "message": str(i.get("message") or "")[:160],
                    "action": _HEAL_ACTIONS.get(code, "人工复核"),
                    "status": "applied" if code in _HEAL_ACTIONS else "manual",
                }
            )
        heal = None
        if diag and int(diag.get("errors") or 0) > 0:
            try:
                from pdf2zh.v3.diagnostics import analyze_document
                from pdf2zh.v3.repair_engine import repair_loop

                res = repair_loop(dm, max_iterations=2)
                after = analyze_document(dm).to_dict()
                heal = {
                    "ran": True,
                    "iterations": int(res.get("iterations") or 0),
                    "before_errors": int(res.get("before_errors") or 0),
                    "after_errors": int(res.get("after_errors") or 0),
                    "improved": bool(res.get("improved")),
                    "admissible": bool(not after.get("errors")),
                    "final_report": after,
                }
            except Exception as exc:  # noqa: BLE001
                heal = {"ran": False, "error": str(exc)[:200]}
        # V1.23：Layout Inspector 侧通道 —— 逐 Paragraph 排版证据（Font
        # Resolution / 对齐 / Lv2 段拆 provenance）挂到诊断报告上供 GUI 渲染。
        layout = None
        try:
            from pdf2zh.v3.document_inspector import build_layout_report

            layout = build_layout_report(dm)
        except Exception:  # noqa: BLE001
            layout = None
        if isinstance(diag, dict) and layout:
            diag = dict(diag)
            diag["layout"] = layout
        return diag, heal, (records or None), conf

    def get_queue_position(self, task_id: str) -> int:
        state = self._store.get_task(task_id)
        if state is None:
            return -1
        if state.status != TaskStage.PENDING.value:
            return 0
        return max(0, self._active_count)

    def _make_gate(
        self,
        page_width: float = 612.0,
        page_height: float = 792.0,
        margin: float = 50.0,
    ):
        """V8.4: 创建写回前重排版门控（按页面尺寸工厂）。

        阈值放宽（overlap_rate >= 5% 才触发重排）避免在真实文档上过度干预
        legacy 布局 —— 门控主要承担「写回安全护栏」：只在明显重叠时记录拦截。
        """
        from pdf2zh.v3.mainline_gate import MainlineRelayoutGate

        return MainlineRelayoutGate(
            page_width=page_width,
            page_height=page_height,
            margin=margin,
            threshold=0.05,
            max_passes=2,
        )

    # ── V1.24 ProgressAggregator 集成（Work Graph 工作量模型） ────────────────

    def _init_aggregator(self, task_id: str, alpha: float = 0.08) -> None:
        """为任务创建 ProgressAggregator（失败时静默回退 legacy 进度）。

        全量注册阶段任务（percentage 以全部阶段权重为分母，而非已见任务）；
        阶段任务按需 lazy 注册的百分比会随已注册权重膨胀，故此处预先注册。
        """
        try:
            from pdf2zh.v3.progress_aggregator import ProgressAggregator

            agg = ProgressAggregator(alpha=alpha)
            with self._stage_weights_lock:
                self._task_stage_weights[task_id] = dict(_STAGE_WEIGHTS)
            for name in _STAGE_ORDER:
                agg.add_task(f"stage:{name}", _STAGE_WEIGHTS[name], stage=name)
            with self._aggregator_lock:
                self._aggregators[task_id] = agg
        except Exception:
            logger.debug("ProgressAggregator init skipped", exc_info=True)

    def _reset_aggregator(self, task_id: str) -> None:
        """清空聚合器（批次模式：每个文件处理前调用，避免阶段进度回退）。

        批次整体进度由 ``_BatchContext`` 在事件层继续聚合，全局单调性不受影响。
        """
        with self._aggregator_lock:
            agg = self._aggregators.get(task_id)
            if agg is not None:
                agg.reset()
            self._task_stage_weights[task_id] = dict(_STAGE_WEIGHTS)

    def _update_aggregator_weights(self, task_id: str, counts: Dict[str, int]) -> None:
        """文档页数/节点数已知后重排阶段权重（页数越多翻译占比越高）。

        权重表变更时重置聚合器并按新权重重注册阶段任务 —— 已完成的阶段
        由后续事件的「隐含完成」逻辑自动补齐，进度不回退。
        纯 side-channel：聚合器不存在或计数无效时静默跳过。
        """
        with self._stage_weights_lock:
            weights = self._task_stage_weights.get(task_id)
            if weights is None:
                return
        pages = int(counts.get("pages") or 0)
        if pages <= 0:
            return
        w = dict(weights)
        w["translating"] = min(60.0, max(20.0, 10.0 + pages * 1.0))
        w["layouting"] = min(25.0, max(10.0, 5.0 + pages * 0.3))
        w["rendering"] = min(20.0, max(6.0, 3.0 + pages * 0.2))
        total = sum(w.values())
        if total > 0:
            w = {k: v / total * 100.0 for k, v in w.items()}
        with self._stage_weights_lock:
            self._task_stage_weights[task_id] = w
        with self._aggregator_lock:
            agg = self._aggregators.get(task_id)
            if agg is not None:
                agg.reset()
                for name in _STAGE_ORDER:
                    agg.add_task(f"stage:{name}", w.get(name, 0.0), stage=name)

    def _prime_legacy_weights(self, task_id: str, source_path: str) -> None:
        """legacy 路径：翻译前用页数预置阶段权重（fitz 快速只读页数）。"""
        if task_id not in self._aggregators or not source_path:
            return
        try:
            import pymupdf as _fitz

            with _fitz.open(source_path) as src:
                self._update_aggregator_weights(task_id, {"pages": int(src.page_count)})
        except Exception:
            pass

    def _stage_bounds(self, task_id: str) -> Dict[str, Tuple[float, float]]:
        """当前任务的阶段累计区间（按权重表计算）。"""
        with self._stage_weights_lock:
            weights = self._task_stage_weights.get(task_id, _STAGE_WEIGHTS)
        bounds: Dict[str, Tuple[float, float]] = {}
        cum = 0.0
        for name in _STAGE_ORDER:
            w = weights.get(name, 0.0)
            bounds[name] = (cum, cum + w)
            cum += w
        return bounds

    def _map_stage_progress(self, task_id: str, stage: str, progress: float):
        """把绝对百分比映射到工作量模型：阶段权重 × 阶段内完成度。

        - 阶段任务按需注册（ensure_task：权重只在该任务首次出现时生效）；
        - 事件进度达到阶段区间终点 -> finish（权重全额入账）；
        - 否则作为 Running 的局部进度（Partial Progress）按权重折算；
        - 返回 (weighted_progress, eta)：weighted 已过指数平滑，eta 按
          已完工权重速率外推（0 = 无法估计）。
        """
        from pdf2zh.v3.progress_aggregator import ProgressAggregator  # noqa: F401

        with self._aggregator_lock:
            agg = self._aggregators.get(task_id)
        if agg is None:
            return float(progress), 0.0
        terminal = stage in (
            TaskStage.COMPLETED.value,
            TaskStage.FAILED.value,
            TaskStage.CANCELLED.value,
        )
        if terminal:
            if stage == TaskStage.COMPLETED.value:
                return 100.0, 0.0
            return float(progress), 0.0
        task_key = f"stage:{stage}"
        weights = self._task_stage_weights.get(task_id, _STAGE_WEIGHTS)
        agg.ensure_task(task_key, weights.get(stage, 0.0), stage=stage)
        bounds = self._stage_bounds(task_id)
        start, end = bounds.get(stage, (0.0, 100.0))
        p = max(0.0, min(100.0, float(progress)))
        # 事件乱序/跳阶时进度不塌方（第一原则：进度来自 Work Graph，不是事件
        # 顺序）：凡区间终点已 ≤ p 的阶段，一律视为已隐含完成。
        for name, (s, e) in bounds.items():
            if name == stage or e > p + 1e-9:
                continue
            agg.ensure_task(f"stage:{name}", weights.get(name, 0.0), stage=name)
            agg.finish(f"stage:{name}")
        if p >= end:
            agg.finish(task_key)
        else:
            weight = max(end - start, 1e-9)
            frac = min(max((p - start) / weight, 0.0), 1.0)
            agg.update_partial(task_key, frac * 100.0)
        state = agg.get_state()
        return state.percentage, state.eta

    def _emit_smooth(
        self,
        task_id: str,
        stage: str,
        progress: float,
        message: str = "",
        min_delta: Optional[float] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit a progress event that is throttled and monotonically non-decreasing.

        Parallel pipelines report fine-grained progress (per completed chunk);
        raw emissions would flood the EventBus (each one wakes the browser via
        SSE). This folds them into smooth, never-backward steps so the UI
        progress bar conforms to the parallel-aggregation standard.

        Monotonicity is enforced on the *visible* value: in batch mode the
        per-file progress is aggregated first, so the clamp never goes
        backwards across files.

        ``detail``（可选）是引擎上报的细粒度计数（页/段落级），随本次发射
        的事件搭车写入事件与 store 快照——不单独产生事件，不参与节流判定。
        """
        raw = max(0.0, min(100.0, float(progress)))
        terminal = stage in (
            TaskStage.COMPLETED.value,
            TaskStage.FAILED.value,
            TaskStage.CANCELLED.value,
        )
        # 批量任务总体进度被文件数稀释：默认 1% 阈值会让多文件场景长时间
        # 无更新。按文件数自适应阈值，保证每个文件 1% 的进展都能刷新 UI，
        # 单文件场景仍保持 1% 的原有节流语义。
        if min_delta is None:
            _batch = self._batch_ctx.get(task_id)
            _total = getattr(_batch, "total_files", 1) or 1
            min_delta = max(0.1, 1.0 / max(1, int(_total)))
        slot_task, slot_path = self._slot_active()
        if slot_task == task_id and slot_path and not terminal:
            # 并发批处理：按文件槽位把原始百分比记入 progress_map，总体进度
            # 走线性聚合，绕过假设「单活动文件」的 stage 权重聚合器。
            batch = self._batch_ctx.get(task_id)
            if batch is not None:
                with batch.lock:
                    prev_file = batch.progress_map.get(slot_path, 0.0)
                    batch.progress_map[slot_path] = max(prev_file, raw)
                    overall = min(
                        100.0,
                        sum(batch.progress_map.values()) / max(1, batch.total_files),
                    )
                with self._progress_lock:
                    prev = self._last_progress.get(task_id, -1.0)
                    if overall < prev:
                        if message:
                            self._store.update_task(task_id, message=message)
                        return
                    if prev < 0 or overall - prev >= min_delta:
                        self._last_progress[task_id] = overall
                        state_now = self._store.get_task(task_id)
                        eta_now = (
                            float(getattr(state_now, "eta", 0.0) or 0.0)
                            if state_now
                            else 0.0
                        )
                        event = TaskProgressEvent(
                            task_id=task_id,
                            stage=stage,
                            progress=overall,
                            message=message,
                            eta=eta_now,
                            detail=detail,
                        )
                        self._store.add_event(task_id, event)
                        upd: Dict[str, Any] = dict(
                            stage=stage,
                            progress=overall,
                            total_progress=overall,
                            eta=eta_now,
                            message=message,
                            current_file_name=os.path.basename(slot_path),
                        )
                        if detail is not None:
                            upd["stage_detail"] = detail
                        self._store.update_task(task_id, **upd)
                        self._notify_event_listeners(event)
                return
        batch = self._batch_ctx.get(task_id)
        visible = raw
        if batch is not None and not terminal:
            visible = self._agg(batch, raw)
        with self._progress_lock:
            prev = self._last_progress.get(task_id, -1.0)
            if visible < prev:
                # 进度不允许倒退（前端进度条单调），但消息必须透传：
                # 否则降级通知/阶段说明等低进度或同进度消息会被直接丢弃，
                # 前端停留在旧进度上以为任务卡死 —— 前后端数据断层。
                if message:
                    self._emit_message_event(task_id, stage, message)
                return
            if prev < 0 or terminal or visible - prev >= min_delta:
                self._last_progress[task_id] = visible
                self._emit_event(task_id, stage, raw, message, detail=detail)

    def _emit_message_event(self, task_id: str, stage: str, message: str) -> None:
        """仅透传消息的进度事件：进度沿用当前已入账值，不倒退、不重映射。

        用于进度被 ``_emit_smooth`` 钳制（前进度 > 新进度）但内容仍需
        到达前端的场景（并行降级、阶段切换说明等）。事件携带当前
        store 里的 progress/stage/eta，前端进度条保持单调，消息正常渲染。
        """
        state = self._store.get_task(task_id)
        current = float(self._last_progress.get(task_id, -1.0))
        if current < 0:
            current = float(getattr(state, "progress", 0.0) or 0.0)
        cur_stage = getattr(state, "stage", "") or stage
        cur_eta = float(getattr(state, "eta", 0.0) or 0.0)
        event = TaskProgressEvent(
            task_id=task_id,
            stage=cur_stage,
            progress=current,
            message=message,
            eta=cur_eta,
        )
        self._store.add_event(task_id, event)
        self._store.update_task(task_id, message=message)
        self._notify_event_listeners(event)

    def _emit_log(
        self,
        task_id: str,
        message: str,
        *,
        level: str = "info",
        engine: str = "",
        kind: str = "system",
    ) -> None:
        """Task log line (``TaskLogEvent``) — non-progress channel.

        Not throttled by progress semantics and never mapped through stage
        weights; fed by engine-log forwarding (kind=engine), structured
        fine-grained counts (kind=detail) and service messages (kind=system).
        Guards: consecutive identical lines collapse; per-task cap drops
        further info/debug lines once the buffer is full.
        """
        message = (message or "").strip()
        if not message:
            return
        level = (level or "info").lower()
        if level not in ("debug", "info", "warning", "error"):
            level = "info"
        key = (task_id, engine, kind, message)
        with self._log_lock:
            if self._log_last.get(task_id) == key:
                return
            self._log_last[task_id] = key
            count = self._log_lines.get(task_id, 0)
            if count >= 1500 and level in ("debug", "info"):
                return
            self._log_lines[task_id] = count + 1
        event = TaskLogEvent(
            task_id=task_id,
            level=level,
            engine=engine,
            kind=kind,
            message=message,
        )
        self._store.add_event(task_id, event)
        self._notify_event_listeners(event)

    def _forward_engine_log(
        self, task_id: str, level: str, engine: str, message: str
    ) -> None:
        """Engine-log bridge sink: engine logger lines → task log stream."""
        state = self._store.get_task(task_id)
        if state is None:
            return
        if state.status in (
            TaskStage.COMPLETED.value,
            TaskStage.FAILED.value,
            TaskStage.CANCELLED.value,
        ):
            return
        self._emit_log(task_id, message, level=level, engine=engine, kind="engine")

    def _maybe_detail_log(
        self,
        task_id: str,
        detail: Optional[Dict[str, Any]],
        stage: str = "",
        engine: str = "",
    ) -> None:
        """Surface structured fine-grained counts as readable log lines.

        Samples ~100 evenly spaced milestones (start included) so a 1,200-page
        document produces readable progress without flooding the log panel.
        """
        if not detail:
            return
        try:
            total = int(detail.get("total") or 0)
            current = int(detail.get("current") or 0)
        except (TypeError, ValueError):
            return
        if total <= 0 or current <= 0:
            return
        step = max(
            1, (total + 99) // 100
        )  # ceil(total/100): ~100 evenly spaced milestones
        if current < total and current % step != 0 and current > 3:
            return
        unit = str(detail.get("unit") or "item")
        raw_stage = str(detail.get("raw_stage") or stage or "progress")
        engine = engine or str(detail.get("engine") or "")
        self._emit_log(
            task_id,
            f"{raw_stage}: {current}/{total} {unit}",
            level="info",
            engine=engine,
            kind="detail",
        )

    def _emit_event(
        self,
        task_id: str,
        stage: str,
        progress: float,
        message: str = "",
        node_count: int = 0,
        diag_count: int = 0,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        # V1.24：真实任务走 ProgressAggregator —— 绝对百分比先映射到
        # 「阶段权重 × 阶段内完成度」的工作量模型，再经指数平滑输出。
        eta = 0.0
        if task_id in self._aggregators:
            progress, eta = self._map_stage_progress(task_id, stage, progress)
        batch = self._batch_ctx.get(task_id)
        file_progress = progress
        # In batch mode, ``progress`` is the per-file progress; fold it into
        # the overall task progress. Terminal stages bypass aggregation.
        if batch is not None and stage not in (
            TaskStage.COMPLETED.value,
            TaskStage.FAILED.value,
            TaskStage.CANCELLED.value,
        ):
            progress = self._agg(batch, progress)
        event = TaskProgressEvent(
            task_id=task_id,
            stage=stage,
            progress=progress,
            current_node_count=node_count,
            diagnostics_count=diag_count,
            message=message,
            eta=eta,
            detail=detail,
        )
        if detail is not None:
            # 细粒度快照随事件持久化：轮询/重连恢复「第几页」级显示。
            self._store.update_task(task_id, stage_detail=detail)
        if batch is not None:
            self._store.update_task(
                task_id,
                stage=stage,
                progress=progress,
                eta=eta,
                total_progress=progress,
                file_progress=file_progress,
                message=message,
            )
        else:
            self._store.update_task(
                task_id,
                stage=stage,
                progress=progress,
                eta=eta,
                message=message,
            )
        # 状态随事件搭车下发：前端仅靠增量 progress 帧刷新 status（初始 state
        # 快照之后不再重发），暂停/恢复必须靠此传播到 UI 的「继续」按钮。
        _cur = self._store.get_task(task_id)
        event.status = _cur.status if _cur is not None else ""
        self._store.add_event(task_id, event)
        self._notify_event_listeners(event)

    def _notify_event_listeners(self, event: TaskProgressEvent) -> None:
        """Invoke registered listeners (guarded, never raises)."""
        with self._listeners_lock:
            listeners = list(self._event_listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception("Event listener error for task %s", event.task_id)

    # ── S2 后台清扫（内存上限） ──────────────────────────

    def _sweep_stale(self, now: float) -> int:
        """S2: prune terminal tasks older than the retention window.

        Also drops the per-task aggregator / batch / weight / progress maps
        whose owner task no longer exists -- these grew unboundedly with
        every finished job in long-running service processes.
        """
        # Snapshot the ZIP paths *before* pruning, but only ever delete the
        # archives of tasks the prune actually removed: a task refreshed by a
        # concurrent update_task survives the prune, and deleting its download
        # would leave a visible task with a missing artifact.
        candidates = {
            tid: state.result_zip
            for tid in self._store.list_task_ids()
            if (state := self._store.get_task(tid)) is not None
            and state.status in TERMINAL_STATUSES
            and state.result_zip
        }
        removed_ids = self._store.prune_terminated_ids(self._retention_seconds, now)
        removed = len(removed_ids)
        for tid in removed_ids:
            path = candidates.get(tid)
            if not path:
                continue
            try:
                path_obj = Path(path)
                temp_root = Path(tempfile.gettempdir()).resolve()
                if (
                    path_obj.name.startswith("pdf2zh_task_")
                    and path_obj.resolve().parent == temp_root
                ):
                    from pdf2zh.fs_utils import remove_path_robust

                    remove_path_robust(path_obj, defer=True)
            except (OSError, ValueError):
                logger.debug("failed to clean retired result zip: %s", path)
        if removed:
            logger.info(
                "Pruned %d terminated task(s) older than %.0fs",
                removed,
                self._retention_seconds,
            )
        with self._batch_ctx_lock:
            for tid in list(self._batch_ctx):
                if self._store.get_task(tid) is None:
                    self._batch_ctx.pop(tid, None)
        with self._progress_lock:
            for tid in list(self._last_progress):
                if self._store.get_task(tid) is None:
                    self._last_progress.pop(tid, None)
        with self._aggregator_lock:
            for tid in list(self._aggregators):
                if self._store.get_task(tid) is None:
                    self._aggregators.pop(tid, None)
        with self._stage_weights_lock:
            for tid in list(self._task_stage_weights):
                if self._store.get_task(tid) is None:
                    self._task_stage_weights.pop(tid, None)
        with self._log_lock:
            for tid in list(self._log_lines):
                if self._store.get_task(tid) is None:
                    self._log_lines.pop(tid, None)
                    self._log_last.pop(tid, None)
        return removed

    def shutdown(self, wait: bool = False, timeout: float = 5.0) -> None:
        """停止后台清扫线程（进程退出/测试收尾时调用）。

        RuntimeService 的 sweeper 是 daemon 线程，不会阻塞解释器退出；但在测试、
        长期嵌入或多实例场景下，不停止它会让线程随实例生命周期泄漏。重复调用安全。
        """
        self._shutdown_event.set()
        if wait and self._sweeper.is_alive():
            self._sweeper.join(timeout=timeout)

    def _sweeper_loop(self) -> None:
        """Daemon background loop: bounded-memory cleanup of terminal tasks."""
        while not self._shutdown_event.wait(self._sweep_interval):
            # 提交层幂等去重表的收尾：任务已终态/已清理时移除指纹条目，防常驻服务
            # 长期运行后内存无限累积（同指纹在途任务才需要去重）。
            try:
                with self._submit_dedup_lock:
                    stale_keys = [
                        key
                        for key, (_, tid) in self._submit_dedup.items()
                        if not self._is_dedup_alive(tid)
                    ]
                    for key in stale_keys:
                        self._submit_dedup.pop(key, None)
                if stale_keys:
                    logger.debug(
                        "submit dedup: pruned %d fingerprint(s) of terminal tasks",
                        len(stale_keys),
                    )
            except Exception:  # noqa: BLE001 -- 清理失败不影响清扫主流程
                logger.debug("submit dedup prune failed", exc_info=True)

            try:
                self._sweep_stale(time.time())
            except Exception:  # noqa: BLE001 -- the sweeper must never die
                logger.exception("task sweeper iteration failed")

    def _is_dedup_alive(self, task_id: str) -> bool:
        """指纹对应的任务是否仍在途（未终态且仍被 store 追踪）。"""
        state = self._store.get_task(task_id)
        if state is None:
            return False
        return state.status not in (
            TaskStage.COMPLETED.value,
            TaskStage.CANCELLED.value,
            TaskStage.FAILED.value,
        )

    def _emit_notice(
        self,
        task_id: str,
        severity: str,
        title: str,
        detail: str = "",
        tip: str = "",
    ) -> None:
        """Emit a structured runtime notice (independent of the progress stream).

        Notices ride the same listener pipeline so the GUI bridge can forward
        them, but they never clamp against the monotonic progress channel (see
        the CPU-degrade case which produced a 0%-progress + message event and
        was previously swallowed by the smooth-progress guard).
        """
        event = RuntimeNoticeEvent(
            task_id=task_id,
            severity=severity,
            title=title,
            detail=detail,
            tip=tip,
            message=f"[{severity}] {title}",
        )
        self._store.add_event(task_id, event)
        self._notify_event_listeners(event)


__all__ = [
    "RuntimeService",
    "TranslationRequest",
    "TaskState",
    "TaskProgressEvent",
    "RuntimeNoticeEvent",
    "TaskStage",
    "ServiceConfig",
]
