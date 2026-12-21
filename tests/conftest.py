"""pytest conftest — 共享 fixture。

目前注册两类：

1. golden regression 的 fixtures（见 :mod:`tests.golden_helpers`）。
2. PDF 样本构造器 —— 「pikepdf 能开、PDFium 拒绝」的混合引用样本原先是
   :mod:`tests.test_pdf_validity_gate` 里的私有函数。该样本如今被两处需要
   （闸门自身 + MinerU 摄入路径），而它是一段容易写错的字节手术，所以收敛到
   这里做**唯一实现**，两边都用它。
"""

import os
import tempfile
import zlib

# 必须在任何 pdf2zh 模块导入之前生效：pdf2zh.cache 在导入时就执行
# init_db() 并绑定 SQLite 文件，等到 fixture 阶段再设环境变量已经太晚。
# 实测代价：测试套件曾直接读写用户真实缓存库（~/.cache/pdf2zh/cache.v1.db），
# 缓存维护用例把它从 54 万行清到个位数。conftest 先于测试模块导入，
# setdefault 是唯一可靠且不覆盖用户显式配置的时机。
#
# xdist 例外：worker 进程由 controller 派生并**继承它的环境变量**，setdefault
# 在 worker 里不会生效 → 所有 worker 共用同一个缓存库/配置文件（实测迁移续跑
# 用例因此读到 0）。worker 必须显式改成自己的目录。
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")


def _test_state_dir(kind: str) -> str:
    suffix = _XDIST_WORKER or "main"
    return tempfile.mkdtemp(prefix=f"pdf2zh-test-{kind}-{suffix}-")


if _XDIST_WORKER:
    os.environ["PDF2ZH_CACHE_DIR"] = _test_state_dir("cache")
    os.environ["PDF2ZH_CONFIG_DIR"] = _test_state_dir("config")
    os.environ["PDF2ZH_ENDPOINT_HEALTH_DIR"] = _test_state_dir("endpoint-health")
    os.environ["PDF2ZH_METRICS_DIR"] = _test_state_dir("metrics")
    os.environ["PDF2ZH_RATE_DIR"] = _test_state_dir("rate")
else:
    os.environ.setdefault(
        "PDF2ZH_CACHE_DIR", tempfile.mkdtemp(prefix="pdf2zh-test-cache-")
    )
    # 配置文件同样重定向：测试会写 translator 凭据/节流设置，旧行为直接改用户真实
    # 的 ~/.config/PDFMathTranslate/config.json（已实测把 0.4s 节流固化进去）。
    os.environ.setdefault(
        "PDF2ZH_CONFIG_DIR", tempfile.mkdtemp(prefix="pdf2zh-test-config-")
    )
    # 跨进程端点健康/指标状态同样是模块级/磁盘状态：测试隔离到独立目录，
    # 避免单个用例写入共享临时目录、互相影响。
    os.environ.setdefault(
        "PDF2ZH_ENDPOINT_HEALTH_DIR",
        tempfile.mkdtemp(prefix="pdf2zh-test-endpoint-health-"),
    )
    os.environ.setdefault(
        "PDF2ZH_METRICS_DIR", tempfile.mkdtemp(prefix="pdf2zh-test-metrics-")
    )

import pytest
import pymupdf

from tests.golden_helpers import (  # noqa: F401
    golden_artifact,
    golden_expected,
    golden_fixture_name,
    golden_input_pdf,
)


def plain_pdf(path, pages=1, text="hello"):
    """一份常规、可被 PDFium 打开的 PDF（用于「健康文件」一侧的用例）。"""
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=300, height=300)
        page.insert_text((30, 60 + i * 20), f"{text} {i}")
    doc.save(path)
    doc.close()
    return path


def hybrid_encrypt_pdf(path):
    """pikepdf 能开、PDFium 拒绝的样本。

    复现已实证的失效形态：``/Encrypt`` **只挂在 XRef 流上**、传统 trailer 里
    没有 ``/Encrypt``（真实来源是 325 页混合引用文件）。按规范这是无效结构 ——
    严格阅读器读到 ``/Encrypt`` 却建不起 security handler，于是在
    ``FPDF_LoadDocument`` 阶段就失败；宽松的 MuPDF/pikepdf 把它当未加密文档
    放行。所以「能翻译」与「引擎打得开」在这里是两件事。

    做法：给一份正常 PDF 追加 ``/Encrypt`` 字典，再在 trailer 里加
    ``/XRefStm`` 指向一个携带 ``/Encrypt`` 的 /XRef 流。
    """
    plain_pdf(path)
    data = open(path, "rb").read()

    enc_obj = (
        b"1023 0 obj\n<</Filter/Standard/V 4/R 4/Length 128/P -3904"
        b"/O <" + b"0" * 32 + b">/U <" + b"0" * 32 + b">>>\nendobj\n"
    )
    rows = b"\x00" + (0).to_bytes(4, "big") + (65535).to_bytes(2, "big")
    comp = zlib.compress(rows)
    xref_stream_obj = (
        b"1024 0 obj\n<</Type/XRef/Size 1025/W [1 4 2]/Root 1 0 R"
        b"/Encrypt 1023 0 R/Filter/FlateDecode/Length "
        + str(len(comp)).encode()
        + b">>\nstream\n"
        + comp
        + b"\nendstream\nendobj\n"
    )

    ti = data.rfind(b"trailer")
    body, trailer = data[:ti], data[ti:]
    sx = trailer.find(b"startxref")
    if sx >= 0:
        trailer = trailer[:sx]
    new_trailer = trailer.replace(b">>", b"/XRefStm 999999>>", 1)
    open(path, "wb").write(
        body + enc_obj + xref_stream_obj + new_trailer + b"startxref\n999999\n%%EOF\n"
    )
    return path


def _pdfium_can_open(path):
    """PDFium 能否载入（不依赖 pytest 断言，供 fixture 做前提校验）。"""
    from pdf2zh import pdf_validity

    pdfium = pdf_validity._pdfium()
    if pdfium is None:
        return None
    try:
        doc = pdfium.PdfDocument(path)
        doc.close()
        return True
    except Exception:  # noqa: BLE001 -- PDFium 的错误类型随版本变化
        return False


def _require_pdfium():
    from pdf2zh import pdf_validity

    if pdf_validity._pdfium() is None:
        pytest.skip("pypdfium2 unavailable; PDFium-based assertions degrade")


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
@pytest.fixture()
def hybrid_xref_pdf(tmp_path):
    """混合引用样本（pikepdf 能开、PDFium 拒绝）。"""
    _require_pdfium()
    path = hybrid_encrypt_pdf(str(tmp_path / "paper.pdf"))
    if _pdfium_can_open(path):
        pytest.fail(
            "合成样本竟能被 PDFium 打开 —— PDFium 版本或判据变了，"
            "依赖该样本的用例会失去意义"
        )
    return path


@pytest.fixture()
def healthy_pdf(tmp_path):
    """PDFium 直接能开的正常 PDF。"""
    return plain_pdf(str(tmp_path / "plain.pdf"), pages=2, text="page")


@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch, tmp_path_factory):
    """测试期间把缓存库重定向到临时目录，别写进用户真实缓存。

    背景不是洁癖：本机那个真实库长到 754 MB / 811,917 行之后，
    ``tests/test_translator.py`` 里两条普通缓存用例在全量跑时从 0.06s 涨到
    36s / 27s —— 而单跑时库是干净的，所以单跑永远看不出来。这类"跑得越久越
    慢"的问题会被误判成机器性能波动。

    作用域用 session 级目录（而非 per-test）：``TranslationCache`` / ``db.init``
    在模块导入期就会绑定路径，per-test 目录来不及生效。session 内共用一个库还
    顺带保住了"同一 session 内缓存命中"的行为。
    """
    session_dir = tmp_path_factory.mktemp("pdf2zh-cache")
    monkeypatch.setenv("PDF2ZH_CACHE_DIR", str(session_dir))
    yield session_dir


@pytest.fixture(autouse=True)
def _clear_device_probe_cache():
    """每条用例前后清掉设备探测缓存。

    那个探测要起子进程问 MinerU venv 的 torch，单次 4–10 秒（实测）。生产代码
    已按"进程内设备不变"加了缓存，但测试里常 monkeypatch torch/magic-pdf 配置，
    缓存会让改动看不见 —— 于是这里前后各清一次。
    """
    from pdf2zh.magicpdf_adapter import clear_magicpdf_device_status_cache

    clear_magicpdf_device_status_cache()
    yield
    clear_magicpdf_device_status_cache()


# --------------------------------------------------------------------------
# 全局设置隔离：节流间隔绝不许漏到用户真实配置
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_translation_settings(monkeypatch):
    """测试期间清掉节流间隔，并保证收尾时**不还原成测试值**。

    为什么必须在这里做，而不是让每个用例自己收尾
    --------------------------------------------
    实测踩过：``tests/test_services_api.py::test_config_beats_env`` 通过真实
    端点把 0.4s 写进 ConfigManager（那是**用户真实配置文件**），而
    ``tests/test_request_throttling.py`` 的 fixture 把当前值当 ``old_cfg``
    在收尾时**还原回去** —— 于是 0.4 被一轮轮固化下来。后果不是"脏"：
    同一个进程里后续任何 ``translate()`` 都被真的节流 0.4s，
    ``TestTranslator::test_cache`` 从 0.06s 涨到 27s，单跑却永远看不出来
    （单跑时进程刚启动，值还是干净的）。

    所以这里用 autouse + 显式置 None：**收尾一律清空，不还原**。测试本来就不该
    依赖"上一个用例留下的设置"，还原只会把污染固化。
    """
    from pdf2zh.config import ConfigManager
    from pdf2zh.translator import (
        _MAX_REQUESTS_PER_MINUTE_KEY,
        _MIN_REQUEST_INTERVAL_KEY,
    )

    monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
    monkeypatch.delenv("PDF2ZH_MAX_REQUESTS_PER_MINUTE", raising=False)
    monkeypatch.delenv("PDF2ZH_FALLBACK_ENGINES", raising=False)
    ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
    ConfigManager.set(_MAX_REQUESTS_PER_MINUTE_KEY, None)
    # 备用引擎链同样会改变 build_translator 的返回类型：残留值会让后续
    # 用例意外拿到 FailoverTranslator。
    ConfigManager.set("fallback_engines", None)
    yield
    # 不还原：留在 None 上
    ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
    ConfigManager.set(_MAX_REQUESTS_PER_MINUTE_KEY, None)
    ConfigManager.set("fallback_engines", None)


# --------------------------------------------------------------------------
# 攒批 flush 线程：测试里短命化并回收
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _short_lived_batch_flushers(monkeypatch):
    """空闲 flush 线程在测试里 0.5s 退出，并在用例结束后等它退出。

    生产值是 300s（避免长驻 sidecar 反复建线程），但在测试里它会让每个
    ``make_batching_translate_fn`` 的线程活过若干个用例，串到别的用例的
    stdout/时序窗口里（实测这让一个时序断言偶尔失败）。
    """
    import threading
    import time

    from pdf2zh.v3 import paragraph_batch as pb

    monkeypatch.setattr(pb, "_IDLE_EXIT", 0.5)
    yield
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        alive = [
            t
            for t in threading.enumerate()
            if t.name == "para-batch-flush" and t.is_alive()
        ]
        if not alive:
            break
        time.sleep(0.05)


# --------------------------------------------------------------------------
# 缓存写合并：跨用例隔离
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_cache_migration_state():
    """删除缓存目录里的迁移进度文件，避免续跑状态串用例。"""
    from pdf2zh.cache import _cache_db_path

    path = os.path.join(os.path.dirname(_cache_db_path()), "cache_migrate.json")

    def _clean():
        try:
            os.remove(path)
        except OSError:
            pass

    _clean()
    yield
    _clean()


@pytest.fixture(autouse=True)
def _flushed_translation_cache():
    """每个用例前后把攒批的缓存写入落盘。

    待写队列是进程级全局状态：不隔离的话，前一个用例剩下的行会被后一个
    用例的 flush 一起写掉（计数类断言因此变得顺序相关）。
    """
    from pdf2zh.cache import flush_translation_cache
    from pdf2zh.cache import _reset_legacy_probe

    flush_translation_cache()
    _reset_legacy_probe()
    yield
    flush_translation_cache()
    _reset_legacy_probe()


# --------------------------------------------------------------------------
# 端点健康表：跨用例隔离
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_endpoint_health():
    """每个用例前后清空 Google 端点熔断表。

    它是模块级状态：前一个用例把 ``/m`` 打进冷却后，后一个用例会直接跳过它，
    于是"调用了几个端点"的断言变成顺序相关的随机红。
    """
    from pdf2zh.translator import _reset_endpoint_health

    _reset_endpoint_health()
    yield
    _reset_endpoint_health()


# --------------------------------------------------------------------------
# 引擎指标：跨用例隔离
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_engine_metrics():
    """每个用例前后清空引擎指标（模块级状态，否则计数会串用例）。"""
    from pdf2zh.translator import _reset_engine_metrics

    _reset_engine_metrics()
    yield
    _reset_engine_metrics()


# --------------------------------------------------------------------------
# 翻译器复用表：跨用例隔离
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_shared_translators():
    """每个用例前后清空进程级翻译器复用表。

    它跨用例存活时，前一个用例构造的实例（及其缓存/选项/被 mock 的 client）
    会被后一个用例拿到，表现为莫名其妙的顺序相关失败。
    """
    from pdf2zh.translator import _reset_shared_translators

    _reset_shared_translators()
    yield
    _reset_shared_translators()


@pytest.fixture(autouse=True)
def _isolated_inflight_translations():
    """每个用例前后清空同文本 single-flight 表（并发未命中合并）。"""
    from pdf2zh.translator import _reset_inflight_translations

    _reset_inflight_translations()
    yield
    _reset_inflight_translations()


# --------------------------------------------------------------------------
# 跨进程限速：测试默认关闭
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _in_process_throttle(monkeypatch):
    """默认走进程内节流：可用假时钟精确控制。

    跨进程限速（pdf2zh.rate_limit）用文件状态与真实时钟，专门的用例在
    tests/test_cross_process_throttle.py 里显式打开。
    """
    monkeypatch.setenv("PDF2ZH_RATE_CROSS_PROCESS", "0")


# --------------------------------------------------------------------------
# 跨进程翻译合并：测试默认关闭
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _in_process_inflight(monkeypatch, tmp_path_factory):
    """默认关闭跨进程 single-flight（文件锁 + 真实时钟）。

    合并自己的用例显式打开并隔离目录；其余用例保持进程内语义，
    避免每个缓存未命中都多一次文件锁开销与顺序相关等待。
    """
    from pdf2zh import inflight

    monkeypatch.setenv("PDF2ZH_INFLIGHT_CROSS_PROCESS", "0")
    monkeypatch.setenv(
        "PDF2ZH_INFLIGHT_DIR",
        str(tmp_path_factory.mktemp("inflight")),
    )
    inflight.reset()
    yield
    inflight.reset()


# --------------------------------------------------------------------------
# 段落打包：测试环境默认关闭
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def packed_translation_off(monkeypatch):
    """默认关掉段落打包，让"translate_fn 每块被调一次"这条契约恢复确定。

    ``translate_document`` 的并发路径上，打包会把多个块并成一次请求 —— 而**哪些
    块会并到一起取决于线程时序**。于是一份用例两次运行可能走进不同分支，不接受
    分隔符的假译者就会随机红：既掩盖真 bug，也让 suite 变得不可信。

    打包自己的用例（``tests/test_dynamic_batching.py``、
    ``test_translate_document_concurrency.py`` 的打包小节）用
    :func:`packed_translation` 显式重新打开。
    """
    monkeypatch.setenv("PDF2ZH_PARAGRAPH_BATCH", "0")


@pytest.fixture()
def packed_translation(monkeypatch):
    """打开段落打包：只给"打包真的接到了调用链上"这类用例用。"""
    monkeypatch.setenv("PDF2ZH_PARAGRAPH_BATCH", "1")
