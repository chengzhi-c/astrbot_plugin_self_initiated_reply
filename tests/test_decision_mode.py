from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace


def _install_host_api() -> None:
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("decision-mode-test")
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = type("AstrMessageEvent", (), {})
    event.ResultContentType = type("ResultContentType", (), {})
    components = types.ModuleType("astrbot.api.message_components")
    components.At = type("At", (), {})
    components.Record = type("Record", (), {})
    star = types.ModuleType("astrbot.api.star")
    star.Context = type("Context", (), {})
    provider = types.ModuleType("astrbot.api.provider")

    @dataclass(frozen=True)
    class DecisionBooleanQuestion:
        instructions: str
        criteria: dict[str, str] | None = None

    @dataclass(frozen=True)
    class DecisionBooleanAnswer:
        probability: float

    class DecisionError(RuntimeError):
        pass

    provider.DecisionBooleanQuestion = DecisionBooleanQuestion
    provider.DecisionBooleanAnswer = DecisionBooleanAnswer
    provider.DecisionError = DecisionError
    astrbot.api = api
    api.event = event
    api.message_components = components
    api.star = star
    api.provider = provider
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.message_components": components,
            "astrbot.api.star": star,
            "astrbot.api.provider": provider,
        }
    )

    root = Path(__file__).resolve().parents[1]
    package = types.ModuleType("astrbot_plugin_self_initiated_reply")
    package.__path__ = [str(root)]
    sys.modules[package.__name__] = package


_install_host_api()
adapters = importlib.import_module("astrbot_plugin_self_initiated_reply.adapters")
decision = importlib.import_module("astrbot_plugin_self_initiated_reply.decision")
models = importlib.import_module("astrbot_plugin_self_initiated_reply.models")
utils = importlib.import_module("astrbot_plugin_self_initiated_reply.utils")
_host_provider = sys.modules["astrbot.api.provider"]
DecisionBooleanAnswer = _host_provider.DecisionBooleanAnswer
DecisionError = _host_provider.DecisionError


class FakeDecisionService:
    """按宿主 DecisionService 契约返回类型化答案，并记录请求。"""

    def __init__(self, probabilities: dict[str, float]) -> None:
        self.probabilities = probabilities
        self.calls: dict = {}
        self.error: Exception | None = None

    async def ask(self, questions, *, state=None, provider_id=None):
        self.calls.update(questions=questions, state=state, provider_id=provider_id)
        if self.error is not None:
            raise self.error
        return {
            name: DecisionBooleanAnswer(probability=self.probabilities[name])
            for name in questions
            if name in self.probabilities
        }


def _maker(settings, llm_generate=None, decision_evaluate=None):
    async def resolve_provider(_umo):
        return settings.judge_provider_id or "chat-provider"

    async def read_history(_umo, *, limit):
        return []

    async def build_image_context(_umo, *, enabled, provider_id, before):
        return ""

    return decision.DecisionMaker(
        settings=settings,
        clock=lambda: 1000.0,
        minutes_now=lambda: 60,
        resolve_provider=resolve_provider,
        llm_generate=llm_generate,
        decision_evaluate=decision_evaluate,
        read_history=read_history,
        build_image_context=build_image_context,
        quarantine_task=lambda task, _reason: task.cancel(),
    )


def test_decision_mode_uses_typed_results_and_provider() -> None:
    async def run():
        service = FakeDecisionService({"reply": 0.8, "quote": 0.6})
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        settings = models.Settings.from_config(
            {
                "decision_backend": "decision",
                "decision_provider_id": "decision-provider",
                "decision_threshold": 0.73,
                "quote_mode": "model",
                "bot_name": "小月",
            }
        )
        maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)

        result = await maker.ask_decision_model(
            "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
        )

        calls = service.calls
        questions = calls["questions"]
        assert set(questions) == {"reply", "quote"}
        assert questions["reply"].instructions.startswith(models.DEFAULT_NATIVE_DECISION_QUESTION)
        assert "判断规则:" in questions["reply"].instructions
        assert set(questions["reply"].criteria) == {"true", "false"}
        assert questions["quote"].instructions == models.DEFAULT_NATIVE_QUOTE_QUESTION
        assert calls["provider_id"] == "decision-provider"
        assert "会话: qq:GroupMessage:1" in calls["state"]
        assert "Bot名称: 小月" in calls["state"]
        assert "判断规则:" not in calls["state"]
        assert result["should_reply"] is True
        assert result["quote"] is True
        assert result["reason"] == "Decision API 概率 80.0%（阈值 73.0%）"

        # 概率低于阈值时不接话，也不再把引用判断带给投递层。
        service.probabilities = {"reply": 0.72, "quote": 0.9}
        result = await maker.ask_decision_model(
            "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
        )
        assert result["should_reply"] is False
        assert result["quote"] is None
        assert result["reason"] == "Decision API 概率 72.0%（阈值 73.0%）"

    asyncio.run(run())


def test_custom_llm_prompt_is_sanitized_for_decision_mode() -> None:
    async def run():
        service = FakeDecisionService({"reply": 0.9})
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        custom_prompt = models.DEFAULT_DECISION_PROMPT_TEMPLATE.replace(
            "\n\n输出要求:",
            "\n\n补充规则：只在被点名时回复。\n\n输出要求:",
        )
        settings = models.Settings.from_config(
            {"decision_backend": "decision", "decision_prompt_template": custom_prompt}
        )
        maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)
        state = models.SessionState(
            recent=[
                models.MessageRecord(
                    role="user", name="小林", text="这条聊天内容只应出现在上下文", at=0.0
                )
            ]
        )

        await maker.ask_decision_model("qq:GroupMessage:1", state, trigger="message_delay")

        instructions = service.calls["questions"]["reply"].instructions
        assert "补充规则：只在被点名时回复。" in instructions
        assert "任务:" not in instructions
        assert "判断 Bot 现在是否适合温和地接一句" not in instructions
        assert "输出要求" not in instructions
        assert "should_reply" not in instructions
        assert "可选字段 quote" not in instructions
        assert "{recent_messages}" not in instructions
        assert "{latest_message}" not in instructions
        assert "会话: qq:GroupMessage:1" not in instructions
        assert "这条聊天内容只应出现在上下文" in service.calls["state"]
        assert "这条聊天内容只应出现在上下文" not in instructions
        assert set(service.calls["questions"]) == {"reply"}

        inline_prompt = "请根据 {latest_message} 判断是否回复。\n- 只接技术问题"
        inline_settings = models.Settings.from_config(
            {"decision_backend": "decision", "decision_prompt_template": inline_prompt}
        )
        inline_maker = _maker(inline_settings, decision_evaluate=bridge.decision_evaluate)
        await inline_maker.ask_decision_model("qq:GroupMessage:1", state, trigger="message_delay")
        inline_instructions = service.calls["questions"]["reply"].instructions
        assert "请根据 最后一条消息 判断是否回复。" in inline_instructions
        assert "- 只接技术问题" in inline_instructions
        assert "{latest_message}" not in inline_instructions
        assert "这条聊天内容只应出现在上下文" not in inline_instructions
        assert "这条聊天内容只应出现在上下文" in service.calls["state"]

        english_prompt = 'Output requirements: Return strict JSON only:\n{"should_reply": true}'
        english_settings = models.Settings.from_config(
            {"decision_backend": "decision", "decision_prompt_template": english_prompt}
        )
        english_maker = _maker(english_settings, decision_evaluate=bridge.decision_evaluate)
        await english_maker.ask_decision_model("qq:GroupMessage:1", state, trigger="message_delay")
        english_instructions = service.calls["questions"]["reply"].instructions
        assert "Output requirements" not in english_instructions
        assert "should_reply" not in english_instructions
        assert models.DEFAULT_DECISION_NATIVE_PROMPT_TEMPLATE in english_instructions

        session_rule = "只判断技术问题，会话 {session}"
        session_settings = models.Settings.from_config(
            {"decision_backend": "decision", "decision_prompt_template": session_rule}
        )
        session_maker = _maker(session_settings, decision_evaluate=bridge.decision_evaluate)
        await session_maker.ask_decision_model("qq:GroupMessage:1", state, trigger="message_delay")
        session_instructions = service.calls["questions"]["reply"].instructions
        assert "只判断技术问题，会话 qq:GroupMessage:1" in session_instructions

    asyncio.run(run())


def test_decision_mode_accepts_429_question_without_criteria() -> None:
    async def run():
        @dataclass(frozen=True)
        class DecisionBooleanQuestion:
            instructions: str

        service = FakeDecisionService({"reply": 0.6})
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        original = adapters._decision_question_types
        adapters._decision_question_types = lambda: (
            DecisionBooleanAnswer,
            DecisionBooleanQuestion,
        )
        try:
            settings = models.Settings.from_config({"decision_backend": "decision"})
            maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)
            result = await maker.ask_decision_model(
                "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
            )
        finally:
            adapters._decision_question_types = original

        reply_question = service.calls["questions"]["reply"]
        assert isinstance(reply_question, DecisionBooleanQuestion)
        assert not hasattr(reply_question, "criteria")
        assert result["should_reply"] is True
        assert result["quote"] is None

    asyncio.run(run())


def test_decision_errors_use_safe_reason() -> None:
    async def run():
        service = FakeDecisionService({})
        service.error = DecisionError("Decision provider is not configured")
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        settings = models.Settings.from_config({"decision_backend": "decision"})
        maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)

        result = await maker.ask_decision_model(
            "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
        )

        assert result["should_reply"] is False
        assert result["reason"] == "未配置可用的 Decision Provider"

    asyncio.run(run())


def test_existing_llm_json_mode_remains_the_default() -> None:
    async def run():
        calls = {}

        async def llm_generate(provider_id, prompt):
            calls.update(provider_id=provider_id, prompt=prompt)
            return SimpleNamespace(
                completion_text='{"should_reply": true, "reason": "有帮助"}',
                result_chain=None,
            )

        settings = models.Settings.from_config(
            {
                "judge_provider_id": "chat-judge",
                "bot_name": "小月",
                "decision_prompt_template": "只看 {latest_message}。",
            }
        )
        maker = _maker(settings, llm_generate=llm_generate)
        result = await maker.ask_decision_model(
            "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
        )

        assert settings.decision_backend == "llm"
        assert calls["provider_id"] == "chat-judge"
        assert calls["prompt"].startswith("Bot名称: 小月")
        assert '"should_reply"' in calls["prompt"]
        assert result["should_reply"] is True

    asyncio.run(run())


def test_released_160_bot_aliases_and_template_variable_are_preserved() -> None:
    async def run():
        service = FakeDecisionService({"reply": 0.9})
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        prompt = "判断昵称 {bot_aliases}；Bot名称 {bot_name}。\n- 只接技术问题"
        settings = models.Settings.from_config(
            {
                "decision_backend": "decision",
                "bot_aliases": ["小月", "月月"],
                "decision_prompt_template": prompt,
            }
        )
        assert settings.bot_aliases == ["小月", "月月"]
        assert settings.to_config_dict()["bot_aliases"] == ["小月", "月月"]
        maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)

        await maker.ask_decision_model(
            "qq:GroupMessage:1", models.SessionState(), trigger="message_delay"
        )

        instructions = service.calls["questions"]["reply"].instructions
        assert "判断昵称 小月、月月；Bot名称 小月、月月。" in instructions
        assert "{bot_aliases}" not in instructions
        assert "{bot_name}" not in instructions
        assert "Bot名称: 小月、月月" in service.calls["state"]

    asyncio.run(run())


def test_decision_history_limit_variable_respects_floor() -> None:
    async def run():
        service = FakeDecisionService({"reply": 0.9})
        bridge = adapters.AstrBotBridge(SimpleNamespace(decision=service))
        assert models.Settings.from_config({}).decision_history_min_messages == 8
        records = [
            models.MessageRecord(role="user", name="小林", text=f"消息{i}", at=float(i))
            for i in range(1, 13)
        ]
        state = models.SessionState(recent=records, last_active_at=12.0)
        for configured, expected in ((3, 8), (12, 12)):
            settings = models.Settings.from_config(
                {
                    "decision_backend": "decision",
                    "decision_history_min_messages": configured,
                    "decision_prompt_template": "历史下限 {history_limit} 条。",
                }
            )
            maker = _maker(settings, decision_evaluate=bridge.decision_evaluate)
            await maker.ask_decision_model("qq:GroupMessage:1", state, trigger="message_delay")
            assert f"历史下限 {expected} 条。" in service.calls["questions"]["reply"].instructions
            context = service.calls["state"]
            assert f"至少 {expected} 条当前会话历史，8 条为下限" in context
            if expected == 8:
                assert "消息5" in context and "消息4" not in context
            else:
                assert "消息1" in context and "消息12" in context

    asyncio.run(run())


def test_private_wake_is_observed_and_self_messages_do_not_advance_generation() -> None:
    ingress = importlib.import_module("astrbot_plugin_self_initiated_reply.message_ingress")

    class Event:
        def __init__(self, umo: str, *, wake: bool = False, sender: str = "123") -> None:
            self.unified_msg_origin = umo
            self.is_at_or_wake_command = wake
            self.sender = sender

        def get_self_id(self):
            return "999"

        def get_sender_id(self):
            return self.sender

        def get_group_id(self):
            return "456"

        def get_messages(self):
            return []

        def get_message_str(self):
            return "在吗" if self.sender == "123" else ""

    class Gate:
        advances = 0

        def advance(self, _umo: str) -> int:
            self.advances += 1
            return self.advances

    class Scheduler:
        def notify_activity(self, _umo: str) -> None:
            pass

    private = Event("aiocqhttp:FriendMessage:123", wake=True)
    group = Event("aiocqhttp:GroupMessage:456", wake=True)

    # 默认宿主会给所有私聊消息打上 wake 标记；那不是点名，私聊消息仍应被记录。
    assert (
        utils.should_ignore_event(
            private, "在吗", vision_has_images=False, ignored_sender_ids=set()
        )
        is False
    )
    assert utils.is_explicit_direct_call(private, "[At:999] 在吗") is True
    assert (
        utils.should_ignore_event(group, "在吗", vision_has_images=False, ignored_sender_ids=set())
        is True
    )

    state = models.SessionState()
    gate = Gate()
    plugin = SimpleNamespace(
        settings=SimpleNamespace(
            vision_enabled=False,
            vision_skip_stickers=False,
            ignored_sender_ids=set(),
            skip_after_direct_call=True,
            abandon_stale_on_new_message=True,
        ),
        _gate=gate,
        _scheduler=Scheduler(),
        _state_for=lambda _umo: state,
    )
    umo = "aiocqhttp:GroupMessage:456"
    assert ingress._accepted_content(plugin, private, "在吗", private.unified_msg_origin) == (
        "在吗",
        False,
    )
    # 机器人自己的回显不应推进代次；普通用户的空消息仍需作废旧回复。
    assert ingress._accepted_content(plugin, Event(umo, sender="999"), "", umo) is None
    assert gate.advances == 0
    assert ingress._accepted_content(plugin, Event(umo), "", umo) is None
    assert gate.advances == 1


def test_snapshot_reply_event_does_not_inherit_stopped_state() -> None:
    runtime_adapter = importlib.import_module("astrbot_plugin_self_initiated_reply.runtime_adapter")

    class Event:
        def __init__(self) -> None:
            self._force_stopped = True
            self._result = object()
            self._extras = {"k": "v"}
            self._temporary_local_files = ["old"]
            self.message_obj = SimpleNamespace(sender=SimpleNamespace(), message=[])
            self.session = SimpleNamespace()
            self.plugins_name = ["p"]

        def get_extra(self):
            return self._extras

        def clear_result(self):
            self._result = None

        def is_stopped(self):
            return self._force_stopped or self._result is not None

    source = Event()
    snapshot = runtime_adapter.snapshot_reply_event(source)

    assert source._force_stopped is True
    assert snapshot._force_stopped is False
    assert snapshot._result is None
    assert snapshot.is_stopped() is False
    assert snapshot._extras == {"k": "v"}
    assert snapshot._extras is not source._extras


def test_released_161_default_prompt_hashes_are_migrated() -> None:
    # 完整匹配旧默认模板时回到当前默认，而不是被当作自定义模板锁定。
    old = "旧版默认判断模板"
    original = models._OLD_DECISION_PROMPT_HASHES
    try:
        models._OLD_DECISION_PROMPT_HASHES = {hashlib.sha256(old.encode()).hexdigest()}
        settings = models.Settings.from_config({"decision_prompt_template": old})
    finally:
        models._OLD_DECISION_PROMPT_HASHES = original
    assert settings.decision_prompt_template == models.DEFAULT_DECISION_PROMPT_TEMPLATE
    # 1.6.1 已发布默认模板的 SHA-256。
    assert {
        "9810c44eeed5bbf6665c57d891f0262617ce604b36c6203e2a571d936cbbb6f2",
        "7f4449b7bc6fdaeecc5e48a1463cc84a9418e88154c880b466cdd539503b776c",
    } <= models._OLD_DECISION_PROMPT_HASHES


def test_decision_json_rejects_non_boolean_numeric_results() -> None:
    for value in ("2", "-1", "0.5"):
        assert utils.parse_decision_json(f'{{"should_reply": {value}}}') is None

    numeric_true = utils.parse_decision_json('{"should_reply": 1}')
    assert numeric_true and numeric_true["should_reply"] is True

    invalid_quote = utils.parse_decision_json('{"should_reply": 0, "quote": 2}')
    assert invalid_quote and invalid_quote["should_reply"] is False
    assert invalid_quote["quote"] is None


def test_config_schema_matches_backend_specs() -> None:
    # 宿主按 _conf_schema.json 裁剪配置键；两边不一致会让字段每次启动被删/写回。
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    assert set(schema) == {spec.key for spec in models.CONFIG_SPECS}
