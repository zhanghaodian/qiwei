"""
诊断脚本：打印企业微信 AX 树中当前聊天区的原始消息结构。

用法：
    python inspect_ax.py              # 打印所有可见会话及首个会话的消息
    python inspect_ax.py "群名"        # 指定要打开的会话
    python inspect_ax.py --list       # 只列出会话列表，不读消息
"""
from __future__ import annotations

import re
import subprocess
import sys
import time

from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCopyElementAtPosition,
    AXUIElementCreateApplication,
)

BUNDLE_ID = "com.tencent.WeWorkMac"

COMMON_ATTRS = [
    "AXRole", "AXRoleDescription", "AXTitle", "AXLabel", "AXDescription",
    "AXValue", "AXHelp", "AXIdentifier",
    "AXPosition", "AXSize",
    "AXEnabled", "AXFocused", "AXSelected",
]


def _get(elem, attr):
    err, val = AXUIElementCopyAttributeValue(elem, attr, None)
    return val if err == 0 else None


def _elem_at(ax_app, x: float, y: float):
    err, elem = AXUIElementCopyElementAtPosition(ax_app, x, y, None)
    return elem if err == 0 else None


def _pid_of_wework() -> int:
    result = subprocess.run(
        ["osascript", "-e",
         f'tell application "System Events" to get unix id of '
         f'(processes whose bundle identifier is "{BUNDLE_ID}")'],
        capture_output=True, text=True,
    )
    return int(result.stdout.strip())


def _activate(bundle_id: str):
    subprocess.run(
        ["osascript", "-e", f'tell application id "{bundle_id}" to activate'],
        capture_output=True,
    )
    time.sleep(0.5)


def _win_bounds(ax):
    for attr in ("AXMainWindow", "AXFocusedWindow"):
        win = _get(ax, attr)
        if win and _get(win, "AXRole") == "AXWindow":
            pos_str = str(_get(win, "AXPosition") or "")
            sz_str  = str(_get(win, "AXSize") or "")
            px = re.search(r"x:([\d.]+)", pos_str)
            py = re.search(r"y:([\d.]+)", pos_str)
            sw = re.search(r"w:([\d.]+)", sz_str)
            sh = re.search(r"h:([\d.]+)", sz_str)
            if px and py and sw and sh:
                return (float(px.group(1)), float(py.group(1)),
                        float(sw.group(1)), float(sh.group(1)))
    return (0, 0, 1440, 900)


def _find_table(ax, center_x, win_y, win_h, fracs=(0.4, 0.5, 0.35, 0.6)):
    for frac in fracs:
        y = win_y + win_h * frac
        elem = _elem_at(ax, center_x, y)
        if elem is None:
            continue
        cur = elem
        for _ in range(10):
            if _get(cur, "AXRole") == "AXTable":
                return cur
            parent = _get(cur, "AXParent")
            if parent is None:
                break
            cur = parent
    return None


def dump_elem(elem, indent=0, max_depth=4):
    """递归打印一个 AX 元素的所有常用属性及子树。"""
    pad = "  " * indent
    attrs = {}
    for attr in COMMON_ATTRS:
        val = _get(elem, attr)
        if val is not None:
            attrs[attr] = val

    # 打印当前节点
    role = attrs.get("AXRole", "?")
    val  = attrs.get("AXValue", "")
    title = attrs.get("AXTitle", "")
    extra = []
    if title:
        extra.append(f"title={title!r}")
    if val:
        preview = str(val)[:120]
        extra.append(f"value={preview!r}")
    for k in ("AXIdentifier", "AXDescription", "AXLabel"):
        v = attrs.get(k)
        if v:
            extra.append(f"{k}={v!r}")
    print(f"{pad}[{role}]  {', '.join(extra)}")

    if max_depth == 0:
        return

    children = _get(elem, "AXChildren") or []
    for child in children:
        dump_elem(child, indent + 1, max_depth - 1)


def list_conversations(ax, win_x, win_y, win_w, win_h) -> list[dict]:
    SIDEBAR_W, CONV_LIST_W = 60, 250
    list_x = win_x + SIDEBAR_W + CONV_LIST_W * 0.5
    table = _find_table(ax, list_x, win_y, win_h, (0.4, 0.5, 0.35, 0.6, 0.3))
    if table is None:
        print("[!] 找不到会话列表 AXTable")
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
        name     = _get(texts[0], "AXValue") or ""
        last_msg = _get(texts[1], "AXValue") or ""
        ts       = _get(texts[-1], "AXValue") or "" if len(texts) > 2 else ""

        pos_str = str(_get(row, "AXPosition") or "")
        sz_str  = str(_get(row, "AXSize") or "")
        rx = float((re.search(r"x:([\d.]+)", pos_str) or type('', (), {'group': lambda s, i: "0"})()).group(1))
        ry = float((re.search(r"y:([\d.]+)", pos_str) or type('', (), {'group': lambda s, i: "0"})()).group(1))
        rw = float((re.search(r"w:([\d.]+)", sz_str) or type('', (), {'group': lambda s, i: "250"})()).group(1))
        rh = float((re.search(r"h:([\d.]+)", sz_str) or type('', (), {'group': lambda s, i: "64"})()).group(1))

        results.append({"name": name, "last_msg": last_msg, "timestamp": ts,
                        "row_x": rx, "row_y": ry, "row_w": rw, "row_h": rh})
    return results


ALL_ATTRS = [
    "AXRole", "AXSubrole", "AXRoleDescription",
    "AXTitle", "AXLabel", "AXDescription", "AXHelp", "AXIdentifier",
    "AXValue", "AXValueDescription",
    "AXPlaceholderValue", "AXNumberOfCharacters",
    "AXPosition", "AXSize", "AXFrame",
    "AXEnabled", "AXFocused", "AXSelected", "AXHidden",
    "AXParent", "AXTopLevelUIElement", "AXWindow",
    "AXImage",
]


def _dump_raw(elem, indent="", prefix="", max_depth=5) -> dict:
    """递归打印 elem 的所有 AX 属性，返回简单 dict 供后续解析用。"""
    attrs = {}
    for attr in ALL_ATTRS:
        if attr in ("AXParent", "AXTopLevelUIElement", "AXWindow"):
            continue  # 跳过会导致循环的引用属性
        err, val = AXUIElementCopyAttributeValue(elem, attr, None)
        if err == 0 and val is not None:
            attrs[attr] = val

    role = str(attrs.get("AXRole", "?"))
    val  = str(attrs.get("AXValue", ""))
    line_parts = [f"{indent}{prefix} role={role!r}"]
    for k in ("AXSubrole", "AXTitle", "AXLabel", "AXDescription",
               "AXIdentifier", "AXValueDescription"):
        v = attrs.get(k)
        if v:
            line_parts.append(f"{k}={str(v)!r}")
    # AXValue 单独打印，可能很长
    if val:
        line_parts.append(f"AXValue={val[:300]!r}")
    else:
        line_parts.append("AXValue=(empty)")
    # 位置尺寸
    for k in ("AXPosition", "AXSize"):
        v = attrs.get(k)
        if v:
            line_parts.append(f"{k}={str(v)!r}")
    print("  ".join(line_parts))

    children = _get(elem, "AXChildren") or []
    if children and max_depth > 0:
        for ci, child in enumerate(children):
            _dump_raw(child, indent=indent + "  ", prefix=f"[{ci}]", max_depth=max_depth - 1)

    return {"AXRole": role, "AXValue": val}


def inspect_chat(ax, conv: dict, win_x, win_y, win_w, win_h):
    import pyautogui
    SIDEBAR_W, CONV_LIST_W = 60, 250

    print(f"\n{'='*60}")
    print(f"打开会话: {conv['name']}")
    print(f"{'='*60}")

    cx = conv["row_x"] + conv["row_w"] / 2
    cy = conv["row_y"] + conv["row_h"] / 2
    pyautogui.click(cx, cy)
    time.sleep(1.0)

    chat_x = win_x + SIDEBAR_W + CONV_LIST_W + (win_w - SIDEBAR_W - CONV_LIST_W) / 2
    table = _find_table(ax, chat_x, win_y, win_h, (0.4, 0.5, 0.6, 0.35, 0.65))

    if table is None:
        print("[!] 找不到聊天区 AXTable，用预览兜底")
        print(f"  会话列表预览文本: {conv['last_msg']!r}")
        return

    rows = _get(table, "AXChildren") or []
    msg_rows = [r for r in rows if _get(r, "AXRole") == "AXRow"]
    print(f"聊天区 AXTable 共 {len(msg_rows)} 行 AXRow\n")

    for i, row in enumerate(msg_rows):
        print(f"\n{'─'*50}")
        print(f"  ── 消息行 #{i} ──")
        print(f"{'─'*50}")

        cell = (_get(row, "AXChildren") or [None])[0]
        if not cell:
            print("  (无 AXCell)")
            continue

        children = _get(cell, "AXChildren") or []
        print(f"  cell 子元素数量: {len(children)}")

        # ── 完整原始 dump：递归打印所有 AX 属性，不过滤 ─────────────────
        print("  [RAW TREE]")
        raw_collected = []
        for j, child in enumerate(children):
            raw_attrs = _dump_raw(child, indent="    ", prefix=f"[{j}]")
            raw_collected.append(raw_attrs)

        # ── 解析逻辑：模拟 watcher._read_messages ────────────────────────
        ts = ""
        sender = conv["name"]
        content_parts = []

        for raw_attrs in raw_collected:
            role = raw_attrs.get("AXRole", "?")
            val  = raw_attrs.get("AXValue", "")
            if role == "AXStaticText":
                if not ts:
                    ts = val
                else:
                    sender = val
            elif role == "AXTextArea":
                content_parts.append(val)

        content = " ".join(content_parts)
        print(f"\n  >> 解析结果: group={conv['name']!r}  sender={sender!r}  timestamp={ts!r}")
        print(f"  >> content={content!r}")


def main():
    args = sys.argv[1:]
    only_list = "--list" in args
    target_group = next((a for a in args if not a.startswith("-")), None)

    print("正在连接企业微信...")
    try:
        pid = _pid_of_wework()
    except Exception as e:
        print(f"[错误] 无法获取企业微信 PID: {e}")
        sys.exit(1)

    ax = AXUIElementCreateApplication(pid)
    _activate(BUNDLE_ID)
    win_x, win_y, win_w, win_h = _win_bounds(ax)
    print(f"窗口: x={win_x:.0f} y={win_y:.0f} w={win_w:.0f} h={win_h:.0f}")

    convs = list_conversations(ax, win_x, win_y, win_w, win_h)
    print(f"\n会话列表（共 {len(convs)} 个）:")
    for i, c in enumerate(convs):
        print(f"  [{i}] {c['name']!r}  最新: {c['last_msg']!r}  时间: {c['timestamp']!r}")

    if only_list or not convs:
        return

    if target_group:
        targets = [c for c in convs if c["name"] == target_group]
        if not targets:
            print(f"\n[!] 找不到会话 {target_group!r}，将检查第一个会话")
            targets = convs[:1]
    else:
        targets = convs[:3]  # 默认检查前 3 个

    for conv in targets:
        inspect_chat(ax, conv, win_x, win_y, win_w, win_h)

    print("\n\n检查完成。")


if __name__ == "__main__":
    main()
