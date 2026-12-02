# AI 助手专用配置与排障说明书（`astrbot_plugin_smart_proactive`）

> 本文档面向正在协助用户安装、配置、调优或排查 **`主动消息（真人感，不机械）`** 插件的 AI 助手 / 智能体。通读本文件后，即可在不翻阅源码的情况下准确引导用户完成配置与问题定位。

---

## 0. 插件身份与安全边界

- **包名**：`astrbot_plugin_smart_proactive` ｜ **显示名**：`主动消息（真人感，不机械）` ｜ **版本**：`v0.1.0`
- **最低宿主要求**：AstrBot `>= 4.29.4`（使用零端口原生插件页，侧边栏入口为「**主动消息**」）。
- **适用范围**：首版专注**私聊**主动消息与对话约定回拨（自动永久屏蔽 `webchat` 临时网页调试会话）。
- **AI 协助时的硬性约束**：
  1. **绝不替用户擅自开启全部机器人或全量好友**：必须先向用户确认要开启的机器人账号（`enabled_platforms`）与私聊白名单好友（`private_allowlist`）。
  2. **绝不修改 AstrBot 宿主代码**：本插件完全通过官方扩展接口与零端口网页控制台工作，不污染主聊 `system_prompt`，所有本地数据均存放于插件专属数据目录 `StarTools.get_data_dir("astrbot_plugin_smart_proactive")`。
  3. **修改配置后必须保存**：控制台内所有改动（含顶部机器人开关、白名单勾选、好友胶囊拖拽排序、参数调整）均需点击右上角「**保存修改**」才生效；改乱了可点「**放弃修改**」一键撤销。

---

## 1. 新手 30 秒极速上手流程（仅需配置 2 项即可开跑）

插件其余 47 项配置均已提供开箱即用的默认值，新用户**只需完成前 2 步**即可运行：

1. **开启目标机器人账号（必填）**
   - 在 AstrBot 左侧边栏进入「**主动消息**」。
   - 在页面顶部账号切换条（如 `qq` / `qq2`）选中目标机器人，拨开旁边的「**开关**」（绿点 = 开启，灰点 = 关闭；新接入机器人默认关闭；关掉某账号时其白名单与单人设置会完整保留）。
2. **勾选私聊白名单好友（必填）**
   - 进入「**配置中心 → 白名单与基础**」，在已有私聊列表里一键勾选允许主动发消息的好友（或手动填入完整 UMO，格式 `<platform_id>:FriendMessage:<好友ID>`）。
   - 点击右上角「**保存修改**」生效。
3. **（可选推荐）一键 AI 精炼角色档案**
   - 不配也能用：留空时冷启动会自动透传该好友在 AstrBot 当前启用的人格。
   - 推荐在「**配置中心 → 角色与人设**」点一次「**一键 AI 精炼**」，将原人格中冗余的工具调用/防越狱规则洗掉，生成约 500 字（200～4000 字可控）的干净后台档案，省 Token 且语气更自然。
4. **验证验收**
   - 切回「**总览与雷达**」，点击「**试跑预览（不真发）**」检查 AI 判定理由与生成口吻；确认自然即可正式投入使用。
   - 注意：新加入白名单且从未聊过天的空白好友，需等**第一条真实聊天**后再启动日常主动计时。

---

## 2. 常用场景推荐配置预设

若用户提出具体使用偏好，可直接按以下预设引导修改（未提及项全部保持默认即可）：

### 预设 A：开箱即用平衡模式（默认配置，无需改动）
- `idle_minutes`: `45`（聊完安静 45 分钟后才考虑开口）
- `cooldown_min_minutes`: `180` / `cooldown_max_minutes`: `300`（3～5 小时随机窗口，不机械）
- `daily_max`: `4`（每日日常最多 4 次，约定回拨不占日常额度）
- `max_unanswered`: `3`（连续 3 次未回自动暂停，回复任意消息含图片/语音/表情包立刻清零）
- `quiet_hours`: `"23:30-07:30"`（夜间免打扰，约定默认三层精准穿透）
- `night_sleep_mute_enabled`: `true`（20:00 后道晚安自动静音到天亮，10 分钟 / 3 条轻收尾宽限）
- `commitment_enabled`: `true`（停顿 90 秒自动提取约定，距约定 ≤ 3 小时静音日常不抢戏）
- `delivery_mode`: `"plain"`（纯文字最稳），`segmentation_enabled`: `true`，`segment_max_bubbles`: `4`，`typing_delay_mode`: `"log"`，`interrupt_on_user_msg`: `true`

### 预设 B：高频贴心陪伴模式
- `idle_minutes`: `25`
- `cooldown_min_minutes`: `90`
- `cooldown_max_minutes`: `150`
- `daily_max`: `6`
- `segment_max_bubbles`: `3`

### 预设 C：极致省钱 / 省 Token 模式
- 在「角色与人设」点一次「**一键 AI 精炼**」，`persona_extract_target_chars`: `350`～`500`
- `history_turns`: `12`
- `extract_provider_id`: 单独选一个响应快、价格低且支持 JSON 输出的小模型
- `night_sleep_mute_enabled`: `true`（道晚安后零模型调用）
- `commitment_sync_debounce_seconds`: `120`

### 预设 D：严格睡眠免打扰模式（夜间绝不响铃）
- `quiet_hours`: `"23:00-08:00"`（按用户作息调整）
- `commitment_forbid_quiet_hours`: `true`（开启后，连明确钟点约定在免打扰期间也会一律顺延到天亮）

### 预设 E：表情包 / 第三方 TTS / AstrBot 自带语音联动
`delivery_mode` 为**三选一互斥**，切勿同时混开防刷屏或双语音：
- **纯文字（默认）**：`delivery_mode = "plain"`
- **配合第三方表情包 / CloneTTS / BreezeTTS 插件**：`delivery_mode = "decorating_hooks"`（多条短气泡仅最后一条触发装饰钩子，防止每句话配图刷屏）
- **使用 AstrBot 自带语音**：`delivery_mode = "builtin_tts"`，按需开关 `tts_always_send_text`（开启=发语音同时补发文字；关闭=仅发语音气泡）

---

## 3. 全量配置键速查（按模块）

> 注：两个系统自动维护的内部字段 `role_profile_source_id`、`role_profile_source_hash` 已设为隐藏，无需向用户展示或手动修改。

| 模块 | 键名 | 类型 | 默认值 | 范围/选项 | 作用简述 |
|---|---|---|---|---|---|
| 基础 | `enabled_platforms` | list | `[]` | 机器人平台 ID 列表 | 开启主动消息的机器人账号（默认全关） |
| 基础 | `private_allowlist` | list | `[]` | 私聊 UMO 列表 | 允许主动消息的私聊白名单（顺序即胶囊顺序） |
| 基础 | `timezone` | string | `"Asia/Shanghai"` | IANA 时区 | 免打扰、跨天配额与约定时间计算基准 |
| 基础 | `session_overrides` | text(JSON) | `"{}"` | JSON 对象 | 单好友独立覆写配置 |
| 基础 | `group_proactive_placeholder` | bool | `false` | 占位开关 | 群聊主动筹备占位，首版暂不生效 |
| 人设 | `role_profile_enabled` | bool | `true` | bool | 主动消息是否携带角色人设 |
| 人设 | `role_profile` | text | `""` | 文本 | 后台角色档案（留空则冷启动透传原人格） |
| 人设 | `persona_extract_target_chars` | int | `500` | `200~4000` | 一键 AI 精炼目标字数 |
| 人设 | `persona_extract_provider_id` | string | `""` | 模型 ID | 精炼人设专用模型（留空跟随主聊） |
| 人设 | `style_prompt` | text | `""` | 文本 | 额外说话习惯、称呼偏好或禁忌补充 |
| 节奏 | `idle_minutes` | int | `45` | `0~10080` | 双方最后发言后至少安静多少分钟 |
| 节奏 | `cooldown_min_minutes` | int | `180` | `1~43200` | 两次日常主动最短冷却分钟数 |
| 节奏 | `cooldown_max_minutes` | int | `300` | `0~43200` | 随机冷却上限（≤最短间隔则固定最短间隔） |
| 节奏 | `daily_max` | int | `4` | `1~24` | 每日日常主动上限（约定回拨不占用） |
| 节奏 | `max_unanswered` | int | `3` | `1~10` | 连续未回复上限（回复任意消息清零） |
| 节奏 | `quiet_hours` | string | `"23:30-07:30"` | `HH:MM-HH:MM` | 免打扰时段（支持跨午夜，留空不限制） |
| 节奏 | `dedup_days` | int | `30` | `0~365` | 近 N 天正文指纹去重防复读（0 关闭） |
| 晚安 | `night_sleep_mute_enabled` | bool | `true` | bool | 夜间道晚安后提前静音日常主动至天亮 |
| 晚安 | `night_sleep_start_hour` | int | `20` | `18~23` | 夜间晚安识别起始小时 |
| 晚安 | `night_sleep_grace_minutes` | int | `10` | `0~60` | 道晚安后收尾宽限分钟数 |
| 晚安 | `night_sleep_grace_max_msgs` | int | `3` | `0~10` | 宽限期内最多容忍的轻收尾/表情包条数 |
| 约定 | `commitment_enabled` | bool | `true` | bool | 开启对话约定自动提取与到期回拨 |
| 约定 | `commitment_sync_debounce_seconds` | int | `90` | `10~1800` | 聊完停顿多少秒触发增量扫描 |
| 约定 | `commitment_sync_max_wait_seconds` | int | `300` | `30~3600` | 连聊不间断时最多隔多少秒强制扫描 |
| 约定 | `commitment_hold_hours` | int | `3` | `0~72` | 距下条约定 ≤ N 小时静音日常主动 |
| 约定 | `commitment_max_horizon_hours` | int | `48` | `1~720` | 自动提取约定的最长未来时间范围 |
| 约定 | `commitment_forbid_quiet_hours` | bool | `false` | bool | 开启后免打扰时段禁止一切约定穿透 |
| 约定 | `suppress_future_task` | bool | `true` | bool | 已开启约定的私聊局部屏蔽内置 `future_task` |
| 输出 | `delivery_mode` | string | `"plain"` | `plain` / `decorating_hooks` / `builtin_tts` | 三选一互斥输出与语音方式 |
| 输出 | `tts_always_send_text` | bool | `true` | bool | `builtin_tts` 模式下是否同时补发文字 |
| 输出 | `write_history` | bool | `true` | bool | 主动消息用极简标记写回主聊历史 |
| 输出 | `history_turns` | int | `16` | `0~50` | 主动判定附带的最近对话条数 |
| 输出 | `segmentation_enabled` | bool | `true` | bool | 主动消息短句分段气泡（不影响正常聊天） |
| 输出 | `segment_max_bubbles` | int | `4` | `1~6` | 单次主动最多气泡条数 |
| 输出 | `typing_delay_mode` | string | `"log"` | `log` / `fixed` / `off` | 气泡间模拟打字停顿模式 |
| 输出 | `typing_delay_min` | float | `1.0` | `0.0~15.0` | 最短停顿秒数 |
| 输出 | `typing_delay_max` | float | `2.8` | `0.0~20.0` | 最长停顿秒数 |
| 输出 | `interrupt_on_user_msg` | bool | `true` | bool | 发气泡中途对方插话立刻刹停剩余气泡 |
| 模型 | `proactive_provider_id` | string | `""` | 模型 ID | 主动消息生成主模型（留空跟随主聊） |
| 模型 | `proactive_fallback_provider_id` | string | `""` | 模型 ID | 主动消息备用模型 |
| 模型 | `extract_provider_id` | string | `""` | 模型 ID | 约定提取主模型（留空跟随主动/主聊） |
| 模型 | `extract_fallback_provider_id` | string | `""` | 模型 ID | 约定提取备用模型 |
| 容错 | `llm_timeout_seconds` | int | `60` | `10~300` | 单次后台模型调用超时秒数 |
| 容错 | `auto_retries` | int | `1` | `0~3` | 仅生成失败时自动重试（已进入发送绝不重试） |
| 维护 | `message_retention_days` | int | `30` | `1~365` | 本地聊天流水自动保留天数 |
| 维护 | `usage_retention_days` | int | `30` | `0~365` | Token 与缓存统计保留天数（0 永久） |
| 指令 | `command_prefix` | string | `""` | ≤16 字 | 聊天指令可选防撞车前缀 |

---

## 4. 单好友独立覆写（`session_overrides`）格式示例

优先引导用户在网页「**配置中心**」点击顶部的具体好友胶囊进行可视化编辑；如需生成 JSON，**只写需要与全局不同的键**，未写项自动继承全局：

```json
{
  "qq:FriendMessage:10001": {
    "daily_max": 6,
    "cooldown_min_minutes": 120,
    "cooldown_max_minutes": 180,
    "quiet_hours": "00:30-08:30",
    "style_prompt": "语气更轻松活泼，喜欢分享美食和日常小事"
  },
  "qq:FriendMessage:10002": {
    "enabled": false
  }
}
```

- 单好友里设置 `"enabled": false` 可单独暂停该好友，不需移出白名单。

---

## 5. 快速排障决策树（AI 诊断速查）

### 5.1 为什么机器人一直没发主动消息？
直接让用户打开「**总览与雷达**」看该好友名旁的**状态胶囊**（或在私聊发 `/主动状态`）：
- `当前机器人开关未开启`（`platform_disabled`）：顶部对应机器人开关是灰点，拨开并点「保存修改」。
- `不在私聊白名单`（`disabled`）：在「配置中心 → 白名单与基础」勾选该好友并保存。
- `此好友已单独暂停`（`scope_paused`）：该好友被单聊覆写了暂停，或在私聊发 `/主动开关 开`。
- `平台已停 / 离线`（`platform_offline`）：该 QQ/平台适配器在 AstrBot 中未在线，先检查机器人连接。
- `免打扰时段`（`quiet_hours`）：当前处于免打扰时间，日常主动严格静默；明确钟点约定若带 `🌙` 仍会准点提醒。
- `夜间晚安静默至 HH:MM`（`sleep_muted`）：夜间互道晚安触发了提前静音；发一条正常新话题即可立刻解除。
- `距约定仅剩 X 分钟，日常主动暂避`（`commitment_hold`）：3 小时内有待履约约定，故意闭嘴避免抢戏。
- `空白会话，等待首条真实聊天`（`blank_session`）：新加白名单好友尚未发过真实消息，先正常聊一句即开始计时。
- `连续未回复已达上限`（`max_unanswered`）：对方连续多次未回复已自动刹车；对方回任意真实消息（含图片/表情包/语音）立刻清零。
- `今日日常次数已满`（`daily_max`）：当日日常配额已用完（次日重置）；对话约定回拨不受此限。
- 状态为 `正常监测中` 但还没到时间：看「下次日常窗口」和最近动态里的「已跳过」理由（AI 可能主动看眼色选择了暂不打扰）。

### 5.2 模型配置被删 / 失效后的自动行为
- 若用户在 AstrBot 供应商中删除了本插件配置过的某个模型，插件在首次触发后台模型调用时，会**一次性将全部槽位与单好友覆写中已失效的模型自动重置为默认（自动跟随当前主聊模型）并保存**，同时无缝继续本次任务；
- 并向 AstrBot `admins_id` 中的**一位管理员**发送 **1 条不进入对话上下文、不计入未回复的 QQ 系统提示**，之后不再重复提醒。

### 5.3 日志里显示发送失败，但「Token 与缓存统计」成功率却是 100%？
- 属于正常现象：「模型调用成功率」仅统计大模型接口响应是否成功；若大模型成功生成了内容，但在最后发往 QQ 时通道断开，发送日志会明确提示「QQ 聊天通道暂不可用（非大模型问题，请检查 QQ/NapCat 连接）」。

### 5.4 聊天指令清单与防撞车
- `/主动状态`：查看当前私聊运行状态、今日次数、连续未回与待履约约定数。
- `/约定列表`：查看当前私聊待履约约定与 `🌙` 免打扰穿透标记。
- `/主动开关 [开/关]`（仅管理员）：快速开启或暂停当前私聊主动消息。
- `/主动发送`（仅管理员）：立即触发一次主动消息。
- 若与其他插件指令冲突，在「配置中心 → 模型与维护」填写 `command_prefix`（如填 `智语`，指令变为 `/智语主动状态`）。

---

## 6. 零端口内置 Web API 摘要（前缀 `astrbot_plugin_smart_proactive/`）

- `GET/POST settings`：读取/保存全部配置、模型列表与多机器人状态
- `GET sessions`：拉取全部已有私聊会话（已自动过滤 `webchat`）
- `GET radar`：读取实时雷达、状态码与发送/闭嘴日志分页
- `POST proactive/trigger`：试跑预览（`dry_run: true` 不真发）或立即测试发送（`dry_run: false`）
- `GET commitments` / `POST commitments/manage` / `POST commitments/sync`：约定查询、增删改/切免打扰穿透/延期与手动扫描
- `GET personas` / `POST persona/raw` / `POST persona/extract`：读取原人格、噪音体检与一键 AI 精炼
- `GET usage/summary` / `POST usage/clear`：Token 消耗与缓存命中率统计及清理
