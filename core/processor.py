"""
处理层：调用 LLM 判断是否需要回复，并生成最终回复文本。

这里不再做关键词硬规则匹配。每条新消息都会交给 LLM 做一次结构化决策：
  {"should_reply": true, "reply": "..."}
或：
  {"should_reply": false, "reply": ""}
"""
from __future__ import annotations

import base64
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
    image_path: Optional[str] = None
    sender_confident: bool = True


@dataclass
class LLMClientConfig:
    label: str
    provider: str
    model: str
    base_url: str
    api_key_env: str
    max_tokens: int
    temperature: float
    timeout_seconds: float
    json_mode: bool
    thinking: str
    reasoning_effort: str
    enabled: bool = True


class Processor:
    """LLM 回复决策器。文本走 DeepSeek，多模态走 Qwen。"""

    def __init__(
        self,
        llm_cfg: dict | None = None,
        reply_policy: dict | None = None,
        multimodal_llm_cfg: dict | None = None,
    ):
        llm_cfg = llm_cfg or {}
        multimodal_llm_cfg = multimodal_llm_cfg or llm_cfg.get("multimodal", {}) or {}
        reply_policy = reply_policy or {}

        self._load_env()

        self._max_history_turns = int(llm_cfg.get("max_history_turns", 5))
        self._max_context_messages = max(2, self._max_history_turns * 2)
        self._max_reply_chars = int(llm_cfg.get("max_reply_chars", 100))
        self._system_prompt = self._build_system_prompt(
            str(llm_cfg.get("system_prompt", "你是企业微信群里的友好专业助手。"))
        )
        self._text_llm = self._build_text_llm_config(llm_cfg)
        self._multimodal_llm = self._build_multimodal_llm_config(multimodal_llm_cfg, self._text_llm)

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
        self._multimodal_client: Any = None

        self._client = self._init_client(self._text_llm)
        self._multimodal_client = self._init_client(self._multimodal_llm)

    def process(self, msg: Message) -> Optional[str]:
        """返回回复文本；无需回复或调用失败时返回 None。"""
        incoming = self._normalize_incoming(msg)
        group_name = incoming.group_name
        sender = incoming.sender
        content = incoming.content

        if not content:
            return None

        if self._is_bot_reply_content(incoming.raw_content) or self._is_bot_reply_content(content):
            log.info("[%s] 忽略机器人历史回复/回显: %s", group_name, self._preview(incoming.raw_content, 80))
            return None

        if not incoming.sender_confident:
            log.warning(
                "[%s] 无法识别真实发送人，跳过本条，避免把群名当昵称回复: raw_sender=%s content=%s",
                group_name,
                incoming.raw_sender,
                self._preview(incoming.raw_content, 80),
            )
            return None

        if sender in self._ignore_senders:
            log.debug("[%s] 忽略发送人 %s 的消息，避免自我触发", group_name, sender)
            return None

        if self._is_recent_sent(group_name, content):
            log.debug("[%s] 忽略最近刚发送过的内容，避免自我触发", group_name)
            return None

        llm_cfg, llm_client = self._select_llm(incoming)
        if not llm_client:
            if self._is_multimodal_message(incoming):
                log.warning("[%s] %s 是多模态消息，但 Qwen 多模态 LLM 不可用，跳过发送",
                            group_name, sender)
            else:
                log.warning("[%s] %s 是文本消息，但 DeepSeek 文本 LLM 不可用，跳过发送",
                            group_name, sender)
            return None

        if self._in_cooldown(incoming.history_key):
            log.debug("[%s] %s 命中用户冷却，跳过本次 LLM 回复", group_name, sender)
            self._append_history(incoming.history_key, "user", self._format_history_user(sender, content))
            return None

        decision = self._llm_decide(incoming, llm_cfg, llm_client)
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

    def _build_text_llm_config(self, cfg: dict) -> LLMClientConfig:
        provider = str(cfg.get("provider", "deepseek")).lower()
        return LLMClientConfig(
            label="text",
            provider=provider,
            model=str(
                os.getenv("DEEPSEEK_MODEL")
                or os.getenv("OPENAI_MODEL")
                or cfg.get("model")
                or "deepseek-chat"
            ),
            base_url=str(
                os.getenv("DEEPSEEK_BASE_URL")
                or cfg.get("base_url")
                or ("https://api.deepseek.com" if provider == "deepseek" else "")
            ),
            api_key_env=str(
                cfg.get("api_key_env")
                or ("DEEPSEEK_API_KEY" if provider == "deepseek" else "OPENAI_API_KEY")
            ),
            max_tokens=int(cfg.get("max_tokens", 200)),
            temperature=float(cfg.get("temperature", 0.7)),
            timeout_seconds=float(cfg.get("timeout_seconds", 30)),
            json_mode=bool(cfg.get("json_mode", True)),
            thinking=str(cfg.get("thinking", "disabled")).strip().lower(),
            reasoning_effort=str(cfg.get("reasoning_effort", "")).strip().lower(),
            enabled=bool(cfg.get("enabled", True)),
        )

    def _build_multimodal_llm_config(self, cfg: dict, fallback: LLMClientConfig) -> LLMClientConfig:
        provider = str(cfg.get("provider", "qwen")).lower()
        return LLMClientConfig(
            label="multimodal",
            provider=provider,
            model=str(
                os.getenv("QWEN_VL_MODEL")
                or os.getenv("QWEN_MODEL")
                or cfg.get("model")
                or "qwen-vl-plus"
            ),
            base_url=str(
                os.getenv("QWEN_BASE_URL")
                or os.getenv("DASHSCOPE_BASE_URL")
                or cfg.get("base_url")
                or "https://dashscope.aliyuncs.com/compatible-mode/v1"
            ),
            api_key_env=str(cfg.get("api_key_env") or "DASHSCOPE_API_KEY"),
            max_tokens=int(cfg.get("max_tokens", fallback.max_tokens)),
            temperature=float(cfg.get("temperature", fallback.temperature)),
            timeout_seconds=float(cfg.get("timeout_seconds", fallback.timeout_seconds)),
            json_mode=bool(cfg.get("json_mode", fallback.json_mode)),
            thinking=str(cfg.get("thinking", "disabled")).strip().lower(),
            reasoning_effort=str(cfg.get("reasoning_effort", "")).strip().lower(),
            enabled=bool(cfg.get("enabled", True)),
        )

    def _init_client(self, cfg: LLMClientConfig):
        if not cfg.enabled:
            log.info("%s LLM 已关闭", cfg.label)
            return None

        if OpenAI is None:
            log.warning("openai 依赖未安装，%s LLM 回复不可用；请先执行 pip install -r requirements.txt", cfg.label)
            return None

        api_key = os.getenv(cfg.api_key_env, "").strip()
        if not api_key or api_key == "your_api_key_here":
            log.warning("%s 未设置，%s LLM 回复不可用", cfg.api_key_env, cfg.label)
            return None

        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "timeout": cfg.timeout_seconds,
        }
        if cfg.base_url:
            kwargs["base_url"] = cfg.base_url

        client = OpenAI(**kwargs)
        log.info("%s LLM 已初始化，provider=%s model=%s", cfg.label, cfg.provider, cfg.model)
        return client

    def _select_llm(self, msg: IncomingMessage) -> tuple[LLMClientConfig, Any]:
        if self._is_multimodal_message(msg):
            return self._multimodal_llm, self._multimodal_client
        return self._text_llm, self._client

    def _llm_decide(
        self,
        msg: IncomingMessage,
        llm_cfg: LLMClientConfig,
        llm_client: Any,
    ) -> Optional[ReplyDecision]:
        group_name = msg.group_name
        sender = msg.sender
        content = msg.content
        started_at = time.monotonic()

        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system_prompt}]
        messages.extend(list(self._history_for(msg.history_key))[-self._max_context_messages:])

        text_part = (
            f"群聊：{group_name}\n"
            f"当前发送人昵称：{sender}\n"
            f"当前消息：{content}\n"
            "请只根据这个发送人的历史上下文判断是否需要回复，并只返回 JSON。"
        )

        # 图片消息：只走 Qwen 多模态 content（text + image_url），不回退到 DeepSeek。
        image_path = msg.image_path
        if image_path:
            user_content = self._build_image_content(text_part, image_path)
            if user_content:
                log.info("[%s] 图片消息，已附加图片: %s", group_name, image_path)
            else:
                log.warning("[%s] 图片读取失败，跳过本次多模态回复", group_name)
                return None
        elif self._looks_like_image_placeholder(content):
            log.warning("[%s] 识别到图片占位符但未拿到本地图片路径，跳过本次多模态回复", group_name)
            return None
        else:
            user_content = text_part

        messages.append({"role": "user", "content": user_content})

        request: dict[str, Any] = {
            "model": llm_cfg.model,
            "messages": messages,
            "max_tokens": llm_cfg.max_tokens,
            "temperature": llm_cfg.temperature,
        }
        if llm_cfg.json_mode:
            request["response_format"] = {"type": "json_object"}
        extra_body = self._build_extra_body(llm_cfg)
        if extra_body:
            request["extra_body"] = extra_body
        if llm_cfg.thinking == "enabled" and llm_cfg.reasoning_effort in {"high", "max"}:
            request["reasoning_effort"] = llm_cfg.reasoning_effort

        try:
            log.info(
                "[%s] 开始调用 %s LLM: model=%s json_mode=%s thinking=%s history_key=%s history=%d sender=%s content=%s",
                group_name,
                llm_cfg.label,
                llm_cfg.model,
                llm_cfg.json_mode,
                llm_cfg.thinking,
                msg.history_key,
                len(messages) - 2,
                sender,
                self._preview(content, 80),
            )
            resp = llm_client.chat.completions.create(**request)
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
        sender_confident = bool(raw_sender and raw_sender != group_name)

        # 企业微信群 AX 读取有时会把发送人折进内容里，形如 "高伟翔: 你吃啥"。
        # 当 sender 看起来只是群名时，优先从内容前缀恢复真实昵称。
        if raw_sender == group_name:
            # 自己发出的“回给xxx：...”不能被误拆成 sender=回给xxx。
            if not self._is_bot_reply_content(raw_content):
                parsed_sender, parsed_content = self._split_sender_prefix(raw_content)
                if parsed_sender and parsed_content:
                    sender = parsed_sender
                    content = parsed_content
                    sender_confident = True

        if not sender_confident:
            sender = ""

        history_key = self._history_key(group_name, sender if sender_confident else "__unknown_sender__")
        if sender != raw_sender or content != raw_content or not sender_confident:
            log.info(
                "[%s] 解析群消息: raw_sender=%s raw_content=%s -> sender=%s content=%s sender_confident=%s",
                group_name,
                raw_sender,
                self._preview(raw_content, 80),
                sender or "<未识别>",
                self._preview(content, 80),
                sender_confident,
            )
        return IncomingMessage(
            group_name=group_name,
            sender=sender,
            content=content,
            raw_sender=raw_sender,
            raw_content=raw_content,
            history_key=history_key,
            image_path=getattr(msg, "image_path", None),
            sender_confident=sender_confident,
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

    def _is_multimodal_message(self, msg: IncomingMessage) -> bool:
        return bool(msg.image_path) or self._looks_like_image_placeholder(msg.content)

    def _looks_like_image_placeholder(self, content: str) -> bool:
        return self._normalize_text(content) in {
            "[图片]", "[图片消息]", "[动图]",
            "【图片】", "【图片消息】", "【动图】",
        }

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

    def _is_bot_reply_content(self, text: str) -> bool:
        return bool(re.match(r"^\s*(?:回给|回复给|给)\s*[^:：,，\s]{1,40}\s*[:：,，]", text.strip()))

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

    def _build_extra_body(self, cfg: LLMClientConfig) -> dict[str, Any]:
        extra_body: dict[str, Any] = {}
        if cfg.provider == "deepseek" and cfg.thinking in {"enabled", "disabled"}:
            extra_body["thinking"] = {"type": cfg.thinking}
        if cfg.provider == "qwen" and cfg.thinking in {"enabled", "disabled"}:
            # DashScope OpenAI 兼容模式下 Qwen 系列使用 enable_thinking 开关。
            extra_body["enable_thinking"] = cfg.thinking == "enabled"
        return extra_body

    def _build_image_content(self, text: str, image_path: str) -> Optional[list]:
        """把文字 + 本地图片拼成 OpenAI 多模态 content 列表。"""
        try:
            path = Path(image_path)
            if not path.exists():
                log.warning("图片文件不存在: %s", image_path)
                return None
            suffix = path.suffix.lower()
            mime = {
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".png": "image/png", ".gif": "image/gif",
                ".webp": "image/webp",
            }.get(suffix, "image/jpeg")
            data = base64.b64encode(path.read_bytes()).decode()
            return [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}},
                {"type": "text", "text": text},
            ]
        except Exception as e:
            log.warning("构建图片内容失败: %s", e)
            return None

    def _load_env(self):
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if load_dotenv is not None:
            load_dotenv(env_path)
        elif env_path.exists():
            log.warning("检测到 .env，但 python-dotenv 未安装；请执行 pip install -r requirements.txt")
