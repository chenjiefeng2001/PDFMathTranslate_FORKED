"""翻译缓存生命周期：进程内 LRU、统计、按行裁剪、清空。

背景：legacy 缓存（``~/.cache/pdf2zh/cache.v1.db``）没有任何淘汰机制，
实测本机 1.28 GB / 547,202 行；查询 p99 15ms。本模块验证：
- 重复文本走进程内 LRU，不再查 SQLite；
- 统计/裁剪/清空的行为与边界（保留最新行、max_rows=0 清空）。
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def cache_mod():
    from pdf2zh import cache

    cache.TranslationCache.clear_memo()
    yield cache
    cache.TranslationCache.clear_memo()


def _fill(mod, n=10):
    c = mod.TranslationCache("lifecycle-test", {"t": 1})
    for i in range(n):
        c.set(f"text-{i}", f"译文-{i}")
    # 写入是攒批提交的：断言 DB 行数前显式落盘。
    mod.flush_translation_cache()
    return c


def test_memo_serves_repeated_reads_without_sqlite(cache_mod):
    c = _fill(cache_mod, 3)
    assert c.get("text-1") == "译文-1"

    # 直接从库里删掉：只有 LRU 命中才能再拿到
    cache_mod._TranslationCache.delete().where(
        cache_mod._TranslationCache.original_text == "text-1"
    ).execute()
    assert c.get("text-1") == "译文-1", "LRU 命中不该再查 SQLite"

    cache_mod.TranslationCache.clear_memo()
    assert c.get("text-1") is None, "清空 LRU 后应回落到 SQLite（已删除 → 未命中）"


def test_stats_reports_rows_and_size(cache_mod):
    _fill(cache_mod, 5)
    stats = cache_mod.cache_stats()
    assert stats["rows"] >= 5
    assert stats["size_bytes"] > 0
    assert stats["db_path"].endswith("cache.v1.db")


def test_prune_keeps_the_newest_rows(cache_mod):
    _fill(cache_mod, 10)
    result = cache_mod.prune_translation_cache(max_rows=4)

    assert result["after"]["rows"] == 4
    assert result["deleted"] >= 6
    remaining = [
        r.original_text
        for r in cache_mod._TranslationCache.select().order_by(
            cache_mod._TranslationCache.id
        )
    ]
    assert remaining[-1] == "text-9", remaining


def test_prune_zero_keeps_nothing(cache_mod):
    _fill(cache_mod, 3)
    result = cache_mod.prune_translation_cache(max_rows=0)
    assert result["after"]["rows"] == 0


def test_clear_empties_the_cache(cache_mod):
    _fill(cache_mod, 3)
    result = cache_mod.clear_translation_cache()

    assert result["after"]["rows"] == 0
    assert result["deleted"] >= 3
    assert len(cache_mod.TranslationCache._memo) == 0


def test_automatic_retention_bounds_growth(cache_mod, monkeypatch):
    """写入热路径上按 id 区间淘汰：不做 COUNT，默认上限可配。"""
    monkeypatch.setenv("PDF2ZH_CACHE_MAX_ROWS", "5")
    monkeypatch.setattr(cache_mod, "_RETENTION_CHECK_EVERY", 1)

    _fill(cache_mod, 10)

    remaining = cache_mod._TranslationCache.select().count()
    assert remaining <= 5, f"缓存没有被自动淘汰：{remaining} 行"
    newest = (
        cache_mod._TranslationCache.select()
        .order_by(cache_mod._TranslationCache.id.desc())
        .first()
    )
    assert newest.original_text == "text-9", "应保留最新的行"


def test_retention_can_be_disabled(cache_mod, monkeypatch):
    monkeypatch.setenv("PDF2ZH_CACHE_MAX_ROWS", "0")
    monkeypatch.setattr(cache_mod, "_RETENTION_CHECK_EVERY", 1)

    _fill(cache_mod, 10)

    assert cache_mod._TranslationCache.select().count() >= 10


def test_writes_are_batched_until_flush(cache_mod):
    """每段一次 commit 会在大库 + 多 worker 下争锁；攒批提交后一次性落盘。"""
    cache_mod.flush_translation_cache()
    before = cache_mod._TranslationCache.select().count()
    c = cache_mod.TranslationCache("batch-test", {})
    for i in range(3):
        c.set(f"pending-{i}", f"待写-{i}")

    assert cache_mod._TranslationCache.select().count() == before, "写入没有攒批"

    written = cache_mod.flush_translation_cache()
    assert written >= 3
    assert cache_mod._TranslationCache.select().count() >= before + 3


def test_tests_never_touch_the_real_user_cache():
    """回归：cache.py 在导入时绑定 SQLite 文件，conftest 必须在导入前设好
    PDF2ZH_CACHE_DIR，否则缓存维护用例会清空用户真实缓存（已发生过一次）。"""
    from pathlib import Path

    from pdf2zh import cache

    real = Path.home() / ".cache" / "pdf2zh" / "cache.v1.db"
    bound = Path(str(cache.db.database)).resolve() if cache.db.database else None
    assert bound is not None, "测试进程没有绑定缓存库"
    assert bound != real.resolve(), (
        f"测试进程绑定到了用户真实缓存库：{bound}；"
        "conftest 必须在导入 pdf2zh 之前设置 PDF2ZH_CACHE_DIR"
    )
