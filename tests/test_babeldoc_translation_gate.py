"""BabelDOC 适配层的失败门禁测试。

为什么需要它
-----------
BabelDOC 的 ``il_translator.translate_paragraph`` 对**每一段**都
``except Exception: return`` —— 限流/断网时整本书会"成功"跑完，输出一份
原文 PDF，退出码还是 0。用户看到的不是报错，而是"翻译没反应"。

所以适配层必须自己计数，并在任务结束时把关：

* 连续限流达到阈值 → 主动取消 BabelDOC（不再磨剩下的几千段）；
* 任务结束但 0 段成功 → 抛出任务级错误（限流用
  :class:`TranslationRateLimitError`，让引擎冷却逻辑也能识别）。

这些用例不启动 BabelDOC 管线，只验证桥接器与门禁本身。
"""

import pytest

from pdf2zh.babeldoc_adapter import (
    _raise_if_babeldoc_translation_failed,
    _should_preflight,
    make_babeldoc_translator,
)
from pdf2zh.translator import TranslationRateLimitError


class _Inner:
    """按脚本依次返回/抛出的假 pdf2zh 翻译器。"""

    name = "google"

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def translate(self, text, ignore_cache=False):
        self.calls.append((text, ignore_cache))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def add_cache_impact_parameters(self, key, value):
        pass

    def do_translate(self, text):
        return self.translate(text)


def _rate_limited(message="rate-limited (HTTP 429 / CAPTCHA blocked)"):
    return TranslationRateLimitError(message)


def test_wrapper_counts_successes_and_failures():
    inner = _Inner("你好", RuntimeError("upstream outage"))
    wrapper = make_babeldoc_translator(inner, "en", "zh")

    assert wrapper.translate("hello") == "你好"
    with pytest.raises(RuntimeError):
        wrapper.translate("world")

    stats = wrapper.stats()
    assert stats["attempted"] == 2
    assert stats["succeeded"] == 1
    assert stats["failed"] == 1
    assert stats["rate_limit_failures"] == 0
    assert stats["upstream_aborted"] is False
    assert "upstream outage" in stats["last_error"]


def test_empty_output_counts_as_failure():
    """空串不能算成功 —— 否则 0 段失败的门禁会被"成功"骗过去。"""
    wrapper = make_babeldoc_translator(_Inner("   "), "en", "zh")

    with pytest.raises(ValueError):
        wrapper.translate("hello")

    stats = wrapper.stats()
    assert stats["failed"] == 1
    assert stats["succeeded"] == 0


def test_consecutive_rate_limits_abort_the_pipeline(monkeypatch):
    monkeypatch.setenv("PDF2ZH_BABELDOC_RATE_LIMIT_ABORT", "2")
    inner = _Inner(_rate_limited(), _rate_limited(), _rate_limited())
    wrapper = make_babeldoc_translator(inner, "en", "zh")
    aborts = []
    wrapper.on_rate_limit_abort = lambda: aborts.append(1)

    for _ in range(3):
        with pytest.raises(TranslationRateLimitError):
            wrapper.translate("hello")

    stats = wrapper.stats()
    assert stats["rate_limit_failures"] == 3
    assert stats["upstream_aborted"] is True
    assert "429" in stats["abort_reason"]
    assert aborts == [1], "取消回调应当只触发一次"


def test_non_rate_limit_failure_resets_the_streak(monkeypatch):
    """偶发失败不应把"连续限流"计数堆到阈值。"""
    monkeypatch.setenv("PDF2ZH_BABELDOC_RATE_LIMIT_ABORT", "2")
    inner = _Inner(
        _rate_limited(),
        RuntimeError("parse error"),
        _rate_limited(),
        _rate_limited(),  # 这才是连续的第 2 次
    )
    wrapper = make_babeldoc_translator(inner, "en", "zh")
    aborts = []
    wrapper.on_rate_limit_abort = lambda: aborts.append(1)

    for _ in range(3):
        with pytest.raises((TranslationRateLimitError, RuntimeError)):
            wrapper.translate("hello")
    assert wrapper.stats()["upstream_aborted"] is False
    assert aborts == []

    with pytest.raises(TranslationRateLimitError):
        wrapper.translate("hello")
    assert wrapper.stats()["upstream_aborted"] is True
    assert aborts == [1]


def test_preflight_maps_rate_limit_and_generic_failures():
    wrapper = make_babeldoc_translator(_Inner(_rate_limited()), "en", "zh")
    with pytest.raises(TranslationRateLimitError):
        wrapper.preflight()

    wrapper = make_babeldoc_translator(_Inner(RuntimeError("boom")), "en", "zh")
    with pytest.raises(RuntimeError, match="preflight"):
        wrapper.preflight()

    wrapper = make_babeldoc_translator(_Inner(""), "en", "zh")
    with pytest.raises(RuntimeError, match="no output"):
        wrapper.preflight()


def test_preflight_uses_an_uncached_probe():
    """探测必须绕开缓存：命中上次缓存等于没探。"""
    inner = _Inner("你好")
    wrapper = make_babeldoc_translator(inner, "en", "zh")

    wrapper.preflight()

    assert inner.calls == [("Hello", True)]


def test_should_preflight_only_anonymous_engines_by_default(monkeypatch):
    monkeypatch.delenv("PDF2ZH_BABELDOC_PREFLIGHT", raising=False)
    assert _should_preflight("google") is True
    assert _should_preflight("bing") is True
    assert _should_preflight("google:free") is True
    assert _should_preflight("openai") is False

    monkeypatch.setenv("PDF2ZH_BABELDOC_PREFLIGHT", "1")
    assert _should_preflight("openai") is True

    monkeypatch.setenv("PDF2ZH_BABELDOC_PREFLIGHT", "0")
    assert _should_preflight("google") is False


def test_gate_passes_when_some_segments_succeeded():
    wrapper = make_babeldoc_translator(_Inner("你好", RuntimeError("x")), "en", "zh")
    wrapper.translate("a")
    with pytest.raises(RuntimeError):
        wrapper.translate("b")

    _raise_if_babeldoc_translation_failed(wrapper, "google")  # 不应抛


def test_gate_rejects_zero_success_rate_limited_run(monkeypatch):
    monkeypatch.setenv("PDF2ZH_BABELDOC_RATE_LIMIT_ABORT", "10")
    wrapper = make_babeldoc_translator(
        _Inner(_rate_limited(), _rate_limited()), "en", "zh"
    )
    for _ in range(2):
        with pytest.raises(TranslationRateLimitError):
            wrapper.translate("a")

    with pytest.raises(TranslationRateLimitError, match="0/2"):
        _raise_if_babeldoc_translation_failed(wrapper, "google")


def test_gate_rejects_zero_success_generic_run(monkeypatch):
    monkeypatch.setenv("PDF2ZH_BABELDOC_RATE_LIMIT_ABORT", "10")
    wrapper = make_babeldoc_translator(_Inner(RuntimeError("boom")), "en", "zh")
    with pytest.raises(RuntimeError):
        wrapper.translate("a")

    with pytest.raises(RuntimeError, match="0/1"):
        _raise_if_babeldoc_translation_failed(wrapper, "google")


def test_gate_lets_user_cancellation_through():
    """用户主动取消不是翻译失败：没有错误弹窗，也不该冷却引擎。"""
    wrapper = make_babeldoc_translator(_Inner(RuntimeError("boom")), "en", "zh")
    with pytest.raises(RuntimeError):
        wrapper.translate("a")

    _raise_if_babeldoc_translation_failed(wrapper, "google", user_cancelled=True)


def test_gate_still_fails_when_upstream_aborted_even_if_cancelled(monkeypatch):
    """限流触发的取消本质上仍是失败 —— 不能伪装成用户取消。"""
    monkeypatch.setenv("PDF2ZH_BABELDOC_RATE_LIMIT_ABORT", "1")
    wrapper = make_babeldoc_translator(_Inner(_rate_limited()), "en", "zh")
    with pytest.raises(TranslationRateLimitError):
        wrapper.translate("a")

    with pytest.raises(TranslationRateLimitError):
        _raise_if_babeldoc_translation_failed(wrapper, "google", user_cancelled=True)
