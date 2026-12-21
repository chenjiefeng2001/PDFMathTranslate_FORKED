"""并行 chunk 切分策略（自适应块大小）与共享 PDF 源文件。

旧实现恰好 ``workers`` 个块：负载不均、失败重试粒度是整块。新策略在
“目标块大小”和“至少用满 worker 数”之间取平衡；PDF 字节改为一次落盘、
各 worker 只读共享，避免每个 chunk 都 pickle 一整份文档。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_chunk_env(monkeypatch):
    monkeypatch.delenv("PDF2ZH_CHUNK_PAGES", raising=False)


class TestChunkPages:
    def test_empty(self):
        from pdf2zh.parallel.chunking import chunk_pages

        assert chunk_pages([], 4) == []

    def test_large_document_uses_target_size(self):
        from pdf2zh.parallel.chunking import chunk_pages

        pages = list(range(100))
        chunks = chunk_pages(pages, 4)

        assert [p for chunk in chunks for p in chunk] == pages, "必须保序且不丢页"
        assert len(chunks) == 7, "100 页 / 目标 16 → 7 块"
        assert max(len(c) for c in chunks) == 15

    def test_small_document_still_uses_every_worker(self):
        from pdf2zh.parallel.chunking import chunk_pages

        chunks = chunk_pages(list(range(10)), 4)

        assert len(chunks) == 4, "10 页不该只跑一个 worker"
        assert sorted(len(c) for c in chunks) == [1, 3, 3, 3]

    def test_env_override(self, monkeypatch):
        from pdf2zh.parallel.chunking import chunk_pages

        monkeypatch.setenv("PDF2ZH_CHUNK_PAGES", "8")
        chunks = chunk_pages(list(range(100)), 4)

        assert len(chunks) == 13
        assert max(len(c) for c in chunks) == 8

    def test_zero_restores_legacy_split(self, monkeypatch):
        from pdf2zh.parallel.chunking import chunk_pages

        monkeypatch.setenv("PDF2ZH_CHUNK_PAGES", "0")
        chunks = chunk_pages(list(range(10)), 4)

        assert [len(c) for c in chunks] == [2, 2, 2, 2, 2], "0 必须与旧行为一致"

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        from pdf2zh.parallel.chunking import chunk_pages

        monkeypatch.setenv("PDF2ZH_CHUNK_PAGES", "abc")

        assert len(chunk_pages(list(range(100)), 4)) == 7


class TestSharedSource:
    def test_reads_the_shared_path(self, tmp_path):
        from pdf2zh.parallel.chunk import ChunkTask
        from pdf2zh.parallel.worker import _chunk_source_bytes

        path = tmp_path / "source.pdf"
        path.write_bytes(b"%PDF-1.4 shared")
        task = ChunkTask(chunk_pages=(0,), fp_path=str(path))

        assert _chunk_source_bytes(task) == b"%PDF-1.4 shared"

    def test_falls_back_to_inline_bytes(self):
        from pdf2zh.parallel.chunk import ChunkTask
        from pdf2zh.parallel.worker import _chunk_source_bytes

        task = ChunkTask(chunk_pages=(0,), fp_bytes=b"inline")

        assert _chunk_source_bytes(task) == b"inline"

    def test_worker_translation_cache_is_a_singleton(self):
        """长驻 worker 内缓存只应创建一次（每 chunk 重开连接 + COUNT 是浪费）。"""
        from pdf2zh.parallel import worker

        assert worker._shared_translation_cache() is worker._shared_translation_cache()
