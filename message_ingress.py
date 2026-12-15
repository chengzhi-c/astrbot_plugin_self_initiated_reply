"""消息入口：指令分流、白名单过滤、上下文记录与延迟检查调度。"""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, ResultContentType
from astrbot.api.message_components import Record

from .commands import parse_command_text
from .image import ImageExtractor
from .models import (
    COMMAND_HANDLED_KEY,
    DIRECT_REPLY_TEXT_KEY,
    PLUGIN_ID,
    CheckTrigger,
    MessageRecord,
    SessionState,
    history_display_name,
    now_ts,
)
from .plugin_state import append_recent_user_message
from .utils import (
    collapse_whitespace,
    event_extra,
    event_text,
    event_umo,
    is_at_or_wake_command_event,
    is_explicit_direct_call,
    is_self_message,
    redact_exc_text,
    session_group_id,
    session_is_private,
    session_whitelisted,
    should_ignore_event,
    strip_leading_mentions,
    whitelist_storage_key,
)

if TYPE_CHECKING:
    from .main import SelfInitiatedReplyPlugin

_DIRECT_REPLY_SENDS_KEY = f"{PLUGIN_ID}:direct_reply_sends"


def record_direct_reply(
    plugin: SelfInitiatedReplyPlugin,
    event: AstrMessageEvent,
    *,
    before_send: bool = False,
) -> None:
    """保存普通回复，让补充消息的下一轮判断能看到已答内容。"""
    if (
        plugin._stopping
        or not plugin.runtime_enabled
        or not plugin.settings.skip_after_direct_call
        or event.get_extra("self_initiated_reply", False)
    ):
        return
    state = plugin.sessions.get(whitelist_storage_key(event_umo(event)))
    if state is None or event not in state.pending_direct_replies:
        return
    result = event.get_result()
    if before_send:
        # 宿主随后可能把文字转换为语音、图片或合并转发。
        event.set_extra(DIRECT_REPLY_TEXT_KEY, result.get_plain_text().strip() if result else "")
        event.set_extra(_DIRECT_REPLY_SENDS_KEY, [])
        return
    original_text = event.get_extra(DIRECT_REPLY_TEXT_KEY, "")
    texts = list(event.get_extra("_send_message_to_user_current_session_plain_texts", []))
    streaming_finished = result is not None and (
        result.result_content_type == ResultContentType.STREAMING_FINISH
        or event.get_extra("_streaming_finished", False)
    )
    sends = event.get_extra(_DIRECT_REPLY_SENDS_KEY, [])
    texts.extend(text for text in sends if text)
    # 纯媒体发送成功后，用装饰前正文保留语音、图片和合并转发的内容。
    if sends and all(text == "" for text in sends):
        texts.append(original_text)
    if streaming_finished and event._has_send_oper:
        texts.append(original_text or result.get_plain_text().strip())
    recorded = state.pending_direct_replies[event]
    for text in texts:
        if text and text not in recorded:
            state.recent.append(
                MessageRecord(
                    role="assistant",
                    name=history_display_name("assistant"),
                    text=text,
                    at=now_ts(),
                )
            )
            recorded.add(text)


def _track_direct_reply(
    plugin: SelfInitiatedReplyPlugin,
    event: AstrMessageEvent,
    umo: str,
    state: SessionState,
) -> None:
    # 宿主在同一任务内执行消息管线；任务结束同时覆盖流式、失败和取消出口。
    task = asyncio.current_task()
    assert task is not None
    state.pending_direct_replies[event] = set()
    event.set_extra(_DIRECT_REPLY_SENDS_KEY, [])
    original_send = event.send
    had_instance_send = "send" in event.__dict__

    async def tracked_send(message):
        # WebChat、WecomAIBot 用 None 发送协议结束帧。
        if message is None:
            return await original_send(message)
        # 分段发送可能部分失败，逐段保存送达结果；None 表示未确认送达。
        sends = event.get_extra(_DIRECT_REPLY_SENDS_KEY)
        index = len(sends)
        sends.append(None)
        result = await original_send(message)
        if result is not False:
            # 宿主独立发送语音，Record.text 保存这一段对应的原文。
            sends[index] = (
                message.get_plain_text().strip()
                or " ".join(
                    comp.text for comp in message.chain if isinstance(comp, Record) and comp.text
                ).strip()
            )
            record_direct_reply(plugin, event)
        return result

    event.send = tracked_send

    def finished(_done: asyncio.Future[Any]) -> None:
        if event.send is tracked_send:
            if had_instance_send:
                event.send = original_send
            else:
                del event.send
        if (
            plugin._stopping
            or not plugin.runtime_enabled
            or plugin.sessions.get(whitelist_storage_key(umo)) is not state
        ):
            state.pending_direct_replies.pop(event)
            event.get_extra().pop(_DIRECT_REPLY_SENDS_KEY, None)
            event.get_extra().pop(DIRECT_REPLY_TEXT_KEY, None)
            return
        # 流式和工具直发可能不经过 after_message_sent。
        record_direct_reply(plugin, event)
        event.get_extra().pop(_DIRECT_REPLY_SENDS_KEY, None)
        event.get_extra().pop(DIRECT_REPLY_TEXT_KEY, None)
        state.pending_direct_replies.pop(event)
        state.last_direct_reply_at = now_ts()
        generation = (
            plugin._gate.advance(umo)
            if plugin.settings.skip_after_direct_call
            else plugin._gate.current(umo)
        )
        plugin._scheduler.notify_activity(umo)
        if (
            not state.pending_direct_replies
            and plugin.settings.enabled_message_trigger
            and state.last_active_at > state.last_proactive_observed_at
        ):
            # 静默从最后一次普通回复结束起算：只等「消息后延迟」会在慢回复时
            # 提前落到闸门前被拦掉，补充消息就再也没有机会重判。
            plugin._scheduler.schedule_delayed_check(
                umo,
                delay_sec=max(
                    0.0,
                    max(
                        state.last_active_at + plugin.settings.message_delay_sec,
                        state.last_direct_reply_at + plugin.settings.min_silence_sec,
                    )
                    - now_ts(),
                ),
                trigger=CheckTrigger.MESSAGE_DELAY,
                force=False,
                generation=generation,
            )

    task.add_done_callback(finished)


def _eligible_session(plugin: SelfInitiatedReplyPlugin, event: AstrMessageEvent) -> str | None:
    if plugin._stopping or not plugin.runtime_enabled or event.is_stopped():
        return None
    umo = event_umo(event)
    if not session_whitelisted(umo, plugin.settings.whitelist):
        return None
    if session_is_private(umo) and not plugin.settings.enabled_private_sessions:
        return None
    # 索引键取白名单项的写法，不是状态键：scheduler 与 whitelist.replace
    # 都按白名单项查这张表。``event_umo`` 的输出恒为已 strip 的规范写法。
    plugin._whitelist_runtime_umos.setdefault(umo, set()).add(umo)
    group_id = session_group_id(umo)
    if group_id:
        plugin._whitelist_runtime_umos.setdefault(group_id, set()).add(umo)
    return umo


def _accepted_content(
    plugin: SelfInitiatedReplyPlugin,
    event: AstrMessageEvent,
    text: str,
    umo: str,
) -> tuple[str, bool] | None:
    """Return normalized content, invalidating ignored or empty events."""
    clean_text = collapse_whitespace(text)
    has_images = plugin.settings.vision_enabled and ImageExtractor.has_images(
        event,
        skip_stickers=plugin.settings.vision_skip_stickers,
    )
    ignored = should_ignore_event(
        event,
        text,
        vision_has_images=has_images,
        ignored_sender_ids=plugin.settings.ignored_sender_ids,
    )
    empty = not strip_leading_mentions(clean_text) and not has_images
    if ignored or empty:
        direct_call = (
            not is_self_message(event)
            and is_explicit_direct_call(event, text)
            and plugin.settings.skip_after_direct_call
        )
        # 只作废旧任务，保留最近事件和图片供后续上下文使用。机器人自己的
        # 回显既不是用户新消息，也不该推进代次取消待执行的检查。
        if not is_self_message(event):
            if plugin.settings.abandon_stale_on_new_message or direct_call:
                plugin._gate.advance(umo)
            state = plugin._state_for(umo)
            active_at = max(now_ts(), math.nextafter(state.last_active_at, math.inf))
            # 无正文的活动也刷新静默，但不重新打开已回复过的观察窗口。
            skip_batch = (
                plugin.settings.skip_after_direct_call
                if is_explicit_direct_call(event, text)
                else state.last_proactive_observed_at >= state.last_active_at
            )
            if skip_batch:
                state.last_proactive_observed_at = active_at
            state.last_active_at = active_at
            if direct_call:
                _track_direct_reply(plugin, event, umo, state)
            plugin._scheduler.notify_activity(umo)
        return None
    return clean_text or "[图片]", has_images


def _record_message(
    plugin: SelfInitiatedReplyPlugin,
    event: AstrMessageEvent,
    *,
    umo: str,
    clean_text: str,
) -> tuple[int, float]:
    if plugin.settings.abandon_stale_on_new_message or not plugin._gate.current(umo):
        generation = plugin._gate.advance(umo)
    else:
        generation = plugin._gate.current(umo)
    state = plugin._state_for(umo)
    # 补发可能直接走宿主 Context；先记已发送内容，再放入此刻到达的用户消息。
    for pending_event in state.pending_direct_replies:
        record_direct_reply(plugin, pending_event)
    active_at = append_recent_user_message(
        state,
        event,
        clean_text=clean_text,
    )
    plugin._coordinator.record_event(umo, event, active_at)
    return generation, active_at


async def _capture_images(
    plugin: SelfInitiatedReplyPlugin,
    event: AstrMessageEvent,
    *,
    umo: str,
    active_at: float,
) -> None:
    images = ImageExtractor.extract_images(
        event,
        skip_stickers=plugin.settings.vision_skip_stickers,
    )[: plugin.settings.vision_max_images]
    if not images:
        logger.debug(
            "[%s] has_images=True but extract_images returned empty for umo=%s",
            PLUGIN_ID,
            umo,
        )
        return
    await plugin._vision.capture(
        umo,
        active_at=active_at,
        images=images,
    )


def _schedule_message_check(plugin: SelfInitiatedReplyPlugin, umo: str, generation: int) -> None:
    if not plugin.settings.enabled_message_trigger:
        return
    trigger = CheckTrigger.MESSAGE_DELAY
    plugin._scheduler.schedule_delayed_check(
        umo,
        delay_sec=plugin._scheduler.message_trigger_delay(),
        trigger=trigger,
        force=False,
        generation=generation,
    )


async def handle_incoming_message(
    plugin: SelfInitiatedReplyPlugin, event: AstrMessageEvent
) -> None:
    """Route one host event; invalid or ignored events stop before scheduling."""
    text = event_text(event).strip()
    if event_extra(event, COMMAND_HANDLED_KEY, False):
        return
    parsed = parse_command_text(text)
    if parsed is not None and plugin._is_command_entry(event, text):
        await plugin._handle_inline_command(event, parsed)
        return

    umo = _eligible_session(plugin, event)
    if umo is None:
        return
    content = _accepted_content(plugin, event, text, umo)
    if content is None:
        return
    clean_text, has_images = content
    generation, active_at = _record_message(
        plugin,
        event,
        umo=umo,
        clean_text=clean_text,
    )
    # 私聊默认自动唤醒宿主：这条消息同时会收到普通回复，按直接对话跟踪其
    # 回复（skip_after_direct_call），等回复进入本地上下文后再判断补充消息。
    if (
        plugin.settings.skip_after_direct_call
        and session_is_private(umo)
        and is_at_or_wake_command_event(event)
    ):
        _track_direct_reply(plugin, event, umo, plugin._state_for(umo))
    if has_images:
        try:
            await _capture_images(
                plugin,
                event,
                umo=umo,
                active_at=active_at,
            )
        except Exception as exc:
            # 脱敏后进日志：recorder 桥与 provider SDK 的异常文本常带请求 URL
            # （含签名 token），而日志是应当留在服务端的那一面。
            logger.warning(
                "[%s] image capture failed session=%s error=%s",
                PLUGIN_ID,
                umo,
                redact_exc_text(exc),
            )
    plugin._scheduler.cleanup_events_if_needed()
    _schedule_message_check(plugin, umo, generation)
