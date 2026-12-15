"""宿主公开 API 的调用封装（``AstrBotBridge``）。

拥有：provider 的文本生成调用、provider id 解析与宿主会话历史读取。

与 ``runtime_adapter`` 的分工：这里只走 ``astrbot.api.*`` 公开层，私有层
（``astrbot.core.*``）的符号探测与契约校验全在 ``runtime_adapter``。
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Context

from .models import (
    NATIVE_DECISION_QUOTE_CRITERIA,
    NATIVE_DECISION_REPLY_CRITERIA,
    PLUGIN_ID,
    MessageRecord,
    history_display_name,
)
from .utils import (
    DecisionCallError,
    content_to_text,
    conversation_history,
    raw_umo,
    redact_exc_text,
)

# 引用判断使用独立的 0.5 阈值：decision_threshold 控制的是「要不要接话」。
QUOTE_DECISION_THRESHOLD = 0.5


def _decision_question_types() -> tuple[Any, Any] | None:
    """AstrBot 4.29.4+ 公开的 Decision 问题/答案类型；旧宿主返回 None。"""
    try:
        from astrbot.api.provider import DecisionBooleanAnswer, DecisionBooleanQuestion
    except ImportError:
        return None
    return DecisionBooleanAnswer, DecisionBooleanQuestion


def _supports_boolean_criteria(question_type: Any) -> bool:
    """4.29.x 的 DecisionBooleanQuestion 只接受 instructions；4.30+ 多了 criteria。"""
    try:
        return "criteria" in inspect.signature(question_type).parameters
    except (TypeError, ValueError):
        return False


def _decision_failure_reason(exc: BaseException) -> str:
    """把宿主 DecisionError 归一为可展示原因（详情只进脱敏日志）。"""
    if isinstance(exc, TimeoutError):
        return "判断模型超时"
    text = str(exc).lower()
    if "not configured" in text:
        return "未配置可用的 Decision Provider"
    if "timed out" in text or "timeout" in text:
        return "判断模型超时"
    if "refused" in text:
        return "判断模型拒绝了本次判断"
    if any(cls.__name__ == "DecisionError" for cls in type(exc).__mro__):
        return "Decision API 调用失败，请查看 AstrBot 日志"
    return "判断模型异常，请查看 AstrBot 日志"


class AstrBotBridge:
    """通过公开 Context API 调用判断模型、识图 Provider 并读取会话历史。"""

    def __init__(self, context: Context, session_events: dict[str, Any] | None = None) -> None:
        self.context = context
        self._session_events = session_events if session_events is not None else {}

    def _host_umo(self, umo: str) -> str:
        # 群级调度键与宿主的成员隔离会话不同；模型选择和历史读取沿用原事件。
        event = self._session_events.get(umo)
        return raw_umo(event) if event is not None else umo

    @staticmethod
    def _is_missing_provider_error(exc: Exception) -> bool:
        """识别未由公开 Context API 导出的缺失 Provider 异常。"""
        return any(
            error_type.__module__ == "astrbot.core.exceptions"
            and error_type.__name__ == "ProviderNotFoundError"
            for error_type in type(exc).__mro__
        )

    async def llm_generate(
        self,
        *,
        provider_id: str,
        prompt: str,
        system_prompt: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        image_urls: list[str] | None = None,
    ) -> Any:
        """调用判断模型；回复生成使用 generation.py 中的主 Agent 管线。"""
        kwargs: dict[str, Any] = {"chat_provider_id": provider_id, "prompt": prompt}
        if system_prompt:
            kwargs["system_prompt"] = system_prompt
        if temperature is not None:
            kwargs["temperature"] = temperature
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if image_urls:
            kwargs["image_urls"] = list(image_urls)
        return await self.context.llm_generate(**kwargs)

    async def decision_evaluate(
        self,
        provider_id: str,
        question: str,
        state: str,
        threshold: float,
        quote_question: str | None = None,
    ) -> dict[str, Any]:
        """调用 AstrBot Decision API（4.29.4+）。

        问题与判断规则走 ``instructions``，聊天记录只作为 ``state`` 证据；
        通过 ``Context.decision.ask()`` 一次请求取回概率与可选的引用判断。
        """
        decision = getattr(self.context, "decision", None)
        question_types = _decision_question_types()
        if (
            decision is None
            or question_types is None
            or not callable(getattr(decision, "ask", None))
        ):
            raise DecisionCallError(
                "当前 AstrBot 不支持 Decision API（需 4.29.4+）",
                "Decision API requires Context.decision and typed questions",
            )
        target = provider_id or None
        answer_type, question_type = question_types
        supports_criteria = _supports_boolean_criteria(question_type)
        reply_fields: dict[str, Any] = {"instructions": question}
        if supports_criteria:
            reply_fields["criteria"] = NATIVE_DECISION_REPLY_CRITERIA
        questions: dict[str, Any] = {"reply": question_type(**reply_fields)}
        if quote_question:
            quote_fields: dict[str, Any] = {"instructions": quote_question}
            if supports_criteria:
                quote_fields["criteria"] = NATIVE_DECISION_QUOTE_CRITERIA
            questions["quote"] = question_type(**quote_fields)
        try:
            answers = await decision.ask(questions, state=state, provider_id=target)
        except Exception as exc:
            raise DecisionCallError(_decision_failure_reason(exc), str(exc)) from exc
        reply_answer = answers.get("reply") if isinstance(answers, Mapping) else None
        if not isinstance(reply_answer, answer_type):
            raise DecisionCallError(
                "Decision Provider 返回了无效的判断结果",
                f"unexpected reply answer: {type(reply_answer).__name__}",
            )
        probability = float(reply_answer.probability)
        result: dict[str, Any] = {
            "should_reply": probability >= threshold,
            "quote": None,
            "probability": probability,
            "quote_probability": None,
        }
        if quote_question and isinstance(answers, Mapping):
            quote_answer = answers.get("quote")
            if isinstance(quote_answer, answer_type):
                quote_probability = float(quote_answer.probability)
                result["quote_probability"] = quote_probability
                result["quote"] = quote_probability >= QUOTE_DECISION_THRESHOLD
        return result

    async def llm_generate_direct(
        self,
        *,
        provider_id: str,
        prompt: str,
        system_prompt: str = "",
        image_urls: list[str] | None = None,
        contexts: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Any:
        """Call a Provider directly, bypassing the normal LLM hook chain.

        This is intentionally used for Vision parsing so image analysis does not
        recursively trigger this plugin or other request hooks.
        """
        provider_id = str(provider_id or "").strip()
        if not provider_id:
            raise RuntimeError("未指定图片解析 Provider")
        image_urls = list(image_urls or [])
        if not image_urls:
            raise ValueError("图片解析至少需要一个 image_url")

        provider = self.context.get_provider_by_id(provider_id)
        text_chat = getattr(provider, "text_chat", None)
        if not callable(text_chat):
            raise RuntimeError(f"Provider 不可用或不支持 text_chat: {provider_id}")

        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "contexts": contexts or [],
            "system_prompt": system_prompt,
            "image_urls": image_urls,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return await text_chat(**kwargs)

    async def resolve_provider_id(self, umo: str, preferred: str) -> str:
        preferred = str(preferred or "").strip()
        if preferred:
            return preferred
        try:
            provider_id = await self.context.get_current_chat_provider_id(self._host_umo(umo))
        except Exception as exc:
            if not self._is_missing_provider_error(exc):
                raise
            return ""
        return str(provider_id or "").strip()

    async def read_astrbot_history(self, umo: str, *, limit: int) -> list[MessageRecord]:
        """读宿主会话历史的最后 ``limit`` 条，归一为 ``MessageRecord`` 列表。

        失败时**一律返回空列表，从不抛出**：产出只是判断模型的补充上下文，
        取不到应降级为"没有历史"而不是让主动回复整体失败。各早退静默跳过，
        异常路径记 debug（异常文本常带连接串，经脱敏）。
        """
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return []
        umo = self._host_umo(umo)
        try:
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                return []
            conversation = await manager.get_conversation(umo, cid)
            history = conversation_history(conversation)
        except Exception as exc:
            # 宿主存储后端异常常含连接串，历史读取失败日志也要脱敏。
            logger.debug(
                "[%s] read astrbot history failed session=%s error=%s",
                PLUGIN_ID,
                umo,
                redact_exc_text(exc),
            )
            return []
        # -0 等于 0，直接切片会在零条请求时返回全量历史。
        window = history[-limit:] if limit > 0 else []
        records: list[MessageRecord] = []
        for item in window:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "")
            if role not in {"user", "assistant"}:
                continue
            text = content_to_text(item.get("content"))
            if not text:
                continue
            records.append(
                MessageRecord(
                    role=role,
                    name=history_display_name(role, item.get("name")),
                    text=text,
                    at=0.0,
                )
            )
        return records
