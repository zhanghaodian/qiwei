"""
监听层：从企业微信 AX 树读取会话列表和聊天消息。

数据流：
  会话列表 AXTable -> 每行提取 (group_name, last_msg, timestamp)
  打开某会话 -> 聊天区 AXTable -> 最新 N 条消息

已处理消息用 hash set 去重，防止重复触发。
"""
from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional

import pyautogui
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCopyElementAtPosition,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
)

from utils.logger import get_logger

log = get_logger("watcher")

BUNDLE_ID = "com.tencent.WeWorkMac"


@dataclass
class Message:
    group_name: str
    sender: str       # 群聊中为发送人昵称；私聊为对方名字
    content: str
    timestamp: str
    msg_hash: str = field(init=False)

    def __post_init__(self):
        raw = f"{self.group_name}|{self.sender}|{self.content}|{self.timestamp}"
        self.msg_hash = hashlib.md5(raw.encode()).hexdigest()


def _get(elem, attr):
    err, val = AXUIElementCopyAttributeValue(elem, attr, None)
    return val if err == 0 else None


def _elem_at(ax_app, x: float, y: float):
    err, elem = AXUIElementCopyElementAtPosition(ax_app, x, y, None)
    return elem if err == 0 else None


class Watcher:
    """轮询企业微信，返回新增消息列表。"""

    # 企业微信主窗口布局常量（单位：逻辑像素）
    _SIDEBAR_W = 60       # 左侧图标栏宽度
    _CONV_LIST_W = 250    # 会话列表宽度
    _INPUT_Y_FROM_BOTTOM = 80   # 输入框距窗口底部距离

    def __init__(self, watch_groups: list[str]):
        self.watch_groups = watch_groups  # 空列表 = 监控所有会话
        self._seen: set[str] = set()
        self._ax: Optional[object] = None
        self._pid: Optional[int] = None
        self._win_x = self._win_y = self._win_w = self._win_h = 0

    # ------------------------------------------------------------------ #
    # 公开接口
    # ------------------------------------------------------------------ #

    def connect(self) -> bool:
        """连接企业微信，返回是否成功。"""
        try:
            result = subprocess.run(
                ["osascript", "-e",
                 f'tell application "System Events" to get unix id of '
                 f'(processes whose bundle identifier is "{BUNDLE_ID}")'],
                capture_output=True, text=True
            )
            self._pid = int(result.stdout.strip())
            self._ax = AXUIElementCreateApplication(self._pid)
            self._refresh_win_bounds()
            log.info("已连接企业微信 pid=%s", self._pid)
            return True
        except Exception as e:
            log.error("连接企业微信失败: %s", e)
            return False

    def poll(self) -> list[Message]:
        """轮询一次，返回所有新消息（已去重）。"""
        if not self._ax:
            return []
        try:
            self._activate()
            self._refresh_win_bounds()   # 激活后再刷新坐标
            new_msgs: list[Message] = []
            for conv in self._list_conversations():
                name = conv["name"]
                if self.watch_groups and name not in self.watch_groups:
                    continue
                msgs = self._read_messages(conv)
                for m in msgs:
                    if m.msg_hash not in self._seen:
                        self._seen.add(m.msg_hash)
                        new_msgs.append(m)
            return new_msgs
        except Exception as e:
            log.warning("poll 异常: %s", e)
            return []

    # 提供给 replier 使用：返回当前打开会话的输入框坐标
    def input_box_coords(self) -> tuple[float, float]:
        x = self._win_x + self._SIDEBAR_W + self._CONV_LIST_W + (
            self._win_w - self._SIDEBAR_W - self._CONV_LIST_W) // 2
        y = self._win_y + self._win_h - self._INPUT_Y_FROM_BOTTOM
        return float(x), float(y)

    def click_conversation(self, group_name: str) -> bool:
        """点击指定会话行，打开聊天。"""
        for conv in self._list_conversations():
            if conv["name"] == group_name:
                cx = conv["row_x"] + conv["row_w"] // 2
                cy = conv["row_y"] + conv["row_h"] // 2
                pyautogui.click(cx, cy)
                time.sleep(1.0)
                log.debug("已打开会话: %s", group_name)
                return True
        log.warning("找不到会话: %s", group_name)
        return False

    # ------------------------------------------------------------------ #
    # 内部方法
    # ------------------------------------------------------------------ #

    def _activate(self):
        subprocess.run(
            ["osascript", "-e",
             f'tell application id "{BUNDLE_ID}" to activate'],
            capture_output=True
        )
        time.sleep(0.3)

    def _refresh_win_bounds(self):
        """从已知区域取一个 AX 元素，向上追溯到 AXWindow 以获取窗口坐标。
        不依赖 AXWindows/AXMainWindow（这两个在未激活时会返回空）。
        """
        import re

        # 先尝试官方属性（激活后通常有效）
        for attr in ("AXMainWindow", "AXFocusedWindow"):
            win = _get(self._ax, attr)
            if win and _get(win, "AXRole") == "AXWindow":
                pos_str = str(_get(win, "AXPosition") or "")
                sz_str  = str(_get(win, "AXSize") or "")
                px = re.search(r"x:([\d.]+)", pos_str)
                py = re.search(r"y:([\d.]+)", pos_str)
                sw = re.search(r"w:([\d.]+)", sz_str)
                sh = re.search(r"h:([\d.]+)", sz_str)
                if px and py and sw and sh:
                    self._win_x = float(px.group(1))
                    self._win_y = float(py.group(1))
                    self._win_w = float(sw.group(1))
                    self._win_h = float(sh.group(1))
                    log.debug("窗口 x=%.0f y=%.0f w=%.0f h=%.0f (via %s)",
                              self._win_x, self._win_y, self._win_w, self._win_h, attr)
                    return

        # 兜底：取几个屏幕坐标的元素，向上追溯 AXWindow
        probe_coords = [(400, 500), (300, 450), (600, 550), (500, 600), (200, 400)]
        for x, y in probe_coords:
            elem = _elem_at(self._ax, float(x), float(y))
            if elem is None:
                continue
            cur = elem
            for _ in range(15):
                role = _get(cur, "AXRole")
                if role == "AXWindow":
                    pos_str = str(_get(cur, "AXPosition") or "")
                    sz_str  = str(_get(cur, "AXSize") or "")
                    px = re.search(r"x:([\d.]+)", pos_str)
                    py = re.search(r"y:([\d.]+)", pos_str)
                    sw = re.search(r"w:([\d.]+)", sz_str)
                    sh = re.search(r"h:([\d.]+)", sz_str)
                    if px and py and sw and sh:
                        self._win_x = float(px.group(1))
                        self._win_y = float(py.group(1))
                        self._win_w = float(sw.group(1))
                        self._win_h = float(sh.group(1))
                        log.debug("窗口 x=%.0f y=%.0f w=%.0f h=%.0f (via probe %s,%s)",
                                  self._win_x, self._win_y, self._win_w, self._win_h, x, y)
                        return
                parent = _get(cur, "AXParent")
                if parent is None:
                    break
                cur = parent

        log.warning("找不到主窗口，坐标将保持上次值 (x=%.0f y=%.0f)", self._win_x, self._win_y)
        pos = _get(win, "AXPosition")
        sz = _get(win, "AXSize")
        if pos and sz:
            # AXValue 对象需要用字符串解析
            pos_str = str(pos)
            sz_str = str(sz)
            import re
            px = re.search(r"x:([\d.]+)", pos_str)
            py = re.search(r"y:([\d.]+)", pos_str)
            sw = re.search(r"w:([\d.]+)", sz_str)
            sh = re.search(r"h:([\d.]+)", sz_str)
            if px: self._win_x = float(px.group(1))
            if py: self._win_y = float(py.group(1))
            if sw: self._win_w = float(sw.group(1))
            if sh: self._win_h = float(sh.group(1))
            log.debug("窗口 x=%.0f y=%.0f w=%.0f h=%.0f",
                      self._win_x, self._win_y, self._win_w, self._win_h)

    def _get_conv_table(self):
        """从会话列表区坐标取元素，向上追溯找到 AXTable。"""
        # 会话列表在左侧面板中间偏上区域
        list_x = self._win_x + self._SIDEBAR_W + self._CONV_LIST_W * 0.5
        for frac in [0.4, 0.5, 0.35, 0.6, 0.3]:
            list_y = self._win_y + self._win_h * frac
            elem = _elem_at(self._ax, list_x, list_y)
            if elem is None:
                continue
            cur = elem
            for _ in range(10):
                role = _get(cur, "AXRole")
                if role == "AXTable":
                    return cur
                parent = _get(cur, "AXParent")
                if parent is None:
                    break
                cur = parent
        return None

    def _list_conversations(self) -> list[dict]:
        """返回会话列表，每项包含 name/last_msg/timestamp/row 坐标。"""
        import re

        table = self._get_conv_table()
        if table is None:
            log.warning("找不到会话列表 AXTable")
            return []

        rows = _get(table, "AXChildren") or []
        results = []
        for row in rows:
            if _get(row, "AXRole") != "AXRow":
                continue
            cell = (_get(row, "AXChildren") or [None])[0]
            if not cell:
                continue
            texts = [c for c in (_get(cell, "AXChildren") or [])
                     if _get(c, "AXRole") == "AXStaticText"]
            if len(texts) < 2:
                continue
            name = _get(texts[0], "AXValue") or ""
            last_msg = _get(texts[1], "AXValue") or ""
            ts = _get(texts[-1], "AXValue") or "" if len(texts) > 2 else ""
            if not name:
                continue

            pos_str = str(_get(row, "AXPosition") or "")
            sz_str = str(_get(row, "AXSize") or "")
            rx = float((re.search(r"x:([\d.]+)", pos_str) or type('', (), {'group': lambda s, i: "0"})()).group(1))
            ry = float((re.search(r"y:([\d.]+)", pos_str) or type('', (), {'group': lambda s, i: "0"})()).group(1))
            rw = float((re.search(r"w:([\d.]+)", sz_str) or type('', (), {'group': lambda s, i: "250"})()).group(1))
            rh = float((re.search(r"h:([\d.]+)", sz_str) or type('', (), {'group': lambda s, i: "64"})()).group(1))

            results.append({
                "name": name,
                "last_msg": last_msg,
                "timestamp": ts,
                "row_x": rx, "row_y": ry,
                "row_w": rw, "row_h": rh,
            })
        return results

    def _read_messages(self, conv: dict) -> list[Message]:
        """打开会话，读取聊天区最新消息。"""
        cx = conv["row_x"] + conv["row_w"] / 2
        cy = conv["row_y"] + conv["row_h"] / 2
        pyautogui.click(cx, cy)
        time.sleep(0.8)

        # 在右面板多个 y 位置扫描，找到 AXTable（聊天消息区）
        chat_x = self._win_x + self._SIDEBAR_W + self._CONV_LIST_W + (
            self._win_w - self._SIDEBAR_W - self._CONV_LIST_W) / 2
        table_elem = None
        for frac in [0.4, 0.5, 0.6, 0.35, 0.65]:
            chat_y = self._win_y + self._win_h * frac
            candidate = _elem_at(self._ax, chat_x, chat_y)
            if candidate and _get(candidate, "AXRole") == "AXTable":
                table_elem = candidate
                break

        if table_elem is None:
            return self._fallback_from_preview(conv)

        rows = _get(table_elem, "AXChildren") or []
        messages = []
        for row in rows:
            if _get(row, "AXRole") != "AXRow":
                continue
            cell = (_get(row, "AXChildren") or [None])[0]
            if not cell:
                continue
            children = _get(cell, "AXChildren") or []
            ts = ""
            content = ""
            sender = conv["name"]  # 私聊默认为对方名字
            for child in children:
                role = _get(child, "AXRole")
                val = _get(child, "AXValue") or ""
                if role == "AXStaticText":
                    # 第一个静态文本通常是时间戳
                    if not ts:
                        ts = val
                    else:
                        # 群聊里可能是发送人名字
                        sender = val
                elif role == "AXTextArea":
                    content = val
            if content:
                messages.append(Message(
                    group_name=conv["name"],
                    sender=sender,
                    content=content,
                    timestamp=ts,
                ))
        return messages

    def _fallback_from_preview(self, conv: dict) -> list[Message]:
        """无法读取聊天区时，用会话列表预览文本兜底。"""
        content = conv.get("last_msg", "")
        if not content:
            return []
        return [Message(
            group_name=conv["name"],
            sender=conv["name"],
            content=content,
            timestamp=conv.get("timestamp", ""),
        )]
