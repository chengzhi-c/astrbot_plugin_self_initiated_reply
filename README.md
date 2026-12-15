<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/banner-dark.jpg">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/banner-light.jpg">
    <img alt="业镜 · 主动回复" src="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/banner-light.jpg" width="100%">
  </picture>
</p>

<h1 align="center">业镜 · 主动回复</h1>

<p align="center">
  让 AstrBot 在白名单会话中主动接话的插件。<br>
  <img alt="版本" src="https://img.shields.io/badge/版本-1.6.1-4a5580">
  <img alt="AstrBot 插件" src="https://img.shields.io/badge/AstrBot-插件-7b86ab">
</p>

<p align="center">
  <a href="#-简介">简介</a> · <a href="#-安装">安装</a> · <a href="#-工作方式">工作方式</a> · <a href="#-工具边界">工具边界</a> · <a href="#-设置页面">设置页面</a> · <a href="#-指令">指令</a> · <a href="#-english">English</a>
</p>

---

## 📖 简介

> **业镜**（名字取自《阴阳师：百闻牌》中阎魔卡牌「业镜」）为 AstrBot 提供白名单会话内的主动接话能力。

- 收到消息后等待对话静默，再由判断模型评估是否接话。
- 主动回复由 AstrBot 主 Agent 管线生成，默认不开放任何工具。
- `@Bot`、唤醒词与指令由 AstrBot 正常处理，主动回复默认等待被点名的普通回复结束。

---

## 📦 安装

需要 AstrBot `>= 4.23.3, < 5` 与 Python `>= 3.12`。

- 从 Releases 下载最新 zip。
- 控制台「插件」→「安装插件」→ 上传该 zip。

---

## 🚀 工作方式

1. **收集**：监听白名单会话中的普通消息，等待对话进入静默期。
2. **判断**：可选择 LLM 模式或 Decision API。LLM 模式返回 JSON 结论与原因：
   ```json
   {"should_reply": true, "reason": "群友提到了感兴趣的话题"}
   ```
   Decision API 通过 AstrBot 原生接口返回概率，按阈值决定是否接话；判断规则随问题传入，聊天记录作为证据单独提供。
3. **回复**：判断通过后，AstrBot 主 Agent 结合最近的对话自然接话。启用引用或 @ 时，以最近一条群友发言为回复目标。

完整会话历史、人格与记忆沿用宿主原生管线。

主动回复记录保存在插件本地，供后续主动接话使用；普通对话能否读取这些回复，取决于宿主的历史实现及已启用的历史插件。

---

## 🔒 工具边界

主动回复默认不开放任何工具权限。

开启「允许继承插件工具」后会放行宿主与插件工具，但 Shell / Python 代码执行、浏览器与电脑操作、定时任务、文件提取、知识库代理等宿主危险能力仍被移除。

继承的后台工具在本轮内等待完成，受主动回复的超时和取消控制。
事件发送与主 Agent 的 Context 发送共用发送预算；第三方工具持有的原插件 Context 和平台 API 由对应插件管理。

启用 `proactive_preserve_tool_schema` 后，主动回复沿用普通回复的工具 schema；请求中已有的危险工具定义会保留，但调用会被拒绝。普通回复启用定时任务工具时，主动回复也会保留其定义并拒绝调用。只有提示词与工具 schema 前缀一致且模型命中缓存时才会节省输入费用。

---

## 🖼️ 图片识别（可选）

默认关闭。开启后，可感知对话中近期发送的图片：

- **独立开关**：支持分别控制判断模型与主模型的识图功能。
- **主模型识图**：识图 Provider 留空时，将最近聊天和缓存原图一起交给主动回复主模型；指定独立识图 Provider 时，先生成图片描述再用于回复。
- **判断模型识图**：可指定识图 Provider。留空时，LLM 模式使用判断用的聊天模型，Decision 模式使用当前会话模型。
- **表情包跳过**：默认关闭。开启后跳过平台标记为表情包的图片。
- **本地缓存**：收到图片时保存副本，回复前等待本轮图片准备完成；按图片有效时间和数量上限选取，独立识图复用描述缓存。

---

## ⚙️ 设置页面

宿主支持插件自定义页面时，在 AstrBot 插件详情中即可打开可视化设置页（较低版本如 4.23.3 不显示该页，用插件配置表单修改同样的键）。页面需在 AstrBot 控制台内打开，直接双击 `index.html` 会停在「脚本加载失败」。页面支持浅色「慈爱之惠」与深色「审判之司」双主题：

<p align="center">
  <img src="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/panel-light.png" alt="设置页 · 浅色主题" width="49%">
  <img src="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/panel-dark.png" alt="设置页 · 深色主题" width="49%">
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/慈爱之惠.jpg" alt="主题题图 · 慈爱之惠" width="32%">
  <img src="https://raw.githubusercontent.com/chengzhi-c/astrbot_plugin_self_initiated_reply/main/assets/审判之司.jpg" alt="主题题图 · 审判之司" width="32%">
</p>

### 常用配置项

下表列出常用配置，完整配置可在「主动回复设置」或 AstrBot 配置表单中修改。

默认沿用当前会话模型及 AstrBot 的备用顺序。可在「生成模型」中指定生成模型、备用模型和单模型请求次数；自定义备用模型将替代会话的备用顺序。请求次数包含首次调用，单模型请求次数仅适用于 AstrBot 4.27 及以上版本。

AstrBot 4.30.3+ 的上下文压缩、工具超时、时区等设置沿用宿主会话配置；生成时限与请求次数使用插件自己的配置。

| 配置项 | 推荐值（默认值） | 说明 |
| --- | --- | --- |
| 启用主动回复判断 `decision_model_enabled` | 开启 | 关闭后只保留巡检与手动检查 |
| 判断方式 `decision_backend` | LLM 模式（默认） | LLM 模式兼容 AstrBot 4.23.3 及以上；Decision API 需要 4.29.4 及以上 |
| LLM 判断模型 `judge_provider_id` | 留空或轻量模型 | 仅 LLM 模式使用；留空时跟随当前会话模型 |
| Decision 判断模型 `decision_provider_id` | 留空 | 仅 Decision API 模式使用；留空时使用 AstrBot 当前默认判断模型，也可在判断方式中选择其他已配置的判断模型 |
| 生成时限 `generation_timeout_sec` | `300` 秒（默认 `300`，上限 `600`） | 宿主装配、请求钩子与模型生成共用的等待上限。按候选链各模型的请求超时与尝试次数估算，宿主的重试间隔会再延长等待 |
| Decision 阈值 `decision_threshold` | `0.5` | 仅 Decision API 模式使用；接话概率达到阈值才会回复（`0-1`） |
| 判断温度 `decision_temperature` | `0.2` | 仅 LLM 模式使用；可设 `0-2`，推荐 `0.1-0.4`，温度越低越稳定 |
| Bot 名称 `bot_name` | 留空 | 填写后随判断上下文发送；留空时沿用 Bot 昵称。 |
| Bot 昵称 `bot_aliases` | 留空 | 旧版昵称列表，保留供自定义模板的 `{bot_aliases}` 使用；留空时使用 Bot 名称。可在宿主插件配置页编辑 |
| 判断提示词 `decision_prompt_template` | 完整默认模板 | LLM 模式为完整提示词并输出 JSON；Decision 模式编辑框只保存判断规则，判断问题自动注入，聊天上下文作为 state 证据自动读取。支持 `{latest_message}`、`{recent_messages}`、`{session}`、`{bot_name}`、`{bot_aliases}`、`{history_limit}` 等变量 |
| 判断模型超时 `decision_timeout_sec` | `1-300` 秒（默认 `20`） | 覆盖历史读取与判断模型调用；失败或超时会跳过本轮。Decision 模式实际等待还受宿主 Provider 超时限制 |
| 补读历史条数 `decision_history_min_messages` | `0-50` 条（默认 `8`） | 本地文本记录不足时从宿主会话历史补齐；参考最近消息条数至少 8 条（低于 8 按 8 条读取），0 表示不补读宿主历史、仅用本插件缓存（仍参考最近 8 条） |
| 最小静默秒数 `min_silence_sec` | `45-120` 秒（默认 `45`） | 0 表示不要求静默。开启普通回复优先时，从最后用户消息与普通回复结束中的较晚时间计时 |
| 消息后延迟 `message_delay_sec` | `30-120` 秒（默认 `60`） | 从用户消息到达时计算，与最小静默同时满足后检查 |
| 冷却秒数 `cooldown_sec` | `300-900` 秒（默认 `900`） | 0 表示不限制 |
| 新消息到达放弃旧回复 `abandon_stale_on_new_message` | 视场景开启（默认关） | 开启后作废未发出的旧回复；关闭时继续生成，发送前仍检查最新消息的静默时间 |
| 被点名时优先完成普通回复 `skip_after_direct_call` | 开启 | 普通回复结束并满足静默后，结合已答内容重新判断补充消息；重叠的旧主动回复作废 |
| 主动回复引用消息 `quote_mode` | 不引用（默认）/ 由判断模型决定 / 按概率 | 选择「由判断模型决定」时，LLM 输出 `quote`，Decision 模式在判断接话时一并判断引用（概率 ≥ 50%）；模型未表态时使用引用概率 |
| 引用概率 `quote_probability` | `30-70` %（默认 `50`） | 按概率引用或模型未给出引用决定时使用（0 从不、100 每次） |
| 主动回复 @ 对方 `mention_mode` | 不 @（默认） | `always` @ 这一轮回复依据那条消息的发送者，`random` 按 @ 概率。与引用独立生效，可同时开启。取不到发送者 ID 或不支持 @ 的平台降级为普通发送 |
| @ 概率 `mention_probability` | `30-70` %（默认 `50`） | 仅在「主动回复 @ 对方」为 `random` 时生效（0 从不、100 每次） |

`enabled_private_sessions` 默认开启，关闭后只对群聊主动开口。

`proactive_inherit_tools` 默认关闭。开启后主动回复与 @Bot 共用同一套工具（发图、记忆、搜索等），Shell / Python 等危险能力仍不可调用。群聊普通消息会间接触发继承来的工具，仅在你信任群聊环境时开启。

`proactive_preserve_tool_schema` 默认关闭，仅在 `proactive_inherit_tools` 开启时生效。

---

## 🎯 关于白名单

会话需加入白名单后才会触发主动回复：

- 在目标群发送 `/selfreply add`，即可将当前会话加入白名单。
- 设置页「生效范围」支持批量编辑。群聊可填完整会话标识（UMO，`/selfreply status` 可查）、纯群号，或非 QQ 平台的会话键（如 Telegram 负数 `chat_id`、飞书 `oc_` 开头的会话 ID）。私聊需填写完整会话标识。
- 设置页保存前会拒绝缺段或含空白的条目。AstrBot 原生配置表单按原样接受这些条目，填错时对应会话不会触发主动回复。
- 「允许私聊主动回复」控制私聊场景的触发。

---

## 📋 指令

| 指令 | 说明 |
| --- | --- |
| `/selfreply` | 查看指令帮助 |
| `/selfreply status` | 查看当前会话状态、配置与白名单概况 |
| `/selfreply add` / `remove` | 将当前会话加入 / 移出白名单 |
| `/selfreply list` | 私聊中查看完整白名单；群聊中仅显示数量 |
| `/selfreply check [内容]` | 手动触发一次接话检测，不调用判断模型，并先取消本会话正在跑的那次 |
| `/selfreply on` / `off` | 启用 / 暂停主动回复（配置持久化保存，重启依然生效） |
| `/selfreply debug` | 查看当前消息的唤醒、忽略发送者与直接点名识别结果 |

以上指令仅管理员可用。非管理员的 `@Bot selfreply help` 仍可取到帮助。

---

## 🛠️ 故障排查

若遇到未按预期主动回复的情况，可依次检查：

1. 发送 `/selfreply status`，确认当前会话已在白名单内且插件处于开启状态。
2. 若在私聊测试，确认已开启「允许私聊主动回复」。
3. 确认已过去「消息后延迟」与「最小静默」中较大的秒数，且不在冷却期内。
4. 查看最近一次判断的结论与原因（后台日志里的 `should_reply` 字段）。
5. 使用 `/selfreply check 测试` 手动跑通生成与投递。

若主动回复过于频繁：确认「冷却」与插件配置表单里的「单会话每日上限」取值大于 0（0 表示不限制），或调大「最小静默」与「消息后延迟」。`/selfreply status` 的「最近一次判断」一行会显示本会话最近一次判断的时间、结论（接话/不接话）与原因。

> 网络必须能直连图片地址：走代理时识图会静默失败，回复退化为纯文本。

> 日志按 `session=<会话标识>` 查单个会话，按 `ledger_id=` 串联一次回复的全过程。

---

## 🔐 安全提示

插件设置页与相关接口依赖 AstrBot 控制台本身的权限验证，请将 AstrBot 管理端口部署在受信任的网络环境中。

### 数据与隐私

- 默认判断模板包含会话标识。填写 Bot 名称或 Bot 昵称后，它们也会随判断请求发送。判断和回复生成会将所需的消息原文、聊天记录与发言昵称发送给对应模型服务商。判断模型与主动回复模型分开配置时，两者都会收到各自请求中的内容。启用识图时，图片另发给识图模型。
- `plugin_data/<插件名>/state.json`：明文保存最近 `recent_message_limit` 条消息原文、群昵称、机器人自己发出的回复，单条按原文存，滚动覆盖。
- `plugin_data/<插件名>/ui_prefs.json`：设置页主题、压暗与粗体偏好。
- `data/config/<插件名>_config.json`：插件配置，含白名单、忽略发送者 ID、自定义提示词和模型标识等。
- `plugin_data/<插件名>/image_cache/`：开启识图后群友图片的原文件，按 `vision_image_age_sec` 清理；图片会发给主动回复主模型或配置的独立识图模型。
- 日志：默认日志包含会话标识和模型判断理由；开启 `log_reply_content` 后，发送成功的 DEBUG 日志还会带回复正文前 80 字符。文件读写错误日志也可能包含本机路径。
- 工具继承：主 Agent 的 Context 副本只允许向当前会话发送，发送次数与事件发送合并计算。第三方工具通过原插件 Context、平台 API 或外部服务发送时，由对应插件管理权限和次数。
- 删除顺序：先停用插件或重启宿主，再删 `plugin_data/<插件名>/` 与 `data/config/<插件名>_config.json`。
- `state.json.corrupt-*`、`state.json.unreadable-*`、`state.json.unmigrated-*` 与 `<插件名>_config.json.corrupt-*` 备份也可能含这些数据。
- 运行中落盘会重建状态、偏好文件与目录。

---

## 🌐 English

An AstrBot plugin that enables your bot to naturally join conversations in whitelisted sessions.

- **Silence Detection**: Waits for active chat to pause before evaluating.
- **Two-Stage Architecture**: Choose a chat LLM with JSON output or AstrBot's typed Decision API to decide whether to respond. The main AstrBot agent generates the reply.
- **Restricted Tools**: No tools are available during proactive replies by default; enabling plugin-tool inheritance exposes host and plugin tools while shell/Python, browser, cron, file and KB capabilities stay disabled.
- **Optional Vision**: Sends cached images directly to the main reply model, or uses captions from an explicitly selected vision provider, with an opt-in sticker skip.
- **Web Settings Page**: Built-in Light and Dark themes for managing whitelist, cooldowns, and judge prompts.

Commands: `/selfreply` · `status` · `add` · `remove` · `list` · `check [text]` · `on` · `off` · `debug`

---

## 📄 开源许可

本项目采用 [GPL-3.0](LICENSE) 开源。
