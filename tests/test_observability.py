"""任务和会话规模告警及去重。"""

from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path

from .host_stubs import capture_logs, load_modules

PACKAGE_NAME = "selfreply_observability_test_package"


def _load_modules():
    return load_modules(PACKAGE_NAME, "scheduler", "models")


def _new_scheduler(tmp_path: Path):
    scheduler_mod, models = _load_modules()
    instance, gate, delay_tasks, background_tasks = _make_scheduler(tmp_path, scheduler_mod, models)
    return instance, scheduler_mod, models, gate, delay_tasks, background_tasks


def _make_scheduler(tmp_path: Path, scheduler, models):
    gate_mod = importlib.import_module(f"{PACKAGE_NAME}.session_gate")
    gate = gate_mod.SessionGate()
    delay_tasks: dict[str, asyncio.Task] = {}
    running_check_tasks: dict[str, asyncio.Task] = {}
    background_tasks: set[asyncio.Task] = set()

    def spawn(coro):
        return asyncio.create_task(coro)

    def check_session(
        umo, *, trigger, force, expected_generation, target_event=None, target_text=""
    ):
        return "ok"

    instance = scheduler.SessionScheduler(
        settings=models.Settings.from_config({}),
        gate=gate,
        image_cache_dir=tmp_path / "image_cache",
        spawn=spawn,
        should_run=lambda: True,
        state_for=lambda umo: models.SessionState(),
        check_session=check_session,
        clear_event=lambda _umo, _active_at: None,
        drop_older_images=lambda cutoff: None,
        delay_tasks=delay_tasks,
        running_check_tasks=running_check_tasks,
        background_tasks=background_tasks,
        last_events={},
        last_event_at={},
        last_decisions={},
        recent_image_events={},
        whitelist_runtime_umos={},
    )
    # 生产侧构造即起 1h 节流（SessionScheduler.__init__），这里清零让首轮清理立即触发。
    instance._last_cleanup = 0.0
    return instance, gate, delay_tasks, background_tasks


def _done_task() -> asyncio.Task:
    task = asyncio.create_task(asyncio.sleep(0))
    task.cancel()
    return task


def _restart_cleanup(instance) -> None:
    """让同一实例的下一轮清理重新触发：只跳过 1h 节流。

    刻意**不**动 ``_leak_warned``：回落去重是 ``_warn_leaks_if_needed`` 自己的职责
    （规模回落后它自己 discard），测试替它清就把被测行为绕过去了。
    """
    instance._last_cleanup = 0.0


def _threshold_records(caplog: object) -> list:
    return [record for record in caplog.records if "threshold" in record.getMessage()]


async def test_leak_warning_session_threshold(tmp_path: Path, caplog: object) -> None:
    scheduler, scheduler_mod, models, gate, delay_tasks, background_tasks = _new_scheduler(tmp_path)
    for i in range(models.LEAK_WARN_SESSION_THRESHOLD):
        gate.advance(f"s{i}")
    with capture_logs(caplog, scheduler_mod.logger, logging.WARNING):
        scheduler.cleanup_events_if_needed()
    records = [
        r for r in caplog.records if "session" in r.getMessage() and "threshold" in r.getMessage()
    ]
    assert records, "会话规模超阈值未告警"
    assert all(r.levelno == logging.WARNING for r in records)


async def test_leak_warning_no_repeat_until_recovered(tmp_path: Path, caplog: object) -> None:
    """回落前不重复告警；回落后可再次告警。"""
    scheduler, scheduler_mod, models, gate, delay_tasks, background_tasks = _new_scheduler(tmp_path)
    with capture_logs(caplog, scheduler_mod.logger, logging.DEBUG):
        scheduler.cleanup_events_if_needed()
        assert not _threshold_records(caplog)
        for i in range(models.LEAK_WARN_TASK_THRESHOLD):
            delay_tasks[f"s{i}"] = _done_task()
        _restart_cleanup(scheduler)
        scheduler.cleanup_events_if_needed()
        records = _threshold_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        _restart_cleanup(scheduler)
        scheduler.cleanup_events_if_needed()
        assert len(_threshold_records(caplog)) == 1, "回落前重复告警"
        delay_tasks.clear()
        _restart_cleanup(scheduler)
        scheduler.cleanup_events_if_needed()
        assert len(_threshold_records(caplog)) == 1, "回落清除标记后应可再告警"
        delay_tasks["again"] = _done_task()
        for i in range(models.LEAK_WARN_TASK_THRESHOLD):
            delay_tasks[f"a{i}"] = _done_task()
        _restart_cleanup(scheduler)
        scheduler.cleanup_events_if_needed()
        assert len(_threshold_records(caplog)) == 2, "回落后未重新告警"
