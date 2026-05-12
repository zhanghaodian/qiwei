"""
发送层：点击输入框 → 粘贴文字 → 回车发送。

用剪贴板（pbcopy + Cmd+V）解决中文输入问题，比 pyautogui.write() 可靠。
"""
import subprocess
import time

import pyautogui

from utils.logger import get_logger

log = get_logger("replier")

# 发送后的最短冷却时间，模拟人工节奏，降低封号风险
_SEND_COOLDOWN = 1.5


class Replier:
    def __init__(self, watcher):
        # watcher 提供 input_box_coords() 和 click_conversation()
        self._watcher = watcher
        self._last_sent_group: str = ""

    def send(self, group_name: str, text: str) -> bool:
        """向指定群发送消息，成功返回 True。"""
        if not text.strip():
            return False
        try:
            # 确保目标会话处于打开状态
            if self._last_sent_group != group_name:
                ok = self._watcher.click_conversation(group_name)
                if not ok:
                    return False
                self._last_sent_group = group_name
                time.sleep(0.5)

            # 把文字写入剪贴板
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)

            # 点击输入框
            ix, iy = self._watcher.input_box_coords()
            pyautogui.click(ix, iy)
            time.sleep(0.3)

            # 全选清空旧内容（防止残留）
            subprocess.run(["osascript", "-e",
                'tell application "System Events" to keystroke "a" using {command down}'],
                capture_output=True)
            time.sleep(0.1)

            # 粘贴
            subprocess.run(["osascript", "-e",
                'tell application "System Events" to keystroke "v" using {command down}'],
                capture_output=True)
            time.sleep(0.4)

            # 回车发送
            subprocess.run(["osascript", "-e",
                'tell application "System Events" to key code 36'],
                capture_output=True)

            log.info("[%s] 已发送: %s", group_name, text[:50])
            time.sleep(_SEND_COOLDOWN)
            return True

        except Exception as e:
            log.error("发送失败 [%s]: %s", group_name, e)
            return False
