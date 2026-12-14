# Hermes HA Smart Control

把 Home Assistant 的房间和设备编成一份本地目录，让 Hermes 记住你已经用过的说法。

> 关掉书房的灯，再打开玄关灯。

插件用一次语义模型请求把这句话拆成两步，核对授权范围，按顺序关灯、开灯，再向 HA 确认结果。即使已经学会这句话，**每次也会重新读取设备状态**。

**v0.5.0** 新安装默认支持 [连续提问](#连续提问与语音)。解析指令时，同一私聊线程最近 3 轮插件问答会随请求一起发送。旧配置保持原样。想让已学会的指令跳过模型，可将顶层 `context` 设为 `false`。

现在也可以说“家居，暂停书房音箱”或“家居，把电视音量调到 20%”。[播放控制和 Songloft 点歌](docs/songloft.md) 可以独立开启。

**`main` 分支新增 [智能队列](docs/songloft.md#智能队列)，尚未发布新版本。** 同时启用播放控制和 Songloft 点歌后，说“家居，播放小林的歌”可以连续听同一位歌手的作品。只想听一首，说“家居，随便放一首小林的歌”。

[快速体验](#一分钟离线体验) · [配置示例](config.example.toml) · [语音、超时和重试](docs/voice.md) · [安装 Skill](skills/hermes-ha-smart-control/SKILL.md) · [SQLite 使用说明](docs/database.md) · [开发与测试](README_CODE.md)

## 一分钟离线体验

也可以直接把下面这句话发给自己的 Hermes。

> 请按 https://github.com/zgfdada/hermes-ha-smart-control 里的安装 Skill 帮我做离线演示。只运行 demo，先别连接我家的设备或模型，也别启用插件。

只需 Python 3.11 或以上。这个示例用模拟模型和虚拟设备，在临时目录创建 SQLite，退出时清理，不访问网络。

```bash
git clone https://github.com/zgfdada/hermes-ha-smart-control.git
cd hermes-ha-smart-control
python -m ha_smart demo
```

演示会对比两种模式。观察同一句话第二次出现时的模拟解析次数。

| 顶层设置 | 首次执行 | 再次命中词条 |
| --- | --- | --- |
| `context = true`（新安装） | 解析 1 次，核实后学习 | 解析 1 次，词条供模型参考 |
| `context = false`（也适用于省略此项的旧配置） | 解析 1 次，核实后学习 | 解析 0 次，直接核对设备并执行 |

## 工作方式

```mermaid
flowchart TD
    G[Hermes 已鉴权的私聊] --> A{授权与入口匹配}
    A -->|通过| B{关闭上下文且命中有效词条}
    B -->|是| D[核对允许的实体与动作]
    B -->|否| K{本会话队列有效且只说上一首或下一首}
    K -->|是| P[核对已授权的播放器和实时状态]
    K -->|否| C[一次 Responses 语义请求]
    C -->|明确指令| D
    C -->|追问清单或异常| R[复查被引用的灯具]
    C -->|明确指代| T[核对所指的目标和数量]
    C -->|已启用点歌| M[先查 Songloft 曲库]
    M -->|未命中且允许在线搜索| O[通过 Starlight 查歌]
    C -->|播放控制或查询| P
    P -->|目标不明| Q[请用户补充]
    P -->|目标明确| U[按播放器能力查询、预演或提交操作]
    T --> D
    C -->|简单致谢| S[直接简短回答]
    C -->|含糊| Q
    D --> E[HA 实时状态和组成员检查]
    E --> F[批量执行或预演]
    F --> H[读回确认并回复]
    H -->|实控模式且指令可独立复用| I[记录新说法]
```

- **复合指令**支持“关闭阅读灯和音乐”。同时启用相应功能后，独立的灯光与音乐操作并发提交。前置步骤无法确认时，后续操作中断，请核对后单独发送剩余指令。详见 [执行规则](docs/songloft.md#复合指令)。
- **照明**支持 `light` 开关、查询、房间组合、多个动作和分组。可试“除了书桌灯，关掉书房里其他灯”。
- **温控**支持 `climate` 状态查询和单一目标温度设置。检查设备范围、步长和能力，温度单位以 HA 为准。
- **目录**包含房间、设备名、实体、别名、组成员和温度能力。隐藏、禁用、未注册及超出范围的实体不参与控制。
- **词库**按用户、聊天和话题隔离。目录或配置范围发生变化时旧匹配失效。新说法第一次一般仍要解析。模型可能误解语义，先在预演中测试常用说法。

## 连续提问与语音

| 说法 | 插件怎样处理 |
| --- | --- |
| “书架有两盏灯，旁边还有壁灯，把书架那两盏关了” | 先展开灯组，按去重后的灯数核对。若目标里混入了只作说明的壁灯，或数量不符，整条指令不执行 |
| “刚才说的是哪几盏？” | 列出上轮灯具及当时结果，再向 HA 复查当前状态 |
| “怎么有一盏不可用？” | 说明哪些灯不可用、哪些状态未知。不会凭状态猜测故障原因或重试开关 |
| “把刚才那两盏打开” | 只引用同一私聊、同一话题中 10 分钟内可确认的单批灯具，重新核对授权、数量和组成员 |
| “谢谢” | 简短回复，省去生成回答的第二次模型调用 |

例如先问“家居，阅读灯开着吗”，中途说两句“家居，谢谢”“家居，明白了”，再问“家居，刚才那盏现在呢”。开启 `context` 时，模型可以引用第 3 轮，插件会向 HA 重新查询。关闭后，插件仍可根据上一批灯具的摘要处理简单追问，模型不再收到历史问答。

- **每条指令最多解析 1 次**。开启上下文后，最近最多 3 轮问答和命中的词条随同一次请求发送，可能包含历史状态和歌名。
- **有对话历史也能学习**。开启学习并进入实控模式后，像“打开书房阅读灯”这样单独说也明确的指令，核实后仍可学习。“把刚才那盏打开”等临时指代、点歌和播放控制不写入词库。
- **保存范围**仅限当前网关进程，不按时间淘汰问答，不写入 SQLite。最多保存 256 个线程。识别到敏感信息或过长消息会清空该线程记录，过滤无法保证识别所有隐私。重启、配置或目录版本变化会使原有记录失效。普通 Hermes 聊天和命令行预演不参与。
- **引用权限**仍有时限。复查原灯具最多回看 2 小时，开关操作最多回看 10 分钟。多步、温控、目标不清或超过时限时，请直接说出设备名。

## 播放控制和点歌

播放控制和点歌默认都关闭。需要暂停、调节音量或查询播放状态时，在 `[media]` 设置 `enabled = true`，按下表选择设备，先用 `dry_run = true` 预演。

| 设备 | 怎样授权 |
| --- | --- |
| HA 播放器 | 在 `[media.players]` 逐台列出实体 ID 和别名，例如 `"media_player.study" = ["书房电视", "电视"]`。灯光和温控的房间授权不会自动加入播放器 |
| Songloft 绑定的小爱音箱 Play L05B | 同时启用 `[songloft]`，绑定音箱就会纳入播放控制。要静音或取消静音，还需将同一台音箱的 HA 实体加入 `[media.players]`，并在 `[media]` 设置 `speaker_entity` 指向它 |

可以查询播放状态、曲目和音量，也可以暂停、继续、停止、切换上下曲、调整进度、播放模式和音量。具体操作取决于设备能力和当前播放队列。说“家居，把书房音箱音量调到 20%”后，开启上下文时还可以纠正“家居，改成 15%”。插件结合点名的设备、同一私聊里的对话和实时状态选择播放器，无法确定时会先问清楚。

语音把目标音量识别为 50% 时，插件会先问“5% 还是 50%”。请明确回复数值，例如“家居，确认百分之五十”。如果关闭了上下文，请用文字重新指定设备和音量。

在 `main` 分支中，Songloft 只装 Starlight 就能点歌和控制音箱。在 `[songloft]` 下设置 `speaker_plugin = "starlight"`。旧配置省略这一项时沿用独立的 MIoT 插件。切换前请核对账号和音箱绑定，切换后重新点歌建立队列。

启用 Songloft 后可说“家居，查找《清晨》”或“家居，播放小林的《清晨》”。先匹配本地歌曲，再查已入库的远程歌曲，单独开启 `online` 后才会使用 Starlight 在线搜索。查歌和预演不投放。点歌只投放到绑定音箱，仍依赖小米云。详见 [播放器授权、点歌配置与验证](docs/songloft.md)。

使用 `main` 分支的智能队列时，可以按歌手、风格或相似歌曲连续播放，每次最多 30 首。同一会话的队列有效时，单独说“家居，上一首”或“家居，下一首”，插件会先核对设备实时状态，跳过语义模型。自动续播也不调用模型。暂停后可说“家居，继续播放”。停止播放、另点单曲、改播放模式、跳转进度或重启网关都会结束原队列的自动续播。详见 [续播条件和实体按键限制](docs/songloft.md#智能队列)。

## 语音入口

**语音默认关闭。** 已使用 Hermes 转写的用户，可在 `config.toml` 顶层设置 `voice = true`，先用预演验证。语音也要说出配置的前缀，例如“家居，书房有哪些灯开着”。只接受经过鉴权且标识匹配的私聊转写。

**可选的 OpenAI 短语音策略随插件安装。** 当前网关已开启 OpenAI 转写时，可在 `[short_voice]` 下设 `enabled = true`。该策略作用于这个网关的所有入站语音，包括普通聊天。新配置默认按录音时长动态等待，基础 10 秒加录音时长的一半。旧配置需在同一节加入 `dynamic = true` 才会切换。连接异常或请求超时且剩余时间超过 1.5 秒时，立即重试一次。开启后，OpenAI 转写失败不再尝试本地引擎。插件不切换服务商、不复制密钥。

语音转写完成后，家居处理另有 20 秒预算。`[timeouts]` 可调整家居、HA、语义模型和建连超时。设备写入不自动重发。详见[配置、验证与回退](docs/voice.md)。

## 安装到 Hermes

目标网关需要支持 [post_gateway_admission](https://github.com/NousResearch/hermes-agent/blob/main/gateway/run_inbound_consumer.py)。插件在网关完成鉴权后处理消息，不修改 Hermes 核心文件，不新开监听端口。请在运行该网关的用户和配置下执行，以下 `python` 指网关实际使用的 Python。

### 1. 安装插件和可选 Skill

```bash
hermes plugins install zgfdada/hermes-ha-smart-control --no-enable
cd "${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-ha-smart-control"
```

进入目录后，首次初始化任选一种方式。两种方式都开启 `context`，保留预演模式和空授权名单，不覆盖已有配置。

| 用途 | 命令 |
| --- | --- |
| 先用文字 | `python -m ha_smart init` |
| 已有 OpenAI 转写，一起启用家居语音和短语音策略 | `python -m ha_smart init --openai-voice` |

以上是 Bash 示例，Windows 请切换到安装命令显示的插件目录。若用多个配置，确保命令行与网关的 `HERMES_HOME` 一致。已有本地克隆时也可以按 [Hermes 插件说明](https://hermesagent.com/docs/user-guide/features/plugins) 将项目放到该配置的 `plugins/hermes-ha-smart-control`，选择一种安装方式即可。

同步目录使用 `websockets>=15,<17`。若目标环境没有该依赖，在同一 Python 环境执行 `python -m pip install -r requirements.txt`。托管环境应使用其支持的依赖安装方式。

[安装助手 Skill](skills/hermes-ha-smart-control/SKILL.md) 只负责安装、配置和排障。若 Hermes 没有自动发现它，可运行 `python -m ha_smart install-skill`，已有文件不会被覆盖。日常指令不需要模型先读 Skill。

### 2. 配置自己的家庭

编辑 `init` 显示的 `config.toml`。配置独立于源码，默认目录为 `~/.hermes/ha-smart-control/`。先限制在一个房间，下面的 ID、房间和模型名需要替换。使用语音预设时，保留生成的 `voice = true` 和 `[short_voice]` 配置。

```toml
url = "http://homeassistant.local:8123"
base_url = "https://api.openai.com/v1"
model = "YOUR_RESPONSES_MODEL"
senders = ["telegram:123456789"]
prefix = "家居"
dry_run = true
learn = true
context = true
voice = false
refresh_hours = 24
areas = ["书房"]
entities = []
[aliases]
"light.desk" = ["阅读灯", "桌边灯"]
```

- `url` 填 HA 根地址，不带 `/api`。使用有权限读取注册表和状态的 HA 用户，实控还需要对应的服务权限。远程访问使用可信 HTTPS。
- `base_url` 填支持 [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create) 的服务根路径，代码追加 `/responses`。要求 HTTPS，本机回环地址支持 HTTP。只支持 Chat Completions 的上游不适用。
- `senders` 采用网关提供的真实平台和用户 ID，仅处理私聊。房间名精确匹配 HA 区域名，两种范围同时设置时取交集。灯组只在所有成员都获准时可用。实控至少选一个房间或实体，建议先按实体授权。
- 默认使用“家居”前缀，例如“家居，书房有哪些灯开着”。专用机器人可设 `prefix = ""`。这样，所有符合条件的私聊文本都可能发给解析模型，普通对话交还 Hermes 后可能多一次模型调用。
- 排查故障时，例如“有人但灯没亮，请对比 Node-RED 流程并查历史”，无前缀模式会将识别出的排障请求交还 Hermes。使用前缀模式时请直接向 Hermes 提问，不加家居前缀。实际可查范围取决于 Hermes 已安装的工具和授权。本插件不会为此申请管理员权限或读取流程。

### 3. 验证后启用

在插件根目录运行 Hermes 官方检查，确认插件成功注册 `post_gateway_admission` 和 `pre_llm_call` 两个钩子。若报告不支持 `post_gateway_admission`，请先使用兼容的 Hermes 版本。

```bash
hermes plugins doctor .
```

接着配置凭据并检查本地设置。

```bash
python -m ha_smart credentials
python -m ha_smart doctor
```

`credentials` 在终端隐藏输入 HA 长期访问令牌和模型密钥，并写入私有配置目录的 `secrets.toml`。也可在 CLI 和网关环境中提供 `HA_SMART_TOKEN`、`HA_SMART_API_KEY`，环境变量优先，此时跳过 `credentials`。不要通过聊天发送密钥。`doctor` 只检查本地条件。检查失败时先修复再继续。

同步只访问 HA。确认设备数量和预期一致。

```bash
python -m ha_smart sync
python -m ha_smart status
```

预演还会向模型发送原话和所选范围内的静态目录，**不会下发控制，也不会学习**。`areas` 和 `entities` 都留空时，模型会收到所有可索引灯光和温控设备的静态目录。确认范围后再执行这一步。

```bash
python -m ha_smart preview "书房的灯开着吗"
```

确认预演结果正确后，再以预演模式启用插件。

```bash
hermes plugins enable hermes-ha-smart-control
hermes plugins list
```

若网关提示需要重新加载，请安排适合的维护时间。先在授权私聊中发送“家居，书房的灯开着吗”，确认设备选择和返回内容，再由操作者将 `dry_run` 改为 `false`。家居配置在下一条消息重新读取，`[short_voice]` 在网关加载插件时读取。只有实控模式中已核实且适合复用的请求才学习，目标原本已满足时也会先核实。设置 `learn = false` 同时停止读取和学习词条。

## 从旧版升级到 v0.5.0

无需重新初始化或迁移数据库。旧配置保留原有 `context` 设置，未填写时仍按 `false` 处理。想启用连续提问，在第一个表头之前设置 `context = true`。已有 Songloft 点歌配置可继续使用，要控制绑定音箱或 HA 播放器，请按 [播放器配置](docs/songloft.md) 另行开启 `[media]`。

备份插件目录外的配置和 SQLite 文件，记录旧提交。更新代码后用网关的 Python 重新执行 `hermes plugins doctor .`、`python -m ha_smart doctor` 和预演，再让网关加载新版。已有词条可以继续使用，无需重建数据库。若手动复制过 Skill，请比较新旧内容，再决定是否替换本地副本。`install-skill` 不覆盖已有文件。

关闭上下文时，命中旧词条会跳过语义模型。对曾选错目标的说法，请先用 `forget` 移除，再预演并重新核实。定制的模型适配器请核对 [开发说明](README_CODE.md) 中的数量、背景字段和引用编号。

## 日常维护

| 需要做什么 | 命令 |
| --- | --- |
| 新增、改名或移动设备后立即刷新 | `python -m ha_smart sync` |
| 查看实体、模板、说法数量和同步时间 | `python -m ha_smart status` |
| 无人发消息时也定时同步 | 前台运行 `python -m ha_smart watch`，或由自己的定时器每天执行一次 `sync` |
| 删除当前配置下所有用户的某句说法 | `python -m ha_smart forget "打开阅读灯"`，不含前缀 |
| 禁用 | `hermes plugins disable hermes-ha-smart-control` |
| 卸载 | 先禁用，停止自建的同步任务，再执行 `hermes plugins remove hermes-ha-smart-control` |

默认在收到指令时检查目录年龄，超过 24 小时刷新。实体移动或新增时，主动同步后再执行全屋或按房间控制。插件通过 HA API 直接工作，与其他 HA 工具的授权设置独立。配置多个能控制同一设备的插件时，应避免重复接管同一指令。

## 隐私与边界

**谁能控制什么**取决于网关准入、此插件的授权名单、静态范围和各服务的凭据权限。未由此插件处理的消息仍受其他 Hermes 功能的独立规则约束。解析模型会收到当前文字和所选范围内的静态名称、分组、别名等信息。开启播放控制后还会发送已授权的播放器名称。开启上下文后还会附带最近的插件问答。服务端请求设置 `store=false`，实际留存政策取决于模型服务商。

SQLite 会保存成功学习的指令文字、目标和参数。`main` 分支的智能队列另用 [music-queue.sqlite3](docs/database.md#智能队列数据库) 保存曲名、歌手和队列位置。请勿分享数据库、真实配置、聊天记录或备份。删除插件不会自动删除单独存放的配置、数据和手动复制的 Skill。

当前版本提供网关私聊入口和本地 CLI。3D Home、小爱音箱等外部客户端需要另行把文本接入兼容的 Hermes 网关，本仓库不包含专用桥接、语音识别、合成或 Telegram 机器人凭据。普通模型判断并非百分百准确。多步操作可能部分完成，失败时先检查实际状态，插件不会自动重发写请求。

[故障排查与安全说明](docs/operations.md) · [更新日志](CHANGELOG.md) · [MIT 许可](LICENSE)
