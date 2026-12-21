"""进程级翻译器复用（pdf2zh.translator.get_shared_translator）。

TranslateConverter 每个 chunk 构造一次翻译器；自适应分块后一本书约 60 个
chunk，固定成本会被放大。键必须覆盖所有影响行为的参数（envs、prompt、
ignore_cache、备用引擎链、配置修订号），否则“保存了新 key 却还在用旧实例”。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_registry():
    from pdf2zh.translator import _reset_shared_translators

    _reset_shared_translators()
    yield
    _reset_shared_translators()


def _counting_build(monkeypatch):
    from pdf2zh import translator

    built: list = []

    def fake_build(*args, **kwargs):
        built.append((args, kwargs))
        return object()

    monkeypatch.setattr(translator, "build_translator", fake_build)
    return built


def test_same_parameters_reuse_one_instance(monkeypatch):
    from pdf2zh.translator import get_shared_translator

    built = _counting_build(monkeypatch)
    first = get_shared_translator("google", "en", "zh")
    second = get_shared_translator("google", "en", "zh")

    assert first is second
    assert len(built) == 1


def test_different_envs_get_different_instances(monkeypatch):
    from pdf2zh.translator import get_shared_translator

    _counting_build(monkeypatch)
    a = get_shared_translator("openai", "en", "zh", envs={"OPENAI_API_KEY": "a"})
    b = get_shared_translator("openai", "en", "zh", envs={"OPENAI_API_KEY": "b"})

    assert a is not b


def test_config_revision_invalidates_the_cache(monkeypatch):
    from pdf2zh import translator
    from pdf2zh.translator import get_shared_translator

    _counting_build(monkeypatch)
    first = get_shared_translator("google", "en", "zh")
    assert get_shared_translator("google", "en", "zh") is first

    monkeypatch.setattr(
        translator.ConfigManager, "revision", classmethod(lambda cls: 999999)
    )
    assert (
        get_shared_translator("google", "en", "zh") is not first
    ), "配置变更后必须重建，否则新凭据永远不生效"


def test_registry_is_bounded(monkeypatch):
    from pdf2zh import translator
    from pdf2zh.translator import get_shared_translator

    monkeypatch.setattr(translator, "_SHARED_TRANSLATOR_MAX", 2)
    _counting_build(monkeypatch)
    for i in range(5):
        get_shared_translator("engine", "en", "zh", envs={"N": str(i)})

    assert len(translator._shared_translators) <= 2
