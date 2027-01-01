"""pdf2zh_next-kernel adapter for the BabelDOC layout engine (GUI path).

The Gradio GUI's BabelDOC mode historically ran on the *legacy* pipeline:
``RuntimeService._execute_babeldoc`` wrapped a ``pdf2zh.build_translator``
instance in a BabelDOC ``BaseTranslator`` shim (see
:mod:`pdf2zh.babeldoc_adapter`) and drove BabelDOC's layout engine directly.
That meant BabelDOC mode never exercised the *modified* pdf2zh_next kernel
shipped in ``pdf2zh/kernel/PDFMathTranslate-next.git`` (fonts, layout,
rendering fixes), so BabelDOC jobs silently bypassed the new pipeline.

This module bridges that gap: it maps the GUI engine selection (``service``
plus the KEY=VALUE env lines) onto a ``pdf2zh_next.SettingsModel`` and drives
the exact pipeline the modified kernel uses --
``pdf2zh_next.high_level.create_babeldoc_config`` + BabelDOC ``async_translate``.

The public entry point :func:`run_babeldoc_next_translation` mirrors the
signature and result contract of
``babeldoc_adapter.run_babeldoc_translation`` so the runtime service can prefer
the new kernel and fall back to the legacy shim only when the kernel is
genuinely unavailable.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pdf2zh.pdf_validity import ensure_readable

logger = logging.getLogger(__name__)

#: Bundled modified pdf2zh_next kernel directory (relative to this module).
_NEXT_KERNEL_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "kernel",
    "PDFMathTranslate-next.git",
)

_KERNEL_INSERTED = False
_KERNEL_LOCK = threading.Lock()


class BabeldocNextUnavailableError(RuntimeError):
    """Raised when the modified pdf2zh_next kernel cannot be loaded.

    The runtime service treats this as a *soft* failure and falls back to the
    legacy BabelDOC pipeline instead of aborting the task.
    """


class _BabeldocNextCancelledError(Exception):
    """Internal: the user cancelled a running BabelDOC-next task."""


def is_next_kernel_available() -> bool:
    """Whether the modified pdf2zh_next kernel can be loaded here.

    Mirrors :func:`_ensure_next_kernel` without side effects: bundled kernel
    directory present, or a PyPI-installed ``pdf2zh_next`` package. Used by
    tests to skip cleanly on fresh checkouts — the nested git repo under
    ``pdf2zh/kernel/`` ships empty in plain clones.
    """
    if os.path.isdir(os.path.join(_NEXT_KERNEL_DIR, "pdf2zh_next")):
        return True
    try:
        return importlib.util.find_spec("pdf2zh_next") is not None
    except (ImportError, ValueError):
        return False


#: 深度探测（真的 import 内核）的结果缓存：``(ok, reason)``。
_probe_result: Optional[tuple[bool, str]] = None
_probe_lock = threading.Lock()
_probe_start_lock = threading.Lock()
_probe_thread: Optional[threading.Thread] = None


def probe_next_kernel() -> tuple[bool, str]:
    """真正 import 一次内核，返回 ``(可用, 失败原因)``；结果缓存，只跑一次。

    只看目录是否存在的浅探测会在打包版上说谎：真实故障（安装版 sidecar）里
    ``_internal`` 下 38 个内核文件都在、``/api/health`` 也报 ``next_kernel=true``，
    但任务实际照旧回落 legacy —— 原因只是内核对第三方依赖（``tomlkit``）的
    导入没被 PyInstaller 收集：

        pdf2zh_next kernel unavailable for engine 'google'
        (pdf2zh_next kernel / BabelDOC engine not available: No module named 'tomlkit')

    一次 import 约 2.6s，所以只在后台线程里跑，结果给 ``/api/health`` 用。
    """
    global _probe_result
    with _probe_lock:
        if _probe_result is not None:
            return _probe_result
        try:
            _ensure_next_kernel()
            importlib.import_module("pdf2zh_next.high_level")
        except Exception as exc:  # noqa: BLE001 -- 任何导入失败都要能报出来
            _probe_result = (False, f"{type(exc).__name__}: {exc}")
            logger.warning(
                "pdf2zh_next kernel cannot be imported here (%s): every BabelDOC "
                "task will fall back to the legacy pipeline",
                _probe_result[1],
            )
        else:
            _probe_result = (True, "")
            logger.info("pdf2zh_next kernel import verified")
        return _probe_result


def _start_probe_thread() -> None:
    global _probe_thread
    with _probe_start_lock:
        if _probe_thread is not None or _probe_result is not None:
            return
        thread = threading.Thread(
            target=probe_next_kernel, name="pdf2zh-next-probe", daemon=True
        )
        _probe_thread = thread
    thread.start()


def next_kernel_status() -> tuple[bool, Optional[str]]:
    """便宜的就绪判断 + 后台深度探测：``(是否可用, 不可用原因)``。

    首次调用立刻返回浅探测结果并起一个后台线程 import 内核；之后的调用返回
    真实结论。这样 health 不会被 2.6s 的 import 拖住，而「内核缺依赖」这件事
    会在一两秒后变成 ``next_kernel=false`` + 具体原因，而不是永远说谎。
    """
    if not is_next_kernel_available():
        return False, "bundled pdf2zh_next kernel not found"
    if _probe_result is not None:
        ok, reason = _probe_result
        return ok, (reason or None)
    _start_probe_thread()
    return True, None


def next_kernel_probe_pending() -> bool:
    """深度探测是否还在后台跑（前端据此多等一两秒再判「内核是否可用」）。

    只看浅探测会误报：打包版目录齐全但缺依赖，health 首帧给 ``true``、任务却
    回落 legacy。前端拿到 ``pending=True`` 就继续轮询，不会在探测完成前把
    ``next_kernel=true`` 当成定论。
    """
    return _probe_thread is not None and _probe_result is None


def _ensure_next_kernel() -> str:
    """Idempotently expose the bundled pdf2zh_next kernel on ``sys.path``.

    Prefers the fork's modified kernel directory over any PyPI-installed
    ``pdf2zh_next`` package; falls back to an installed package when the
    bundled kernel is missing (zipapp / packaged builds).
    """
    global _KERNEL_INSERTED
    with _KERNEL_LOCK:
        if _KERNEL_INSERTED:
            return _NEXT_KERNEL_DIR
        if os.path.isdir(os.path.join(_NEXT_KERNEL_DIR, "pdf2zh_next")):
            if _NEXT_KERNEL_DIR not in sys.path:
                sys.path.insert(0, _NEXT_KERNEL_DIR)
            _KERNEL_INSERTED = True
            return _NEXT_KERNEL_DIR
        if importlib.util.find_spec("pdf2zh_next") is not None:
            _KERNEL_INSERTED = True
            return "<installed>"
        raise BabeldocNextUnavailableError(
            "pdf2zh_next kernel not found: bundled kernel missing at "
            f"{_NEXT_KERNEL_DIR!r} and no installed pdf2zh_next package."
        )


#: JSON endpoints that stayed reachable while ``/m`` served the CAPTCHA page.
_NEXT_GOOGLE_JSON_ENDPOINTS = (
    ("https://translate.google.com/translate_a/single", "gtx", True),
    ("https://clients5.google.com/translate_a/t", "dict-chrome-ex", False),
    ("https://translate.googleapis.com/translate_a/single", "gtx", True),
)

_NEXT_GOOGLE_PATCHED = False
_NEXT_GOOGLE_PATCH_LOCK = threading.Lock()


def _install_next_google_endpoint_fallback() -> None:
    """Patch the vendored next-kernel Google translator with endpoint fallback.

    The vendored ``GoogleTranslator`` only scrapes
    ``https://translate.google.com/m`` and retries that single URL five times.
    Live measurement (2026-10): ``/m`` answered HTTP 429 + ``/sorry/index`` for
    the local proxy exit while
    ``https://translate.google.com/translate_a/single?client=gtx&dt=t`` returned
    200 through the same proxy. Every Google job therefore died with
    ``RetryError[...HTTPError]``, and the tenacity wrapper hid the underlying
    429 from the engine-cooldown heuristic.

    Replacing ``do_translate`` in place fixes both problems idempotently, and
    works for the bundled kernel as well as a pip-installed ``pdf2zh_next``.
    """
    global _NEXT_GOOGLE_PATCHED
    with _NEXT_GOOGLE_PATCH_LOCK:
        if _NEXT_GOOGLE_PATCHED:
            return
        try:
            _ensure_next_kernel()
            module = importlib.import_module(
                "pdf2zh_next.translator.translator_impl.google"
            )
        except Exception:  # noqa: BLE001 -- kernel not importable here
            logger.debug("pdf2zh_next google translator unavailable", exc_info=True)
            return
        translator_cls = module.GoogleTranslator
        if getattr(translator_cls, "_pdf2zh_endpoint_fallback", False):
            _NEXT_GOOGLE_PATCHED = True
            return

        import html
        import re

        import requests
        from tenacity import (
            before_sleep_log,
            retry,
            retry_if_exception_type,
            stop_after_attempt,
            wait_exponential,
        )

        remove_control_characters = module.remove_control_characters
        scraper_pattern = re.compile(r'(?s)class="(?:t0|result-container)">(.*?)<')
        rate_limit_status = frozenset({429, 503})
        # 与 legacy 路径（R-03）共用同一份超时预算：CONNECT 阶段 5 s 在按需
        # 代理隧道（`_prepare_proxy` → `do_handshake`）建立时偏紧，而 urllib3 会
        # 把 CONNECT 超时误标成 `Read timed out. (read timeout=5)`——真实 12 本
        # 批量日志里这条出现 79 次。默认 (10, 30)，PDF2ZH_HTTP_CONNECT_TIMEOUT /
        # PDF2ZH_HTTP_READ_TIMEOUT 可覆盖；429/500 的语义不变。
        from pdf2zh.translator import HTTP_TIMEOUT as request_timeout

        json_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json,text/plain,*/*",
            "Referer": "https://translate.google.com/",
        }

        def parse_json_result(payload: Any) -> str:
            """Normalise clients5 and gtx ``translate_a`` shapes into text."""

            def segments(node: Any) -> str:
                if not isinstance(node, list):
                    return ""
                if node and isinstance(node[0], str):
                    return node[0]
                return "".join(
                    seg[0]
                    for seg in node
                    if isinstance(seg, list) and seg and isinstance(seg[0], str)
                )

            if isinstance(payload, str):
                return payload
            if isinstance(payload, list) and payload:
                first = payload[0]
                if isinstance(first, str):
                    return first
                if isinstance(first, list):
                    if first and isinstance(first[0], list):
                        return segments(first)
                    return segments(payload)
            return ""

        # The upstream ``do_translate`` was decorated with tenacity (5 attempts,
        # any exception). Replacing it without an equivalent retry turned a
        # single transient proxy/TLS timeout across the endpoint sweep into an
        # immediate task failure (BabelDOC's health check runs before layout).
        # Retry only transport errors here: HTTP 429/CAPTCHA stays fail-fast and
        # surfaces the actionable "rate-limited" message to the cooldown gate.
        @retry(
            retry=retry_if_exception_type(
                (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
            ),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=1, max=4),
            reraise=True,
            before_sleep=before_sleep_log(logger, logging.WARNING),
        )
        def do_translate(self, text, rate_limit_params: dict = None):
            text = str(text)[:5000]
            failures: List[str] = []
            blocked = False
            last_error: Optional[Exception] = None

            # 端点健康与 legacy 路径共用同一张熔断表（pdf2zh.translator）：
            # /m 被 429 封死时，后续段落不该再为它白付一次请求。
            from pdf2zh.translator import (
                _endpoint_available,
                _record_endpoint_failure,
                _record_endpoint_success,
            )

            def _key(kind: str, url: str) -> str:
                return f"next-google:{kind}:{url}"

            endpoints = [("scraper", self.endpoint)] + [
                ("json", u) for u, _c, _d in _NEXT_GOOGLE_JSON_ENDPOINTS
            ]

            def _should_try(kind: str, url: str) -> bool:
                if _endpoint_available(_key(kind, url)):
                    return True
                # 全部冷却时退回旧行为（逐个尝试），保持错误语义与重试次数。
                return not any(_endpoint_available(_key(k, u)) for k, u in endpoints)

            if _should_try("scraper", self.endpoint):
                try:
                    response = self.session.get(
                        self.endpoint,
                        params={"tl": self.lang_out, "sl": self.lang_in, "q": text},
                        headers=self.headers,
                        timeout=request_timeout,
                    )
                    if response.status_code == 400:
                        return "IRREPARABLE TRANSLATION ERROR"
                    response.raise_for_status()
                    matches = scraper_pattern.findall(response.text)
                    if matches:
                        result = remove_control_characters(html.unescape(matches[0]))
                        if result:
                            _record_endpoint_success(_key("scraper", self.endpoint))
                            return result
                    blocked = True
                    _record_endpoint_failure(_key("scraper", self.endpoint))
                    failures.append(
                        "scraper: unparseable response (likely CAPTCHA page)"
                    )
                except requests.RequestException as exc:
                    last_error = exc
                    status = getattr(
                        getattr(exc, "response", None), "status_code", None
                    )
                    blocked = blocked or status in rate_limit_status
                    _record_endpoint_failure(_key("scraper", self.endpoint))
                    failures.append(
                        f"scraper: HTTP {status}"
                        if status
                        else f"scraper: {type(exc).__name__}: {exc}"
                    )
                    logger.debug("next google scraper endpoint failed: %s", exc)
                except (
                    Exception
                ) as exc:  # noqa: BLE001 -- parsing must not kill fallback
                    blocked = True
                    _record_endpoint_failure(_key("scraper", self.endpoint))
                    failures.append(f"scraper: {type(exc).__name__}: {exc}")
            else:
                failures.append("scraper: skipped (endpoint cooling down)")

            for url, client, needs_dt in _NEXT_GOOGLE_JSON_ENDPOINTS:
                if not _should_try("json", url):
                    failures.append(f"{url}: skipped (endpoint cooling down)")
                    continue
                params = {
                    "client": client,
                    "sl": self.lang_in,
                    "tl": self.lang_out,
                    "q": text,
                }
                if needs_dt:
                    params["dt"] = "t"
                try:
                    response = self.session.get(
                        url,
                        params=params,
                        headers=json_headers,
                        timeout=request_timeout,
                    )
                    status = response.status_code
                    if status in rate_limit_status:
                        blocked = True
                        _record_endpoint_failure(_key("json", url))
                        failures.append(f"{url}: HTTP {status}")
                        continue
                    response.raise_for_status()
                    result = parse_json_result(response.json())
                except ValueError as exc:
                    # requests' JSONDecodeError subclasses RequestException
                    # too; catch it first so an HTML/CAPTCHA body counts as
                    # blocking instead of a transport failure.
                    blocked = True
                    _record_endpoint_failure(_key("json", url))
                    failures.append(f"{url}: unparseable JSON ({type(exc).__name__})")
                    continue
                except requests.RequestException as exc:
                    last_error = exc
                    status = getattr(
                        getattr(exc, "response", None), "status_code", None
                    )
                    blocked = blocked or status in rate_limit_status
                    _record_endpoint_failure(_key("json", url))
                    failures.append(
                        f"{url}: HTTP {status}"
                        if status
                        else f"{url}: {type(exc).__name__}: {exc}"
                    )
                    logger.debug("next google JSON endpoint failed: %s", exc)
                    continue
                if result:
                    _record_endpoint_success(_key("json", url))
                    return remove_control_characters(html.unescape(result))
                blocked = True
                _record_endpoint_failure(_key("json", url))
                failures.append(f"{url}: empty JSON result")

            detail = "; ".join(failures)
            if blocked:
                raise requests.HTTPError(
                    "Google Translate is rate-limited (HTTP 429 / CAPTCHA "
                    f"blocked) on all anonymous endpoints: {detail}"
                )
            if last_error is not None:
                raise last_error
            raise requests.HTTPError(
                f"Google Translate failed on all anonymous endpoints: {detail}"
            )

        translator_cls.do_translate = do_translate
        translator_cls._pdf2zh_endpoint_fallback = True
        _NEXT_GOOGLE_PATCHED = True
        logger.info("patched pdf2zh_next GoogleTranslator with JSON endpoint fallback")


_NEXT_THROTTLE_PATCHED = False
_NEXT_THROTTLE_PATCH_LOCK = threading.Lock()


def _install_next_request_throttle() -> None:
    """Apply the GUI RPM / interval setting to next-kernel translators too.

    ``pdf2zh_next`` builds only a ``QPSRateLimiter`` from ``threads`` (default
    4 QPS = 240 RPM). That ignores the user's RPM setting and is far above what
    the anonymous Google/Bing endpoints tolerate, so long jobs eventually trip
    429s again. Wrap each translator's limiter with the legacy process-wide
    throttle (ConfigManager > env > engine default) that runs before the QPS
    reservation; anonymous web engines keep the same 60 RPM safety floor.
    """
    global _NEXT_THROTTLE_PATCHED
    with _NEXT_THROTTLE_PATCH_LOCK:
        if _NEXT_THROTTLE_PATCHED:
            return
        try:
            _ensure_next_kernel()
            from pdf2zh_next.translator.base_translator import BaseTranslator
        except Exception:  # noqa: BLE001 -- kernel not importable here
            logger.debug("pdf2zh_next BaseTranslator unavailable", exc_info=True)
            return

        from pdf2zh.translator import _throttle

        original_init = BaseTranslator.__init__

        def __init__(self, settings, rate_limiter):
            original_init(self, settings, rate_limiter)
            limiter = getattr(self, "rate_limiter", None)
            if limiter is None or getattr(limiter, "_pdf2zh_throttle", False):
                return
            original_wait = limiter.wait
            default_rpm = float(getattr(self, "default_rpm", 0.0) or 0.0)

            def wait(rate_limit_params=None):
                _throttle(default_rpm, getattr(self, "name", ""))
                return original_wait(rate_limit_params)

            limiter.wait = wait
            limiter._pdf2zh_throttle = True

        BaseTranslator.__init__ = __init__

        try:
            from pdf2zh_next.translator.translator_impl.bing import BingTranslator
            from pdf2zh_next.translator.translator_impl.google import (
                GoogleTranslator,
            )

            for cls in (GoogleTranslator, BingTranslator):
                if not hasattr(cls, "default_rpm"):
                    cls.default_rpm = 60.0
        except Exception:  # noqa: BLE001 -- optional safety floor
            logger.debug("next kernel anonymous translators missing", exc_info=True)

        _NEXT_THROTTLE_PATCHED = True
        logger.info("patched pdf2zh_next translators with global RPM throttle")


def _env_get(
    envs: Optional[Dict[str, Any]],
    *names: str,
    default: Optional[str] = None,
) -> Optional[str]:
    """Case-insensitive env lookup against request envs, then ``os.environ``.

    The GUI lower-cases every KEY=VALUE env line (see
    ``gui.worker._parse_env_lines``), so lookups must tolerate ``OpenAI_API_Key``
    as well as ``OPENAI_API_KEY``.
    """
    if envs:
        wanted = {name.lower() for name in names}
        for key, value in envs.items():
            if str(key).lower() in wanted and value not in (None, ""):
                return str(value)
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def _resolve_prompt_text(prompt: Any) -> Optional[str]:
    """Normalise a GUI/CLI prompt into a plain string (or None)."""
    if prompt is None:
        return None
    if isinstance(prompt, dict):
        text = prompt.get("prompt") or prompt.get("PROMPT") or ""
    else:
        text = str(prompt)
    text = text.strip()
    if text.startswith("PROMPT="):
        text = text[len("PROMPT=") :].strip()
    return text or None


def _build_engine_settings(service: str, envs: Optional[Dict[str, Any]]) -> Any:
    """Map a GUI ``service`` selection onto a pdf2zh_next engine settings.

    Unknown engines raise :class:`BabeldocNextUnavailableError` so the runtime
    service can fall back to the legacy pipeline for engines the modified
    kernel does not implement.
    """
    from pdf2zh_next.config.translate_engine_model import (
        AnythingLLMSettings,
        AzureOpenAISettings,
        AzureSettings,
        BingSettings,
        ClaudeCodeSettings,
        DeepLSettings,
        DeepSeekSettings,
        DifySettings,
        GeminiSettings,
        GoogleSettings,
        GrokSettings,
        GroqSettings,
        ModelScopeSettings,
        OllamaSettings,
        OpenAISettings,
        OpenAICompatibleSettings,
        QwenMtSettings,
        SiliconFlowSettings,
        TencentSettings,
        XinferenceSettings,
        ZhipuSettings,
    )

    name, sep, model = (service or "google").strip().partition(":")
    name = name.strip().lower()
    model = (model.strip() or None) if sep else None

    if name == "google":
        return GoogleSettings()
    if name == "bing":
        return BingSettings()
    if name == "deepl":
        return DeepLSettings(
            deepl_auth_key=_env_get(envs, "DEEPL_AUTH_KEY"),
        )
    if name == "ollama":
        return OllamaSettings(
            ollama_host=_env_get(envs, "OLLAMA_HOST") or "http://localhost:11434",
            ollama_model=model or _env_get(envs, "OLLAMA_MODEL") or "gemma2",
        )
    if name == "xinference":
        return XinferenceSettings(
            xinference_host=_env_get(envs, "XINFERENCE_HOST"),
            xinference_model=model
            or _env_get(envs, "XINFERENCE_MODEL")
            or "gemma-2-it",
        )
    if name == "openai":
        return OpenAISettings(
            openai_api_key=_env_get(envs, "OPENAI_API_KEY"),
            openai_model=model or _env_get(envs, "OPENAI_MODEL") or "gpt-4o-mini",
            openai_base_url=_env_get(envs, "OPENAI_BASE_URL"),
        )
    if name in ("azure_openai", "azureopenai"):
        return AzureOpenAISettings(
            azure_openai_api_key=_env_get(envs, "AZURE_OPENAI_API_KEY"),
            azure_openai_model=model
            or _env_get(envs, "AZURE_OPENAI_MODEL")
            or "gpt-4o-mini",
            azure_openai_base_url=_env_get(envs, "AZURE_OPENAI_BASE_URL"),
            azure_openai_api_version=(
                _env_get(envs, "AZURE_OPENAI_API_VERSION") or "2024-06-01"
            ),
        )
    if name in ("microsoft", "azure"):
        # GUI "Microsoft" = Azure Translator service.
        return AzureSettings(
            azure_api_key=_env_get(envs, "AZURE_API_KEY"),
            azure_endpoint=(
                _env_get(envs, "AZURE_ENDPOINT") or "https://api.translator.azure.cn"
            ),
        )
    if name == "gemini":
        return GeminiSettings(
            gemini_api_key=_env_get(envs, "GEMINI_API_KEY"),
            gemini_model=model or _env_get(envs, "GEMINI_MODEL") or "gemini-1.5-flash",
        )
    if name == "deepseek":
        return DeepSeekSettings(
            deepseek_api_key=_env_get(envs, "DEEPSEEK_API_KEY"),
            deepseek_model=model or _env_get(envs, "DEEPSEEK_MODEL") or "deepseek-chat",
        )
    if name == "zhipu":
        return ZhipuSettings(
            zhipu_api_key=_env_get(envs, "ZHIPU_API_KEY"),
            zhipu_model=model or _env_get(envs, "ZHIPU_MODEL") or "glm-4-flash",
        )
    if name == "modelscope":
        return ModelScopeSettings(
            modelscope_api_key=_env_get(envs, "MODELSCOPE_API_KEY"),
            modelscope_model=model
            or _env_get(envs, "MODELSCOPE_MODEL")
            or "Qwen/Qwen2.5-32B-Instruct",
        )
    if name in ("silicon", "siliconflow"):
        return SiliconFlowSettings(
            siliconflow_api_key=_env_get(
                envs,
                "SILICONFLOW_API_KEY",
                "SILICON_API_KEY",
            ),
            siliconflow_model=model
            or _env_get(
                envs,
                "SILICONFLOW_MODEL",
                "SILICON_MODEL",
            )
            or "Qwen/Qwen2.5-7B-Instruct",
            siliconflow_base_url=_env_get(envs, "SILICONFLOW_BASE_URL"),
        )
    if name == "tencent":
        return TencentSettings(
            # 与 legacy/GUI 的凭据名对齐：只读 TENCENT_SECRET_ID 会让用户在
            # 界面里填好的 TENCENTCLOUD_* 凭据在 BabelDOC 路径静默丢失。
            tencentcloud_secret_id=_env_get(
                envs, "TENCENT_SECRET_ID", "TENCENTCLOUD_SECRET_ID"
            ),
            tencentcloud_secret_key=_env_get(
                envs, "TENCENT_SECRET_KEY", "TENCENTCLOUD_SECRET_KEY"
            ),
        )
    if name == "dify":
        return DifySettings(
            dify_url=_env_get(envs, "DIFY_API_URL"),
            dify_apikey=_env_get(envs, "DIFY_API_KEY"),
        )
    if name == "anythingllm":
        return AnythingLLMSettings(
            # legacy 的键名是 AnythingLLM_URL / AnythingLLM_APIKEY。
            anythingllm_url=_env_get(envs, "ANYTHINGLLM_API_URL", "AnythingLLM_URL"),
            anythingllm_apikey=_env_get(
                envs, "ANYTHINGLLM_API_KEY", "AnythingLLM_APIKEY"
            ),
        )

    if name == "grok":
        return GrokSettings(
            grok_api_key=_env_get(envs, "GROK_API_KEY"),
            grok_model=model or _env_get(envs, "GROK_MODEL") or "grok-2-1212",
        )
    if name == "groq":
        return GroqSettings(
            groq_api_key=_env_get(envs, "GROQ_API_KEY"),
            groq_model=model
            or _env_get(envs, "GROQ_MODEL")
            or "llama-3-3-70b-versatile",
        )
    if name == "qwen":
        # GUI "Qwen" maps onto the QwenMT engine (ALI_* legacy env names too).
        return QwenMtSettings(
            qwenmt_api_key=_env_get(envs, "QWENMT_API_KEY", "ALI_API_KEY"),
            qwenmt_model=model
            or _env_get(envs, "QWENMT_MODEL", "ALI_MODEL")
            or "qwen-mt-plus",
            qwenmt_base_url=_env_get(envs, "QWENMT_BASE_URL", "ALI_BASE_URL"),
        )
    if name in ("aliyun", "aliyun-dashscope"):
        from pdf2zh_next.config.translate_engine_model import AliyunDashScopeSettings

        return AliyunDashScopeSettings(
            aliyun_dashscope_api_key=_env_get(
                envs,
                "ALIYUN_DASHSCOPE_API_KEY",
                "ALI_API_KEY",
            ),
            aliyun_dashscope_model=model
            or _env_get(
                envs,
                "ALIYUN_DASHSCOPE_MODEL",
                "ALI_MODEL",
            )
            or "qwen-plus-latest",
            aliyun_dashscope_base_url=_env_get(
                envs,
                "ALIYUN_DASHSCOPE_BASE_URL",
                "ALI_BASE_URL",
            ),
        )
    if name == "claude":
        # pdf2zh_next implements Claude through the `claude` Code CLI.
        return ClaudeCodeSettings(
            claude_code_path=_env_get(envs, "CLAUDE_CODE_PATH") or "claude",
            claude_code_model=model or _env_get(envs, "CLAUDE_CODE_MODEL") or "sonnet",
        )
    if name == "openai-compatible":
        return OpenAICompatibleSettings(
            openai_compatible_api_key=_env_get(
                envs,
                "OPENAI_COMPATIBLE_API_KEY",
            ),
            openai_compatible_base_url=_env_get(
                envs,
                "OPENAI_COMPATIBLE_BASE_URL",
            ),
            openai_compatible_model=model
            or _env_get(
                envs,
                "OPENAI_COMPATIBLE_MODEL",
            )
            or "gpt-4o-mini",
        )

    # 新接入的 OpenAI 兼容服务：next 内核统一用 OpenAICompatibleSettings 承载，
    # 凭据/模型名与 legacy 保持一致（否则 BabelDOC 模式会静默回落 legacy）。
    _compatible = {
        "baidu": ("https://qianfan.baidubce.com/v2", "BAIDU_API_KEY", "BAIDU_MODEL"),
        "volcano": (
            "https://ark.cn-beijing.volces.com/api/v3",
            "ARK_API_KEY",
            "ARK_MODEL",
        ),
        "cohere": (
            "https://api.cohere.ai/compatibility/v1",
            "COHERE_API_KEY",
            "COHERE_MODEL",
        ),
    }
    if name in _compatible:
        base_url, key_env, model_env = _compatible[name]
        resolved_model = model or _env_get(envs, model_env)
        if not resolved_model:
            raise BabeldocNextUnavailableError(
                f"Engine {name!r} requires a model ({model_env}) for the "
                "pdf2zh_next kernel; falling back to the legacy pipeline"
            )
        return OpenAICompatibleSettings(
            openai_compatible_api_key=_env_get(envs, key_env),
            openai_compatible_base_url=base_url,
            openai_compatible_model=resolved_model,
        )

    raise BabeldocNextUnavailableError(
        f"Engine {name!r} has no pdf2zh_next kernel mapping"
    )


def build_next_settings(
    service: str,
    lang_in: str,
    lang_out: str,
    envs: Optional[Dict[str, Any]] = None,
    prompt: Optional[Any] = None,
    pages: Optional[str] = None,
    qps: int = 4,
    output_dir: Optional[str] = None,
    ignore_cache: bool = False,
    debug: bool = False,
    ocr_mode: Optional[str] = None,
    source_path: Optional[str] = None,
    glossary_files: Optional[List[str]] = None,
) -> Any:
    """Assemble a ``pdf2zh_next.SettingsModel`` from GUI request fields.

    Mirrors the flags pdf2zh_next's CLI applies for a PDF job: no watermark,
    auto term extraction disabled, table text translation left off (avoids
    loading the RapidOCR model on the GUI path), and ``basic.debug`` enabled so
    the async stream runs in-process (no subprocess spawn under Gradio).

    ``ocr_mode`` (``auto``/``on``/``off``) controls BabelDOC's scanned-PDF
    handling: ``auto`` auto-detects heavily-scanned pages and enables OCR,
    ``on`` forces OCR for every PDF, ``off`` skips scan detection entirely.

    ``glossary_files`` maps onto the kernel's ``translation.glossaries``
    (comma-separated CSV paths; consumed by ``pdf2zh_next.high_level
    ._get_glossaries`` → ``Glossary.from_csv``, filtered by target language).
    Paths are pre-validated here so bad files fail before the kernel spins up.
    """
    _ensure_next_kernel()
    from pdf2zh_next.config.model import (
        BasicSettings,
        PDFSettings,
        SettingsModel,
        TranslationSettings,
    )

    from pdf2zh.babeldoc_ocr_mode import resolve_ocr_flags

    ocr_workaround, auto_enable_ocr_workaround, skip_scanned_detection = (
        resolve_ocr_flags(ocr_mode, source_path=source_path)
    )

    engine_settings = _build_engine_settings(service, envs)

    # 专业词表：内核 translation.glossaries 为逗号分隔 CSV 路径串。
    glossary_csvs: Optional[str] = None
    if glossary_files:
        from pdf2zh.glossary_store import parse_csv

        for p in glossary_files:
            parse_csv(p)  # 预检：坏文件在进入内核前给出可读错误
        glossary_csvs = ",".join(str(p) for p in glossary_files)

    return SettingsModel(
        basic=BasicSettings(debug=bool(debug), input_files=set()),
        translation=TranslationSettings(
            lang_in=lang_in or "en",
            lang_out=lang_out or "zh",
            qps=max(1, int(qps or 4)) if str(qps or 4).strip().isdigit() else 4,
            ignore_cache=bool(ignore_cache),
            output=output_dir,
            custom_system_prompt=_resolve_prompt_text(prompt),
            no_auto_extract_glossary=True,
            glossaries=glossary_csvs,
        ),
        pdf=PDFSettings(
            pages=pages or None,
            watermark_output_mode="no_watermark",
            translate_table_text=False,
            # 双语 PDF 使用交替页模式：原文页、译文页各自独立成页并交替排列，
            # 而不是把原文+译文合并到同一页（BabelDOC 默认 side-by-side 合并）。
            use_alternating_pages_dual=True,
            # 扫描版 / 无文本层 PDF 的 OCR 处理由 OCR 模式开关决定（不是
            # 硬编码）：auto 自动检测扫描并启用 OCR / on 强制 OCR / off
            # 跳过扫描检测，避免无文本层 PDF 直接抛 "Scanned PDF detected"
            # 失败。环境变量 PDF2ZH_BABELDOC_OCR 可覆盖 GUI/CLI 显式选择。
            ocr_workaround=ocr_workaround,
            auto_enable_ocr_workaround=auto_enable_ocr_workaround,
            skip_scanned_detection=skip_scanned_detection,
        ),
        translate_engine_settings=engine_settings,
    )


def run_babeldoc_next_translation(
    source_path: str,
    lang_in: str,
    lang_out: str,
    service: str,
    pages: Optional[str] = None,
    envs: Optional[Dict[str, Any]] = None,
    prompt: Optional[Any] = None,
    ignore_cache: bool = False,
    qps: int = 4,
    output_dir: Optional[str] = None,
    progress_cb: Optional[Callable[[str, float, str], None]] = None,
    cancelled_check: Optional[Callable[[], bool]] = None,
    debug: bool = False,
    ocr_mode: Optional[str] = None,
    glossary_files: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Translate a document with the modified pdf2zh_next kernel pipeline.

    This is the drop-in counterpart of
    :func:`babeldoc_adapter.run_babeldoc_translation` with the same arguments
    and return contract (``[{"name": ..., "path": ...}]``), but it drives the
    *modified* kernel: engine settings -> ``SettingsModel`` ->
    ``create_babeldoc_config`` -> BabelDOC ``async_translate`` event stream.

    Raises:
        BabeldocNextUnavailableError: the pdf2zh_next kernel (or a required
            BabelDOC import) is unavailable; callers fall back to the legacy
            pipeline.
        _BabeldocNextCancelledError: the user cancelled the task (internal).
    """
    _ensure_next_kernel()
    try:
        from babeldoc.format.pdf.high_level import (
            async_translate as babeldoc_translate,
        )
        from pdf2zh_next.high_level import create_babeldoc_config
    except Exception as exc:  # noqa: BLE001 -- surface an actionable message
        raise BabeldocNextUnavailableError(
            "pdf2zh_next kernel / BabelDOC engine not available: " f"{exc}"
        ) from exc

    # Engine health checks and translate calls go through the kernel's own
    # GoogleTranslator; patch it before the config is built (idempotent).
    _install_next_google_endpoint_fallback()
    _install_next_request_throttle()

    try:
        from pdf2zh.babeldoc_adapter import (
            _collect_result_files,
            _map_babeldoc_stage,
            _progress_detail_from_event,
        )
    except Exception:  # noqa: BLE001 -- keep the adapter self-contained
        from pdf2zh.babeldoc_adapter import (  # noqa: F401
            _map_babeldoc_stage,
            _progress_detail_from_event,
        )

        def _collect_result_files(result: Any) -> List[Dict[str, str]]:
            files: List[Dict[str, str]] = []
            seen: set = set()
            for attr in (
                "mono_pdf_path",
                "dual_pdf_path",
                "no_watermark_mono_pdf_path",
                "no_watermark_dual_pdf_path",
            ):
                path = getattr(result, attr, None)
                if not path:
                    continue
                path = os.fspath(path)
                if path in seen or not os.path.isfile(path):
                    continue
                try:
                    if os.path.getsize(path) <= 0:
                        continue
                except OSError:
                    continue
                # 严格阅读器闸门：见 pdf2zh.pdf_validity 的模块说明。
                ensure_readable(path, label=f"BabelDOC {os.path.basename(path)}")
                seen.add(path)
                files.append({"name": os.path.basename(path), "path": path})
            return files

    from pdf2zh.converter_docx import (
        cleanup_converted_pdf,
        convert_to_pdf,
        is_convertible,
    )

    # 把后端开关（--backend / PDF2ZH_BABELDOC_BACKEND）同步到 BabelDOC 内部
    # ONNX 会话（幂等）：显式 cuda/dml 时版面分析也走 GPU，而不是硬编码 CPU。
    from pdf2zh.babeldoc_onnx_backend import apply_babeldoc_backend

    apply_babeldoc_backend()

    # 进程本地线程预算（有界并发而非串行）：保留两边多线程/多任务能力，
    # 同时把 CPU/GPU 并发乘积封顶，避免 oversubscription 表现为“卡死”。
    # 仅设线程预算，不做进程级 CUDA 重置（进程内路径可能与 pdf2zh 共享进程）。
    from pdf2zh.gpu_governor import (  # noqa: PLC0415
        apply_process_local_thread_budget,
    )

    apply_process_local_thread_budget("babeldoc-adapter")

    # 数字编号列表项（1. XXX / 2. XXX）段落拆分（幂等）：避免整个列表被合并
    # 成单一段落整体翻译导致排版错乱。PDF2ZH_BABELDOC_SPLIT_LIST_ITEMS=0 关闭。
    from pdf2zh.babeldoc_list_split import apply_babeldoc_list_split

    apply_babeldoc_list_split()

    # 目录（TOC）行"点线引导 + 页码"公式保护（幂等）：复用 pdf2zh.toc 识别，
    # 把点线/页码拆成公式占位符，使其不参与翻译、重排时原位保留。
    # PDF2ZH_BABELDOC_TOC_PROTECT=0 关闭。
    from pdf2zh.babeldoc_toc_protect import apply_babeldoc_toc_protect

    apply_babeldoc_toc_protect()

    # 公式检测过度识别缓解（幂等）：BabelDOC 把色块/嵌入字体上的「含公式文本块」
    # 整块判为公式而漏翻并污染后续段落；含普通文本信号的公式块转回翻译。
    # PDF2ZH_BABELDOC_FORMULA_PROTECT=0 关闭。
    from pdf2zh.babeldoc_formula_protect import apply_babeldoc_formula_protect

    apply_babeldoc_formula_protect()

    # 7I-7C: BabelDOC 0.6.x TypesettingUnit 对 unicode 单元断言 xobj_id is not
    # None；page-level 文本解析后可能为 None -> 任务失败。归一化为 -1 哨兵。
    # 在 next-kernel 路径也显式打一次（幂等），避免 frozen 侧边栏里 shim 静默
    # 失效导致的 "Xobj id must be provided when unicode is provided" 失败。
    try:
        from pdf2zh.babeldoc_xobj_shim import apply_babeldoc_xobj_shim

        apply_babeldoc_xobj_shim()
    except Exception as exc:  # noqa: BLE001 -- 不阻断翻译主流程
        logger.warning("babeldoc xobj shim apply failed in next-kernel path: %r", exc)

    cleanup_paths: List[str] = []
    result = None
    cancelled = False
    default_output_dir = os.path.dirname(os.path.abspath(source_path))

    try:
        # BabelDOC only ingests PDF; convert DOCX/DOC via LibreOffice when needed.
        work_path = source_path
        if is_convertible(work_path):
            work_path = convert_to_pdf(work_path)
            cleanup_paths.append(work_path)

        out_dir = output_dir or default_output_dir

        settings = build_next_settings(
            service=service,
            lang_in=lang_in,
            lang_out=lang_out,
            envs=envs,
            prompt=prompt,
            pages=pages,
            qps=qps,
            output_dir=out_dir,
            ignore_cache=ignore_cache,
            debug=debug,
            ocr_mode=ocr_mode,
            source_path=work_path,
            glossary_files=glossary_files,
        )
        settings.validate_settings()
        config = create_babeldoc_config(settings, Path(work_path))
        # Fuse the default doclayout model with a PP-DocLayoutV2 pseudo-code
        # (``algorithm``) detector so algorithm blocks survive translation
        # untouched. The fused builder returns ``None`` when protection is
        # disabled (e.g. documents above the 30-page auto-skip cap); in that
        # case — and on any build error — fall back to BabelDOC's own default
        # layout model, because ``create_babeldoc_config`` deliberately leaves
        # ``doc_layout_model=None`` and the pipeline would otherwise crash
        # with ``'NoneType' object has no attribute 'handle_document'``.
        try:
            from pdf2zh.doclayout_pseudocode import (
                build_pseudo_code_protected_layout_model,
            )

            fused_model = build_pseudo_code_protected_layout_model(pdf_path=work_path)
            if fused_model is not None:
                config.doc_layout_model = fused_model
        except Exception:  # noqa: BLE001 -- never break the BabelDOC pipeline
            logger.warning(
                "pseudo-code protection model unavailable; "
                "using BabelDOC default layout model",
                exc_info=True,
            )
        if config.doc_layout_model is None:
            try:
                from babeldoc.docvision.doclayout import (
                    DocLayoutModel as _BabelDocDocLayoutModel,
                )

                config.doc_layout_model = _BabelDocDocLayoutModel.load_onnx()
            except Exception:  # noqa: BLE001 -- last-resort diagnostics only
                logger.error(
                    "failed to load BabelDOC default doclayout model; "
                    "the translation will fail",
                    exc_info=True,
                )

        async def _drive() -> Optional[Any]:
            nonlocal cancelled
            # progress_cb 兼容 3 参（旧调用方）与 4 参（带 detail）两种签名
            try:
                cb_takes_detail = (
                    len(inspect.signature(progress_cb).parameters) >= 4
                    if progress_cb is not None
                    else False
                )
            except (TypeError, ValueError):
                cb_takes_detail = False
            async for event in babeldoc_translate(config):
                if cancelled_check and cancelled_check() and not cancelled:
                    cancelled = True
                    try:
                        # Cooperatively cancel: BabelDOC's pipeline raises at its
                        # next cancellation checkpoint; keep consuming until then.
                        config.cancel_translation()
                    except Exception:  # noqa: BLE001 -- best effort
                        logger.debug("babeldoc-next cancel failed", exc_info=True)
                ev_type = event.get("type")
                if ev_type == "error":
                    if cancelled:
                        break  # terminal event emitted by the cancellation path
                    raise RuntimeError(
                        event.get("error") or "BabelDOC-next translation failed"
                    )
                if ev_type == "finish":
                    return event.get("translate_result")
                if ev_type in ("progress_start", "progress_update", "progress_end"):
                    stage_name = event.get("stage") or ""
                    overall = float(event.get("overall_progress") or 0.0)
                    if progress_cb:
                        try:
                            detail = _progress_detail_from_event(event)
                            if cb_takes_detail:
                                progress_cb(
                                    _map_babeldoc_stage(stage_name),
                                    overall,
                                    stage_name,
                                    detail,
                                )
                            else:
                                progress_cb(
                                    _map_babeldoc_stage(stage_name),
                                    overall,
                                    stage_name,
                                )
                        except Exception:  # noqa: BLE001 -- progress never fatal
                            logger.debug(
                                "babeldoc-next progress callback failed",
                                exc_info=True,
                            )
            return None

        result = asyncio.run(_drive())
    except asyncio.CancelledError:
        cancelled = True
    finally:
        # NOTE: We deliberately do NOT call ``babeldoc.const.close_process_pool``
        # here. BabelDOC keeps a *process-global* multiprocessing pool that all
        # concurrent translations share, and it closes it itself after the
        # layout stage (``babeldoc/format/pdf/high_level.py``). If one task
        # fails (or finishes) while another task is still using the pool, an
        # explicit close here would hang / break the surviving task -- which
        # manifested as "translation stopped working after an error".
        for path in cleanup_paths:
            try:
                os.unlink(path)
            except OSError:
                pass
            cleanup_converted_pdf(path)

    if cancelled:
        raise _BabeldocNextCancelledError()
    if result is None:
        return []
    return _collect_result_files(result)


# ── 子进程隔离（性能基准报告 P0 #3 / Bug #4）───────────────────────────────
#
# babeldoc 内核在进程内连续任务 RSS 稳定增长（实测 6 次 +2GB，ONNX 会话 /
# il_creater / BabelDOC 内部缓存无法确定性释放）。PDF2ZH_BABELDOC_SUBPROCESS=1
# 时改走 :func:`run_babeldoc_next_translation_subprocess`：每任务一个全新
# 子进程（NDJSON 协议，见 pdf2zh.babeldoc_next_worker），进程退出即把全部
# 原生内存归还 OS。签名/返回契约与进程内版本完全一致，运行时服务可无感切换。

#: 子进程模式下轮询取消信号的间隔（秒）。
_SUBPROCESS_CANCEL_POLL = 1.0


def _env_float(name: str, default: float) -> float:
    """Read a float env var, falling back to ``default`` on garbage."""
    try:
        raw = (os.environ.get(name) or "").strip()
        return float(raw) if raw else default
    except (TypeError, ValueError):
        return default


def run_babeldoc_next_translation_subprocess(
    source_path: str,
    lang_in: str,
    lang_out: str,
    service: str,
    pages: Optional[str] = None,
    envs: Optional[Dict[str, Any]] = None,
    prompt: Optional[Any] = None,
    ignore_cache: bool = False,
    qps: int = 4,
    output_dir: Optional[str] = None,
    progress_cb: Optional[Callable[[str, float, str], None]] = None,
    cancelled_check: Optional[Callable[[], bool]] = None,
    debug: bool = False,
    ocr_mode: Optional[str] = None,
    glossary_files: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """在一次性子进程中执行 :func:`run_babeldoc_next_translation`。

    契约与进程内版本一致（含 ``BabeldocNextUnavailableError`` 软失败语义
    与取消行为）；差异：
      - ``cancelled_check`` 由看门狗线程轮询，命中即 kill 子进程并以
        ``_BabeldocNextCancelledError`` 结束（内核协作式取消点不可跨进程）；
      - 进度经子进程 NDJSON 帧转发（0.2s 事件节奏不变）。
    """

    import json as _json
    import subprocess as _subprocess

    payload = {
        "source_path": source_path,
        "lang_in": lang_in,
        "lang_out": lang_out,
        "service": service,
        "pages": pages,
        "envs": envs,
        "prompt": prompt if isinstance(prompt, (str, type(None))) else str(prompt),
        "ignore_cache": bool(ignore_cache),
        "qps": int(qps) if str(qps or "").strip().isdigit() else 4,
        "output_dir": output_dir,
        "debug": bool(debug),
        "ocr_mode": ocr_mode,
        "glossary_files": list(glossary_files or []),
    }

    proc = _subprocess.Popen(
        [
            sys.executable,
            "-m",
            # 测试可注入轻量 stub worker（避免真实内核导入成本）。
            os.environ.get(
                "PDF2ZH_BABELDOC_WORKER_MODULE", "pdf2zh.babeldoc_next_worker"
            ),
        ],
        stdin=_subprocess.PIPE,
        stdout=_subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    final: Dict[str, Any] = {}
    reader_err: List[str] = []
    rc: Optional[int] = None

    def _read_stdout() -> None:
        try:
            for line in proc.stdout or []:
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = _json.loads(line)
                except ValueError:
                    continue
                if frame.get("progress"):
                    if progress_cb is not None:
                        try:
                            progress_cb(
                                str(frame.get("stage") or ""),
                                float(frame.get("pct") or 0.0),
                                str(frame.get("msg") or ""),
                                frame.get("detail"),
                            )
                        except Exception:  # noqa: BLE001 -- progress never fatal
                            pass
                else:
                    final.update(frame)
                    return
        except Exception as exc:  # noqa: BLE001 -- 读流失败记录后按退出码处理
            reader_err.append(str(exc))

    def _cancel_watcher() -> None:
        while proc.poll() is None:
            try:
                if cancelled_check is not None and cancelled_check():
                    proc.kill()
                    return
            except Exception:  # noqa: BLE001 -- 取消探测失败不致命
                pass
            threading.Event().wait(_SUBPROCESS_CANCEL_POLL)

    try:
        reader = threading.Thread(
            target=_read_stdout, name="babeldoc-worker-reader", daemon=True
        )
        reader.start()
        watcher = threading.Thread(
            target=_cancel_watcher, name="babeldoc-worker-watch", daemon=True
        )
        watcher.start()
        try:
            proc.stdin.write(_json.dumps(payload, ensure_ascii=False, default=str))
        except Exception:  # noqa: BLE001 -- worker 提前退出时写 stdin 失败
            pass
        finally:
            # close 必须独立于 write：写失败若跳过 close，仍在读 stdin 的子进程
            # 会永远等不到 EOF，父进程则在 wait() 上永久挂起。
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        # 分段等待：取消看门狗 kill 后 wait 会立即返回；可选的全局超时
        # （PDF2ZH_BABELDOC_NEXT_TIMEOUT）避免子进程挂死时任务线程永不退出。
        timeout = _env_float("PDF2ZH_BABELDOC_NEXT_TIMEOUT", 0.0)
        deadline = time.monotonic() + timeout if timeout > 0 else None
        while True:
            try:
                rc = proc.wait(timeout=_SUBPROCESS_CANCEL_POLL)
                break
            except _subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() > deadline:
                    logger.warning(
                        "babeldoc-next worker exceeded %.0fs; terminating", timeout
                    )
                    proc.kill()
                    try:
                        rc = proc.wait(timeout=10)
                    except _subprocess.TimeoutExpired:
                        rc = proc.returncode
                    final.pop("ok", None)
                    final.setdefault(
                        "error",
                        f"babeldoc-next worker timed out after {timeout:.0f}s",
                    )
                    break
        reader.join(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            # kill 之后必须回收，否则 POSIX 上留下僵尸进程。
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 -- 回收失败不影响调用方
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
        try:
            watcher.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            reader.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass

    if cancelled_check is not None:
        try:
            if cancelled_check():
                raise _BabeldocNextCancelledError()
        except _BabeldocNextCancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    if not final:
        raise RuntimeError(
            "babeldoc-next subprocess produced no result "
            f"(exit={rc}, reader_error={reader_err[:1]})"
        )
    if final.get("ok"):
        if rc not in (0, None):
            logger.warning(
                "babeldoc-next worker reported success but exited with %s", rc
            )
        return [dict(f) for f in (final.get("files") or [])]
    error_type = str(final.get("error_type") or "")
    message = str(final.get("error") or "babeldoc-next subprocess failed")
    if error_type == "BabeldocNextUnavailableError":
        raise BabeldocNextUnavailableError(message)
    raise RuntimeError(message)
