import html
import json
import hashlib
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict
from copy import copy
from string import Template
from typing import Any, Dict, Optional, Tuple, cast
import deepl
import httpx
import ollama
import openai
import requests
import xinference_client
from azure.ai.translation.text import TextTranslationClient
from azure.core.credentials import AzureKeyCredential
from tenacity import before_sleep_log, retry, retry_if_exception
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import wait_exponential

from pdf2zh.cache import TranslationCache
from pdf2zh.config import ConfigManager
from pdf2zh import endpoint_health

# TencentCloud SDK: lazy import to handle version incompatibility
_tmt_available = False
_tmt_batch_available = False
try:
    from tencentcloud.common import credential as _tmt_credential
    from tencentcloud.tmt.v20180321.models import (
        TextTranslateRequest as _TextTranslateRequest,
        TextTranslateResponse as _TextTranslateResponse,
    )
    from tencentcloud.tmt.v20180321.tmt_client import TmtClient as _TmtClient

    _tmt_available = True
    try:
        from tencentcloud.tmt.v20180321.models import (
            TextTranslateBatchRequest as _TextTranslateBatchRequest,
            TextTranslateBatchResponse as _TextTranslateBatchResponse,
        )

        _tmt_batch_available = True
    except ImportError:
        _TextTranslateBatchRequest = None
        _TextTranslateBatchResponse = None
except ImportError:
    _tmt_credential = None
    _TextTranslateRequest = None
    _TextTranslateResponse = None
    _TmtClient = None
    _TextTranslateBatchRequest = None
    _TextTranslateBatchResponse = None

# 并发翻译（thread=4+）与重试突发下，默认 10 连接的池会被打满导致
# urllib3 每请求"丢弃重建"TCP+TLS 连接（Connection pool is full,
# discarding connection）。统一放大池容量，并按线程隔离 Session，
# 避免 requests.Session（非线程安全）被多线程共享。
_TRANSPORT_POOL_SIZE = 32
# Google /m 端点单请求长度上限（官网 ~5000）；留余量，超长文本分段翻译
# 后再拼接，避免整段截断丢尾部内容、以及长请求长期占住代理连接。
_LONG_TEXT_CHUNK = 4000
# Google 匿名 /m 端点对"出口 IP"的频率限制状态码。这类响应的 body 是
# 限流页而不是译文 —— 必须当限流处理，不能当成"页面格式变了"回落原文。
_GOOGLE_RATE_LIMIT_STATUS = frozenset({429, 503})
# 连续限流达到这个次数就整篇中止：单块重试 3 次 × 最多 ~20s 退避已经给过
# Google 恢复的机会，继续翻只是把整本书磨成原文。取 12 是"约 3-4 个块、
# 每次 3 次重试"之后仍然全失败，基本可断定是出口 IP 被限死而非瞬时抖动。
_GOOGLE_RATE_LIMIT_FAIL_FAST = 12

# === 端点健康（每端点熔断） ===
# 实测同一出口 IP：translate.google.com/m 连续 5/5 次 429（中位 3.32s），
# 而同域 JSON 端点 5/5 次 200（中位 1.47s）。旧实现每段都先打 /m，等于给
# 每个段落白付一次失败请求。这里按端点记连续失败并指数冷却，成功后清零。
_ENDPOINT_COOLDOWN_BASE = 30.0
_ENDPOINT_COOLDOWN_MAX = 900.0


def _endpoint_available(key: str) -> bool:
    """端点是否可尝试；状态与并行 worker 共享（见 endpoint_health）。"""
    return endpoint_health.is_available(key)


def _record_endpoint_failure(key: str) -> None:
    # 冷却表是「尽力而为」的副作用：记不上最多让端点多试一轮，绝不能因为它
    # 把一段已经拿到的译文判死（真实审计里 14 段这样丢过）。
    try:
        failures, cooldown = endpoint_health.record_failure(
            key,
            base_cooldown=_ENDPOINT_COOLDOWN_BASE,
            max_cooldown=_ENDPOINT_COOLDOWN_MAX,
        )
    except Exception:  # noqa: BLE001 -- 状态写入永不该打断翻译
        logger.debug("endpoint %s failure not recorded", key, exc_info=True)
        return
    logger.debug("endpoint %s cooling down for %.0fs (#%d)", key, cooldown, failures)


def _record_endpoint_success(key: str) -> None:
    try:
        endpoint_health.record_success(key)
    except Exception:  # noqa: BLE001 -- 状态写入永不该打断翻译
        logger.debug("endpoint %s success not recorded", key, exc_info=True)


def _reset_endpoint_health() -> None:
    """清空端点健康表（测试隔离 / 用户手动重试）。"""
    endpoint_health.reset()


def _log_google_retry(retry_state) -> None:
    """重试前记录一条 **debug** 级原因分类（WARNING 只留最终失败那一条）。

    真实日志里 50 条 WARNING 全是 `Google Translate 请求被限流/失败，重试中...
    (Attempt 1/3)`：一句话把「代理 CONNECT 超时」「Google 500」「真的被限流」
    混在一起，排障无法区分主因，还让日志量翻倍。现在逐次尝试只留 debug，
    最终失败由 :meth:`BaseTranslator._translate_and_store` 打一条带分类的
    WARNING（一条一因）。
    """
    exc = None
    outcome = getattr(retry_state, "outcome", None)
    if outcome is not None:
        try:
            exc = outcome.exception()
        except Exception:  # noqa: BLE001 -- tenacity 内部结构变化时保守处理
            exc = None
    logger.debug(
        "Google Translate retry %d/3: %s: %s",
        getattr(retry_state, "attempt_number", 1),
        _classify_request_error(exc),
        (str(exc) or "-").replace("\n", " ")[:180],
    )


class TranslationRateLimitError(RuntimeError):
    """持续限流的硬失败：整篇翻译应中止，而不是逐块回落原文。

    单独一个异常类型而不是字符串匹配，是为了让 ``converter`` 的 per-block
    fallback（``_safe_worker``）能把它和"这一块偶发失败"区分开：前者继续跑
    只会把整本书磨成原文 PDF（实测 325 页书在 429 下跑 40 分钟交付英文
    产物，且连续计数到 1477 也不停），后者应当保留原文继续译其余块。
    """


# === 8.2.2 LLM Client 单例化（连接池 + SSL 上下文复用） ===
# 每次 ``build_translator`` 构造 ``openai.OpenAI`` 都会新建 httpx 客户端
# （实测每个 client 建 3 个 SSL 上下文 + 证书加载 ≈1.59s）；单次运行可能
# 调用 2–3 次（translate_patch / _apply_bookmarks / 串行回退）。
# 以 (base_url, api_key) 为 key 缓存 client，复用底层 Keep-Alive 连接池；
# maxsize 上限防多租户切换时无限增长；线程锁保证并发构造安全。
# 注意：openai-python 的 ``OpenAI``/``AzureOpenAI`` 实例线程安全且可复用。
_OPENAI_CLIENT_CACHE_MAX = 8
_openai_client_cache: Dict[Tuple[str, str], Any] = {}
_openai_client_cache_lock = threading.Lock()


def _make_openai_http_client(proxy: Optional[dict]) -> Optional["httpx.Client"]:
    """Build the httpx client used by the OpenAI SDK, with an explicit proxy.

    Why explicit: ``httpx``/OpenAI read proxy settings from the environment and
    honor ``NO_PROXY``. Machines configured for a system proxy often carry a
    machine-level ``NO_PROXY`` that lists ``api.openai.com``,
    ``generativelanguage.googleapis.com``, ``api.groq.com`` … — those entries
    then silently send foreign API calls direct, where they time out, while the
    same requests through the configured proxy succeed. Passing an explicit
    proxy (and letting httpx mount it for all URLs) makes ``NO_PROXY`` unable to
    strip it. ``trust_env`` stays on for custom CA bundles.
    """
    url = ""
    if proxy:
        url = str(proxy.get("https") or proxy.get("http") or "").strip()
    if not url:
        return None
    try:
        # Passing ``http_client`` makes the SDK skip its own 600s read timeout;
        # httpx's 5s default would abort every long LLM completion.
        return httpx.Client(
            proxy=url,
            timeout=httpx.Timeout(connect=5.0, read=600.0, write=600.0, pool=600.0),
        )
    except Exception as exc:  # noqa: BLE001 -- bad proxy must not kill engine
        logger.warning("OpenAI client proxy %r rejected by httpx: %s", url, exc)
        return None


def _get_openai_client(base_url, api_key, proxy=None):
    """按 ``(base_url, api_key, proxy)`` 复用 ``openai.OpenAI`` client（8.2.2）。

    Returns:
        共享的 client 实例（同一 base_url+api_key+proxy 只会构造一次）。
    """
    import openai as _openai  # noqa: PLC0415

    proxy_url = str((proxy or {}).get("https") or (proxy or {}).get("http") or "")
    key = (str(base_url or ""), str(api_key or ""), proxy_url)
    with _openai_client_cache_lock:
        client = _openai_client_cache.get(key)
        if client is None:
            if len(_openai_client_cache) >= _OPENAI_CLIENT_CACHE_MAX:
                _openai_client_cache.clear()  # 多租户切换：整表清理防泄漏
            client = _openai.OpenAI(
                base_url=base_url,
                api_key=api_key,
                http_client=_make_openai_http_client(proxy),
            )
            _openai_client_cache[key] = client
        return client


def _get_azure_openai_client(base_url, model, api_version, api_key, proxy=None):
    """按 ``(base_url, model, api_version, api_key, proxy)`` 复用 AzureOpenAI client。"""
    import openai as _openai  # noqa: PLC0415

    key = (
        str(base_url or ""),
        str(model or ""),
        str(api_version or ""),
        str(api_key or ""),
        str((proxy or {}).get("https") or (proxy or {}).get("http") or ""),
    )
    with _openai_client_cache_lock:
        client = _openai_client_cache.get(key)
        if client is None:
            if len(_openai_client_cache) >= _OPENAI_CLIENT_CACHE_MAX:
                _openai_client_cache.clear()
            client = _openai.AzureOpenAI(
                azure_endpoint=base_url,
                azure_deployment=model,
                api_version=api_version,
                api_key=api_key,
                http_client=_make_openai_http_client(proxy),
            )
            _openai_client_cache[key] = client
        return client


def clear_openai_client_cache() -> None:
    """清空 client 缓存（测试隔离 / 服务热更新时调用）。"""
    with _openai_client_cache_lock:
        _openai_client_cache.clear()


def _make_transport_session() -> "requests.Session":
    """Build a Session with a connection pool sized for parallel workers."""
    import requests.adapters

    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=_TRANSPORT_POOL_SIZE,
        pool_maxsize=_TRANSPORT_POOL_SIZE,
        max_retries=0,  # 重试统一交给 tenacity / 外层策略，requests 不静默重试
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _thread_local_session(owner) -> "requests.Session":
    """Per-thread Session kept on ``owner._session_local`` (threading.local)."""
    local = getattr(owner, "_session_local", None)
    if local is None:
        local = owner._session_local = threading.local()
    session = getattr(local, "session", None)
    if session is None:
        session = _make_transport_session()
        local.session = session
    return session


def _split_long_text(text: str, limit: int = _LONG_TEXT_CHUNK):
    """Split text into chunks of at most ``limit`` chars at natural boundaries.

    Prefers newline breaks, then sentence boundaries, then hard splits.
    Single-chunk texts are returned untouched (unchanged behavior).
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        head = rest[: limit + 1]
        # newline boundary
        nl = head.rfind("\n")
        # sentence boundary
        sent = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
        split = max(nl, sent)
        if split <= 0:
            split = limit
        chunks.append(rest[:split].strip())
        rest = rest[split:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


logger = logging.getLogger(__name__)


def _env_seconds(name: str, default: float) -> float:
    """读取秒级超时环境变量；非法/非正值回落到默认值。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


#: 所有翻译 HTTP 请求的 (connect, read) 超时。Google/Bing 等在 443 不可达时
#: 若不设超时，requests 会卡到系统级 TCP 超时（可长达数分钟），导致停止/退出
#: 流程被拖死（“卡死在重试阶段”）。connect 默认 10s：走 HTTPS 代理（Clash/VPN）
#: 时 CONNECT 隧道 + TLS 握手可能就要数秒，5s 会把「代理慢」误判成「Google 慢」
#: （真实故障：23 段译文因 `Read timed out. (read timeout=5)` 落原文，而该文案
#: 实际来自 CONNECT 阶段——urllib3 把 connect timeout 用作隧道 socket 的 read
#: timeout）。read 默认 30s 覆盖慢速代理回包。
HTTP_TIMEOUT = (
    _env_seconds("PDF2ZH_HTTP_CONNECT_TIMEOUT", 10.0),
    _env_seconds("PDF2ZH_HTTP_READ_TIMEOUT", 30.0),
)


def _classify_request_error(exc) -> str:
    """把 requests 异常翻成「人能判断根因」的短语（日志/统计共用）。"""
    if exc is None:
        return "unknown error"
    name = type(exc).__name__
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy error (CONNECT failed / proxy closed the tunnel)"
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "connect/proxy handshake timeout"
    if isinstance(exc, requests.Timeout):
        # requests 在 HTTPS 隧道阶段的超时仍报 "Read timed out"，
        # 不能据此断定是服务端回包慢。
        return "transport timeout (connect/handshake phase or slow response)"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS handshake error"
    if isinstance(exc, requests.ConnectionError):
        return "connection error (DNS/reset/unreachable)"
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return f"HTTP {status}" if status else "HTTP error"
    return name


def _resolve_translator_proxy(envs=None) -> dict | None:
    """解析翻译请求的 HTTP(S) 代理。

    优先级: PDF2ZH_PROXY(env) > PDF2ZH_PROXY(GUI 环境变量行) > HTTPS_PROXY > HTTP_PROXY > ALL_PROXY。
    返回 requests 的 ``proxies`` 风格 dict，未配置时返回 None。
    """
    candidates = [
        os.environ.get("PDF2ZH_PROXY"),
        (envs or {}).get("PDF2ZH_PROXY"),
        os.environ.get("HTTPS_PROXY"),
        os.environ.get("https_proxy"),
        os.environ.get("HTTP_PROXY"),
        os.environ.get("http_proxy"),
        os.environ.get("ALL_PROXY"),
        os.environ.get("all_proxy"),
    ]
    for c in candidates:
        if c:
            return {"http": c, "https": c}
    return None


def remove_control_characters(s):
    return "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")


#: 全局请求间隔下限（秒）。默认 0 = 不节流，交给服务自己扛。
#:
#: 什么时候必须调大：**匿名**翻译端点（google /m、bing、deepl 网页版）按出口 IP
#: 限流。实测 mp2e 之外的 Structural holes 325 页、1787 块、4 线程：90 秒内发出
#: 1367 个请求（约 15 次/秒），Google 直接回 ``/sorry/index`` 验证码页 + 429，
#: 整书翻成原文。带 key 的 API（opencode/openai/deepseek…）本身每次请求要几百
#: 毫秒到数秒，通常碰不到这个下限，设成 0.5~1s 也不会明显变慢。
#:
#: 两个来源，后者优先：环境变量 ``PDF2ZH_MIN_REQUEST_INTERVAL`` /
#: ``.`` GUI 经 ConfigManager 存入。**必须是运行时读取**，不能像初版那样在模块
#: 导入时算成一个常量：GUI 是在进程起来之后才写配置的，导入期取一次等于用户的
#: 设置永远不生效（只能重启进程）。
_MIN_REQUEST_INTERVAL_ENV = "PDF2ZH_MIN_REQUEST_INTERVAL"
#: ConfigManager 里与上述环境变量等价的键名（GUI 设置抽屉写这里）。
_MIN_REQUEST_INTERVAL_KEY = "min_request_interval"

#: 更直观的等价设置：每分钟最多请求数（RPM）。请求间隔 = max(手动间隔, 60/RPM)。
#: 设置 0 表示显式关闭限速（包括下面匿名引擎的默认值）。
_MAX_REQUESTS_PER_MINUTE_ENV = "PDF2ZH_MAX_REQUESTS_PER_MINUTE"
_MAX_REQUESTS_PER_MINUTE_KEY = "max_requests_per_minute"

#: 匿名网页版引擎的安全默认值。实测 4 线程下 Google 可到 15 次/秒，几十秒内
#: 就被出口 IP 限流；60 RPM（1 次/秒）明显低于触发阈值，又不会让整本书慢到
#: 不可用。带 key 的 LLM 服务不设默认值（它们本身每次请求就要数秒）。
_ENGINE_DEFAULT_RPM = {"google": 60, "bing": 60}

#: 节流用的锁 + 上次请求时间。类级别共享：翻译器实例是按 document 建的，
#: 而限流要管的是「出口 IP 的总速率」，不是单个实例。
_rate_lock = threading.Lock()
_last_request_at = 0.0


def _read_rate_setting(key: str, env_name: str) -> Optional[float]:
    """Read a numeric throttle setting (config first, then env).

    Returns ``None`` when neither source is configured, and the parsed value
    (including an explicit ``0``) otherwise. ConfigManager 的值优先于环境变量
    —— GUI 保存后必须立刻覆盖遗留的 CLI 配置。
    """
    raw = None
    try:
        from pdf2zh.config import ConfigManager

        raw = ConfigManager.get(key, None)
    except Exception:  # pragma: no cover - config 不可用不影响主流程
        raw = None
    if raw in (None, ""):
        raw = os.environ.get(env_name)
    if raw in (None, ""):
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _max_requests_per_minute() -> Optional[float]:
    """Configured RPM; ``None`` = 未配置，``0`` = 显式不限速。"""
    return _read_rate_setting(
        _MAX_REQUESTS_PER_MINUTE_KEY, _MAX_REQUESTS_PER_MINUTE_ENV
    )


def _engine_default_rpm(engine: Optional[str]) -> float:
    name = str(engine or "").split(":", 1)[0].strip().lower()
    return float(_ENGINE_DEFAULT_RPM.get(name, 0.0))


def _request_interval(default_rpm: float = 0.0) -> float:
    """当前生效的请求间隔（秒）；0 = 不节流。

    来源按优先级：ConfigManager（GUI）> 环境变量（CLI）> 引擎默认值。
    间隔与 RPM 同时配置时取更慢的那个（``max``）；显式 0 会关闭引擎默认值，
    给需要满速的用户一个明确的逃生口。
    """
    interval = _read_rate_setting(_MIN_REQUEST_INTERVAL_KEY, _MIN_REQUEST_INTERVAL_ENV)
    rpm = _max_requests_per_minute()
    if interval is None and rpm is None and default_rpm > 0:
        rpm = default_rpm
    effective = interval or 0.0
    if rpm is not None and rpm > 0:
        effective = max(effective, 60.0 / rpm)
    return effective if effective > 0 else 0.0


# === 统一的服务商重试策略 ===
# 各引擎原来的重试次数从 0 次（Bing/DeepL/Ollama/Tencent…）到 100 次
# （OpenAI）不等，且没人尊重 Retry-After。统一为：只重试瞬时错误，
# 有上限、带抖动、优先按服务端给的 Retry-After 等待。
def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    """服务端 ``Retry-After``（秒）；无响应头时返回 None。"""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers is None:
        headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _is_transient_error(exc: BaseException) -> bool:
    """瞬时错误：网络超时/连接失败、429、5xx。硬失败（持续限流）不重试。"""
    if isinstance(exc, TranslationRateLimitError):
        return False
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status is None or status in (408, 425, 429) or status >= 500
    # 各 SDK 的通用状态码（ollama.ResponseError 等）
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and (status in (408, 425, 429) or status >= 500):
        return True
    try:
        import openai as _openai

        if isinstance(exc, _openai.APIConnectionError):
            return True
        if isinstance(exc, _openai.APIStatusError):
            return exc.status_code in (408, 425, 429) or exc.status_code >= 500
    except Exception:  # noqa: BLE001 -- 分类器不能因可选依赖失败而崩
        pass
    try:
        import deepl as _deepl

        if isinstance(
            exc,
            (
                _deepl.exceptions.TooManyRequestsException,
                _deepl.exceptions.InternalServerException,
                _deepl.exceptions.ConnectionException,
            ),
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _provider_wait(retry_state) -> float:
    """等待时长：Retry-After 优先（≤60s），否则指数退避 + 50–100% 抖动。"""
    exc: Optional[BaseException] = None
    outcome = getattr(retry_state, "outcome", None)
    if outcome is not None:
        try:
            exc = outcome.exception()
        except Exception:  # noqa: BLE001
            exc = None
    retry_after = _retry_after_seconds(exc) if exc is not None else None
    if retry_after is not None:
        return min(retry_after, 60.0)
    attempt = max(1, int(getattr(retry_state, "attempt_number", 1)))
    return min(30.0, 2.0 ** (attempt - 1)) * (0.5 + random.random() / 2)


def _provider_retry(attempts: int = 3):
    """统一重试装饰器（见上）：默认 3 次，LLM 长请求可给更多次。"""
    return retry(
        retry=retry_if_exception(_is_transient_error),
        stop=stop_after_attempt(attempts),
        wait=_provider_wait,
        reraise=True,
        before_sleep=before_sleep_log(logger, logging.WARNING),
    )


def _is_rate_limited_error(exc: BaseException) -> bool:
    """429 / 验证码 / 持续限流硬失败（普通网络错误不算）。"""
    if isinstance(exc, TranslationRateLimitError):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 429:
        return True
    text = str(exc).lower()
    return "http 429" in text or "rate-limited" in text or "captcha" in text


# === 引擎运行指标（进程内，供 /api/engines/{name}/metrics） ===
_engine_metrics: Dict[str, Dict[str, Any]] = {}
_engine_metrics_lock = threading.Lock()
#: 共享指标文件的保留时间：陈旧 PID 文件（上一次 sidecar 运行）超过一天后
#: 既不参与汇总也会被清理，避免历史计数永久叠加。
_METRICS_MAX_AGE = 86400.0
_last_metrics_cleanup = 0.0


def _metrics_dir() -> str:
    """跨进程指标目录（``PDF2ZH_METRICS_DIR`` 可覆盖，测试隔离用）。"""
    raw = (os.environ.get("PDF2ZH_METRICS_DIR") or "").strip()
    directory = raw or os.path.join(tempfile.gettempdir(), "pdf2zh_metrics")
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "pdf2zh_metrics")
        os.makedirs(fallback, exist_ok=True)
        return fallback
    return directory


def _write_json_atomic(path: str, payload: Any) -> None:
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".metrics-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _merge_engine_metrics(target: Dict[str, Dict[str, Any]], source: Any) -> None:
    if not isinstance(source, dict):
        return
    for name, raw in source.items():
        if not isinstance(raw, dict):
            continue
        m = target.setdefault(
            str(name),
            {
                "requests": 0,
                "ok": 0,
                "errors": 0,
                "rate_limited": 0,
                "cache_hits": 0,
                "total_latency_s": 0.0,
                "last_error": "",
            },
        )
        for key in ("requests", "ok", "errors", "rate_limited", "cache_hits"):
            try:
                m[key] += int(raw.get(key) or 0)
            except (TypeError, ValueError):
                pass
        try:
            m["total_latency_s"] += max(0.0, float(raw.get("total_latency_s") or 0.0))
        except (TypeError, ValueError):
            pass
        err = raw.get("last_error")
        if err and not m.get("last_error"):
            m["last_error"] = str(err)[:300]


def _prune_metrics_files(directory: str) -> None:
    """每小时最多一次：删除超过 ``_METRICS_MAX_AGE`` 的 PID 指标文件。"""
    global _last_metrics_cleanup
    now = time.time()
    if now - _last_metrics_cleanup < 3600.0:
        return
    _last_metrics_cleanup = now
    cutoff = now - _METRICS_MAX_AGE
    try:
        for name in os.listdir(directory):
            if not (name.startswith("metrics-") and name.endswith(".json")):
                continue
            path = os.path.join(directory, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def flush_engine_metrics() -> int:
    """把当前进程内存指标快照写入共享目录（供 API 进程汇总）。

    只在任务/chunk 收尾等低频节点调用，不进入每个翻译请求的热路径。
    返回写入的引擎数量；失败静默返回 0，不影响翻译产物。
    """
    with _engine_metrics_lock:
        if not _engine_metrics:
            return 0
        engines = {name: dict(m) for name, m in _engine_metrics.items()}
    path = os.path.join(_metrics_dir(), f"metrics-{os.getpid()}.json")
    payload = {
        "pid": os.getpid(),
        "updated_at": time.time(),
        "engines": engines,
    }
    try:
        _write_json_atomic(path, payload)
    except Exception as exc:  # noqa: BLE001 -- 指标落盘失败不影响翻译
        logger.debug("engine metrics flush failed: %s", exc)
        return 0
    _prune_metrics_files(os.path.dirname(path))
    return len(engines)


def _record_engine_call(
    name: str, latency: float, outcome: str, error: str = ""
) -> None:
    with _engine_metrics_lock:
        m = _engine_metrics.setdefault(
            name,
            {
                "requests": 0,
                "ok": 0,
                "errors": 0,
                "rate_limited": 0,
                "cache_hits": 0,
                "total_latency_s": 0.0,
                "last_error": "",
            },
        )
        if outcome == "cache":
            m["cache_hits"] += 1
            return
        m["requests"] += 1
        m["total_latency_s"] += max(0.0, latency)
        if outcome == "ok":
            m["ok"] += 1
        else:
            m["errors"] += 1
            if outcome == "rate_limited":
                m["rate_limited"] += 1
            m["last_error"] = str(error)[:300]


def engine_metrics_snapshot() -> Dict[str, Dict[str, Any]]:
    """每引擎指标快照（本进程 + 并行 worker 已 flush 的文件，含平均延迟）。

    文件按 PID 命名；当前进程只读其他 PID 的文件，避免与内存计数重复。
    """
    with _engine_metrics_lock:
        out: Dict[str, Dict[str, Any]] = {}
        _merge_engine_metrics(out, _engine_metrics)
    directory = _metrics_dir()
    try:
        names = [
            n
            for n in os.listdir(directory)
            if n.startswith("metrics-") and n.endswith(".json")
        ]
    except OSError:
        names = []
    own_name = f"metrics-{os.getpid()}.json"
    cutoff = time.time() - _METRICS_MAX_AGE
    for name in names:
        if name == own_name:
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        _merge_engine_metrics(
            out, data.get("engines") if isinstance(data, dict) else None
        )
    for d in out.values():
        d["avg_latency_s"] = round(
            float(d.get("total_latency_s") or 0.0)
            / max(1, int(d.get("requests") or 0)),
            3,
        )
    return out


def _reset_engine_metrics() -> None:
    """清空指标（测试隔离 / 服务重载）；同时清理共享目录里的 PID 文件。"""
    with _engine_metrics_lock:
        _engine_metrics.clear()
    directory = _metrics_dir()
    try:
        for name in os.listdir(directory):
            if name.startswith("metrics-") and name.endswith(".json"):
                try:
                    os.remove(os.path.join(directory, name))
                except OSError:
                    pass
    except OSError:
        pass


def _throttle(default_rpm: float = 0.0, engine: str = "") -> None:
    """发请求前预约一个不早于当前请求间隔的时刻。

    没有它时并发度就是 RPM：``--thread 4`` 约等于每秒 4 次请求起步，而匿名端点
    对单 IP 的容忍度远低于此。这里是**兜底**，不是主要手段 —— 主要手段是少发
    请求（见 ``v3/paragraph_batch.py`` 的段落打包）。

    时刻**预约**而不是"睡完再抢"：N 个线程同时进来时，它们必须拿到 N 个错开
    的出发时刻，否则都睡同一个间隔后仍然挤在一起。睡的动作在锁外做，避免把
    其他线程一起堵住。

    预约以「上次出发时刻」为基准，不是"上次结束时刻"：一次比间隔还慢的请求
    （LLM 动辄几秒）之后，下一个请求应当**立刻**走，不该再白等一个满间隔
    —— 实测两次 0.6s 的请求按结束时刻记账会被拖成 1.2s。

    ``engine`` 给出时按引擎分别记账；跨进程模式（默认开启，见
    :mod:`pdf2zh.rate_limit`）下预算由本机所有进程共享。
    """
    interval = _request_interval(default_rpm)
    if interval <= 0:
        return
    from pdf2zh import rate_limit

    if rate_limit.cross_process_enabled():
        delay = rate_limit.reserve(engine or "default", interval)
        if delay > 0:
            time.sleep(delay)
        return
    global _last_request_at
    with _rate_lock:
        now = time.monotonic()
        start = max(now, _last_request_at + interval)
        _last_request_at = start
    delay = start - now
    if delay > 0:
        time.sleep(delay)


class _InFlightCall:
    """同文本并发翻译的共享结果：一个线程发请求，其余线程等待其完成。"""

    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[str] = None
        self.error: Optional[BaseException] = None

    def resolve(self, result: Optional[str]) -> None:
        self.result = result
        self.event.set()

    def reject(self, error: BaseException) -> None:
        self.error = error
        self.event.set()

    def wait(self) -> Optional[str]:
        self.event.wait()
        if self.error is not None:
            raise self.error
        return self.result


#: 同文本 single-flight 表。key 与缓存一致（engine, params, original_text）；
#: 仅合并同进程内的并发未命中（缓存命中仍走 LRU 快速路径）。
_inflight_lock = threading.Lock()
_inflight_calls: Dict[Tuple[str, str, str], _InFlightCall] = {}


def _reset_inflight_translations() -> None:
    """清空 single-flight 表（测试隔离）。"""
    with _inflight_lock:
        _inflight_calls.clear()


class BaseTranslator:
    name = "base"
    envs = {}
    lang_map: dict[str, str] = {}
    CustomPrompt = False
    #: 用户未配置任何限速设置时的引擎级默认 RPM（见 ``_ENGINE_DEFAULT_RPM``）。
    default_rpm = 0.0
    #: 单次请求的输入上限（字符）；0 = 不限制。超过时 ``translate()`` 会在
    #: 自然边界切分后逐段翻译并拼接，避免服务商静默截断（Bing 只收 1000 字）。
    max_input_chars = 0
    #: 该引擎是否实现了真正的原生批量接口。默认逐条循环不是原生批量：
    #: 批处理层必须据此选择“原生 translate_batch”还是“分隔符合并成一次请求”。
    supports_native_batch = False

    def __init__(self, lang_in: str, lang_out: str, model: str, ignore_cache: bool):
        lang_in = self.lang_map.get(lang_in.lower(), lang_in)
        lang_out = self.lang_map.get(lang_out.lower(), lang_out)
        self.lang_in = lang_in
        self.lang_out = lang_out
        self.model = model
        self.ignore_cache = ignore_cache

        self.cache = TranslationCache(
            self.name,
            {
                "lang_in": lang_in,
                "lang_out": lang_out,
                "model": model,
            },
        )

    def set_envs(self, envs):
        # Detach from self.__class__.envs
        # Cannot use self.envs = copy(self.__class__.envs)
        # because if set_envs called twice, the second call will override the first call
        self.envs = copy(self.envs)
        if ConfigManager.get_translator_by_name(self.name):
            self.envs = ConfigManager.get_translator_by_name(self.name)
        needUpdate = False
        for key in self.envs:
            if key in os.environ:
                self.envs[key] = os.environ[key]
                needUpdate = True
        if needUpdate:
            ConfigManager.set_translator_by_name(self.name, self.envs)
        if envs is not None:
            for key in envs:
                self.envs[key] = envs[key]
            # 只在确实变化时落盘：TranslateConverter 每个 chunk 构造一次翻译器，
            # 无条件写会把共享 config.json 重写 O(chunks) 次（并行 worker 还会
            # 争同一把文件锁）。值相同即无需写。
            if ConfigManager.get_translator_by_name(self.name) != self.envs:
                ConfigManager.set_translator_by_name(self.name, self.envs)

    def add_cache_impact_parameters(self, k: str, v):
        """
        Add parameters that affect the translation quality to distinguish the translation effects under different parameters.
        :param k: key
        :param v: value
        """
        self.cache.add_params(k, v)

    def translate(self, text: str, ignore_cache: bool = False) -> str:
        """
        Translate the text, and the other part should call this method.
        :param text: text to translate
        :return: translated text
        """
        if self.ignore_cache or ignore_cache:
            return self._translate_and_store(text)

        cache = self.cache.get(text)
        if cache is not None:
            _record_engine_call(self.name, 0.0, "cache")
            return cache

        # 并行线程同时错过缓存（重复页眉/页脚/同文段落）时只让一个线程
        # 发请求，其余等待共享结果，避免 N 倍网络请求与限流失真。
        cache_obj = getattr(self, "cache", None)
        engine_key = getattr(cache_obj, "translate_engine", None) or getattr(
            self, "name", type(self).__name__
        )
        params_key = getattr(cache_obj, "translate_engine_params", None)
        if params_key is None:
            params_key = json.dumps(
                {
                    "lang_in": getattr(self, "lang_in", ""),
                    "lang_out": getattr(self, "lang_out", ""),
                    "model": getattr(self, "model", None),
                },
                sort_keys=True,
                default=str,
            )
        key = (str(engine_key), str(params_key), text)
        with _inflight_lock:
            call = _inflight_calls.get(key)
            if call is None:
                call = _InFlightCall()
                _inflight_calls[key] = call
                owner = True
            else:
                owner = False

        if not owner:
            result = call.wait()
            _record_engine_call(self.name, 0.0, "cache")
            return result

        try:
            # 拿到 owner 后再查一次：可能在首次 miss 与取锁之间已被别的线程写入。
            cached = self.cache.get(text)
            if cached is not None:
                _record_engine_call(self.name, 0.0, "cache")
                call.resolve(cached)
                return cached
            # 跨进程合并：并行页 worker 是独立进程，同一段文本仍会各翻一次。
            lease = None
            try:
                from pdf2zh import inflight

                if inflight.enabled():
                    lease = inflight.join(key[0] + "\x00" + key[1] + "\x00" + key[2])
            except Exception as exc:  # noqa: BLE001 -- 合并失败不影响翻译
                logger.debug("inflight join failed: %s", exc)
            if lease is not None and lease.mode == "reuse" and lease.shared is not None:
                _record_engine_call(self.name, 0.0, "cache")
                try:
                    self.cache.set(text, lease.shared)
                except Exception:  # noqa: BLE001 -- 写缓存失败不丢这次结果
                    logger.debug("inflight reuse cache write failed", exc_info=True)
                lease.release()
                call.resolve(lease.shared)
                return lease.shared
            try:
                result = self._translate_and_store(text)
                if lease is not None:
                    lease.publish(result)
                call.resolve(result)
                return result
            finally:
                if lease is not None:
                    lease.release()
        except BaseException as exc:
            call.reject(exc)
            raise
        finally:
            with _inflight_lock:
                if _inflight_calls.get(key) is call:
                    del _inflight_calls[key]

    def _translate_and_store(self, text: str) -> str:
        """执行一次真实翻译（节流 + 重试 + 指标 + 缓存写入）。"""
        _throttle(getattr(self, "default_rpm", 0.0), self.name)
        started = time.perf_counter()
        try:
            translation = self._translate_respecting_limit(text)
        except Exception as exc:
            logger.warning(
                "Translation request failed (%s): %s: %s",
                self.name,
                _classify_request_error(exc),
                (str(exc) or "-").replace("\n", " ")[:200],
            )
            _record_engine_call(
                self.name,
                time.perf_counter() - started,
                (
                    "rate_limited"
                    if isinstance(exc, TranslationRateLimitError)
                    else "error"
                ),
                f"{type(exc).__name__}: {exc}",
            )
            if _is_rate_limited_error(exc):
                from pdf2zh import rate_limit

                if rate_limit.cross_process_enabled():
                    try:
                        # AIMD：429 后速率减半，后续预约自动放慢并缓慢恢复。
                        rate_limit.note_rate_limited(self.name)
                    except Exception:  # noqa: BLE001 -- 退避更新失败不影响翻译
                        logger.debug("rate-limit backoff update failed", exc_info=True)
            raise
        _record_engine_call(self.name, time.perf_counter() - started, "ok")
        if translation is not None and translation != "IRREPARABLE TRANSLATION ERROR":
            self.cache.set(text, translation)
        return translation

    def _translate_respecting_limit(self, text: str) -> str:
        """按 ``max_input_chars`` 切分超长输入，逐段翻译后拼接。

        各服务商的长度上限差异很大（Bing 1000、Google ~5000、LLM 按上下文），
        而旧的各 ``do_translate`` 只会 ``text[:N]`` 静默截断 —— 丢掉尾部内容。
        在基类统一处理，新引擎只需声明一个数字。
        """
        limit = int(getattr(self, "max_input_chars", 0) or 0)
        if limit <= 0 or len(text) <= limit:
            return self.do_translate(text)
        parts = (self.do_translate(chunk) for chunk in _split_long_text(text, limit))
        return " ".join(part for part in parts if part)

    def translate_batch(self, texts: list[str]) -> list[str]:
        """批量翻译；默认逐条走 :meth:`translate`（缓存/限速/指标语义一致）。

        有原生批量接口的引擎（DeepL/Azure）覆盖本方法，并在内部自行处理
        缓存、限速与重试；调用方不需要感知差异。
        """
        return [self.translate(text) for text in texts]

    def do_translate(self, text: str) -> str:
        """
        Actual translate text, override this method
        :param text: text to translate
        :return: translated text
        """
        raise NotImplementedError

    def prompt(
        self, text: str, prompt_template: Template | None = None
    ) -> list[dict[str, str]]:
        try:
            return [
                {
                    "role": "user",
                    "content": cast(Template, prompt_template).safe_substitute(
                        {
                            "lang_in": self.lang_in,
                            "lang_out": self.lang_out,
                            "text": text,
                        }
                    ),
                }
            ]
        except AttributeError:  # `prompt_template` is None
            pass
        except Exception:
            logging.exception("Error parsing prompt, use the default prompt.")

        return [
            {
                "role": "user",
                "content": (
                    "You are a professional, authentic machine translation engine. "
                    "Only Output the translated text, do not include any other text."
                    "\n\n"
                    f"Translate the following markdown source text to {self.lang_out}. "
                    "Keep the formula notation {v*} unchanged. "
                    "Output translation directly without any additional text."
                    "\n\n"
                    f"Source Text: {text}"
                    "\n\n"
                    "Translated Text:"
                ),
            },
        ]

    def __str__(self):
        return f"{self.name} {self.lang_in} {self.lang_out} {self.model}"

    def get_rich_text_left_placeholder(self, id: int):
        return f"<b{id}>"

    def get_rich_text_right_placeholder(self, id: int):
        return f"</b{id}>"

    def get_formular_placeholder(self, id: int):
        return self.get_rich_text_left_placeholder(
            id
        ) + self.get_rich_text_right_placeholder(id)


class GoogleTranslator(BaseTranslator):
    name = "google"
    lang_map = {"zh": "zh-CN"}
    #: 匿名网页版端点：60 RPM 是防止「一开翻就打满出口 IP」的安全底线。
    default_rpm = 60.0
    #: /m 与 translate_a 的单请求上限（官网 ~5000）。
    max_input_chars = 5000

    #: Primary anonymous scraper endpoint. It has been serving Google's
    #: anti-abuse interstitial (HTTP 429 + ``/sorry/index``) to some exit IPs
    #: while the JSON endpoints below still work through the same proxy.
    endpoint = "https://translate.google.com/m"
    #: (url, client, needs_dt) fallbacks. All return ``translate_a`` JSON and
    #: need no API key; tried in order when the scraper page is blocked. The
    #: same-host ``/translate_a/single`` endpoint is listed first because live
    #: measurements showed it surviving the ``/m`` CAPTCHA interstitial through
    #: the same proxy exit, while the Google API hosts were TLS-reset.
    json_endpoints = (
        ("https://translate.google.com/translate_a/single", "gtx", True),
        ("https://clients5.google.com/translate_a/t", "dict-chrome-ex", False),
        ("https://translate.googleapis.com/translate_a/single", "gtx", True),
    )
    scraper_headers = {
        "User-Agent": "Mozilla/4.0 (compatible;MSIE 6.0;Windows NT 5.1;SV1;.NET CLR 1.1.4322;.NET CLR 2.0.50727;.NET CLR 1.1.04506.30)"  # noqa: E501
    }
    json_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",  # noqa: E501
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://translate.google.com/",
    }

    def __init__(
        self, lang_in, lang_out, model, ignore_cache=False, envs=None, **kwargs
    ):
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self._session_local = threading.local()
        proxy = _resolve_translator_proxy(envs)
        if proxy:
            self._proxy = proxy
        else:
            self._proxy = None
        #: 连续限流计数 + 锁：多线程翻译下 ``+=`` 要显式同步，不能赌 GIL。
        self._rate_limit_streak = 0
        self._rate_limit_lock = threading.Lock()

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    @retry(
        retry=retry_if_exception_type(
            (requests.HTTPError, requests.Timeout, requests.ConnectionError)
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        reraise=True,
        before_sleep=_log_google_retry,
    )
    def do_translate(self, text):
        if len(text) > _LONG_TEXT_CHUNK:
            parts = [self._translate_once(chunk) for chunk in _split_long_text(text)]
            return " ".join(p for p in parts if p)
        return self._translate_once(text)

    @staticmethod
    def _parse_json_result(payload: Any) -> str:
        """Normalise both ``translate_a`` shapes into plain text.

        ``clients5`` returns one ``[translated, detected_lang]`` entry per
        segment; ``translate.googleapis.com`` nests segments one level deeper.
        Unknown shapes return ``""`` so the caller can try the next endpoint.
        """
        if isinstance(payload, str):
            return payload

        def _segments(node: Any) -> str:
            if not isinstance(node, list):
                return ""
            if node and isinstance(node[0], str):
                return node[0]
            return "".join(
                seg[0]
                for seg in node
                if isinstance(seg, list) and seg and isinstance(seg[0], str)
            )

        if isinstance(payload, list) and payload:
            first = payload[0]
            if isinstance(first, str):
                return first
            if isinstance(first, list):
                if first and isinstance(first[0], list):
                    return _segments(first)
                return _segments(payload)
        return ""

    def _translate_with_scraper(self, text: str):
        response = self.session.get(
            self.endpoint,
            params={"tl": self.lang_out, "sl": self.lang_in, "q": text},
            headers=self.scraper_headers,
            timeout=HTTP_TIMEOUT,
        )
        if response.status_code == 400:
            return "IRREPARABLE TRANSLATION ERROR", response, None
        re_result = re.findall(
            r'(?s)class="(?:t0|result-container)">(.*?)<', response.text
        )
        if response.status_code in _GOOGLE_RATE_LIMIT_STATUS:
            return None, response, f"HTTP {response.status_code}"
        if response.status_code >= 400:
            response.raise_for_status()
        if not re_result:
            # 429 often arrives as a "200 + /sorry/index captcha page" too.
            return None, response, "unparseable response (likely CAPTCHA page)"
        return html.unescape(re_result[0]), response, None

    def _translate_with_json(self, url: str, client: str, needs_dt: bool, text: str):
        params = {
            "client": client,
            "sl": self.lang_in,
            "tl": self.lang_out,
            "q": text,
        }
        if needs_dt:
            params["dt"] = "t"
        response = self.session.get(
            url,
            params=params,
            headers=self.json_headers,
            timeout=HTTP_TIMEOUT,
        )
        if response.status_code in _GOOGLE_RATE_LIMIT_STATUS:
            return None, response, f"HTTP {response.status_code}"
        if response.status_code >= 400:
            response.raise_for_status()
        try:
            result = self._parse_json_result(response.json())
        except ValueError:
            result = ""
        if not result:
            return None, response, "unparseable JSON response"
        return html.unescape(result), response, None

    def _record_rate_limit(self, response, detail: str) -> None:
        """Count one blocked request (all endpoints tried) and fail fast."""
        with self._rate_limit_lock:
            self._rate_limit_streak += 1
            streak = self._rate_limit_streak
        retry_after = (getattr(response, "headers", {}) or {}).get("Retry-After", "")
        logger.warning(
            "Google Translate 所有端点均被限流（%s%s），重试中；连续限流 %d 次。",
            detail,
            f"，Retry-After={retry_after}s" if retry_after else "",
            streak,
        )
        if streak >= _GOOGLE_RATE_LIMIT_FAIL_FAST:
            raise TranslationRateLimitError(
                f"Google Translate is rate-limited (HTTP 429 / CAPTCHA blocked) on "
                f"all endpoints for {streak} consecutive attempts; translation "
                "aborted to avoid producing an untranslated PDF. 常见原因：代理/VPN "
                "出口 IP 被 Google 限流。请更换代理节点、降低 RPM/线程数，或稍后重试。"
            )

    def _translate_once(self, text):
        text = text[:5000]  # google translate max length
        attempts = [("scraper", self.endpoint, "", False)]
        attempts += [
            ("json", url, client, dt) for url, client, dt in self.json_endpoints
        ]

        def _key(attempt) -> str:
            return f"google:{attempt[0]}:{attempt[1]}"

        healthy = [a for a in attempts if _endpoint_available(_key(a))]
        if healthy:
            to_try = healthy
        else:
            # 全部冷却（通常意味着整体被限流/断网）：退回旧行为逐个尝试，
            # 保持错误语义与重试次数不变；只要有一个端点恢复，下一段就只打
            # 健康端点。全冷却时仍做半开探测的收益不值多一套分支。
            to_try = attempts
        skipped = len(attempts) - len(to_try)
        last_response = None
        last_detail = "unknown error"
        last_error: Optional[Exception] = None
        for kind, url, client, needs_dt in to_try:
            key = _key((kind, url, "", False))
            try:
                if kind == "scraper":
                    result, response, detail = self._translate_with_scraper(text)
                else:
                    result, response, detail = self._translate_with_json(
                        url, client, needs_dt, text
                    )
            except requests.HTTPError as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                last_error = exc
                if status in _GOOGLE_RATE_LIMIT_STATUS:
                    _record_endpoint_failure(key)
                    last_response, last_detail = exc.response, f"HTTP {status}"
                    continue
                raise
            except requests.RequestException as exc:
                # One endpoint being unreachable (TLS reset / timeout / DNS) says
                # nothing about the others. Live measurement: ``/m`` died with
                # ``ConnectionResetError 10054`` while ``clients5`` answered 200
                # through the same proxy seconds later.
                _record_endpoint_failure(key)
                last_error = exc
                last_detail = f"{type(exc).__name__}: {exc}"
                logger.debug("Google endpoint %s unreachable: %s", url, last_detail)
                continue
            last_response = response
            if result:
                _record_endpoint_success(key)
                with self._rate_limit_lock:
                    self._rate_limit_streak = 0  # 成功一次即清零，容忍偶发限流
                if kind != "scraper":
                    logger.debug(
                        "Google /m blocked; translation served by fallback %s", url
                    )
                return remove_control_characters(result)
            # 200 但解析不出结果 = 验证码页/空响应，同样按端点失败处理。
            _record_endpoint_failure(key)
            last_detail = detail or "blocked"
            logger.debug("Google endpoint %s unavailable: %s", url, last_detail)
        if skipped:
            last_detail += f" ({skipped} endpoint(s) skipped while cooling down)"
        # Every endpoint failed. If any endpoint actually answered, treat it as
        # blocking (429/CAPTCHA) and retry via tenacity; sustained blocking is a
        # hard failure. If none answered, surface the transport error. Never
        # return the source text (that used to be cached and silently produce a
        # fully untranslated document).
        if last_response is not None:
            self._record_rate_limit(last_response, last_detail)
            raise requests.HTTPError(
                "Google Translate is rate-limited (HTTP 429 / CAPTCHA blocked) on "
                f"all endpoints: {last_detail}",
                response=last_response,
            )
        assert last_error is not None
        raise last_error


class BingTranslator(BaseTranslator):
    # https://github.com/immersive-translate/old-immersive-translate/blob/6df13da22664bea2f51efe5db64c63aca59c4e79/src/background/translationService.js
    name = "bing"
    lang_map = {"zh": "zh-Hans"}
    #: 网页版 Bing 同样按 IP 限流；与 Google 保持同一安全下限。
    default_rpm = 60.0
    #: ttranslatev3 单请求只收 1000 字（旧实现直接截断）。
    max_input_chars = 1000
    #: sid/token 的有效期（秒）。Bing 的 AbusePrevention token 本身有时限，
    #: 保守取 5 分钟；服务端一旦拒绝立即失效并重取，绝不带着坏 token 重试。
    _SID_TTL = 300.0
    #: Edge 免费翻译端点：与 www.bing.com 不同域。实测 ttranslatev3 被出口 IP
    #: 风控（403）时，这里仍可能拿到 token 并翻译成功。
    _EDGE_AUTH_URL = "https://edge.microsoft.com/translate/auth"
    _EDGE_API_URL = "https://api-edge.cognitive.microsofttranslator.com/translate"
    _EDGE_TOKEN_TTL = 480.0

    def __init__(
        self, lang_in, lang_out, model, ignore_cache=False, envs=None, **kwargs
    ):
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self._session_local = threading.local()
        self._proxy = _resolve_translator_proxy(envs)
        self.endpoint = "https://www.bing.com/translator"
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",  # noqa: E501
        }
        #: (expires_at, url, ig, iid, key, token)；每段都重新抓 125KB 翻译页
        #: 是纯浪费（实测一次 4.9s），token 在有效期内可复用。
        self._sid_lock = threading.Lock()
        self._sid_cache = None
        #: Edge 端点的 Bearer token（跨段复用，401/403 时失效）。
        self._edge_lock = threading.Lock()
        self._edge_token = None

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    def find_sid(self):
        response = self.session.get(self.endpoint, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        return self._parse_sid(response.text, response.url)

    @staticmethod
    def _parse_sid(page: str, final_url: str):
        """从翻译页解析 (url, ig, iid, key, token)；格式变化时给出可读错误。"""
        ig = re.findall(r"\"ig\":\"(.*?)\"", page)
        iid = re.findall(r"data-iid=\"(.*?)\"", page)
        key_token = re.findall(
            r"params_AbusePreventionHelper\s=\s\[(.*?),\"(.*?)\",", page
        )
        if not (ig and iid and key_token):
            # 旧实现直接 [0] 取值，页面一改就是 IndexError，看不出是格式变了。
            raise ValueError(
                "Bing translator page format changed "
                f"(len={len(page)}): ig={len(ig)} iid={len(iid)} "
                f"key/token={len(key_token)}"
            )
        return final_url[:-10], ig[0], iid[-1], key_token[0][0], key_token[0][1]

    def _get_sid(self, force: bool = False):
        with self._sid_lock:
            cached = self._sid_cache
            if not force and cached and cached[0] > time.time():
                return cached[1:]
            sid = self.find_sid()
            self._sid_cache = (time.time() + self._SID_TTL,) + tuple(sid)
            return sid

    def _invalidate_sid(self) -> None:
        with self._sid_lock:
            self._sid_cache = None

    def _get_edge_token(self, force: bool = False) -> str:
        """Edge 翻译端点的 Bearer token（缓存 ``_EDGE_TOKEN_TTL`` 秒）。"""
        with self._edge_lock:
            cached = self._edge_token
            if not force and cached and cached[0] > time.time():
                return cached[1]
        response = self.session.get(
            self._EDGE_AUTH_URL, headers=self.headers, timeout=HTTP_TIMEOUT
        )
        response.raise_for_status()
        token = (response.text or "").strip()
        if not token:
            raise ValueError("Bing edge auth returned an empty token")
        with self._edge_lock:
            self._edge_token = (time.time() + self._EDGE_TOKEN_TTL, token)
        return token

    def _invalidate_edge_token(self) -> None:
        with self._edge_lock:
            self._edge_token = None

    def _translate_via_edge(self, text: str) -> str:
        """Edge 端点（api-edge.cognitive.microsofttranslator.com）翻译一次。"""
        token = self._get_edge_token()
        response = self.session.post(
            self._EDGE_API_URL,
            params={"api-version": "3.0", "from": self.lang_in, "to": self.lang_out},
            headers={
                **self.headers,
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=[{"Text": text}],
            timeout=HTTP_TIMEOUT,
        )
        if response.status_code in (401, 403):
            self._invalidate_edge_token()
        response.raise_for_status()
        return response.json()[0]["translations"][0]["text"]

    @_provider_retry()
    def do_translate(self, text):
        text = text[:1000]  # bing translate max length
        last_error: Optional[Exception] = None
        for attempt in (1, 2):
            try:
                url, ig, iid, key, token = self._get_sid(force=attempt == 2)
                response = self.session.post(
                    f"{url}ttranslatev3?IG={ig}&IID={iid}",
                    data={
                        "fromLang": self.lang_in,
                        "to": self.lang_out,
                        "text": text,
                        "token": token,
                        "key": key,
                    },
                    headers=self.headers,
                    timeout=HTTP_TIMEOUT,
                )
                if response.status_code in (401, 403, 429):
                    # token 失效/被限流：下一次必须重取，不能复用。
                    self._invalidate_sid()
                response.raise_for_status()
                return response.json()[0]["translations"][0]["text"]
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                self._invalidate_sid()
        # 只有“被风控/限流”类失败才换 Edge 端点：400 是请求本身错误，
        # 换域名也没用，还会掩盖真正的参数问题。
        status = getattr(getattr(last_error, "response", None), "status_code", None)
        if status in (401, 403, 429) or _is_rate_limited_error(last_error):
            try:
                return self._translate_via_edge(text)
            except Exception as edge_exc:  # noqa: BLE001 -- 保留原错误更可诊断
                logger.debug("Bing edge fallback failed: %s", edge_exc)
        assert last_error is not None
        raise last_error


class DeepLTranslator(BaseTranslator):
    # https://github.com/DeepLcom/deepl-python
    name = "deepl"
    supports_native_batch = True
    envs = {
        "DEEPL_AUTH_KEY": None,
    }
    lang_map = {"zh": "zh-Hans"}

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        auth_key = self.envs["DEEPL_AUTH_KEY"]
        self.client = deepl.Translator(auth_key)

    @_provider_retry()
    def do_translate(self, text):
        response = self.client.translate_text(
            text, target_lang=self.lang_out, source_lang=self.lang_in
        )
        return response.text

    @_provider_retry()
    def translate_batch(self, texts: list[str]) -> list[str]:
        """DeepL 原生批量：一次请求最多 50 段，其余语义与逐条一致。"""
        items = list(texts)
        results: list = [None] * len(items)
        misses = []
        for i, text in enumerate(items):
            cached = self.cache.get(text)
            if cached is not None:
                results[i] = cached
            else:
                misses.append((i, text))
        for start in range(0, len(misses), 50):
            group = misses[start : start + 50]
            _throttle(self.default_rpm, self.name)
            began = time.perf_counter()
            try:
                translated = self.client.translate_text(
                    [text for _, text in group],
                    target_lang=self.lang_out,
                    source_lang=self.lang_in,
                )
            except Exception as exc:
                _record_engine_call(
                    self.name, time.perf_counter() - began, "error", str(exc)
                )
                raise
            _record_engine_call(self.name, time.perf_counter() - began, "ok")
            for (i, text), result in zip(group, translated):
                results[i] = result.text
                self.cache.set(text, result.text)
        return [r if r is not None else items[i] for i, r in enumerate(results)]


class DeepLXTranslator(BaseTranslator):
    # https://deeplx.owo.network/endpoints/free.html
    name = "deeplx"
    envs = {
        "DEEPLX_ENDPOINT": "https://api.deepl.com/translate",
        "DEEPLX_ACCESS_TOKEN": None,
    }
    lang_map = {"zh": "zh-Hans"}

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self.endpoint = self.envs["DEEPLX_ENDPOINT"]
        self._session_local = threading.local()
        self._proxy = _resolve_translator_proxy(envs)
        auth_key = self.envs["DEEPLX_ACCESS_TOKEN"]
        if auth_key:
            self.endpoint = f"{self.endpoint}?token={auth_key}"

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    @_provider_retry()
    def do_translate(self, text):
        response = self.session.post(
            self.endpoint,
            json={
                "source_lang": self.lang_in,
                "target_lang": self.lang_out,
                "text": text,
            },
            # 安全加固：默认校验 TLS 证书。自签名/内网 DeepLX 部署可显式设
            # PDF2ZH_DEEPLX_INSECURE=1 关闭（历史版本无条件 verify=False，
            # 中间人可窃取 token）。
            verify=(os.environ.get("PDF2ZH_DEEPLX_INSECURE", "").strip() != "1"),
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()["data"]


class OllamaTranslator(BaseTranslator):
    # https://github.com/ollama/ollama-python
    name = "ollama"
    envs = {
        "OLLAMA_HOST": "http://127.0.0.1:11434",
        "OLLAMA_MODEL": "gemma2",
    }
    CustomPrompt = True

    def __init__(
        self,
        lang_in: str,
        lang_out: str,
        model: str,
        envs=None,
        prompt: Template | None = None,
        ignore_cache=False,
    ):
        self.set_envs(envs)
        if not model:
            model = self.envs["OLLAMA_MODEL"]
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self.options = {
            "temperature": 0,  # 随机采样可能会打断公式标记
            "num_predict": 2000,
        }
        self.client = ollama.Client(
            host=self.envs["OLLAMA_HOST"],
        )
        self.prompt_template = prompt
        self.add_cache_impact_parameters("temperature", self.options["temperature"])

    @_provider_retry()
    def do_translate(self, text: str) -> str:
        if (max_token := len(text) * 5) > self.options["num_predict"]:
            self.options["num_predict"] = max_token

        response = self.client.chat(
            model=self.model,
            messages=self.prompt(text, self.prompt_template),
            options=self.options,
        )
        content = self._remove_cot_content(response.message.content or "")
        return content.strip()

    @staticmethod
    def _remove_cot_content(content: str) -> str:
        """Remove text content with the thought chain from the chat response

        :param content: Non-streaming text content
        :return: Text without a thought chain
        """
        return re.sub(r"^<think>.+?</think>", "", content, count=1, flags=re.DOTALL)


class XinferenceTranslator(BaseTranslator):
    # https://github.com/xorbitsai/inference
    name = "xinference"
    envs = {
        "XINFERENCE_HOST": "http://127.0.0.1:9997",
        "XINFERENCE_MODEL": "gemma-2-it",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        if not model:
            model = self.envs["XINFERENCE_MODEL"]
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self.options = {"temperature": 0}  # 随机采样可能会打断公式标记
        self.client = xinference_client.RESTfulClient(self.envs["XINFERENCE_HOST"])
        self.prompttext = prompt
        self.add_cache_impact_parameters("temperature", self.options["temperature"])

    @_provider_retry()
    def do_translate(self, text):
        maxlen = max(2000, len(text) * 5)
        for model in self.model.split(";"):
            try:
                xf_model = self.client.get_model(model)
                xf_prompt = self.prompt(text, self.prompttext)
                xf_prompt = [
                    {
                        "role": "user",
                        "content": xf_prompt[0]["content"]
                        + "\n"
                        + xf_prompt[1]["content"],
                    }
                ]
                response = xf_model.chat(
                    generate_config=self.options,
                    messages=xf_prompt,
                )

                response = response["choices"][0]["message"]["content"].replace(
                    "<end_of_turn>", ""
                )
                if len(response) > maxlen:
                    raise Exception("Response too long")
                return response.strip()
            except Exception as e:
                print(e)
        raise Exception("All models failed")


class OpenAITranslator(BaseTranslator):
    # https://github.com/openai/openai-python
    name = "openai"
    envs = {
        "OPENAI_BASE_URL": "https://api.openai.com/v1",
        "OPENAI_API_KEY": None,
        "OPENAI_MODEL": "gpt-4o-mini",
        "OPENAI_STREAM": "true",  # Configurable: set to "true" (default) or "false"
        "OPENAI_STOP_TOKENS": "",  # Space separated list of stop tokens
        "OPENAI_MAX_TOKENS": -1,  # Specify -1 to call the API without setting max_tokens
    }
    CustomPrompt = True

    def __init__(
        self,
        lang_in,
        lang_out,
        model,
        base_url=None,
        api_key=None,
        envs=None,
        prompt=None,
        ignore_cache=False,
        stop_tokens=None,
        max_tokens=None,
    ):
        self.set_envs(envs)
        if not model:
            model = self.envs["OPENAI_MODEL"]
        super().__init__(lang_in, lang_out, model, ignore_cache)
        stop_tokens = (
            stop_tokens
            if stop_tokens is not None
            else (self.envs.get("OPENAI_STOP_TOKENS") or "").split()
        )
        max_tokens = (
            max_tokens
            if max_tokens is not None
            else int(self.envs.get("OPENAI_MAX_TOKENS") or -1)
        )
        self.options = {
            "temperature": 0,  # 随机采样可能会打断公式标记
        }
        if stop_tokens:
            self.options["stop"] = stop_tokens
        if max_tokens > 0:
            self.options["max_tokens"] = max_tokens
        self.client = _get_openai_client(
            base_url=base_url or self.envs["OPENAI_BASE_URL"],
            api_key=api_key or self.envs["OPENAI_API_KEY"],
            proxy=_resolve_translator_proxy(self.envs),
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("temperature", self.options["temperature"])
        self.add_cache_impact_parameters("stop", self.options.get("stop"))
        self.add_cache_impact_parameters("max_tokens", self.options.get("max_tokens"))
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))
        think_filter_regex = r"^<think>.+?\n*(</think>|\n)*(</think>)\n*"
        self.add_cache_impact_parameters("think_filter_regex", think_filter_regex)
        self.think_filter_regex = re.compile(think_filter_regex, flags=re.DOTALL)
        # Parse stream option from config (default to True for OpenAI)
        stream_val = self.envs.get("OPENAI_STREAM", "true").lower()
        self.stream = stream_val == "true"

    @_provider_retry(attempts=6)
    def do_translate(self, text) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            **self.options,
            messages=self.prompt(text, self.prompttext),
            stream=self.stream,
        )
        if self.stream:
            collected = []
            for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content:
                    collected.append(chunk.choices[0].delta.content)
            content = "".join(collected).strip()
        else:
            if not response.choices:
                if hasattr(response, "error"):
                    raise ValueError("Error response from Service", response.error)
            content = response.choices[0].message.content.strip()
        content = self.think_filter_regex.sub("", content).strip()
        return content

    def get_formular_placeholder(self, id: int):
        return "{{v" + str(id) + "}}"

    def get_rich_text_left_placeholder(self, id: int):
        return self.get_formular_placeholder(id)

    def get_rich_text_right_placeholder(self, id: int):
        return self.get_formular_placeholder(id + 1)


class AzureOpenAITranslator(BaseTranslator):
    name = "azure-openai"
    envs = {
        "AZURE_OPENAI_BASE_URL": None,  # e.g. "https://xxx.openai.azure.com"
        "AZURE_OPENAI_API_KEY": None,
        "AZURE_OPENAI_MODEL": "gpt-4o-mini",
        "AZURE_OPENAI_API_VERSION": "2024-06-01",  # default api version
    }
    CustomPrompt = True

    def __init__(
        self,
        lang_in,
        lang_out,
        model,
        base_url=None,
        api_key=None,
        envs=None,
        prompt=None,
        ignore_cache=False,
    ):
        self.set_envs(envs)
        base_url = self.envs["AZURE_OPENAI_BASE_URL"]
        if not model:
            model = self.envs["AZURE_OPENAI_MODEL"]
        api_version = self.envs.get("AZURE_OPENAI_API_VERSION", "2024-06-01")
        if api_key is None:
            api_key = self.envs["AZURE_OPENAI_API_KEY"]
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self.options = {"temperature": 0}
        self.client = _get_azure_openai_client(
            base_url=base_url,
            model=model,
            api_version=api_version,
            api_key=api_key,
            proxy=_resolve_translator_proxy(self.envs),
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("temperature", self.options["temperature"])
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))

    @_provider_retry()
    def do_translate(self, text) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            **self.options,
            messages=self.prompt(text, self.prompttext),
        )
        return response.choices[0].message.content.strip()


class ModelScopeTranslator(OpenAITranslator):
    name = "modelscope"
    envs = {
        "MODELSCOPE_BASE_URL": "https://api-inference.modelscope.cn/v1",
        "MODELSCOPE_API_KEY": None,
        "MODELSCOPE_MODEL": "Qwen/Qwen2.5-32B-Instruct",
    }
    CustomPrompt = True

    def __init__(
        self,
        lang_in,
        lang_out,
        model,
        base_url=None,
        api_key=None,
        envs=None,
        prompt=None,
        ignore_cache=False,
    ):
        self.set_envs(envs)
        base_url = "https://api-inference.modelscope.cn/v1"
        api_key = self.envs["MODELSCOPE_API_KEY"]
        if not model:
            model = self.envs["MODELSCOPE_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))


class ZhipuTranslator(OpenAITranslator):
    # https://bigmodel.cn/dev/api/thirdparty-frame/openai-sdk
    name = "zhipu"
    envs = {
        "ZHIPU_API_KEY": None,
        "ZHIPU_MODEL": "glm-4-flash",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://open.bigmodel.cn/api/paas/v4"
        api_key = self.envs["ZHIPU_API_KEY"]
        if not model:
            model = self.envs["ZHIPU_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))

    @staticmethod
    def _error_code(exc: Exception) -> str:
        """Extract the Zhipu error code from an OpenAI SDK exception body.

        智谱的错误体形如 ``{"error": {"code": "1301", ...}}``。此前这里解析的是
        尚未赋值的 ``response`` 变量：一旦真的收到 BadRequestError 就抛
        ``UnboundLocalError``，把原始错误掩盖掉，1301 的「不可修复」处理也永远
        走不到。
        """
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("code") is not None:
                return str(err["code"])
        return ""

    @_provider_retry()
    def do_translate(self, text) -> str:
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                **self.options,
                messages=self.prompt(text, self.prompttext),
            )
        except openai.BadRequestError as e:
            if self._error_code(e) == "1301":
                return "IRREPARABLE TRANSLATION ERROR"
            raise
        return response.choices[0].message.content.strip()


class SiliconTranslator(OpenAITranslator):
    # https://docs.siliconflow.cn/quickstart
    name = "silicon"
    envs = {
        "SILICON_API_KEY": None,
        "SILICON_MODEL": "Qwen/Qwen2.5-7B-Instruct",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.siliconflow.cn/v1"
        api_key = self.envs["SILICON_API_KEY"]
        if not model:
            model = self.envs["SILICON_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))


class X302AITranslator(OpenAITranslator):
    # https://doc.302.ai/
    name = "302ai"
    envs = {
        "X302AI_API_KEY": None,
        "X302AI_MODEL": "Gemma-7B",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.302.ai/v1"
        api_key = self.envs["X302AI_API_KEY"]
        if not model:
            model = self.envs["X302AI_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))


class GeminiTranslator(OpenAITranslator):
    # https://ai.google.dev/gemini-api/docs/openai
    name = "gemini"
    envs = {
        "GEMINI_API_KEY": None,
        "GEMINI_MODEL": "gemini-1.5-flash",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
        api_key = self.envs["GEMINI_API_KEY"]
        if not model:
            model = self.envs["GEMINI_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))


class AnthropicTranslator(BaseTranslator):
    # https://docs.anthropic.com/en/api/messages
    name = "anthropic"
    envs = {
        "ANTHROPIC_API_KEY": None,
        "ANTHROPIC_MODEL": "claude-sonnet-4-5",
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ANTHROPIC_MAX_TOKENS": "4096",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        if not model:
            model = self.envs["ANTHROPIC_MODEL"]
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self._session_local = threading.local()
        self._proxy = _resolve_translator_proxy(envs)
        self.endpoint = self.envs["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1/messages"
        self.headers = {
            "x-api-key": self.envs["ANTHROPIC_API_KEY"] or "",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    @_provider_retry()
    def do_translate(self, text) -> str:
        response = self.session.post(
            self.endpoint,
            headers=self.headers,
            json={
                "model": self.model,
                "max_tokens": int(self.envs.get("ANTHROPIC_MAX_TOKENS") or 4096),
                "temperature": 0,
                "messages": self.prompt(text, self.prompttext),
            },
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        return "".join(
            part.get("text", "")
            for part in data.get("content") or []
            if part.get("type") == "text"
        ).strip()


class AzureTranslator(BaseTranslator):
    # https://github.com/Azure/azure-sdk-for-python
    name = "azure"
    supports_native_batch = True
    envs = {
        "AZURE_ENDPOINT": "https://api.translator.azure.cn",
        "AZURE_API_KEY": None,
    }
    lang_map = {"zh": "zh-Hans"}

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        endpoint = self.envs["AZURE_ENDPOINT"]
        api_key = self.envs["AZURE_API_KEY"]
        credential = AzureKeyCredential(api_key)
        self.client = TextTranslationClient(
            endpoint=endpoint, credential=credential, region="chinaeast2"
        )
        # https://github.com/Azure/azure-sdk-for-python/issues/9422
        logger = logging.getLogger("azure.core.pipeline.policies.http_logging_policy")
        logger.setLevel(logging.WARNING)

    @_provider_retry()
    def do_translate(self, text) -> str:
        response = self.client.translate(
            body=[text],
            from_language=self.lang_in,
            to_language=[self.lang_out],
        )
        translated_text = response[0].translations[0].text
        return translated_text

    @_provider_retry()
    def translate_batch(self, texts: list[str]) -> list[str]:
        """Azure 原生批量：一次请求最多 100 段。"""
        items = list(texts)
        results: list = [None] * len(items)
        misses = []
        for i, text in enumerate(items):
            cached = self.cache.get(text)
            if cached is not None:
                results[i] = cached
            else:
                misses.append((i, text))
        for start in range(0, len(misses), 100):
            group = misses[start : start + 100]
            _throttle(self.default_rpm, self.name)
            began = time.perf_counter()
            try:
                responses = self.client.translate(
                    body=[text for _, text in group],
                    from_language=self.lang_in,
                    to_language=[self.lang_out],
                )
            except Exception as exc:
                _record_engine_call(
                    self.name, time.perf_counter() - began, "error", str(exc)
                )
                raise
            _record_engine_call(self.name, time.perf_counter() - began, "ok")
            for (i, text), response in zip(group, responses):
                translated = response.translations[0].text
                results[i] = translated
                self.cache.set(text, translated)
        return [r if r is not None else items[i] for i, r in enumerate(results)]


class TencentTranslator(BaseTranslator):
    # https://github.com/TencentCloud/tencentcloud-sdk-python
    name = "tencent"
    supports_native_batch = _tmt_batch_available
    envs = {
        "TENCENTCLOUD_SECRET_ID": None,
        "TENCENTCLOUD_SECRET_KEY": None,
    }

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        try:
            cred = _tmt_credential.DefaultCredentialProvider().get_credential()
        except EnvironmentError:
            cred = _tmt_credential.Credential(
                self.envs["TENCENTCLOUD_SECRET_ID"],
                self.envs["TENCENTCLOUD_SECRET_KEY"],
            )
        if not _tmt_available:
            raise RuntimeError(
                "Tencent Cloud TMT SDK version mismatch: TextTranslate API not available. "
                "Install: pip install tencentcloud-sdk-python-tmt==3.0.928"
            )
        self.client = _TmtClient(cred, "ap-beijing")
        self.req = _TextTranslateRequest()
        self.req.Source = self.lang_in
        self.req.Target = self.lang_out
        self.req.ProjectId = 0
        # 共享翻译器实例会被多线程调用：req 是可变对象，赋值与发送必须原子。
        self._req_lock = threading.Lock()

    # Tencent API limit: 6000 chars per request. Use 5000 as safe threshold.
    _MAX_CHARS = 5000

    def _translate_chunk(self, text):
        with self._req_lock:
            self.req.SourceText = text
            resp: _TextTranslateResponse = self.client.TextTranslate(self.req)
            return resp.TargetText

    @_provider_retry()
    def do_translate(self, text):
        if len(text) <= self._MAX_CHARS:
            return self._translate_chunk(text)

        # Split on newlines, keeping the delimiter
        chunks = []
        current = ""
        for line in text.splitlines(keepends=True):
            if len(current) + len(line) > self._MAX_CHARS and current:
                chunks.append(current)
                current = line
            else:
                current += line
        if current:
            chunks.append(current)

        return "".join(self._translate_chunk(c) for c in chunks)

    @_provider_retry()
    def translate_batch(self, texts: list[str]) -> list[str]:
        """Tencent 原生批量（TextTranslateBatch）：一次请求多段。

        SDK 没有批量模型时退回逐条；批量失败时逐条回退，绝不丢译文。
        """
        if not _tmt_batch_available:
            return super().translate_batch(texts)
        items = list(texts)
        results: list = [None] * len(items)
        misses = []
        for i, text in enumerate(items):
            cached = self.cache.get(text)
            if cached is not None:
                results[i] = cached
            else:
                misses.append((i, text))

        groups: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        current_len = 0
        for i, text in misses:
            if current and current_len + len(text) > self._MAX_CHARS:
                groups.append(current)
                current, current_len = [], 0
            current.append((i, text))
            current_len += len(text)
        if current:
            groups.append(current)

        for group in groups:
            request = _TextTranslateBatchRequest()
            request.Source = self.lang_in
            request.Target = self.lang_out
            request.ProjectId = 0
            request.SourceTextList = [text for _, text in group]
            _throttle(self.default_rpm, self.name)
            began = time.perf_counter()
            try:
                response = self.client.TextTranslateBatch(request)
                outputs = list(getattr(response, "TargetTextList", None) or [])
                if len(outputs) != len(group):
                    raise ValueError(
                        f"Tencent batch returned {len(outputs)} results for "
                        f"{len(group)} inputs"
                    )
            except Exception as exc:
                _record_engine_call(
                    self.name, time.perf_counter() - began, "error", str(exc)
                )
                for i, text in group:
                    results[i] = self.translate(text)
                continue
            _record_engine_call(self.name, time.perf_counter() - began, "ok")
            for (i, text), output in zip(group, outputs):
                results[i] = output
                self.cache.set(text, output)
        return [
            result if result is not None else items[i]
            for i, result in enumerate(results)
        ]


class AnythingLLMTranslator(BaseTranslator):
    name = "anythingllm"
    envs = {
        "AnythingLLM_URL": None,
        "AnythingLLM_APIKEY": None,
    }
    CustomPrompt = True

    def __init__(
        self, lang_out, lang_in, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        super().__init__(lang_out, lang_in, model, ignore_cache)
        self.api_url = self.envs["AnythingLLM_URL"]
        self.api_key = self.envs["AnythingLLM_APIKEY"]
        self.headers = {
            "accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        self.prompttext = prompt

    @_provider_retry()
    def do_translate(self, text):
        messages = self.prompt(text, self.prompttext)
        payload = {
            "message": messages,
            "mode": "chat",
            "sessionId": "translation_expert",
        }

        response = requests.post(
            self.api_url,
            headers=self.headers,
            data=json.dumps(payload),
            timeout=(15, 60),
            proxies=_resolve_translator_proxy(),
        )
        response.raise_for_status()
        data = response.json()

        if "textResponse" in data:
            return data["textResponse"].strip()


class DifyTranslator(BaseTranslator):
    name = "dify"
    envs = {
        "DIFY_API_URL": None,  # 填写实际 Dify API 地址
        "DIFY_API_KEY": None,  # 替换为实际 API 密钥
    }

    def __init__(
        self, lang_out, lang_in, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_out, lang_in, model, ignore_cache)
        self.api_url = self.envs["DIFY_API_URL"]
        self.api_key = self.envs["DIFY_API_KEY"]

    @_provider_retry()
    def do_translate(self, text):
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        payload = {
            "inputs": {
                "lang_out": self.lang_out,
                "lang_in": self.lang_in,
                "text": text,
            },
            "response_mode": "blocking",
            "user": "translator-service",
        }

        # 向 Dify 服务器发送请求
        response = requests.post(
            self.api_url,
            headers=headers,
            data=json.dumps(payload),
            timeout=(15, 60),
            proxies=_resolve_translator_proxy(),
        )
        response.raise_for_status()
        response_data = response.json()

        # 解析响应
        return response_data.get("answer", "")


class ArgosTranslator(BaseTranslator):
    name = "argos"

    def __init__(self, lang_in, lang_out, model, ignore_cache=False, **kwargs):
        try:
            import argostranslate.package
            import argostranslate.translate
        except ImportError:
            logger.warning(
                "argos-translate is not installed, if you want to use argostranslate, please install it. If you don't use argostranslate translator, you can safely ignore this warning."
            )
            raise
        super().__init__(lang_in, lang_out, model, ignore_cache)
        lang_in = self.lang_map.get(lang_in.lower(), lang_in)
        lang_out = self.lang_map.get(lang_out.lower(), lang_out)
        self.lang_in = lang_in
        self.lang_out = lang_out
        argostranslate.package.update_package_index()
        available_packages = argostranslate.package.get_available_packages()
        try:
            available_package = list(
                filter(
                    lambda x: x.from_code == self.lang_in
                    and x.to_code == self.lang_out,
                    available_packages,
                )
            )[0]
        except Exception:
            raise ValueError(
                "lang_in and lang_out pair not supported by Argos Translate."
            )
        download_path = available_package.download()
        argostranslate.package.install_from_path(download_path)

    def translate(self, text: str, ignore_cache: bool = False):
        # Translate
        import argostranslate.translate  # noqa: F401

        installed_languages = (
            argostranslate.translate.get_installed_languages()  # noqa: F821
        )
        from_lang = list(filter(lambda x: x.code == self.lang_in, installed_languages))[
            0
        ]
        to_lang = list(filter(lambda x: x.code == self.lang_out, installed_languages))[
            0
        ]
        translation = from_lang.get_translation(to_lang)
        translatedText = translation.translate(text)
        return translatedText


class LibreTranslateTranslator(BaseTranslator):
    # https://libretranslate.com/docs/
    name = "libretranslate"
    envs = {
        "LIBRETRANSLATE_URL": "http://127.0.0.1:5000",
        "LIBRETRANSLATE_API_KEY": None,
    }

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self._session_local = threading.local()
        self._proxy = _resolve_translator_proxy(envs)
        self.endpoint = self.envs["LIBRETRANSLATE_URL"].rstrip("/") + "/translate"

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    @_provider_retry()
    def do_translate(self, text):
        payload = {
            "q": text,
            # LibreTranslate 用主语言子标签（zh 而不是 zh-CN）
            "source": (self.lang_in or "auto").split("-")[0],
            "target": (self.lang_out or "en").split("-")[0],
            "format": "text",
        }
        api_key = self.envs.get("LIBRETRANSLATE_API_KEY")
        if api_key:
            payload["api_key"] = api_key
        response = self.session.post(self.endpoint, json=payload, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        return (response.json() or {}).get("translatedText", "")


class GrokTranslator(OpenAITranslator):
    # https://docs.x.ai/docs/overview#getting-started
    name = "grok"
    envs = {
        "GROK_API_KEY": None,
        "GROK_MODEL": "grok-2-1212",
        "GROK_BASE_URL": "https://api.x.ai/v1",  # Configurable base URL
        "GROK_STREAM": "true",  # Configurable: set to "true" (default) or "false"
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = self.envs.get("GROK_BASE_URL", "https://api.x.ai/v1")
        api_key = self.envs["GROK_API_KEY"]
        if not model:
            model = self.envs["GROK_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt
        # Override stream setting from config (default to True)
        stream_val = self.envs.get("GROK_STREAM", "true").lower()
        self.stream = stream_val == "true"


class GroqTranslator(OpenAITranslator):
    name = "groq"
    envs = {
        "GROQ_API_KEY": None,
        "GROQ_MODEL": "llama-3-3-70b-versatile",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.groq.com/openai/v1"
        api_key = self.envs["GROQ_API_KEY"]
        if not model:
            model = self.envs["GROQ_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class DeepseekTranslator(OpenAITranslator):
    name = "deepseek"
    envs = {
        "DEEPSEEK_API_KEY": None,
        "DEEPSEEK_MODEL": "deepseek-chat",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.deepseek.com/v1"
        api_key = self.envs["DEEPSEEK_API_KEY"]
        if not model:
            model = self.envs["DEEPSEEK_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class MiniMaxTranslator(OpenAITranslator):
    # https://platform.minimaxi.com/document/introduction
    name = "minimax"
    envs = {
        "MINIMAX_API_KEY": None,
        "MINIMAX_MODEL": "MiniMax-M2.7",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.minimax.io/v1"
        api_key = self.envs["MINIMAX_API_KEY"]
        if not model:
            model = self.envs["MINIMAX_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.options = {"temperature": 0.1}
        # 覆盖 options 后必须重新登记缓存影响参数：超类已按 temperature=0
        # 写进缓存键，与实际请求（0.1）不一致会让不同温度的译文互相串用。
        self.add_cache_impact_parameters("temperature", self.options["temperature"])
        self.prompttext = prompt


class MoonshotTranslator(OpenAITranslator):
    # https://platform.moonshot.cn/docs
    name = "moonshot"
    envs = {
        "MOONSHOT_API_KEY": None,
        "MOONSHOT_MODEL": "kimi-k2-0905-preview",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.moonshot.cn/v1"
        api_key = self.envs["MOONSHOT_API_KEY"]
        if not model:
            model = self.envs["MOONSHOT_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class MistralTranslator(OpenAITranslator):
    # https://docs.mistral.ai/api/
    name = "mistral"
    envs = {
        "MISTRAL_API_KEY": None,
        "MISTRAL_MODEL": "mistral-medium-latest",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.mistral.ai/v1"
        api_key = self.envs["MISTRAL_API_KEY"]
        if not model:
            model = self.envs["MISTRAL_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class OpenAIlikedTranslator(OpenAITranslator):
    name = "openailiked"
    envs = {
        "OPENAILIKED_BASE_URL": None,
        "OPENAILIKED_API_KEY": None,
        "OPENAILIKED_MODEL": None,
        "OPENAILIKED_STREAM": "false",  # Configurable: set to "true" or "false"
        "OPENAILIKED_STOP_TOKENS": "",  # Space separated list of stop tokens
        "OPENAILIKED_MAX_TOKENS": -1,  # Specify -1 to call the API without setting max_tokens
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        if self.envs["OPENAILIKED_BASE_URL"]:
            base_url = self.envs["OPENAILIKED_BASE_URL"]
        else:
            raise ValueError("The OPENAILIKED_BASE_URL is missing.")
        if not model:
            if self.envs["OPENAILIKED_MODEL"]:
                model = self.envs["OPENAILIKED_MODEL"]
            else:
                raise ValueError("The OPENAILIKED_MODEL is missing.")
        if self.envs["OPENAILIKED_API_KEY"] is None:
            api_key = "openailiked"
        else:
            api_key = self.envs["OPENAILIKED_API_KEY"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
            prompt=prompt,
            stop_tokens=self.envs.get("OPENAILIKED_STOP_TOKENS", "").split(),
            max_tokens=int(self.envs.get("OPENAILIKED_MAX_TOKENS", -1)),
        )
        # Parse stream option from config (default to False for compatibility)
        stream_val = self.envs.get("OPENAILIKED_STREAM", "false").lower()
        self.stream = stream_val == "true"

    @_provider_retry()
    def do_translate(self, text) -> str:
        """Override to support configurable streaming."""
        response = self.client.chat.completions.create(
            model=self.model,
            **self.options,
            messages=self.prompt(text, self.prompttext),
            stream=self.stream,
        )
        if self.stream:
            collected = []
            for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content:
                    collected.append(chunk.choices[0].delta.content)
            content = "".join(collected).strip()
        else:
            if not response.choices:
                if hasattr(response, "error"):
                    raise ValueError("Error response from Service", response.error)
            content = response.choices[0].message.content.strip()
        content = self.think_filter_regex.sub("", content).strip()
        return content


class QwenMtTranslator(OpenAITranslator):
    """
    Use Qwen-MT model from Aliyun. it's designed for translating.
    Since Traditional Chinese is not yet supported by Aliyun. it will be also translated to Simplified Chinese, when it's selected.
    There's special parameters in the message to the server.
    """

    name = "qwen-mt"
    envs = {
        "ALI_MODEL": "qwen-mt-turbo",
        "ALI_API_KEY": None,
        "ALI_DOMAINS": "This sentence is extracted from a scientific paper. When translating, please pay close attention to the use of specialized troubleshooting terminologies and adhere to scientific sentence structures to maintain the technical rigor and precision of the original text.",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        api_key = self.envs["ALI_API_KEY"]

        if not model:
            model = self.envs["ALI_MODEL"]

        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt

    @staticmethod
    def lang_mapping(input_lang: str) -> str:
        """
        Mapping the language code to the language code that Aliyun Qwen-Mt model supports.
        Since all existings languagues codes used in gui.py are able to be mapped, the original
        languague code will not be checked.
        """
        langdict = {
            "zh": "Chinese",
            "zh-TW": "Chinese",
            "en": "English",
            "fr": "French",
            "de": "German",
            "ja": "Japanese",
            "ko": "Korean",
            "ru": "Russian",
            "es": "Spanish",
            "it": "Italian",
        }
        # GUI 传的是带地区的代码（默认目标语就是 zh-CN），直接查表会 KeyError。
        # 先按完整代码、再按主语言子标签查；仍未知时原样返回，交给服务端判定
        # （比在本地崩掉整条翻译链好）。
        raw = str(input_lang or "").strip()
        if raw in langdict:
            return langdict[raw]
        base = raw.split("-", 1)[0].lower()
        for key, value in langdict.items():
            if key.lower() == base:
                return value
        logger.warning(
            "Qwen-MT has no language mapping for %r; passing it through", input_lang
        )
        return raw

    @_provider_retry()
    def do_translate(self, text) -> str:
        """
        Qwen-MT Model reqeust to send translation_options to the server.
        domains are options, but suggested. it must be in English.
        """
        translation_options = {
            "source_lang": self.lang_mapping(self.lang_in),
            "target_lang": self.lang_mapping(self.lang_out),
            "domains": self.envs["ALI_DOMAINS"],
        }
        response = self.client.chat.completions.create(
            model=self.model,
            **self.options,
            messages=[{"role": "user", "content": text}],
            extra_body={"translation_options": translation_options},
        )
        return response.choices[0].message.content.strip()


class OpenCodeTranslator(BaseTranslator):
    # https://opencode.ai/docs/cli/  https://opencode.ai/docs/server/
    name = "opencode"
    envs = {
        "OPENCODE_PATH": "opencode",
        "OPENCODE_MODEL": "",  # provider/model，如 opencode/gpt-5；留空用 CLI 默认模型
        "OPENCODE_AGENT": "",  # 可选 agent 名；留空用默认 agent
        "OPENCODE_TIMEOUT": "300",  # 单次请求超时（秒）
        # 设置后走 `opencode serve` HTTP API（常驻服务，免去每段翻译的
        # CLI 冷启动）。留空则每次调用 `opencode run` 子进程。
        "OPENCODE_SERVER_URL": "",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        if not model:
            model = self.envs.get("OPENCODE_MODEL") or "default"
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self.prompttext = prompt
        self.add_cache_impact_parameters("prompt", self.prompt("", self.prompttext))
        # Windows 下 npm/bun 安装的 CLI 是 .cmd shim，subprocess 需要完整路径
        self.opencode_path = (
            shutil.which(self.envs["OPENCODE_PATH"]) or self.envs["OPENCODE_PATH"]
        )
        if self.server_url:
            self._test_server()
        else:
            self._test_opencode()

    @property
    def server_url(self) -> str:
        return (self.envs.get("OPENCODE_SERVER_URL") or "").rstrip("/")

    def _request_timeout(self) -> float:
        return float(self.envs.get("OPENCODE_TIMEOUT") or 300)

    def _test_opencode(self):
        try:
            result = subprocess.run(
                [self.opencode_path, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if result.returncode != 0:
                raise ValueError(f"OpenCode CLI error: {result.stderr}")
        except FileNotFoundError as e:
            raise ValueError(
                f"OpenCode CLI not found at '{self.envs['OPENCODE_PATH']}'"
            ) from e

    def _test_server(self):
        try:
            resp = _thread_local_session(self).get(
                f"{self.server_url}/global/health", timeout=(5, 10)
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            raise ValueError(
                f"OpenCode server not reachable at '{self.server_url}' "
                f"(先执行 `opencode serve` 启动常驻服务): {e}"
            ) from e

    @retry(
        retry=retry_if_exception_type(
            (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                requests.RequestException,
                ValueError,
            )
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=15),
        reraise=True,
        before_sleep=lambda retry_state: logger.warning(
            f"OpenCode failed, retrying... (Attempt {retry_state.attempt_number}/3)"
        ),
    )
    def do_translate(self, text) -> str:
        messages = self.prompt(text, self.prompttext)
        input_data = "\n".join(message["content"] for message in messages)
        if self.server_url:
            return self._translate_via_server(input_data).strip()
        return self._translate_via_cli(input_data).strip()

    def complete_raw(self, messages) -> str:
        """发送原始对话消息（不经翻译提示词包装），供 v3 LLMProvider 复用。"""
        input_data = "\n\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages
        )
        send = (
            self._translate_via_server if self.server_url else self._translate_via_cli
        )
        return send(input_data).strip()

    # ---- 模式一：`opencode run` 子进程 ----

    def _translate_via_cli(self, input_data: str) -> str:
        cmd = [self.opencode_path, "run", "--format", "json"]
        if self.envs.get("OPENCODE_MODEL"):
            cmd += ["--model", self.envs["OPENCODE_MODEL"]]
        if self.envs.get("OPENCODE_AGENT"):
            cmd += ["--agent", self.envs["OPENCODE_AGENT"]]
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            stdout, stderr = process.communicate(
                input=input_data, timeout=self._request_timeout()
            )
        except subprocess.TimeoutExpired:
            process.kill()
            raise
        if process.returncode != 0:
            logger.error(f"OpenCode failed: {stderr}")
            raise subprocess.CalledProcessError(process.returncode, cmd, stderr)
        return self._parse_output(stdout)

    # ---- 模式二：`opencode serve` HTTP API ----

    def _server_model_field(self) -> dict | None:
        model = self.envs.get("OPENCODE_MODEL")
        if not model or "/" not in model:
            return None
        provider_id, model_id = model.split("/", 1)
        return {"providerID": provider_id, "modelID": model_id}

    def _translate_via_server(self, input_data: str) -> str:
        session = _thread_local_session(self)
        timeout = self._request_timeout()
        created = session.post(
            f"{self.server_url}/session",
            json={"title": "pdf2zh"},
            timeout=(5, 10),
        )
        created.raise_for_status()
        sid = created.json()["id"]
        try:
            body: dict = {"parts": [{"type": "text", "text": input_data}]}
            model_field = self._server_model_field()
            if model_field:
                body["model"] = model_field
            resp = session.post(
                f"{self.server_url}/session/{sid}/message",
                json=body,
                timeout=(5, timeout),
            )
            resp.raise_for_status()
            data = resp.json()
        finally:
            try:
                session.delete(f"{self.server_url}/session/{sid}", timeout=(5, 10))
            except requests.RequestException:
                logger.debug("OpenCode session cleanup failed: %s", sid)
        info = data.get("info") or {}
        result = "".join(
            part.get("text", "")
            for part in data.get("parts") or []
            if part.get("type") == "text"
        ).strip()
        if not result:
            # 服务端对不可用的显式模型会静默返回空响应（finish=None）
            raise ValueError(
                "No translation received from OpenCode server "
                f"(finish={info.get('finish')!r}; 若配置了 OPENCODE_MODEL，"
                "该模型可能不被服务端支持，可清空该配置改用服务端默认模型)"
            )
        return result

    @staticmethod
    def _parse_output(output: str) -> str:
        full_text = []
        for line in output.strip().split("\n"):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            part = event.get("part") or {}
            if event.get("type") == "text" and part.get("type") == "text":
                full_text.append(part.get("text", ""))
        result = "".join(full_text).strip()
        if not result:
            raise ValueError("No translation received from OpenCode")
        return result


class BaiduTranslator(OpenAITranslator):
    # https://cloud.baidu.com/doc/qianfan-api/s/3m7of7vl5
    name = "baidu"
    envs = {
        "BAIDU_API_KEY": None,
        "BAIDU_MODEL": "ernie-4.5-turbo-128k",
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://qianfan.baidubce.com/v2"
        api_key = self.envs["BAIDU_API_KEY"]
        if not model:
            model = self.envs["BAIDU_MODEL"]
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class VolcanoTranslator(OpenAITranslator):
    # https://www.volcengine.com/docs/82379
    name = "volcano"
    envs = {
        "ARK_API_KEY": None,
        # Ark 用“推理接入点 ID”（ep-...）或模型 ID，随账号而变，不给默认值。
        "ARK_MODEL": None,
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://ark.cn-beijing.volces.com/api/v3"
        api_key = self.envs["ARK_API_KEY"]
        if not model:
            model = self.envs["ARK_MODEL"]
        if not model:
            raise ValueError(
                "Volcano Ark requires a model: set ARK_MODEL (endpoint id) "
                "or use -s volcano:<model>"
            )
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class CohereTranslator(OpenAITranslator):
    # https://docs.cohere.com/docs/openai-compatibility
    name = "cohere"
    envs = {
        "COHERE_API_KEY": None,
        "COHERE_MODEL": None,
    }
    CustomPrompt = True

    def __init__(
        self, lang_in, lang_out, model, envs=None, prompt=None, ignore_cache=False
    ):
        self.set_envs(envs)
        base_url = "https://api.cohere.ai/compatibility/v1"
        api_key = self.envs["COHERE_API_KEY"]
        if not model:
            model = self.envs["COHERE_MODEL"]
        if not model:
            raise ValueError(
                "Cohere requires a model: set COHERE_MODEL or use -s cohere:<model>"
            )
        super().__init__(
            lang_in,
            lang_out,
            model,
            base_url=base_url,
            api_key=api_key,
            ignore_cache=ignore_cache,
        )
        self.prompttext = prompt


class YoudaoTranslator(BaseTranslator):
    # https://ai.youdao.com/DOCSIRMA/html/trans/api/wbfy/index.html
    name = "youdao"
    #: v3 接口支持多个 q，一次请求返回同序的 translation 列表。
    supports_native_batch = True
    envs = {
        "YOUDAO_APP_KEY": None,
        "YOUDAO_APP_SECRET": None,
    }
    # 有道用 zh-CHS / zh-CHT 而不是 zh-CN；键必须小写（BaseTranslator 会 lower）。
    lang_map = {
        "zh": "zh-CHS",
        "zh-cn": "zh-CHS",
        "zh-tw": "zh-CHT",
        "en": "en",
        "ja": "ja",
        "ko": "ko",
        "fr": "fr",
        "de": "de",
        "es": "es",
        "ru": "ru",
        "pt": "pt",
        "it": "it",
        "vi": "vi",
        "ar": "ar",
        "th": "th",
        "nl": "nl",
        "pl": "pl",
        "tr": "tr",
        "uk": "uk",
        "id": "id",
    }

    def __init__(
        self, lang_in, lang_out, model, envs=None, ignore_cache=False, **kwargs
    ):
        self.set_envs(envs)
        super().__init__(lang_in, lang_out, model, ignore_cache)
        self._session_local = threading.local()
        self._proxy = _resolve_translator_proxy(envs)
        self.endpoint = "https://openapi.youdao.com/api"

    @property
    def session(self) -> "requests.Session":
        session = _thread_local_session(self)
        if self._proxy:
            session.proxies.update(self._proxy)
        return session

    @staticmethod
    def _truncate(text: str) -> str:
        """有道签名规则：≤20 字原样，否则首 10 + 长度 + 尾 10。"""
        return text if len(text) <= 20 else text[:10] + str(len(text)) + text[-10:]

    @classmethod
    def _sign(
        cls, app_key: str, text: str, salt: str, curtime: str, app_secret: str
    ) -> str:
        return cls._sign_many(app_key, [text], salt, curtime, app_secret)

    @classmethod
    def _sign_many(
        cls,
        app_key: str,
        texts: list[str],
        salt: str,
        curtime: str,
        app_secret: str,
    ) -> str:
        """多 q 签名：每个 q 都按「前 10 + 长度 + 后 10」截断后依次拼接。"""
        raw = (
            app_key
            + "".join(cls._truncate(t) for t in texts)
            + salt
            + curtime
            + app_secret
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @_provider_retry()
    def do_translate(self, text):
        salt = str(uuid.uuid4())
        curtime = str(int(time.time()))
        payload = {
            "q": text,
            "from": self.lang_in,
            "to": self.lang_out,
            "appKey": self.envs["YOUDAO_APP_KEY"],
            "salt": salt,
            "sign": self._sign(
                self.envs["YOUDAO_APP_KEY"],
                text,
                salt,
                curtime,
                self.envs["YOUDAO_APP_SECRET"],
            ),
            "signType": "v3",
            "curtime": curtime,
        }
        response = self.session.post(self.endpoint, data=payload, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        if str(data.get("errorCode", "0")) != "0":
            raise ValueError(
                f"Youdao error {data.get('errorCode')}: {data.get('msg') or ''}"
            )
        translated = data.get("translation") or []
        if not translated:
            raise ValueError("Youdao returned no translation")
        return translated[0]

    #: v3 单个请求最多 10 个 q（官方上限）；字符预算防止请求体过大。
    _BATCH_MAX = 10
    _BATCH_CHARS = 4000

    @_provider_retry()
    def translate_batch(self, texts: list[str]) -> list[str]:
        """Youdao 原生批量：多个 q 一次请求，按 translation 列表回填。

        分组超过段数/字符预算时拆分；任一请求失败只对该组逐条回退。
        """
        items = list(texts)
        results: list = [None] * len(items)
        misses = []
        for i, text in enumerate(items):
            cached = self.cache.get(text)
            if cached is not None:
                results[i] = cached
            else:
                misses.append((i, text))

        groups: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        current_len = 0
        for i, text in misses:
            if current and (
                len(current) >= self._BATCH_MAX
                or current_len + len(text) > self._BATCH_CHARS
            ):
                groups.append(current)
                current, current_len = [], 0
            current.append((i, text))
            current_len += len(text)
        if current:
            groups.append(current)

        for group in groups:
            if len(group) == 1:
                i, text = group[0]
                results[i] = self.translate(text)
                continue
            qs = [text for _, text in group]
            salt = str(uuid.uuid4())
            curtime = str(int(time.time()))
            payload = {
                "q": qs,
                "from": self.lang_in,
                "to": self.lang_out,
                "appKey": self.envs["YOUDAO_APP_KEY"],
                "salt": salt,
                "sign": self._sign_many(
                    self.envs["YOUDAO_APP_KEY"],
                    qs,
                    salt,
                    curtime,
                    self.envs["YOUDAO_APP_SECRET"],
                ),
                "signType": "v3",
                "curtime": curtime,
            }
            _throttle(self.default_rpm, self.name)
            began = time.perf_counter()
            try:
                response = self.session.post(
                    self.endpoint, data=payload, timeout=HTTP_TIMEOUT
                )
                response.raise_for_status()
                data = response.json()
                if str(data.get("errorCode", "0")) != "0":
                    raise ValueError(
                        f"Youdao error {data.get('errorCode')}: {data.get('msg') or ''}"
                    )
                translated = list(data.get("translation") or [])
                if len(translated) != len(group):
                    raise ValueError(
                        f"Youdao batch returned {len(translated)} results for "
                        f"{len(group)} inputs"
                    )
            except Exception as exc:
                _record_engine_call(
                    self.name, time.perf_counter() - began, "error", str(exc)
                )
                for i, text in group:
                    results[i] = self.translate(text)
                continue
            _record_engine_call(self.name, time.perf_counter() - began, "ok")
            for (i, text), output in zip(group, translated):
                results[i] = output
                self.cache.set(text, output)
        return [
            result if result is not None else items[i]
            for i, result in enumerate(results)
        ]


def build_translator_registry() -> list:
    """全部已注册翻译器类（build_translator / API / GUI 共用的单一事实来源）。"""
    return [
        GoogleTranslator,
        BingTranslator,
        DeepLTranslator,
        DeepLXTranslator,
        OllamaTranslator,
        XinferenceTranslator,
        AzureOpenAITranslator,
        OpenAITranslator,
        ZhipuTranslator,
        ModelScopeTranslator,
        SiliconTranslator,
        GeminiTranslator,
        AnthropicTranslator,
        AzureTranslator,
        TencentTranslator,
        BaiduTranslator,
        YoudaoTranslator,
        DifyTranslator,
        AnythingLLMTranslator,
        ArgosTranslator,
        LibreTranslateTranslator,
        GrokTranslator,
        GroqTranslator,
        DeepseekTranslator,
        MiniMaxTranslator,
        MoonshotTranslator,
        MistralTranslator,
        VolcanoTranslator,
        CohereTranslator,
        OpenAIlikedTranslator,
        QwenMtTranslator,
        X302AITranslator,
        OpenCodeTranslator,
    ]


def _build_single_translator(
    service, lang_in, lang_out, envs=None, prompt=None, ignore_cache=False
):
    """按 service 名构造**单个**翻译器（不套故障转移链）。"""
    param = service.split(":", 1)
    service_name = param[0]
    service_model = param[1] if len(param) > 1 else None
    if not envs:
        envs = {}
    for translator in build_translator_registry():
        if service_name == translator.name:
            return translator(
                lang_in,
                lang_out,
                service_model,
                envs=envs,
                prompt=prompt,
                ignore_cache=ignore_cache,
            )
    available = ", ".join(sorted(t.name for t in build_translator_registry()))
    raise ValueError(
        f"Unsupported translation service: {service_name!r} (available: {available})"
    )


def _fallback_engine_spec() -> str:
    """备用引擎配置：ConfigManager > ``PDF2ZH_FALLBACK_ENGINES``（空 = 不启用）。"""
    try:
        configured = ConfigManager.get("fallback_engines", None)
    except Exception:  # noqa: BLE001 -- 配置不可用不影响主流程
        configured = None
    return str(configured or os.environ.get("PDF2ZH_FALLBACK_ENGINES") or "").strip()


def build_translator(
    service, lang_in, lang_out, envs=None, prompt=None, ignore_cache=False
):
    """按 service 名构造翻译器实例（如 "google"、"ollama:model"）。

    模块级工厂，供正文翻译（TranslateConverter）与书签标题翻译复用。
    未匹配的 service 名抛出 ValueError。

    配置了 ``PDF2ZH_FALLBACK_ENGINES``（或 ConfigManager ``fallback_engines``）
    时返回故障转移链：主引擎失败自动切到备用引擎，见 :mod:`pdf2zh.failover`。
    """
    extra = _fallback_engine_spec()
    if extra:
        from pdf2zh.failover import FailoverTranslator, parse_engine_chain

        specs = parse_engine_chain(service, extra)
        if len(specs) > 1:
            return FailoverTranslator(
                specs,
                factory=_build_single_translator,
                lang_in=lang_in,
                lang_out=lang_out,
                envs=envs,
                prompt=prompt,
                ignore_cache=ignore_cache,
            )
    return _build_single_translator(
        service, lang_in, lang_out, envs, prompt, ignore_cache
    )


# === 进程级翻译器复用 ===
# TranslateConverter 每个 chunk 构造一次翻译器；自适应分块后一本书约 60 个
# 块，构造开销（SSL/连接池/缓存对象/配置检查）随之线性放大。键包含所有影响
# 行为的参数（含配置修订号），同键实例可安全复用：Session 按线程隔离、
# 缓存本身线程安全、OpenAI client 官方保证线程安全。
_SHARED_TRANSLATOR_MAX = 16
_shared_translators: "OrderedDict[tuple, Any]" = OrderedDict()
_shared_translators_lock = threading.Lock()


def get_shared_translator(
    service, lang_in, lang_out, envs=None, prompt=None, ignore_cache=False
):
    """构造或复用一个翻译器（进程内，有界 FIFO 淘汰）。

    与 :func:`build_translator` 的区别只在缓存：需要“每次都是全新实例”的
    调用方（测试、一次性探测）继续用 ``build_translator``。
    """
    key = (
        str(service),
        str(lang_in),
        str(lang_out),
        json.dumps(envs or {}, sort_keys=True, default=str),
        str(prompt) if prompt is not None else "",
        bool(ignore_cache),
        _fallback_engine_spec(),
        ConfigManager.revision(),
    )
    with _shared_translators_lock:
        inst = _shared_translators.get(key)
        if inst is not None:
            _shared_translators.move_to_end(key)
            return inst
    # 构造在锁外：可能较慢（读配置、建 client）；同键并发最多重复构造一次，
    # 后写入者覆盖前者，行为一致。
    inst = build_translator(service, lang_in, lang_out, envs, prompt, ignore_cache)
    with _shared_translators_lock:
        _shared_translators[key] = inst
        while len(_shared_translators) > _SHARED_TRANSLATOR_MAX:
            _shared_translators.popitem(last=False)
    return inst


def _reset_shared_translators() -> None:
    """清空复用表（测试隔离 / 配置热更新）。"""
    with _shared_translators_lock:
        _shared_translators.clear()
