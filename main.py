"""
入口：加载配置 → 连接企业微信 → 轮询消息 → LLM 决策回复 → 自动发送
"""
import time
import sys
import os
import yaml

sys.path.insert(0, os.path.dirname(__file__))

from core.watcher import Watcher
from core.processor import Processor
from core.replier import Replier
from utils.logger import get_logger

log = get_logger("main")


def load_config(path: str = "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def main():
    cfg = load_config()
    watch_groups: list[str] = cfg.get("watch_groups", [])
    process_existing_on_start: bool = bool(cfg.get("process_existing_on_start", False))
    startup_recent_messages: int = int(cfg.get("startup_recent_messages", 5))
    interval: float = float(cfg.get("poll_interval_seconds", 3))
    llm_cfg: dict = cfg.get("llm", {})
    multimodal_llm_cfg: dict = cfg.get("multimodal_llm", {})
    reply_policy: dict = cfg.get("reply_policy", {})
    dry_run: bool = bool(reply_policy.get("dry_run", False))

    log.info("启动自动回复，监控群聊: %s", watch_groups or "全部")
    log.info("轮询间隔: %.1fs  启动处理最近消息: %d  文本LLM: %s  多模态LLM: %s  dry_run: %s",
             interval,
             startup_recent_messages,
             "开启" if llm_cfg.get("enabled", True) else "关闭",
             "开启" if multimodal_llm_cfg.get("enabled", True) else "关闭",
             dry_run)

    watcher = Watcher(
        watch_groups,
        process_existing_on_start=process_existing_on_start,
        startup_recent_messages=startup_recent_messages,
    )
    if not watcher.connect():
        log.error("无法连接企业微信，请确保：\n"
                  "  1. 企业微信已启动并登录\n"
                  "  2. 系统设置→辅助功能 已授权终端")
        sys.exit(1)

    processor = Processor(
        llm_cfg=llm_cfg,
        multimodal_llm_cfg=multimodal_llm_cfg,
        reply_policy=reply_policy,
    )
    replier = Replier(watcher)

    log.info("开始监听，按 Ctrl+C 退出")
    try:
        while True:
            new_msgs = watcher.poll()
            for msg in new_msgs:
                image_path = getattr(msg, "image_path", None)
                log.info("[%s] %s: %s%s",
                         msg.group_name,
                         msg.sender,
                         msg.content[:60],
                         f" image={image_path}" if image_path else "")
                reply_text = processor.process(msg)
                if reply_text:
                    if dry_run:
                        log.info("[dry-run][%s] 预备回复: %s", msg.group_name, reply_text[:100])
                    else:
                        if replier.send(msg.group_name, reply_text):
                            processor.mark_sent(msg.group_name, reply_text)
            time.sleep(interval)
    except KeyboardInterrupt:
        log.info("已停止")


if __name__ == "__main__":
    main()
