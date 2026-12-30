"""跨进程状态文件的安全落盘辅助。

为什么单独抽一个模块
--------------------
``pdf2zh.endpoint_health`` 与 ``pdf2zh.rate_limit`` 都要在多进程/多线程下共享
一个「尽力而为」的状态目录。Windows 上 ``os.replace`` 成功需要**目标文件**可被
删除，而并发读者用 ``open(path)`` 持有句柄（未带 ``FILE_SHARE_DELETE``）时
``MoveFileEx`` 会返回 ``WinError 5``。真实故障（桌面端 12 文件、K=2 批量）：

    PermissionError: [WinError 5] Access is denied:
    '...\\pdf2zh_endpoint_health\\.ep-ylglafom.tmp' ->
    '...\\pdf2zh_endpoint_health\\ep-bc599e5a57aa1007711e952f.json'

该异常一路冒泡到 translator，BabelDOC 把整段译文记成失败并保留原文。状态文件
只承载「冷却多久 / 速率系数」，丢一次写入最多让节流少生效一轮 —— 绝不能因此
丢一段译文。所以这里的约定是：**重试，然后吞掉，永远不抛**。
"""

from __future__ import annotations

import logging
import os
import tempfile
import time

logger = logging.getLogger(__name__)

#: 重试次数与退避（秒）。总预算约 0.3 s：只为躲过杀软扫描/句柄释放的瞬时窗口。
_DEFAULT_ATTEMPTS = 5
_BASE_DELAY = 0.02
_MAX_DELAY = 0.15


def replace_with_retry(
    tmp: str, path: str, *, attempts: int = _DEFAULT_ATTEMPTS
) -> bool:
    """原子替换 ``tmp`` → ``path``；失败重试，最终失败返回 ``False``（不抛）。

    Args:
        tmp: 已写好的临时文件路径。
        path: 目标路径。
        attempts: 最多尝试次数（>=1）。

    Returns:
        True 表示替换成功；False 表示已放弃（调用方负责清理 tmp）。
    """
    delay = _BASE_DELAY
    total = max(1, int(attempts))
    for attempt in range(1, total + 1):
        try:
            os.replace(tmp, path)
            return True
        except OSError as exc:
            if attempt >= total:
                logger.debug(
                    "atomic replace failed after %d attempt(s): %s -> %s (%s)",
                    attempt,
                    tmp,
                    path,
                    exc,
                )
                return False
            time.sleep(delay)
            delay = min(_MAX_DELAY, delay * 2)
    return False


def write_text_atomic(
    path: str,
    text: str,
    *,
    prefix: str = ".state-",
    attempts: int = _DEFAULT_ATTEMPTS,
) -> bool:
    """用临时文件 + 重试替换写入 ``path``；失败返回 ``False``（不抛）。"""
    directory = os.path.dirname(path) or "."
    try:
        fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return replace_with_retry(tmp, path, attempts=attempts)
    except OSError:
        return False
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
