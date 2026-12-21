"""凭据静态加密（DPAPI）与配置读写。

背景：API key 此前以明文存放在 ``~/.config/PDFMathTranslate/config.json``。
Windows 上用 DPAPI 按当前用户加密；非 Windows 或加密失败时保持明文（绝不
因为“加密不了”而丢凭据），解密失败（换机器/用户）视为未配置。
"""

from __future__ import annotations

import pytest


def test_protect_roundtrip_and_idempotence():
    from pdf2zh import secrets

    value = "sk-test-123456"
    protected = secrets.protect(value)
    if secrets.can_encrypt():
        assert protected != value
        assert protected.startswith(secrets.PREFIX)
    assert secrets.unprotect(protected) == value
    assert secrets.protect(protected) == protected, "不得二次加密"
    assert secrets.unprotect("plain-value") == "plain-value"


def test_unprotect_garbage_is_treated_as_unset():
    from pdf2zh import secrets

    if not secrets.can_encrypt():
        pytest.skip("DPAPI is Windows-only")
    assert secrets.unprotect("dpapi:not-base64!!") == ""


def test_config_stores_credentials_encrypted(tmp_path, monkeypatch):
    from pdf2zh.config import ConfigManager
    from pdf2zh.secrets import can_encrypt

    instance = ConfigManager.get_instance()
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(instance, "_config_path", cfg_path)
    monkeypatch.setattr(instance, "_config_data", {})

    ConfigManager.set_translator_by_name(
        "demo-engine", {"API_KEY": "super-secret", "MODEL": "m", "EMPTY": None}
    )
    on_disk = cfg_path.read_text(encoding="utf-8")
    if can_encrypt():
        assert "super-secret" not in on_disk, "凭据仍以明文落盘"
        assert "dpapi:" in on_disk
    assert '"m"' in on_disk, "非敏感配置应保持可读"

    loaded = ConfigManager.get_translator_by_name("demo-engine")
    assert loaded["API_KEY"] == "super-secret"
    assert loaded["MODEL"] == "m"

    # 再次保存（值来自解密后的读取）不得叠加加密
    ConfigManager.set_translator_by_name("demo-engine", loaded)
    again = cfg_path.read_text(encoding="utf-8")
    assert again.count("dpapi:") == on_disk.count("dpapi:")
