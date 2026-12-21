"""跨进程每引擎限速（pdf2zh.rate_limit）。

为什么：``_last_request_at`` 是进程级变量，并行页 worker / 批量并发各自持有
一份预算 → 实际 RPM = 配置值 × 进程数。这里验证基于文件锁的共享预算：
同引擎排队、不同引擎互不影响、并发调用方拿到错开的发送时刻。
"""

from __future__ import annotations

import concurrent.futures
import time

import pytest


@pytest.fixture()
def rate_env(monkeypatch, tmp_path):
    from pdf2zh import rate_limit

    monkeypatch.setenv("PDF2ZH_RATE_DIR", str(tmp_path))
    monkeypatch.setenv("PDF2ZH_RATE_CROSS_PROCESS", "1")
    rate_limit.reset()
    yield tmp_path
    rate_limit.reset()


def test_zero_interval_never_waits(rate_env):
    from pdf2zh.rate_limit import reserve

    assert reserve("engine", 0.0) == 0.0


def test_requests_are_spaced_on_the_shared_state(rate_env):
    from pdf2zh.rate_limit import reserve

    assert reserve("engine", 0.2) == 0.0, "第一个请求应立即发送"
    delay = reserve("engine", 0.2)
    assert 0.1 <= delay <= 0.2, delay


def test_each_engine_has_its_own_budget(rate_env):
    from pdf2zh.rate_limit import reserve

    assert reserve("google", 0.2) == 0.0
    # 给 Google 设的限速不该拖慢另一个服务商
    assert reserve("openai", 0.2) == 0.0


def test_concurrent_callers_get_staggered_slots(rate_env):
    from pdf2zh.rate_limit import reserve

    wakes: list[float] = []

    def call(_):
        time.sleep(reserve("engine", 0.05))
        wakes.append(time.monotonic())

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(call, range(4)))

    wakes.sort()
    # 4 个槽位跨越 3 个间隔（0.15s）；允许线程调度误差
    assert wakes[-1] - wakes[0] >= 0.1, wakes


def test_throttle_uses_the_shared_budget(rate_env, monkeypatch):
    from pdf2zh import translator

    monkeypatch.setattr(translator, "_request_interval", lambda default_rpm=0.0: 0.2)
    sleeps: list[float] = []
    monkeypatch.setattr(translator.time, "sleep", lambda s: sleeps.append(s))

    translator._throttle(0.0, "engine")
    translator._throttle(0.0, "engine")

    assert len(sleeps) == 1 and sleeps[0] > 0, sleeps


def test_cross_process_is_disabled_by_default_in_tests():
    from pdf2zh.rate_limit import cross_process_enabled

    assert cross_process_enabled() is False


def test_rate_limit_feedback_halves_the_rate(rate_env):
    from pdf2zh.rate_limit import note_rate_limited, reserve

    assert reserve("engine", 0.2) == 0.0
    note_rate_limited("engine")  # factor 1.0 → 0.5，间隔翻倍

    delay = reserve("engine", 0.2)
    assert 0.3 <= delay <= 0.4, f"退避没有生效：{delay}"


def test_recovery_creeps_back_after_backoff(rate_env):
    from pdf2zh.rate_limit import note_rate_limited, reserve

    reserve("engine", 0.2)
    note_rate_limited("engine")
    reserve("engine", 0.2)  # 以 2× 间隔预约，并恢复 1%

    # 预约值是“排到队尾的时间”，绝对值会随预约次数增长；
    # 每次预约的**增量**才是有效间隔。足够多次预约后应接近原始 0.2s。
    for _ in range(120):
        reserve("engine", 0.2)
    first = reserve("engine", 0.2)
    second = reserve("engine", 0.2)

    assert second - first <= 0.22, f"恢复太慢或没有恢复：增量 {second - first:.3f}s"


def test_backoff_is_bounded(rate_env):
    from pdf2zh.rate_limit import note_rate_limited, reserve

    reserve("engine", 0.2)
    for _ in range(20):
        note_rate_limited("engine")

    delay = reserve("engine", 0.2)
    assert delay <= 0.2 / 0.05 + 0.1, f"退避没有下限保护：{delay}"
