"""页面 → 并行 chunk 的切分策略。

旧实现 ``chunk_size = len(valid_pages) // workers`` 有两个问题：

1. **负载不均**：恰好 ``workers`` 个块，一块慢整本书就慢（尾部等待）。
2. **重试粒度粗**：一个块失败要整块重跑；959 页 / 4 worker 时一块 239 页，
   一次重试等于重翻 239 页。

新策略按目标块大小切分，但**至少保留 worker 数那么多块**（小文档仍能用满并发），
并可用 ``PDF2ZH_CHUNK_PAGES`` 调整；设为 ``0`` 回到旧行为。
"""

from __future__ import annotations

import math
import os
from typing import List, Sequence

#: 目标块大小（页）。16 页在“并行粒度/每块重建成本”之间折中：一个块在 worker
#: 内重建 translator、字体度量等固定成本，远小于一次重试整块的代价。
DEFAULT_CHUNK_PAGES = 16


def target_chunk_pages() -> int:
    """``PDF2ZH_CHUNK_PAGES``：默认 16；0 = 旧行为（总页数 // worker 数）。"""
    raw = (os.environ.get("PDF2ZH_CHUNK_PAGES") or "").strip()
    if not raw:
        return DEFAULT_CHUNK_PAGES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CHUNK_PAGES


def chunk_pages(pages: Sequence[int], workers: int) -> List[List[int]]:
    """把页号列表切成并行块（保序）。

    至少 ``min(workers, len(pages))`` 块，避免小文档只跑一个 worker；
    ``PDF2ZH_CHUNK_PAGES=0`` 时与旧行为逐字一致。
    """
    items = list(pages)
    if not items:
        return []
    workers = max(1, int(workers or 1))
    target = target_chunk_pages()
    if target <= 0:
        size = max(1, len(items) // workers)
    else:
        n_chunks = max(workers, math.ceil(len(items) / target))
        size = math.ceil(len(items) / n_chunks)
    return [items[i : i + size] for i in range(0, len(items), size)]
