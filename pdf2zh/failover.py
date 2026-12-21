"""引擎故障转移链：主引擎失败时按顺序尝试备用引擎。

为什么需要
----------
匿名端点会按出口 IP 限流，付费服务也会 5xx / 超时 / key 失效。此前只能整个
任务失败，用户手动换引擎重跑（已解析、已翻译的页也白费）。这里在翻译器层做
一次**有界**的转移：

- 只对可恢复的失败转移（限流、网络、5xx、构造失败）；``KeyboardInterrupt``
  等照常上抛；
- 失败引擎进入冷却（默认 60s），后续段落不再反复撞它；
- 每次转移都写日志；``engine_used()`` 可供诊断/测试查询实际服务引擎。

配置
----
``PDF2ZH_FALLBACK_ENGINES``（或 ConfigManager 的 ``fallback_engines``）：
逗号或竖线分隔的引擎列表，如 ``bing,deepl``。为空时完全不启用（零开销）。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: 失败引擎的冷却时间（秒）。
COOLDOWN_SECONDS = 60.0

_cooldown_until: Dict[str, float] = {}
_cooldown_lock = threading.Lock()


def _in_cooldown(spec: str) -> bool:
    with _cooldown_lock:
        return _cooldown_until.get(spec, 0.0) > time.time()


def _mark_cooldown(spec: str, seconds: float = COOLDOWN_SECONDS) -> None:
    with _cooldown_lock:
        _cooldown_until[spec] = time.time() + seconds


def reset_cooldowns() -> None:
    """清空冷却表（测试隔离 / 用户手动重试）。"""
    with _cooldown_lock:
        _cooldown_until.clear()


def parse_engine_chain(primary: str, extra: str = "") -> List[str]:
    """``('google', 'bing,deepl')`` → ``['google', 'bing', 'deepl']``。

    去空、去重、保持顺序；``extra`` 同时接受逗号与竖线。
    """
    out: List[str] = []
    for part in [primary] + str(extra or "").replace(",", "|").split("|"):
        spec = (part or "").strip()
        if spec and spec not in out:
            out.append(spec)
    return out


class FailoverTranslator:
    """多引擎门面：接口与调用方实际用到的 ``BaseTranslator`` 子集一致。"""

    def __init__(
        self,
        specs: List[str],
        factory: Callable[..., Any],
        lang_in: str,
        lang_out: str,
        envs: Optional[dict] = None,
        prompt: Any = None,
        ignore_cache: bool = False,
    ) -> None:
        if not specs:
            raise ValueError("FailoverTranslator needs at least one engine")
        self._specs = list(specs)
        self._factory = factory
        self._lang_in = lang_in
        self._lang_out = lang_out
        self._envs = envs or {}
        self._prompt = prompt
        self._ignore_cache = ignore_cache
        self._instances: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._used = ""
        # 首个能构造成功的引擎作为“主引擎”：它的属性（lang_in/lang_out/cache）
        # 就是门面的属性。全部构造失败时直接报错，而不是带着半残对象继续。
        errors: List[str] = []
        for spec in self._specs:
            try:
                self._primary = self._get(spec)
                break
            except Exception as exc:  # noqa: BLE001 -- 缺凭据等构造失败
                errors.append(f"{spec}: {type(exc).__name__}: {exc}")
                logger.warning("engine %s unavailable at startup: %s", spec, exc)
        else:
            raise RuntimeError(
                "no translation engine could be initialized: " + "; ".join(errors)
            )

    # ── 构造与缓存 ────────────────────────────────────────────────────
    def _get(self, spec: str) -> Any:
        with self._lock:
            inst = self._instances.get(spec)
            if inst is None:
                inst = self._factory(
                    spec,
                    self._lang_in,
                    self._lang_out,
                    envs=self._envs,
                    prompt=self._prompt,
                    ignore_cache=self._ignore_cache,
                )
                self._instances[spec] = inst
            return inst

    # ── 门面属性 ──────────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self._specs[0]

    @property
    def lang_in(self) -> str:
        return getattr(self._primary, "lang_in", self._lang_in)

    @property
    def lang_out(self) -> str:
        return getattr(self._primary, "lang_out", self._lang_out)

    @property
    def cache(self) -> Any:
        return getattr(self._primary, "cache", None)

    @property
    def default_rpm(self) -> float:
        return float(getattr(self._primary, "default_rpm", 0.0) or 0.0)

    @property
    def max_input_chars(self) -> int:
        """已构造引擎中最严格的上限（备用引擎是惰性构造的，未知时按 0）。

        超限保护的兜底在 ``BaseTranslator._translate_respecting_limit``：
        即使这里返回 0，单个引擎也会自行切分，不会截断。
        """
        limits = [
            int(getattr(inst, "max_input_chars", 0) or 0)
            for inst in self._instances.values()
        ]
        positive = [n for n in limits if n > 0]
        return min(positive) if positive else 0

    def engine_used(self) -> str:
        return self._used or self._specs[0]

    def engine_specs(self) -> List[str]:
        return list(self._specs)

    # ── 翻译 ──────────────────────────────────────────────────────────
    def translate(self, text: str, ignore_cache: bool = False) -> str:
        errors: List[str] = []
        for spec in self._specs:
            if _in_cooldown(spec):
                errors.append(f"{spec}: cooling down")
                continue
            try:
                inst = self._get(spec)
                out = inst.translate(text, ignore_cache=ignore_cache)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:  # noqa: BLE001 -- 转移前记下原因
                errors.append(f"{spec}: {type(exc).__name__}: {exc}")
                logger.warning("engine %s failed (%s); trying next", spec, exc)
                _mark_cooldown(spec)
                continue
            if out is None or not str(out).strip():
                errors.append(f"{spec}: empty output")
                logger.warning("engine %s returned empty output; trying next", spec)
                _mark_cooldown(spec)
                continue
            if spec != self._specs[0]:
                logger.warning("translation served by fallback engine %s", spec)
            self._used = spec
            return out
        raise RuntimeError("all translation engines failed: " + "; ".join(errors))

    def do_translate(self, text: str) -> str:
        return self.translate(text)

    def translate_batch(self, texts: list[str]) -> list[str]:
        """批量翻译：逐条走故障转移（单条失败会自动切到下一个引擎）。"""
        return [self.translate(text) for text in texts]

    def __str__(self) -> str:
        return "failover(" + " -> ".join(self._specs) + ")"
