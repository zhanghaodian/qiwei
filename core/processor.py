"""
处理层：调用 LLM 判断是否需要回复，并生成最终回复文本。

这里不再做关键词硬规则匹配。每条新消息都会交给 LLM 做一次结构化决策：
  {"should_reply": true, "reply": "..."}
或：
  {"should_reply": false, "reply": ""}
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

try:
    from dotenv import load_dotenv
except ImportError:  # 依赖未安装时仍允许程序启动并给出日志提示
    load_dotenv = None

try:
    from openai import OpenAI
except ImportError:  # 依赖未安装时仍允许程序启动并给出日志提示
    OpenAI = None

from utils.logger import get_logger

if TYPE_CHECKING:
    from core.watcher import Message

log = get_logger("processor")


@dataclass
class ReplyDecision:
    should_reply: bool
    reply: str = ""
    reply_to: str = ""


@dataclass
class IncomingMessage:
    group_name: str
    sender: str
    content: str
    raw_sender: str
    raw_content: str
    history_key: str


class Processor:
    """LLM 回复决策器。"""

    def __init__(self, llm_cfg: dict | None = None, reply_policy: dict | None = None):
        llm_cfg = llm_cfg or {}
        reply_policy = reply_policy or {}

        self._load_env()

        self._llm_enabled = bool(llm_cfg.get("enabled", True))
        self._provider = str(llm_cfg.get("provider", "deepseek")).lower()
        self._model = str(
            os.getenv("DEEPSEEK_MODEL")
            or os.getenv("OPENAI_MODEL")
            or llm_cfg.get("model")
            or "deepseek-chat"
        )
        self._base_url = str(
            os.getenv("DEEPSEEK_BASE_URL")
            or llm_cfg.get("base_url")
            or ("https://api.deepseek.com" if self._provider == "deepseek" else "")
        )
        self._api_key_env = str(
            llm_cfg.get("api_key_env")
            or ("DEEPSEEK_API_KEY" if self._provider == "deepseek" else "OPENAI_API_KEY")
        )

        self._max_history_turns = int(llm_cfg.get("max_history_turns", 5))
        self._max_context_messages = max(2, self._max_history_turns * 2)
        self._max_reply_chars = int(llm_cfg.get("max_reply_chars", 100))
        self._max_tokens = int(llm_cfg.get("max_tokens", 200))
        self._temperature = float(llm_cfg.get("temperature", 0.7))
        self._timeout_seconds = float(llm_cfg.get("timeout_seconds", 30))
        self._json_mode = bool(llm_cfg.get("json_mode", True))
        self._thinking = str(llm_cfg.get("thinking", "disabled")).strip().lower()
        self._reasoning_effort = str(llm_cfg.get("reasoning_effort", "")).strip().lower()
        self._system_prompt = self._build_system_prompt(
            str(llm_cfg.get("system_prompt", "你是企业微信群里的友好专业助手。"))
        )

        self._ignore_senders = {
            str(sender).strip()
            for sender in reply_policy.get("ignore_senders", [])
            if str(sender).strip()
        }
        self._cooldown_seconds = float(
            reply_policy.get("cooldown_seconds_per_user",
                             reply_policy.get("cooldown_seconds_per_group", 3))
        )
        self._last_reply_at: dict[str, float] = {}

        self._history: dict[str, deque[dict[str, str]]] = {}
        self._recent_sent: dict[str, deque[str]] = {}
        self._client: Any = None

        if self._llm_enabled:
            self._init_client()

    def process(self, msg: Message) -> Optional[str]:
        """返回回复文本；无需回复或调用失败时返回 None。"""
        incoming = self._normalize_incoming(msg)
        group_name = incoming.group_name
        sender = incoming.sender
        content = incoming.content

        if not content:
            return None

        if sender in self._ignore_senders:
            log.debug("[%s] 忽略发送人 %s 的消息，避免自我触发", group_name, sender)
            return None

        if self._is_recent_sent(group_name, content):
            log.debug("[%s] 忽略最近刚发送过的内容，避免自我触发", group_name)
            return None

        if not self._llm_enabled or not self._client:
            return None

        if self._in_cooldown(incoming.history_key):
            log.debug("[%s] %s 命中用户冷却，跳过本次 LLM 回复", group_name, sender)
            self._append_history(incoming.history_key, "user", self._format_history_user(sender, content))
            return None

        decision = self._llm_decide(incoming)
        if not decision:
            log.info("[%s] %s LLM 未返回有效决策，跳过发送", group_name, sender)
            return None
        if not decision.should_reply:
            log.info("[%s] %s LLM 决策为不回复，跳过发送", group_name, sender)
            return None

        reply_to = decision.reply_to or sender
        if reply_to != sender:
            log.warning("[%s] LLM reply_to=%s 与当前发送人=%s 不一致，已按当前发送人修正",
                        group_name, reply_to, sender)
            reply_to = sender
        reply = self._format_addressed_reply(reply_to, self._sanitize_reply(decision.reply))
        if not reply:
            log.info("[%s] %s LLM 回复为空，跳过发送", group_name, sender)
            return None

        self._last_reply_at[incoming.history_key] = time.monotonic()
        self._append_history(incoming.history_key, "assistant", reply)
        log.info("[%s] 回给 %s: %s", group_name, reply_to, reply[:60])
        return reply

    def mark_sent(self, group_name: str, text: str):
        """发送成功后记录文本，用于忽略企业微信回显出的自己消息。"""
        text = self._normalize_text(text)
        if not text:
            return
        if group_name not in self._recent_sent:
            self._recent_sent[group_name] = deque(maxlen=5)
        self._recent_sent[group_name].append(text)

    def _init_client(self):
        if OpenAI is None:
            log.warning("openai 依赖未安装，LLM 回复不可用；请先执行 pip install -r requirements.txt")
            self._llm_enabled = False
            return

        api_key = os.getenv(self._api_key_env, "").strip()
        if not api_key or api_key == "your_api_key_here":
            log.warning("%s 未设置，LLM 回复不可用", self._api_key_env)
            self._llm_enabled = False
            return

        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "timeout": self._timeout_seconds,
        }
        if self._base_url:
            kwargs["base_url"] = self._base_url

        self._client = OpenAI(**kwargs)
        log.info("LLM 已初始化，provider=%s model=%s", self._provider, self._model)

    def _llm_decide(self, msg: IncomingMessage) -> Optional[ReplyDecision]:
        group_name = msg.group_name
        sender = msg.sender
        content = msg.content
        started_at = time.monotonic()

        messages: list[dict[str, str]] = [{"role": "system", "content": self._system_prompt}]
        messages.extend(list(self._history_for(msg.history_key))[-self._max_context_messages:])
        messages.append({
            "role": "user",
            "content": (
                f"群聊：{group_name}\n"
                f"当前发送人昵称：{sender}\n"
                f"当前消息：{content}\n"
                "请只根据这个发送人的历史上下文判断是否需要回复，并只返回 JSON。"
            ),
        })

        request: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_tokens": self._max_tokens,
            "temperature": self._temperature,
        }
        if self._json_mode:
            request["response_format"] = {"type": "json_object"}
        if self._thinking in {"enabled", "disabled"}:
            request["extra_body"] = {"thinking": {"type": self._thinking}}
        if self._thinking == "enabled" and self._reasoning_effort in {"high", "max"}:
            request["reasoning_effort"] = self._reasoning_effort

        try:
            log.info(
                "[%s] 开始调用 LLM: model=%s json_mode=%s thinking=%s history_key=%s history=%d sender=%s content=%s",
                group_name,
                self._model,
                self._json_mode,
                self._thinking,
                msg.history_key,
                len(messages) - 2,
                sender,
                self._preview(content, 80),
            )
            resp = self._client.chat.completions.create(**request)
            raw = (resp.choices[0].message.content or "").strip()
            finish_reason = getattr(resp.choices[0], "finish_reason", "")
            elapsed = time.monotonic() - started_at
            log.info(
                "[%s] LLM 返回: %.2fs finish_reason=%s raw=%s",
                group_name,
                elapsed,
                finish_reason or "unknown",
                self._preview(raw, 240),
            )
            if finish_reason == "length":
                log.warning("LLM 输出达到 max_tokens 上限，已跳过发送；可调大 llm.max_tokens")
                return None
            decision = self._parse_decision(raw)
            log.info(
                "[%s] LLM 决策: should_reply=%s reply_to=%s reply=%s",
                group_name,
                decision.should_reply,
                decision.reply_to or sender,
                self._preview(decision.reply, 120),
            )
            self._append_history(msg.history_key, "user", self._format_history_user(sender, content))
            return decision
        except Exception as e:
            elapsed = time.monotonic() - started_at
            log.exception("LLM 调用失败 [%s] elapsed=%.2fs: %s", group_name, elapsed, e)
            return None

    def _parse_decision(self, raw: str) -> ReplyDecision:
        if not raw:
            log.warning("LLM 输出为空，已跳过发送")
            return ReplyDecision(False, "")

        cleaned = self._strip_think_tags(self._strip_code_fence(raw))
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            cleaned = cleaned[start:end + 1]

        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            log.warning("LLM 输出不是有效 JSON，已跳过发送: %s", raw[:120])
            return ReplyDecision(False, "")

        should_reply = self._coerce_bool(data.get("should_reply", False))
        reply_to = str(data.get("reply_to") or data.get("target_user") or "").strip()
        reply = str(data.get("reply") or "").strip()
        if should_reply and not reply:
            return ReplyDecision(False, "")
        return ReplyDecision(should_reply, reply, reply_to)

    def _build_system_prompt(self, base_prompt: str) -> str:
        return (
            f"{base_prompt.strip()}\n\n"
            "你正在为企业微信群自动回复。你需要判断是否应该回复当前消息，并生成最终回复。\n"
            "只返回一个 JSON 对象，不要 Markdown，不要额外解释：\n"
            '{"should_reply": true, "reply_to": "发送人昵称", "reply": "回复内容"}\n'
            '或 {"should_reply": false, "reply_to": "发送人昵称", "reply": ""}\n'
            "规则：\n"
            "- reply_to 必须等于当前发送人昵称，不要填写群名，也不要填写其他人。\n"
            "- reply 字段只写回复正文，不要在 reply 字段里加“回给xxx：”，程序会自动加。\n"
            "- 每个群成员的上下文是隔离的，你只能根据当前发送人的历史上下文回复。\n"
            "- 普通用户发来的直接问题、问候、闲聊、调侃都应该回复，例如“你吃啥”“在吗”“你好”。\n"
            "- 只有系统通知、自己刚发出的消息、纯表情、无法理解的碎片、明显不需要回应的内容，should_reply=false。\n"
            f"- 回复使用简体中文，简洁自然，不超过 {self._max_reply_chars} 个中文字符。\n"
            "- 不确定事实、价格、政策、库存时，不要编造，先追问或说明需要确认。\n"
            "- 不要提到你是 AI 或大模型，除非对方直接询问。"
        )

    def _history_for(self, group_name: str) -> deque[dict[str, str]]:
        if group_name not in self._history:
            self._history[group_name] = deque(maxlen=self._max_context_messages)
        return self._history[group_name]

    def _append_history(self, group_name: str, role: str, content: str):
        if not content:
            return
        self._history_for(group_name).append({"role": role, "content": content})

    def _format_history_user(self, sender: str, content: str) -> str:
        return f"{sender}: {content}"

    def _normalize_incoming(self, msg: Message) -> IncomingMessage:
        group_name = msg.group_name.strip()
        raw_sender = msg.sender.strip()
        raw_content = msg.content.strip()
        sender = raw_sender
        content = raw_content

        # 企业微信群 AX 读取有时会把发送人折进内容里，形如 "高伟翔: 你吃啥"。
        # 当 sender 看起来只是群名时，优先从内容前缀恢复真实昵称。
        if raw_sender == group_name:
            parsed_sender, parsed_content = self._split_sender_prefix(raw_content)
            if parsed_sender and parsed_content:
                sender = parsed_sender
                content = parsed_content

        history_key = self._history_key(group_name, sender)
        if sender != raw_sender or content != raw_content:
            log.info(
                "[%s] 解析群消息: raw_sender=%s raw_content=%s -> sender=%s content=%s",
                group_name,
                raw_sender,
                self._preview(raw_content, 80),
                sender,
                self._preview(content, 80),
            )
        return IncomingMessage(
            group_name=group_name,
            sender=sender,
            content=content,
            raw_sender=raw_sender,
            raw_content=raw_content,
            history_key=history_key,
        )

    def _split_sender_prefix(self, content: str) -> tuple[str, str]:
        match = re.match(r"^([^:：\n]{1,40})[:：]\s*(.+)$", content.strip(), flags=re.DOTALL)
        if not match:
            return "", ""
        sender = match.group(1).strip()
        body = match.group(2).strip()
        if not sender or not body:
            return "", ""
        return sender, body

    def _history_key(self, group_name: str, sender: str) -> str:
        return f"{group_name}|{sender}"

    def _in_cooldown(self, group_name: str) -> bool:
        if self._cooldown_seconds <= 0:
            return False
        last = self._last_reply_at.get(group_name)
        return last is not None and time.monotonic() - last < self._cooldown_seconds

    def _sanitize_reply(self, reply: str) -> str:
        reply = " ".join(reply.strip().split())
        if len(reply) > self._max_reply_chars:
            reply = reply[:self._max_reply_chars].rstrip()
        return reply

    def _format_addressed_reply(self, reply_to: str, reply: str) -> str:
        reply_to = reply_to.strip()
        reply = reply.strip()
        if not reply:
            return ""
        if not reply_to:
            return reply
        prefix_pattern = rf"^(?:回给|回复给|给)\s*{re.escape(reply_to)}\s*[:：,，]\s*"
        reply = re.sub(prefix_pattern, "", reply).strip()
        return f"回给{reply_to}：{reply}"

    def _is_recent_sent(self, group_name: str, content: str) -> bool:
        recent = self._recent_sent.get(group_name)
        if not recent:
            return False
        return self._normalize_text(content) in recent

    def _normalize_text(self, text: str) -> str:
        return " ".join(text.strip().split())

    def _preview(self, text: str, limit: int) -> str:
        text = self._normalize_text(text)
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "..."

    def _coerce_bool(self, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes", "y", "是", "需要"}
        return bool(value)

    def _strip_code_fence(self, text: str) -> str:
        return re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)

    def _strip_think_tags(self, text: str) -> str:
        return re.sub(r"<think>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL).strip()

    def _load_env(self):
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if load_dotenv is not None:
            load_dotenv(env_path)
        elif env_path.exists():
            log.warning("检测到 .env，但 python-dotenv 未安装；请执行 pip install -r requirements.txt")
