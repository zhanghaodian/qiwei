# 企业微信群聊自动回复

基于 macOS Accessibility API + DeepSeek LLM 实现的企业微信自动回复工具，无需企业管理员权限，无需抓包，直接读取本机企业微信 UI 树并模拟输入发送回复。

---

## 项目背景

企业微信官方 API 仅对企业管理员开放，个人无法接入。本项目利用 macOS 系统原生的无障碍（Accessibility）框架，像屏幕阅读器一样直接读取企业微信界面上的消息文本，并通过模拟键盘输入完成回复，全程不依赖抓包或逆向。

---

## 实现方案

```
企业微信 UI（AX 树）
        │
        ▼
   watcher.py          轮询会话列表 + 聊天区消息，提取新消息并去重
        │
        ▼
  processor.py         调用 DeepSeek LLM 判断是否需要回复并生成回复文本
        │
        ▼
   replier.py          剪贴板写入 → 点击输入框 → Cmd+V 粘贴 → 回车发送
```

**消息读取原理**：企业微信的会话列表和聊天区是标准 macOS 控件，暴露了 AX 无障碍接口。脚本通过 `AXUIElementCopyElementAtPosition` 定位控件，从 `AXTextArea` 节点中读出消息文本，不依赖截图或 OCR。

**消息写入原理**：将回复文本写入系统剪贴板（`pbcopy`），点击企业微信输入框后粘贴，避免了中文输入法兼容问题。

**LLM 决策**：每条新消息连同最近 N 轮对话历史一起发送给 DeepSeek，由模型返回结构化 JSON 决定是否回复及回复内容。

---

## 目录结构

```
qiwei/
├── .env                  # API Key（不提交到 Git）
├── .env.example          # Key 配置示例
├── config.yaml           # 监控群组、LLM 参数、回复策略
├── main.py               # 启动入口
├── requirements.txt      # Python 依赖
├── core/
│   ├── watcher.py        # 消息监听与读取
│   ├── processor.py      # LLM 决策与历史管理
│   └── replier.py        # 消息发送
└── utils/
    └── logger.py         # 统一日志
```

---

## 环境要求

- macOS（Apple Silicon / Intel 均可）
- 企业微信已登录
- Python 3.10+
- 系统设置 → 隐私与安全性 → **辅助功能** 中已授权终端（Terminal）

---

## 快速启动

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置 API Key

复制示例文件并填入你的 DeepSeek 和 Qwen/DashScope API Key：

```bash
cp .env.example .env
```

编辑 `.env`：

```
DEEPSEEK_API_KEY=your_api_key_here
DEEPSEEK_MODEL=deepseek-chat
DEEPSEEK_BASE_URL=https://api.deepseek.com

DASHSCOPE_API_KEY=your_dashscope_api_key_here
QWEN_VL_MODEL=qwen-vl-plus
QWEN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

### 3. 配置监控群组

编辑 `config.yaml`，填入要监控的会话名称（与企业微信里显示的名字完全一致）：

```yaml
watch_groups:
  - "产品讨论群"
  - "客户服务群"
```

留空 `[]` 表示监控所有会话。

### 4. 开启辅助功能授权

macOS 系统设置 → 隐私与安全性 → 辅助功能 → 添加并开启 **终端（Terminal）**。

### 5. 启动

```bash
python3 main.py
```

启动后企业微信会自动置于前台，脚本开始轮询。收到新消息时会在终端打印日志并自动回复。按 `Ctrl+C` 停止。

---

## 配置说明

### config.yaml 主要参数

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `watch_groups` | 监控的会话名列表，空列表监控全部 | `[]` |
| `poll_interval_seconds` | 轮询间隔（秒） | `3` |
| `llm.enabled` | 是否启用 LLM 回复 | `true` |
| `llm.system_prompt` | LLM 系统提示词，定义回复角色和风格 | 见文件 |
| `llm.max_history_turns` | 携带的历史轮数 | `5` |
| `llm.max_reply_chars` | 回复最大字符数 | `100` |
| `reply_policy.ignore_senders` | 忽略的发送人昵称（填自己的昵称防止自我触发） | `[]` |
| `reply_policy.cooldown_seconds_per_user` | 同一用户两次回复最小间隔（秒） | `3` |
| `reply_policy.dry_run` | 仅打印日志不实际发送 | `false` |

---

## 注意事项

- 本工具依赖 macOS 辅助功能权限，仅限本机运行，**不支持服务器部署**。
- 只能读取当前屏幕中已渲染的消息，不支持读取历史滚动记录。
- 图片、语音等非文本消息会显示为 `[图片]`、`[语音]` 等占位文本，LLM 将据此判断是否需要回复。
- 自动回复期间企业微信窗口会短暂置于前台，建议在不影响正常使用的时段运行。
- 请遵守企业微信使用规范，合理设置回复频率，避免因频繁发送触发风控。
