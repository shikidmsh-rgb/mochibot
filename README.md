<div align="center">

<img src="docs/assets/mochibot.png" width="128" height="128" alt="MochiBot 三色团子" />

# MochiBot

**在微信或 Telegram 里长期陪伴你的 AI Agent**

[![GitHub Release](https://img.shields.io/github/v/release/shikidmsh-rgb/mochibot?label=release&color=cd6249)](https://github.com/shikidmsh-rgb/mochibot/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-386a93)](https://www.python.org/downloads/)
[![CI](https://github.com/shikidmsh-rgb/mochibot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shikidmsh-rgb/mochibot/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-66813c)](LICENSE)

[**下载正式版**](https://github.com/shikidmsh-rgb/mochibot/releases/latest) · [快速开始](#快速开始) · [使用指南](docs/getting-started.md) · [架构设计](docs/architecture.md) · [更新日志](CHANGELOG.md)

</div>

MochiBot 是一款开源、自托管的一对一 AI 陪伴应用。只要电脑或服务器保持运行并联网，Mochi 就能 **7×24 小时在线**。你可以和 ta 聊日常、记饮食、跟进健身计划，甚至直接在聊天里让 ta 开发新工具。Mochi 有自己的作息，会主动找你聊起上次没说完的事，也会在夜间回顾日记和对话，**自主维护长期记忆**。你可以在中文管理后台设定 ta 的性格、调整作息。**即使更换模型，你们的聊天记录、日记和记忆也会保留。**

<p align="center">
  <a href="docs/getting-started.md"><img src="docs/assets/admin-home.png" width="860" alt="MochiBot 中文管理后台，可配置模型、连接微信、调整作息和自由活动次数" /></a>
</p>

## 产品与技术设计

### Agent First · 统一人格与自主决策

聊天、自由活动、睡前回顾和夜间整理都由[同一个主模型（Main）](mochi/main_runtime.py)负责，共用[人格设定](mochi/prompts/system_chat/agent.md)与核心记忆。Mochi 决定做什么、说什么，什么时候保持安静。框架负责调度、权限和消息投递，辅助模型（Lite）在后台处理分类、摘要和记忆提取。

### Heartbeat · 主动陪伴

| 机制 | 如何运行 |
| --- | --- |
| [Free Time](docs/architecture.md#free-time-flow) | 在清醒时段随机安排自由活动。Mochi 可以来找你、查资料、写文档，也可以什么都不做。你设定的是每天的活动机会。 |
| [Self Reminder](docs/architecture.md#self-reminder-flow) | Mochi 可以提醒明天的自己「问问新来的猫第一晚睡在哪儿」。如果半夜你就说了它霸占了枕头，ta 到时可以决定不再问。 |
| [定时通知](mochi/skills/reminder/SKILL.md) | 你指定时间和内容，到点直接发送。支持一次性或重复提醒，发送时无需调用模型。 |

### Memory · 分层长期记忆

- **[Core](mochi/skills/memory/SKILL.md)** 记录性格、关系和长期偏好，每轮都能看到。你和 Mochi 都可以修改，支持局部编辑、版本校验和快照。
- **[近期对话](mochi/conversation_summary.py)** 保留最近的完整轮次，更早的内容逐批进入滚动摘要。原始对话仍可搜索。
- **[长期记忆](mochi/memory_extraction.py)** 保留事实与经历的来源消息，支持文本检索和可选的向量召回。
- **日记与关系图** 分别记录 Mochi 眼中的一天，以及你生活里的人、宠物、地点和彼此的关系。

### Dream · 记忆的自主维护

搬家前通勤一个半小时，现在走路十分钟就到公司。两句话都是真的，区别在于哪一句还适用于今天。

[Dream](docs/dream.md) 每日检查、按需启动。Mochi 对照日记、相关的新旧记忆和你的原话，根据证据[修正、合并或归档记忆](mochi/memory_curation.py)，也能更新 Core 和关系图。你来聊天时，对话优先。系统会[保存进度](mochi/dream_store.py)，下次接着整理。

### Personal Workspace · 在聊天中开发新工具

你可以直接告诉 Mochi「帮我做个浇花记录，以后我说龟背竹浇了就记一笔，按最久没浇的排在前面」。

在[个人工作区](docs/extensions.md)里，Mochi 能维护 Markdown 文档，把常用方法写成 Skill，或在同一段对话中编写、试跑、修改并启用 Python 扩展。个人扩展与官方源码分开保存，保留草稿、当前版和上一版。

> [!IMPORTANT]
> 个人开发默认开启。Python 扩展直接在运行 Mochi 的机器上执行，没有沙箱隔离。可在后台「设置 → 高级」关闭开发，已安装的工具仍可使用。

### Agent Harness · 工具调度与执行可靠性

- **[对话续接](docs/architecture.md#main-conversation-flow)**　你在 Mochi 忙到一半时改了主意，Main 能看到此前的输入、工具结果和消息送达记录，再决定如何继续。工具执行和回复送达分别记录。
- **[自适应工具加载](docs/architecture.md#tool-availability-boundary)**　框架根据过去多天的成功调用记录，在上下文预算内优先让常用工具常驻。Main 也能通过 `request_tools` 主动加载其他可用工具。
- **[调用校验](mochi/tool_availability.py)**　模型看到的工具定义与执行时的权限检查共用同一份清单。框架拒绝截断、参数不合法或越权的调用，后台可查看[执行记录](docs/architecture.md#human-only-runtime-evidence)。

### 模型与平台兼容性

| 接入 | 支持范围 |
| --- | --- |
| 模型 | OpenAI（API Key 或 ChatGPT Plus/Pro 订阅登录）、Claude、DeepSeek、Gemini 及 OpenAI 兼容服务。Main 和 Lite 可以选用相同或不同的模型 |
| [原生协议](mochi/llm.py) | Chat Completions、Responses、Anthropic Messages、Gemini generateContent。按协议处理工具调用、推理上下文与缓存选项 |
| 聊天 | 微信或 Telegram，单实例绑定一位主人、启用一个平台。支持看图、生图、微信文件读取和 Telegram 表情包 |
| 聊天搬家 | 从 ChatGPT 导出记录生成 Core 和长期记忆草稿，由你确认后导入 |

## 快速开始

准备一台电脑或服务器、[Python 3.11+](https://www.python.org/downloads/) 和自己的模型 API Key。安装和日常配置无需写代码。

1. 下载[最新正式版](https://github.com/shikidmsh-rgb/mochibot/releases/latest)中的 **Source code (zip)** 并解压。想在聊天里让 Mochi 自助更新，请改用 [Git 安装](docs/getting-started.md#下载)。
2. Windows 双击 `setup.bat`，macOS / Linux 在项目目录运行 `bash setup.sh`。脚本会创建环境并安装依赖。
3. 打开[本机管理后台](http://127.0.0.1:8080)，添加模型，为 **Main** 和 **Lite** 分配模型。初次体验可以选同一个。
4. 微信扫码登录，或填写 Telegram Bot Token。保存偏好并启动 Mochi。**请你本人先发一条普通文字消息**，第一位符合条件的发信人会绑定为主人。

在后台「记忆」里编辑 Core，写下怎么称呼彼此、希望 Mochi 怎样陪你。模型服务商可能按量收费，主动活动和记忆整理也会使用模型。发送 `/cost` 可以查看 Token 用量。

[服务器部署](docs/getting-started.md#7-服务器部署) · [备份与迁移](docs/getting-started.md#5-启停与备份) · [版本更新](docs/getting-started.md#6-更新) · [常见问题](docs/getting-started.md#常见问题)

<details>
<summary><strong>日常功能与聊天命令</strong></summary>

| 能力 | 支持范围 |
| --- | --- |
| 习惯、待办与提醒 | 习惯打卡和进度统计，管理一次性待办，设置、修改或取消一次性和重复提醒 |
| 饮食 | 记录饮食、估算热量和营养、查看每日摄入汇总 |
| 搜索 | 查询天气、联网搜索，翻找以前的对话、记忆和日记 |
| 看图与生图 | 微信和 Telegram 均可看图，单张 5 MB 以内，需要模型支持。普通聊天中可生成并发送图片，需单独配置生图服务 |
| 文件与表情包 | 微信可读文本、代码、CSV、PDF 和 Word（`.docx`），单文件 20 MB 以内，最多提取前 20,000 字，不支持扫描件 OCR。Telegram 可学习和发送表情包 |

除 `/help` 外，以下命令仅对已绑定的主人生效。

| 命令 | 说明 |
| --- | --- |
| `/help` | 查看命令帮助 |
| `/heartbeat` | 查看主动陪伴运行状态 |
| `/cost` | 查看今日、本月 Token 总量及各模型明细，实际费用以服务商账单为准 |
| `/core` | 查看 Core |
| `/diary` | 查看今日日记 |
| `/skilloff` | 暂时进入轻量闲聊模式 |
| `/skillon` | 恢复完整能力 |
| `/reset` | 清空后续对话可见的短期上下文，保留数据库和长期记忆 |
| `/restart` | 重启 MochiBot |

</details>

<details>
<summary><strong>模型协议、兼容接口与缓存</strong></summary>

添加模型时，按服务商文档选择 **Chat Completions、Responses、Claude 原生 Messages 或 Gemini 原生 generateContent**。预设会填写推荐值，模型名按接口提供方填写。同一协议下换型号无需改源码。

Responses 和 Claude 适用的缓存与工具复用优化默认开启。兼容服务不支持某项扩展时，可在模型的高级兼容选项中单独关闭。明确关闭的选项会保留，也可以恢复默认优化。

连通测试只验证所选接口。工具调用、看图和缓存命中情况还需按实际使用确认。

</details>

<details>
<summary><strong>数据、备份与更新</strong></summary>

MochiBot 由你自己托管。聊天、记忆、日记和个人扩展保存在运行设备上。使用外部服务时，相关聊天内容、图片、文件文字和搜索词会发给你选用的模型或搜索服务，不经过 MochiBot 官方服务器。

**备份时先退出 MochiBot，复制整个 `data/` 目录和 `.env` 文件。** 别漏掉隐藏文件 `data/.secret_key`，数据库里加密保存的凭据要靠它解密。不要公开分享备份。

- 模型 Key、技能凭据和未完成聊天的平台引用会加密保存。密钥和数据库放在同一目录，拿到完整备份的人也能解密这些数据。
- 本地新安装无需设置 `ADMIN_TOKEN`。从旧版升级时请保留原来的 `ADMIN_TOKEN`，直到首次启动完成密钥迁移。迁移后它只用于可选的远程后台认证。
- 管理后台默认仅监听本机。远程访问、服务器部署和手动更新见[使用指南](docs/getting-started.md)。
- 通过 Git 安装正式版并使用启动脚本运行时，可以直接在聊天里让 Mochi 检查和安装官方正式版。更新保留 `.env`、`data/` 和个人扩展。

</details>

<details>
<summary><strong>开发与测试</strong></summary>

[运行架构](docs/architecture.md) · [内置 Skill 开发规范](docs/SKILL_SPEC.md) · [示例模板](docs/skill_template/) · [环境变量示例](.env.example)

本地开发可使用 [main 分支](https://github.com/shikidmsh-rgb/mochibot/tree/main)。在项目虚拟环境中运行以下命令即可测试。

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

</details>

## 社区与许可

欢迎在 [Issues](https://github.com/shikidmsh-rgb/mochibot/issues) 反馈问题、分享用法，也可以在小红书找「两仪七月」。MochiBot 采用 [MIT 许可证](LICENSE)。

[![已收录于人机恋开源项目大全](https://raw.githubusercontent.com/DasterProkio/awesome-ai-companion/main/assets/featured-in-awesome-ai-companion-zh-CN.png)](https://github.com/DasterProkio/awesome-ai-companion/blob/main/README.zh-CN.md)
