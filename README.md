<div align="center">

<img src="docs/assets/mochibot.png" width="128" height="128" alt="MochiBot 三色团子" />

# MochiBot

**一只住进微信或 Telegram、长期陪伴你的开源 AI Agent**

[![GitHub Release](https://img.shields.io/github/v/release/shikidmsh-rgb/mochibot?label=release&color=cd6249)](https://github.com/shikidmsh-rgb/mochibot/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-386a93)](https://www.python.org/downloads/)
[![CI](https://github.com/shikidmsh-rgb/mochibot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shikidmsh-rgb/mochibot/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-66813c)](LICENSE)

[**下载正式版**](https://github.com/shikidmsh-rgb/mochibot/releases/latest) · [快速开始](#快速开始) · [使用指南](docs/getting-started.md) · [架构设计](docs/architecture.md) · [更新日志](CHANGELOG.md)

</div>

MochiBot 是一款开源、自托管的一对一 AI 陪伴应用。把它跑在自己的电脑或云服务器上，只要设备保持运行并联网，Mochi 就能 **7×24 小时在微信或 Telegram 里在线**——不用写代码，支持直接用 **ChatGPT Plus / Pro 订阅账号登录**，也支持接入 Claude、DeepSeek、Gemini 等任意模型。**即使更换模型，你们的聊天记录、日记和长期记忆也会完整留着。**

<p align="center">
  <a href="docs/getting-started.md"><img src="docs/assets/admin-home.png" width="860" alt="MochiBot 中文管理后台，可登录 ChatGPT 订阅或配置模型 API、连接微信、调整作息与自由活动" /></a>
</p>

## 它和普通聊天窗口有什么不一样？

- **不用折腾 API Key，也能直接开聊**：内置中文管理后台，支持官方 **Sign in with ChatGPT** 直接复用你的 ChatGPT Plus / Pro 订阅额度；同时也完整支持 OpenAI、Claude、DeepSeek、Gemini 及任意兼容接口。
- **记得你随口提过的小事，而且会主动来找你**：Mochi 有自己的作息和自由活动时间，不只是“你问一句才答一句”的工具框。
- **越陪越懂你，还会自己整理记忆**：除了日常闲聊、记饮食、管待办和习惯打卡，ta 每天会写日记，在夜里做「梦（Dream）」回顾对话、修正过时的记忆。
- **能在聊天里长出新本领**：直接用自然语言让 Mochi 整理资料、写指南，甚至为你现写并启用一个 Python 小工具。

### 本来只是想让 ta 监督一下跑步

比如头一天打卡，你顺嘴跟 Mochi 聊了两句：

> **你**　今天三公里，帮我记一下<br>
> **你**　还有，我在桥头碰到一只金毛，出来遛弯还得自己叼着饭盆哈哈哈哈<br>
> **Mochi**　叫什么呀<br>
> **你**　没好意思问<br>
> **Mochi**　那咱俩先偷偷叫他饭盆吧

过几天傍晚，你跑完步还没顾上打卡，倒是 ta 先发来了消息：

> **Mochi**　今天见到饭盆没？<br>
> **你**　啊啊啊我正要跟你说！！<br>
> **你**　他今天隔老远就认出我了，跑过来找我的时候盆都掉了

---

## 快速开始

准备一台电脑或服务器、[Python 3.11+](https://www.python.org/downloads/)，以及 **ChatGPT Plus / Pro 订阅账号**（或任意模型的 API Key）。全程通过中文后台完成，无需写代码。

1. 下载[最新正式版](https://github.com/shikidmsh-rgb/mochibot/releases/latest)中的 **Source code (zip)** 并解压。想以后在聊天里让 Mochi 自助更新，推荐改用 [Git 安装](docs/getting-started.md#下载)。
2. Windows 双击 `setup.bat`；macOS / Linux 在项目目录运行 `bash setup.sh`（自动创建环境并安装依赖）。
3. 打开[本机管理后台](http://127.0.0.1:8080) → 进入「模型」：
   - **有 ChatGPT Plus / Pro 订阅**：在「ChatGPT 订阅账号」卡片点击登录，授权后直接从列表选模型加入；
   - **用 API Key**：点「添加模型」，支持 OpenAI、Claude、DeepSeek、Gemini 及兼容中转。
   - 为 **Main** 和 **Lite** 分配模型（初次体验选同一个就行）。
4. 进入「设置」：微信扫码登录，或填写 Telegram Bot Token（二选一），保存偏好并启动 Mochi。**请你本人先发一条普通文字消息**，第一位发信人会绑定为主人。

> [!TIP]
> **刚养 Mochi，建议先看看 Core：** 在后台「记忆」页里有一份每次对话都会读到的 **Core**，可以写下你们怎么称呼彼此、ta 的性格，以及你希望 ta 怎么陪你。如果你在 ChatGPT 已经聊了很久，也可以直接用「**聊天搬家**」导入导出的聊天记录，自动生成 Core 和长期记忆草稿，确认后再导入。

> **关于费用：** MochiBot 本身开源免费。使用 ChatGPT 订阅账号时消耗个人订阅额度；使用 API Key 时由模型服务商按量计费。主动陪伴和夜间整理也会调用模型，随时在聊天里发 `/cost` 查看 Token 用量。

[完整使用指南](docs/getting-started.md) · [服务器部署](docs/getting-started.md#7-服务器部署) · [备份与迁移](docs/getting-started.md#5-启停与备份) · [版本更新](docs/getting-started.md#6-更新) · [常见问题](docs/getting-started.md#常见问题)

---

## 核心体验与设计

### Heartbeat · 有分寸的主动陪伴

| 机制 | 如何运行 |
| --- | --- |
| [Free Time](docs/architecture.md#free-time-flow) | 在你设置的清醒时段里随机安排自由活动。Mochi 可以来找你聊聊、查点资料、写日记，也可以决定安静不打扰。 |
| [Self Reminder](docs/architecture.md#self-reminder-flow) | Mochi 会给自己留小便签，比如明天「问问新来的猫第一晚睡在哪儿」；如果半夜你已经主动说了，到点 ta 会自己决定不再重复问。 |
| [定时通知](mochi/skills/reminder/SKILL.md) | 你指定时间和内容，到点准时送达。支持一次性或重复提醒，触发时无需消耗模型。 |

### Memory & Dream · 会长大的分层记忆

搬家前通勤一个半小时，现在走路十分钟就到公司——两句话都是真的，区别在于哪一句还适用于今天。

- **[Core](mochi/skills/memory/SKILL.md)**：性格、关系和长期偏好，每轮都可见；你和 Mochi 都能修改，支持局部原子编辑、版本校验与快照。
- **[近期对话](mochi/conversation_summary.py) & [长期记忆](mochi/memory_extraction.py)**：保留最近完整轮次，更早内容进入滚动摘要；重要事实和经历保留来源原话，支持文本检索与可选向量召回。
- **日记与关系图**：分别记录 Mochi 眼中的一天，以及你生活里的人、宠物、地点与关系。
- **[Dream 夜间整理](docs/dream.md)**：每日检查、按需启动。Mochi 对照日记、新旧记忆和你的原话，根据证据[修正、合并或归档过时记忆](mochi/memory_curation.py)，也能更新 Core 和关系图；你来聊天时对话优先，整理进度自动[断点续接](mochi/dream_store.py)。

### Personal Workspace · 在聊天里开发新工具

你可以直接对 Mochi 说：「帮我做个浇花记录，以后我说龟背竹浇了就记一笔，按最久没浇的排在前面。」

在[个人工作区](docs/extensions.md)里，Mochi 能维护 Markdown 笔记和片单、把常用流程沉淀为 Skill，甚至在同一段对话中编写、试跑、排错并启用 Python 扩展。个人扩展与官方源码分开保存，自带草稿、当前版和上一版回滚。

> [!IMPORTANT]
> 个人开发默认开启。Python 扩展会直接在运行 Mochi 的机器上执行，**没有沙箱隔离**。如果只想安心聊天，可以在后台「设置 → 高级」关闭个人开发，已安装的工具仍可正常使用。

---

## 技术架构与模型兼容性

如果你是开发者，或想了解 MochiBot 在 Agent 工程上的取舍：

- **Agent First · 统一人格**：聊天、自由活动、睡前回顾与 Dream 整理全部由[同一个主模型（Main）](mochi/main_runtime.py)驱动，共用[人格设定](mochi/prompts/system_chat/agent.md)与 Core。语义判断交给 Main，框架只负责调度、权限、校验与送达；辅助模型（Lite）负责后台分类、摘要与提取。
- **Agent Harness · 可靠执行**：支持[中途打断与对话续接](docs/architecture.md#main-conversation-flow)、按调用频次[自适应常驻工具 + `request_tools` 按需加载](docs/architecture.md#tool-availability-boundary)，以及模型可见清单与执行权限[同源强校验](mochi/tool_availability.py)；后台提供只读[运行轨迹与 Token 分布诊断](docs/architecture.md#human-only-runtime-evidence)。

| 维度 | 支持范围 |
| --- | --- |
| **模型接入** | OpenAI（**API Key** 或 **ChatGPT Plus / Pro 订阅直连**）、Claude、DeepSeek、Gemini 及任意 HTTPS OpenAI 兼容服务；Main / Lite 可混搭 |
| **[原生协议](mochi/llm.py)** | OpenAI Responses / Chat Completions、Anthropic Messages、Gemini 原生 `generateContent`；自动适配推理上下文、前缀缓存路由与动态工具复用（含 ChatGPT OAuth `session_id` 缓存与 `additional_tools`） |
| **聊天平台** | 微信或 Telegram（单实例单主人）；支持看图、生图、微信文档解析（PDF/Word/CSV/代码）与 Telegram 表情包 |
| **聊天搬家** | 支持从 ChatGPT 导出记录整理 Core 与长期记忆草稿，审阅后一键导入 |

---

<details>
<summary><strong>日常功能与聊天命令速查</strong></summary>

| 能力 | 你可以直接对 Mochi 说 |
| --- | --- |
| 习惯、待办与提醒 | 「今天跑了三公里帮我打卡」「周五下班前提醒我取快递」 |
| 饮食记录 | 「中午吃了碗牛肉面，今天大概摄入多少？」 |
| 检索与联网 | 「上次想住的那家民宿叫什么？」「帮我查下周末天气 / 有什么展」 |
| 看图与生图 | 微信 / Telegram 均支持发图（5 MB 内，需模型支持）；配置生图服务后可在聊天中直接画图发送 |
| 文档与表情包 | 微信可读文本、代码、CSV、PDF、`.docx`（20 MB 内，最多提取前 20,000 字，不含扫描件 OCR）；Telegram 可学习与发送表情包 |

除 `/help` 外，以下命令仅对已绑定的主人生效：

| 命令 | 说明 |
| --- | --- |
| `/help` | 查看命令帮助 |
| `/heartbeat` | 查看主动陪伴运行状态 |
| `/cost` | 查看今日、本月 Token 总量及各模型明细（费用以服务商账单为准） |
| `/core` / `/diary` | 查看 Core 或今日日记 |
| `/skilloff` / `/skillon` | 暂时切换为轻量闲聊，或恢复完整能力 |
| `/reset` | 清空短期对话上下文（保留历史库与长期记忆） |
| `/restart` | 重启 MochiBot |

</details>

<details>
<summary><strong>隐私、备份与自助更新</strong></summary>

- **数据完全自托管**：聊天记录、记忆、日记与个人扩展全部保存在你自己的设备上；对话、图片、文档文字和搜索词仅按需发给你选定的模型或搜索服务，不经过 MochiBot 官方服务器。
- **备份方法**：**先完整退出 MochiBot，再一起复制整个 `data/` 目录和 `.env` 文件**。切勿漏掉隐藏文件 `data/.secret_key`（用于解密本地加密保存的 API Key 与 OAuth 令牌），切勿公开分享备份。
- **认证与旧版升级**：本地新安装无需设置 `ADMIN_TOKEN`，管理后台默认仅监听本机。从 `v1.0.x` 旧版升级时请保留原 `ADMIN_TOKEN` 直至首次启动自动完成密钥迁移。
- **聊天自助更新**：通过 Git 安装正式版并使用启动脚本运行时，可以直接在聊天里让 Mochi 检查并安装官方新版本，自动保留 `.env`、`data/` 与个人扩展。

</details>

<details>
<summary><strong>本地开发与测试</strong></summary>

[运行架构](docs/architecture.md) · [内置 Skill 开发规范](docs/SKILL_SPEC.md) · [示例模板](docs/skill_template/) · [环境变量示例](.env.example)

本地开发请使用 [main 分支](https://github.com/shikidmsh-rgb/mochibot/tree/main)，在项目虚拟环境中运行：

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

</details>

---

## 社区与许可

欢迎使用、参考、魔改，也欢迎在 [Issues](https://github.com/shikidmsh-rgb/mochibot/issues) 反馈问题，或在小红书找「**两仪七月**」分享你家 Mochi 的日常。MochiBot 采用 [MIT 许可证](LICENSE)。

[![已收录于人机恋开源项目大全](https://raw.githubusercontent.com/DasterProkio/awesome-ai-companion/main/assets/featured-in-awesome-ai-companion-zh-CN.png)](https://github.com/DasterProkio/awesome-ai-companion/blob/main/README.zh-CN.md)
