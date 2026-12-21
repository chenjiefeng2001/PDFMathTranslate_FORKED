"""REST/SSE API 端口解析与本地启动契约。

缺陷
----
桌面壳（frontend/src-tauri/src/main.rs）默认挑动态空闲端口，并把它注入
``window.__PDF2ZH_RUNTIME__.apiBase``、传给捆绑 sidecar 的 ``--port``。
但开发态 python 后备既没传 ``--port``，``pdf2zh --api`` 也不接受 ``--port``
（硬编码 11009），``PDF2ZH_API_PORT`` 同样无人读取 —— 本地启动后壳层与前端
永远连不上自己的翻译服务（看门狗 60s 超时或前端 502）。

这些测试钉住文档承诺的端口优先级：
    显式 --port > PDF2ZH_API_PORT > 11009
"""

from __future__ import annotations

import pytest

from pdf2zh.services.api import resolve_api_port


class TestResolveApiPort:
    def test_defaults_to_11009(self, monkeypatch):
        monkeypatch.delenv("PDF2ZH_API_PORT", raising=False)
        assert resolve_api_port() == 11009

    def test_env_var_is_honored(self, monkeypatch):
        monkeypatch.setenv("PDF2ZH_API_PORT", "12009")
        assert resolve_api_port() == 12009

    def test_explicit_port_beats_env(self, monkeypatch):
        monkeypatch.setenv("PDF2ZH_API_PORT", "12009")
        assert resolve_api_port(13009) == 13009

    @pytest.mark.parametrize("bad", ["", "abc", "0", "-1", "70000"])
    def test_invalid_env_falls_back_to_default(self, monkeypatch, bad):
        monkeypatch.setenv("PDF2ZH_API_PORT", bad)
        assert resolve_api_port() == 11009


class TestCliAcceptsApiPort:
    def test_pdf2zh_parser_accepts_port(self):
        from pdf2zh.pdf2zh import parse_args

        args = parse_args(["--api", "--port", "12009"])
        assert args.api is True
        assert args.port == 12009

    def test_pdf2zh_parser_default_port_is_none(self):
        from pdf2zh.pdf2zh import parse_args

        args = parse_args(["--api"])
        assert args.port is None
