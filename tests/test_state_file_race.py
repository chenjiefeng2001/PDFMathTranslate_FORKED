"""跨进程状态文件竞态的回归测试（真实故障：PermissionError 打死译文段落）。

真实日志（桌面端 12 文件 / K=2 批量）：

    Error translating paragraph. Paragraph: 3CXkb (in this setting.).
    Error: [WinError 5] Access is denied:
    '...\\pdf2zh_endpoint_health\\.ep-ylglafom.tmp' ->
    '...\\pdf2zh_endpoint_health\\ep-bc599e5a57aa1007711e952f.json'

以及 2 条 ``rate_limit.py:94 _lock`` 的 ``[Errno 13] Permission denied``。

状态文件只承载「冷却多久 / 节流多久」，丢一次写入最多让节流少生效一轮；
绝不能让异常冒泡到 translator 并让整段译文被判失败。这里把这条约定钉住。
"""

from __future__ import annotations

import json
import os
import threading

import pytest

from pdf2zh import atomic_state
from pdf2zh import endpoint_health
from pdf2zh import rate_limit


@pytest.fixture()
def state_dir(tmp_path, monkeypatch):
    directory = tmp_path / "state"
    monkeypatch.setenv("PDF2ZH_ENDPOINT_HEALTH_DIR", str(directory))
    monkeypatch.setenv("PDF2ZH_RATE_DIR", str(directory))
    endpoint_health.reset()
    return directory


def test_replace_retries_then_succeeds(state_dir, monkeypatch):
    """前两次 WinError 5、第三次成功时，状态必须真的落盘。"""
    calls = {"n": 0}
    real_replace = os.replace

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    failures, cooldown = endpoint_health.record_failure("google:scraper:x")

    assert failures == 1
    assert cooldown > 0
    assert calls["n"] == 3
    state = json.loads(
        (
            state_dir / (endpoint_health._file_stem("google:scraper:x") + ".json")
        ).read_text(encoding="ascii")
    )
    assert state["failures"] == 1


def test_record_failure_never_propagates_permission_error(state_dir, monkeypatch):
    """即使替换永远失败，``record_failure`` 也只放弃写入，绝不抛异常。"""

    def always_denied(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(atomic_state.os, "replace", always_denied)
    failures, cooldown = endpoint_health.record_failure("google:scraper:x")
    assert failures == 1
    assert cooldown > 0
    # 没有冷却文件 → 端点仍可尝试（宁可多试一次，也不能丢译文）
    assert endpoint_health.is_available("google:scraper:x") is True
    # 临时文件不残留
    leftovers = [p for p in state_dir.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_record_success_never_raises(state_dir, monkeypatch):
    monkeypatch.setattr(
        atomic_state.os, "replace", lambda *a, **k: None
    )  # 写入路径不受影响
    endpoint_health.record_success("google:scraper:x")  # 无文件也不应抛


def test_rate_limit_lock_failure_degrades_instead_of_raising(state_dir, monkeypatch):
    """抢锁失败（Errno 13）时降级为无锁：预约必须正常返回。"""
    monkeypatch.setenv("PDF2ZH_RATE_CROSS_PROCESS", "1")
    monkeypatch.setattr(rate_limit, "_lock", lambda handle: False)
    slept = rate_limit.reserve("google", interval=1.0)
    assert slept >= 0.0
    rate_limit.note_rate_limited("google")  # 同样不得抛


def test_endpoint_lock_timeout_degrades_instead_of_raising(state_dir, monkeypatch):
    """R-14：端点健康抢锁超时返回 False，记失败/记成功都必须正常返回。

    真实审计（12 文件 / K=2）里 14 段译文被 ``_lock`` 的 5 s 死线打死，其中
    7 段栈在 ``record_success``——译文已经拿到，只是「记成功」抢不到锁。
    """
    monkeypatch.setattr(endpoint_health, "_lock", lambda handle: False)
    failures, cooldown = endpoint_health.record_failure("google:scraper:lockless")
    assert failures == 1
    assert cooldown > 0
    endpoint_health.record_success("google:scraper:lockless")  # 不得抛
    assert endpoint_health.is_available("google:scraper:lockless") is True


def test_endpoint_health_lock_error_never_propagates(state_dir, monkeypatch):
    """即使 ``_lock`` 直接抛 PermissionError（旧版行为），也不得冒泡给调用方。"""

    def boom(handle):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(endpoint_health, "_lock", boom)
    failures, cooldown = endpoint_health.record_failure("google:scraper:denied")
    assert failures == 1
    assert cooldown > 0
    endpoint_health.record_success("google:scraper:denied")


def test_endpoint_health_concurrent_updates_stay_parseable(state_dir, monkeypatch):
    """多线程（并行页 worker 的进程内类比）同时记健康状态：不抛且 JSON 不损坏。"""
    monkeypatch.setattr(endpoint_health, "_LOCK_DEADLINE", 0.5)
    errors = []

    def worker(idx):
        for _ in range(50):
            try:
                endpoint_health.record_failure("google:json:hot")
                endpoint_health.record_success("google:json:hot")
            except Exception as exc:  # noqa: BLE001 -- 就是被测的「不应抛」
                errors.append(exc)
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    state_path = state_dir / (endpoint_health._file_stem("google:json:hot") + ".json")
    if state_path.exists():
        json.loads(state_path.read_text(encoding="ascii"))  # 不得是半个 JSON
    endpoint_health.record_failure("google:json:hot")  # 冷却表仍可写
    assert [p.name for p in state_dir.iterdir() if p.name.endswith(".tmp")] == []


def test_rate_limit_state_write_is_atomic(state_dir):
    """状态写入走临时文件 + 替换：并发读者不会读到半个 JSON。"""
    monkeypatch_dir = str(state_dir)
    os.environ["PDF2ZH_RATE_DIR"] = monkeypatch_dir
    rate_limit.reserve("google", interval=1.0)
    state_path = state_dir / "google.state"
    assert state_path.is_file()
    data = json.loads(state_path.read_text(encoding="ascii"))
    assert set(data) == {"last", "factor"}
    assert [p.name for p in state_dir.iterdir() if p.name.endswith(".tmp")] == []
