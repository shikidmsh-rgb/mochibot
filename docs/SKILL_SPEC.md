# MochiBot Skill 开发规范

Skill 是自包含的功能模块。本文档涵盖创建一个 skill 所需的全部内容。

本文主要描述随官方源码发布的内置 Skill。Main 自己开发、独立保存的个人扩展请使用
[个人扩展规范](extensions.md)：放在 `data/extensions/` 下，不使用共享数据库或 Observer 等内部接口。
文档型技能仅需声明 `kind: document` 的 `SKILL.md`，正文自由组织，由共享读取器提供
`<name>_read` 工具；路由只加载入口，调用才返回当前激活版本的正文，支持分页。
Python 工具使用 `SKILL.md` 和 `handler.py`，使用注入的配置与独立数据目录。
新个人扩展使用 `mochi.mod_api.v1` 公开接口并声明 `mod_api: 1`；这些技术名称保持不变，旧格式与旧导入无需迁移。
个人开发默认开启，Main 从启动起就能发现此能力，无需单独授权；普通技能开关仍可关闭它。
Main 通过 `personal_workspace` 自主使用 `browse_workspace`、`edit_workspace`、`run_extension` 和
`activate_extension`，无需 Admin 或重启；新工具经 `request_tools` 进入后续 provider round，
可在同一轮对话继续使用。下文的源码目录和重启步骤面向内置 Skill。

## 快速开始

```bash
# 1. 复制模板
cp -r docs/skill_template/ mochi/skills/my_skill/

# 2. 编辑 SKILL.md（工具定义）和 handler.py（逻辑）

# 3. 重启 MochiBot — 日志中应看到：
#    INFO  Registered skill: my_skill (type=tool, tools=['my_tool'], triggers=['tool_call'])

# 4. 打开 Admin Portal → Skills 页面 — 你的 skill 会自动出现，
#    带有开关、配置项等，无需任何前端代码改动。
```

> **Admin Portal 自动集成**：框架启动时会扫描 `mochi/skills/` 下所有包含 `handler.py` + `SKILL.md` 的目录，自动注册。Admin Portal 的 Skills 页面从注册表动态渲染 —— **不需要为新 skill 写任何 UI 代码**。你在 SKILL.md 中声明的元数据（name、description、type、config 等）会直接反映到管理面板中。

## 目录结构

```
mochi/skills/my_skill/
├── __init__.py        # 空文件（Python 包必须）
├── SKILL.md           # 工具定义、元数据、能力上下文
├── handler.py         # Skill 子类，实现 execute() 方法
├── queries.py         # （可选）DB 查询 — 仅在需要持久化时添加
└── observer.py        # （可选）周期性数据采集的 Observer
```

## SKILL.md 参考

SKILL.md 是 skill 元数据和工具定义的**唯一真实来源（SSOT）**。

### Front-Matter 字段

```yaml
---
# 必填
name: my_skill                    # 唯一标识符
description: "技能功能描述 — pre-router 靠这个做分类，务必写清楚"

# 常用可选
type: tool                        # tool（默认）| automation | hybrid
multi_turn: false                 # true 表示 skill 可能需要多轮工具调用
locked: false                     # true = owner 不能在管理面板中禁用

# 日记状态排序
diary_status_order: 50            # 数字越小在 今日状態 面板中越靠上（默认 50）

# 配置（需要外部凭据/设置的 skill）
requires_config: [MY_API_KEY]     # 必需的环境变量或 DB 配置（简写）
# 也支持嵌套写法（等价）：
# requires:
#   env: [MY_API_KEY]
config:
  MY_API_KEY:
    type: str
    label: "服务 API Key"          # 可选显示名；省略使用 key
    default: ""
    secret: yes
    description: "API key for external service"

# 平台排除
exclude_transports: [wechat]      # 隐藏此 skill 的平台

# 子技能（暴露多组工具的 skill）
sub_skills:
  my_manage: "管理工具 — 删除、编辑"

# Observer（周期性数据采集）
sense:
  interval: 30                    # Observer 运行间隔（分钟）
---
```

### 工具定义格式

在 front-matter 之后，用 `## Tools` 区段定义工具：

```markdown
## Tools

### my_tool (routed)
工具功能描述。

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| action | string | yes | add / list / delete |
| item | string | | Item description (action=add) |
| item_id | integer | | Item ID (action=delete) |
```

**加载方式**（追加在工具名后）：
- `resident` — 每个适用轮次都可用
- `routed` — 只出现在 Lite pre-router 的候选中，被选中后进入该轮
- `on_demand` — 只通过 `request_tools` 请求

示例：`### manage_todo (routed)`、`### delete_memory (on_demand)`。
`request_tools` 只会加载已启用、配置完整、平台兼容且未被策略拒绝的工具，
并从下一次 provider round 才生效。工具 schema 与 dispatch 始终共享同一份
不可变轮次快照。
`skills` 中的具体工具名只加载该工具；Skill 名加载该技能的可请求工具，
准确名称通过 `skills` 或 `query` 都不调用模型；自然语言 `query` 由 Lite 从当前合格目录
选择零或一个具体工具，不连带加载同技能其他工具。选择后再次检查资格；选择失败明确报错，
不退回关键词匹配，也不冒充 `no_match`。混合请求中已准确点名加载的工具不因语义选择失败而撤销。
混合请求按工具去重，已加载工具单独回报，
不会因点名一个工具而顺带加载同组工具。共享 Capability Context 按技能提供一次。
请求参数只有 `skills` 和 `query`。成功解析的回执省略空的
`loaded`、`already_loaded`、`matches`、`unavailable`、`renamed`；
`no_match` 只在查询确实无匹配时返回 `true`。非空结果与不可用原因仍保留，
失败回执仍完整报告错误和执行状态。结构化工具结果使用紧凑 JSON，
只省略字符串之外的空格，不改正文或参数值。

`### my_tool (on_demand, adaptive)` 或 `### my_tool (routed, adaptive)` 显式允许框架
根据成功使用记录在 `on_demand`、`routed` 与 `resident` 之间调整；首次使用声明的层级。
文档型技能的读取工具默认 `routed, adaptive`。没有此标注的工具不参加自适应，
固定常驻工具不参与这个预算；自动常驻和 Main pin 的自适应常驻工具共享预算。
Nightly 统计最近 30 天不同普通聊天轮次的成功调用，达到 3 轮才提升；
路由层级至少保持 7 天，最近 30 天窗口内无成功使用才降回；新技能也适用此规则，
无需先存在满 30 天。最近 30 天达到 12 个成功普通聊天轮次、分布于至少 3 个本地日期，
可直接晋升 `resident`，首次晋升不额外等待冷却。自适应常驻最多 6 个工具，
工具定义与去重后的共享 Capability Context 合计约 3,000 个本地估算 token；
已常驻工具优先于新候选，预算满时保留为 `routed`。常驻至少 7 天且最近 30 天无成功
使用才退回 `routed`。已有的层级和统计不会因更新文档、重新激活或重启而重置。
Main 可主动 pin/reset eligible 工具的三个加载层级；pin 常驻也受同一预算限制，
超限明确拒绝，不替换已有 pin。不能借此绕过配置、平台、开发开关或本轮授权。
注册表区分声明合同、当前资格与有效加载层级；统计和管理不能导入未激活的扩展代码。

Main 统一通过 `manage_settings` 查看和修改配置。技能开关地址为
`skills.<name>.enabled`，字段地址为 `skills.<name>.config.<key>`；
`label` 提供显示名，`description` 提供含义。`secret` 决定脱敏和加密，
`requires_config` 只决定该字段是否必填。空字符串是字段值，`reset` 才清除
自定义覆盖；Admin 原有“留空保存清除”的界面由适配层转为 reset。

参数表中的真实参数名 `name` 不是表头。对象数组可写作
`array (items: object {name:string, calories:integer})`；每个对象必须包含声明字段，
不接受额外字段。数字不接受布尔值或非有限浮点数。

加载方式不是风险等级。会改变状态的工具应在自身契约中写清确定性结果、
可恢复性和回执；具体 deny rules 与 rate limits 由执行策略落实。

### Capability Context 区段

`## Capability Context` 是唯一会随当前工具注入 Main 的正文区段，渲染到 `agent.md` 的 `{{capability_context}}` 位置。它描述能力适用的事实、确定性效果和真实硬边界，让 Main 自己判断是否以及如何行动。尚未加载的按需技能只在 `{{requestable_tools}}` 中列出名称和工具名，其 Capability Context 随 `request_tools` 的加载结果返回。只写 Main 做判断需要的事实；工具回执已会报告的执行细节和 schema 里已有的参数说明不必重复。`Usage Rules`、`Behavior Rules` 等命令式区段不会进入 Main：

```markdown
## Capability Context

- add 会创建一条持久记录，并在结果中返回新 ID
- list 只读取现有记录，不改变状态
- delete 会移动记录到可恢复的回收站
```

### 平台兼容性（`exclude_transports`）

MochiBot 支持多个消息平台（transport）。部分 skill 可能只在特定平台上才有意义，或因平台限制无法正常工作。用 `exclude_transports` 声明不兼容的平台：

```yaml
exclude_transports: [wechat]
```

**当前支持的 transport 值**：`telegram`、`wechat`

**框架行为**：被排除平台上，该 skill 的工具：
- 不出现在 LLM 工具列表中（`get_tools()` 过滤）
- 不出现在可加载工具清单中（`build_catalog()` 过滤）
- 即使被直接调用也会被拒绝（`dispatch()` 返回 "not available on this platform"）

**实际示例** — `sticker` skill 排除 wechat：
```yaml
# mochi/skills/sticker/SKILL.md
exclude_transports: [wechat]
```
原因：sticker 使用 Telegram 的 `file_id` 机制存储和发送贴纸，这个机制在 WeChat 上不存在。

**注意事项**：
- 大多数 skill 不需要此字段 — 默认在所有平台可用
- 只在技术上确实不兼容时才排除，不要仅因为"没测过"就排除
- 可排除多个平台：`exclude_transports: [wechat, telegram]`

## Handler 类

在 `handler.py` 中创建 `Skill` 子类：

```python
"""My skill handler — execute logic only. Tool defs in SKILL.md."""

from mochi.skills.base import Skill, SkillContext, SkillResult


class MySkill(Skill):

    async def execute(self, context: SkillContext) -> SkillResult:
        args = context.args
        action = args.get("action")
        uid = context.user_id

        if action == "add":
            # ... your logic ...
            return SkillResult(output="Added successfully.")

        elif action == "list":
            # ... your logic ...
            return SkillResult(output="Here are your items.")

        return SkillResult(output=f"Unknown action: {action}", success=False)
```

### SkillContext

框架传入 `SkillContext` 到 `execute()`：

| 属性 | 类型 | 说明 |
|------|------|------|
| `trigger` | str | 触发方式（`"tool_call"`、`"cron"` 等） |
| `user_id` | int | 触发 skill 的用户 |
| `channel_id` | int | 聊天频道 ID |
| `transport` | str | 平台标识（`"telegram"`、`"wechat"` 等） |
| `tool_name` | str | 被调用的工具名称 |
| `args` | dict | 传给工具的参数 |
| `actor` | str | 框架提供的调用身份，如 Main；不是模型自行声明的参数 |
| `owner_authorized` | bool | Transport 确认消息来自已绑定用户，不替代 Main 对请求语义的判断 |
| `source` | str | `chat`、`dream` 或 `runtime:<kind>`；脚本默认空值，不获得普通聊天权限 |
| `turn_id` | str | 框架生成的本轮标识，供查询排除当前消息、去重和事实统计 |
| `observation` | dict \| None | 框架显式提供的观察数据；普通 tool 类 skill 不用关心 |

### SkillResult

`execute()` 返回 `SkillResult`：

| 属性 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `output` | str | `""` | 返回给用户的文本 |
| `actions` | list[dict] | `[]` | heartbeat 风格的动作列表（如 `[{"type": "message", "content": "..."}]`），普通 skill 一般不用 |
| `success` | bool | `True` | 操作是否成功 |
| `document_snapshot` | str \| None | `None` | 内置 Core/Diary 工具已向 Main 展示的确切文档内容；框架在下一次模型调用前更新并发核对基线，不从回执文案猜测版本 |
| `exposed_memory_ids` | list[int] | `[]` | 搜索实际返回的 Memory IDs；仅下一次成功模型调用真正看到结果后计引用，同一轮去重 |
| `history_foldable` | bool | `False` | Skill 明确声明此次只读结果可在已结束轮次的历史中仅保留读取索引。执行时保存声明；只对成功、未改动、无未知副作用且详情完整保留并无需脱敏的结果生效。不改变当前工具结果，不能仅根据 `state_changed=False` 推定可折叠 |
| `after_delivery` | Callable \| None | `None` | 内部生命周期回调；只用于普通聊天最终回复全部送达后的更新交接，不随 provider 结果或自主投递 outbox 序列化 |

工具回执必须区分“准备完成”和“执行完成”。例如正式版更新先保存待交付请求，
最终文字和附件全部送达后才触发安装退出码；状态提示、部分送达、模型失败或
工具轮数耗尽的降级回复都不能启动更新。

### 可选方法

#### `init_schema(self, conn) -> None`

创建 skill 需要的 DB 表。启动时由框架传入 SQLite 连接调用。

```python
def init_schema(self, conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS my_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            content    TEXT    NOT NULL,
            created_at TEXT    NOT NULL
        );
    """)
    # 用 ensure_column() 做 schema 迁移：
    from mochi.db import ensure_column
    ensure_column(conn, "my_items", "priority", "INTEGER DEFAULT 0")
```

规则：
- 只用 `CREATE TABLE IF NOT EXISTS` — 禁止破坏性 DDL
- 只创建**本 skill** 的表 — 禁止跨 skill 外键
- 框架会在你的方法返回后自动 `conn.commit()`
- 用 `mochi.db` 中的 `ensure_column()` 添加列到已有表

#### `diary_status(self, user_id, today, now) -> list[str] | None`

为每日状态面板贡献行：

```python
def diary_status(self, user_id, today, now):
    items = get_my_items(user_id)
    if not items:
        return None
    return [f"- {item['content']} ({'done' if item['done'] else 'pending'})"
            for item in items]
```

> **自动刷新**：实现了 `diary_status()` 的 skill，写操作完成后框架会自动调用 `refresh_diary_status()` 重建今日状態面板（在 `Skill.run()` 里），不需要在 handler 里手动刷新。这保证了"用户说做完了 → AI 立刻看到最新状态"的体验。

#### `get_tools(self) -> list[dict]`

仅在需要动态工具定义时重写（极少）。默认情况下工具从 SKILL.md 解析。

## DB 查询 (`queries.py`)

如果 skill 需要持久化存储，把所有 DB 函数放在 `queries.py` 中：

```python
"""My skill — DB queries."""

from datetime import datetime
from mochi.db import _connect
from mochi.config import TZ


def create_item(user_id: int, content: str) -> int:
    """Add an item. Returns the new item id."""
    now = datetime.now(TZ).isoformat()
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO my_items (user_id, content, created_at) VALUES (?, ?, ?)",
        (user_id, content, now),
    )
    conn.commit()
    item_id = cur.lastrowid
    conn.close()
    return item_id


def get_items(user_id: int) -> list[dict]:
    """Get all items for a user."""
    conn = _connect()
    rows = conn.execute(
        "SELECT id, content, created_at FROM my_items WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]
```

在 handler 中导入：

```python
from mochi.skills.my_skill.queries import create_item, get_items
```

## Observer（可选）

Observer 让 heartbeat 能感知 skill 的状态。**大多数 skill 不需要 observer** — 只有当 heartbeat 的 Think 步骤需要知道你的 skill 数据时才添加。

### 什么时候需要？

| Skill 类型 | 例子 | 需要 observer? |
|------------|------|---------------|
| 被动工具型 — 用户调用才干活 | 翻译、搜索、笔记 | 不需要 |
| 有持续状态型 — heartbeat 应该知晓 | reminder、todo、健康数据 | 需要 |

**判断标准**：heartbeat 巡逻时需不需要看到这个 skill 的数据？不需要就别加。

### 文件结构

在 skill 目录下添加两个文件：

```
mochi/skills/my_skill/
├── observer.py        # Observer 子类
└── OBSERVATION.md     # 元数据（name、interval、fields）
```

并在 `SKILL.md` front-matter 中声明：

```yaml
sense:
  interval: 20    # Observer 运行间隔（分钟）
```

### observer.py 模板

```python
"""My Skill Observer — 一句话描述。"""

import logging
from mochi.observers.base import Observer

log = logging.getLogger(__name__)


class MySkillObserver(Observer):

    async def observe(self) -> dict:
        from mochi.config import OWNER_USER_ID
        from mochi.skills.my_skill.queries import some_query

        user_id = OWNER_USER_ID
        if not user_id:
            return {}

        # 查询数据，返回 flat dict。返回 {} 表示无数据可报告。
        data = some_query(user_id)
        return {"some_key": data}
```

### OBSERVATION.md 模板

```yaml
---
name: my_skill          # 必须与 SKILL.md 的 name 一致
interval: 20            # 采集间隔（分钟）
type: context           # source（外部 API）| context（内部 DB）
enabled: true
requires_config: []     # 需要的环境变量/DB 配置（无则留空）
skill_name: my_skill    # 关联到 skill toggle — 禁用 skill = 禁用此 observer
---

一句话描述。

## Fields
| Field | Type | Description |
|-------|------|-------------|
| some_key | int | 数据含义 |
```

### 关键规则

- **`name` 必须匹配**：`OBSERVATION.md` 的 `name` 字段是 observer registry 的 key，heartbeat 通过 `observation["observers"]["my_skill"]` 读取数据。名字不匹配 = 静默丢失数据。
- **`skill_name` 关联 toggle**：admin 禁用 skill 时，observer 也自动停止采集。
- **返回 `{}` 表示无数据**：空 dict 不会缓存，下次 tick 会重试。
- **observer 只读**：禁止发送消息、调用其他 skill、写入数据。纯数据采集。
- **`has_delta()` 可选重写**：默认 `prev != curr` 即触发 Think。如果你的数据变化不需要触发 Think（如天气），重写返回 `False`。

### 已有示例

| Observer | 位置 | 特点 |
|----------|------|------|
| weather | `mochi/skills/weather/observer.py` | 外部 API、`has_delta` 返回 False |
| reminder | `mochi/skills/reminder/observer.py` | 纯 DB 查询、默认 delta |
| todo | `mochi/skills/todo/observer.py` | 纯 DB 查询、自定义 `has_delta` |

## 配置系统

Skill 在 SKILL.md 中声明所需配置：

```yaml
requires_config: [MY_API_KEY]
config:
  MY_API_KEY:
    type: str
    default: ""
    secret: yes
    description: "API key for external service"
```

**解析优先链**（从高到低）：
1. 管理面板（DB `skill_config` 表）
2. 环境变量（`.env` 文件）
3. Schema 默认值

缺少必需配置的 skill 会被自动禁用（不出现在工具列表中）。

在 handler 中访问配置：

```python
value = self.get_config("MY_API_KEY")
```

## 测试

公开 pytest 保持精简的主流程确定性检查（当前已收集 19 条 case；历史基准为 10 条），
不为每个新 Skill 新增一套测试。新增永久 case 或测试文件需先取得项目维护者明确批准。
优先复用最接近的主流程，只验证实际写入、权限、数据完整性和真实执行状态，
不通过预设模型回复证明 Skill 好用，也不镜像外部 Provider 协议。

安装开发测试依赖：`pip install -r requirements-dev.txt`。
运行 `python -m pytest --collect-only -q` 核对总数；`python -m pytest -q` 运行公开测试（无需私人 `.env`、真实 API Key 或个人数据库）。
现有 fixture 隔离数据库和文件，不访问实例数据。模型语义和外部集成在
MochiBot Test 真实使用时验证；必要的一次性检查可放在 Git 忽略的
`.local-tests/`，显式执行，不作为常驻套件或旧测试归档。

## 提交前检查清单

- [ ] `SKILL.md` 包含 `name`、`description` 和工具定义
- [ ] `handler.py` 有 `Skill` 子类并实现了 `execute()`
- [ ] `__init__.py` 存在（可以为空）
- [ ] 如果用到 DB：`queries.py` 存在 + `init_schema()` 创建表
- [ ] 没有导入其他 skill（skill 之间完全隔离）
- [ ] 没有导入框架内部模块（heartbeat、ai_client 等） — 只能用 `mochi.skills.base`、`mochi.db`、`mochi.config`、`mochi.llm`
- [ ] 如果加了 observer：`observer.py` + `OBSERVATION.md` 存在，`SKILL.md` 有 `sense:` 字段，`OBSERVATION.md` 的 `name` 与 skill name 一致
- [ ] 代码全英文（变量名、函数名、注释、docstring）
- [ ] 与改动相关的现有主流程检查通过，未经批准不新增永久 test case
- [ ] Bot 启动成功：日志中看到 `Registered skill: my_skill`
- [ ] Admin Portal 验证：打开 Skills 页面，确认 skill 卡片正确显示（名称、描述、开关、配置项）
