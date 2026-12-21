"""跨进程同文本翻译合并（single-flight）。

进程内合并（``translator._inflight_calls``）只覆盖同一进程的线程；并行页
worker 是独立进程，同一段文本（页眉/页脚/图表标题/重复引用）仍会在每个
worker 各翻一次。这里用共享目录里的锁文件 + 结果文件做**有界**的跨进程合并：

    join(key)
      ├─ 抢到锁 → owner：先看是否有刚写好的结果，否则自己翻译并 publish
      ├─ 抢不到 → waiter：轮询结果文件，拿到即复用
      └─ 超时   → fallback：不再等待，自己翻译（绝不无限挂起）

不变量
------
- 结果文件带时间戳，超过 TTL 视为过期，绝不把陈旧译文当新结果；
- owner 失败/退出会释放锁，等待者超时后可自行翻译，不会死锁；
- 等待有上限（``PDF2ZH_INFLIGHT_TIMEOUT``，默认 60s），LLM 长请求超时后
  最多重复一次请求，而不是整篇卡死；
- 只在缓存未命中时使用，命中路径完全不碰文件。

开关
----
- ``PDF2ZH_INFLIGHT_CROSS_PROCESS=1`` 开启（**默认关闭**：实测每次未命中
  约 12ms 的文件锁+写盘，本地引擎不划算；网络/批量任务收益更大）；
- ``PDF2ZH_INFLIGHT_DIR``：状态目录（默认系统临时目录下 ``pdf2zh_inflight``）；
- ``PDF2ZH_INFLIGHT_TIMEOUT``：最长等待秒数（默认 60）；
- ``PDF2ZH_INFLIGHT_TTL``：结果可复用的最长时间（默认 600s）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from typing import Optional

from pdf2zh import filelock

logger = logging.getLogger(__name__)

_result_ttl_default = 600.0
_last_cleanup = 0.0
_DIR_CACHE: dict[str, str] = {}


def enabled() -> bool:
    """默认关闭；``PDF2ZH_INFLIGHT_CROSS_PROCESS=1`` 开启。"""
    return os.environ.get("PDF2ZH_INFLIGHT_CROSS_PROCESS", "0") == "1"


def state_dir() -> str:
    raw = (os.environ.get("PDF2ZH_INFLIGHT_DIR") or "").strip()
    directory = raw or os.path.join(tempfile.gettempdir(), "pdf2zh_inflight")
    cached = _DIR_CACHE.get(directory)
    if cached is not None and os.path.isdir(cached):
        return cached
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "pdf2zh_inflight")
        os.makedirs(fallback, exist_ok=True)
        _DIR_CACHE[directory] = fallback
        return fallback
    _DIR_CACHE[directory] = directory
    return directory


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def timeout_seconds() -> float:
    return _env_float("PDF2ZH_INFLIGHT_TIMEOUT", 60.0)


def result_ttl() -> float:
    return _env_float("PDF2ZH_INFLIGHT_TTL", _result_ttl_default)


def _paths(directory: str, key: str) -> tuple[str, str]:
    stem = hashlib.sha256(str(key).encode("utf-8", "replace")).hexdigest()[:32]
    return (
        os.path.join(directory, stem + ".result"),
        os.path.join(directory, stem + ".lock"),
    )


def _read_result(path: str) -> Optional[str]:
    """读取仍然新鲜的结果；过期/损坏一律按没有处理。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        age = time.time() - float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > result_ttl():
        return None
    value = data.get("value")
    return value if isinstance(value, str) else None


def _write_result(path: str, value: str) -> None:
    """原地写结果文件（读者对半成品 JSON 按“暂无结果”处理，稍后重试）。

    不用 mkstemp + os.replace：Windows 上每次替换实测约 5ms（杀软/索引），
    而这里的结果只是可再生的缓存，读到半截最多多等一轮 20ms 轮询。
    """
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"value": value, "ts": time.time()}, fh, ensure_ascii=False)


def _maybe_cleanup(directory: str) -> None:
    """低频清理过期结果文件，避免目录随不同文本无限增长。"""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < 300.0:
        return
    _last_cleanup = now
    cutoff = now - max(3600.0, result_ttl() * 2)
    try:
        for name in os.listdir(directory):
            if not name.endswith(".result"):
                continue
            path = os.path.join(directory, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


class InFlightLease:
    """``join`` 的结果：owner 持锁，reuse 带共享译文，fallback 不参与。"""

    __slots__ = ("mode", "shared", "_handle", "_key")

    def __init__(
        self,
        mode: str,
        shared: Optional[str] = None,
        handle=None,
        key: str = "",
    ) -> None:
        self.mode = mode
        self.shared = shared
        self._handle = handle
        self._key = key

    def publish(self, value: str) -> None:
        """owner 成功后广播结果；其它模式是 no-op。"""
        if self.mode != "owner" or not self._key:
            return
        try:
            directory = state_dir()
            result_path, _lock_path = _paths(directory, self._key)
            _write_result(result_path, value)
            _maybe_cleanup(directory)
        except Exception as exc:  # noqa: BLE001 -- 广播失败只是少一次优化
            logger.debug("inflight publish failed: %s", exc)

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            filelock.unlock(handle)
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self) -> "InFlightLease":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def join(key: str, timeout: Optional[float] = None) -> InFlightLease:
    """加入某文本的跨进程合并：owner / reuse / fallback。

    等待者不会持有锁；owner 进程崩溃后锁随句柄关闭释放，等待者可接管。
    """
    if not enabled():
        return InFlightLease("fallback")
    timeout = timeout_seconds() if timeout is None else max(0.0, timeout)
    directory = state_dir()
    result_path, lock_path = _paths(directory, key)
    # 快路径：已有新鲜结果时连锁文件都不必打开（重命中最常见）。
    shared = _read_result(result_path)
    if shared is not None:
        return InFlightLease("reuse", shared)
    try:
        handle = open(lock_path, "a+b")
    except OSError as exc:
        logger.debug("inflight lock open failed: %s", exc)
        return InFlightLease("fallback")
    filelock.ensure_lock_byte(handle)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if filelock.lock(handle, blocking=False):
                shared = _read_result(result_path)
                if shared is not None:
                    filelock.unlock(handle)
                    handle.close()
                    return InFlightLease("reuse", shared)
                return InFlightLease("owner", handle=handle, key=key)
            shared = _read_result(result_path)
            if shared is not None:
                handle.close()
                return InFlightLease("reuse", shared)
            if time.monotonic() >= deadline:
                handle.close()
                return InFlightLease("fallback")
            time.sleep(0.02)
    except BaseException:
        try:
            filelock.unlock(handle)
        finally:
            handle.close()
        raise


def reset() -> None:
    """清理当前目录下的结果文件（测试隔离）。"""
    global _last_cleanup
    _last_cleanup = 0.0
    directory = state_dir()
    try:
        for name in os.listdir(directory):
            if name.endswith(".result"):
                try:
                    os.remove(os.path.join(directory, name))
                except OSError:
                    pass
    except OSError:
        pass
