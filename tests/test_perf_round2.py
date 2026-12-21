"""性能收尾轮回归：批处理能力探测、single-flight、共享指标/端点、TOC/context、worker 源缓存。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# 1. 动态批处理：BaseTranslator 默认 translate_batch 不得被误当原生批量
# ---------------------------------------------------------------------------
def test_base_translator_default_batch_is_not_treated_as_native():
    from pdf2zh.translator import BaseTranslator
    from pdf2zh.v3.paragraph_batch import PARA_BATCH_SEP, _flush_batch

    class Echo(BaseTranslator):
        name = "echo"

        def __init__(self):
            super().__init__("en", "zh", None, True)
            self.inputs = []

        def do_translate(self, text):
            self.inputs.append(text)
            return text.upper()

    engine = Echo()
    assert engine.supports_native_batch is False

    calls = []

    def inner(text):
        calls.append(text)
        return engine.translate(text)

    # 模拟 BaseTranslator 默认 translate_batch 的属性形态（继承实现但非原生）。
    inner.translate_batch = engine.translate_batch
    events = [threading.Event() for _ in range(2)]
    boxes = [{}, {}]
    batch = [("t0", events[0], boxes[0]), ("t1", events[1], boxes[1])]
    _flush_batch(inner, batch, PARA_BATCH_SEP)

    assert len(calls) == 1, "默认 translate_batch 被误当原生批量，逐条请求了"
    assert PARA_BATCH_SEP in calls[0]
    assert len(engine.inputs) == 1
    assert PARA_BATCH_SEP in engine.inputs[0]
    assert [b["result"] for b in boxes] == ["T0", "T1"]
    assert all(e.is_set() for e in events)


def test_explicit_supports_native_batch_false_skips_attached_batch_function():
    from pdf2zh.v3.paragraph_batch import PARA_BATCH_SEP, _flush_batch

    calls = []

    def inner(text):
        calls.append(("joined", text))
        return text

    def fake_native(texts):
        calls.append(("native", list(texts)))
        return list(texts)

    inner.translate_batch = fake_native
    inner.supports_native_batch = False

    events = [threading.Event() for _ in range(2)]
    boxes = [{}, {}]
    batch = [("a", events[0], boxes[0]), ("b", events[1], boxes[1])]
    _flush_batch(inner, batch, PARA_BATCH_SEP)

    assert calls and calls[0][0] == "joined"
    assert all(kind != "native" for kind, _ in calls)


# ---------------------------------------------------------------------------
# 2. single-flight：并发同文本只发一次请求
# ---------------------------------------------------------------------------
def test_concurrent_identical_translate_uses_single_flight():
    from pdf2zh.translator import BaseTranslator

    class Slow(BaseTranslator):
        name = "singleflight"

        def __init__(self):
            super().__init__("en", "zh", None, False)
            self.calls = 0
            self.lock = threading.Lock()

        def do_translate(self, text):
            with self.lock:
                self.calls += 1
            time.sleep(0.05)
            return "译_" + text

    inner = Slow()
    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        value = inner.translate("same paragraph")
        with lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert inner.calls == 1, f"并发同文重复请求了 {inner.calls} 次"
    assert results == ["译_same paragraph"] * 4


def test_single_flight_cleans_up_after_failure():
    from pdf2zh.translator import BaseTranslator

    class Boom(BaseTranslator):
        name = "singleflight-fail"

        def __init__(self):
            super().__init__("en", "zh", None, False)
            self.calls = 0

        def do_translate(self, text):
            self.calls += 1
            raise RuntimeError("boom")

    inner = Boom()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            inner.translate("x")
    assert inner.calls == 2, "失败后 single-flight 槽位没有清理，后续重试被卡住"


# ---------------------------------------------------------------------------
# 3. FailoverTranslator 批量：原生批量优先，否则分隔符合并
# ---------------------------------------------------------------------------
def test_failover_batch_prefers_native_and_non_native_uses_one_joined_call():
    from pdf2zh.failover import FailoverTranslator
    from pdf2zh.v3.paragraph_batch import PARA_BATCH_SEP

    calls = []

    class Native:
        supports_native_batch = True

        def translate(self, text, ignore_cache=False):
            calls.append(("single", text))
            return text.upper()

        def translate_batch(self, texts):
            calls.append(("native", list(texts)))
            return [t.upper() for t in texts]

    def factory(spec, lang_in, lang_out, envs=None, prompt=None, ignore_cache=False):
        return Native()

    chain = FailoverTranslator(["native"], factory, "en", "zh")
    assert chain.translate_batch(["a", "b"]) == ["A", "B"]
    assert calls == [("native", ["a", "b"])]

    calls2 = []

    class Joined:
        supports_native_batch = False

        def translate(self, text, ignore_cache=False):
            calls2.append(("single", text))
            return PARA_BATCH_SEP.join(p.upper() for p in text.split(PARA_BATCH_SEP))

    chain2 = FailoverTranslator(
        ["joined"],
        lambda spec, li, lo, **kw: Joined(),
        "en",
        "zh",
    )
    assert chain2.translate_batch(["x", "y"]) == ["X", "Y"]
    assert len(calls2) == 1 and PARA_BATCH_SEP in calls2[0][1]


# ---------------------------------------------------------------------------
# 4. 跨进程端点健康 + 跨进程指标汇总
# ---------------------------------------------------------------------------
def test_endpoint_health_shared_across_processes(tmp_path, monkeypatch):
    from pdf2zh import endpoint_health

    ep_dir = tmp_path / "ep-health"
    monkeypatch.setenv("PDF2ZH_ENDPOINT_HEALTH_DIR", str(ep_dir))
    endpoint_health.reset()

    import subprocess
    import sys

    module_path = (
        Path(__file__).resolve().parent.parent / "pdf2zh" / "endpoint_health.py"
    )
    script = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('ep', r'{module_path}')\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "mod.record_failure('google:json:test', base_cooldown=60, max_cooldown=60)\n"
    )
    env = {**__import__("os").environ, "PDF2ZH_ENDPOINT_HEALTH_DIR": str(ep_dir)}
    subprocess.run([sys.executable, "-c", script], check=True, env=env, timeout=30)
    assert endpoint_health.is_available("google:json:test") is False
    endpoint_health.record_success("google:json:test")
    assert endpoint_health.is_available("google:json:test") is True


def test_engine_metrics_snapshot_merges_worker_files(tmp_path, monkeypatch):
    from pdf2zh import translator

    monkeypatch.setenv("PDF2ZH_METRICS_DIR", str(tmp_path / "metrics"))
    translator._reset_engine_metrics()

    translator._record_engine_call("demo", 0.2, "ok")
    translator._record_engine_call("demo", 0.0, "cache")
    written = translator.flush_engine_metrics()
    assert written == 1
    own_files = list((tmp_path / "metrics").glob("metrics-*.json"))
    assert own_files, "flush_engine_metrics 没有写入 PID 文件"

    other = {
        "pid": 999999,
        "updated_at": time.time(),
        "engines": {
            "demo": {
                "requests": 2,
                "ok": 1,
                "errors": 1,
                "rate_limited": 1,
                "cache_hits": 3,
                "total_latency_s": 1.0,
                "last_error": "boom",
            },
            "other": {
                "requests": 1,
                "ok": 1,
                "errors": 0,
                "rate_limited": 0,
                "cache_hits": 0,
                "total_latency_s": 0.5,
                "last_error": "",
            },
        },
    }
    (tmp_path / "metrics" / "metrics-999999.json").write_text(
        json.dumps(other), encoding="utf-8"
    )

    snap = translator.engine_metrics_snapshot()
    demo = snap["demo"]
    assert demo["requests"] == 3  # 本进程 1 + worker 2
    assert demo["ok"] == 2
    assert demo["errors"] == 1
    assert demo["rate_limited"] == 1
    assert demo["cache_hits"] == 4
    assert abs(demo["avg_latency_s"] - 0.4) < 1e-6
    assert demo["last_error"]
    assert snap["other"]["requests"] == 1

    # 陈旧 PID 文件（上一次 sidecar 运行）既不参与汇总，也会在下一次 flush 时清理。
    import os

    stale = tmp_path / "metrics" / "metrics-123456.json"
    stale.write_text(
        json.dumps(
            {
                "pid": 123456,
                "updated_at": 0,
                "engines": {
                    "ghost": {
                        "requests": 99,
                        "ok": 99,
                        "errors": 0,
                        "rate_limited": 0,
                        "cache_hits": 0,
                        "total_latency_s": 1.0,
                        "last_error": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 2 * translator._METRICS_MAX_AGE
    os.utime(stale, (old, old))
    assert "ghost" not in translator.engine_metrics_snapshot()
    translator._last_metrics_cleanup = 0.0
    translator.flush_engine_metrics()
    assert not stale.exists(), "陈旧指标文件应在 flush 时被清理"

    translator._reset_engine_metrics()
    assert translator.engine_metrics_snapshot() == {}, "reset 后共享指标文件未清理"


# ---------------------------------------------------------------------------
# 5. TOC 关联优化：精确命中有索引，模糊候选受限且结果保持
# ---------------------------------------------------------------------------
def test_toc_resolve_uses_index_and_limited_fuzzy_candidates(monkeypatch):
    from pdf2zh.v3 import toc_sidechannel as toc

    calls = {"n": 0}
    orig = toc.SequenceMatcher

    def counting(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(toc, "SequenceMatcher", counting)

    exact_entries = [
        {
            "title": f"Chapter {i} Overview",
            "title_only": f"Chapter {i} Overview",
            "page_number": str(i),
            "level": 1,
        }
        for i in range(200)
    ]
    exact_heads = [
        {
            "id": f"h{i}",
            "title": f"Chapter {i} Overview",
            "page_num": str(i),
            "level": 1,
        }
        for i in range(2000)
    ]
    exact_out = toc.resolve_toc_headings(exact_entries, exact_heads)
    assert len(exact_out) == 200
    assert calls["n"] == 0, "精确命中的条目不应触发任何 SequenceMatcher"

    fuzzy_entries = [
        {
            "title": f"Quantm Computing Fundamentals {i}",
            "title_only": f"Quantm Computing Fundamentals {i}",
            "page_number": str(i),
            "level": 1,
        }
        for i in range(100)
    ]
    fuzzy_heads = [
        {
            "id": f"f{i}",
            "title": f"Quantum Computing Fundamentals {i}",
            "page_num": str(i),
            "level": 1,
        }
        for i in range(1000)
    ]
    calls["n"] = 0
    fuzzy_out = toc.resolve_toc_headings(fuzzy_entries, fuzzy_heads)
    assert len(fuzzy_out) == 100
    assert fuzzy_out[0] == "f0"
    assert calls["n"] <= 100 * toc._TOC_FUZZY_CANDIDATES


# ---------------------------------------------------------------------------
# 6. context-aware 翻译：索引只构建一次
# ---------------------------------------------------------------------------
def test_context_translation_builds_index_once(monkeypatch):
    from pdf2zh.v3 import context_translation as ct
    from pdf2zh.v3.canonical_page import BlockModel, PageModel
    from pdf2zh.v3.document_model import DocumentModel

    page = PageModel(page_num=3)
    for i in range(20):
        page.blocks.append(
            BlockModel(
                text=f"paragraph {i}",
                kind="paragraph",
                x0=0,
                y0=i,
                x1=100,
                y1=i + 1,
            )
        )
    model = DocumentModel(pages=[page], metadata={})
    model.metadata["sections"] = [
        {
            "section_id": "p3_0",
            "number": "3",
            "title": "Methods",
            "members": ["p3_0", "p3_1"],
        }
    ]

    build_calls = {"n": 0}
    orig = ct._build_context_index

    def counting(model_arg):
        build_calls["n"] += 1
        return orig(model_arg)

    monkeypatch.setattr(ct, "_build_context_index", counting)
    seen = []

    def ctx_fn(text, ctx):
        seen.append(ctx)
        return "译_" + text

    stats = ct.translate_document_context_aware(model, ctx_fn, thread=1)
    assert stats["translated"] == 20
    assert build_calls["n"] == 1, "每个 block 都应复用同一份上下文索引"
    assert seen
    assert seen[0]["parent"].startswith("3 Methods")
    assert seen[0]["level"] is None  # 无 reading_order 时的既有行为


# ---------------------------------------------------------------------------
# 7. worker 共享 PDF 源文件字节缓存
# ---------------------------------------------------------------------------
def test_worker_chunk_source_bytes_cache(tmp_path, monkeypatch):
    from pdf2zh.parallel import worker

    worker.clear_worker_source_cache()
    monkeypatch.setenv("PDF2ZH_WORKER_SOURCE_CACHE_MB", "64")
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4 first")
    task = SimpleNamespace(fp_path=str(path), fp_bytes=b"fallback")

    first = worker._chunk_source_bytes(task)
    second = worker._chunk_source_bytes(task)
    assert first == b"%PDF-1.4 first"
    assert second is first, "同文件连续 chunk 未命中 worker 字节缓存"

    path.write_bytes(b"%PDF-1.4 second-longer-content")
    third = worker._chunk_source_bytes(task)
    assert third == b"%PDF-1.4 second-longer-content"
    assert third is not first

    monkeypatch.setenv("PDF2ZH_WORKER_SOURCE_CACHE_MB", "0")
    fourth = worker._chunk_source_bytes(task)
    assert fourth == third
    assert fourth is not third
    assert (
        worker._chunk_source_bytes(SimpleNamespace(fp_path="", fp_bytes=b"x")) == b"x"
    )
    worker.clear_worker_source_cache()


# ---------------------------------------------------------------------------
# 8. 跨进程 single-flight（共享锁 + 结果文件）
# ---------------------------------------------------------------------------
def _inflight_env(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("PDF2ZH_INFLIGHT_CROSS_PROCESS", "1")
    monkeypatch.setenv("PDF2ZH_INFLIGHT_DIR", str(tmp_path / "inflight"))
    from pdf2zh import inflight

    inflight.reset()
    return {
        **os.environ,
        "PDF2ZH_INFLIGHT_CROSS_PROCESS": "1",
        "PDF2ZH_INFLIGHT_DIR": str(tmp_path / "inflight"),
    }


def _inflight_child(repo: Path, timeout: float, key: str = "shared-key") -> str:
    return (
        "import json, sys\n"
        f"sys.path.insert(0, r'{repo}')\n"
        "from pdf2zh import inflight\n"
        f"lease = inflight.join({key!r}, timeout={timeout})\n"
        "print(json.dumps({'mode': lease.mode, 'shared': lease.shared}), flush=True)\n"
        "lease.release()\n"
    )


def _run_inflight_child(script, env, timeout=30):
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def test_cross_process_inflight_reuses_published_result(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys
    import time as _time

    env = _inflight_env(tmp_path, monkeypatch)
    from pdf2zh import inflight

    lease = inflight.join("shared-key", timeout=1)
    assert lease.mode == "owner"

    repo = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen(
        [sys.executable, "-c", _inflight_child(repo, 10)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        _time.sleep(0.6)  # 让子进程先进入等待
        lease.publish("共享译文")
    finally:
        lease.release()
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert json.loads(out.strip().splitlines()[-1]) == {
        "mode": "reuse",
        "shared": "共享译文",
    }


def test_cross_process_inflight_times_out_to_fallback(tmp_path, monkeypatch):
    import json

    env = _inflight_env(tmp_path, monkeypatch)
    from pdf2zh import inflight

    lease = inflight.join("held-key", timeout=1)
    assert lease.mode == "owner"
    try:
        repo = Path(__file__).resolve().parent.parent
        done = _run_inflight_child(_inflight_child(repo, 0.3, key="held-key"), env)
    finally:
        lease.release()
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1])["mode"] == "fallback"


# ---------------------------------------------------------------------------
# 9. 暖池空闲回收：有占用绝不关池
# ---------------------------------------------------------------------------
def test_warm_pool_idle_reap_respects_leases(monkeypatch):
    import time as _time

    from pdf2zh.parallel import pool as pool_mod

    class FakeExecutor:
        def __init__(self):
            self.shutdown_calls = []

        def shutdown(self, **kwargs):
            self.shutdown_calls.append(kwargs)

    fake = FakeExecutor()
    monkeypatch.setattr(pool_mod, "ProcessPoolExecutor", lambda **kwargs: fake)
    sp = pool_mod.SharedProcessPool(max_workers=2, backend="cpu")
    sp.get()

    with sp.lease():
        assert sp.maybe_reap(0.001) is False, "任务进行中不得回收"

    sp._last_used = _time.monotonic() - 60
    assert sp.maybe_reap(10) is True
    assert fake.shutdown_calls, "空闲超时后应关闭 executor"


def test_warm_pool_idle_env(monkeypatch):
    from pdf2zh.parallel import pool as pool_mod

    monkeypatch.delenv("PDF2ZH_WARM_POOL_IDLE", raising=False)
    assert pool_mod.warm_pool_idle_seconds() == 0.0
    monkeypatch.setenv("PDF2ZH_WARM_POOL_IDLE", "120")
    assert pool_mod.warm_pool_idle_seconds() == 120.0
    monkeypatch.setenv("PDF2ZH_WARM_POOL_IDLE", "bad")
    assert pool_mod.warm_pool_idle_seconds() == 0.0


def test_config_is_isolated_from_the_real_user_config():
    """回归：测试写节流/凭据设置时绝不能落到用户真实 config.json。"""
    from pdf2zh.config import ConfigManager

    real = (Path.home() / ".config" / "PDFMathTranslate" / "config.json").resolve()
    bound = Path(ConfigManager.get_instance()._config_path).resolve()
    assert bound != real, f"测试进程绑定到了用户真实配置：{bound}"


# ---------------------------------------------------------------------------
# 10. 攒批窗口可配置
# ---------------------------------------------------------------------------
def test_batch_wait_is_configurable(monkeypatch):
    from pdf2zh.v3 import paragraph_batch as pb

    monkeypatch.delenv("PDF2ZH_PARAGRAPH_BATCH_WAIT", raising=False)
    assert pb._batch_wait() == pb._BATCH_WAIT
    monkeypatch.setenv("PDF2ZH_PARAGRAPH_BATCH_WAIT", "0.05")
    assert pb._batch_wait() == 0.05
    monkeypatch.setenv("PDF2ZH_PARAGRAPH_BATCH_WAIT", "5")
    assert pb._batch_wait() == 0.5, "窗口必须封顶，避免拖慢交互式翻译"
    monkeypatch.setenv("PDF2ZH_PARAGRAPH_BATCH_WAIT", "bad")
    assert pb._batch_wait() == pb._BATCH_WAIT
