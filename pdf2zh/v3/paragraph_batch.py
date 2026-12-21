"""8.3.1 段落级 Batch 翻译（外移至 v3/ 侧通道，满足 converter.py strangulation 约束）。

依据 ``doc/performance_bottleneck_report.md`` §6.6/§8.3.1：单页约 59 个段落
翻译请求，网络 RTT 是长文档的主要成本之一。本模块把同页多段落合并为单次
翻译请求（RTT 减 70–90%），返回后按强分隔符切回：

- 开关 ``PDF2ZH_PARAGRAPH_BATCH=0`` 关闭（默认**开启**）；关闭时本模块退化
  为逐段并发翻译（与 converter 原 ``executor.map`` 语义一致），
  converter.py 无需感知开关 —— 满足 strangulation 行数死线；
- 聚合规则：跳过空段 / 纯公式占位符（``{vN}``）/ TOC 行；
- 按字符预算（``PDF2ZH_PARAGRAPH_BATCH_CHARS``，默认 2000）分批；
- 严格还原校验：切回段数不符或出现空段（LLM 吞掉分隔符 / 篡改格式）
  → 整批逐段回退 ``safe_worker``，失败场景下与逐段翻译语义完全一致，
  绝不产出错误译文。

为什么默认开启
--------------
默认关闭时每个段落一次请求。**请求次数就是 RPM**：325 页 / 1787 块、
``--thread 4`` 实测 90 秒发出 1367 个请求（约 15 次/秒），匿名端点
（google /m）直接从限流变成回 ``/sorry/index`` 验证码页，整书翻成原文。
打包把 N 个段落合成 1 次请求，是这里唯一能真正把 RPM 降下来的手段
（限流只是把速率摊平，请求次数一个没少）。

代价：单个请求体变大。对匿名 endpoints 而言换来的是不被封；对 LLM
（opencode/openai…）而言本来一次请求就要秒级，合并反而更划算。还原校验
失败会整批回落逐段，正确性不受影响。
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import queue
import re
import threading
import time
from typing import Callable, List, Optional, Sequence

log = logging.getLogger(__name__)

__all__ = [
    "PARA_BATCH_SEP",
    "batch_translate_paragraphs",
    "batch_translate_texts",
    "make_batching_translate_fn",
]

#: 强分隔符（文本中出现概率极低；被 LLM 改写时还原校验失败 → 逐段回退）。
PARA_BATCH_SEP = "\n\n=====PDF2ZH_PARAGRAPH_SEP=====\n\n"


def _batch_enabled() -> bool:
    """段落打包开关：``PDF2ZH_PARAGRAPH_BATCH=0`` 关闭，其余视为开启。

    默认开启的理由见模块 docstring：请求次数就是 RPM，不打包时长文档会把
    匿名翻译端点的 IP 限额打爆（实测 90 秒 1367 次请求 → 整书 429 回落原文）。
    """
    return os.environ.get("PDF2ZH_PARAGRAPH_BATCH", "1") != "0"


def _translate_threads() -> int:
    """并发翻译线程数（``PDF2ZH_PARAGRAPH_BATCH_THREADS``，默认 4）。"""
    try:
        return max(1, int(os.environ.get("PDF2ZH_PARAGRAPH_BATCH_THREADS") or 4))
    except (TypeError, ValueError):
        return 4


def _batch_chars_budget() -> int:
    """单批字符预算（``PDF2ZH_PARAGRAPH_BATCH_CHARS``，默认 4000）。

    默认 2000 时一页约 59 段仍要分 3~4 批。4000 是"请求体别大到被网关拒"
    和"请求次数尽量少"之间的折中：**请求次数就是 RPM**，而匿名端点封的是
    IP 而不是单请求大小。上限 16000 不变。
    """
    try:
        return max(
            200,
            min(int(os.environ.get("PDF2ZH_PARAGRAPH_BATCH_CHARS") or 4000), 16000),
        )
    except (TypeError, ValueError):
        return 4000


def _input_limit_of(fn) -> int:
    """引擎单请求输入上限：函数属性优先，其次绑定方法的宿主对象。"""
    limit = getattr(fn, "max_input_chars", None)
    if limit is None:
        limit = getattr(getattr(fn, "__self__", None), "max_input_chars", 0)
    try:
        return max(0, int(limit or 0))
    except (TypeError, ValueError):
        return 0


def _native_batch_callable(inner):
    """返回真正可用的原生批量函数；默认逐条实现不算原生批量。

    ``BaseTranslator.translate_batch`` 默认只是 ``[self.translate(t) ...]``：
    若把它当原生批量，批处理层会跳过分隔符合并，请求数不降反把并发调用
    串行进单线程 flusher。引擎需显式声明 ``supports_native_batch = True``
    （DeepL/Azure/Failover）。测试或外部适配器直接挂 ``.translate_batch``
    且没有该标记时仍按原生批量处理（向后兼容）。
    """
    batch = getattr(inner, "translate_batch", None)
    if not callable(batch):
        return None
    flag = getattr(inner, "supports_native_batch", None)
    if flag is False:
        return None
    if flag is True:
        return batch
    owner = getattr(batch, "__self__", None)
    if owner is not None:
        try:
            from pdf2zh.translator import BaseTranslator

            if isinstance(owner, BaseTranslator) and not getattr(
                owner, "supports_native_batch", False
            ):
                return None
        except Exception:  # noqa: BLE001 -- 类型判断失败按可调用处理
            pass
    return batch


def _translate_one(text: str, translate_fn) -> str:
    """单段翻译：空白原样返回，失败回落原文。"""
    if not (text or "").strip():
        return text
    try:
        return translate_fn(text) or text
    except BaseException:  # noqa: BLE001 -- 单段失败不拖垮整批
        return text


def batch_translate_paragraphs(
    texts: List[str],
    font_sigs: List[str],
    toc_specs: Optional[List[Optional[dict]]],
    safe_worker: Callable[[str, str], str],
    thread: int = 0,
    keep: Optional[Sequence[bool]] = None,
    cache_get: Optional[Callable[[str, str], Optional[str]]] = None,
    cache_set: Optional[Callable[[str, str, str], None]] = None,
) -> List[str]:
    """同页多段合并翻译，返回与 ``texts`` 同序的译文列表。

    ``PDF2ZH_PARAGRAPH_BATCH != "1"`` 时退化为逐段并发翻译（语义与 converter
    原 ``executor.map(_safe_worker, sstk, _font_sigs)`` 一致），调用方无需感知。

    Args:
        texts: 段落文本列表（与 sstk 同序）。
        font_sigs: 每段的字体缓存签名（逐段回退时使用）。
        toc_specs: 每段的 TOC 元数据（None=非目录行；目录行不打包）。
        safe_worker: 逐段翻译回调 ``fn(text, font_sig) -> str``。
        thread: 并发线程数；0/负值回落默认 4。
        keep: 逐段布尔掩码；True 的段落**原样保留、绝不进翻译器**
            （Phase 1 代码保护）。默认全 False（正常翻译）。

    Returns:
        与 ``texts`` 同序的译文列表。
    """
    # 防御性对齐：侧通道钩子改写 texts 后 font_sigs 必须同步（历史 bug：
    # toc_split 重切 sstk 漏改 pfkstk → font_sigs[i] IndexError 崩页）。
    # 失同步时兜底补齐/截断，保证任何 hook 失步不再炸翻译。
    if len(font_sigs) != len(texts):
        font_sigs = (
            list(font_sigs) + [""] * (len(texts) - len(font_sigs))
            if len(font_sigs) < len(texts)
            else font_sigs[: len(texts)]
        )
    workers = max(1, thread or _translate_threads())
    if keep is None:
        keep = [False] * len(texts)

    if not _batch_enabled():
        # 开关关闭 → 逐段并发翻译（与原 executor.map 路径一致）；
        # keep=True 的段落走 passthrough（返回原文，不触碰翻译器/缓存）。
        def _fn(i: int) -> str:
            if keep[i]:
                return texts[i]
            return safe_worker(texts[i], font_sigs[i])

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as _ex:
            return list(_ex.map(_fn, range(len(texts))))

    sep = PARA_BATCH_SEP
    n = len(texts)
    news: List[Optional[str]] = [None] * n

    packable = []
    for i, t in enumerate(texts):
        if keep[i]:
            continue  # Phase 1 代码保护：绝不打包进批量翻译请求
        if not t.strip():
            continue
        if re.match(r"^\{\\?v\d+\}$", t.strip()):
            continue  # 纯公式占位符段
        if toc_specs is not None and toc_specs[i] is not None:
            continue  # 目录行单独翻译（compose_toc_title 依赖原样输出）
        # 缓存感知：已缓存段落直接回填，不参与打包，避免 joined 请求掩盖单段缓存命中。
        if cache_get is not None:
            try:
                cached = cache_get(t, (font_sigs[i] if i < len(font_sigs) else ""))
            except TypeError:
                cached = cache_get(t)
            if cached is not None:
                news[i] = cached
                continue
        packable.append(i)

    if len(packable) < 2:

        def _fn_short(i: int) -> str:
            if keep[i]:
                return texts[i]
            return safe_worker(texts[i], font_sigs[i])

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as _ex:
            return list(_ex.map(_fn_short, range(n)))

    # 按字符预算聚合成批
    budget = _batch_chars_budget()
    batches: List[List[int]] = []
    cur: List[int] = []
    cur_len = 0
    for i in packable:
        seg_len = len(texts[i]) + len(sep)
        if cur and cur_len + seg_len > budget:
            batches.append(cur)
            cur = []
            cur_len = 0
        cur.append(i)
        cur_len += seg_len
    if cur:
        batches.append(cur)

    def _translate_batch(indices: List[int]):
        joined = sep.join(texts[i] for i in indices)
        try:
            result = safe_worker(joined, "")
            parts = result.split(sep)
            if len(parts) == len(indices) and all(p.strip() for p in parts):
                if cache_set is not None:
                    for idx, part in zip(indices, parts):
                        try:
                            cache_set(
                                texts[idx],
                                part,
                                (font_sigs[idx] if idx < len(font_sigs) else ""),
                            )
                        except TypeError:
                            cache_set(texts[idx], part)
                return indices, parts
        except Exception:  # noqa: BLE001 -- 失败统一逐段回退
            pass
        # 还原失败 / 服务异常 → 逐段回退（与逐段语义完全一致）
        fallback = [safe_worker(texts[i], font_sigs[i]) for i in indices]
        return indices, fallback

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(_translate_batch, batches))
    for indices, parts in results:
        for i, part in zip(indices, parts):
            news[i] = part

    for i in range(n):
        if keep[i]:
            news[i] = texts[i]  # Phase 1 代码保护：原样保留（兼容非 Keep 集合外漏网）
        elif news[i] is None:
            news[i] = safe_worker(texts[i], font_sigs[i])
    return news


# ── 动态批处理：并发到达的 translate_fn 攒成一撮 ──────────────────────────
#: 攒批窗口（秒）。只影响"并发请求正在到达"的场景；串行翻译不等待。
_BATCH_WAIT = 0.025


def _batch_wait() -> float:
    """攒批窗口：``PDF2ZH_PARAGRAPH_BATCH_WAIT``（0–0.5s，默认 25ms）。

    单请求占主导的引擎（LLM）可调小以减少固定等待；高并发匿名端点可调大
    以提高合并率。上限 0.5s，避免把交互式翻译拖慢。
    """
    raw = (os.environ.get("PDF2ZH_PARAGRAPH_BATCH_WAIT") or "").strip()
    if not raw:
        return _BATCH_WAIT
    try:
        return min(0.5, max(0.0, float(raw)))
    except ValueError:
        return _BATCH_WAIT


#: flush 线程的空闲退出时间（秒）。见 ``make_batching_translate_fn`` 里的说明：
#: 每个包装器各起一个 flush 线程，不设空闲上限就会随任务数无界增长。
_IDLE_EXIT = 300.0


def _flush_batch(inner, batch, sep, cache_set=None):
    """把一批文本合成一次请求，再按分隔符切回；任何不一致都整批逐段回落。"""
    if len(batch) == 1:
        text, ev, box = batch[0]
        try:
            box["ok"] = True
            box["result"] = inner(text)
            if cache_set is not None:
                try:
                    cache_set(text, box["result"])
                except TypeError:
                    cache_set(text, box["result"], "")
        except BaseException as exc:  # noqa: BLE001
            box["ok"] = False
            box["error"] = exc
        finally:
            ev.set()
        return

    # 引擎若有真正实现原生批量接口（DeepL/Azure），优先用它：一次请求
    # 多段、不依赖分隔符还原。BaseTranslator 默认逐条实现不算原生批量。
    native_batch = _native_batch_callable(inner)
    if native_batch is not None:
        try:
            results = native_batch([t for t, _ev, _box in batch])
            if len(results) == len(batch):
                for (_text, ev, box), part in zip(batch, results):
                    box["ok"] = True
                    box["result"] = part
                    ev.set()
                return
        except BaseException:  # noqa: BLE001 -- 回落到分隔符合并
            pass
    joined = sep.join(t for t, _ev, _box in batch)
    try:
        parts = inner(joined).split(sep)
        if len(parts) != len(batch) or not all(p.strip() for p in parts):
            raise ValueError("reassembly failed")
    except BaseException:  # noqa: BLE001 -- 整批逐段回落，语义与不打包一致
        for text, ev, box in batch:
            try:
                box["ok"] = True
                box["result"] = inner(text)
                if cache_set is not None:
                    try:
                        cache_set(text, box["result"])
                    except TypeError:
                        cache_set(text, box["result"], "")
            except BaseException as exc:  # noqa: BLE001
                box["ok"] = False
                box["error"] = exc
            finally:
                ev.set()
        return

    if cache_set is not None:
        for (text, _ev, _box), part in zip(batch, parts):
            try:
                cache_set(text, part)
            except TypeError:
                cache_set(text, part, "")
    for (text, ev, box), part in zip(batch, parts):
        box["ok"] = True
        box["result"] = part
        ev.set()


def make_batching_translate_fn(
    inner,
    max_chars: int = 4000,
    wait: Optional[float] = None,
    enabled: bool = True,
    cache_get: Optional[Callable[[str], Optional[str]]] = None,
    cache_set: Optional[Callable[[str, str, str], None]] = None,
):
    """给 ``translate_fn`` 包一层动态批处理：并发到达的请求合并成一次调用。

    为什么需要它：``document_model.translate_document`` 按块并发调 ``translate_fn``
    （magicpdf 链路，GUI 也在上面）。**请求次数就是 RPM** —— 实测 325 页 / 1787 块、
    ``--thread 4`` 在 90 秒内发出 1367 个请求，匿名 Google 端点直接回
    ``/sorry/index`` 验证码页，整书回落原文。上面的静态打包
    （``batch_translate_paragraphs``）只服务于 legacy ``converter.py``，magicpdf
    这条链路一直是"一块一请求"。

    做法：调用方无感知。请求先进队列，一个后台 flush 线程把当前积压攒成一批，
    用强分隔符合并成**一次**调用，返回后按分隔符切回各处。

    语义保证（与不打包逐字一致）：
    - 分隔符被吞 / 段数不符 / 出现空段 / 任何异常 → 整批**逐段回落**，
      绝不产出错位译文；
    - 空白文本直接返回原文，**不触碰翻译器** —— 与静态打包一致：
      白占一次请求就是白占一份 RPM。

    ``wait`` 是攒批窗口。串行场景下（``workers<=1``）调用方根本不会包装本函数，
    所以这里不必区分"独孤请求"，只管把积压攒大。
    """
    sep = PARA_BATCH_SEP
    if wait is None:
        wait = _batch_wait()
    q: "queue.Queue" = queue.Queue()
    spawn_lock = threading.Lock()
    # 引擎能力：合并文本不得超过单请求上限（含分隔符），否则必被截断/切分，
    # 分隔符还原失败，整批还要多付一次请求。
    _limit = _input_limit_of(inner)
    if _limit > 0:
        max_chars = min(max_chars, max(200, _limit - len(sep)))

    def _flusher():
        while True:
            try:
                first = q.get(timeout=_IDLE_EXIT)
            except queue.Empty:
                # 空闲超时就退出。每个 ``translate_document`` 都会建一个 flush
                # 线程；不设上限的话，长驻 sidecar 翻 N 个文件就漏 N 个线程 ——
                # 实测 30 次包装后常驻线程从 1 涨到 31。5 分钟足以覆盖"一次任务
                # 翻译途中偶尔停顿"，而任务之间的空隙远长于此。
                return
            if first is None:
                return
            batch = [first]
            total = len(first[0])
            deadline = time.monotonic() + wait
            while total < max_chars:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    # 阻塞到“下一条到达”或攒批窗口结束：此前是 2ms 忙等循环，
                    # 每个批次空转最多 25ms（多任务时纯 CPU 消耗）。
                    nxt = q.get(timeout=remaining)
                except queue.Empty:
                    break
                batch.append(nxt)
                total += len(nxt[0])
            try:
                _flush_batch(inner, batch, sep, cache_set=cache_set)
            except BaseException:  # noqa: BLE001
                # 兜底：任何漏网异常都不许把等结果的调用方永久挂住。挂住比报错糟得
                # 多 —— 整篇翻译静默卡死，连"回落原文"的机会都没有。
                for _text, ev, box in batch:
                    if not box.get("ok"):
                        box["ok"] = False
                        box.setdefault("error", RuntimeError("packing flusher failed"))
                    ev.set()

    # flush 线程引用 + 启动用的锁。``fn`` 每次请求都要确认它还活着 —— 空闲退出
    # 之后若不再拉起，请求会永远等不到结果（整篇翻译静默卡死）。
    state = {"thread": None}

    def _ensure_flusher():
        t = state["thread"]
        if t is not None and t.is_alive():
            return
        with spawn_lock:
            t = state["thread"]
            if t is not None and t.is_alive():
                return
            t = threading.Thread(target=_flusher, name="para-batch-flush", daemon=True)
            state["thread"] = t
            t.start()

    _ensure_flusher()

    def fn(text):
        if not (text or "").strip():
            return text  # 空白段原样保留：不发请求
        if cache_get is not None:
            try:
                cached = cache_get(text)
            except TypeError:
                cached = cache_get(text, "")
            if cached is not None:
                return cached
        _ensure_flusher()
        ev = threading.Event()
        box: dict = {}
        q.put((text, ev, box))
        ev.wait()
        if not box.get("ok"):
            raise box["error"]
        return box["result"]

    # 下游（list / TOC 渲染）拿到的仍是这个包装后的函数：把能力一起传下去，
    # 它们在合并多段时才能继续守住同一上限。
    fn.max_input_chars = max_chars
    return fn


def batch_translate_texts(
    texts: Sequence[str],
    translate_fn: Optional[Callable[[str], str]],
    sep: str = PARA_BATCH_SEP,
) -> List[str]:
    """把多段文本合并为一次翻译请求，返回同序译文；失败逐段回退。

    用于 list item / TOC title 等"同块多次调用 translate_fn"的场景，把 N 次
    请求压成 1 次。严格还原校验：切回段数不符或出现空段 → 逐段回退。
    """
    items = list(texts or [])
    n = len(items)
    if n == 0:
        return []
    if translate_fn is None:
        return [t for t in items]
    if n == 1:
        return [_translate_one(items[0], translate_fn)]

    joined = sep.join(items)
    limit = _input_limit_of(translate_fn)
    if limit > 0 and len(joined) > limit:
        # 合并后超限：请求必被截断/切分，分隔符还原不了。直接逐段，
        # 省掉一次注定失败的多余请求。
        return [_translate_one(t, translate_fn) for t in items]
    try:
        parts = (translate_fn(joined) or joined).split(sep)
        if len(parts) == n and all((p or "").strip() for p in parts):
            # 探针校验：防止"整段包裹"类翻译器产生伪切分（每部分必须与逐段翻译一致）
            try:
                probe = translate_fn(items[0])
            except BaseException:  # noqa: BLE001
                probe = None
            if probe is None or probe == parts[0]:
                return [p for p in parts]
    except BaseException:  # noqa: BLE001
        pass
    # 逐段回退
    return [_translate_one(t, translate_fn) for t in items]
