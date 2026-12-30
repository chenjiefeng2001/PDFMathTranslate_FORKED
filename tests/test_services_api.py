"""Phase A REST/SSE API 层单元测试（pdf2zh.services.api）。



不触发真实翻译：submit_task 被 monkeypatch 记录请求并返回假任务号；

SSE 用「空 source_path → 立即 FAILED」的真实服务路径验证初始帧与终态帧。

"""

import json
import threading
import time


import pytest


from fastapi.testclient import TestClient

from pathlib import Path


from pdf2zh.services.api import create_api_app

from pdf2zh.services.runtime_service import RuntimeService

from pdf2zh.services.runtime_singleton import (
    get_runtime_service,
    reset_runtime_service,
)
from pdf2zh.v3.ingestion.config import JINA_REVISION


@pytest.fixture()
def fresh_service():

    reset_runtime_service()

    yield RuntimeService()

    reset_runtime_service()


def _client(monkeypatch, service=None):

    # 默认把内核探测钉成「已定论」：真实 probe 会在后台 import 整个内核
    # （~2.6s + sys.path 变更），在没有内核 submodule 的 CI 上还会失败，
    # 让 health 相关单测又慢又不稳。需要验证探测语义的测试自行覆盖这两个函数。
    import pdf2zh.babeldoc_next_adapter as _adapter

    monkeypatch.setattr(
        _adapter, "next_kernel_status", lambda: (True, None), raising=False
    )
    monkeypatch.setattr(
        _adapter, "next_kernel_probe_pending", lambda: False, raising=False
    )

    if service is not None:

        monkeypatch.setattr(
            type(service),
            "submit_task",
            lambda self, request: (
                getattr(self, "_fake_id", None)
                or setattr(self, "_fake_id", "task_fake")
                or self._fake_id
            ),
        )

    return TestClient(
        create_api_app(service=service), base_url="http://127.0.0.1:11009"
    )


class TestHealthAndEngines:

    def test_health(self, monkeypatch):

        client = _client(monkeypatch)

        resp = client.get("/api/health")

        assert resp.status_code == 200

        body = resp.json()

        assert body["status"] == "ok"

        assert isinstance(body["tasks"], int)

    def test_health_reports_next_kernel(self, monkeypatch):
        """内核不可用时 health 必须说清楚，否则「修复没生效」无从定位。"""
        import pdf2zh.babeldoc_next_adapter as adapter

        client = _client(monkeypatch)
        monkeypatch.setattr(adapter, "next_kernel_status", lambda: (True, None))
        monkeypatch.setattr(adapter, "next_kernel_probe_pending", lambda: True)
        body = client.get("/api/health").json()
        assert body["next_kernel"] is True
        assert body["next_kernel_reason"] is None
        # 浅结论阶段前端必须能看出「结论还没出」，否则会把目录存在当成可用。
        assert body["next_kernel_probe_pending"] is True
        monkeypatch.setattr(adapter, "next_kernel_probe_pending", lambda: False)
        assert client.get("/api/health").json()["next_kernel_probe_pending"] is False
        monkeypatch.setattr(
            adapter, "next_kernel_status", lambda: (False, "No module named 'tomlkit'")
        )
        body = client.get("/api/health").json()
        assert body["next_kernel"] is False
        assert "tomlkit" in body["next_kernel_reason"]

    def test_next_kernel_probe_caches_the_import_error(self, monkeypatch):
        """只看目录会在打包版上说谎：深探测必须把 import 失败原因带出来。"""
        import importlib

        import pdf2zh.babeldoc_next_adapter as adapter

        monkeypatch.setattr(adapter, "_probe_result", None)
        monkeypatch.setattr(adapter, "_probe_thread", None)
        monkeypatch.setattr(adapter, "is_next_kernel_available", lambda: True)

        def boom(_name):
            raise ModuleNotFoundError("No module named 'tomlkit'")

        monkeypatch.setattr(importlib, "import_module", boom)
        ok, reason = adapter.probe_next_kernel()
        assert ok is False
        assert "tomlkit" in reason
        # 第二次调用走缓存，不会再 import（也不会再记日志）
        assert adapter.probe_next_kernel()[1] == reason
        status = adapter.next_kernel_status()
        assert status[0] is False and "tomlkit" in status[1]

    def test_engines_registry_and_masking(self, monkeypatch):

        client = _client(monkeypatch)

        resp = client.get("/api/engines")

        assert resp.status_code == 200

        engines = resp.json()

        names = [e["name"] for e in engines]

        # 注册表覆盖：传统 + LLM + opencode

        for expected in ("google", "openai", "deepl", "opencode"):

            assert expected in names

        opencode = next(e for e in engines if e["name"] == "opencode")

        keys = {e["key"] for e in opencode["envs"]}

        assert {"OPENCODE_PATH", "OPENCODE_MODEL", "OPENCODE_SERVER_URL"} <= keys

        # 关键安全约束：envs 只回显 configured 布尔，绝不回显值

        for engine in engines:

            for item in engine["envs"]:

                assert set(item.keys()) == {"key", "configured"}


class TestEngineProbe:
    """引擎指标与连通性自检端点（GET metrics / POST test）。"""

    def test_metrics_for_known_engine_starts_at_zero(self, monkeypatch):
        client = _client(monkeypatch)
        body = client.get("/api/engines/google/metrics").json()
        assert body["name"] == "google"
        assert body["requests"] == 0
        assert body["ok"] == 0
        assert body["rate_limited"] == 0
        assert body["avg_latency_s"] == 0.0

    def test_metrics_for_unknown_engine_is_404(self, monkeypatch):
        client = _client(monkeypatch)
        resp = client.get("/api/engines/does-not-exist/metrics")
        assert resp.status_code == 404
        assert "does-not-exist" in resp.json()["detail"]

    def test_engine_test_reports_success(self, monkeypatch):
        from pdf2zh import translator as tr

        class _Fake:
            def translate(self, text, ignore_cache=False):
                assert text == "Hello"
                assert ignore_cache is True
                return "你好"

        monkeypatch.setattr(tr, "build_translator", lambda *a, **k: _Fake())
        client = _client(monkeypatch)
        body = client.post("/api/engines/google/test").json()

        assert body["ok"] is True
        assert body["engine"] == "google"
        assert body["sample"] == "你好"
        assert body["latency_ms"] >= 0

    def test_engine_test_failure_is_reported_not_raised(self, monkeypatch):
        from pdf2zh import translator as tr

        def _boom(*a, **k):
            raise RuntimeError("missing api key")

        monkeypatch.setattr(tr, "build_translator", _boom)
        client = _client(monkeypatch)
        resp = client.post("/api/engines/google/test")

        assert resp.status_code == 200, "自检端点用 ok 字段表达失败，不返回 5xx"
        body = resp.json()
        assert body["ok"] is False
        assert "missing api key" in body["error"]


class TestCacheMaintenance:
    """缓存维护端点：统计 / 裁剪 / 清空。"""

    def test_stats(self, monkeypatch):
        client = _client(monkeypatch)
        body = client.get("/api/cache/stats").json()
        assert "rows" in body
        assert "size_bytes" in body
        assert body["db_path"]

    def test_prune_rejects_garbage(self, monkeypatch):
        client = _client(monkeypatch)
        assert (
            client.post("/api/cache/prune", json={"max_rows": "abc"}).status_code == 400
        )
        assert client.post("/api/cache/prune", json={"max_rows": -1}).status_code == 400

    def test_prune_and_clear(self, monkeypatch):
        from pdf2zh.cache import TranslationCache

        cache = TranslationCache("api-cache-test", {})
        cache.set("hello", "你好")
        client = _client(monkeypatch)

        pruned = client.post("/api/cache/prune", json={"max_rows": 0}).json()
        assert pruned["after"]["rows"] == 0

        cache.set("again", "再来")
        cleared = client.delete("/api/cache").json()
        assert cleared["after"]["rows"] == 0

    def test_migrate_endpoint_reports_progress(self, monkeypatch):
        import time as _time

        from pdf2zh import cache as cache_mod

        seen = {}

        def fake_migrate(batch=2000, max_batches=None, progress=None, start_id=0):
            if progress:
                progress(3, 3)
            seen["batch"] = batch
            seen["start_id"] = start_id
            return {"scanned": 3, "copied": 3, "last_id": 3, "done": True}

        monkeypatch.setattr(cache_mod, "migrate_legacy_cache", fake_migrate)
        client = _client(monkeypatch)

        started = client.post("/api/cache/migrate", json={"batch": 500}).json()
        assert started == {"started": True}

        body = {}
        for _ in range(100):
            body = client.get("/api/cache/migrate").json()
            if not body["running"]:
                break
            _time.sleep(0.02)

        assert body["done"] is True
        assert body["copied"] == 3
        assert seen["batch"] == 500
        assert seen["start_id"] == 0

    def test_migrate_resumes_from_saved_progress(self, monkeypatch):
        import json
        import time as _time
        from pathlib import Path

        from pdf2zh import cache as cache_mod

        state = Path(cache_mod._cache_db_path()).parent / "cache_migrate.json"
        state.write_text(
            json.dumps({"done": False, "copied": 7, "scanned": 7, "last_id": 42}),
            encoding="utf-8",
        )
        seen = {}

        def fake_migrate(batch=2000, max_batches=None, progress=None, start_id=0):
            seen["start_id"] = start_id
            if progress:
                progress(3, 45)
            return {"scanned": 3, "copied": 3, "last_id": 45, "done": True}

        monkeypatch.setattr(cache_mod, "migrate_legacy_cache", fake_migrate)
        client = _client(monkeypatch)
        assert client.post("/api/cache/migrate", json={"batch": 500}).json() == {
            "started": True
        }
        body = {}
        for _ in range(100):
            body = client.get("/api/cache/migrate").json()
            if not body["running"]:
                break
            _time.sleep(0.02)

        assert seen["start_id"] == 42, "重启后必须从 last_id 续跑"
        assert body["done"] is True
        assert body["copied"] == 10, "已迁移的 7 行必须累加，而不是被覆盖"


class TestTranslationSettings:
    """节流间隔设置（GET/PUT /api/settings/translation）。

    为什么值得测：请求次数就是 RPM。实测 325 页 / 1787 块、4 线程 90 秒内
    1367 个请求，匿名端点直接回验证码页。桌面端的设置抽屉就是靠这个端点落地的
    —— 它必须**运行时**读写，否则用户的改动只能等下次重启。
    """

    def _put(self, client, payload):
        return client.put("/api/settings/translation", json=payload)

    def test_get_reports_zero_by_default(self, monkeypatch):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY

        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)

        client = _client(monkeypatch)
        resp = client.get("/api/settings/translation")

        assert resp.status_code == 200
        body = resp.json()
        assert body["min_request_interval"] == 0.0
        assert body["max_request_interval"] > 0
        assert body["configured"] is False

    def test_put_takes_effect_without_restart(self, monkeypatch):
        """写进去的间隔必须立刻被限速器读到 —— 这正是 GUI 的用法。"""
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY, _request_interval

        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
        assert _request_interval() == 0.0

        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": 0.7})

        assert resp.status_code == 200
        assert _request_interval() == 0.7, "设置没有即时生效，GUI 改了也白改"

    def test_put_zero_interval_disables_engine_defaults(self, monkeypatch):
        """显式 0 必须存下来：否则会被 Google/Bing 的默认 60 RPM 悄悄接管。"""
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY, _request_interval

        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": 0})

        assert resp.status_code == 200
        assert _request_interval(60.0) == 0.0, "显式 0 应关闭引擎默认 RPM"
        assert client.get("/api/settings/translation").json()["configured"] is True

    def test_put_accepts_numeric_string(self, monkeypatch):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY, _request_interval

        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)

        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": "1.5"})

        assert resp.status_code == 200
        assert _request_interval() == 1.5

    def test_put_clears_back_to_default(self, monkeypatch):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY, _request_interval

        # 必须摘掉环境变量：不清的话"清除后回到 0"成立不了 —— 会回落到环境变量
        # 的值，而别的测试（test_request_throttling）可能刚往里写过。这条断言
        # 于是变成一个看前一个测试脸色的偶发失败。
        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, 2.0)
        assert _request_interval() == 2.0

        client = _client(monkeypatch)
        for empty in ({"min_request_interval": ""}, {"min_request_interval": None}):
            resp = self._put(client, empty)
            assert resp.status_code == 200
            assert _request_interval() == 0.0, f"清除失败：{empty}"

    def test_env_var_is_the_fallback(self, monkeypatch):
        """清掉用户设置后应退回环境变量 —— CLI 用户的值不能被 GUI 清没。"""
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY, _request_interval

        monkeypatch.setenv("PDF2ZH_MIN_REQUEST_INTERVAL", "0.9")
        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)

        client = _client(monkeypatch)
        resp = client.get("/api/settings/translation")

        assert resp.status_code == 200
        assert _request_interval() == 0.9
        assert resp.json()["sources"]["env"] == "0.9"

    def test_config_beats_env(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        monkeypatch.setenv("PDF2ZH_MIN_REQUEST_INTERVAL", "9.0")
        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": 0.4})

        assert resp.status_code == 200
        assert _request_interval() == 0.4
        # 响应里要能看见环境变量还压着呢 —— 否则"改了没生效"查不到原因
        assert resp.json()["effective"] == 0.4

    @pytest.mark.parametrize("bad", ["abc", "-1", "999"])
    def test_put_rejects_garbage(self, monkeypatch, bad):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY

        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": bad})

        assert resp.status_code == 400, f"{bad!r} 应当被拒"
        assert "min_request_interval" in resp.json()["detail"]

    def test_payload_missing_key_is_not_a_crash(self, monkeypatch):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY

        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
        client = _client(monkeypatch)
        resp = client.put("/api/settings/translation", json={})

        assert resp.status_code == 200

    def test_write_is_validated_against_upper_bound(self, monkeypatch):
        """上限必须存在：填个 3600 进去会让一次 500 页翻译跑几天。"""
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MIN_REQUEST_INTERVAL_KEY

        ConfigManager.set(_MIN_REQUEST_INTERVAL_KEY, None)
        client = _client(monkeypatch)
        resp = self._put(client, {"min_request_interval": 3600})

        assert resp.status_code == 400
        assert "too large" in resp.json()["detail"]

    # ------------------------------------------------------------------
    # RPM：UI 的主要输入，间隔是它的等价形式
    # ------------------------------------------------------------------
    def test_get_reports_rpm_fields_and_engine_defaults(self, monkeypatch):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MAX_REQUESTS_PER_MINUTE_KEY

        monkeypatch.delenv("PDF2ZH_MAX_REQUESTS_PER_MINUTE", raising=False)
        ConfigManager.set(_MAX_REQUESTS_PER_MINUTE_KEY, None)

        client = _client(monkeypatch)
        body = client.get("/api/settings/translation").json()

        assert body["max_requests_per_minute"] == 0.0
        assert body["configured_rpm"] is False
        assert body["max_requests_per_minute_limit"] > 0
        assert body["engine_default_rpm"]["google"] == 60
        assert body["engine_default_rpm"]["bing"] == 60

    def test_put_rpm_takes_effect_without_restart(self, monkeypatch):
        """30 RPM = 每 2 秒一次，且必须立刻反映到限速器。"""
        from pdf2zh.translator import _request_interval

        monkeypatch.delenv("PDF2ZH_MIN_REQUEST_INTERVAL", raising=False)
        monkeypatch.delenv("PDF2ZH_MAX_REQUESTS_PER_MINUTE", raising=False)
        client = _client(monkeypatch)
        resp = self._put(client, {"max_requests_per_minute": 30})

        assert resp.status_code == 200
        assert resp.json()["max_requests_per_minute"] == 30
        assert _request_interval() == pytest.approx(2.0)

    def test_put_rpm_zero_is_explicit_unlimited(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        client = _client(monkeypatch)
        self._put(client, {"max_requests_per_minute": 30})
        assert _request_interval() == pytest.approx(2.0)

        resp = self._put(client, {"max_requests_per_minute": 0})

        assert resp.status_code == 200
        assert _request_interval() == 0.0, "0 必须能关掉限速（含引擎默认值）"
        assert client.get("/api/settings/translation").json()["configured_rpm"] is True

    def test_put_clears_rpm(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        client = _client(monkeypatch)
        self._put(client, {"max_requests_per_minute": 30})
        for empty in (
            {"max_requests_per_minute": ""},
            {"max_requests_per_minute": None},
        ):
            resp = self._put(client, empty)
            assert resp.status_code == 200
            assert _request_interval() == 0.0, f"清除失败：{empty}"
            assert (
                client.get("/api/settings/translation").json()["configured_rpm"]
                is False
            )

    def test_put_interval_only_keeps_existing_rpm(self, monkeypatch):
        """老客户端只发间隔字段时不能顺手把 RPM 清掉。"""
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MAX_REQUESTS_PER_MINUTE_KEY, _request_interval

        client = _client(monkeypatch)
        self._put(client, {"max_requests_per_minute": 30})
        resp = self._put(client, {"min_request_interval": 0.1})

        assert resp.status_code == 200
        assert ConfigManager.get(_MAX_REQUESTS_PER_MINUTE_KEY) == 30
        assert _request_interval() == pytest.approx(2.0), "更慢的 RPM 仍应生效"

    def test_put_accepts_numeric_string_rpm(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        client = _client(monkeypatch)
        resp = self._put(client, {"max_requests_per_minute": "45"})

        assert resp.status_code == 200
        assert _request_interval() == pytest.approx(60 / 45)

    @pytest.mark.parametrize("bad", ["abc", "-1", "999999"])
    def test_put_rejects_garbage_rpm(self, monkeypatch, bad):
        from pdf2zh.config import ConfigManager
        from pdf2zh.translator import _MAX_REQUESTS_PER_MINUTE_KEY

        ConfigManager.set(_MAX_REQUESTS_PER_MINUTE_KEY, None)
        client = _client(monkeypatch)
        resp = self._put(client, {"max_requests_per_minute": bad})

        assert resp.status_code == 400, f"{bad!r} 应当被拒"
        assert "max_requests_per_minute" in resp.json()["detail"]

    def test_rpm_env_var_is_the_fallback(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        monkeypatch.setenv("PDF2ZH_MAX_REQUESTS_PER_MINUTE", "60")
        client = _client(monkeypatch)
        body = client.get("/api/settings/translation").json()

        assert _request_interval() == pytest.approx(1.0)
        assert body["sources"]["rpm_env"] == "60"
        assert body["configured_rpm"] is False

    def test_config_rpm_beats_env(self, monkeypatch):
        from pdf2zh.translator import _request_interval

        monkeypatch.setenv("PDF2ZH_MAX_REQUESTS_PER_MINUTE", "30")
        client = _client(monkeypatch)
        resp = self._put(client, {"max_requests_per_minute": 60})

        assert resp.status_code == 200
        assert _request_interval() == pytest.approx(1.0), "GUI 的值应压过环境变量"

    # ------------------------------------------------------------------
    # 备用引擎链（故障转移）
    # ------------------------------------------------------------------
    def test_fallback_engines_roundtrip(self, monkeypatch):
        client = _client(monkeypatch)
        resp = self._put(client, {"fallback_engines": "bing, deepl"})

        assert resp.status_code == 200
        assert resp.json()["fallback_engines"] == "bing,deepl"
        body = client.get("/api/settings/translation").json()
        assert body["fallback_engines"] == "bing,deepl"

    def test_fallback_engines_accepts_a_list(self, monkeypatch):
        client = _client(monkeypatch)
        resp = self._put(client, {"fallback_engines": ["bing", "deepl", "bing"]})

        assert resp.status_code == 200
        assert resp.json()["fallback_engines"] == "bing,deepl"

    def test_fallback_engines_reject_unknown(self, monkeypatch):
        client = _client(monkeypatch)
        resp = self._put(client, {"fallback_engines": "nope"})

        assert resp.status_code == 400
        assert "nope" in resp.json()["detail"]

    def test_fallback_engines_clear(self, monkeypatch):
        client = _client(monkeypatch)
        self._put(client, {"fallback_engines": "bing"})
        resp = self._put(client, {"fallback_engines": ""})

        assert resp.status_code == 200
        assert resp.json()["fallback_engines"] == ""


class TestSubmit:

    def test_submit_maps_form_fields(self, monkeypatch, fresh_service):

        captured = {}

        def fake_submit(self, request):

            captured["request"] = request

            return "task_abc"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "target_lang": "ja",
                "engine": "opencode:opencode/gpt-5",
                "threads": 99,
                "page_range": "1-3",
                "mode_choice": "quality",
            },
        )

        assert resp.status_code == 200

        assert resp.json() == {"task_id": "task_abc"}

        req = captured["request"]

        assert req.target_lang == "ja"

        assert req.engine == "opencode:opencode/gpt-5"

        assert req.threads == 32  # 上限钳制

        assert req.page_range == "1-3"

        assert req.extra_config.get("mode_choice") == "quality"

    def test_submit_upload_writes_temp_file(self, monkeypatch, tmp_path, fresh_service):

        captured = {}

        def fake_submit(self, request):

            captured["request"] = request

            return "task_up"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={"target_lang": "zh"},
            files={"file": ("doc.pdf", b"%PDF-1.4 fake")},
        )

        assert resp.status_code == 200

        from pathlib import Path

        src = Path(captured["request"].source_path)

        assert src.exists() and src.read_bytes().startswith(b"%PDF")

    def test_submit_rejects_bad_extra_config(self, monkeypatch, fresh_service):

        monkeypatch.setattr(RuntimeService, "submit_task", lambda self, r: "task_x")

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post("/api/tasks", data={"extra_config": "{bad json"})

        assert resp.status_code == 400

    def test_submit_maps_trace_fields(self, monkeypatch, fresh_service):

        captured = {}

        def fake_submit(self, request):

            captured["request"] = request

            return "task_tr"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "trace_enabled": "true",
                "trace_dir": "C:/traces",
            },
        )

        assert resp.status_code == 200

        req = captured["request"]

        assert req.extra_config.get("trace_enabled") is True

        assert req.extra_config.get("trace_dir") == "C:/traces"

    def test_submit_trace_off_by_default(self, monkeypatch, fresh_service):

        captured = {}

        def fake_submit(self, request):

            captured["request"] = request

            return "task_notr"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={"source_path": "/tmp/a.pdf", "trace_enabled": "false"},
        )

        assert resp.status_code == 200

        req = captured["request"]

        assert "trace_enabled" not in req.extra_config

        assert "trace_dir" not in req.extra_config


class TestBatchSubmit:

    def _client_with_capture(self, monkeypatch, fresh_service):

        captured = {}

        def fake_submit(self, request):

            captured["request"] = request

            return "task_batch"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        return client, captured

    def test_multi_file_upload_builds_batch_request(
        self, monkeypatch, tmp_path, fresh_service
    ):

        client, captured = self._client_with_capture(monkeypatch, fresh_service)

        resp = client.post(
            "/api/tasks",
            data={"target_lang": "zh"},
            files=[
                ("files", ("a.pdf", b"%PDF-1.4 aaa")),
                ("files", ("b.pdf", b"%PDF-1.4 bbb")),
                ("files", ("c.docx", b"PK docx")),
            ],
        )

        assert resp.status_code == 200

        req = captured["request"]

        assert len(req.files) == 3

        # 上传文件保留原始文件名(不再加 uuid 前缀)
        names = [Path(p).name for p in req.files]

        assert names == ["a.pdf", "b.pdf", "c.docx"]

        # 每个上传文件均已落盘且内容一致；source_path 回落为第一个文件
        for path, payload in zip(
            req.files, [b"%PDF-1.4 aaa", b"%PDF-1.4 bbb", b"PK docx"]
        ):
            assert Path(path).read_bytes() == payload

        assert req.source_path == req.files[0]

    def test_mixed_upload_and_source_path(self, monkeypatch, fresh_service):

        client, captured = self._client_with_capture(monkeypatch, fresh_service)

        resp = client.post(
            "/api/tasks",
            data={"source_path": ""},
            files=[("files", ("only.pdf", b"%PDF-1.4 x"))],
        )

        assert resp.status_code == 200

        assert len(captured["request"].files) == 1

    def test_result_zip_routes(self, monkeypatch, fresh_service, tmp_path):

        import io as _io

        import zipfile as _zipfile

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        # 未知任务 / 无 ZIP 状态 → 404
        assert client.get("/api/tasks/nope/result-zip").status_code == 404

        tid = "task_zipped"

        fresh_service._store.create_task(tid)

        assert client.get(f"/api/tasks/{tid}/result-zip").status_code == 404

        # 有真实 ZIP → 200 且内容可解包
        out_pdf = tmp_path / "out-mono.pdf"

        out_pdf.write_bytes(b"%PDF-1.4 ok")

        zip_path = tmp_path / "results.zip"

        with _zipfile.ZipFile(zip_path, "w") as zf:

            zf.write(out_pdf, arcname="out-mono.pdf")

        fresh_service._store.update_task(tid, result_zip=str(zip_path))

        resp = client.get(f"/api/tasks/{tid}/result-zip")

        assert resp.status_code == 200

        assert resp.headers["content-type"].startswith("application/zip")

        assert _zipfile.ZipFile(_io.BytesIO(resp.content)).namelist() == [
            "out-mono.pdf"
        ]

    def test_legacy_single_file_still_accepted(self, monkeypatch, fresh_service):

        client, captured = self._client_with_capture(monkeypatch, fresh_service)

        resp = client.post(
            "/api/tasks",
            data={},
            files={"file": ("legacy.pdf", b"%PDF-1.4 legacy")},
        )

        assert resp.status_code == 200

        req = captured["request"]

        assert len(req.files) == 1

        assert Path(req.files[0]).exists()


class TestTaskLifecycle:

    @pytest.fixture()
    def failed_task_client(self, fresh_service):
        """空 source_path → submit_task 直接落 FAILED（无文件快速失败路径）。"""

        return (
            TestClient(
                create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
            ),
            fresh_service,
        )

    def test_unknown_task_404(self, failed_task_client):

        client, _ = failed_task_client

        assert client.get("/api/tasks/nope").status_code == 404

        assert client.delete("/api/tasks/nope").status_code == 404

        assert client.get("/api/tasks/nope/artifacts").status_code == 404

    def test_empty_source_fails_fast_then_visible(self, failed_task_client):

        client, svc = failed_task_client

        resp = client.post("/api/tasks", data={})

        assert resp.status_code == 200

        tid = resp.json()["task_id"]

        state = client.get(f"/api/tasks/{tid}").json()

        assert state["status"] in ("failed", "pending")

        listed = {t["task_id"] for t in client.get("/api/tasks").json()}

        assert tid in listed


class TestSseStream:

    def test_initial_state_and_done_frames(self, fresh_service):

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        tid = client.post("/api/tasks", data={}).json()["task_id"]

        frames = []

        with client.stream("GET", f"/api/tasks/{tid}/events") as resp:

            assert resp.headers["content-type"].startswith("text/event-stream")

            for line in resp.iter_lines():

                frames.append(line)

                if any(line.startswith("event: done") for line in frames):

                    break

        joined = "\n".join(frames)

        assert "event: state" in joined

        assert "event: done" in joined

        state_payload = json.loads(joined.split("data: ", 1)[1].split("\n")[0])

        assert state_payload["task_id"] == tid

    def test_last_event_id_replay(self, fresh_service):
        """断线续传：Last-Event-ID=1 时只重放第 2 条事件，且帧带 id 行。"""

        import time as _time

        from pdf2zh.services.runtime_service import TaskProgressEvent

        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        tid = client.post("/api/tasks", data={}).json()["task_id"]

        fresh_service._store.add_event(
            tid,
            TaskProgressEvent(
                task_id=tid,
                stage="parsing",
                progress=10.0,
                message="first",
                timestamp=_time.time(),
            ),
        )

        fresh_service._store.add_event(
            tid,
            TaskProgressEvent(
                task_id=tid,
                stage="translating",
                progress=50.0,
                message="second",
                timestamp=_time.time(),
            ),
        )

        frames = []

        with client.stream(
            "GET",
            f"/api/tasks/{tid}/events",
            headers={"Last-Event-ID": "1"},
        ) as resp:

            for line in resp.iter_lines():

                frames.append(line)

                if any(line.startswith("event: done") for line in frames):

                    break

        joined = "\n".join(frames)

        assert "id: 2" in joined, joined

        assert '"seq": 2' in joined

        assert "first" not in joined  # 已消费的第 1 条不重放

        assert "second" in joined


class TestSharedSingleton:

    def test_singleton_identity(self):

        assert get_runtime_service() is get_runtime_service()


class TestSubmitIngestBackend:

    def test_ingest_backend_form_field_maps_to_request(
        self, monkeypatch, fresh_service
    ):

        captured = {}

        def fake_submit(self, request):
            captured["request"] = request
            return "task_abc"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "parse_engine": "magicpdf",
                "ingest_backend": "marker",
            },
        )
        assert resp.status_code == 200
        assert captured["request"].ingest_backend == "marker"

    def test_ingest_backend_unknown_value_passes_through_for_runtime_check(
        self, monkeypatch, fresh_service
    ):

        captured = {}

        def fake_submit(self, request):
            captured["request"] = request
            return "task_abc"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )

        resp = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "parse_engine": "magicpdf",
                "ingest_backend": "bogus-engine",
            },
        )
        assert resp.status_code == 400

    def test_jina_fields_map_to_request(self, monkeypatch, fresh_service):
        captured = {}

        def fake_submit(self, request):
            captured["request"] = request
            return "task_jina"

        monkeypatch.setattr(RuntimeService, "submit_task", fake_submit)
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        response = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "parse_engine": "magicpdf",
                "ingest_backend": "jina",
                "jina_model": "jinaai/jina-ocr-v1",
                "jina_revision": JINA_REVISION,
                "jina_prompt": "parse",
                "jina_device": "cuda",
                "jina_dpi": 220,
                "jina_max_pixels": 3_000_000,
                "jina_max_new_tokens": 2048,
                "jina_timeout": 120,
                "jina_cache_dir": "C:/cache/jina",
                "jina_min_coverage": 0.4,
                "jina_offline": "true",
            },
        )
        assert response.status_code == 200
        request = captured["request"]
        assert request.ingest_backend == "jina"
        assert request.jina_device == "cuda:0"
        assert request.jina_dpi == 220
        assert request.jina_offline is True

    def test_invalid_jina_options_return_400(self, monkeypatch, fresh_service):
        monkeypatch.setattr(RuntimeService, "submit_task", lambda self, r: "task_x")
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        response = client.post(
            "/api/tasks",
            data={
                "source_path": "/tmp/a.pdf",
                "ingest_backend": "jina",
                "jina_dpi": "1",
            },
        )
        assert response.status_code == 400

    def test_extra_config_must_be_object(self, monkeypatch, fresh_service):
        monkeypatch.setattr(RuntimeService, "submit_task", lambda self, r: "task_x")
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        response = client.post("/api/tasks", data={"extra_config": "[]"})
        assert response.status_code == 400

    def test_jina_setup_and_status_endpoints(self, monkeypatch, fresh_service):
        import pdf2zh.kernel.jina_ocr_env as jina_env

        monkeypatch.setattr(jina_env, "default_venv_python", lambda: "python-jina")
        monkeypatch.setattr(jina_env, "probe_jina_python", lambda: "python-jina")
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        ready = client.get("/api/selftest/jina")
        assert ready.status_code == 200
        assert ready.json()["ok"] is True

        completed = threading.Event()

        def fake_ensure():
            completed.set()
            return "python-jina"

        monkeypatch.setattr(jina_env, "ensure_venv", fake_ensure)
        started = client.post("/api/setup/jina")
        assert started.status_code == 200
        assert started.json()["started"] is True
        assert completed.wait(2)
        status = None
        for _ in range(50):
            status = client.get("/api/setup/jina")
            if status.status_code == 200 and not status.json()["running"]:
                break
            time.sleep(0.01)
        assert status is not None
        assert status.status_code == 200
        assert status.json()["running"] is False
        assert status.json()["done"] is True
        assert status.json()["interpreter"] == "python-jina"


class TestContractNormalization:
    """API 契约的一致性护栏（响应形状/类型/状态码/信息泄漏）。"""

    def test_json_body_is_rejected_not_silently_ignored(
        self, monkeypatch, fresh_service
    ):
        """POST /api/tasks 只接受 multipart：JSON body 必须是 415，不能 200 空跑。

        回归背景：全部参数都是带默认值的 Form/UploadFile 时，FastAPI 对 JSON
        body 不报错而是全取默认值 → 返回 200 + task_id，但 source_path 等
        字段被丢弃，任务必然 "No source files provided" 失败。
        """
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        resp = client.post("/api/tasks", json={"source_path": "a.pdf"})
        assert resp.status_code == 415
        assert "multipart/form-data" in resp.json()["detail"]
        assert fresh_service.list_task_ids() == []

    def test_artifacts_index_is_int(self, monkeypatch, fresh_service, tmp_path):
        """清单里的 index 必须能直接拼进下载 URL（下载端点是 int 路径参数）。"""
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        tid = "task_art_idx"
        fresh_service._store.create_task(tid)
        pdf = tmp_path / "a-mono.pdf"
        pdf.write_bytes(b"%PDF-1.4 mono")
        fresh_service._store.update_task(
            tid,
            status="completed",
            result_files=[{"name": pdf.name, "path": str(pdf)}],
        )
        items = client.get(f"/api/tasks/{tid}/artifacts").json()
        assert items and isinstance(items[0]["index"], int)
        dl = client.get(f"/api/tasks/{tid}/artifacts/{items[0]['index']}")
        assert dl.status_code == 200
        assert dl.content.startswith(b"%PDF-")

    def test_artifact_error_does_not_leak_absolute_path(
        self, monkeypatch, fresh_service, tmp_path
    ):
        client = TestClient(
            create_api_app(service=fresh_service), base_url="http://127.0.0.1:11009"
        )
        tid = "task_art_leak"
        fresh_service._store.create_task(tid)
        missing = tmp_path / "secret-dir" / "confidential-mono.pdf"
        fresh_service._store.update_task(
            tid,
            status="completed",
            result_files=[{"name": "confidential-mono.pdf", "path": str(missing)}],
        )
        resp = client.get(f"/api/tasks/{tid}/artifacts/0")
        assert resp.status_code == 404
        detail = resp.json()["detail"]
        assert "confidential-mono.pdf" in detail
        assert str(tmp_path) not in detail

    def test_guard_errors_use_detail_key(self, monkeypatch, fresh_service):
        """鉴权/Host 守卫必须与业务错误同词（``detail``），否则前端拿不到文案。"""
        monkeypatch.setenv("PDF2ZH_API_TOKEN", "s3cret")
        client = TestClient(create_api_app(), base_url="http://127.0.0.1:11009")
        resp = client.get("/api/engines")
        assert resp.status_code == 401
        body = resp.json()
        assert "detail" in body and body["detail"]
        assert "error" not in body
        # health 免鉴权
        assert client.get("/api/health").status_code == 200

    def test_non_loopback_host_is_forbidden_with_detail(self, fresh_service):
        client = TestClient(create_api_app(), base_url="http://example.com")
        resp = client.get("/api/health")
        assert resp.status_code == 403
        assert "detail" in resp.json()

    def test_module_docstring_lists_every_route(self):
        """模块 docstring 是开发者的端点索引，必须与实际路由同步。"""
        import re as _re

        from pdf2zh.services import api as api_mod

        source = (
            api_mod.__file__ and open(api_mod.__file__, encoding="utf-8").read()
        ) or ""
        doc = source.split('"""', 2)[1]
        registered = set(
            _re.findall(r'@app\.(?:get|post|put|delete)\("([^"]+)"\)', source)
        )
        # 路径参数统一占位化后比对
        normalized = {p for p in registered}
        for path in sorted(normalized):
            needle = path
            assert needle in doc, f"route {needle} missing from module docstring"

    def test_public_api_doc_documents_every_route(self):
        """docs/APIS.md 必须覆盖全部对外端点（防止再次文档漂移）。

        历史上 docs/APIS.md 只描述已弃用的 Flask ``/v1`` 服务，32 个实际交付的
        ``/api/*`` 端点零记载；这里把它钉成 CI 可检的契约。
        """
        import re as _re
        from pathlib import Path

        from pdf2zh.services import api as api_mod

        source = (
            api_mod.__file__ and open(api_mod.__file__, encoding="utf-8").read()
        ) or ""
        routes = _re.findall(r'@app\.(?:get|post|put|delete)\("([^"]+)"\)', source)

        doc_path = Path(__file__).resolve().parent.parent / "docs" / "APIS.md"
        assert doc_path.is_file(), "docs/APIS.md missing"
        doc = doc_path.read_text(encoding="utf-8")

        missing = sorted({r for r in routes if f"`{r}`" not in doc})
        assert not missing, f"routes missing from docs/APIS.md: {missing}"

        # 关键契约要点也必须在文档里
        for needle in (
            "multipart/form-data",
            "415",
            "413",
            "PDF2ZH_API_TOKEN",
            "PDF2ZH_ALLOWED_SOURCE_DIRS",
            "Last-Event-ID",
            "11009",
        ):
            assert needle in doc, f"docs/APIS.md does not mention {needle!r}"

    def test_public_api_doc_documents_submit_defaults(self):
        """提交参数表必须与代码签名一致（含默认值）。

        漂移成本最高的是"文档写了 4 线程、代码默认 8"这类静默不一致：调用方
        按文档调参会得到非预期行为。
        """
        import re as _re
        from pathlib import Path

        from pdf2zh.services import api as api_mod
        from pdf2zh.v3.ingestion import config as jcfg

        source = (
            api_mod.__file__ and open(api_mod.__file__, encoding="utf-8").read()
        ) or ""
        block = source.split("async def submit_task(", 1)[1].split(
            "    ) -> Dict[str, str]:", 1
        )[0]
        params = _re.findall(r"^\s{8}(\w+):\s*(.+?)\s*=\s*(.+?),\s*$", block, _re.M)
        assert len(params) >= 30, "submit signature parsing looks broken"

        doc = (Path(__file__).resolve().parent.parent / "docs" / "APIS.md").read_text(
            encoding="utf-8"
        )
        rows = {}
        for line in doc.splitlines():
            if not line.startswith("| `"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if cells and cells[0].strip("`"):
                rows[cells[0].strip("`")] = " ".join(cells[1:])

        def default_of(expr: str) -> str:
            m = _re.search(r"default=(.*)\)\s*$", expr)
            raw = (m.group(1) if m else expr).strip().strip('"')
            if _re.fullmatch(r"[A-Z][A-Z0-9_]+", raw):
                raw = str(getattr(jcfg, raw, raw))
            return raw

        problems = []
        for name, type_expr, default_expr in params:
            if name == "request":
                continue
            cell = rows.get(name)
            if cell is None:
                problems.append(f"{name}: undocumented")
                continue
            if "File(" in type_expr + default_expr:
                if "upload" not in cell.lower():
                    problems.append(f"{name}: file field described as {cell!r}")
                continue
            cd = default_of(default_expr)
            if cd in ("True", "False"):
                if cd.lower() not in cell.lower():
                    problems.append(f"{name}: default {cd} not documented")
            elif cd not in cell:
                problems.append(f"{name}: default {cd!r} not in {cell!r}")
        assert not problems, "; ".join(problems)
