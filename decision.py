"""会话级"是否接话"裁决。

只负责裁决时序与闸门：判断模型调用（超时/失败分类）、判断提示词构建与
注入清理、局部闸门判定（免打扰/日配额/静默/冷却/观察窗口）。模型解析/
生成、历史读取、Vision 描述经注入回调执行，可脱离插件实例独立单测。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.api import logger

from .models import (
    CONTEXT_CAP_MARKER,
    DECISION_HISTORY_FLOOR,
    DECISION_JSON_CONTRACT,
    DEFAULT_DECISION_CONTEXT_HEADER,
    DEFAULT_DECISION_NATIVE_PROMPT_TEMPLATE,
    DEFAULT_DECISION_PROMPT_TEMPLATE,
    DEFAULT_NATIVE_DECISION_QUESTION,
    DEFAULT_NATIVE_QUOTE_QUESTION,
    MAX_STRING_LIST_ITEM_LEN,
    PLUGIN_ID,
    CheckTrigger,
    DecisionEvaluateCallback,
    ImageContextCallback,
    ReadHistoryCallback,
    SessionState,
    Settings,
    duration,
    history_display_name,
    now_ts,
    sanitize_prompt_variable,
)
from .utils import (
    DecisionCallError,
    build_history_text,
    cap_context_text,
    converge_cancelled_task,
    parse_decision_json,
    redact_exc_text,
    response_text,
)

# 放弃 provider 任务后给它的收敛宽限：宿主 SDK 吞掉 CancelledError 时留下的
# 才是孤儿。与生成路径 GRACEFUL_STOP_GRACE_SEC 同值但语义独立，可各自调整。
DECISION_CONVERGE_GRACE_SEC = 3.0

DECISION_SYSTEM_PROMPT = "你是群聊主动回复时机判断器。只输出严格 JSON，不要输出解释。"
# 裁决只输出短 JSON，120 token 足够且把判断调用成本封顶。
DECISION_MAX_TOKENS = 120
# 判断上下文（多行聊天记录）的字符预算：判断只需回答"此刻该不该接"，
# 输入越短越省越快。超预算时保尾：越新的消息越重要。
MAX_DECISION_CONTEXT_CHARS = 2000
# 引用决定的可选输出约定，只在 quote_mode=model 时追加：判断模型是高频调用，
# 不用引用的用户不该多背一个输出字段。
QUOTE_DECISION_HINT = (
    "另请在 JSON 中给出可选字段 quote：true 表示这句回复应该引用最后一条消息"
    "（例如在回应某个人的具体问题、对话已往下走了几句、或需要点明在接谁的话时），"
    "false 表示不必引用。"
)
# 默认上下文头里的 Bot 名称行：名称为空时整行省略，避免提示词出现空字段。
_BOT_NAME_LINE_RE = re.compile(r"(?m)^Bot名称: \{bot_name\}\r?\n?")
# 复用 LLM 模板时只取「判断规则」段；段后的输出要求、段前的任务/上下文不进入 rules。
_RULES_HEADING_RE = re.compile(r"^[ \t]*判断规则[ \t]*[:：][ \t]*(.*)$")
_NEXT_LLM_SECTION_RE = re.compile(
    r"^[ \t]*(?:任务|输出(?:要求|格式| ?JSON)?|output\s+(?:requirements|format))[ \t]*[:：]",
    re.IGNORECASE,
)
_LLM_TEMPLATE_MARKER_RE = re.compile(
    r"(?i)(?:should_reply|\bjson\b|输出(?:要求|格式)|output\s+requirements|"
    r"return\s+strict\s+json|^[ \t]*任务\s*[:：]|\{recent_messages\})",
    re.MULTILINE,
)
_EVIDENCE_LINE_RE = re.compile(r"^(?:.*[:：]\s*)?\{(?:latest_message|recent_messages)\}\s*$")
_EVIDENCE_REFERENCES = (
    ("{recent_messages}", "聊天记录"),
    ("{latest_message}", "最后一条消息"),
)


def _neutralize_evidence(rules: str) -> str:
    kept: list[str] = []
    for line in rules.splitlines():
        if _EVIDENCE_LINE_RE.match(line.strip()):
            continue
        for token, label in _EVIDENCE_REFERENCES:
            line = line.replace(token, label)
        kept.append(line)
    return "\n".join(kept).strip()


def extract_decision_rules(text: str) -> str:
    """从 LLM 模板中提取「判断规则」段；含输出契约但找不到规则段时回退内置规则。"""
    cleaned = text.replace("\r\n", "\n")
    lines = cleaned.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if _RULES_HEADING_RE.match(line)),
        None,
    )
    if start is not None:
        body: list[str] = []
        for line in lines[start + 1 :]:
            if _NEXT_LLM_SECTION_RE.match(line):
                break
            body.append(line)
        content = "\n".join(body).strip()
        heading = lines[start].strip()
        return _neutralize_evidence(f"{heading}\n{content}" if content else heading)
    if _LLM_TEMPLATE_MARKER_RE.search(cleaned):
        return ""
    rules = _neutralize_evidence(cleaned)
    return f"判断规则:\n{rules}" if rules else ""


def _localtime_minutes() -> int:
    now = time.localtime()
    return now.tm_hour * 60 + now.tm_min


class DecisionMaker:
    """ "是否接话"裁决：闸门判定、提示词构建与模型调用。"""

    def __init__(
        self,
        *,
        settings: Settings,
        clock: Callable[[], float] = now_ts,
        minutes_now: Callable[[], int] = _localtime_minutes,
        resolve_provider: Callable[[str], Awaitable[str]],
        llm_generate: Callable[[str, str], Awaitable[Any]],
        decision_evaluate: DecisionEvaluateCallback,
        read_history: ReadHistoryCallback,
        build_image_context: ImageContextCallback,
        quarantine_task: Callable[[asyncio.Task[Any], str], None],
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._minutes_now = minutes_now
        self._quarantine_task = quarantine_task
        self._resolve_provider = resolve_provider
        self._llm_generate = llm_generate
        self._decision_evaluate = decision_evaluate
        self._read_history = read_history
        self._build_image_context = build_image_context
        self._invalid_quiet_hours_logged: set[str] = set()

    async def _converge_provider_task(self, task: asyncio.Task[Any], reason: str) -> None:
        await converge_cancelled_task(
            task,
            grace_sec=DECISION_CONVERGE_GRACE_SEC,
            reason=reason,
            quarantine_task=self._quarantine_task,
        )

    # ------------------------------------------------------------------
    # 局部闸门判定（发送前重查；force 跳过全部闸门）
    # ------------------------------------------------------------------

    def local_gate(
        self,
        state: SessionState,
        *,
        force: bool,
    ) -> str:
        if force:
            return ""
        if self.settings.skip_after_direct_call and state.pending_direct_replies:
            return "正在等待普通回复结束。"
        if self.in_quiet_hours():
            return "免打扰时段。"
        if self.settings.max_daily_replies_per_session and (
            state.daily_count >= self.settings.max_daily_replies_per_session
        ):
            return "今日主动回复次数已达上限。"
        if not state.last_active_at:
            # 从未活跃与"静默中"是两回事：无活动记录连判定基线都没有，
            # 沿用"静默不足"文案会误导运营以为配置没生效。
            return "会话暂无活动记录，无法判断静默。"
        silence_left = state.remaining_silence_sec(
            self.settings.min_silence_sec,
            self._clock(),
            include_direct_reply=self.settings.skip_after_direct_call,
        )
        if silence_left > 0:
            # max(0, ...)：载入时时间戳被钳到 now + MAX_CLOCK_SKEW_SEC，
            # 差值可能为负，不能向运营者显示负的剩余静默。
            elapsed = max(0, int(self.settings.min_silence_sec - silence_left))
            return f"静默时间不足：{elapsed}s / {self.settings.min_silence_sec}s。"
        cooldown_left = self.settings.cooldown_sec - (self._clock() - state.last_proactive_at)
        if cooldown_left > 0:
            return f"冷却中：还剩 {duration(max(1, cooldown_left))}。"
        if state.last_proactive_observed_at >= state.last_active_at:
            return "这条消息之后已经主动回复过。"
        return ""

    def in_quiet_hours(self) -> bool:
        current = self._minutes_now()
        for item in self.settings.quiet_hours:
            parsed = self.parse_quiet_hour(item)
            if parsed is None:
                continue
            begin, finish = parsed
            if (begin <= finish and begin <= current <= finish) or (
                begin > finish and (current >= begin or current <= finish)
            ):
                return True
        return False

    def parse_quiet_hour(self, item: str) -> tuple[int, int] | None:
        raw = str(item or "").strip()
        match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", raw)
        if not match:
            self._warn_invalid_quiet_hour(raw)
            return None
        sh, sm, eh, em = (int(part) for part in match.groups())
        # 免打扰时段的时/分合法上界（HH:MM 解析后的边界校验）。结束时刻允许
        # 24:00（=1440 分钟）：它是「到午夜」的自然写法，拒收会让整条免打扰
        # 配置静默失效（只警告一次），而唯一替代 23:59 会留一分钟空洞。
        # 开始时刻仍不许 24:00（1440 分钟起点的时段无意义）；24:00 之后的
        # 分秒（24:01）同样拒收——结束时刻只能恰好落在午夜。
        if sh > 23 or eh > 24 or sm > 59 or em > 59 or (eh == 24 and em > 0):
            self._warn_invalid_quiet_hour(raw)
            return None
        return sh * 60 + sm, eh * 60 + em

    def _warn_invalid_quiet_hour(self, item: str) -> None:
        key = item or "<empty>"
        if key in self._invalid_quiet_hours_logged:
            return
        self._invalid_quiet_hours_logged.add(key)
        logger.warning("[%s] invalid quiet_hours item ignored: %s", PLUGIN_ID, key)

    # ------------------------------------------------------------------
    # 裁决入口
    # ------------------------------------------------------------------

    async def decide(
        self,
        umo: str,
        state: SessionState,
        *,
        trigger: str,
        force: bool,
    ) -> dict[str, Any] | str:
        """产生一次判断：通过返回 decision dict，早退返回跳过原因。"""
        decision: dict[str, Any]
        if force:
            decision = {"should_reply": True, "reason": "手动强制检查", "elapsed_sec": 0.0}
        else:
            decision = await self.ask_decision_model(umo, state, trigger=trigger)
        if not decision.get("should_reply"):
            return f"判断不回复：{decision['reason'] or '未说明'}"
        # quote 是可选字段：只有真被模型裁决过的路径才带值，强制路径缺省
        # None =「模型没说」，由投递侧按 quote_mode 兜底。
        decision.setdefault("quote", None)
        return decision

    # ------------------------------------------------------------------
    # 判断模型调用（超时/失败分类；文案已冻结，改它等于换一套分类口径）
    # ------------------------------------------------------------------

    async def ask_decision_model(
        self, umo: str, state: SessionState, *, trigger: str
    ) -> dict[str, Any]:
        """问判断模型「这轮该不该主动接话」，返回 should_reply / reason / elapsed_sec。

        判断模型关闭时按触发源分流：``patrol`` 放行（巡检本身即意图），其余拒绝
        （不打扰普通消息）。

        失败时一律 fail-closed 返回 ``should_reply=False``，并用 reason 区分
        provider 解析失败、未找到模型、超时、模型异常和 LLM 返回非法 JSON。
        每条出口都带 elapsed_sec，异常路径也不例外。
        """
        started = self._clock()
        if not self.settings.decision_model_enabled:
            if trigger == CheckTrigger.PATROL:
                return {
                    "should_reply": True,
                    "reason": "判断模型关闭，后台巡检触发",
                    "elapsed_sec": 0.0,
                }
            return {
                "should_reply": False,
                "reason": "判断模型关闭，非巡检触发拒绝",
                "elapsed_sec": 0.0,
            }
        native_decision = self.settings.decision_backend == "decision"
        provider_id = self.settings.decision_provider_id if native_decision else ""
        if not native_decision:
            try:
                async with asyncio.timeout(self.settings.decision_timeout_sec):
                    provider_id = await self._resolve_provider(umo)
            except Exception as exc:
                # provider 解析链路的业务故障单独分类，避免被当作"未找到"误导运维。
                logger.error(
                    "[%s] resolve decision provider failed: %s",
                    PLUGIN_ID,
                    redact_exc_text(exc),
                )
                return {
                    "should_reply": False,
                    "reason": "判断模型解析失败",
                    "elapsed_sec": self._clock() - started,
                }
            if not provider_id:
                return {
                    "should_reply": False,
                    "reason": "未找到可用判断模型",
                    "elapsed_sec": self._clock() - started,
                }
        if native_decision:
            template = DEFAULT_DECISION_NATIVE_PROMPT_TEMPLATE
            if self.settings.decision_prompt_custom:
                # 同一模板字段跨模式复用：仅取「判断规则」段作为 Decision 规则；
                # 非规则模板（含输出契约等）回落到内置规则。
                template = (
                    extract_decision_rules(self.settings.decision_prompt_template)
                    or DEFAULT_DECISION_NATIVE_PROMPT_TEMPLATE
                )
        else:
            template = (
                self.settings.decision_prompt_template
                if self.settings.decision_prompt_custom
                else DEFAULT_DECISION_PROMPT_TEMPLATE
            )
        try:
            if native_decision:
                question, prompt, quote_question = await self.build_native_decision_request(
                    umo, state, trigger, raw=template
                )
            else:
                prompt = await self.build_decision_prompt(
                    umo, state, trigger, raw=template, include_json_contract=True
                )
                question = ""
                quote_question = None
        except Exception as exc:
            # 提示词构建读宿主历史与 Vision 描述，两处都可能抛。这段必须有自己的
            # fail-closed 出口：让它穿出去就成了「delayed check failed」，而
            # last_decisions 里没有任何记录——排障者看不到这次判断发生过。
            detail = redact_exc_text(exc)
            logger.warning("[%s] decision prompt build failed: %s", PLUGIN_ID, detail)
            return {
                "should_reply": False,
                "reason": "判断提示词构建失败，请查看 AstrBot 日志",
                "elapsed_sec": self._clock() - started,
            }
        response: Any = None
        # 超时用 asyncio.wait 而非 wait_for：wait_for 会取消内层并**等它真正
        # 结束**，宿主 provider 若吞掉 CancelledError，判断任务永不返回 →
        # 会话锁与运行标记永不释放。wait 只等待、不含取消语义，未收敛的任务
        # 交隔离登记（同款取舍见 generation._graceful_stop）。
        if native_decision:
            task = asyncio.ensure_future(
                self._decision_evaluate(
                    provider_id,
                    question,
                    prompt,
                    self.settings.decision_threshold,
                    quote_question,
                )
            )
        else:
            task = asyncio.ensure_future(self._llm_generate(provider_id, prompt))
        converged = False
        try:
            done, _ = await asyncio.wait({task}, timeout=self.settings.decision_timeout_sec)
            if not done:
                converged = True
                await self._converge_provider_task(task, "decision model timeout")
                return {
                    "should_reply": False,
                    "reason": "判断模型超时",
                    "elapsed_sec": self._clock() - started,
                }
            if task.cancelled():
                # provider 任务**自己**被取消（宿主把内层任务砍掉），不是调用方
                # 取消。task.result() 会抛 CancelledError 并被下方分支误判成
                # 「调用方取消」原样上抛，最终由 scheduler 的 except 静默吞掉：
                # 无日志、无裁决，/status 停在上一条过期结论。归成普通失败。
                return {
                    "should_reply": False,
                    "reason": "判断模型调用被取消",
                    "elapsed_sec": self._clock() - started,
                }
            response = task.result()
        except asyncio.CancelledError:
            # wait 不把调用方的取消传给内层，必须自己传。已收敛过时（超时路径的
            # 宽限窗口内又收到取消）_converge_provider_task 已隔离登记并原样重放，
            # 再收敛一次只是再等一个完整宽限窗口，白拖关停时间。
            if not converged:
                await self._converge_provider_task(task, "decision cancelled")
            raise
        except DecisionCallError as exc:
            # 适配层已把 DecisionError 归为可展示原因；原始详情脱敏后只进日志。
            detail = redact_exc_text(exc)
            logger.warning("[%s] decision model failed: %s", PLUGIN_ID, detail)
            return {
                "should_reply": False,
                "reason": exc.reason,
                "elapsed_sec": self._clock() - started,
            }
        except Exception as exc:
            # SDK 异常可能含请求正文，状态只返回分类，脱敏详情留在服务端。
            detail = redact_exc_text(exc)
            logger.warning("[%s] decision model failed: %s", PLUGIN_ID, detail)
            return {
                "should_reply": False,
                "reason": "判断模型异常，请查看 AstrBot 日志",
                "elapsed_sec": self._clock() - started,
            }

        if native_decision:
            if not isinstance(response, dict):
                return {
                    "should_reply": False,
                    "reason": "Decision Provider 返回了无效的判断结果",
                    "elapsed_sec": self._clock() - started,
                }
            should_reply = bool(response.get("should_reply"))
            probability = float(response["probability"])
            quote = response.get("quote") if should_reply else None
            return {
                "should_reply": should_reply,
                "reason": (
                    f"Decision API 概率 {probability:.1%}"
                    f"（阈值 {self.settings.decision_threshold:.1%}）"
                ),
                "quote": quote if isinstance(quote, bool) else None,
                "elapsed_sec": self._clock() - started,
            }

        raw = response_text(response)

        # 严格 JSON 解析器，带类型校验
        parsed = parse_decision_json(raw)
        if parsed is None:
            return {
                "should_reply": False,
                "reason": "判断模型未返回有效 JSON",
                "elapsed_sec": self._clock() - started,
            }
        return {
            "should_reply": parsed["should_reply"],
            "reason": parsed["reason"],
            "quote": parsed["quote"],
            "elapsed_sec": self._clock() - started,
        }

    # ------------------------------------------------------------------
    # 提示词构建与注入清理（不可信用户内容不能改变任务边界）
    # ------------------------------------------------------------------

    async def _collect_decision_values(
        self, umo: str, state: SessionState, trigger: str
    ) -> tuple[dict[str, str], str]:
        """收集判断所需的快照与聊天证据，返回模板变量与清理后的 Bot 名称。"""
        aliases = "、".join(self.settings.bot_aliases)
        # Bot 名称优先；未填写时沿用 1.6.0 的 Bot 昵称，保持旧模板与旧配置可用。
        bot_name = sanitize_prompt_variable(
            self.settings.bot_name or aliases, max_length=MAX_STRING_LIST_ITEM_LEN
        )
        bot_aliases = sanitize_prompt_variable(aliases or bot_name or "未配置", max_length=200)
        # 快照必须早于任何 await：build_recent_messages 会等宿主历史与识图（最长
        # 2×vision_timeout_sec）。在它们之后读 state.recent 时，期间到达的新消息会
        # 让「最后一条消息」与「最近消息列表」指向不同时刻，提示词自相矛盾。
        active_at = state.last_active_at
        last_record = next((item for item in reversed(state.recent) if item.text.strip()), None)
        latest = last_record.text.strip() if last_record else ""
        if last_record and last_record.role == "assistant":
            latest = f"{history_display_name(last_record.role)}: {latest}"
        # 年龄钳到非负：as_timestamp 允许 persisted 时间戳超前 now +
        # MAX_CLOCK_SKEW_SEC，手工编辑过的 state.json 会算出负年龄，提示词里出现
        # "-300" 只会让判断模型困惑（local_gate 已对同一输入类做 max(0, …)）。
        last_message_age_sec = max(0, int(state.age_sec(self._clock())))
        last_reply_age_sec = (
            max(0, int(self._clock() - state.last_proactive_at)) if state.last_proactive_at else -1
        )
        history_limit = max(DECISION_HISTORY_FLOOR, self.settings.decision_history_min_messages)
        recent = await self.build_recent_messages(umo, state, limit=history_limit)
        # 图片描述已有单独的数量和长度限制，先裁剪聊天记录，避免描述挤掉最新发言。
        recent = cap_context_text(recent, MAX_DECISION_CONTEXT_CHARS, marker=CONTEXT_CAP_MARKER)
        image_context = await self._build_image_context(
            umo,
            enabled=self.settings.vision_judge_enabled,
            provider_id=self.settings.vision_judge_provider_resolved,
            before=active_at,
        )
        if image_context:
            recent = f"{recent}\n\n{image_context}" if recent else image_context

        # 清理所有用户输入变量，防止提示词注入
        values = {
            "session": sanitize_prompt_variable(umo, max_length=200),
            "trigger": sanitize_prompt_variable(trigger, max_length=50),
            "bot_name": bot_name,
            "bot_aliases": bot_aliases,
            "history_limit": str(history_limit),
            # 年龄已在快照处钳到非负，理由见上方 last_message_age_sec 的注释。
            "last_message_age_sec": str(last_message_age_sec),
            "last_reply_age_sec": str(last_reply_age_sec),
            "latest_message": sanitize_prompt_variable(latest, max_length=500),
            "recent_messages": sanitize_prompt_variable(
                recent, max_length=None, allow_newlines=True
            ),
        }
        return values, bot_name

    @staticmethod
    def _render_decision_template(raw: str, values: dict[str, str]) -> str:
        return re.sub(
            r"\{([a-zA-Z0-9_]+)\}",
            lambda match: str(values.get(match.group(1), match.group(0))),
            raw,
        ).strip()

    async def build_native_decision_request(
        self,
        umo: str,
        state: SessionState,
        trigger: str,
        *,
        raw: str,
    ) -> tuple[str, str, str | None]:
        """构建 Decision API 请求：问题/规则进 instructions，聊天记录只进 state。"""
        values, bot_name = await self._collect_decision_values(umo, state, trigger)
        context_raw = DEFAULT_DECISION_CONTEXT_HEADER
        rules_raw = raw
        if not bot_name:
            context_raw = _BOT_NAME_LINE_RE.sub("", context_raw)
            rules_raw = _BOT_NAME_LINE_RE.sub("", rules_raw)
        context = self._render_decision_template(context_raw, values)
        rules = self._render_decision_template(rules_raw, values)
        instructions = DEFAULT_NATIVE_DECISION_QUESTION
        if rules:
            instructions = f"{instructions}\n\n{rules}"
        quote_question = (
            DEFAULT_NATIVE_QUOTE_QUESTION if self.settings.quote_mode == "model" else None
        )
        return instructions, context, quote_question

    async def build_decision_prompt(
        self,
        umo: str,
        state: SessionState,
        trigger: str,
        *,
        raw: str,
        include_json_contract: bool,
    ) -> str:
        values, bot_name = await self._collect_decision_values(umo, state, trigger)
        if not bot_name:
            raw = _BOT_NAME_LINE_RE.sub("", raw)
        rendered = self._render_decision_template(raw, values)
        if bot_name and "{bot_name}" not in raw:
            rendered = f"Bot名称: {bot_name}\n\n{rendered}"
        if "{recent_messages}" not in raw and "{latest_message}" not in raw:
            rendered = rendered.strip() + "\n\n最近消息:\n" + values["recent_messages"]
        # 契约是否缺失只看**模板**（``raw``）：看 ``rendered`` 的话，群友只要在
        # 消息里写出 "should_reply" 就会让契约注入被静默抑制。
        if include_json_contract and ("should_reply" not in raw or "reason" not in raw):
            rendered = rendered.rstrip() + "\n\n" + DECISION_JSON_CONTRACT
        # 引用决定只在 model 模式下要求模型给出；用户模板里若已自带 quote 约定
        # 就不再追加（避免重复指令）。
        if include_json_contract and self.settings.quote_mode == "model" and "quote" not in raw:
            rendered = rendered.rstrip() + "\n\n" + QUOTE_DECISION_HINT
        return rendered.strip()

    async def build_recent_messages(self, umo: str, state: SessionState, *, limit: int) -> str:
        # 0 明确不补读宿主历史；其余值补到实际参考条数（含 8 条下限）。
        min_text_records = limit if self.settings.decision_history_min_messages > 0 else 0
        return await build_history_text(
            umo=umo,
            local_records=list(state.recent)[-limit:],
            read_history=self._read_history,
            limit=limit,
            min_text_records=min_text_records,
            timeout_sec=self.settings.decision_timeout_sec,
        )
