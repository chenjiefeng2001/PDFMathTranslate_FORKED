"""跨进程文件锁（Windows ``msvcrt`` / POSIX ``fcntl``）。

三个模块（限速、端点熔断、翻译合并）都需要同一段加锁逻辑：各自实现一份
容易出现“Windows 锁区间必须已存在字节”之类的细节偏差，这里收敛为唯一实现。

- 锁文件必须以 ``a+b`` 打开，Windows 上先保证文件至少 1 字节；
- ``blocking=False`` 时拿不到锁立即返回 ``False``（用于“有别人在做就等待”）；
- 锁随文件句柄关闭自动释放，调用方负责 ``unlock`` 或 ``close``。
"""

from __future__ import annotations

import os
import time


def ensure_lock_byte(handle) -> None:
    """Windows 的 ``msvcrt.locking`` 锁的是已存在的字节区间。"""
    if os.name != "nt":
        return
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)


def lock(handle, blocking: bool = True, timeout: float = 5.0) -> bool:
    """尝试加排他锁；``blocking=False`` 时失败立即返回 ``False``。

    ``blocking=True`` 时最多等待 ``timeout`` 秒，超时抛 ``TimeoutError``
    （原实现直接抛 OSError，调用方无法区分“忙”与“权限错误”）。
    """
    ensure_lock_byte(handle)
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(
                    handle.fileno(),
                    msvcrt.LK_NBLCK if not blocking else msvcrt.LK_LOCK,
                    1,
                )
                return True
            except OSError:
                if not blocking:
                    return False
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for file lock")
                time.sleep(0.005)
    import fcntl

    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    try:
        fcntl.flock(handle.fileno(), flags)
    except BlockingIOError:
        return False
    return True


def unlock(handle) -> None:
    """释放锁（幂等；失败只可能是句柄已关闭）。"""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
