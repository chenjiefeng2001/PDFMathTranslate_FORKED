"""Next-kernel Google translator endpoint fallback.

The vendored ``pdf2zh_next`` Google translator scrapes only
``https://translate.google.com/m``. Live measurement (2026-10) showed ``/m``
serving HTTP 429 + ``/sorry/index`` while
``https://translate.google.com/translate_a/single?client=gtx&dt=t`` answered
200 through the same proxy. Without a fallback every Google job died with
``RetryError[...HTTPError]`` before the layout phase even started.
"""

import pytest
import requests

from pdf2zh.babeldoc_next_adapter import (
    _install_next_google_endpoint_fallback,
    _install_next_request_throttle,
    _NEXT_GOOGLE_JSON_ENDPOINTS,
    is_next_kernel_available,
)
from pdf2zh.services.runtime_service import _is_rate_limited_error

pytestmark = pytest.mark.skipif(
    not is_next_kernel_available(),
    reason="pdf2zh_next kernel not bundled/installed",
)


class _Response:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(f"{self.status_code} Client Error")
            error.response = self
            raise error

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload


class _Dummy:
    def __init__(self, session):
        self.session = session
        self.endpoint = "https://translate.google.com/m"
        self.headers = {"User-Agent": "test"}
        self.lang_in = "en"
        self.lang_out = "zh-CN"


class _Session:
    def __init__(self, get):
        self.get = get


def _google_translator_class():
    _install_next_google_endpoint_fallback()
    from pdf2zh_next.translator.translator_impl.google import GoogleTranslator

    return GoogleTranslator


def test_m_captcha_falls_back_to_same_host_json():
    translator_cls = _google_translator_class()
    responses = [
        _Response(status_code=429, text="<html>sorry/index</html>"),
        _Response(payload=[[["你好", "Hello", None, None, 10]], None, "en"]),
    ]
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return responses.pop(0)

    dummy = _Dummy(session=_Session(fake_get))
    assert translator_cls.do_translate(dummy, "Hello") == "你好"
    assert calls == [
        "https://translate.google.com/m",
        _NEXT_GOOGLE_JSON_ENDPOINTS[0][0],
    ]


def test_request_timeout_matches_legacy_budget():
    """R-03 残留：内核适配器的 CONNECT/READ 预算必须与 legacy 同一份。

    真实 12 本批量日志里 79 条 `Read timed out. (read timeout=5)` 其实都是
    CONNECT 阶段（`_prepare_proxy` → `do_handshake`）被 urllib3 标错的标签；
    适配器原先写死 `(5, 20)`，legacy 已是 `HTTP_TIMEOUT=(10, 30)`。
    """
    from pdf2zh.translator import HTTP_TIMEOUT

    translator_cls = _google_translator_class()
    seen = []

    def fake_get(url, **kwargs):
        seen.append(kwargs.get("timeout"))
        return _Response(text='<div class="t0">你好</div>')

    dummy = _Dummy(session=_Session(fake_get))
    assert translator_cls.do_translate(dummy, "Hello") == "你好"
    assert seen == [HTTP_TIMEOUT]


def test_all_endpoints_blocked_message_triggers_cooldown_heuristic():
    translator_cls = _google_translator_class()
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _Response(status_code=429)

    dummy = _Dummy(session=_Session(fake_get))
    with pytest.raises(requests.HTTPError) as excinfo:
        translator_cls.do_translate(dummy, "Hello")
    assert "rate-limited" in str(excinfo.value)
    assert _is_rate_limited_error(excinfo.value)
    assert len(calls) == 1 + len(_NEXT_GOOGLE_JSON_ENDPOINTS)


def test_installer_is_idempotent():
    translator_cls = _google_translator_class()
    first = translator_cls.do_translate
    _install_next_google_endpoint_fallback()
    assert translator_cls.do_translate is first


def test_rate_limit_heuristic_unwraps_retry_error():
    class _Attempt:
        def exception(self):
            return requests.HTTPError(
                "429 Client Error: Too Many Requests for url: "
                "https://www.google.com/sorry/index"
            )

    class _RetryError:
        last_attempt = _Attempt()

    assert _is_rate_limited_error(_RetryError())


def test_transient_transport_timeout_is_retried(monkeypatch):
    """一次端点全超时不能直接判死：恢复后应重试成功（代理 TLS 抖动）。"""
    translator_cls = _google_translator_class()
    calls = []

    class _FlakySession:
        def get(self, url, **kwargs):
            calls.append(url)
            if len(calls) <= 4:
                raise requests.ReadTimeout("proxy handshake timed out")
            return _Response(text='<div class="t0">你好</div>')

    dummy = _Dummy(session=_FlakySession())
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert translator_cls.do_translate(dummy, "Hello") == "你好"
    assert len(calls) == 5, calls


def test_engine_env_aliases_match_legacy_names():
    """GUI/legacy 的凭据名必须能被 next 内核读到（腾讯 / AnythingLLM）。"""
    from pdf2zh.babeldoc_next_adapter import _build_engine_settings, _ensure_next_kernel

    _ensure_next_kernel()

    tencent = _build_engine_settings(
        "tencent",
        {"TENCENTCLOUD_SECRET_ID": "id-123", "TENCENTCLOUD_SECRET_KEY": "key-456"},
    )
    assert tencent.tencentcloud_secret_id == "id-123"
    assert tencent.tencentcloud_secret_key == "key-456"

    anything = _build_engine_settings(
        "anythingllm",
        {"AnythingLLM_URL": "http://anything.test", "AnythingLLM_APIKEY": "k-1"},
    )
    assert anything.anythingllm_url == "http://anything.test"
    assert anything.anythingllm_apikey == "k-1"

    baidu = _build_engine_settings("baidu", {"BAIDU_API_KEY": "b", "BAIDU_MODEL": "m"})
    assert baidu.openai_compatible_base_url == "https://qianfan.baidubce.com/v2"
    assert baidu.openai_compatible_api_key == "b"
    assert baidu.openai_compatible_model == "m"

    with pytest.raises(Exception):
        _build_engine_settings("volcano", {"ARK_API_KEY": "a"})


def test_next_translator_waits_on_global_rpm_throttle(monkeypatch):
    """``threads=4`` 默认 240 RPM，必须再受用户 RPM 设置/引擎默认值约束。"""
    throttled = []
    monkeypatch.setattr(
        "pdf2zh.translator._throttle",
        lambda rpm, engine="": throttled.append((rpm, engine)),
    )
    _install_next_request_throttle()

    from pdf2zh_next.translator.base_translator import BaseTranslator

    class _Settings:
        class translation:
            ignore_cache = True
            lang_in = "en"
            lang_out = "zh"

    class _Limiter:
        def __init__(self):
            self.waited = 0

        def wait(self, rate_limit_params=None):
            self.waited += 1

    class _Translator(BaseTranslator):
        name = "googletest"
        default_rpm = 60.0

        def do_translate(self, text, rate_limit_params=None):
            return "你好"

    limiter = _Limiter()
    _Translator(_Settings(), limiter)
    limiter.wait()

    assert throttled == [(60.0, "googletest")]
    assert limiter.waited == 1
