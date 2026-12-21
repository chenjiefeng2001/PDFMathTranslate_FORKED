"""API key 等凭据的本地静态加密（Windows DPAPI）。

为什么
------
凭据此前以明文存在 ``~/.config/PDFMathTranslate/config.json``：同一台机器上的
任何进程、任何备份/同步目录里的副本都能直接读到 key。

做法
----
Windows 上用 DPAPI（``CryptProtectData`` / ``CryptUnprotectData``）：密钥由
操作系统按**当前用户**派生并保管，应用自身不需要保存主密码。密文前缀
``dpapi:`` + base64，可直接放进 JSON。

- 非 Windows / 加密失败：原样返回明文（绝不因为“加密不了”而丢掉凭据）；
- 解密失败（换了机器/用户）：视为未配置（返回空串）并告警，用户重新输入即可，
  不会把密文当成 key 发出去；
- ``protect`` 幂等：已是密文的值不会被二次加密。
"""

from __future__ import annotations

import base64
import ctypes
import logging
import sys
from ctypes import wintypes

logger = logging.getLogger(__name__)

PREFIX = "dpapi:"


def can_encrypt() -> bool:
    """当前平台是否支持 DPAPI（只有 Windows 有）。"""
    return sys.platform == "win32"


def is_protected(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _blob(data: bytes):
    buf = ctypes.create_string_buffer(data, max(1, len(data)))
    blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def _dpapi(data: bytes, protect: bool) -> bytes:
    """调用 DPAPI；失败抛 OSError。"""
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _keep = _blob(data)
    out_blob = _DataBlob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    if not fn(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def protect(value: str) -> str:
    """加密一个凭据（幂等）；不可加密时原样返回。"""
    if not isinstance(value, str) or not value or is_protected(value):
        return value
    if not can_encrypt():
        return value
    try:
        token = _dpapi(value.encode("utf-8"), True)
    except Exception as exc:  # noqa: BLE001 -- 加密失败绝不丢凭据
        logger.warning("credential encryption failed (%s); storing plaintext", exc)
        return value
    return PREFIX + base64.b64encode(token).decode("ascii")


def unprotect(value: str) -> str:
    """解密；明文原样返回，无法解密时返回空串（视为未配置）。"""
    if not is_protected(value):
        return value
    if not can_encrypt():
        logger.warning("credential is DPAPI-protected but platform is not Windows")
        return ""
    try:
        raw = base64.b64decode(value[len(PREFIX) :])
        return _dpapi(raw, False).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 -- 换机器/用户后密文不可解
        logger.warning("credential decryption failed (%s); treating it as unset", exc)
        return ""
