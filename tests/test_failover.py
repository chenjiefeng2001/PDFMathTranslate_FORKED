"""引擎故障转移链（pdf2zh.failover）。

目标不是“多引擎都成功”，而是失败时的**有界**转移：
- 主引擎成功就绝不碰备用；
- 失败引擎进入冷却，后续段落不再反复撞它；
- 全部失败时错误信息保留每个引擎的原因；
- 启动期缺凭据的引擎被跳过，而不是让整个任务起不来。
"""

from __future__ import annotations

import pytest
import requests


@pytest.fixture(autouse=True)
def _clean_cooldowns():
    from pdf2zh.failover import reset_cooldowns

    reset_cooldowns()
    yield
    reset_cooldowns()


class _FakeEngine:
    def __init__(self, spec, outcome, calls):
        self.spec = spec
        self.outcome = outcome
        self.calls = calls
        self.lang_in = "en"
        self.lang_out = "zh"
        self.cache = f"cache-{spec}"
        self.max_input_chars = 1000 if spec == "small" else 0
        self.default_rpm = 60.0 if spec == "google" else 0.0

    def translate(self, text, ignore_cache=False):
        self.calls.append((self.spec, text))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _chain(specs, outcomes):
    from pdf2zh.failover import FailoverTranslator

    calls = []

    def factory(spec, lang_in, lang_out, envs=None, prompt=None, ignore_cache=False):
        return _FakeEngine(spec, outcomes[spec], calls)

    return (
        FailoverTranslator(specs, factory=factory, lang_in="en", lang_out="zh"),
        calls,
    )


def test_parse_engine_chain_dedupes_and_keeps_order():
    from pdf2zh.failover import parse_engine_chain

    assert parse_engine_chain("google", "bing, deepl|google") == [
        "google",
        "bing",
        "deepl",
    ]


def test_primary_success_never_touches_fallbacks():
    chain, calls = _chain(["a", "b"], {"a": "A", "b": "B"})
    assert chain.translate("x") == "A"
    assert calls == [("a", "x")]
    assert chain.engine_used() == "a"


def test_fallback_is_used_when_primary_fails():
    chain, calls = _chain(["a", "b"], {"a": requests.ConnectionError("down"), "b": "B"})
    assert chain.translate("x") == "B"
    assert [c[0] for c in calls] == ["a", "b"]
    assert chain.engine_used() == "b"


def test_failed_engine_enters_cooldown():
    chain, calls = _chain(["a", "b"], {"a": RuntimeError("boom"), "b": "B"})
    chain.translate("x")
    chain.translate("y")
    # 第二次不该再撞 a（冷却期内）
    assert [c[0] for c in calls] == ["a", "b", "b"]


def test_empty_output_counts_as_failure():
    chain, _ = _chain(["a", "b"], {"a": "   ", "b": "B"})
    assert chain.translate("x") == "B"


def test_all_engines_failing_raises_with_each_reason():
    chain, _ = _chain(
        ["a", "b"], {"a": RuntimeError("first"), "b": RuntimeError("second")}
    )
    with pytest.raises(RuntimeError) as ctx:
        chain.translate("x")
    message = str(ctx.value)
    assert "first" in message and "second" in message


def test_unconstructible_primary_falls_through_at_startup():
    from pdf2zh.failover import FailoverTranslator

    calls = []

    def factory(spec, *args, **kwargs):
        if spec == "broken":
            raise ValueError("missing key")
        return _FakeEngine(spec, "OK", calls)

    chain = FailoverTranslator(
        ["broken", "b"], factory=factory, lang_in="en", lang_out="zh"
    )
    assert chain.translate("x") == "OK"
    assert chain.lang_in == "en"
    assert chain.cache == "cache-b", "属性应委托给首个可用引擎"


def test_all_unconstructible_raises():
    from pdf2zh.failover import FailoverTranslator

    def factory(spec, *args, **kwargs):
        raise ValueError(f"no {spec}")

    with pytest.raises(RuntimeError, match="no translation engine"):
        FailoverTranslator(["a", "b"], factory=factory, lang_in="en", lang_out="zh")


def test_max_input_chars_tracks_constructed_engines():
    chain, _ = _chain(["big", "small"], {"big": RuntimeError("x"), "small": "B"})
    assert chain.max_input_chars == 0, "备用引擎尚未构造时无从得知"
    chain.translate("x")  # big 失败 → small 被构造
    assert chain.max_input_chars == 1000


def test_fallback_spec_reads_env_when_config_is_empty(monkeypatch):
    from pdf2zh import translator

    monkeypatch.setattr(translator.ConfigManager, "get", lambda key, default=None: None)
    monkeypatch.setenv("PDF2ZH_FALLBACK_ENGINES", "bing,deepl")
    assert translator._fallback_engine_spec() == "bing,deepl"


def test_build_translator_wraps_when_fallback_is_configured(monkeypatch):
    from pdf2zh import translator
    from pdf2zh.failover import FailoverTranslator

    monkeypatch.setattr(translator, "_fallback_engine_spec", lambda: "bing")
    built = translator.build_translator("google", "en", "zh")
    assert isinstance(built, FailoverTranslator)
    assert built.engine_specs() == ["google", "bing"]


def test_build_translator_without_fallback_returns_plain_engine(monkeypatch):
    from pdf2zh import translator

    monkeypatch.setattr(translator, "_fallback_engine_spec", lambda: "")
    built = translator.build_translator("google", "en", "zh")
    assert type(built).__name__ == "GoogleTranslator"
