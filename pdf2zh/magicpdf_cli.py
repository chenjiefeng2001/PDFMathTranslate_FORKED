"""Step 2.3 — ``--parse-engine magicpdf`` CLI 执行器。

在既有 CLI 的 Parse 层旁路打开 MinerU/magic-pdf 解析链路：::

    MagicPdfAdapter.parse -> MagicPdfBridge -> DocumentModel
    -> translate_document（复用 build_translator）-> render_plan

- 未安装引擎 / 解析异常 -> 自动降级回 legacy 内核（熔断，Step 3.3）；
- 产物：``{output}/magicpdf/{stem}_magicpdf.json``（解析结果）、
  ``{stem}_document.json``（DocumentModel 转储），以及（默认开启，可
  ``--no-magicpdf-render`` 关闭）经 RenderTakeover 修正渲染计划后渲染的
  译后 mono PDF ``{stem}_mono.pdf``（§12.3 渲染接管）。
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import os
import threading
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

#: 并页占比超过这个比例时，逐页隔离没有意义（整篇解析都不可信），退回整篇降级。
#: 1/50 = 2%，远低于此值，所以「只有目录折叠」这种典型场景走隔离而非降级。
_MERGED_PAGE_DEGRADE_RATIO = 0.25


class MagicPdfDegradeError(Exception):
    """magicpdf 引擎需要按模式降级（BabelDOC）而非 legacy 的信号。

    服务层在矛盾组合（``mode_choice=babeldoc`` + ``parse_engine=magicpdf``）
    下传入 ``run_magicpdf_main(..., degrade_to="babeldoc")``：MinerU 不可用
    或解析失败时不再静默降级 legacy —— 那会让用户「看着 BabelDOC 模式却跑
    legacy 且无逐页进度 → 直接卡死」。改为抛本异常，由服务层改走
    ``_execute_babeldoc`` 让用户选择的模式真正兜底。CLI 默认不传该参数，
    保持原有 legacy 降级语义。
    """


#: :func:`run_magicpdf_main` 的退出码：产物已渲染，但有块翻译失败。
#:
#: 与 ``1``（硬失败，无可用产物）区分开。部分翻译失败时 mono PDF **已经**
#: 写出（渲染在翻译之后无条件执行），此时把它当成硬失败会让
#: ``RuntimeService`` 走 ``_fail_file`` 且不收集产物 —— 用户为一次 429/超时
#: 付出「整份文件不可用」的代价。服务层收到本码应：照常收集产物、只在
#: 任务上挂一条警告。
EXIT_PARTIAL = 2


def _output_dir(parsed_args) -> str:
    out = parsed_args.output or "."
    magic_dir = os.path.join(out, "magicpdf")
    os.makedirs(magic_dir, exist_ok=True)
    return magic_dir


def _fallback_legacy(parsed_args, reason: str, progress_cb=None) -> int:
    """熔断降级：记录原因后按 legacy 内核重跑（Step 3.3）。

    打 ``_magicpdf_fallback`` 防重入标记：legacy 内核的文本层预检看到该
    标记后不再自动切回 magicpdf 引擎（本进程中 magic-pdf 已被证实不可用），
    避免 magicpdf → legacy → (auto-switch) → magicpdf 的乒乓循环。

    ``progress_cb``（可选）：降级事件显式上报。旧版降级后 legacy 在服务
    进程内默默翻译，UI 永远停在解析期最后一个百分比（任务「假死」在
    ~38%）——这里把降级事实作为进度事件透传到前端日志面板：进度不回退
    （服务层 ``_emit_smooth`` 钳制），但用户能看到引擎已切换、当前在做什么。
    """
    parsed_args._magicpdf_fallback = True
    logger.warning("[magicpdf] %s —— 自动降级回 legacy 内核重试。", reason)
    if progress_cb is not None:
        try:
            progress_cb(
                "analyzing",
                _PCT_PARSE_START,
                "[降级] {}：MinerU/magic-pdf 不可用，自动切换 legacy 内核重试"
                "（legacy 翻译期间进度不再逐页刷新）".format(reason),
            )
        except Exception:  # noqa: BLE001 -- 进度上报永不致命
            pass
    from pdf2zh.pdf2zh import _run_legacy_kernel

    return _run_legacy_kernel(parsed_args)


def _swap_reparsed_pages(results: list, reparsed: dict) -> int:
    """把重解析结果按页号换回 ``results``，返回**真正换成功**的页数。

    为什么必须按页号换而不是「按顺序替换」
    --------------------------------------
    ``results`` 是**文档序**的完整列表，而 ``reparsed`` 只含出问题的几页。按顺序
    替换会把第 7 页的内容写进第 3 页的槽位 —— 那正是并页本身的成因（页号错配），
    等于自己又制造一次。而且换不进去时那一页会落到「既没隔离、也没正确内容」的
    最坏组合，所以返回值必须被调用方用来决定它是否还算「已恢复」。
    """
    if not results or not reparsed:
        return 0
    index = {}
    for i, cur in enumerate(results):
        try:
            index.setdefault(int(cur.page_num), i)
        except (TypeError, ValueError):
            continue
    swapped = 0
    for pno, res in reparsed.items():
        slot = index.get(int(pno))
        if slot is None:
            continue
        results[slot] = res
        swapped += 1
    return swapped


def _swapped(reparsed: dict, pno: int) -> bool:
    """该页是否在重解析结果里（用于筛掉仍未恢复的页）。"""
    return int(pno) in reparsed


def _reparse_merged_pages(adapter, path: str, page_nums: List[int], ocr, lang):
    """对并页的页**单独重解析**，成功后用新结果替换旧结果。

    为什么单独重解析能解决
    ----------------------
    实测（mp2e 前 50 页）：MinerU 把**源第 7~14 页共 8 页目录**压成第 7 页的**一个**
    ``index`` 块 / 326 个 line，而该页高只有 665pt —— 327 行挤进一页，行距 2.03pt。
    也就是说它是**把多页当成一页看**的结果。单独喂一页进去就没有"多页"可并，
    这是唯一能拿回那 8 页目录的办法（隔离只能让它们不翻译）。

    为什么复用既有的切片机制
    ----------------------
    :func:`_slice_pdf_for_pages` + :func:`_remap_magicpdf_result_pages` 已经在
    ``adapter.parse`` 里做过"预切片 → 分析 → 页号还原"，而并页**正是页号错配造成的**
    —— 自己再造一套页号映射等于把同一个缺陷再写一遍。所以这里只负责：把要修的页号
    交给它，拿到**已还原为原文档页号**的结果。

    返回 ``{page_num: MagicPdfParseResult}``。任何一步失败（切片失败、重解析又并页、
    解析器缺席）都返回**空字典**——调用方随即退回隔离，绝不把没验证过的结果塞回去。
    """
    if not page_nums or adapter is None:
        return {}
    try:
        from pdf2zh.magicpdf_adapter import detect_merged_pages

        fixed: dict = {}
        # 一页一次：并页可能只影响其中一页，逐页试比整批重跑更省，
        # 而且失败时只损失那一页的隔离（其余页的隔离仍由调用方兜底）。
        for pno in sorted({int(p) for p in page_nums if p is not None}):
            try:
                sub = _adapter_parse(adapter, path, [pno], ocr, None, lang=lang)
            except Exception as exc:  # noqa: BLE001 -- 单页重解析失败不该中断
                logger.warning(
                    "[magicpdf] page %d re-parse failed (%s); keeping it isolated",
                    pno,
                    str(exc)[:120],
                )
                continue
            sub = list(sub or [])
            if not sub:
                logger.warning(
                    "[magicpdf] page %d re-parse returned nothing; keeping it isolated",
                    pno,
                )
                continue
            # 关键守卫：重解析**必须**不再触发并页检测，否则换回来的还是同一份
            # 被压扁的结果，而且页号已经错位过一次，绝不能让它再进主链路。
            still = detect_merged_pages(sub)
            if still:
                logger.warning(
                    "[magicpdf] page %d re-parse is still collapsed (%s); "
                    "keeping it isolated",
                    pno,
                    "; ".join(
                        f"{m['lines']} lines, {m['pt_per_line']}pt/line"
                        for m in still[:2]
                    ),
                )
                continue
            for res in sub:
                fixed[int(res.page_num)] = res
            logger.info(
                "[magicpdf] page %d re-parsed cleanly (%d block(s)); quarantine lifted",
                pno,
                len(sub[0].blocks or []),
            )
        return fixed
    except Exception as exc:  # noqa: BLE001 -- 诊断/补救链路，绝不阻断主流程
        logger.warning(
            "[magicpdf] per-page re-parse unavailable (%s); keeping pages isolated",
            str(exc)[:160],
        )
        return {}


def _quarantine_merged_pages(doc, page_nums: List[int]) -> int:
    """把「版面模型并页」的页标记为保留块：原文照常显示，但一个字符都不画。

    为什么不整篇降级
    ----------------
    实测（``doc/7p2_control_experiment.md``）：并页只发生在 50 页里的第 7 页，
    而整篇降级让另外 49 页放弃了 magicpdf 的排版 —— 叠印 11→16 页、越界 0→3 个
    span，含中文页虽然多了 5 页，但几何质量是**倒退**的。用整篇换一页不划算。

    做法
    ----
    给这些块的 ``translation_policy.translate`` 置 False，于是
    :func:`block_translation_unit` 走 preserve 分支（``translated = 原文``、
    ``translate = False``），而渲染器的 :func:`_is_translated_block` 与
    :func:`_erases_source_region` 都以「是否真被替换」为判据，于是：

    - 不擦白（不会凭空抹掉背景原文）；
    - 不绘制（不会叠影）；
    - 页仍然存在（渲染器的页集合含调用方声明的页尺寸，见
      ``render_plan_to_pdf`` 里 ``by_page`` 的注释），所以页数不变。

    代价是这些页**不翻译**。这是有意的取舍：给一页原文，好过给一页互相覆盖的
    译文，或者为它牺牲另外 49 页的排版。

    Returns:
        被标记的块数。
    """
    if doc is None or not page_nums:
        return 0
    wanted = {int(p) for p in page_nums}
    marked = 0
    for page in getattr(doc, "pages", None) or []:
        if int(getattr(page, "page_num", -1)) not in wanted:
            continue
        for blk in getattr(page, "blocks", None) or []:
            md = getattr(blk, "metadata", None)
            if md is None:
                continue
            pol = md.get("translation_policy")
            if not isinstance(pol, dict):
                pol = {}
            pol["translate"] = False
            md["translation_policy"] = pol
            # 同时清掉任何已回填的译文，避免渲染器拿到旧值后又画一遍
            md.pop("translated", None)
            marked += 1
    logger.warning(
        "[magicpdf] 已隔离 %d 个并页块（%d 页）：这些页保留原文，不翻译不重绘",
        marked,
        len(wanted),
    )
    return marked


def _degrade_engine(parsed_args, reason: str, progress_cb=None, degrade_to=None) -> int:
    """按降级目标路由；显式 Jina 失败时保持失败，不偷换 OCR 引擎。

    对 jina **故意不**降级到 mineru/marker：用户显式点名了 Jina OCR，静默换
    成另一个 OCR 引擎等于对用户撒谎（识别质量、速度、产物都可能不同）。代价
    是 Jina 失败即任务失败，因此可用性已在 :func:`_probe_jina_available`
    于选项校验阶段前置校验，此处只兜运行期失败。
    """
    from pdf2zh.v3.ingestion.config import BACKEND_JINA, normalize_ingest_backend

    if (
        normalize_ingest_backend(getattr(parsed_args, "ingest_backend", "auto"))
        == BACKEND_JINA
    ):
        logger.error(
            "[magicpdf] Jina OCR forced mode failed: %s "
            "（未自动切换 OCR 引擎 —— 请显式改用 --ingest-backend "
            "mineru 或 marker）",
            reason,
        )
        if progress_cb is not None:
            try:
                progress_cb(
                    "analyzing",
                    _PCT_PARSE_START,
                    f"[失败] Jina OCR：{reason}（未自动切换引擎，"
                    "可改用 --ingest-backend mineru / marker）",
                )
            except Exception:
                pass
        return 1
    if degrade_to == "babeldoc":
        if progress_cb is not None:
            try:
                progress_cb(
                    "analyzing",
                    _PCT_PARSE_START,
                    "[降级] {}：MinerU/magic-pdf 不可用，按模式（BabelDOC）"
                    "切换 BabelDOC 引擎重试".format(reason),
                )
            except Exception:  # noqa: BLE001 -- 进度上报永不致命
                pass
        raise MagicPdfDegradeError(reason)
    return _fallback_legacy(parsed_args, reason, progress_cb=progress_cb)


def _preload_torch() -> bool:
    """torch 预载（Windows DLL 加载顺序防御），返回是否导入成功。

    onnxruntime 的 CUDA/TensorRT 执行级探测会先加载 ORT 自带的 cuDNN
    DLL；之后同一进程再 ``import torch`` 时，Windows 加载器解析到已驻留
    的冲突 DLL，``cudnn_cnn64_9.dll`` 报 WinError 127。magic-pdf 1.x 全部
    子模型为 PyTorch 实现，这里在解析前先把 torch 导入 ``sys.modules``
    即可规避顺序冲突；失败不阻断（后续按既有降级路径处理）。
    """
    try:
        import torch  # noqa: F401 -- 提前驻留 sys.modules 防 DLL 冲突

        return True
    except Exception as exc:  # noqa: BLE001 -- torch 缺失/损坏交由上层降级
        logger.debug("[magicpdf] torch preload failed: %s", exc)
        return False


def _prompt_text(parsed_args) -> str | None:
    if not parsed_args.prompt:
        return None
    return (
        parsed_args.prompt.template
        if hasattr(parsed_args.prompt, "template")
        else parsed_args.prompt
    )


# ── 解析期细粒度进度（P1，doc/granular_progress_feasibility_report.md）────────
#
# 适配器的计数回调只携带结构化 detail（页计数/组件加载）；这里升格为完整的
# 进度事件 (stage, pct, msg, detail)：parsing 相位按页计数线性内插到 ~[10,55]，
# 翻译/渲染两个相位由 run_magicpdf_main 显式发粗事件。百分比单调不回退。


#: magicpdf 单文件管线在总体进度上的相位区间（粗粒度锚点）。
_PCT_PARSE_START = 10.0
_PCT_PARSE_END = 55.0
_PCT_TRANSLATE = 62.0
_PCT_RENDER = 85.0


def _make_parse_progress(progress_cb, path: str):
    """把适配器级 ``progress_cb(detail)`` 升格为完整事件回调（解析期）。"""
    if progress_cb is None:
        return None
    name = os.path.basename(path)
    state = {"pct": _PCT_PARSE_START}

    def _report(detail: dict) -> None:
        try:
            d = dict(detail)
            cur = int(d.get("current") or 0)
            tot = int(d.get("total") or 0)
            if d.get("unit") == "component" or tot <= 0:
                pct = state["pct"]
                msg = "{}: {}".format(name, d.get("component") or "preparing models...")
            else:
                frac = max(0.0, min(1.0, cur / tot))
                pct = _PCT_PARSE_START + frac * (_PCT_PARSE_END - _PCT_PARSE_START)
                msg = f"{name}: analyzing page {cur}/{tot}"
            state["pct"] = max(state["pct"], pct)
            progress_cb("analyzing", pct, msg, d)
        except Exception:  # noqa: BLE001 -- 进度上报永不致命
            pass

    return _report


def _write_dumps(
    pdf_path: str,
    results: list[Any],
    document: Any,
    magic_dir: str,
    channel: Any = None,
    fixed_plan: list[dict] | None = None,
) -> None:
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    parse_dump = os.path.join(magic_dir, f"{stem}_magicpdf.json")
    doc_dump = os.path.join(magic_dir, f"{stem}_document.json")
    # 紧凑 JSON(去 indent=2):大文档 dump 单份可达数十 MB,美化输出
    # 白白放大 30-50% 磁盘写;人工审计用 jq/编辑器格式化即可。
    with open(parse_dump, "w", encoding="utf-8") as fh:
        json.dump([r.to_dict() for r in results], fh, ensure_ascii=False)
    with open(doc_dump, "w", encoding="utf-8") as fh:
        json.dump(document.to_dict(), fh, ensure_ascii=False)
    logger.info("[magicpdf] parse dump: %s", parse_dump)
    logger.info("[magicpdf] document dump: %s", doc_dump)
    if channel is not None:
        channel_dump = os.path.join(magic_dir, f"{stem}_formula_channel.json")
        with open(channel_dump, "w", encoding="utf-8") as fh:
            fh.write(channel.to_json(indent=None))
        logger.info("[magicpdf] formula channel dump: %s", channel_dump)
    if fixed_plan:
        plan_dump = os.path.join(magic_dir, f"{stem}_render_plan.json")
        with open(plan_dump, "w", encoding="utf-8") as fh:
            json.dump(fixed_plan, fh, ensure_ascii=False)
        logger.info("[magicpdf] render plan dump: %s", plan_dump)


def _validate_jina_page_selection(pdf_path: str, pages) -> None:
    if pages is None:
        return
    from pdf2zh.v3.ingestion.config import normalize_jina_page_indices

    selected = normalize_jina_page_indices(pages)
    if selected is None:
        return
    try:
        import pymupdf
    except ImportError:
        return
    try:
        with pymupdf.open(pdf_path) as document:
            page_count = int(document.page_count)
    except Exception as exc:
        raise ValueError(f"cannot validate Jina OCR page selection: {exc}") from exc
    invalid = [page for page in selected if page < 0 or page >= page_count]
    if invalid:
        raise ValueError(
            f"Jina OCR page selection out of range for {page_count} pages: {invalid}"
        )


def _adapter_parse(adapter, path: str, pages, ocr: bool, progress_cb, lang=None):
    """防御性调用 ``adapter.parse``：旧版签名（无 progress_cb/lang 形参）兼容。

    第三方/测试代码可能 monkey-patch 或子类覆盖 ``parse`` 且不带新形参；
    按签名探测后再传 ``progress_cb``/``lang``，避免 TypeError 破坏解析主流程。
    """
    kwargs: dict = {"pages": pages, "ocr": ocr}
    if lang is not None:
        try:
            params = inspect.signature(adapter.parse).parameters
            if "lang" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["lang"] = lang
        except (TypeError, ValueError):
            pass
    if progress_cb is not None:
        try:
            params = inspect.signature(adapter.parse).parameters
            takes_cb = "progress_cb" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):  # pragma: no cover - 内置类兜底
            takes_cb = False
        if takes_cb:
            kwargs["progress_cb"] = progress_cb
    return adapter.parse(path, **kwargs)


def _write_ingest_dump(pdf_path: str, ingest_doc: Any, magic_dir: str) -> str:
    """Marker ingestion IR dump（{stem}_ingest.json）——双链路对照的原料。"""
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    out = os.path.join(magic_dir, f"{stem}_ingest.json")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(ingest_doc.to_json(indent=None))
    logger.info(
        "[magicpdf] ingest dump: %s (%d pages, %d blocks, backend=%s)",
        out,
        ingest_doc.page_count,
        ingest_doc.block_count,
        ingest_doc.source_backend,
    )
    return out


def _marker_live_available() -> bool:
    """Whether Marker can run live (presence probe).

    ``--marker-json`` 离线摄入不依赖它；live 摄入（MarkerBackend.ingest）
    在两条形态下可用：

    1. 隔离 venv（``pdf2zh-setup-marker`` 构建，自动探测或
       ``PDF2ZH_MARKER_PYTHON`` 指定）——生产路径，marker 不进主依赖树
       （pydantic 冲突不可共存）；
    2. 主进程可 ``import marker``（开发态 ``pip install -e vendor/marker``）。

    形态 2 的探测必须 import **worker 真正用到的子模块**（``marker.config.parser``
    / ``marker.models`` / ``marker.output``，见 kernel/marker_worker.py），不能只
    ``import marker``：marker 是 namespace package（``marker.__file__ is None``），
    只要目录下有文件裸 import 就会成功 —— 半安装的树也会被判为「可用」，然后
    直到 worker 子进程启动才炸，用户看到的却是「已降级/失败」这种含糊信息。
    """
    try:
        from pdf2zh.kernel.marker_env import marker_python_override

        python = marker_python_override()
        if python and os.path.exists(python):
            return True
    except Exception:  # noqa: BLE001 -- env 模块缺失按不可用处理
        pass
    for module in ("marker.config.parser", "marker.models", "marker.output"):
        try:
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 -- 缺任一模块即不可用
            logger.debug("[magicpdf] marker live probe failed at %s: %s", module, exc)
            return False
    return True


def _run_marker_ingest(
    path: str,
    marker_json,
    marker_version,
    magic_dir: str,
    progress_cb=None,
    *,
    pages=None,
    ocr=None,
):
    """Marker ingestion → ``(ingest_doc, v3 DocumentModel)``.

    Shared by 强制 marker 模式、auto 回退与 auto-no-MinerU 路径；失败抛异常
    由调用方决定熔断（强制模式）或保留 MinerU 结果（auto 回退）。

    ``pages`` / ``ocr`` 透传给 MarkerBackend（Marker 的 ``page_range`` /
    ``force_ocr``），使 Marker 路由与 MinerU 切片/OCR 语义一致。
    """
    from pdf2zh.v3.ingestion import MarkerBackend
    from pdf2zh.v3.ingestion.bridge import model_from_ingest_document

    if progress_cb is not None:
        try:
            progress_cb(
                "analyzing",
                _PCT_PARSE_START,
                f"{os.path.basename(path)}: Marker ingestion...",
            )
        except Exception:  # noqa: BLE001
            pass
    _backend = MarkerBackend(marker_version=marker_version)
    if marker_json:
        ingest_doc = _backend.ingest_json(marker_json, pdf_path=path, pages=pages)
    else:
        ingest_doc = _backend.ingest(path, pages=pages, ocr=ocr)
    doc = model_from_ingest_document(ingest_doc, default_font="")
    _write_ingest_dump(path, ingest_doc, magic_dir)
    return ingest_doc, doc


def _probe_jina_available() -> Optional[str]:
    """探测 Jina 独立运行环境是否就绪；返回 None 表示可用。

    显式 ``--ingest-backend jina`` 在 Jina 未安装时会一路跑到
    ``JinaOcrBackend._isolated_python`` 才抛
    ``JinaOcrBackendUnavailable``，而 :func:`_degrade_engine` 对 jina 刻意
    **不**换引擎（不偷换 OCR 引擎是对的），于是整个任务在解析阶段直接死掉、
    用户只看到一句 "run pdf2zh-setup-jina"。

    这里在参数校验阶段（早于任何解析/渲染）提前探测，把失败原因前置到
    「选项校验」这一步，让用户能立刻看到缺的是哪个环境。
    """
    try:
        from pdf2zh.v3.ingestion.jina_backend import JinaOcrBackend

        JinaOcrBackend()._isolated_python()
    except Exception as exc:  # noqa: BLE001 -- 探测失败只返回原因
        return str(exc) or exc.__class__.__name__
    return None


def _jina_options_from_args(parsed_args):
    from pdf2zh.v3.ingestion.config import JinaOcrOptions

    fields = {
        "jina_model": "model",
        "jina_revision": "revision",
        "jina_prompt": "prompt",
        "jina_device": "device",
        "jina_dpi": "dpi",
        "jina_max_pixels": "max_pixels",
        "jina_max_new_tokens": "max_new_tokens",
        "jina_timeout": "timeout",
        "jina_min_coverage": "min_coverage",
    }
    values = {}
    for attribute, field in fields.items():
        if hasattr(parsed_args, attribute):
            values[field] = getattr(parsed_args, attribute)
    if hasattr(parsed_args, "jina_offline"):
        values["offline"] = bool(parsed_args.jina_offline)
    cache_dir = getattr(parsed_args, "jina_cache_dir", "")
    if getattr(parsed_args, "ignore_cache", False):
        values["cache_dir"] = None
    elif cache_dir:
        values["cache_dir"] = cache_dir
    return JinaOcrOptions.from_env(**values)


def _ensure_jina_page_sizes(pdf_path: str, base_pages):
    if not base_pages:
        return []
    pages = list(base_pages) if isinstance(base_pages, (list, tuple)) else [base_pages]
    if not pages or not any(
        float(getattr(page, "width", 0.0) or 0.0) <= 0
        or float(getattr(page, "height", 0.0) or 0.0) <= 0
        for page in pages
    ):
        return pages
    try:
        from pdf2zh.v3.ingestion.adapter import read_pdf_page_sizes

        sizes = read_pdf_page_sizes(pdf_path)
    except Exception:
        return pages
    for page in pages:
        page_no = int(getattr(page, "page_num", 0))
        if page_no < 0 or page_no >= len(sizes):
            continue
        if float(getattr(page, "width", 0.0) or 0.0) <= 0:
            page.width = sizes[page_no][0]
        if float(getattr(page, "height", 0.0) or 0.0) <= 0:
            page.height = sizes[page_no][1]
    return pages


def _source_page_sizes(pdf_path: str) -> dict:
    """源 PDF 每页的 ``(width, height)``（点），用于补齐解析器缺失的页面尺寸。

    失败一律返回空 dict —— 调用方据此回落到渲染器默认尺寸，绝不让这条兜底
    路径抛错打断渲染。
    """
    try:
        from pdf2zh.v3.ingestion.adapter import read_pdf_page_sizes

        sizes = read_pdf_page_sizes(pdf_path)
    except Exception:  # noqa: BLE001 -- 兜底路径，失败即返回空
        return {}
    out = {}
    for idx, wh in enumerate(sizes or []):
        try:
            w, h = float(wh[0]), float(wh[1])
        except (TypeError, ValueError, IndexError):
            continue
        if w > 0 and h > 0:
            out[idx] = (w, h)
    return out


def _run_jina_ingest(
    path,
    base_pages,
    magic_dir,
    parsed_args,
    progress_cb=None,
    *,
    pages=None,
):
    from pdf2zh.v3.ingestion import JinaOcrBackend
    from pdf2zh.v3.ingestion.bridge import model_from_ingest_document

    if progress_cb is not None:
        try:
            progress_cb(
                "analyzing",
                _PCT_PARSE_START,
                f"{os.path.basename(path)}: Jina OCR ingestion...",
            )
        except Exception:
            pass
    base_pages = _ensure_jina_page_sizes(path, base_pages)
    backend = JinaOcrBackend(_jina_options_from_args(parsed_args))
    ingest_doc = backend.ingest(
        path,
        pages=pages,
        base_pages=base_pages,
    )
    doc = model_from_ingest_document(ingest_doc, default_font="")
    _write_ingest_dump(path, ingest_doc, magic_dir)
    return ingest_doc, doc


def run_magicpdf_main(
    parsed_args, progress_cb=None, degrade_to: str | None = None
) -> int:
    """magicpdf 解析引擎主流程（引擎不可用时自动降级）。

    ``progress_cb(stage, pct, msg, detail=None)``（可选）：解析期页级/
    组件级细粒度计数与翻译/渲染相位粗事件都经它上报；不传保持原行为。

    ``degrade_to``（可选）：降级目标。``"babeldoc"`` 时（服务层在
    ``mode_choice=babeldoc`` + ``parse_engine=magicpdf`` 矛盾组合下传入），
    MinerU 不可用/解析失败抛 :class:`MagicPdfDegradeError` 交由服务层改走
    BabelDOC；``None``（CLI 默认）保持原有 legacy 内核降级语义。
    """
    # torch 必须先于任何 onnxruntime CUDA 会话导入（DLL 加载顺序，见
    # _preload_torch docstring）；CLI 全局入口已不再无条件加载 doclayout
    # 模型，此处预载兜底覆盖 API/GUI 服务进程复用等其它进入形态。
    _preload_torch()
    from pdf2zh.magicpdf_adapter import MagicPdfAdapter
    from pdf2zh.v3.document_model import render_plan_from_model, translate_document
    from pdf2zh.v3.magicpdf_bridge import MagicPdfBridge

    # 摄入（ingestion）后端：auto（默认，mineru primary + Marker 质量门回退）、
    # mineru（既有 MinerU/magic-pdf 解析链路）或 marker（datalab-to/marker，
    # vendor/marker 子模块；JSON 离线或 live 运行）。与 v3/ingestion 计划一致：
    # Marker 只做 PDF understanding，不参与排版渲染；其 canonical IR 经
    # v3/ingestion/bridge 进同一 DocumentModel 主链路。
    from pdf2zh.v3.ingestion.config import (
        BACKEND_JINA,
        BACKEND_MARKER,
        BACKEND_MINERU,
        REQUEST_AUTO,
        normalize_ingest_backend,
    )

    ingest_backend = normalize_ingest_backend(
        getattr(parsed_args, "ingest_backend", "auto")
    )
    if ingest_backend == BACKEND_JINA:
        try:
            _jina_options_from_args(parsed_args)
        except (TypeError, ValueError) as exc:
            logger.error("[magicpdf] invalid Jina OCR options: %s", exc)
            return 1
        # 显式 jina 失败时 :func:`_degrade_engine` 不会换引擎（不偷换 OCR
        # 引擎是对的），因此可用性必须在此处前置校验，否则任务会在解析阶段
        # 才死、错误信息还埋在 worker 里。
        unavailable = _probe_jina_available()
        if unavailable is not None:
            logger.error(
                "[magicpdf] --ingest-backend jina 不可用：%s。"
                " 请先运行 `pdf2zh-setup-jina` 安装 Jina OCR 运行环境，"
                "或改用 --ingest-backend mineru / marker。",
                unavailable,
            )
            if progress_cb is not None:
                try:
                    progress_cb(
                        "analyzing",
                        _PCT_PARSE_START,
                        f"[失败] Jina OCR 环境不可用：{unavailable}；"
                        "请运行 pdf2zh-setup-jina，或改用 mineru / marker。",
                    )
                except Exception:  # noqa: BLE001 -- 进度上报永不致命
                    pass
            return 1

    marker_json = getattr(parsed_args, "marker_json", None)
    marker_version = getattr(parsed_args, "marker_version", "") or None

    # Marker 独立路由不需要 MinerU：只有 auto/mineru 才建适配器。auto 且 MinerU
    # 未安装时不再立即降级——改由每文件的 Marker 回退路径服务（见循环内
    # “adapter is None → 直接 Marker”分支）。强制 mineru 不可用才维持既有
    # 熔断降级（先于任何文件处理）。
    need_mineru = ingest_backend in (REQUEST_AUTO, BACKEND_MINERU, BACKEND_JINA)
    adapter = None
    if need_mineru:
        adapter = MagicPdfAdapter(
            device=parsed_args.backend,
            mineru_vram_size=getattr(parsed_args, "mineru_vram_size", "") or "",
            mineru_window_size=getattr(parsed_args, "mineru_window_size", "") or "",
            mineru_parse_method=(
                "ocr"
                if ingest_backend == BACKEND_JINA
                else getattr(parsed_args, "mineru_parse_method", "") or ""
            ),
            mineru_backend=getattr(parsed_args, "mineru_backend", "") or "",
        )
        # 解析前打印 magic-pdf 实际执行设备（torch CUDA 状态 + 配置 device-mode），
        # 避免"选 cuda 实际跑 cpu"的排障盲区；未走 GPU 时给出安装指引。
        try:
            from pdf2zh.magicpdf_adapter import get_magicpdf_device_status

            status = get_magicpdf_device_status(requested=parsed_args.backend)
            logger.info(
                "[magicpdf] device status: requested=%s torch=%s torch_cuda=%s "
                "device-mode=%s effective=%s mineru_venv=%s mineru_cuda=%s",
                status["requested"],
                status["torch"] or "-",
                status["torch_cuda"],
                status["device_mode"],
                status["effective"],
                status.get("mineru_venv") or "-",
                status.get("mineru_venv_torch_cuda"),
            )
            if status.get("hint"):
                logger.warning("[magicpdf] %s", status["hint"])
        except Exception as exc:  # noqa: BLE001 -- 诊断失败不阻断解析
            logger.debug("[magicpdf] device status probe skipped: %s", exc)
        if not adapter.is_available():
            adapter.close()
            adapter = None
            if ingest_backend in (BACKEND_MINERU, BACKEND_JINA):
                # 强制 mineru：不可用 → 维持既有熔断降级。
                return _degrade_engine(
                    parsed_args,
                    "magic-pdf/MinerU 未安装",
                    progress_cb=progress_cb,
                    degrade_to=degrade_to,
                )
            logger.warning(
                "[magicpdf] magic-pdf/MinerU 未安装 —— auto 摄入将回退 Marker 兜底"
            )
    else:
        logger.info(
            "[magicpdf] ingest_backend=marker：不依赖 MinerU，直接走 Marker 摄入"
        )

    files = list(parsed_args.files or [])
    if parsed_args.dir and files:
        from pdf2zh.pdf2zh import find_all_files_in_directory

        files = find_all_files_in_directory(files[0])
    if not files:
        if adapter is not None:
            adapter.close()
        logger.error("magicpdf: no input files")
        return 1

    bridge = MagicPdfBridge(default_font="")
    magic_dir = _output_dir(parsed_args)
    # magicpdf OCR 三态（auto/on/off，见 pdf2zh.pdf2zh.resolve_magicpdf_ocr_mode）：
    #   auto：预检命中扫描/损坏信号才自动开启 OCR（历史行为，默认）；
    #   on  ：强制对所有 PDF 执行 OCR；
    #   off ：用户显式关闭 OCR，预检命中也绝不强制开启。
    from pdf2zh.pdf2zh import resolve_magicpdf_ocr_mode

    ocr_mode = resolve_magicpdf_ocr_mode(parsed_args)
    prompt_text = _prompt_text(parsed_args)
    from pdf2zh.scanned_detection import preflight_scan_check

    #: 任一文件出现「无产物的硬失败」→ 退出码 1。
    any_hard_failure = False
    #: 任一文件出现「有产物但部分块未翻译」→ 退出码 :data:`EXIT_PARTIAL`。
    any_partial = False
    for path in files:
        #: 本文件是否有翻译失败 / 部分失败。**每文件重置**：批量任务里前一个
        #: 文件的翻译失败不得污染后续文件（否则后续文件即使全部成功也被
        #: 判失败）。
        translation_failed = False
        partial_translation = False
        #: 本文件是否产出了译后 PDF。**必须每文件初始化**：它只在渲染分支
        #: （``magicpdf_render`` 且有 plan）里被赋值，而收尾的退出码判定
        #: 无条件读它。配合 ``--no-magicpdf-render`` 且任一块翻译失败时，
        #: 旧代码在这里抛 ``UnboundLocalError``（前一文件的值不会泄漏，
        #: 但首个文件就读未定义名），把「部分失败」误报成崩溃。
        rendered_pdf: str | None = None
        #: 本次摄入故事（doc, end-status, fallback_from）＋决策，随后按序写入
        #: flight recorder：mineru (FAIL) → marker fallback (PASS, fallback_from)
        #: → ingest.select，audit 的 first_divergence 因此能指向 ingest。
        ingest_events: list = []
        ingest_decision = None
        # v1.1 trace 开关 + 目录：--trace 默认关闭；开启后 trace JSONL 写
        # 到 ``<trace_dir or output>/trace/``，audit 到 ``<trace_dir or output>/audit/``。
        # 关闭时 FlightRecorder(None) 为全 no-op，也不产生审计产物。
        # rec 提到循环顶：raw / parse-crash 故事也落在同一 trace —— 即便最终
        # engine 级 legacy/BabelDOC 降级，前面的 ingestion failure 痕迹也不被吞掉。
        from pdf2zh.v3.flight_recorder import FlightRecorder

        stem = os.path.splitext(os.path.basename(path))[0]
        trace_on = bool(getattr(parsed_args, "trace", False))
        trace_root = (
            (getattr(parsed_args, "trace_dir", "") or "").strip()
            or parsed_args.output
            or "."
        )
        rec = FlightRecorder(
            (
                os.path.join(trace_root, "trace", f"{stem}_events.jsonl")
                if trace_on
                else None
            ),
            book_id=stem,
        )
        # 文本层质量预检（多信号融合）：auto 模式下且用户未显式关闭 OCR 时，
        # 若预检命中扫描/损坏信号，自动开启 OCR，避免乱码被直接翻译。off
        # 模式下尊重用户选择，预检命中也不强制开启。
        if ocr_mode == "on":
            ocr = True
        elif ocr_mode == "off":
            ocr = False
        else:  # auto
            ocr = False
            try:
                decision = preflight_scan_check(path)
                if decision.is_scanned:
                    logger.warning(
                        "[magicpdf] %s 预检命中扫描/损坏信号 (%s)，自动开启 OCR",
                        path,
                        "; ".join(decision.reasons) or "unknown",
                    )
                    ocr = True
            except Exception as exc:  # noqa: BLE001 -- 预检失败不阻断解析
                logger.debug("[magicpdf] preflight skipped: %s", exc)
        #: 非 None ⇒ doc 已由解析崩溃兜底路径产出，跳过 canonical 选择。
        served_doc = None
        parse_ocr = True if ingest_backend == BACKEND_JINA else ocr
        try:
            if adapter is None:
                # Marker 独立路由（ingest_backend=marker）或 auto 且 MinerU 不可
                # 用：不创建也不调用 MinerU —— 直接把“解析不可用”作为 primary
                # 失败交给 Marker 回退路由（跳过 MinerU 的安装要求与双重解析）。
                raise RuntimeError(
                    "magic-pdf/MinerU 不可用（Marker 为强制摄入后端）"
                    if ingest_backend == BACKEND_MARKER
                    else "magic-pdf/MinerU 未安装"
                )
            if ingest_backend == BACKEND_JINA:
                _validate_jina_page_selection(path, parsed_args.pages)
            results = _adapter_parse(
                adapter,
                path,
                parsed_args.pages,
                parse_ocr,
                _make_parse_progress(progress_cb, path),
                lang=getattr(parsed_args, "lang_in", None),
            )
        except Exception as exc:  # noqa: BLE001 -- 解析崩溃
            logger.warning("[magicpdf] %s 解析失败: %s", path, exc)
            from pdf2zh.v3.ingestion import BACKEND_MARKER, BACKEND_MINERU
            from pdf2zh.v3.ingestion.base import (
                emit_ingest_run_failure,
                ingest_block_events,
            )
            from pdf2zh.v3.ingestion.selector import (
                QUALITY_FAIL,
                REASON_PRIMARY_PARSE_FAIL,
                decide,
                gate_quality,
            )

            # Marker 回退/独立路由（同一 selector 决策模型）：
            #   - ingest_backend=marker（强制）→ Marker 直接服务（reason=forced_backend）；
            #   - auto + MinerU parse crash / MinerU 不可用 → Marker 兜底
            #     （reason=mineru_parse_failed，绝不伪装成 quality failure）。
            # 失败链完整进 trace：mineru run_failure → marker run_failure → engine
            # 级 legacy/BabelDOC 降级（降级不吞掉前面的 ingestion failure）。
            marker_requested = ingest_backend == BACKEND_MARKER
            marker_candidate = marker_requested or (
                ingest_backend == REQUEST_AUTO
                and (bool(marker_json) or _marker_live_available())
            )
            if marker_candidate:
                if not marker_requested:
                    # auto 才记录 MinerU 的失败足迹；强制 Marker 从未尝试 MinerU。
                    try:
                        emit_ingest_run_failure(
                            BACKEND_MINERU,
                            f"parse failed: {exc}",
                            rec,
                            pdf_path=path,
                        )
                    except Exception:  # noqa: BLE001 -- 采集失败不阻断回退
                        pass
                try:
                    ingest_doc, doc = _run_marker_ingest(
                        path,
                        marker_json,
                        marker_version,
                        magic_dir,
                        progress_cb,
                        pages=parsed_args.pages,
                        ocr=ocr,
                    )
                    results = []
                    marker_gate = gate_quality(ingest_block_events(ingest_doc))
                    if marker_requested:
                        # 强制 Marker：没有 primary，直接以 marker 为 selected。
                        ingest_decision = decide(
                            "marker",
                            primary=BACKEND_MARKER,
                            primary_quality=marker_gate.quality,
                            primary_failed_rules=marker_gate.failed_rules,
                            fallback_available=False,
                        )
                        ingest_events.append(
                            (
                                ingest_doc,
                                (
                                    "FAIL"
                                    if marker_gate.quality == QUALITY_FAIL
                                    else "PASS"
                                ),
                                None,
                            )
                        )
                        logger.warning(
                            "[magicpdf] %s Marker 摄入服务成功: %s", path, exc
                        )
                    else:
                        # auto 回退：以 failed primary 表达（没有事件可过门），
                        # reason 随后如实覆盖为 mineru_parse_failed —— quality /
                        # failed_rules 随后被 marker run 自身的 gate 结果覆盖。
                        ingest_decision = decide(
                            "auto",
                            primary=BACKEND_MINERU,
                            primary_quality=QUALITY_FAIL,
                            fallback_available=True,
                        )
                        ingest_decision.reason = REASON_PRIMARY_PARSE_FAIL
                        ingest_decision.failed_rules = []
                        ingest_decision.quality = marker_gate.quality
                        ingest_decision.fallback_succeeded = True
                        ingest_events.append(
                            (
                                ingest_doc,
                                (
                                    "FAIL"
                                    if marker_gate.quality == QUALITY_FAIL
                                    else "PASS"
                                ),
                                BACKEND_MINERU,
                            )
                        )
                        logger.warning(
                            "[magicpdf] %s MinerU 解析失败，auto 回退 Marker "
                            "成功: %s",
                            path,
                            exc,
                        )
                    served_doc = doc
                except Exception as exc2:  # noqa: BLE001 -- Marker 也失败 → 降级
                    logger.warning(
                        "[magicpdf] %s MinerU 解析失败且 Marker 回退也失败: %s / %s",
                        path,
                        exc,
                        exc2,
                    )
                    try:
                        emit_ingest_run_failure(
                            BACKEND_MARKER,
                            f"fallback failed: {exc2}",
                            rec,
                            pdf_path=path,
                            fallback_from=(
                                BACKEND_MINERU if not marker_requested else None
                            ),
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    rec.close()
                    if adapter is not None:
                        adapter.close()
                    return _degrade_engine(
                        parsed_args,
                        f"{path} 解析失败且 Marker 摄入失败",
                        progress_cb=progress_cb,
                        degrade_to=degrade_to,
                    )
            else:
                try:
                    emit_ingest_run_failure(
                        BACKEND_MINERU, f"parse failed: {exc}", rec, pdf_path=path
                    )
                except Exception:  # noqa: BLE001
                    pass
                rec.close()
                if adapter is not None:
                    adapter.close()
                return _degrade_engine(
                    parsed_args,
                    f"{path} 解析失败",
                    progress_cb=progress_cb,
                    degrade_to=degrade_to,
                )

        if served_doc is not None:
            # 解析崩溃 + Marker 兜底成功：doc 已就绪，ingest_events/ingest_decision
            # 也已 staged，直接进入翻译/渲染主链路。
            doc = served_doc
        else:
            # 解析成功：raw 证据先于任何 canonicalization 落盘 —— audit 因此能
            # 区分「MinerU 本身没给 geometry」与「adapter 转换时丢掉了 geometry」。
            try:
                from pdf2zh.v3.ingestion.base import emit_raw_ingest_events

                emit_raw_ingest_events(results, rec, pdf_path=path)
            except Exception as exc:  # noqa: BLE001 -- 采集失败不阻断主链路
                logger.debug("[magicpdf] raw ingest trace emission failed: %s", exc)

            # 「多个源页被版面模型并进同一个 render 页」必须在 convert_all 之前
            # 拦：一旦展开成 render 块就再也看不出它们来自几页，只能靠坐标碰撞
            # 事后猜测，而那时已经画完一页叠影（实测 201 块 / 87 块 y 碰撞）。
            # 走既有降级链（_degrade_engine -> legacy），与「解析失败」同等处理：
            # 解析结果**不可用**，不是质量问题。
            from pdf2zh.magicpdf_adapter import detect_merged_pages

            merged = detect_merged_pages(results)
            merged_page_nums: List[int] = [
                int(m["page_num"]) for m in merged if m.get("page_num") is not None
            ]
            if merged:
                detail = "; ".join(
                    "page {page_num}: {lines} lines, {pt_per_line}pt/line, "
                    "implies {implied_pages} page(s)".format(**m)
                    for m in merged[:3]
                )
                total_pages = max(1, len(results))
                ratio = len(merged_page_nums) / total_pages
                # 粒度：只隔离出问题的页，**不要**为 1 页折叠换掉整篇的渲染器。
                # 实测（doc/7p2_control_experiment.md）：整篇降级让另外 49 页放弃
                # magicpdf 的排版，代价是叠印 11->16 页、越界 0->3 个 span。折叠页
                # 保留原文（背景层）远好过一页互相覆盖的叠影，而其余页不受影响。
                # 只有当**多数**页都被并页时，逐页隔离才没有意义（那时整篇解析
                # 都不可信），才退回整篇降级。
                if ratio > _MERGED_PAGE_DEGRADE_RATIO:
                    logger.error(
                        "[magicpdf] 版面模型把多个源页并进了同一 render 页（%s），"
                        "涉及 %d/%d 页（占比过高，逐页隔离无意义）；按解析不可用降级",
                        detail,
                        len(merged_page_nums),
                        total_pages,
                    )
                    try:
                        emit_ingest_run_failure(
                            BACKEND_MINERU,
                            f"merged_pages: {detail}",
                            rec,
                            pdf_path=path,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    rec.close()
                    if adapter is not None:
                        adapter.close()
                    return _degrade_engine(
                        parsed_args,
                        f"{path} 解析结果把多个源页并进了同一页（{detail}）",
                        progress_cb=progress_cb,
                        degrade_to=degrade_to,
                    )
                logger.warning(
                    "[magicpdf] 版面模型把多个源页并进了同一 render 页（%s）；"
                    "这些页将保留原文不翻译，其余 %d 页照常翻译与渲染",
                    detail,
                    total_pages - len(merged_page_nums),
                )
                # 先试逐页重解析：并页是"把多页当一页看"的产物，单独喂一页通常
                # 就能拿回正确的页边界。失败才落到下面的隔离。
                reparsed = _reparse_merged_pages(
                    adapter,
                    path,
                    merged_page_nums,
                    ocr,
                    getattr(parsed_args, "lang_in", None),
                )
                # 把重解析结果**换回** results。换不回就等于白跑：隔离标记仍按旧页
                # 挂着，而渲染器读的是 results 里的块 —— 于是那一页既没有被隔离、
                # 也没有拿到正确内容，是两样都丢的最坏组合。
                swapped = _swap_reparsed_pages(results, reparsed)
                if reparsed and swapped != len(reparsed):
                    logger.warning(
                        "[magicpdf] %d/%d re-parsed page(s) had no matching slot in "
                        "results; they fall back to isolation",
                        len(reparsed) - swapped,
                        len(reparsed),
                    )
                still = [
                    p
                    for p in merged_page_nums
                    if p not in reparsed or not _swapped(reparsed, p)
                ]
                merged_page_nums = still
                if reparsed and not still:
                    logger.info(
                        "[magicpdf] all %d collapsed page(s) re-parsed cleanly; "
                        "no page needs isolation",
                        swapped,
                    )
                if merged_page_nums:
                    logger.warning(
                        "[magicpdf] %d 页重解析未恢复，继续隔离（保留原文）",
                        len(merged_page_nums),
                    )
                try:
                    emit_ingest_run_failure(
                        BACKEND_MINERU,
                        f"merged_pages_quarantined: {detail}",
                        rec,
                        pdf_path=path,
                    )
                except Exception:  # noqa: BLE001
                    pass

            pages = bridge.convert_all(results)
            if ingest_backend == BACKEND_JINA:
                from pdf2zh.v3.ingestion.base import (
                    emit_ingest_run_failure,
                    ingest_block_events,
                )
                from pdf2zh.v3.ingestion.selector import (
                    QUALITY_FAIL,
                    decide,
                    gate_quality,
                )

                try:
                    ingest_doc, doc = _run_jina_ingest(
                        path,
                        pages,
                        magic_dir,
                        parsed_args,
                        progress_cb,
                        pages=parsed_args.pages,
                    )
                except Exception as exc:
                    logger.warning("[magicpdf] %s Jina ingestion failed: %s", path, exc)
                    try:
                        emit_ingest_run_failure(
                            BACKEND_JINA,
                            f"Jina ingestion failed: {exc}",
                            rec,
                            pdf_path=path,
                        )
                    except Exception:
                        pass
                    rec.close()
                    try:
                        adapter.close()
                    except Exception:
                        pass
                    return _degrade_engine(
                        parsed_args,
                        f"Jina ingestion failed: {exc}",
                        progress_cb=progress_cb,
                        degrade_to=degrade_to,
                    )
                gate = gate_quality(ingest_block_events(ingest_doc))
                ingest_events.append(
                    (
                        ingest_doc,
                        "FAIL" if gate.quality == QUALITY_FAIL else None,
                        None,
                    )
                )
                ingest_decision = decide(
                    BACKEND_JINA,
                    primary=BACKEND_JINA,
                    primary_quality=gate.quality,
                    primary_failed_rules=gate.failed_rules,
                    fallback_available=False,
                )
            elif ingest_backend == BACKEND_MARKER:
                # Marker ingestion backend：丢弃 MinerU 块（本页已解析），从 Marker
                # JSON（离线，--marker-json）或 live 转换产出 canonical IR，再由
                # ingestion/bridge 投影成与 MinerU 同构的 DocumentModel —— 之后
                # translate → plan → fixup → render → audit 链路逐字节不变。
                from pdf2zh.v3.ingestion import BACKEND_MARKER
                from pdf2zh.v3.ingestion.base import ingest_block_events
                from pdf2zh.v3.ingestion.selector import (
                    QUALITY_FAIL,
                    decide,
                    gate_quality,
                )

                try:
                    ingest_doc, doc = _run_marker_ingest(
                        path,
                        marker_json,
                        marker_version,
                        magic_dir,
                        progress_cb,
                        pages=parsed_args.pages,
                        ocr=ocr,
                    )
                    results = []
                except Exception as exc:  # noqa: BLE001 -- 熔断降级保持既有语义
                    logger.warning("[magicpdf] %s Marker 摄入失败: %s", path, exc)
                    try:
                        from pdf2zh.v3.ingestion.base import emit_ingest_run_failure

                        emit_ingest_run_failure(
                            BACKEND_MARKER,
                            f"Marker ingestion failed: {exc}",
                            rec,
                            pdf_path=path,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    rec.close()
                    try:
                        adapter.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return _degrade_engine(
                        parsed_args,
                        f"Marker ingestion failed: {exc}",
                        progress_cb=progress_cb,
                        degrade_to=degrade_to,
                    )
                gate = gate_quality(ingest_block_events(ingest_doc))
                ingest_events.append(
                    (ingest_doc, "FAIL" if gate.quality == QUALITY_FAIL else None, None)
                )
                ingest_decision = decide(
                    "marker",
                    primary=BACKEND_MARKER,
                    primary_quality=gate.quality,
                    primary_failed_rules=gate.failed_rules,
                    fallback_available=False,
                )
            else:
                # mineru primary（强制 mineru 或 auto）：既有 MinerU 块先适配成
                # canonical IR 过质量门（ingestion/rules 的 canonical invariants），
                # auto 模式下门 FAIL 且 Marker 可用才回退 —— 决策本身落 ingest.select。
                from pdf2zh.v3.ingestion import BACKEND_MARKER, BACKEND_MINERU
                from pdf2zh.v3.ingestion.adapter import existing_pages_to_document
                from pdf2zh.v3.ingestion.base import ingest_block_events
                from pdf2zh.v3.ingestion.selector import (
                    QUALITY_FAIL,
                    REASON_FALLBACK_RUN_FAILED,
                    decide,
                    gate_quality,
                )

                mineru_doc = existing_pages_to_document(
                    pages, source_backend=BACKEND_MINERU
                )
                gate = gate_quality(ingest_block_events(mineru_doc))
                fallback_available = bool(marker_json) or (
                    _marker_live_available()
                    if ingest_backend == REQUEST_AUTO
                    else False
                )
                ingest_decision = decide(
                    ingest_backend,
                    primary=BACKEND_MINERU,
                    primary_quality=gate.quality,
                    primary_failed_rules=gate.failed_rules,
                    fallback_available=fallback_available,
                )
                ingest_events.append(
                    (mineru_doc, "FAIL" if gate.quality == QUALITY_FAIL else None, None)
                )
                if (
                    ingest_decision.selected_backend == BACKEND_MARKER
                    and fallback_available
                ):
                    # auto 质量门 FAIL → Marker 回退；回退失败保留 MinerU 结果
                    # （决策如实改为 fallback_ingest_failed，失败可见不静默）。
                    try:
                        ingest_doc, doc = _run_marker_ingest(
                            path,
                            marker_json,
                            marker_version,
                            magic_dir,
                            progress_cb,
                            pages=parsed_args.pages,
                            ocr=ocr,
                        )
                        results = []
                        marker_gate = gate_quality(ingest_block_events(ingest_doc))
                        # quality = 被选中 run 自身的门结果；failed_rules 保持
                        # primary 的违规清单（"为什么回退"，见 IngestionDecision
                        # 契约）。
                        ingest_decision.quality = marker_gate.quality
                        ingest_decision.fallback_succeeded = True
                        ingest_events.append(
                            (
                                ingest_doc,
                                (
                                    "FAIL"
                                    if marker_gate.quality == QUALITY_FAIL
                                    else "PASS"
                                ),
                                BACKEND_MINERU,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 -- 回退失败保留主结果
                        logger.warning(
                            "[magicpdf] %s auto Marker 回退失败，保留 MinerU 结果: %s",
                            path,
                            exc,
                        )
                        doc = bridge.to_document_model(pages)
                        ingest_decision.selected_backend = BACKEND_MINERU
                        ingest_decision.fallback = False
                        ingest_decision.fallback_succeeded = False
                        ingest_decision.reason = REASON_FALLBACK_RUN_FAILED
                else:
                    doc = bridge.to_document_model(pages)
            if merged_page_nums:
                _quarantine_merged_pages(doc, merged_page_nums)
        stats = {"translated": 0, "preserved": 0}
        try:
            from pdf2zh.translator import build_translator

            if progress_cb is not None:
                progress_cb(
                    "translating",
                    _PCT_TRANSLATE,
                    f"{os.path.basename(path)}: translating blocks...",
                )
            translator = build_translator(
                parsed_args.service,
                parsed_args.lang_in,
                parsed_args.lang_out,
                envs={},
                prompt=prompt_text,
                ignore_cache=parsed_args.ignore_cache,
            )
            translation_errors: list[Exception] = []
            #: 真正翻成功的次数。注意不能用 ``stats["translated"]`` 判别 ——
            #: 它把「翻译失败后回落原文」的块也计在内（全失败时同样 >0），
            #: 会把「零块译出」误判成「部分成功」。
            translation_ok = 0
            #: 「成功但译文与原文相同」的块数（**身份翻译**）。
            #:
            #: ``translation_ok`` 只说明翻译器没抛异常。实测存在这种链路：
            #: 翻译器返回原文（缓存命中同源文本、目标语与源语相同、服务端
            #: 降级为 passthrough）时，``translation_errors`` 为空、
            #: ``translation_ok`` 为正 → 旧逻辑判 rc=0 → **交付一份
            #: 逐字等于原文的「译文」PDF**，且退出码 0、无任何告警。
            #: 必须单独计数：``changed == 0`` 意味着这份产物对用户零价值，
            #: 与「全部块报错」同等对待（硬失败）。
            translation_changed = 0

            #: 7P1：``translate_with_tracking`` 现在会被多个线程并发调用（--thread
            #: 生效后），``x += 1`` 与 ``list.append`` 在 CPython 里恰好是原子的，
            #: 但那依赖 GIL 实现细节而非语言保证 —— 一旦换解释器或引入无 GIL
            #: 的构建，计数就会丢。显式上锁，代价可忽略（网络 I/O 占 99% 时间）。
            _track_lock = threading.Lock()

            def translate_with_tracking(value: str) -> str:
                nonlocal translation_ok, translation_changed
                try:
                    out = translator.translate(value)
                except Exception as exc:
                    with _track_lock:
                        translation_errors.append(exc)
                    raise
                with _track_lock:
                    translation_ok += 1
                    if (out or "").strip() != (value or "").strip():
                        translation_changed += 1
                return out

            # 让批量打包层知道该引擎的单请求上限（Bing 1000 等），
            # 避免合并请求超限后被截断、分隔符还原失败。
            translate_with_tracking.max_input_chars = getattr(
                translator, "max_input_chars", 0
            )

            def translate_batch_with_tracking(values):
                """原生批量入口：一次请求多段，计数语义与逐条一致。"""
                nonlocal translation_ok, translation_changed
                texts = list(values)
                results = translator.translate_batch(texts)
                with _track_lock:
                    for value, out in zip(texts, results):
                        translation_ok += 1
                        if (out or "").strip() != (value or "").strip():
                            translation_changed += 1
                return results

            # 只有真正支持批量语义的引擎才挂 translate_batch：默认逐条实现
            # （BaseTranslator.translate_batch）若被当成原生批量，动态打包层
            # 会跳过“分隔符合并”，请求数不降反把并发调用串行化。
            if getattr(translator, "supports_native_batch", False):
                translate_with_tracking.translate_batch = translate_batch_with_tracking
                translate_with_tracking.supports_native_batch = True

            stats = translate_document(
                doc,
                translate_with_tracking,
                lang_out=parsed_args.lang_out,
                # 7P1：此前 ``--thread`` 在本路径被完全忽略 —— 实测有效并发
                # 1.07x（doc/7p0_real_load_report.md §4），585 块跑了 5280s。
                thread=getattr(parsed_args, "thread", 0) or 0,
                cache_get=lambda t: translator.cache.get(t),
                cache_set=lambda t, r, variant="": translator.cache.set(t, r),
            )
            # 批量翻译（动态攒批/缓存命中）下，按块级元数据重新计数，避免
            # joined 请求只计一次导致 identity-only 误判。
            try:
                translation_ok = int(
                    (stats or {}).get("translated", translation_ok) or 0
                )
            except Exception:  # noqa: BLE001
                pass
            translation_changed = sum(
                1
                for page in getattr(doc, "pages", []) or []
                for b in getattr(page, "blocks", []) or []
                if not (getattr(b, "metadata", {}) or {}).get("translated_same", True)
                and (getattr(b, "text", "") or "").strip()
            )
            identity_only = translation_ok > 0 and translation_changed == 0
            if identity_only:
                # 无异常但零块内容变化：交付物就是原文。不阻断转储（JSON 仍
                # 有排障价值），但必须硬失败，不能让「原样退回」冒充译文。
                translation_failed = True
                partial_translation = False
                logger.error(
                    "[magicpdf] 翻译器对全部 %d 个块返回了与原文相同的内容"
                    "（身份翻译）——产物等同原文，按硬失败处理。"
                    "常见原因：翻译缓存命中同源文本、目标语言与源语言相同、"
                    "或翻译服务降级为 passthrough。",
                    translation_ok,
                )
            if translation_errors:
                translation_failed = True
                # 单块翻译失败（HTTP 429 / 超时等）由 render_payload 兜底为
                # 保留原文，其余块照常翻译 → 产物仍可用。
                # 但若「一个块都没翻出来」，那份 PDF 只是原文，对用户毫无价值
                # —— 仍按硬失败处理（保持 exit 1）。
                partial_translation = translation_ok > 0 and not identity_only
                logger.warning(
                    "[magicpdf] %d 个块翻译失败（首个错误: %s；译出 %d 块，%s）",
                    len(translation_errors),
                    translation_errors[0],
                    translation_ok,
                    "其余块正常输出" if partial_translation else "全部块未翻译",
                )
        except Exception as exc:  # noqa: BLE001 -- 翻译失败仍保留转储
            translation_failed = True
            # 翻译器构造/致命错误：无法判断是否有可用译文，按硬失败处理。
            partial_translation = False
            logger.warning("[magicpdf] 翻译阶段失败（转储原始模型）: %s", exc)

        # Step 1.3：收集 magic-pdf 的公式 LaTeX 侧通道并回填模型，供
        # 公式重建 / 评测消费；随后 RenderTakeover 修正渲染计划。
        from pdf2zh.v3.formula_side_channel import (
            apply_formula_latex,
            collect_formula_latex,
        )
        from pdf2zh.v3.render_takeover import fixup_render_plan

        # FlightRecorder 已在循环顶创建（见上）：raw / parse-crash / canonical
        # 摄入故事与 plan → render 事件按序写进同一 JSONL（rec.close() 在下方
        # 主链路的 finally 与各降级出口处幂等执行）。
        # 把 ingestion 阶段写进同一 FlightRecorder：ingest.* 事件先于 plan 事件
        # 落盘，audit 的 first_divergence 因此能指向 ingest（见 ingestion/rules）。
        # auto 回退故事完整落盘：mineru (FAIL) → marker fallback (PASS,
        # fallback_from=mineru) → ingest.select（决策与原因，无需猜测）。
        if ingest_events:
            try:
                from pdf2zh.v3.ingestion.base import (
                    emit_ingest_events,
                    emit_ingest_selection,
                )

                for idoc, status, fallback_from in ingest_events:
                    emit_ingest_events(
                        idoc,
                        rec,
                        pdf_path=path,
                        status=status,
                        fallback_from=fallback_from,
                    )
                if ingest_decision is not None:
                    emit_ingest_selection(ingest_decision, rec, pdf_path=path)
            except Exception as exc:  # noqa: BLE001 -- 采集失败不阻断主链路
                logger.debug("[magicpdf] ingest trace emission failed: %s", exc)
        try:
            channel = collect_formula_latex(doc)
            formula_applied = apply_formula_latex(doc, channel)
            plan = render_plan_from_model(doc, trace=rec)
            fixed_plan, fixup_stats = fixup_render_plan(plan, trace=rec)
            _write_dumps(
                path,
                results,
                doc,
                magic_dir,
                channel=channel,
                fixed_plan=fixed_plan,
            )
            # §12.3 渲染接管：fixup 后的渲染计划 → 译后 mono PDF（默认开启，
            # --no-magicpdf-render 关闭；渲染失败仅告警，保留 JSON 转储）。
            if getattr(parsed_args, "magicpdf_render", True) and fixed_plan:
                from pdf2zh.v3.magicpdf_renderer import render_plan_to_pdf

                if progress_cb is not None:
                    progress_cb(
                        "rendering",
                        _PCT_RENDER,
                        f"{os.path.basename(path)}: rendering mono PDF...",
                    )
                # 每一页都必须出现在 page_sizes 里 —— 渲染器据此决定产出多少页。
                # 解析器某页一个块都没检出时（空白页/纯图封面）尺寸仍要给出，
                # 否则那一页会被静默丢出产物；尺寸缺失时回落到源 PDF 的真实
                # 页面尺寸，仍拿不到才让渲染器用默认 612x792。
                src_sizes = _source_page_sizes(path)
                page_sizes = {}
                for p in doc.pages:
                    pno = int(getattr(p, "page_num", 0) or 0)
                    w = float(getattr(p, "width", 0) or 0)
                    h = float(getattr(p, "height", 0) or 0)
                    if (w <= 0 or h <= 0) and pno in src_sizes:
                        w, h = src_sizes[pno]
                    if w > 0 and h > 0:
                        page_sizes[pno] = [w, h]
                mono_pdf = os.path.join(magic_dir, f"{stem}_mono.pdf")
                try:
                    _, render_stats = render_plan_to_pdf(
                        fixed_plan,
                        page_sizes=page_sizes,
                        output_path=mono_pdf,
                        # 保留原 PDF 为背景层：图形/颜色块/图片以及公式、代码等
                        # 保留块的原文由背景显示，只重画真正翻译的块 —— 否则
                        # 有色方块被整页白底吞噬、公式 LaTeX 原文叠影。
                        source_pdf=path,
                        trace=rec,
                    )
                    # 产物已落盘：即便有块翻译失败，也不再是「无产物硬失败」。
                    # 注意 render_plan_to_pdf 会自行吞掉渲染错误并正常返回，
                    # 因此「没抛异常」不等于「产物存在」—— 必须实际查盘。
                    if mono_pdf and os.path.exists(mono_pdf):
                        rendered_pdf = mono_pdf
                    else:
                        logger.warning(
                            "[magicpdf] %s mono PDF 未生成（渲染内部失败，"
                            "保留 JSON 转储）: %s",
                            path,
                            mono_pdf,
                        )
                    logger.info(
                        "[magicpdf] %s: mono PDF 已渲染（%d 页, %d 块, %d 字形"
                        ", 越界 %s, 叠印页 %s）→ %s",
                        path,
                        render_stats["pages"],
                        render_stats["blocks"],
                        render_stats["glyphs"],
                        render_stats.get("spans_outside_page", 0),
                        render_stats.get("pages_with_overlap", 0),
                        mono_pdf,
                    )
                except Exception as exc:  # noqa: BLE001 -- 渲染失败不阻断转储
                    logger.warning(
                        "[magicpdf] %s mono PDF 渲染失败（保留 JSON 转储）: %s",
                        path,
                        exc,
                    )
        finally:
            rec.close()
        # Trace 自动审计：invariant rules → summary / defect-ledger / pages /
        # trace-index / qualification.md（Level-2 光栅证据只针对 FAIL 块）。
        if rec.path and os.path.exists(rec.path):
            try:
                from pdf2zh.v3.trace_audit import _run_audit

                mono_pdf = (
                    os.path.join(magic_dir, f"{stem}_mono.pdf")
                    if getattr(parsed_args, "magicpdf_render", True)
                    else None
                )
                _run_audit(
                    rec.path,
                    pdf=mono_pdf if mono_pdf and os.path.exists(mono_pdf) else None,
                    source=path,
                    out=os.path.join(trace_root, "audit"),
                )
            except Exception as exc:  # noqa: BLE001 -- trace 审计失败不阻断翻译产物
                logger.warning("[magicpdf] trace audit failed (kept dumps): %s", exc)
        glyphs = (
            sum(
                len(s.glyphs)
                for b in doc.pages[0].blocks
                for l in b.lines
                for s in l.spans
            )
            if doc.pages
            else 0
        )
        logger.info(
            "[magicpdf] %s: %d 页, %d 块, %d 字形, 翻译 %s, 保留 %s, "
            "渲染计划 %d 项, 公式LaTeX %d, fixup(shift=%d/overflow=%d)",
            path,
            len(doc.pages),
            len(plan),
            glyphs,
            stats.get("translated", 0),
            stats.get("preserved", 0),
            len(plan),
            formula_applied,
            fixup_stats.get("shifted", 0),
            fixup_stats.get("overflowed", 0),
        )
        # 本文件收尾：区分「有产物的部分失败」与「无产物的硬失败」。
        if translation_failed and partial_translation and rendered_pdf:
            any_partial = True
        elif translation_failed:
            any_hard_failure = True
    if adapter is not None:
        adapter.close()
    if any_hard_failure:
        return 1
    if any_partial:
        # 产物已落盘，仅部分块未翻译：服务层应照常收集产物并挂警告，
        # 而不是把整份文件判为失败（一次 429 不该让用户丢掉可用译文）。
        return EXIT_PARTIAL
    return 0
