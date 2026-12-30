"""跨进程的每引擎请求节流（文件锁 + 状态文件，带自适应退避）。

为什么需要
----------
``pdf2zh.translator._throttle`` 的 ``_last_request_at`` 是模块级变量：
并行页 worker 是独立进程，每个进程各有一份 → 实际 RPM = 配置值 × 进程数；
批量并发（K 个文件）再乘 K。用户设 60 RPM 以为在保护出口 IP，实际可以打到
上千 RPM，然后整本书被限流。

做法
----
每个引擎一个状态文件（``{"last": 下次允许发送的时间戳, "factor": 速率系数}``）
+ 一个锁文件：

    with 锁:
        start = max(now, last + interval / factor)
        last = start
        factor = min(1.0, factor * 1.01)      # 每次预约缓慢恢复
    sleep(start - now)

- 主进程 / 并行 worker / next 内核共享同一份预算；
- 临界区只有一次读 + 一次写，实测亚毫秒，相对网络 I/O 可忽略；
- 以引擎名为键：不同服务商互不拖累。

自适应（AIMD）
--------------
服务端真的回 429 时由调用方调 :func:`note_rate_limited`：速率系数减半，
下一次预约的间隔翻倍。之后每次预约 +1% 缓慢恢复，避免“被限流一次就永久变慢”。
退避是乘法、恢复是加法，正是 TCP 拥塞控制里最难被震荡击穿的那一组。

开关
----
- ``PDF2ZH_RATE_CROSS_PROCESS=0``：关闭，回落到进程内节流（测试默认）。
- ``PDF2ZH_RATE_DIR``：状态目录（默认 ``%TEMP%/pdf2zh_rate``，测试隔离用）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager

from pdf2zh import atomic_state

logger = logging.getLogger(__name__)

#: 速率系数下限：最多把速率压到 5%（间隔 ×20），再低不如直接失败。
_MIN_FACTOR = 0.05
#: 每次成功预约后的恢复步长（乘性）。
_RECOVER_STEP = 1.01
#: 抢锁死线（秒）：批量并发时锁持有者可能正被文件系统/杀软拖慢。
_LOCK_DEADLINE = 15.0


_DIR_CACHE: dict[str, str] = {}


def rate_dir() -> str:
    """状态目录（按需创建；按环境变量值缓存，避免每次预约都 makedirs/stat）。"""
    raw = (os.environ.get("PDF2ZH_RATE_DIR") or "").strip()
    directory = raw or os.path.join(tempfile.gettempdir(), "pdf2zh_rate")
    cached = _DIR_CACHE.get(directory)
    if cached is not None and os.path.isdir(cached):
        return cached
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "pdf2zh_rate")
        os.makedirs(fallback, exist_ok=True)
        _DIR_CACHE[directory] = fallback
        return fallback
    _DIR_CACHE[directory] = directory
    return directory


def cross_process_enabled() -> bool:
    """默认开启；``PDF2ZH_RATE_CROSS_PROCESS=0`` 关闭。"""
    return os.environ.get("PDF2ZH_RATE_CROSS_PROCESS", "1") != "0"


def _safe_key(engine: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", (engine or "default").strip())[:60]
    return key or "default"


def _lock(handle) -> bool:
    """尽力抢锁；超时/权限错误返回 False，调用方降级为无锁。

    Windows 上 ``msvcrt.locking`` 在别人持锁时抛 ``OSError``；批量 12 文件 × K=2
    的真实故障里，5 s 死线在「锁持有者正在做 makedirs/杀软扫描」时不够，异常
    一路冒泡到 translator，整段译文被判失败（``rate_limit.py:94 PermissionError``）。
    限流器少一次精确预约的代价，远小于丢掉一段译文。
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
                    logger.debug("rate-limit lock timeout; continuing unlocked")
                    return False
                time.sleep(0.01)
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return True
    except OSError:  # pragma: no cover -- 非 Windows 罕见
        logger.debug("rate-limit flock failed; continuing unlocked")
        return False


def _unlock(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:  # pragma: no cover -- unlock 失败只可能丢锁文件
            pass
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_state(path: str) -> tuple[float, float]:
    """返回 ``(last_start, factor)``；兼容旧版纯时间戳文件。"""
    try:
        with open(path, "r", encoding="ascii") as fh:
            raw = fh.read().strip()
    except OSError:
        return 0.0, 1.0
    if not raw:
        return 0.0, 1.0
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict):
        try:
            factor = float(data.get("factor") or 1.0)
        except (TypeError, ValueError):
            factor = 1.0
        return float(data.get("last") or 0.0), min(1.0, max(_MIN_FACTOR, factor))
    try:
        return float(raw), 1.0  # 旧格式：纯时间戳
    except ValueError:
        return 0.0, 1.0


def _write_state(path: str, last: float, factor: float) -> None:
    """原子写状态（临时文件 + 重试替换）；失败只放弃本次写入，绝不抛。"""
    payload = json.dumps({"last": last, "factor": round(factor, 4)})
    atomic_state.write_text_atomic(path, payload, prefix=".rate-")


@contextmanager
def _locked_state(engine: str):
    """加锁并读出状态；调用方负责在退出前写回。"""
    directory = rate_dir()
    key = _safe_key(engine)
    lock_path = os.path.join(directory, key + ".lock")
    state_path = os.path.join(directory, key + ".state")
    with open(lock_path, "a+b") as lock:
        if os.name == "nt" and lock.tell() == 0:
            # msvcrt.locking 锁的是已存在的字节区间
            lock.write(b"0")
            lock.flush()
        acquired = _lock(lock)
        try:
            last, factor = _read_state(state_path)
            yield state_path, last, factor
        finally:
            if acquired:
                _unlock(lock)


def reserve(engine: str, interval: float) -> float:
    """预约下一个发送时刻，返回需要 sleep 的秒数（0 = 立即发送）。"""
    if interval <= 0:
        return 0.0
    with _locked_state(engine) as (state_path, last, factor):
        now = time.time()
        if last > now + 3600:
            # 时钟回拨 / 损坏状态：按无预约处理，而不是让用户等一小时
            last = 0.0
        start = max(now, last + interval / factor)
        # 每次预约都缓慢恢复：被限流一次不会永久变慢
        _write_state(state_path, start, min(1.0, factor * _RECOVER_STEP))
    return max(0.0, start - now)


def note_rate_limited(engine: str) -> None:
    """服务端返回 429/验证码时调用：速率减半，后续请求自动放慢。"""
    with _locked_state(engine) as (state_path, last, factor):
        new_factor = max(_MIN_FACTOR, factor * 0.5)
        _write_state(state_path, last, new_factor)
    logger.info(
        "engine %s rate-limited; throttle backing off to %.0f%% of the configured rate",
        engine,
        new_factor * 100,
    )


def reset(engine: str = "") -> None:
    """清除某引擎（或全部）的状态（测试隔离 / 手动重试）。"""
    directory = rate_dir()
    targets = (
        [_safe_key(engine)]
        if engine
        else [
            name[: -len(".state")]
            for name in os.listdir(directory)
            if name.endswith(".state")
        ]
    )
    for key in targets:
        try:
            os.remove(os.path.join(directory, key + ".state"))
        except OSError:
            pass
