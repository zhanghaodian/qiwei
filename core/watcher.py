"""
监听层：从企业微信 AX 树读取会话列表和聊天消息。

数据流：
  会话列表 AXTable -> 只用于定位会话
  打开某会话 -> 只从右侧聊天区 AXTable 读取最新 N 条消息

已处理消息用 hash set 去重，防止重复触发。
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

_WEWORK_DATA_DIR = Path.home() / "Library/Containers/com.tencent.WeWorkMac/Data"
_IMG_CACHE_DIRS = [
    _WEWORK_DATA_DIR / "tmp",
    _WEWORK_DATA_DIR / "Library/Caches/com.hackemist.SDImageCache/default",
    _WEWORK_DATA_DIR / "Library/Caches/com.hackemist.SDImageCache/qyFileManager",
    _WEWORK_DATA_DIR / "Library/Caches/com.tencent.WeWorkMac",
    _WEWORK_DATA_DIR / "Library/Application Support/WXWork/Temp",
    _WEWORK_DATA_DIR / "Library/Images",
    _WEWORK_DATA_DIR / "Documents/cefcache/download_cache",
    _WEWORK_DATA_DIR / "Documents/Profiles",
]
_IMG_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
# 图片消息触发词（AX 读出的占位文本）
_IMG_PLACEHOLDERS = {"[图片]", "[图片消息]", "[动图]", "【图片】", "【图片消息】", "【动图】"}
_IMG_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"RIFF")
_RECENT_IMAGE_SECONDS = 180
_AX_TEXT_ATTRS = (
    "AXValue", "AXTitle", "AXLabel", "AXDescription", "AXHelp",
    "AXIdentifier", "AXValueDescription", "AXPlaceholderValue",
    "AXRoleDescription",
)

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
    sender: str        # 群聊中为发送人昵称；私聊为对方名字
    content: str
    timestamp: str
    image_path: Optional[str] = None   # 图片消息时填充本地缓存路径
    msg_hash: str = field(init=False)

    def __post_init__(self):
        # 图片消息正文常常都只是 [图片]，需要带上缓存路径避免连续图片被去重误杀。
        media_key = (self.image_path or "") if _content_has_image_placeholder(self.content) else ""
        raw = f"{self.group_name}|{self.sender}|{self.content}|{self.timestamp}|{media_key}"
        self.msg_hash = hashlib.md5(raw.encode()).hexdigest()


def _get(elem, attr):
    err, val = AXUIElementCopyAttributeValue(elem, attr, None)
    return val if err == 0 else None


def _elem_at(ax_app, x: float, y: float):
    err, elem = AXUIElementCopyElementAtPosition(ax_app, x, y, None)
    return elem if err == 0 else None


def _content_has_image_placeholder(content: str) -> bool:
    return any(placeholder in " ".join(str(content or "").strip().split())
               for placeholder in _IMG_PLACEHOLDERS)


class Watcher:
    """轮询企业微信，返回新增消息列表。"""

    # 企业微信主窗口布局常量（单位：逻辑像素）
    _SIDEBAR_W = 60       # 左侧图标栏宽度
    _CONV_LIST_W = 250    # 会话列表宽度
    _INPUT_Y_FROM_BOTTOM = 80   # 输入框距窗口底部距离

    def __init__(
        self,
        watch_groups: list[str],
        process_existing_on_start: bool = False,
        startup_recent_messages: int = 0,
    ):
        self.watch_groups = watch_groups  # 空列表 = 监控所有会话
        self.process_existing_on_start = process_existing_on_start
        self.startup_recent_messages = max(0, int(startup_recent_messages))
        self._seen: set[str] = set()
        self._primed = False
        self._ax: Optional[object] = None
        self._pid: Optional[int] = None
        self._win_x = self._win_y = self._win_w = self._win_h = 0
        # 每轮 poll 开始时记录的图片快照 {path: mtime}，用于识别新增图片
        self._img_snapshot: dict[str, float] = {}
        self._poll_start_time: float = 0.0
        self._last_image_cache_count = 0
        self._image_cache_count_changed = False
        self._pending_image_paths: list[str] = []
        self._used_image_paths: set[str] = set()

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
            self._poll_start_time = time.time()
            prev_img_snapshot = self._img_snapshot
            current_img_snapshot = self._snapshot_images()
            image_count = len(current_img_snapshot)
            self._pending_image_paths = (
                self._collect_new_image_paths(prev_img_snapshot, current_img_snapshot)
                if prev_img_snapshot else []
            )
            self._used_image_paths = set()
            self._img_snapshot = current_img_snapshot
            self._image_cache_count_changed = (
                self._last_image_cache_count > 0
                and image_count != self._last_image_cache_count
            )
            if self._image_cache_count_changed:
                log.info("图片缓存数量变化: %d -> %d，新增图片组=%d",
                         self._last_image_cache_count, image_count, len(self._pending_image_paths))
                if self._pending_image_paths:
                    log.info("新增图片缓存候选: %s", self._pending_image_paths[:5])
            self._last_image_cache_count = image_count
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
            if not self._primed and self.startup_recent_messages > 0:
                self._primed = True
                recent_msgs = new_msgs[-self.startup_recent_messages:]
                log.info(
                    "启动首轮读取最近 %d 条历史消息进入回复流程，已标记当前可见 %d 条消息为已读",
                    len(recent_msgs),
                    len(new_msgs),
                )
                return recent_msgs
            if not self._primed and not self.process_existing_on_start:
                self._primed = True
                log.info("启动首轮基线建立完成，已标记 %d 条历史消息为已读，不触发回复", len(new_msgs))
                return []
            self._primed = True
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
            table_elem = self._ancestor_with_role(candidate, "AXTable")
            if table_elem:
                break

        if table_elem is None:
            log.warning("找不到聊天区 AXTable，跳过读取，不使用会话列表预览生成消息: %s", conv["name"])
            return []

        rows = _get(table_elem, "AXChildren") or []
        items: list[dict] = []
        skipped_offscreen = 0
        visible_rows = 0
        empty_visible_rows = 0
        sender_candidates: list[dict[str, str]] = []
        for row in rows:
            if _get(row, "AXRole") != "AXRow":
                continue
            if not self._is_visible_chat_row(row):
                skipped_offscreen += 1
                continue
            visible_rows += 1
            cell = (_get(row, "AXChildren") or [None])[0]
            if not cell:
                empty_visible_rows += 1
                continue
            children = _get(cell, "AXChildren") or []
            ts = ""
            content = self._text_area_value(row)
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
                elif role == "AXTextArea" and not content:
                    content = val
            sender = self._clean_sender_text(sender)
            if not self._is_sender_candidate(sender, conv["name"], ts, content):
                sender = conv["name"]
            if sender == conv["name"]:
                sender = self._extract_sender_from_row(row, conv["name"], ts, content)
            if sender != conv["name"]:
                sender_candidates.append({
                    "sender": sender,
                    "timestamp": ts or self._row_identity(row),
                })
            row_has_image = self._row_has_image(row)
            if not content and (
                row_has_image
                or self._looks_like_dialog_image_row(row, sender, conv["name"])
            ):
                content = "[图片]"
                row_has_image = True
            if not content:
                empty_visible_rows += 1
            if content:
                items.append({
                    "sender": sender,
                    "content": content,
                    "timestamp": ts or self._row_identity(row),
                    "row": row,
                    "is_image": row_has_image or self._is_image_message_content(content),
                })
        if self._image_cache_count_changed:
            log.info(
                "[%s] 右侧聊天区读取摘要: rows=%d visible=%d skipped=%d empty=%d items=%d image_items=%d pending_images=%d senders=%s",
                conv["name"],
                len(rows),
                visible_rows,
                skipped_offscreen,
                empty_visible_rows,
                len(items),
                sum(1 for item in items if item["is_image"]),
                len(self._pending_image_paths),
                [item["sender"] for item in sender_candidates[-5:]],
            )
        messages = self._build_messages_from_dialog_items(conv["name"], items)
        if self._image_cache_count_changed and self._pending_image_paths:
            fallback_messages = self._cache_image_fallback_from_dialog(conv["name"], sender_candidates)
            if fallback_messages:
                messages.extend(fallback_messages)
        if self._image_cache_count_changed and not any(self._is_image_message_content(m.content) for m in messages):
            log.info(
                "[%s] 图片缓存已变化，但右侧聊天区没有产出图片消息: visible_rows=%d empty_rows=%d dialog_items=%d pending_images=%d rows=%s",
                conv["name"],
                visible_rows,
                empty_visible_rows,
                len(items),
                len(self._pending_image_paths),
                self._dialog_rows_summary(rows),
            )
        if skipped_offscreen:
            log.debug("已跳过聊天区不可见 AXRow: %d", skipped_offscreen)
        return messages

    def _cache_image_fallback_from_dialog(
        self,
        group_name: str,
        sender_candidates: list[dict[str, str]],
    ) -> list[Message]:
        """恢复缓存触发图片消息，但发送人只来自右侧聊天区识别到的昵称。"""
        image_paths = [
            path for path in self._pending_image_paths
            if path not in self._used_image_paths and Path(path).exists()
        ]
        if not image_paths:
            return []

        if not sender_candidates:
            log.info("[%s] 图片缓存有新增但右侧聊天区没有可用发送人，暂不生成图片消息: images=%d",
                     group_name, len(image_paths))
            return []

        selected_senders = sender_candidates[-len(image_paths):]
        if len(selected_senders) < len(image_paths):
            selected_senders = [sender_candidates[-1]] * (len(image_paths) - len(selected_senders)) + selected_senders

        messages: list[Message] = []
        for index, image_path in enumerate(image_paths):
            sender_info = selected_senders[index]
            sender = sender_info["sender"]
            timestamp = sender_info.get("timestamp") or f"cache@{self._safe_mtime(Path(image_path))}"
            self._mark_image_path_used(image_path)
            log.info(
                "[%s] 按缓存新增补图片消息: sender=%s image=%s index=%d/%d",
                group_name,
                sender,
                image_path,
                index + 1,
                len(image_paths),
            )
            messages.append(Message(
                group_name=group_name,
                sender=sender,
                content="[图片]",
                timestamp=timestamp,
                image_path=image_path,
            ))
        return messages

    def _build_messages_from_dialog_items(self, group_name: str, items: list[dict]) -> list[Message]:
        image_indices = [i for i, item in enumerate(items) if item["is_image"]]
        image_paths = list(self._pending_image_paths)
        bound_paths: dict[int, str] = {}
        if image_paths and image_indices:
            target_indices = image_indices[-len(image_paths):]
            paths_to_use = image_paths[-len(target_indices):]
            for index, image_path in zip(target_indices, paths_to_use):
                bound_paths[index] = image_path

        messages: list[Message] = []
        for index, item in enumerate(items):
            image_path = bound_paths.get(index)
            if item["is_image"]:
                if image_path:
                    self._mark_image_path_used(image_path)
                    log.info("[%s] 右侧聊天区图片 row 已绑定缓存: sender=%s image=%s",
                             group_name, item["sender"], image_path)
                else:
                    log.info("[%s] 右侧聊天区识别到图片 row，但未绑定缓存，已跳过截图兜底: sender=%s",
                             group_name, item["sender"])
                    continue
            messages.append(Message(
                group_name=group_name,
                sender=item["sender"],
                content=item["content"],
                timestamp=item["timestamp"],
                image_path=image_path,
            ))
        return messages

    def _text_area_value(self, row, max_depth: int = 7) -> str:
        values: list[str] = []

        def visit(cur, depth: int):
            if cur is None or depth > max_depth:
                return
            if _get(cur, "AXRole") == "AXTextArea":
                val = _get(cur, "AXValue")
                if val:
                    values.append(str(val).strip())
            for child in (_get(cur, "AXChildren") or []):
                visit(child, depth + 1)

        visit(row, 0)
        return values[-1] if values else ""

    def _looks_like_dialog_image_row(self, row, sender: str, group_name: str) -> bool:
        """只基于右侧聊天区 row 判断疑似图片行，不读取左侧会话预览。"""
        if not self._image_cache_count_changed:
            return False
        rect = self._element_rect(row)
        if not rect:
            return False
        _, _, w, h = rect
        if w < 80 or h < 45:
            return False
        # 有新图片缓存时，右侧 row 若没有文本正文但有发送人或大视觉控件，就按图片候选处理。
        cleaned_sender = self._clean_sender_text(sender)
        if self._is_sender_candidate(cleaned_sender, group_name, "", ""):
            return True
        return self._has_large_visual_descendant(row)

    def _has_large_visual_descendant(self, row, max_depth: int = 7) -> bool:
        stack = [(row, 0)]
        while stack:
            elem, depth = stack.pop()
            if elem is None or depth > max_depth:
                continue
            role = _get(elem, "AXRole")
            rect = self._element_rect(elem)
            if self._is_visual_attachment_element(role, rect):
                return True
            for child in (_get(elem, "AXChildren") or []):
                stack.append((child, depth + 1))
        return False

    def _row_identity(self, row) -> str:
        rect = self._element_rect(row)
        if not rect:
            return ""
        x, y, w, h = rect
        return f"row@{x},{y},{w},{h}"

    def _dialog_rows_summary(self, rows, limit: int = 8) -> str:
        parts: list[str] = []
        for row in rows[-limit:]:
            if _get(row, "AXRole") != "AXRow" or not self._is_visible_chat_row(row):
                continue
            rect = self._element_rect(row)
            values = self._element_text_values(row, max_depth=3)
            brief_values = []
            for value in values:
                value = " ".join(value.split())
                if value and value not in brief_values:
                    brief_values.append(value[:30])
                if len(brief_values) >= 4:
                    break
            parts.append(f"{rect}:{brief_values}")
        return " | ".join(parts)

    def _extract_sender_from_row(self, row, default_sender: str, ts: str, content: str) -> str:
        """优先按气泡上方坐标抓昵称；失败再从整行 AX 文本兜底。"""
        sender = self._extract_sender_by_position(row, default_sender, ts, content)
        if sender != default_sender:
            return sender

        for raw_val in self._static_text_values(row):
            val = self._clean_sender_text(raw_val)
            if self._is_sender_candidate(val, default_sender, ts, content):
                return val
        return default_sender

    def _extract_sender_by_position(self, row, default_sender: str, ts: str, content: str) -> str:
        """企业微信昵称显示在气泡上方，AX row children 有时读不到，只能用坐标点取。"""
        body_rect = self._message_body_rect(row, content)
        row_rect = self._element_rect(row)
        probes: list[tuple[float, float]] = []

        if body_rect:
            x, y, w, _ = body_rect
            probes.extend([
                (x + 8, y - 18),
                (x + 24, y - 18),
                (x + min(80, max(24, w * 0.35)), y - 18),
                (x + 8, y - 24),
                (x + 8, y - 12),
            ])
        if row_rect:
            x, y, w, h = row_rect
            probes.extend([
                (x + 64, y + 18),
                (x + 92, y + 18),
                (x + 64, y + min(34, h * 0.35)),
                (x + min(180, w * 0.25), y + 18),
            ])

        for px, py in probes:
            elem = _elem_at(self._ax, float(px), float(py))
            for raw_val in self._text_values_near_element(elem):
                val = self._clean_sender_text(raw_val)
                if self._is_sender_candidate(val, default_sender, ts, content):
                    log.debug("通过坐标识别发送人: raw=%s -> %s at %.0f,%.0f",
                              raw_val, val, px, py)
                    return val
        return default_sender

    def _message_body_rect(self, row, content: str) -> Optional[tuple[int, int, int, int]]:
        candidates: list[tuple[int, tuple[int, int, int, int]]] = []

        def visit(cur, depth: int):
            if cur is None or depth > 7:
                return
            role = _get(cur, "AXRole")
            val = str(_get(cur, "AXValue") or "").strip()
            rect = self._element_rect(cur)
            if rect:
                _, _, w, h = rect
                if role == "AXTextArea" and (not content or val == content or content in val):
                    candidates.append((0, rect))
                elif self._is_visual_attachment_element(role, rect):
                    candidates.append((1, rect))
            for child in (_get(cur, "AXChildren") or []):
                visit(child, depth + 1)

        visit(row, 0)
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1][1], item[1][0]))
        return candidates[0][1]

    def _text_values_near_element(self, elem, max_depth: int = 3) -> list[str]:
        values: list[str] = []
        cur = elem
        for _ in range(5):
            if cur is None:
                break
            values.extend(self._element_text_values(cur, max_depth=max_depth))
            cur = _get(cur, "AXParent")
        return values

    def _element_text_values(self, elem, max_depth: int = 3) -> list[str]:
        values: list[str] = []

        def visit(cur, depth: int):
            if cur is None or depth > max_depth:
                return
            for attr in _AX_TEXT_ATTRS:
                val = _get(cur, attr)
                if val:
                    values.append(str(val).strip())
            for child in (_get(cur, "AXChildren") or []):
                visit(child, depth + 1)

        visit(elem, 0)
        return [v for v in values if v]

    def _clean_sender_text(self, val: str) -> str:
        val = " ".join(str(val or "").replace("\xa0", " ").strip().split())
        if not val:
            return ""
        val = re.split(r"\s*[＠@]\s*", val, maxsplit=1)[0].strip()
        return val

    def _static_text_values(self, elem, max_depth: int = 6) -> list[str]:
        values: list[str] = []

        def visit(cur, depth: int):
            if cur is None or depth > max_depth:
                return
            role = _get(cur, "AXRole")
            val = _get(cur, "AXValue")
            if role == "AXStaticText" and val:
                values.append(str(val).strip())
            for child in (_get(cur, "AXChildren") or []):
                visit(child, depth + 1)

        visit(elem, 0)
        return [v for v in values if v]

    def _is_sender_candidate(self, val: str, default_sender: str, ts: str, content: str) -> bool:
        val = val.strip()
        if not val:
            return False
        if val in {default_sender, ts, content}:
            return False
        if val in _IMG_PLACEHOLDERS:
            return False
        if val in {"单元格", "行", "列", "表格", "按钮", "文本", "滚动区域"}:
            return False
        if val.startswith("_NS:"):
            return False
        if re.fullmatch(r"[\d.]+", val):
            return False
        if val in {"未命名企业"} or ("企业" in val and len(val) > 2):
            return False
        if self._looks_like_timestamp(val):
            return False
        if len(val) > 40 or "\n" in val:
            return False
        return True

    def _looks_like_timestamp(self, val: str) -> bool:
        val = val.strip()
        if not val:
            return False
        patterns = [
            r"^\d{1,2}:\d{2}$",
            r"^(上午|下午)?\d{1,2}:\d{2}$",
            r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}",
            r"^(昨天|今天|星期[一二三四五六日天])",
        ]
        return any(re.match(pattern, val) for pattern in patterns)

    def _row_has_image(self, row, max_depth: int = 7) -> bool:
        """识别没有 AXTextArea 的纯图片消息行，恢复 [图片] 占位。"""
        stack = [(row, 0)]
        while stack:
            elem, depth = stack.pop()
            if elem is None or depth > max_depth:
                continue
            role = _get(elem, "AXRole")
            texts = [str(_get(elem, attr) or "") for attr in _AX_TEXT_ATTRS]
            normalized_texts = [" ".join(text.strip().split()) for text in texts if text]
            if any(any(ph in text for ph in _IMG_PLACEHOLDERS) for text in normalized_texts):
                return True
            if any(self._looks_like_image_attr_text(text) for text in normalized_texts):
                return True
            if role == "AXImage":
                rect = self._element_rect(elem)
                if rect:
                    _, _, w, h = rect
                    # 过滤头像等小图标，保留聊天图片缩略图。
                    if w >= 45 and h >= 45:
                        return True
            rect = self._element_rect(elem)
            if self._is_visual_attachment_element(role, rect):
                log.debug("识别到视觉附件元素: role=%s rect=%s", role, rect)
                return True
            for child in (_get(elem, "AXChildren") or []):
                stack.append((child, depth + 1))
        return False

    def _looks_like_image_attr_text(self, text: str) -> bool:
        text = text.strip().lower()
        if not text:
            return False
        image_words = {"图片", "照片", "图像", "动图", "image", "photo", "picture"}
        return any(word in text for word in image_words)

    def _is_visual_attachment_element(self, role: str, rect: Optional[tuple[int, int, int, int]]) -> bool:
        if not rect:
            return False
        _, _, w, h = rect
        if w < 60 or h < 60:
            return False
        if role in {"AXImage", "AXButton", "AXGroup", "AXUnknown"}:
            return True
        return False

    def _resolve_image_path(self, content: str, row, group_name: str) -> Optional[str]:
        if not self._is_image_message_content(content):
            return None

        log.info("识别到图片消息，开始查找缓存: %r", content)
        image_path = self._find_new_image()
        if not image_path:
            image_path = self._find_recent_image()

        if image_path:
            self._mark_image_path_used(image_path)
            log.info("图片消息已绑定本地图片: %s", image_path)
        else:
            log.warning("图片消息未找到缓存图片: %r", content)
        return image_path

    def _snapshot_images(self) -> dict[str, float]:
        """记录当前缓存目录里的图片文件及其修改时间。"""
        snapshot: dict[str, float] = {}
        for p in self._iter_image_candidates():
            try:
                snapshot[str(p)] = p.stat().st_mtime
            except OSError:
                continue
        log.debug("图片缓存快照: %d 个候选文件", len(snapshot))
        return snapshot

    def _collect_new_image_paths(
        self,
        old_snapshot: dict[str, float],
        new_snapshot: dict[str, float],
    ) -> list[str]:
        changed: list[Path] = []
        for path, mtime in new_snapshot.items():
            old_mtime = old_snapshot.get(path)
            if old_mtime is None or mtime > old_mtime:
                changed.append(Path(path))
        return self._dedupe_image_paths(changed)

    def _dedupe_image_paths(self, paths: list[Path]) -> list[str]:
        grouped: dict[str, Path] = {}
        for path in paths:
            key = self._image_group_key(path)
            current = grouped.get(key)
            if current is None or self._image_quality_score(path) > self._image_quality_score(current):
                grouped[key] = path
        selected = list(grouped.values())
        selected.sort(key=lambda p: self._safe_mtime(p))
        return [str(p) for p in selected]

    def _image_group_key(self, path: Path) -> str:
        tokens = [path.parent.name, path.name, path.stem]
        for token in tokens:
            match = re.search(r"([a-fA-F0-9]{16,64})", token)
            if match:
                return match.group(1).lower()
        return str(path)

    def _image_quality_score(self, path: Path) -> tuple[int, int, float]:
        text = str(path).lower()
        quality = 0
        if "_hd" in text or "/hd" in text:
            quality += 100
        if "compress" in text or "thumb" in text:
            quality -= 50
        return quality, self._safe_size(path), self._safe_mtime(path)

    def _safe_size(self, path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _safe_mtime(self, path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _mark_image_path_used(self, image_path: str):
        self._used_image_paths.add(image_path)
        self._img_snapshot[image_path] = time.time()

    def _find_new_image(self) -> Optional[str]:
        """对比快照，找到本轮 poll 中新出现或刚被写入的图片，返回路径。"""
        while self._pending_image_paths:
            image_path = self._pending_image_paths.pop(0)
            if image_path not in self._used_image_paths and Path(image_path).exists():
                log.info("使用待处理新增图片缓存: %s", image_path)
                return image_path

        best_path: Optional[str] = None
        best_mtime: float = 0.0
        scanned = 0
        changed: list[Path] = []
        for p in self._iter_image_candidates():
            scanned += 1
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if str(p) in self._used_image_paths:
                continue
            old_mtime = self._img_snapshot.get(str(p))
            # 文件是新增的，或者修改时间比快照更新（说明刚下载完）
            if old_mtime is None or mtime > old_mtime:
                changed.append(p)
        if changed:
            self._pending_image_paths.extend(self._dedupe_image_paths(changed))
            while self._pending_image_paths:
                image_path = self._pending_image_paths.pop(0)
                if image_path not in self._used_image_paths and Path(image_path).exists():
                    best_path = image_path
                    best_mtime = self._safe_mtime(Path(image_path))
                    break
        if best_path:
            log.info("检测到新图片缓存: %s", best_path)
        else:
            log.debug("未检测到新增缓存图片，扫描候选=%d", scanned)
        return best_path

    def _find_recent_image(self) -> Optional[str]:
        """未发现新增文件时，取最近一段时间修改过的图片缓存作为兜底。"""
        cutoff = self._poll_start_time - _RECENT_IMAGE_SECONDS
        best_path: Optional[str] = None
        best_mtime: float = 0.0
        scanned = 0
        for p in self._iter_image_candidates():
            scanned += 1
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if str(p) in self._used_image_paths:
                continue
            if mtime >= cutoff and mtime > best_mtime:
                best_mtime = mtime
                best_path = str(p)
        if best_path:
            age = max(0.0, time.time() - best_mtime)
            log.info("未发现新增图片，使用最近缓存图片: %s age=%.1fs scanned=%d",
                     best_path, age, scanned)
        else:
            log.debug("最近 %.0fs 内没有缓存图片，扫描候选=%d", _RECENT_IMAGE_SECONDS, scanned)
        return best_path

    def _iter_image_candidates(self):
        """遍历企业微信可能写入图片缓存的位置，支持无后缀图片文件。"""
        seen: set[str] = set()
        for root in _IMG_CACHE_DIRS:
            if not root.exists():
                continue
            try:
                iterator = root.rglob("*")
                for p in iterator:
                    key = str(p)
                    if key in seen:
                        continue
                    seen.add(key)
                    if self._looks_like_image_file(p):
                        yield p
            except OSError:
                continue

    def _looks_like_image_file(self, p: Path) -> bool:
        try:
            if not p.is_file():
                return False
            if p.stat().st_size < 256:
                return False
            if p.suffix.lower() in _IMG_SUFFIXES:
                return True
            with p.open("rb") as f:
                head = f.read(16)
            if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")):
                return True
            return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        except OSError:
            return False

    def _is_image_message_content(self, content: str) -> bool:
        content = " ".join(content.strip().split())
        if any(placeholder in content for placeholder in _IMG_PLACEHOLDERS):
            return True
        sender, body = self._split_sender_prefix(content)
        return bool(sender and body in _IMG_PLACEHOLDERS)

    def _split_sender_prefix(self, content: str) -> tuple[str, str]:
        match = re.match(r"^([^:：\n]{1,40})[:：]\s*(.+)$", content.strip(), flags=re.DOTALL)
        if not match:
            return "", ""
        return match.group(1).strip(), match.group(2).strip()

    def _element_rect(self, elem) -> Optional[tuple[int, int, int, int]]:
        pos_str = str(_get(elem, "AXPosition") or "")
        sz_str = str(_get(elem, "AXSize") or "")
        px = re.search(r"x:([\d.]+)", pos_str)
        py = re.search(r"y:([\d.]+)", pos_str)
        sw = re.search(r"w:([\d.]+)", sz_str)
        sh = re.search(r"h:([\d.]+)", sz_str)
        if not (px and py and sw and sh):
            return None
        return (
            int(float(px.group(1))),
            int(float(py.group(1))),
            int(float(sw.group(1))),
            int(float(sh.group(1))),
        )

    def _is_visible_chat_row(self, row) -> bool:
        """只处理当前聊天区域内可见的消息行，避免 AX 树里的旧缓存行被当成新消息。"""
        rect = self._element_rect(row)
        if not rect:
            return False
        x, y, w, h = rect
        chat_left = self._win_x + self._SIDEBAR_W + self._CONV_LIST_W
        chat_right = self._win_x + self._win_w
        chat_top = self._win_y + 50
        chat_bottom = self._win_y + self._win_h - self._INPUT_Y_FROM_BOTTOM - 40
        visible_w = min(x + w, chat_right) - max(x, chat_left)
        visible_h = min(y + h, chat_bottom) - max(y, chat_top)

        return (
            visible_w > 20
            and visible_h > 10
            and w > 20
            and h > 10
        )

    def _ancestor_with_role(self, elem, role_name: str, max_depth: int = 12):
        cur = elem
        for _ in range(max_depth):
            if cur is None:
                return None
            if _get(cur, "AXRole") == role_name:
                return cur
            cur = _get(cur, "AXParent")
        return None
