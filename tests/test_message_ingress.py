"""消息入口的开关、事件资格和资源边界。"""

from __future__ import annotations

import asyncio
import sys

import pytest

from ._support import make_event
from .host_stubs import until, with_plugin

UMO = "fake:group:123"


async def _feed(plugin, event) -> None:
    from importlib import import_module

    package = plugin.__class__.__module__.rsplit(".", 1)[0]
    module = import_module(f"{package}.message_ingress")
    await module.handle_incoming_message(plugin, event)


def test_message_trigger_switch_off_schedules_no_check(tmp_path) -> None:
    """关掉「消息后触发」后不得再排延迟检查。

    缺陷形态：``_schedule_message_check`` 开头的早退是该开关的唯一执行点
    （``session_check_guard`` 不查它）。删掉早退后开关变成空转——用户以为
    关了消息触发，机器人仍对每条白名单消息主动接话。
    """

    async def scenario(plugin, main):
        assert plugin.settings.enabled_message_trigger is False
        await _feed(plugin, make_event(message_str="今天天气不错"))
        # 消息本身仍要记录（观察窗口与历史），只是不排检查
        assert UMO in plugin._last_events, "消息没被记录"
        assert UMO not in plugin._delay_tasks, "消息触发开关已关闭，却仍然排了延迟检查"

    with_plugin(tmp_path, scenario, enabled_message_trigger=False)


def test_message_path_runs_event_cleanup(tmp_path) -> None:
    """消息路径必须跑事件回收，否则内存只涨不落。

    缺陷形态：``handle_incoming_message`` 末尾的 ``cleanup_events_if_needed()``
    是默认配置下唯一的回收点（另一处只在巡检循环里，由默认关闭的
    ``enabled_patrol_trigger`` 把守）。删掉它，每个进过插件的会话各留一份事件
    与裁决条目，``GET /status`` 的回显随会话数单调变大。
    """

    async def scenario(plugin, main):
        calls = {"n": 0}
        original = plugin._scheduler.cleanup_events_if_needed

        def counted() -> None:
            calls["n"] += 1
            original()

        plugin._scheduler.cleanup_events_if_needed = counted
        try:
            await _feed(plugin, make_event(message_str="你好"))
        finally:
            plugin._scheduler.cleanup_events_if_needed = original
        assert calls["n"] >= 1, "消息路径没有触发事件回收，内存只涨不落"

    with_plugin(tmp_path, scenario)


def test_ignored_message_invalidates_stale_reply(tmp_path) -> None:
    """被忽略的消息（忽略名单发送者）必须作废未发出的旧回复。

    缺陷形态：``_accepted_content`` 里对 ignored/empty 的代次推进是它们
    唯一的代次推进路径——这两类消息都在 ``_record_message`` 之前返回。删掉它，
    群里被拉黑的人发言或有人刷贴纸时，上一轮已经排好的主动回复不作废，机器人
    拿着过期上下文接话，甚至回复到已经翻篇的话题上（契约 §6.3）。
    """

    async def scenario(plugin, main):
        assert plugin.settings.abandon_stale_on_new_message is True
        await _feed(plugin, make_event(message_str="先说一句"))
        before = plugin._gate.current(UMO)

        ignored = make_event(message_str="被我忽略的人说话", sender_id="blocked")
        await _feed(plugin, ignored)
        after = plugin._gate.current(UMO)

        assert after > before, (
            f"被忽略的消息没有推进代次（{before} -> {after}）：旧的主动回复不会作废"
        )
        # 只推进代次，不走 ``invalidate`` 的级联清理：最近事件与保护窗口内的
        # 图片索引必须留着（契约 §8），否则一次 @Bot 或一条表情包就让巡检
        # 因「没有可用的最近消息事件」静默跳过该会话。
        assert plugin._last_events.get(UMO) is not None, "被忽略的消息抹掉了最近事件"
        # 被忽略的消息不进观察窗口
        assert plugin._state_for(UMO).recent[-1].text != "被我忽略的人说话"

    with_plugin(
        tmp_path, scenario, ignored_sender_ids={"blocked"}, abandon_stale_on_new_message=True
    )


def test_empty_message_is_rejected(tmp_path) -> None:
    """清完后既无文本也无图的消息必须被拒，不得记成图片消息。

    缺陷形态：纯提及消息剥离提及后为空且无图片时
    ``empty=True``。删掉那道早退，函数落到 ``return clean_text or "[图片]"``，
    一条没有内容的消息被当成图片消息记进历史并触发延迟检查——机器人可能对空气
    主动回复，历史里还会出现假的 ``[图片]``。
    """

    async def scenario(plugin, main):
        # 纯提及消息：原文非空（不会被 should_ignore_event 的"空文本"一支捞走），
        # 但 strip_leading_mentions 剥离 @xxx 后为空——只有 empty 那一支
        # 能拦住它。
        await _feed(plugin, make_event(message_str="@someone"))
        assert UMO not in plugin._last_events, "空内容消息被记进了事件缓存"
        assert UMO not in plugin._delay_tasks, "空内容消息排了延迟检查"
        assert not plugin._state_for(UMO).recent, "空内容消息进了会话历史"

    with_plugin(tmp_path, scenario)


def test_stopped_event_is_dropped(tmp_path) -> None:
    """已被别的插件 ``stop()`` 的事件不得再进本插件管线。

    缺陷形态：``_eligible_session`` 的 ``event.is_stopped()`` 子句。AstrBot
    生态里指令框架、过滤器会 ``event.stop()``，本插件装在同一个事件流上；
    删掉这道闸，别人已经接走的消息仍被记状态、排延迟检查，可能和另一个插件
    重复回应。
    """

    async def scenario(plugin, main):
        event = make_event(message_str="别人已经接走的消息")
        event.stop_event()
        assert event.is_stopped() is True
        await _feed(plugin, event)
        assert UMO not in plugin._last_events, "已 stop 的事件被记进了事件缓存"
        assert UMO not in plugin._delay_tasks, "已 stop 的事件排了延迟检查"
        assert not plugin._whitelist_runtime_umos, "已 stop 的事件仍登记了运行时 UMO"

    with_plugin(tmp_path, scenario)


def test_non_whitelisted_session_is_dropped(tmp_path) -> None:
    """非白名单会话必须在入口就被丢，不得占状态与磁盘。

    缺陷形态：``_eligible_session`` 的白名单闸。删掉后机器人所在但未加白名单的
    群/私聊，每条消息都写进 ``_whitelist_runtime_umos``、事件缓存与落盘状态。
    发送最终仍被 ``session_check_guard`` 挡住（所以不外发），但内存与磁盘被白白
    占用，``GET /status`` 的会话计数也会虚高。
    """

    outsider = "fake:group:999"

    async def scenario(plugin, main):
        await _feed(plugin, make_event(umo=outsider, message_str="未加白的群"))
        assert outsider not in plugin._last_events, "非白名单会话被记进了事件缓存"
        assert outsider not in plugin._delay_tasks, "非白名单会话排了延迟检查"
        assert outsider not in plugin._whitelist_runtime_umos, "非白名单会话登记进了运行时 UMO 表"
        assert not plugin._state_for(outsider).recent, "非白名单会话进了会话历史"

    with_plugin(tmp_path, scenario)


def test_direct_call_message_does_not_schedule_check(tmp_path) -> None:
    """直接点名（@Bot）的消息只更新观察窗口，不排主动回复检查。

    ``_accepted_content`` 对 ignored 且为显式直接调用的消息会刷新
    ``last_active_at``（以及可选的 ``last_proactive_observed_at``），随后
    ``return None``——点名由 AstrBot 自己回复，本插件不该再排一次延迟检查，
    否则同一句话被回两遍。
    """

    async def scenario(plugin, main):
        event = make_event(message_str="@Bot 在吗")
        event.is_at_or_wake_command = True
        await _feed(plugin, event)
        assert UMO not in plugin._delay_tasks, "点名消息排了延迟检查，会被回两遍"
        assert plugin._state_for(UMO).last_active_at > 0, "点名消息没刷新观察窗口"

    with_plugin(tmp_path, scenario)


def test_accepted_message_records_and_schedules(tmp_path) -> None:
    """对照组：正常消息必须既记录又排检查。

    没有这条，上面六条删掉守卫后也可能因为整条路径压根不通而假绿。
    """

    async def scenario(plugin, main):
        await _feed(plugin, make_event(message_str="正常消息"))
        assert UMO in plugin._last_events, "正常消息没被记录"
        assert UMO in plugin._delay_tasks, "正常消息没排延迟检查"
        assert plugin._state_for(UMO).recent, "正常消息没进会话历史"

    with_plugin(tmp_path, scenario)


def test_mentions_of_other_people_reach_judge_context(tmp_path) -> None:
    async def scenario(plugin, main):
        text = "@小明(456) 你周末来吗？"
        await _feed(plugin, make_event(message_str=text))
        prompt = await plugin._decision.build_decision_prompt(
            UMO, plugin._state_for(UMO), "message_delay"
        )
        assert text in prompt

    with_plugin(tmp_path, scenario)


@pytest.mark.parametrize("skip_direct", [True, False])
@pytest.mark.parametrize(
    "streaming", ["finish", "flag", "off", "tool", "media", "direct", "segments"]
)
def test_direct_reply_defers_followup_and_rechecks_with_answer(
    tmp_path, monkeypatch, skip_direct, streaming
) -> None:
    async def scenario(plugin, main):
        ingress = sys.modules[f"{main.__package__}.message_ingress"]
        plugin_state = sys.modules[f"{main.__package__}.plugin_state"]
        clock = [1000.0]
        monkeypatch.setattr(ingress, "now_ts", lambda: clock[0])
        monkeypatch.setattr(plugin_state, "now_ts", lambda: clock[0])
        monkeypatch.setattr(plugin._decision, "_clock", lambda: clock[0])
        entered = asyncio.Event()
        finish = asyncio.Event()
        direct = make_event(message_str="@Bot 怎样安装？", sender_id="alice")
        direct.is_at_or_wake_command = True
        old_generation = plugin._gate.advance(UMO)

        async def ordinary_reply():
            await plugin.on_message(direct)
            entered.set()
            await finish.wait()
            if streaming == "direct":
                await direct.send(direct.plain_result("上传插件 ZIP 即可安装。"))
                return
            if streaming == "finish":
                direct.set_result(direct.plain_result("我看一下。"))
                await plugin.on_decorating_result(direct)
                await direct.send(direct.get_result())
                await plugin.on_after_message_sent(direct)
                direct.clear_result()
            direct.set_result(direct.plain_result("上传插件 ZIP 即可安装。"))
            if streaming == "media":
                await plugin.on_decorating_result(direct)
                await plugin.on_message(make_event(message_str="页面已经打开", sender_id="alice"))
                direct.get_result().chain = []
            await direct.send(direct.get_result())
            if streaming == "finish":
                direct.get_result().set_result_content_type(
                    ingress.ResultContentType.STREAMING_FINISH
                )
            elif streaming == "flag":
                direct.set_extra("_streaming_finished", True)
            elif streaming == "tool":
                direct.set_extra(
                    "_send_message_to_user_current_session_plain_texts", ["上传插件 ZIP 即可安装。"]
                )
            else:
                if streaming == "segments":
                    direct.set_extra(
                        "_send_message_to_user_current_session_plain_texts",
                        ["打开插件页面。"],
                    )
                    await plugin.on_message(
                        make_event(message_str="页面已经打开", sender_id="alice")
                    )
                    direct.set_extra(
                        "_send_message_to_user_current_session_plain_texts",
                        ["打开插件页面。", "选择安装。", "上传 ZIP。"],
                    )
                await plugin.on_after_message_sent(direct)
                direct.clear_result()

        ordinary = asyncio.create_task(ordinary_reply())
        try:
            await entered.wait()
            assert (plugin._gate.current(UMO) != old_generation) is skip_direct
            clock[0] = 1001.0
            await plugin.on_message(
                make_event(message_str="我使用的是 Docker。", sender_id="alice")
            )
            state = plugin._state_for(UMO)
            pending_generation = plugin._gate.current(UMO)
            clock[0] = 1100.0
            assert bool(plugin._decision.local_gate(state, force=False)) is skip_direct
            finish.set()
            await ordinary
            assert (plugin._gate.current(UMO) != pending_generation) is skip_direct
            clock[0] = 1101.0
            assert bool(plugin._decision.local_gate(state, force=False)) is (
                skip_direct or streaming in {"segments", "media"}
            )
            assert state.last_active_at == (
                1100.0 if streaming in {"segments", "media"} else 1001.0
            )
            assert state.last_proactive_at == 0 and state.daily_count == 0
            clock[0] = 1145.0
            assert plugin._decision.local_gate(state, force=False) == ""
            prompt = await plugin._decision.build_decision_prompt(UMO, state, "message_delay")
            assert "我使用的是 Docker。" in prompt
            assert ("上传插件 ZIP 即可安装。" in prompt) is skip_direct
            replies = [record.text for record in state.recent if record.role == "assistant"]
            assert replies.count("上传插件 ZIP 即可安装。") == int(skip_direct)
            if streaming == "segments" and skip_direct:
                assert replies == [
                    "上传插件 ZIP 即可安装。",
                    "打开插件页面。",
                    "选择安装。",
                    "上传 ZIP。",
                ]
                texts = [record.text for record in state.recent]
                assert texts.index("打开插件页面。") < texts.index("页面已经打开")
                assert texts.index("页面已经打开") < texts.index("选择安装。")
        finally:
            finish.set()
            await ordinary

    with_plugin(
        tmp_path,
        scenario,
        enabled_message_trigger=False,
        skip_after_direct_call=skip_direct,
        abandon_stale_on_new_message=False,
        min_silence_sec=45,
        decision_history_min_messages=0,
    )


@pytest.mark.parametrize("outcome", ["success", "cancel", "failure", "disabled"])
def test_direct_reply_end_resumes_followup_check(tmp_path, outcome) -> None:
    async def scenario(plugin, main):
        plugin.settings.message_delay_sec = 0
        entered = asyncio.Event()
        finish = asyncio.Event()
        checks = []

        async def check_session(umo, **kwargs):
            if not plugin._decision.local_gate(plugin._state_for(umo), force=False):
                checks.append(umo)
            return ""

        plugin._scheduler._check_session = check_session

        async def ordinary_reply():
            event = make_event(message_str="@Bot 帮我看看")
            event.is_at_or_wake_command = True
            await plugin.on_message(event)
            entered.set()
            await finish.wait()
            if outcome == "failure":
                raise RuntimeError("ordinary reply failed")

        ordinary = asyncio.create_task(ordinary_reply())
        try:
            await entered.wait()
            await plugin.on_message(make_event(message_str="这里还有一条补充。"))
            delay = plugin._delay_tasks[UMO]
            await delay
            assert checks == []
            if outcome == "cancel":
                ordinary.cancel()
            else:
                if outcome == "disabled":
                    plugin.settings.skip_after_direct_call = False
                finish.set()
            await asyncio.gather(ordinary, return_exceptions=True)
            await until(lambda: checks == [UMO])
        finally:
            finish.set()
            await asyncio.gather(ordinary, return_exceptions=True)

    with_plugin(tmp_path, scenario, min_silence_sec=0)


@pytest.mark.parametrize("with_command", [False, True])
def test_direct_followup_in_same_clock_tick_remains_eligible(
    tmp_path, monkeypatch, with_command
) -> None:
    async def scenario(plugin, main):
        ingress = sys.modules[f"{main.__package__}.message_ingress"]
        plugin_state = sys.modules[f"{main.__package__}.plugin_state"]
        monkeypatch.setattr(ingress, "now_ts", lambda: 1_700_000_000.0)
        monkeypatch.setattr(plugin_state, "now_ts", lambda: 1_700_000_000.0)
        monkeypatch.setattr(plugin._decision, "_clock", lambda: 1_700_000_000.0)
        direct = make_event(message_str="@Bot 怎样安装？")
        direct.is_at_or_wake_command = True
        await asyncio.create_task(plugin.on_message(direct))
        await until(lambda: not plugin._state_for(UMO).pending_direct_replies)
        await plugin.on_message(make_event(message_str="补充：Docker 环境"))
        if with_command:
            await plugin.on_message(make_event(message_str="/unrelated_command"))
        assert plugin._local_gate(UMO, plugin._state_for(UMO), force=False) == ""

    with_plugin(tmp_path, scenario, enabled_message_trigger=False)


def test_overlapping_direct_replies_resume_after_last_reply(tmp_path, monkeypatch) -> None:
    async def scenario(plugin, main):
        ingress = sys.modules[f"{main.__package__}.message_ingress"]
        plugin_state = sys.modules[f"{main.__package__}.plugin_state"]
        clock = [1000.0]
        monkeypatch.setattr(ingress, "now_ts", lambda: clock[0])
        monkeypatch.setattr(plugin_state, "now_ts", lambda: clock[0])
        monkeypatch.setattr(plugin._decision, "_clock", lambda: clock[0])
        scheduled = []
        monkeypatch.setattr(
            plugin._scheduler,
            "schedule_delayed_check",
            lambda umo, **kwargs: scheduled.append((umo, kwargs)),
        )
        entered = [asyncio.Event(), asyncio.Event()]
        finish = [asyncio.Event(), asyncio.Event()]

        async def ordinary_reply(index):
            event = make_event(message_str=f"@Bot 问题{index}")
            event.is_at_or_wake_command = True
            await plugin.on_message(event)
            entered[index].set()
            await finish[index].wait()

        ordinary = [asyncio.create_task(ordinary_reply(index)) for index in range(2)]
        try:
            for ready in entered:
                await ready.wait()
            clock[0] = 1001.0
            await plugin.on_message(make_event(message_str="补充内容"))
            await plugin.on_message(make_event(umo="fake:group:other", message_str="另一群的消息"))
            state = plugin._state_for(UMO)
            scheduled.clear()
            clock[0] = 1100.0
            finish[0].set()
            await ordinary[0]
            assert scheduled == []
            assert plugin._decision.local_gate(state, force=False)
            assert plugin._decision.local_gate(state, force=True) == ""
            assert (
                plugin._decision.local_gate(plugin._state_for("fake:group:other"), force=False)
                == ""
            )
            plugin.settings.skip_after_direct_call = False
            assert plugin._decision.local_gate(state, force=False) == ""
            plugin.settings.skip_after_direct_call = True
            finish[1].set()
            await ordinary[1]
            assert len(scheduled) == 1 and scheduled[0][0] == UMO
            assert scheduled[0][1]["delay_sec"] == 201.0
            clock[0] = 1145.0
            assert plugin._decision.local_gate(state, force=False) == ""
        finally:
            for end in finish:
                end.set()
            await asyncio.gather(*ordinary)

    with_plugin(
        tmp_path,
        scenario,
        whitelist_sessions=[UMO, "fake:group:other"],
        message_delay_sec=300,
        min_silence_sec=45,
        abandon_stale_on_new_message=True,
    )
