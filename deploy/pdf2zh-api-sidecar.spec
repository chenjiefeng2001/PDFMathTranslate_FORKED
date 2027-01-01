# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec：pdf2zh REST/SSE sidecar（onedir 目录形态）。
#
# 构建（仓库根目录执行）：
#   python -m PyInstaller deploy/pdf2zh-api-sidecar.spec \
#       --workpath deploy/_build_sidecar/_work --distpath deploy/_build_sidecar/dist --noconfirm
# 产物：
#   deploy/_build_sidecar/dist/pdf2zh-api-sidecar/   （onedir 目录）
#
# 为什么是 onedir 而不是 onefile：
# - NSIS/makensis 对 >2GB 的单文件无法 mmap，onefile 产物（~2.3GB）会直接
#   导致 Tauri NSIS 打包失败；onedir 把体积摊到大量小文件上，规避该限制，
#   同时免去 onefile 每次启动的自解压开销。
#
# 说明：
# - pdf2zh.translator 在 API 的 /api/engines 处理器内延迟导入，modulegraph 可
#   静态追踪；babeldoc/magicpdf 等可选链路按需 hiddenimports。
# - onnxruntime/pymupdf 由各自的 PyInstaller hook 自动收集二进制。
#
# BabelDOC 链路补收（否则 frozen 环境运行时 ModuleNotFoundError，被
# babeldoc_adapter 包装成误导性的 "BabelDOC engine not available"）：
# - collect_submodules('babeldoc')：document_il/new_parser 等子包大量使用
#   模块内延迟导入，modulegraph 只能追到部分；
# - xsdata：pikepdf 的 XMP 元数据链路依赖，其内部动态导入使 modulegraph
#   只收走零散子模块（实测 _internal/xsdata 整体缺失）；
# - skimage.metrics：skimage 用 __getattr__ 懒加载子模块，
#   detect_scanned_file 顶层 `from skimage.metrics import
#   structural_similarity 在 frozen 环境解析失败；
# - pyzstd：babeldoc.progress_monitor 顶层导入的 C 扩展包；
# - copy_metadata('babeldoc)：任何 importlib.metadata.version("babeldoc")
#   调用都需要 dist-info。

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

import importlib.util
import sysconfig
from pathlib import Path

# PyInstaller 以 spec 文件所在目录（deploy/）为基准解析 spec 内的相对路径，
# 不是命令执行目录。jina_ocr_worker.py 位于仓库根的 pdf2zh/ 下，必须显式
# 从 spec 目录上溯一级，否则 frozen 产物里会缺这个 worker 文件（Jina OCR 运行时
# ModuleNotFoundError），且构建期直接报 "Unable to find ... when adding binary
# and data files"。
_ROOT = Path(SPECPATH).resolve().parent
_JINA_WORKER = _ROOT / "pdf2zh" / "kernel" / "jina_ocr_worker.py"
if not _JINA_WORKER.is_file():
    raise SystemExit(f"jina worker not found: {_JINA_WORKER}")

# mineru_worker.py 同理，且它的缺失后果严重得多：magicpdf_adapter 用
# ``Path(__file__).parent / "kernel" / "mineru_worker.py"`` 起子进程跑
# MinerU。frozen 产物里没有这个文件时，worker 启动失败 → 解析退 legacy →
# 走 translate_stream 的 BabelDOC 路径，产出「原页+ 译页」交替的 650 页
# dual，页数翻倍且排版错乱。实测安装版 sidecar 的 _internal/pdf2zh/kernel/
# 只有 jina_ocr_worker.py，日志里唯一线索是
# ``mineru worker failed (exit 2): (no stderr)`` —— 子进程连脚本都没找到，
# 自然没有 stderr，而这条信息没有把 worker 路径一起带出来，排障时完全看不出
# 是打包漏文件而不是 MinerU 本身出问题。
_MINERU_WORKER = _ROOT / "pdf2zh" / "kernel" / "mineru_worker.py"
if not _MINERU_WORKER.is_file():
    raise SystemExit(f"mineru worker not found: {_MINERU_WORKER}")

# marker_worker.py 同样缺失，且它是 MinerU 失败后的 auto 回退目标：
# 缺了它则「MinerU 失败 → Marker 回退」整条兜底链在安装版里静默失效，
# 最终退到 legacy 路径。它是 stdlib-only，打进 bundle 无依赖代价。
_MARKER_WORKER = _ROOT / "pdf2zh" / "kernel" / "marker_worker.py"
if not _MARKER_WORKER.is_file():
    raise SystemExit(f"marker worker not found: {_MARKER_WORKER}")

# v2_worker.py：pdf2zh_next 隔离 venv 链路的子进程入口（kernel/precise.py 的
# ``_WORKER_SCRIPT``）。同属「从 bundle 路径起子进程」的类别，一并补收并校验。
_V2_WORKER = _ROOT / "pdf2zh" / "kernel" / "v2_worker.py"
if not _V2_WORKER.is_file():
    raise SystemExit(f"v2 worker not found: {_V2_WORKER}")

# hyperscan 为 delvewheel 修补 wheel：_hs_ext.pyd 依赖同级 `hyperscan.libs`
# 目录内哈希后缀的 msvcp140 DLL；PyInstaller 只收 pyd 不收该兄弟目录，
# 导致 frozen 环境 `import hyperscan`（babeldoc.glossary 顶层导入）报
# "DLL load failed while importing _hs_ext"。按原始相对布局补收。
_SITE = Path(sysconfig.get_paths()["purelib"])

# ── 内置 pdf2zh_next 内核（pdf2zh/kernel/PDFMathTranslate-next.git/pdf2zh_next） ──
#
# 缺了它，`pdf2zh.babeldoc_next_adapter._ensure_next_kernel` 抛
# `PDF2zhNextKernelMissing`，runtime_service 回落到 legacy BabelDOC 管线 ——
# 真实日志（桌面端两次翻译）：
#
#   pdf2zh_next kernel unavailable for engine 'google'
#   (bundled kernel missing at '...\_internal\pdf2zh\kernel\PDFMathTranslate-next.git'
#    and no installed pdf2zh_next package.); falling back to the legacy BabelDOC pipeline
#
# 后果不是"慢一点"，而是 magicpdf 的 TOC/reflow/公式保护修复**整条链路都没跑**。
# 内核是**按路径 import**的（sys.path.insert 后 import pdf2zh_next），所以必须以
# 真实 .py 源文件落盘，不能只冻结进 PYZ。
_NEXT_KERNEL_ROOT = _ROOT / "pdf2zh" / "kernel" / "PDFMathTranslate-next.git"
_NEXT_KERNEL_PKG = _NEXT_KERNEL_ROOT / "pdf2zh_next"
_NEXT_KERNEL_DEST = "pdf2zh/kernel/PDFMathTranslate-next.git/pdf2zh_next"
for _required in (
    _NEXT_KERNEL_PKG / "__init__.py",
    _NEXT_KERNEL_PKG / "high_level.py",
    _NEXT_KERNEL_PKG / "const.py",
    _NEXT_KERNEL_PKG / "translator" / "__init__.py",
    _NEXT_KERNEL_PKG / "translator" / "translator_impl" / "google.py",
    _NEXT_KERNEL_PKG / "config" / "__init__.py",
    _NEXT_KERNEL_PKG / "utils" / "asynchronize" / "__init__.py",
    _NEXT_KERNEL_PKG / "gui_translation.yaml",
):
    if not _required.is_file():
        raise SystemExit(f"pdf2zh_next kernel incomplete (missing {_required})")
for _required_dir in (
    _NEXT_KERNEL_PKG / "assets",
    _NEXT_KERNEL_PKG / "config",
    _NEXT_KERNEL_PKG / "translator",
    _NEXT_KERNEL_PKG / "translator" / "translator_impl",
):
    if not _required_dir.is_dir():
        raise SystemExit(f"pdf2zh_next kernel incomplete (missing {_required_dir})")

# 内核的第三方依赖必须显式 hiddenimports。内核是**运行期按路径 import** 的，
# PyInstaller 的静态 modulegraph 追踪不到这棵子树，于是出现「目录齐全、
# /api/health 报 true、任务却照旧回落 legacy」的假绿。真实事故（安装版 sidecar）：
#   pdf2zh_next kernel unavailable for engine 'google'
#   (pdf2zh_next kernel / BabelDOC engine not available: No module named 'tomlkit')
# ``tomlkit`` 是内核 config 的顶层依赖（pdf2zh_next.config.model）；另外三个是
# translator_impl 里各引擎的依赖，同样只在运行期被 import。
_NEXT_KERNEL_HIDDEN = ('tomlkit', 'deepl', 'tencentcloud', 'xinference_client')
for _mod in _NEXT_KERNEL_HIDDEN:
    if importlib.util.find_spec(_mod) is None:
        raise SystemExit(
            'pdf2zh_next kernel dependency missing from the build environment: '
            f'{_mod} (install it before packaging)'
        )


def _collect_next_kernel_datas():
    """收集 ``pdf2zh_next`` 运行期子树（排除 docs/tests/缓存）。

    整个 ``PDFMathTranslate-next.git`` 目录 446 文件 / 17.4MB，里面主要是
    240 个 ``.md``、``docs/``/``test/``/``tests/``/``.github/``/``.ruff_cache/``/
    ``.doctemp/``（构建噪声）；运行期子树 ``pdf2zh_next/`` 只有 38 文件 /
    0.49MB（其中 35 个 ``.py`` + 字体/图标资产）。只收后者。
    """
    entries = []
    for path in sorted(_NEXT_KERNEL_PKG.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(_NEXT_KERNEL_PKG)
        if "__pycache__" in rel.parts:
            continue
        if path.suffix.lower() in (".pyc", ".pyo"):
            continue
        dest = _NEXT_KERNEL_DEST
        if len(rel.parts) > 1:
            dest = _NEXT_KERNEL_DEST + "/" + "/".join(rel.parts[:-1])
        entries.append((str(path), dest))
    if len(entries) < 30:
        raise SystemExit(
            f"pdf2zh_next kernel collection looks incomplete: {len(entries)} files"
        )
    return entries


a = Analysis(
    ['pdf2zh_sidecar.py'],
    pathex=['..'],
    binaries=[
        (str(_SITE / "hyperscan.libs"), "hyperscan.libs"),
    ],
    datas=[
        (str(_JINA_WORKER), 'pdf2zh/kernel'),
        (str(_MINERU_WORKER), 'pdf2zh/kernel'),
        (str(_MARKER_WORKER), 'pdf2zh/kernel'),
        (str(_V2_WORKER), 'pdf2zh/kernel'),
        *_collect_next_kernel_datas(),
        *copy_metadata('babeldoc'),
        # tiktoken 经 importlib.metadata entry_points 加载编码插件
        # （tiktoken_ext.openai_public），缺 dist-info 会报
        # "Unknown encoding o200k_base. Plugins found: []"
        *copy_metadata('tiktoken'),
    ],
    hiddenimports=[
        'pdf2zh.services.api',
        'pdf2zh.services.runtime_service',
        'pdf2zh.services.runtime_singleton',
        'pdf2zh.translator',
        'pdf2zh.converter',
        'pdf2zh.high_level',
        'pdf2zh.babeldoc_xobj_shim',
        'pdf2zh.babeldoc_next_adapter',
        # sidecar 入口在 main() 里延迟导入它来把 WinINET 注册表代理搬进
        # HTTP(S)_PROXY（桌面壳的翻译请求要靠这个走代理）。显式列出而不是
        # 依赖 modulegraph：漏收的后果被 bootstrap_network() 的 except 吞掉，
        # 表现为「打包后静默不走代理」—— 正是本条 hidden import 要防的事故。
        'pdf2zh.networking',
        'winreg',
        'pdf2zh.v3.ingestion.jina_adapter',
        'pdf2zh.v3.ingestion.jina_backend',
        'pdf2zh.kernel.jina_ocr_env',
        'uvicorn.logging',
        'uvicorn.loops.auto',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan.on',
        *collect_submodules('babeldoc'),
        *collect_submodules('xsdata'),
        *collect_submodules('skimage.metrics'),
        *collect_submodules('bitstring'),   # babeldoc 链路懒加载 bitstore_*
        *collect_submodules('tiktoken_ext'),
        'tiktoken',
        'pyzstd',
        # 内置 pdf2zh_next 内核的第三方依赖（运行期按路径 import，见文件头注释）
        *_NEXT_KERNEL_HIDDEN,
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        'tkinter', 'matplotlib', 'IPython', 'pytest',
        'gradio', 'gradio_pdf',           # GUI 栈不进 sidecar
        'magicpdf', 'magic_pdf',          # OCR 解析链路按需另行打包
        'torch',
        # ── 传递依赖瘦身（逐项实测：sidecar 运行链路不触碰，排除安全）──
        # polars：仅 sklearn 的可选 DataFrame 依赖（_polars_runtime_32
        # 二进制 ~185MB）；babeldoc 的 DBSCAN 走 numpy/scipy，不 import polars。
        'polars',
        # transformers 生态：仅 pdf2zh/magicpdf_adapter.py 懒加载
        # `import transformers` 触发收集（MinerU 链，~63MB），sidecar 无 OCR。
        'transformers', 'tokenizers', 'hf_xet', 'huggingface_hub',
        'huggingface_hub_inference', 'safetensors',
        # S3/AWS 云存储支持：pandas/polars/pydantic_settings 的可选后端
        # （botocore+boto3 ~19MB），桌面翻译链路不涉及（pandas 侧为懒加载）。
        'boto3', 'botocore', 's3transfer', 'aiobotocore',
    ],
    noarchive=False,
)

# excludes 只挡住 torch 的纯 Python 模块，hook 仍会把 ~2GB 的 torch/torchvision
# 二进制（CUDA/cuDNN DLL）与 dist-info 元数据收进产物。sidecar 链路（REST/SSE +
# babeldoc + doclayout ONNX）不经过这些库：babeldoc 无 torch 导入；magicpdf OCR
# 与 GUI 已整体排除；doclayout 在 CUDA 缺失时由 ORT 自动回退 CPU。此处显式剔除，
# 否则安装器体积会突破 NSIS/makensis 的 2GB 硬限制，且其 dist-info 深层许可证
# 路径会触发 makensis 的 MAX_PATH 限制。
def _torch_blocked(dest_name: str) -> bool:
    head = dest_name.replace('\\', '/').lower().split('/')[0]
    return head.split('-', 1)[0] in ('torch', 'torchvision', 'torchaudio')


a.binaries = [b for b in a.binaries if not _torch_blocked(b[0])]
a.datas = [d for d in a.datas if not _torch_blocked(d[0])]

# onnxruntime 的 CUDA/TensorRT provider（onnxruntime_providers_cuda.dll
# 解压后 ~164MB）是 GPU 版面加速的可选组件：本体只内置 CPU provider
# （CPUExecutionProvider 位于 onnxruntime.dll 核心，不受影响）。需要 GPU
# 加速的用户在应用内「按需下载」同版本 provider DLL 到 _internal/onnxruntime/capi
# （pdf2zh.services.gpu_provider + /api/gpu/provider/* 端点），不随安装包分发。
def _onnx_gpu_provider_blocked(dest_name: str) -> bool:
    name = dest_name.replace("\\", "/").lower()
    return name.endswith((
        "onnxruntime_providers_cuda.dll",
        "onnxruntime_providers_tensorrt.dll",
    ))


a.binaries = [b for b in a.binaries if not _onnx_gpu_provider_blocked(b[0])]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='pdf2zh-api-sidecar',
    debug=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='pdf2zh-api-sidecar',
)
