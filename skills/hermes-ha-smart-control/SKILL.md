---
name: hermes-ha-smart-control
description: 安装、配置、升级和排查 Hermes HA Smart Control 插件，检查 OpenAI 短语音超时与重试、Home Assistant 静态目录、SQLite 命令学习、三轮上下文、播放器授权、Songloft 点歌、智能队列和预演结果。仅用于插件维护，日常指令由网关直接处理。
license: MIT
---

# Hermes HA Smart Control 安装助手

先确认要操作的 Hermes 配置目录和实际运行网关的 Python 解释器。以下命令使用该解释器，在插件根目录执行。不要改动别的配置、内置 Home Assistant 插件或 Hermes 源码。

只做离线体验时运行 `demo` 即可。需要准备本地文件时再执行 `init`。若需要手动安装本 Skill，运行 `python -m ha_smart install-skill`，会复制到目标配置的 `skills/home-automation/hermes-ha-smart-control/SKILL.md`。这三个命令不连接 HA 或模型。`preview` 会访问两者。房间和实体都为空时，预演包含所有可索引的灯光和温控设备，建议先选择小范围。

## 安装和检查

1. 若本机没有源码，从 `https://github.com/zgfdada/hermes-ha-smart-control` 获取到目标配置的 `plugins/hermes-ha-smart-control`。目录非空时先检查来源和未提交修改，不覆盖。只想体验时，可克隆到任意独立目录并只执行 `python -m ha_smart demo`。
2. 确认 Python 3.11 或以上。运行 `python -m ha_smart demo`，对比同一句话第二次命中词条时的模拟解析次数。开启上下文时应为 1 次，关闭时应为 0 次。用目标网关环境检查 `python -c "import websockets; print(websockets.__version__)"`。缺少依赖时按项目 requirements.txt 在该环境安装，不强行覆盖托管环境。
3. 默认执行 `python -m ha_smart init`。若用户希望一起设置家居语音和短语音重试，且目标网关已明确启用 OpenAI 转写，首次改用 `python -m ha_smart init --openai-voice`。先说明策略影响该配置的所有入站语音，云端转写失败不再转本地。已有文件时按下文升级。实际配置位置由命令输出确定，一般为目标 Hermes 配置目录下的 `ha-smart-control/config.toml`。填写 HA 根地址、支持 Responses API 的模型服务根地址和模型名。按用户授权设定私聊发送者、房间或实体，维持 `dry_run = true` 和明确的触发前缀。
4. 由用户在本机交互终端运行 `python -m ha_smart credentials`，或在网关及 CLI 环境中配置 `HA_SMART_TOKEN` 和 `HA_SMART_API_KEY`。不要要求用户把密钥贴进聊天，不打印凭据或整份环境。授权列表不能使用通配符。
5. 在插件根目录用 `hermes plugins doctor .` 检查运行时注册，确认 `post_gateway_admission` 和 `pre_llm_call` 两个钩子成功注册。用 `python -m ha_smart doctor` 检查本地配置和依赖。任一步骤失败都先修复再继续。若 Hermes 没有 `post_gateway_admission`，停止启用，说明需要兼容版本。不要改为鉴权前拦截。
6. 用户同意访问 HA 后执行 `python -m ha_smart sync` 和 `python -m ha_smart status`。说明解析时会向模型发送原话、授权范围内的名称和别名。新安装默认开启上下文，网关还会带上同一授权私聊线程最近最多 3 轮插件问答。确认外发范围后，以实际房间名执行 `python -m ha_smart preview "书房的灯开着吗"`。命令行预演不带私聊历史，不使用真实开关动作验收。
7. 经授权执行 `hermes plugins enable hermes-ha-smart-control`，检查 `hermes plugins list` 和网关加载结果。如需中断已有服务，提前说明影响并取得确认。先通过已授权私聊发送带前缀的状态查询。只有在用户明确允许实控时才将 `dry_run` 改为 `false`。预演模式不学习，正式模式验证成功后才学习。

## 升级与词库

- 升级到 v0.5.0 前记录版本并备份配置和数据库。无需重新初始化或迁移数据库。两种 `init` 方式都为新配置写入顶层 `context = true`。旧配置保留原值，省略该项时仍关闭。用 `python -m ha_smart doctor` 核对实际开关。
- 开启上下文时，每条指令最多做 1 次语义解析，命中照明或温控词条也会解析。最近的插件问答只保存在网关进程内。问答触发敏感过滤时清空该线程历史，配置、权限范围或目录版本变化及进程重启后历史失效。
- 关闭上下文且 `learn = true` 时，命中有效词条跳过语义解析。两种模式都需重新核对目标和状态。即使有历史问答，本句独立明确且实控模式已核实的指令仍可学习。临时指代、点歌和播放控制不学习。
- 先用模拟灯组核对明确数量、仅作说明的设备和连续追问。旧词条若有误，确认影响后用 `forget` 清除。不要删除整个索引。

## 播放器与点歌

- 按插件根目录的 `docs/songloft.md` 分别核对 `[media]` 播放控制和 `[songloft]` 点歌权限。两项默认都关闭。只配置点歌时保留原有播放控制开关。
- 先核对安装代码支持 `speaker_plugin`。仅装 Starlight 时在 `[songloft]` 设置 `speaker_plugin = "starlight"`。旧配置省略时仍用 `miot`。按所选插件核对账号和唯一受管、在线、未编组的 L05B，禁止向其他目标写入。切换插件后重新点歌建立队列。主库分页失败时先排查曲库读取，控制超时先核对实际状态，避免换接口重复投放。
- 要控制 HA 播放器，在 `[media]` 设置 `enabled = true`，在 `[media.players]` 按实体 ID 逐台填写明确的别名列表。不要使用通配符、编组播放器或重复实体。两项都启用时可控制 Songloft 绑定音箱。静音需在播放器名单加入对应 HA 实体，并将 `[media]` 中的 `speaker_entity` 设为该实体。
- 用 `doctor` 核对启用情况和播放器数量。保留 `dry_run = true`，先点名设备查询状态或音量，再验证预演。设备不明确时应先询问，语音音量识别为 50% 时应先核对 5% 还是 50%，需明确回复数值。预演无法确认真实播放效果。
- Songloft 令牌只通过环境变量 `HA_SMART_SONGLOFT_TOKEN` 提供。启用在线搜索前说明预演也可能外发歌名。先文字查歌，按需验证语音查歌。开启上下文后补充查歌条件仍只查歌。

## `main` 分支的智能队列

- 先核对实际安装的代码是否包含 `ha_smart/smart_queue.py`，仅看 v0.5.0 版本号无法确认。按 `docs/songloft.md` 检查 `[songloft]` 和 `[media]` 是否都已授权并开启。只需单曲点播时，不要为此扩大播放控制权限。
- 区分“播放小林的歌”和“随便放一首小林的歌”。前者建立歌手队列，后者只播一首。风格或相似歌曲队列在原请求内生成候选。每次最多 30 首，网关单独使用 `music-queue.sqlite3`。保留用户队列数据和备份，不把私人曲目或绑定信息贴到聊天中。
- 本会话队列有效时，单独说上一首或下一首会跳过语义模型，仍需核对设备实时状态。自动续播也不调用模型。排错先检查时长、进度及两次间隔至少 5 秒的 `stopped` 回报。`paused` 只表示暂停。临近结尾时按实体停止键可能与自然结束难以区分。
- 预演不会触发实际续播。暂停后可主动继续。停止、另点单曲、改模式、跳转进度和网关重启都会结束自动续播。投放结果不明时先核对实际状态，避免重复请求。分别说明模拟、预演和实际音箱验证到了哪一步。

## 其他维护

- 已有配置只合并需要的项目。按 `docs/voice.md` 核对当前转写服务和私聊身份。顶层 `voice = true` 允许家居语音。`[short_voice]` 中 `enabled = true` 单独启用短语音策略。不要自行切换云端、复制其他配置的密钥、提交历史录音、叠加已有重试插件或把短语音超时写成全局 SDK 超时。
- 先用 `python -m ha_smart doctor` 检查 `[timeouts]` 和 `[short_voice]`。获准重新加载后查 `HA Smart STT registered`。测试优先运行 `python tests/verify_hermes.py`，核对短语音瞬时故障最多重试一次、长语音保留原超时、超时不重发设备操作。单独报告离线检查、网关注册和实际语音验证的结果。

- 新增或移动设备后使用 `sync`。需要空闲时定时同步，可在用户同意后安排每日运行一次该命令，或前台运行 `python -m ha_smart watch`，不重复设置。
- 用 `status` 对照同步时间和词条计数。忘记某条说法前，说明 `python -m ha_smart forget "原句"` 会删除该配置下所有用户的同名说法，原句不含触发前缀。
- 超时或部分成功时先核对状态，不重发上一条控制请求。排错区分未加载、用户范围、目录过期、模型协议、设备离线和读回失败。
- 禁用使用 `hermes plugins disable hermes-ha-smart-control`。卸载后默认保留数据库与凭据，另行核对定时任务和手动复制的 Skill。报告验证到的阶段，区分模拟、预演、真实控制。
