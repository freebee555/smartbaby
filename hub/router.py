from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hub.mac_client import MacStudioClient
from hub.memory import PendingConfirmation, RoomMemoryStore
from tools.base import RiskLevel
from tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

_CONFIRM_YES_RE = re.compile(r"^(确认|确定|是的|好|好的|对|可以|执行|开吧|关吧)$")
_CONFIRM_NO_RE = re.compile(r"^(取消|不用|不用了|算了|不要|停止|别)$")


@dataclass(frozen=True)
class FastMatch:
    rule_name: str
    tool_name: str
    arguments: dict[str, Any]
    reply_cache: str | None = None


@dataclass(frozen=True)
class RouteOutcome:
    reply_text: str
    reply_cache: str | None = None
    needs_follow_up: bool = False
    path: str = "llm"
    tool_name: str | None = None
    blocked: bool = False
    duration_ms: int = 0
    skip_llm_summary: bool = True


class IntentRouter:
    """Fast-path regex router (pre-LLM) + LLM function calling + risk confirmation dispatcher."""

    def __init__(
        self,
        fast_rules: list[dict[str, Any]],
        registry: ToolRegistry,
        mac_client: MacStudioClient,
        memory: RoomMemoryStore,
        rooms_config: dict[str, Any] | None = None,
        default_city: str = "北京",
    ) -> None:
        self.registry = registry
        self.mac_client = mac_client
        self.memory = memory
        self.rooms_config = rooms_config or {}
        self.default_city = default_city.strip() or "北京"
        self._compiled: list[tuple[dict[str, Any], list[re.Pattern[str]]]] = [
            (rule, [re.compile(p) for p in rule.get("patterns", [])]) for rule in fast_rules
        ]

    @staticmethod
    def _normalize_text(text: str) -> str:
        return re.sub(r"[，。！？、,.!?\s]+", "", text.strip())

    _WAKE_PREFIX_PATTERNS: dict[str, re.Pattern[str]] = {
        "小叮当": re.compile(
            r"^.{0,2}?(?:小[叮丁订定钉盯金精斤今听][当丹单担铛咚东]|叮当|丁当)[啊呀呢啦哦哇吧，,。！？!、\s]*"
        ),
        "小宝小宝": re.compile(
            r"^.{0,2}?(?:小[宝保包报抱][，,\s]*小[宝保包报抱]|宝[，,\s]*小宝)[啊呀呢啦哦哇吧，,。！？!、\s]*"
        ),
        "小花小花": re.compile(
            r"^.{0,2}?(?:小[花华划画话][，,\s]*小[花华划画话]|花[，,\s]*小花)[啊呀呢啦哦哇吧，,。！？!、\s]*"
        ),
    }

    @classmethod
    def strip_wake_prefix(cls, text: str, wake_word: str | None = None) -> tuple[str, bool]:
        """Strip leading wake word (including near-homophones) for One-Shot continuous speech."""
        stripped = text.strip()
        if not stripped or not wake_word:
            return stripped, False
        kw = wake_word.strip()
        if not kw:
            return stripped, False
        pattern = cls._WAKE_PREFIX_PATTERNS.get(kw) or re.compile(
            rf"^{re.escape(kw)}[啊呀呢啦哦哇吧，,。！？!、\s]*"
        )
        m = pattern.match(stripped)
        if not m:
            return stripped, False
        rest = stripped[m.end() :].strip()
        return rest, True

    def match_fast_path(self, text: str) -> FastMatch | None:
        cleaned = self._normalize_text(text)
        for rule, patterns in self._compiled:
            for pattern in patterns:
                if pattern.match(cleaned):
                    return FastMatch(
                        rule_name=rule["name"],
                        tool_name=rule["tool"],
                        arguments=dict(rule.get("args", {})),
                        reply_cache=rule.get("reply_cache"),
                    )
        return None

    def _build_system_prompt(self, room_id: str) -> str:
        room_name = str(self.rooms_config.get(room_id, {}).get("name", room_id))
        today = datetime.now().strftime("%Y年%m月%d日")
        return (
            "你是运行在家庭内网的中文智能语音助手，回复必须自然口语化、适合语音播报（不要输出Markdown、网址、表情符号或代码块）。"
            "字数策略：默认保持简洁（日常问答控制在50字以内）；但如果用户明确要求“详细一点/展开说说/具体介绍/多讲讲”，则展开到120至220字清晰讲述，并在调用 web_search 时传 detail_level='detailed'。"
            f"今天是{today}。家庭默认所在城市是：{self.default_city}；当前用户所在的唤醒房间是：{room_name}（room_id={room_id}）。"
            "涉及音箱播放控制、家居设备控制，或询问当前时间、今天几号/日期、家里当前此刻的室外天气时，必须调用对应的本地工具获取准确结果，绝对禁止自己猜测日期时间或编造设备。"
            f"遇到天气预报（例如用户问“明天天气怎么样”“后天下雨吗”“未来几天天气”而未指定城市时，必须默认查{self.default_city}，并在 web_search 的 query 中明确带上“{self.default_city}”和“天气预报”，如“{self.default_city}明天天气预报”，绝不可只搜“明天天气”导致搜到异地城市！），或你答不上来、不确定、涉及实时资讯/最新事实/节假日安排/冷门百科等咨询类问题时，若已注册 web_search 工具，必须主动调用 web_search 联网检索后再简短回答；搜索词必须脱敏，严禁包含家庭设备或个人隐私。"
            "严禁口头假装已执行操作！每当用户要求播放音乐、暂停、切歌、调音量或控制设备时，即使前几轮刚操作过，也必须真正发起对应的工具调用，绝不能不调工具直接回复“好的，正在播放”。"
            "如果用户提到的设备不在工具白名单中（例如网关警戒布防、警报、摄像机、门锁、未授权电源开关、未知插座等），必须直接拒绝，严禁强行映射到名称相近的其他白名单设备（例如不得把“网关警戒布防”映射为“网关夜灯”）。"
        )

    async def _run_tool_with_policy(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        room_id: str,
        bypass_confirm: bool = False,
        reply_cache_on_ok: str | None = None,
        path_label: str = "llm_tool",
        started_at: float = 0.0,
    ) -> RouteOutcome:
        tool = self.registry.get(tool_name)
        if tool is None:
            return RouteOutcome(
                reply_text="这项功能尚未注册，已拒绝执行。",
                reply_cache="blocked",
                path=path_label,
                tool_name=tool_name,
                blocked=True,
                duration_ms=int((time.perf_counter() - started_at) * 1000),
            )

        risk = tool.assess_risk(arguments, room_id)
        if risk == RiskLevel.BLOCKED:
            return RouteOutcome(
                reply_text="该设备或操作不在允许白名单内，已拒绝执行。",
                reply_cache="blocked",
                path=path_label,
                tool_name=tool_name,
                blocked=True,
                duration_ms=int((time.perf_counter() - started_at) * 1000),
            )

        if risk == RiskLevel.CONFIRM and not bypass_confirm:
            target_label = arguments.get("device_name") or tool_name
            svc = str(arguments.get("service", ""))
            verb = {"turn_on": "打开", "turn_off": "关闭"}.get(svc, "操作")
            prompt = f"这是敏感操作，确认要{verb}{target_label}吗？请说确认或取消。"
            ctx = self.memory.get(room_id)
            ctx.pending_confirmation = PendingConfirmation(
                tool_name=tool_name,
                arguments=arguments,
                prompt=prompt,
                expires_at=time.monotonic() + 15.0,
            )
            return RouteOutcome(
                reply_text=prompt,
                needs_follow_up=True,
                path="confirm_request",
                tool_name=tool_name,
                duration_ms=int((time.perf_counter() - started_at) * 1000),
            )

        result = await tool.execute(arguments, room_id)
        return RouteOutcome(
            reply_text=result.reply_text,
            reply_cache=reply_cache_on_ok if result.ok else None,
            needs_follow_up=result.needs_confirmation,
            path=path_label,
            tool_name=tool_name,
            duration_ms=int((time.perf_counter() - started_at) * 1000),
            skip_llm_summary=result.skip_llm_summary,
        )

    async def handle_text(
        self,
        text: str,
        room_id: str,
        wake_word: str | None = None,
    ) -> RouteOutcome:
        t0 = time.perf_counter()
        effective_text, had_wake_prefix = self.strip_wake_prefix(text, wake_word)
        cleaned = self._normalize_text(effective_text)
        if not cleaned:
            if had_wake_prefix:
                return RouteOutcome(
                    reply_text="我在，请说。",
                    needs_follow_up=True,
                    path="wake_only",
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
            return RouteOutcome(
                reply_text="不好意思，没听清，请再说一次。",
                reply_cache="not_heard",
                path="empty",
                duration_ms=0,
            )

        text = effective_text

        # 1. Check pending confirmation inside FOLLOW_UP window
        ctx = self.memory.get(room_id)
        if ctx.pending_confirmation is not None:
            pending = ctx.pending_confirmation
            if _CONFIRM_YES_RE.match(cleaned):
                ctx.pending_confirmation = None
                outcome = await self._run_tool_with_policy(
                    pending.tool_name,
                    pending.arguments,
                    room_id,
                    bypass_confirm=True,
                    path_label="confirm_exec",
                    started_at=t0,
                )
                self.memory.append_turn(room_id, text, outcome.reply_text)
                return outcome
            if _CONFIRM_NO_RE.match(cleaned):
                ctx.pending_confirmation = None
                cancel_reply = "好的，已取消。"
                self.memory.append_turn(room_id, text, cancel_reply)
                return RouteOutcome(
                    reply_text=cancel_reply,
                    path="confirm_cancel",
                    tool_name=pending.tool_name,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
            # Any unrelated utterance clears stale confirmation and continues normal routing
            ctx.pending_confirmation = None

        # 2. Fast-path regex matching (pre-LLM)
        fast = self.match_fast_path(text)
        if fast is not None:
            outcome = await self._run_tool_with_policy(
                fast.tool_name,
                fast.arguments,
                room_id,
                reply_cache_on_ok=fast.reply_cache,
                path_label=f"fast:{fast.rule_name}",
                started_at=t0,
            )
            self.memory.append_turn(room_id, text, outcome.reply_text)
            return outcome

        # 3. LLM function calling with short-term per-room memory
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._build_system_prompt(room_id)},
            *ctx.messages,
            {"role": "user", "content": text},
        ]
        tools_schema = self.registry.openai_tools_schema()
        llm_resp = await self.mac_client.chat(messages=messages, tools=tools_schema or None)
        choice = (llm_resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or []

        if tool_calls:
            call = tool_calls[0]
            fn = call.get("function") or {}
            tool_name = str(fn.get("name", ""))
            raw_args = fn.get("arguments", "{}")
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (ValueError, TypeError):
                parsed_args = {}
            outcome = await self._run_tool_with_policy(
                tool_name,
                parsed_args,
                room_id,
                path_label="llm_tool",
                started_at=t0,
            )
            # For query/search tools (skip_llm_summary=False), run 2nd LLM pass to synthesize spoken answer
            if not outcome.blocked and not outcome.needs_follow_up and not outcome.skip_llm_summary:
                call_id = str(call.get("id") or "call_1")
                followup_messages = [
                    *messages,
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": [call],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": outcome.reply_text,
                    },
                ]
                sum_resp = await self.mac_client.chat(messages=followup_messages, tools=None)
                sum_msg = ((sum_resp.get("choices") or [{}])[0]).get("message") or {}
                sum_text = str(sum_msg.get("content") or "").strip()
                sum_text = re.sub(r"<think>.*?</think>", "", sum_text, flags=re.DOTALL).strip()
                # Never leak raw internal search snippets/instructions to TTS if 2nd pass returns empty
                if not sum_text:
                    sum_text = "抱歉，检索到的信息不够完整，暂时没查到准确结果。"
                outcome = RouteOutcome(
                    reply_text=sum_text,
                    path=f"llm_tool_summary:{tool_name}",
                    tool_name=tool_name,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    skip_llm_summary=True,
                )

            # Record tool execution explicitly in history so LLM does not imitate plain-text replies on later turns
            mem_note = f"[已执行工具 {tool_name}，反馈：{outcome.reply_text}]"
            self.memory.append_turn(room_id, text, mem_note)
            return outcome

        reply_text = str(msg.get("content") or "").strip()
        # Strip any accidental <think>...</think> blocks from reasoning models
        reply_text = re.sub(r"<think>.*?</think>", "", reply_text, flags=re.DOTALL).strip()
        if not reply_text:
            reply_text = "好的，我听到了。"

        self.memory.append_turn(room_id, text, reply_text)
        return RouteOutcome(
            reply_text=reply_text,
            path="llm_chat",
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )
