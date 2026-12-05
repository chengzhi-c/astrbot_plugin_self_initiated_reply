"""Run real host pipelines in a fresh process, isolated from unit-test host stubs."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("probe", ["agent", "direct-reply", "vision"])
def test_real_host_runtime(tmp_path: Path, probe: str) -> None:
    try:
        version = importlib.metadata.version("astrbot")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("real AstrBot is not installed")
    if probe == "agent" and tuple(int(part) for part in version.split(".")[:3]) < (4, 30, 3):
        pytest.skip("native runtime integration requires AstrBot 4.30.3 or later")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), probe],
        cwd=tmp_path,
        env={
            **os.environ,
            "TEMP": str(tmp_path),
            "TMP": str(tmp_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ASTRBOT_ROOT": str(tmp_path),
            "ASTRBOT_DISABLE_METRICS": "1",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "real host runtime OK" in result.stdout


def _run_direct_reply_probe() -> None:
    from unittest.mock import patch

    package = types.ModuleType("selfreply_direct_integration")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package

    from astrbot.api.event import MessageChain, ResultContentType
    from astrbot.core import astrbot_config, db_helper
    from astrbot.core.message.components import Plain, Record
    from astrbot.core.pipeline.context import PipelineContext, call_handler
    from astrbot.core.pipeline.respond.stage import RespondStage
    from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
    from astrbot.core.star.star_handler import EventType, star_handlers_registry
    from selfreply_direct_integration import message_ingress, plugin_state
    from selfreply_direct_integration.main import SelfInitiatedReplyPlugin

    def event_for(group, text, direct=False):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = "bot"
        message.message_id = text
        message.sender = MessageMember("user", "User")
        message.message = [Plain(text)]
        message.message_str = text
        message.raw_message = {}
        message.group_id = group
        event_type = WebChatMessageEvent if group == "webchat" else AstrMessageEvent
        event = event_type(text, message, PlatformMetadata("fake", "probe", "fake"), group)
        event.is_at_or_wake_command = direct
        return event

    async def run():
        await db_helper.initialize()

        async def audio(text):
            return str(Path.cwd() / "reply.wav")

        async def tts(umo):
            return types.SimpleNamespace(get_audio=audio)

        context = types.SimpleNamespace(
            get_config=lambda umo=None: astrbot_config,
            get_using_tts_provider=lambda umo=None: types.SimpleNamespace(get_audio=audio),
            get_using_tts_provider_async=tts,
            register_web_api=lambda *args, **kwargs: None,
            astrbot_config_mgr=types.SimpleNamespace(
                _create_message_config=lambda umo: (astrbot_config, frozenset())
            ),
        )
        plugin = SelfInitiatedReplyPlugin(
            context,
            {
                "enabled": True,
                "whitelist_sessions": [
                    event_for(group, "").unified_msg_origin
                    for group in (
                        "normal",
                        "stream",
                        "tts",
                        "failed",
                        "interim_failed",
                        "partial_first",
                        "partial_last",
                        "partial_tts",
                        "webchat",
                        "tool",
                        "direct",
                    )
                ],
                "enabled_message_trigger": False,
                "enabled_patrol_trigger": False,
                "min_silence_sec": 45,
                "cooldown_sec": 0,
                "decision_history_min_messages": 0,
            },
        )
        for hook in (EventType.OnAfterMessageSentEvent, EventType.OnDecoratingResultEvent):
            for handler in star_handlers_registry.get_handlers_by_event_type(hook):
                if handler.handler_module_path == SelfInitiatedReplyPlugin.__module__:
                    handler.handler = getattr(plugin, handler.handler_name)
        pipeline_context = PipelineContext(
            astrbot_config, types.SimpleNamespace(context=context), "probe"
        )
        respond = RespondStage()
        await respond.initialize(pipeline_context)
        respond.enable_seg = False
        respond.interval_method = "random"
        respond.interval = [0.0, 0.0]
        decorate = ResultDecorateStage()
        await decorate.initialize(pipeline_context)
        clock = [1000.0]
        plugin._decision._clock = lambda: clock[0]

        async def scenario(mode):
            clock[0] += 100.0
            ready, release, sent, close = (asyncio.Event() for _ in range(4))
            event = event_for(mode, "@Bot 怎样安装？", direct=True)
            sent_texts = []
            closing_frames = []
            respond.enable_seg = mode.startswith("partial_")
            astrbot_config["provider_tts_settings"].update(
                enable=mode in {"tts", "partial_tts"}, dual_output=False
            )

            async def send(chain):
                if chain is None:
                    closing_frames.append(chain)
                    return
                sent.set()
                text = chain.get_plain_text() or "".join(
                    c.text for c in chain.chain if isinstance(c, Record)
                )
                if mode in {"failed", "interim_failed"} and text != "处理中":
                    raise OSError("test delivery failed")
                if text == {
                    "partial_first": "上传插件 ZIP 即可安装。",
                    "partial_last": "在管理页面启用插件。",
                    "partial_tts": "上传插件 ZIP 即可安装。",
                }.get(mode):
                    raise OSError("test segment delivery failed")
                sent_texts.append(text)
                event._has_send_oper = True

            async def send_streaming(stream, *_args):
                async for chain in stream:
                    await send(chain)

            event.send = send
            event.send_streaming = send_streaming

            async def response_stream():
                yield MessageChain([Plain("上传插件 ZIP 即可安装。")])

            class ProduceStage:
                async def process(self, ev):
                    async for _ in call_handler(ev, plugin.on_message):
                        pass
                    ready.set()
                    await release.wait()
                    if mode == "direct":
                        await ev.send(MessageChain([Plain("上传插件 ZIP 即可安装。")]))
                        await close.wait()
                        return
                    if mode == "interim_failed":
                        await ev.send(MessageChain([Plain("处理中")]))
                    if mode == "tool":
                        from astrbot.core.agent.run_context import ContextWrapper
                        from astrbot.core.astr_agent_runtime.tools.message_tools import (
                            SendMessageToUserTool,
                        )

                        async def send_message(session, chain):
                            await send(chain)
                            return True

                        agent_context = types.SimpleNamespace(
                            event=ev,
                            context=types.SimpleNamespace(send_message=send_message),
                            _output_turn=None,
                            send_to_user=True,
                        )
                        result = await SendMessageToUserTool().call(
                            ContextWrapper(agent_context),
                            messages=[{"type": "plain", "text": "上传插件 ZIP 即可安装。"}],
                        )
                        assert result.startswith("Message sent to session")
                    if mode == "stream":
                        result = ev.plain_result("").set_result_content_type(
                            ResultContentType.STREAMING_RESULT
                        )
                        result.async_stream = response_stream()
                    else:
                        result = ev.plain_result("上传插件 ZIP 即可安装。").set_result_content_type(
                            ResultContentType.LLM_RESULT
                        )
                        if respond.enable_seg:
                            result.chain.append(Plain("在管理页面启用插件。"))
                    ev.set_result(result)
                    yield
                    if mode == "stream":
                        ev.set_result(
                            ev.plain_result("上传插件 ZIP 即可安装。").set_result_content_type(
                                ResultContentType.STREAMING_FINISH
                            )
                        )
                    await close.wait()

            scheduler = PipelineScheduler(pipeline_context)
            scheduler.stages = [ProduceStage(), decorate, respond]
            ordinary = asyncio.create_task(scheduler.execute(event))
            try:
                async with asyncio.timeout(5):
                    await ready.wait()
                    clock[0] += 1.0
                    await plugin.on_message(event_for(mode, "我使用的是 Docker。"))
                    state = plugin._state_for(event.unified_msg_origin)
                    plugin.settings.min_silence_sec = 0
                    assert plugin._local_gate(event.unified_msg_origin, state, force=False)
                    clock[0] += 100.0
                    release.set()
                    await sent.wait()
                    assert plugin._local_gate(event.unified_msg_origin, state, force=False)
                    close.set()
                    await ordinary
                expected = {
                    "failed": [],
                    "interim_failed": ["处理中"],
                    "partial_first": ["在管理页面启用插件。"],
                    "partial_last": ["上传插件 ZIP 即可安装。"],
                    "partial_tts": ["在管理页面启用插件。"],
                }.get(mode, ["上传插件 ZIP 即可安装。"])
                assert sent_texts == expected
                assert closing_frames == ([None] if mode == "webchat" else [])
                plugin.settings.min_silence_sec = 45
                assert "静默" in plugin._local_gate(event.unified_msg_origin, state, force=False)
                plugin.settings.min_silence_sec = 0
                assert plugin._local_gate(event.unified_msg_origin, state, force=False) == "", repr(
                    state
                )
                prompt = await plugin._decision.build_decision_prompt(
                    event.unified_msg_origin, state, "message_delay"
                )
                assert "我使用的是 Docker。" in prompt
                recorded_replies = [r.text for r in state.recent if r.role == "assistant"]
                assert recorded_replies == expected, (mode, recorded_replies)
                for text in ("上传插件 ZIP 即可安装。", "在管理页面启用插件。"):
                    assert (text in prompt) is (text in expected)
                assert state.last_proactive_at == 0 and state.daily_count == 0
            finally:
                release.set()
                close.set()
                await ordinary

        try:
            with (
                patch.object(message_ingress, "now_ts", lambda: clock[0]),
                patch.object(plugin_state, "now_ts", lambda: clock[0]),
            ):
                for mode in (
                    "normal",
                    "stream",
                    "tts",
                    "failed",
                    "interim_failed",
                    "partial_first",
                    "partial_last",
                    "partial_tts",
                    "webchat",
                    "direct",
                ):
                    await scenario(mode)
                if tuple(int(p) for p in importlib.metadata.version("astrbot").split(".")[:3]) >= (
                    4,
                    30,
                    3,
                ):
                    await scenario("tool")
        finally:
            await plugin.terminate()
            await db_helper.engine.dispose()

    asyncio.run(run())
    print("real host runtime OK: direct reply lifecycle, normal and streaming")


def _run_host_probe() -> None:
    package = types.ModuleType("selfreply_real_integration")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package

    from astrbot.core import db_helper
    from astrbot.core.agent.tool import FunctionTool
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.pipeline.context_utils import call_event_hook
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_handler import (
        EventType,
        StarHandlerMetadata,
        star_handlers_registry,
        star_map,
    )
    from astrbot.core.utils.active_event_registry import active_event_registry
    from selfreply_real_integration.generation import GenerationRunner
    from selfreply_real_integration.models import (
        HOST_DANGEROUS_TOOL_IDS,
        MAX_DIRECT_TOOL_SENDS,
        MessageRecord,
        SessionState,
        Settings,
    )
    from selfreply_real_integration.runtime_adapter import AstrBotRuntimeAdapter

    class FixedProvider(Provider):
        def __init__(self, tool_name=None):
            super().__init__({"id": "probe", "type": "probe", "max_context_tokens": 100000}, {})
            self.set_model("fixed")
            self.calls = []
            self.tool_name = tool_name

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["fixed"]

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            available = kwargs.get("func_tool")
            tool_names = [tool.name for tool in available.tools] if available else []
            if self.tool_name and self.tool_name in tool_names and len(self.calls) <= 1:
                return LLMResponse(
                    role="assistant",
                    tools_call_name=[self.tool_name],
                    tools_call_args=[{}],
                    tools_call_ids=["probe-call"],
                )
            if available and available.tools and all(not t.description for t in available.tools):
                return LLMResponse(
                    role="assistant",
                    tools_call_name=[self.tool_name],
                    tools_call_args=[{}],
                    tools_call_ids=["probe-call"],
                )
            return LLMResponse(role="assistant", completion_text="FINAL REPLY")

    class ProbeContext(Context):
        def __init__(self, event, provider, tools, schema):
            self.provider = provider
            self.tools = tools
            self.conversation_manager = ConversationManager(db_helper)
            self.persona_manager = self
            self.kb_manager = None
            self.config = {"agent": {"config": {"misc": {"tool_schema_mode": schema}}}}

        def get_config(self, umo=None):
            return self.config

        async def get_using_provider_async(self, **kwargs):
            return self.provider

        async def resolve_selected_persona(self, **kwargs):
            return ("probe", {"prompt": "PERSONA"}, False)

        def get_llm_tool_manager(self):
            return self

        def get_registered_tools(self):
            return self.tools

    async def empty(*args, **kwargs):
        return ""

    def event_for():
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.self_id = "bot"
        msg.message_id = "1"
        msg.sender = MessageMember("user", "User")
        msg.message = [Plain("hello")]
        msg.message_str = "hello"
        msg.raw_message = {}
        msg.group_id = "group"
        event = AstrMessageEvent("hello", msg, PlatformMetadata("fake", "probe", "fake"), "group")
        event.sent = []

        async def send(chain):
            event.sent.append(chain.get_plain_text())

        event.send = send
        return event

    async def scenario(
        schema,
        inherit,
        preserve,
        tool_name=None,
        cancel=False,
        stale=False,
        repeated=False,
        timeout=False,
        done_edit=False,
        media=False,
    ):
        event = event_for()
        tracked_media = []
        track_file = event.track_temporary_local_file

        def track_media(path):
            tracked_media.append(Path(path))
            track_file(path)

        event.track_temporary_local_file = track_media
        provider = FixedProvider(tool_name)
        started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        shared = {"current": True, "hook": 0, "danger": 0}

        async def safe_tool(event):
            started.set()
            try:
                if cancel or stale or timeout:
                    await release.wait()
                for _ in range(MAX_DIRECT_TOOL_SENDS + 2):
                    await event.send(MessageChain([Plain("TOOL SEND")]))
                return "safe result"
            except asyncio.CancelledError:
                cancelled.set()
                if repeated:
                    await asyncio.sleep(0.02)
                raise

        async def danger_tool(event):
            shared["danger"] += 1
            return "DANGEROUS"

        original = FunctionTool(
            name="safe_lookup",
            description="safe",
            parameters={"type": "object", "properties": {}},
            handler=safe_tool,
            is_background_task=True,
        )
        danger_name = "future_task"
        assert danger_name in HOST_DANGEROUS_TOOL_IDS
        danger = FunctionTool(
            name=danger_name,
            description="danger",
            parameters={"type": "object", "properties": {}},
            handler=danger_tool,
        )
        context = ProbeContext(event, provider, [original], schema)
        cid = await context.conversation_manager.new_conversation(
            event.unified_msg_origin,
            content=[
                {"role": "user", "content": "prior input"},
                {"role": "assistant", "content": "prior output"},
            ],
        )

        async def request_hook(ev, req):
            shared["hook"] += 1
            req.prompt += "\nHOOK INPUT"
            req.contexts.append({"role": "user", "content": "HOOK HISTORY"})
            req.func_tool.add_tool(danger)
            if media:
                import base64
                import io

                from PIL import Image

                buffer = io.BytesIO()
                Image.new("RGB", (2400, 2400), "red").save(buffer, format="PNG")
                req.extra_user_content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,"
                            + base64.b64encode(buffer.getvalue()).decode()
                        },
                        "_no_save": True,
                    }
                )

        module = "probe_registered_plugin"
        star_map[module] = types.SimpleNamespace(
            name="probe", display_name="probe", plugin_id="probe", activated=True, reserved=True
        )
        star_handlers_registry.append(
            StarHandlerMetadata(
                event_type=EventType.OnLLMRequestEvent,
                handler_full_name=module + "_request_hook",
                handler_name="request_hook",
                handler_module_path=module,
                handler=request_hook,
                event_filters=[],
            )
        )
        if done_edit:

            async def done_hook(ev, run_context, response):
                run_context.messages[-1].content = "FINAL FROM DONE HOOK"

            star_handlers_registry.append(
                StarHandlerMetadata(
                    event_type=EventType.OnAgentDoneEvent,
                    handler_full_name=module + "_done_hook",
                    handler_name="done_hook",
                    handler_module_path=module,
                    handler=done_hook,
                    event_filters=[],
                )
            )
        runtime = AstrBotRuntimeAdapter.from_host()
        runtime.validate()
        background = set()
        runner = GenerationRunner(
            settings=Settings.from_config(
                {"proactive_inherit_tools": inherit, "proactive_preserve_tool_schema": preserve}
            ),
            context=context,
            runtime=lambda: runtime,
            gate=types.SimpleNamespace(is_current=lambda *_: shared["current"]),
            local_gate=lambda *_a, **_k: "",
            call_hook=call_event_hook,
            grace_stop_sec=lambda: 0.5,
            background_tasks=background,
            build_image_context=empty,
            get_image_urls=None,
            last_events={},
            is_stopping=lambda: False,
            quarantine_task=lambda _task, _reason: None,
        )
        if timeout:
            runner.settings.generation_timeout_sec = 1
        state = SessionState()
        state.recent.append(MessageRecord(role="user", name="User", text="hello", at=1))
        task = asyncio.create_task(
            runner.generate(
                event.unified_msg_origin, state, target_event=event, expected_generation=0
            )
        )
        if cancel or stale or timeout:
            await asyncio.wait_for(started.wait(), 5)
            if cancel:
                task.cancel()
                if repeated:
                    await cancelled.wait()
                    task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                assert cancelled.is_set(), "tool cancellation escaped proactive lifecycle"
                result = "cancelled"
                count = 0
            elif timeout:
                result, ledger = await asyncio.wait_for(task, 5)
                count = ledger.direct_send_count
                assert result == "" and cancelled.is_set()
            else:
                shared["current"] = False
                release.set()
                result, ledger = await asyncio.wait_for(task, 5)
                count = ledger.direct_send_count
                assert event.sent == [], event.sent
        else:
            result, ledger = await asyncio.wait_for(task, 10)
            count = ledger.direct_send_count
            assert result == "FINAL REPLY", (result, len(provider.calls))
            if tool_name == "safe_lookup":
                assert len(event.sent) == MAX_DIRECT_TOOL_SENDS, event.sent
                assert count == MAX_DIRECT_TOOL_SENDS
        assert original.is_background_task is True
        if media:
            assert tracked_media, "host did not prepare temporary model images"
            assert not any(path.exists() for path in tracked_media), tracked_media
        assert shared["danger"] == 0
        assert shared["hook"] == 1, shared
        assert not active_event_registry._background_tasks, active_event_registry._background_tasks
        stored = await context.conversation_manager.get_conversation(event.unified_msg_origin, cid)
        history = json.loads(stored.history)
        assert history[:2] == [
            {"role": "user", "content": "prior input"},
            {"role": "assistant", "content": "prior output"},
        ]
        if done_edit:
            assert history[-1]["content"] == "FINAL FROM DONE HOOK"
            assert len(history) == 5, history
        if cancel or timeout:
            assert any(
                message.get("role") == "tool" and message.get("tool_call_id") == "probe-call"
                for message in history
            ), history
        pending_calls = set()
        for message in json.loads(stored.history):
            pending_calls.update(call["id"] for call in message.get("tool_calls", []))
            if message.get("role") == "tool":
                pending_calls.discard(message["tool_call_id"])
        assert not pending_calls, f"cancelled run left unmatched tool calls: {pending_calls}"
        if provider.calls:
            serialized = json.dumps(
                [
                    m.model_dump() if hasattr(m, "model_dump") else m
                    for m in provider.calls[0]["contexts"]
                ],
                ensure_ascii=False,
            )
            assert (
                "prior input" in serialized
                and "HOOK HISTORY" in serialized
                and "HOOK INPUT" in serialized
            )
        print(
            json.dumps(
                {
                    "schema": schema,
                    "inherit": inherit,
                    "preserve": preserve,
                    "tool": tool_name,
                    "cancel": cancel,
                    "stale": stale,
                    "repeated": repeated,
                    "timeout": timeout,
                    "done_edit": done_edit,
                    "result": result,
                    "provider_calls": len(provider.calls),
                    "direct_sends": count,
                    "danger_calls": shared["danger"],
                    "hook_calls": shared["hook"],
                }
            )
        )
        star_handlers_registry._handlers.clear()
        star_handlers_registry.star_handlers_map.clear()
        star_map.pop(module)

    def check_session_config():
        from copy import deepcopy

        from astrbot.core.config.astrbot_config import AstrBotConfig

        config = {
            "agent": {
                "config": {
                    "misc": {"tool_call_timeout": 137, "sanitize_context_by_modalities": True},
                    "compression": {"max_turns": 7, "overflow_strategy": "llm_compress"},
                }
            },
            "timezone": "Asia/Shanghai",
            "provider_ltm_settings": {"group_message_history_enable": True},
            "provider_settings": {
                "computer_use_runtime": "local",
                "file_extract": {"enable": True},
                "streaming_response": True,
            },
            "kb_agentic_mode": True,
        }
        original = deepcopy(config)
        config = AstrBotConfig(config_path="session_config.json", default_config=config)
        runner = object.__new__(GenerationRunner)
        runner.settings = Settings.from_config({"proactive_request_max_retries": 2})
        runner._context = types.SimpleNamespace(get_config=lambda _: config)
        runner._runtime = AstrBotRuntimeAdapter.from_host
        actual = runner.main_agent_build_config("fake:GroupMessage:group")
        for name, expected in {
            "tool_call_timeout": 137,
            "sanitize_context_by_modalities": True,
            "max_context_length": 7,
            "context_limit_reached_strategy": "llm_compress",
            "timezone": "Asia/Shanghai",
            "group_message_history_enabled": True,
        }.items():
            assert getattr(actual, name) == expected, name
        assert actual.streaming_response is False
        assert actual.computer_use_runtime == "none"
        assert actual.kb_agentic_mode is False
        assert actual.file_extract_enabled is False
        assert actual.add_cron_tools is False
        assert actual.request_max_retries == 2
        assert config == original
        print("session config inheritance OK")

    async def check_satori_inline_image():
        import base64
        import io

        from astrbot.core.platform.sources.satori.satori_adapter import SatoriPlatformAdapter
        from PIL import Image
        from selfreply_real_integration.image import ImageExtractor, ImageParser

        buffer = io.BytesIO()
        Image.new("RGB", (1, 1), "red").save(buffer, format="PNG")
        payload = buffer.getvalue()
        source = "data:image/png;base64," + base64.b64encode(payload).decode()
        adapter = object.__new__(SatoriPlatformAdapter)
        event = event_for()
        event.platform_meta = PlatformMetadata("satori", "probe", "satori")
        event.message_obj.message = await adapter.parse_satori_elements(f'<img src="{source}"/>')
        images = ImageExtractor.extract_images(event)
        assert len(images) == 1
        parser = ImageParser(object(), source_cache_dir=Path.cwd() / "inline-images")
        assert await parser.prepare(images[0])
        assert Path(images[0].prepared_source).read_bytes() == payload
        print("real Satori inline image OK")

    async def main():
        await db_helper.initialize()
        check_session_config()
        await check_satori_inline_image()
        await scenario("full", False, False, media=True)
        await scenario("full", True, False, "safe_lookup")
        await scenario("full", True, True, "future_task")
        await scenario("skills_like", True, True, "safe_lookup")
        await scenario("skills_like", True, True, "future_task")
        await scenario("full", True, False, "safe_lookup", stale=True)
        await scenario("full", True, True, "safe_lookup", cancel=True, media=True)
        await scenario("full", True, False, "safe_lookup", cancel=True, repeated=True)
        await scenario("full", True, False, "safe_lookup", timeout=True)
        await scenario("full", False, False, done_edit=True)

    async def managed_main():
        try:
            await main()
        finally:
            await db_helper.engine.dispose()

    asyncio.run(managed_main())
    print("real host runtime OK")


def _run_vision_probe() -> None:
    import base64
    from unittest.mock import AsyncMock, patch

    from PIL import Image

    package = types.ModuleType("selfreply_vision_integration")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package

    from astrbot.api.star import Context
    from astrbot.core import db_helper
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.message.components import Image as MessageImage
    from astrbot.core.message.components import Plain
    from astrbot.core.persona_mgr import PersonaManager
    from astrbot.core.pipeline.context import call_event_hook
    from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from selfreply_vision_integration.generation import GenerationRunner
    from selfreply_vision_integration.image import ImageExtractor, ImageParser
    from selfreply_vision_integration.models import MessageRecord, SessionState, Settings
    from selfreply_vision_integration.runtime_adapter import AstrBotRuntimeAdapter

    class VisionProvider(Provider):
        def __init__(self):
            super().__init__(
                {
                    "id": "vision-probe",
                    "type": "probe",
                    "max_context_tokens": 100000,
                    "modalities": ["image"],
                },
                {},
            )
            self.set_model("vision-probe")
            self.calls = []

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["vision-probe"]

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(role="assistant", completion_text="看见红色图片")

    class VisionContext(Context):
        def __init__(self):
            self.conversation_manager = ConversationManager(db_helper)
            self.persona_manager = PersonaManager(
                db_helper, types.SimpleNamespace(default_conf={}, get_conf=self.get_config)
            )
            self.kb_manager = None
            self.subagent_orchestrator = None

        def get_config(self, umo=None):
            return {}

        def get_provider_by_id(self, provider_id):
            return provider

        def get_using_provider(self, **kwargs):
            return provider

        async def get_using_provider_async(self, **kwargs):
            return provider

        def get_llm_tool_manager(self):
            from astrbot.core.provider.register import llm_tools

            return llm_tools

    provider = VisionProvider()
    source = Path.cwd() / "cached-photo.png"
    Image.new("RGB", (8, 8), "red").save(source)
    payload = source.read_bytes()
    photo_url = "https://cdn.example.test/photo.png"
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "bot"
    message.message_id = "vision-message"
    message.sender = MessageMember("user", "User")
    message.message = [Plain("看看这张照片"), MessageImage(file="photo.png", url=photo_url)]
    message.message_str = "看看这张照片"
    message.raw_message = {
        "message": [
            {"type": "image", "data": {"file": "photo.png", "url": photo_url, "subType": 0}}
        ]
    }
    message.group_id = "vision-group"
    event = AstrMessageEvent(
        message.message_str,
        message,
        PlatformMetadata("aiocqhttp", "probe", "aiocqhttp"),
        "vision-group",
    )

    async def run():
        await db_helper.initialize()
        preprocess = PreProcessStage()
        await preprocess.initialize(
            types.SimpleNamespace(
                astrbot_config={},
                plugin_manager=types.SimpleNamespace(context=VisionContext()),
            )
        )
        with patch.object(
            MessageImage, "convert_to_file_path", AsyncMock(return_value=str(source))
        ):
            await preprocess.process(event)
        images = ImageExtractor.extract_images(event, skip_stickers=True)
        assert len(images) == 1, "host preprocessing lost the ordinary image"
        parser = ImageParser(object(), source_cache_dir=source.parent)

        async def download(url):
            assert url == photo_url
            return "data:image/png;base64," + base64.b64encode(payload).decode()

        with patch.object(parser, "_download_image_data_url", download):
            assert await parser.prepare_batch(images) == [True]

        async def image_urls(_umo, *, before):
            sources = await parser.resolve_batch(images)
            for image in images:
                Path(image.prepared_source).unlink()
            source.unlink()
            return sources

        async def caption(*_args, **_kwargs):
            raise AssertionError("native main vision must not request a caption")

        runtime = AstrBotRuntimeAdapter.from_host()
        background = set()
        runner = GenerationRunner(
            settings=Settings.from_config(
                {"vision_main_enabled": True, "proactive_provider_id": "vision-probe"}
            ),
            context=VisionContext(),
            runtime=lambda: runtime,
            gate=types.SimpleNamespace(is_current=lambda *_: True),
            local_gate=lambda *_a, **_k: "",
            call_hook=call_event_hook,
            grace_stop_sec=lambda: 0.5,
            background_tasks=background,
            build_image_context=caption,
            get_image_urls=image_urls,
            last_events={},
            quarantine_task=lambda _task, _reason: None,
            is_stopping=lambda: False,
        )
        state = SessionState()
        state.recent.append(MessageRecord("user", "User", message.message_str, 1))
        reply, _ = await runner.generate(event.unified_msg_origin, state, target_event=event)
        assert reply == "看见红色图片", (reply, len(provider.calls))
        assert len(provider.calls) == 1
        request = provider.calls[0]
        serialized = json.dumps(request, default=str, ensure_ascii=False)
        assert message.message_str in serialized
        assert base64.b64encode(payload).decode() in serialized
        assert not source.exists()

    async def managed():
        try:
            await run()
        finally:
            await db_helper.engine.dispose()

    asyncio.run(managed())
    print("real host runtime OK: main agent received cached image in a single call")


if __name__ == "__main__":
    if sys.argv[1] == "direct-reply":
        _run_direct_reply_probe()
    elif sys.argv[1] == "vision":
        _run_vision_probe()
    else:
        _run_host_probe()
