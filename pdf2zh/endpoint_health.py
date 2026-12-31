"""跨进程端点健康状态（每端点熔断）。

背景
----
Google 匿名端点的失败是按“端点”发生的（同一出口 IP 下 ``/m`` 持续 429，
同域 JSON 端点仍可 200）。这个健康状态原先只存在翻译进程的内存 dict 里：
主进程冷却了 ``/m``，并行 worker 进程各自启动后仍会重新撞一次并再付一次
失败延迟。这里把轻量状态落到共享目录，供主进程 / 并行 worker / next 内核
共同读取、共同更新。

实现取舍
--------
- 只保存 ``{"failures", "until"}`` 两个字段，失败时写、成功时删除；
- 读路径按 ``(mtime_ns, size)`` 缓存，文件未变时不碰锁；跨进程更新后下一次
  ``is_available`` 自动看到新状态；
- 写路径用独立锁文件 + 临时文件 ``os.replace`` 原子替换（带重试，失败只放弃本次
  写入，绝不抛给调用方），避免读到半个 JSON；
- 抢锁超过 ``_LOCK_DEADLINE`` 时同样降级为无锁继续（见 ``_lock``）：状态只是冷却
  提示，丢一次记录远好过把整段译文判失败。
- 目录可用 ``PDF2ZH_ENDPOINT_HEALTH_DIR`` 覆盖（测试隔离用），默认放在系统
  临时目录的 ``pdf2zh_endpoint_health`` 下。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from typing import Dict, Tuple

from pdf2zh import atomic_state

logger = logging.getLogger(__name__)

#: 本地无锁读缓存：key -> (mtime_ns, size, failures, until)
_local_cache: "Dict[Tuple[str, str], Tuple[int, int, int, float]]" = {}
#: 目录名/键只用于测试隔离；实际进程内不需要频繁切换。
_DIR_NAME = "pdf2zh_endpoint_health"
_DIR_CACHE: dict[str, str] = {}
#: 抢锁死线（秒）。与 ``rate_limit._LOCK_DEADLINE`` 同值：批量 12 文件 × K=2
#: 时锁持有者可能正被 makedirs / 杀软扫描拖慢，5 s 不够（真实审计里 14 段译文
#: 因此被打死，其中 7 段栈在「已翻好、只是记成功」的 ``record_success``）。
_LOCK_DEADLINE = 15.0


def state_dir() -> str:
    """返回状态目录（按需创建）；环境变量可覆盖。"""
    raw = (os.environ.get("PDF2ZH_ENDPOINT_HEALTH_DIR") or "").strip()
    directory = raw or os.path.join(tempfile.gettempdir(), _DIR_NAME)
    cached = _DIR_CACHE.get(directory)
    if cached is not None and os.path.isdir(cached):
        return cached
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), _DIR_NAME)
        os.makedirs(fallback, exist_ok=True)
        _DIR_CACHE[directory] = fallback
        return fallback
    _DIR_CACHE[directory] = directory
    return directory


def _file_stem(key: str) -> str:
    return (
        "ep-" + hashlib.sha256(str(key or "default").encode("utf-8")).hexdigest()[:24]
    )


def _paths(directory: str, key: str) -> Tuple[str, str]:
    stem = _file_stem(key)
    return os.path.join(directory, stem + ".json"), os.path.join(
        directory, stem + ".lock"
    )


def _lock(handle) -> bool:
    """尽力抢锁；超时/权限错误返回 ``False``，调用方降级为无锁。

    端点健康状态只承载「这个端点还要冷却多久」。抢不到锁只意味着本轮少记一次
    冷却，而把 ``OSError``（``WinError 5`` / ``Errno 13``）抛出去会让整段译文被判
    失败——12 文件批量审计里 14 段是这样丢的，其中 7 段是「译文已经拿到，只是
    ``record_success`` 没抢到锁」。见 ``rate_limit._lock`` 同样的取舍。
    """
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        deadline = time.monotonic() + _LOCK_DEADLINE
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if time.monotonic() > deadline:
                    logger.debug("endpoint-health lock timeout; continuing unlocked")
                    return False
                time.sleep(0.005)
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return True
    except OSError:  # pragma: no cover -- 非 Windows 罕见
        logger.debug("endpoint-health flock failed; continuing unlocked")
        return False


def _unlock(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:  # pragma: no cover
            pass
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _locked(directory: str, key: str):
    """加锁后 yield 状态路径；抢不到锁时降级为无锁（写仍是原子替换）。"""
    state_path, lock_path = _paths(directory, key)
    try:
        lock = open(lock_path, "a+b")
    except OSError:
        # 连锁文件都打不开（权限 / 杀软）时同样降级，绝不把异常带给调用方。
        logger.debug("endpoint-health lock file unavailable; continuing unlocked")
        yield state_path
        return
    with lock:
        if os.name == "nt" and lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        acquired = False
        try:
            acquired = _lock(lock)
        except OSError:  # pragma: no cover -- _lock 自身已改为返回 bool
            logger.debug("endpoint-health lock failed; continuing unlocked")
        try:
            yield state_path
        finally:
            if acquired:
                _unlock(lock)


def _read_state(path: str) -> Tuple[int, float]:
    try:
        with open(path, "r", encoding="ascii") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 0, 0.0
    if not isinstance(data, dict):
        return 0, 0.0
    try:
        failures = max(0, int(data.get("failures") or 0))
        until = float(data.get("until") or 0.0)
    except (TypeError, ValueError):
        return 0, 0.0
    return failures, until


def _write_state(path: str, failures: int, until: float) -> bool:
    """原子写状态；Windows 竞态下重试后放弃，**绝不抛异常**。

    ``os.replace`` 在目标文件被并发读者持有时返回 ``WinError 5``。这个写入是
    「尽力而为」的冷却记录：失败只意味着端点少冷却一轮，而抛出去会让整段译文
    被判失败（真实故障见 ``atomic_state`` 模块 docstring）。返回 False 表示已放弃。
    """
    payload = json.dumps({"failures": failures, "until": until})
    return atomic_state.write_text_atomic(path, payload, prefix=".ep-")


def is_available(key: str) -> bool:
    """端点当前是否可尝试（位于冷却期内返回 ``False``）。"""
    directory = state_dir()
    state_path, _lock_path = _paths(directory, key)
    cache_key = (directory, str(key))
    try:
        stat = os.stat(state_path)
    except OSError:
        _local_cache.pop(cache_key, None)
        return True

    cached = _local_cache.get(cache_key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return time.time() >= cached[3]

    failures, until = _read_state(state_path)
    # 为了不把无锁读到的半成品/更新竞态当成坏状态：即使文件损坏也只按
    # “可尝试”处理；写路径是原子替换，正常不会出现这种情况。
    _local_cache[cache_key] = (stat.st_mtime_ns, stat.st_size, failures, until)
    return time.time() >= until


def record_failure(
    key: str,
    *,
    base_cooldown: float = 30.0,
    max_cooldown: float = 900.0,
) -> Tuple[int, float]:
    """记录一次端点失败并写入指数冷却；返回 ``(failures, cooldown)``。"""
    directory = state_dir()
    with _locked(directory, key) as state_path:
        failures, _old_until = _read_state(state_path)
        failures += 1
        cooldown = min(
            float(max_cooldown),
            float(base_cooldown) * (2 ** max(0, failures - 1)),
        )
        _write_state(state_path, failures, time.time() + cooldown)
    _local_cache.pop((directory, str(key)), None)
    return failures, cooldown


def record_success(key: str) -> None:
    """端点成功：清除冷却状态。"""
    directory = state_dir()
    state_path, _lock_path = _paths(directory, key)
    with _locked(directory, key):
        try:
            os.remove(state_path)
        except OSError:
            pass
    _local_cache.pop((directory, str(key)), None)


def reset() -> None:
    """清空内存缓存并删除当前目录下的端点状态文件（测试/手动重置）。"""
    directory = state_dir()
    _local_cache.clear()
    try:
        for name in os.listdir(directory):
            if name.startswith("ep-") and name.endswith(".json"):
                try:
                    os.remove(os.path.join(directory, name))
                except OSError:
                    pass
    except OSError:
        pass


def snapshot() -> Dict[str, Dict[str, float]]:
    """读取当前目录下所有端点状态（诊断用，按内部文件 stem 遮蔽）。"""
    directory = state_dir()
    out: Dict[str, Dict[str, float]] = {}
    try:
        names = [
            n
            for n in os.listdir(directory)
            if n.startswith("ep-") and n.endswith(".json")
        ]
    except OSError:
        return out
    for name in names:
        failures, until = _read_state(os.path.join(directory, name))
        out[name[: -len(".json")]] = {"failures": failures, "until": until}
    return out
