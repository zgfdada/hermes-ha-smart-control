# 开发说明

项目以 Python 3.11+ 和标准库为主。联网同步使用 websockets。仓库根目录是 Hermes 的用户插件目录，`python -m ha_smart` 是同一套代码的命令行入口。

| 文件 | 职责 |
| --- | --- |
| `plugin.yaml`、`__init__.py` | 注册 `post_gateway_admission` 和 `pre_llm_call`，不改动 Hermes 源码 |
| `ha_smart/gateway.py` | 授权私聊、前缀、去重、取消、异常隔离和回复 |
| `ha_smart/short_voice.py` | 仅在明确启用时接入当前网关的 OpenAI 入站转写，按录音时长控制等待与重试 |
| `ha_smart/config.py` | 解析当前配置、凭据、默认预演与设备范围 |
| `ha_smart/ha.py` | 使用 [WebSocket 注册表与状态](https://developers.home-assistant.io/docs/api/websocket/) 生成静态目录，使用 [REST](https://developers.home-assistant.io/docs/api/rest/) 调用服务和读回 |
| `ha_smart/store.py` | SQLite 表、版本、命令模板、多个别名及去重记录 |
| `ha_smart/model.py` | 为当前目录临时编号，一次非流式 Responses 请求，严格还原并检查 JSON |
| `ha_smart/plan.py` | 校验动作，展开组，核实权限与服务参数，顺序执行和状态确认 |
| `ha_smart/engine.py` | 统一预演、命中、解析、执行和学习流程 |
| `ha_smart/dialog.py` | 隔离短期指代、核对灯具清单、解释上轮结果并实时复查 |
| `ha_smart/history.py` | 按用户、线程和配置隔离最近三轮问答，保留仅执行器可用的对象引用 |
| `ha_smart/media.py` | 核对授权的播放器、会话引用和实时状态，处理歧义及音量纠正 |
| `ha_smart/ha_media.py` | 校验单台 HA 播放器的能力和参数，把操作映射到固定服务 |
| `ha_smart/songloft.py` | 绑定 L05B，匹配曲库，通过 Starlight 查歌并验证在线 MP3，控制音箱和队列 |
| `ha_smart/demo.py` | 完全离线的虚拟家庭与固定示例，仅供演示和测试 |
| `skills/hermes-ha-smart-control/` | 可独立发现的安装和维护 Skill |

## 约束

- 不在鉴权前控制设备。路由、身份和权限来自网关，不接受模型提供的授权信息。进入控制流程后出错时返回已处理的错误提示，避免同一操作再次交给普通模型。
- 解析模型通过临时代号选择灯具和温控设备，通过授权名称选择播放器。服务名由执行器根据动作枚举选定。禁止执行模型提供的代码或 SQL。每轮都重新绑定授权目录，包括已经学过的说法。
- 照明和温控执行前读取 HA 实时快照。灯组递归展开到叶子，同一步去重，目标已达成时跳过写入。多步按顺序进行。所有操作确认后再学习，保存失败不重做设备操作。媒体请求不写入词库。
- 超时控制采用取消标志和写前检查。`[timeouts]` 的 `gateway` 默认 20 秒。若 Hermes 提供 `_resolve_hook_callback_timeout` 且外层上限大于零，插件预留 1 秒返回结果。时间不足时不启动设备任务。CPU 密集工作与网络操作在工作线程内执行。
- `[short_voice]` 需要 Hermes 内部接口。注册时检查 `gateway.run_inbound_transcription.transcribe_one_clip`、时长探测与转写读取函数。启用后只包装进程内入口，按配置目录选择策略。`ContextVar` 在转写线程内限定 SDK 等待时间和重试次数，退出时复原。短语音使用同一时限，取消后中止重试并丢弃迟到的结果。不会改动配置文件、SDK 类或其他请求的配置。升级 Hermes 时需复验。识别到独立策略时避免叠加。
- 从插件扩展到新设备类型时，需同步更新目录投影、模型枚举、执行和读回校验、作用范围与权限测试。

## 模型接口与边界

### 上下文与学习

- v0.5.0 的 `init` 从 `config.example.toml` 写入 `context = true`。`Config.context` 仍以 `False` 为默认值，兼容未提供该字段的旧配置。显式值保持不变。
- 开启 `context` 时，通常每条有效指令做 1 次语义解析。当前会话有智能队列时，单独说上一首或下一首免解析。网关提供会话标识时，解析器同时接收最近最多 3 轮 `history` 和命中的 `learned`。历史按从新到旧排列，每轮有 `turn`、`user` 和 `assistant`。传入历史列表时，即使列表为空也要返回整数 `reference_turn`。独立请求填 0，追问引用实际轮号 1 至 3。模型只能选择轮号，执行器按类型核对引用。
- 关闭 `context` 且 `learn = true` 时，命中有效词条直接绑定和校验，语义解析 0 次。未命中时解析 1 次。命令行 `preview` 强制预演并关闭学习，不使用网关的对话历史。
- 有历史时，仍允许学习本句能够独立确定目标、经核实且适合复用的照明或温控指令。每个目标的名称、区域、设备名或别名须在本句中出现。依赖历史的临时指代不学习。独立指令与已学计划不一致时中止执行。问答仅存在网关进程内，SQLite 保持原表结构，详见 [词库说明](docs/database.md)。

### 灯具和温控

- 请求包含本轮原话和使用临时代号的目录。组的 `leaf_count` 为递归展开的去重叶节点数量。每个新写动作必须返回 `number`（用户明确指定的正整数，否则为 `null`）和 `background`（仅说明的实体代号数组）。仅温控多一个 `value`。未提供历史时可返回 `{"mode":"control","actions":[{"op":"off","ids":["e1"],"number":2,"background":["e2"]}],"remember":false}`。
- 执行器按动作核对总数和背景范围，再进行实时预检。背景、指代、异常和预演不参与学习。写入词库时去掉本句特有的校验字段，与旧模板保持同一结构。已学词条仍要重新绑定和检查状态。
- `members` 和 `explain` 用上轮灯具摘要和本次只读查询生成回复。`context` 额外携带 `ref`、`op`、`number`，可引用单个、整批或失败子集。失败子集只允许查询。三种模式和 `ack` 均要求空动作列表，不接受模型生成的回复正文。`ack` 的 `kind` 仅允许 `hello`、`thanks`、`noted`。普通对话由 `native` 交回，歧义用 `clarify`。

### 播放器与点歌

- 同时启用媒体控制和 Songloft 后，网关用 `music_queue` 建立连续播放队列。歌手模式 `artist` 交给曲库和在线平台选歌，`mix` 和 `similar` 在当次解析中给出 6 到 12 首候选。启用上下文时，`now_playing` 只提供本会话队列最近提交的曲名和歌手。它不能证明音箱已经出声。
- `smart_queue.py` 管理进度、取消和切歌，`queue_store.py` 负责独立的 `music-queue.sqlite3`，`songloft_queue.py` 按需解析和复核一次性投放请求。前台操作与自动投放共用网关锁，预取不占有设备锁。投放结果未确认时结束队列，不重试。

- `[media]` 控制播放权限，`[songloft]` 控制查歌和点歌权限。`[media.players]` 按 `media_player` 实体 ID 映射到别名列表，与灯光和温控的范围分开。两项都启用时可控制 Songloft 绑定音箱。用 `speaker_entity` 关联名单中的同一台 HA 播放器，避免重复选择，静音通过 HA 处理。
- `[songloft].speaker_plugin` 省略时使用 `miot` 的虚拟全曲库。选 `starlight` 后直接分页读取 `GET /api/v1/songs`，校验偏移、总数和曲目 ID。缺页、重复或总数变化时终止本次查询，避免误判为本地未命中。
- Starlight 的接口前缀为 `/api/v1/jsplugin/starlight/api/`。库内单曲由 `songloft/player/song` 接收主库原始 `song` 和 `play_mode = "once"`。外部音频验证后交给 `miot/mina/play-url`。暂停、继续、停止使用 `miot/mina/pause`、`resume`、`stop` 三个定向操作。核对绑定和编组信息后只向指定音箱写入一次。超时不切换插件重发。
- 播放控制使用 `music_control`，提供 `action`、`target`、`value`，并要求 `actions=[]`、`remember=false`。`players` 只传授权名称，`target` 填点名的播放器名称或空字符串。执行器核对本句点名的设备、同一私聊线程的引用和实时状态。有歧义时先询问，不能把未授权或离线目标换成其他设备。HA 写入前核对独立播放器、能力位和参数。一次请求最多向一台播放器提交一次操作。
- `volume_set` 使用 0 到 100 之间的整数。纠正音量时核对最后明确说出的数值。语音首次识别为 50% 时返回确认提示，用户需明确回复 5% 或 50%。引用的播放目标和待确认数值只在当前线程使用。
- 只有启用 `[songloft]` 才允许 `music` 与 `music_clarify`，要求 `action` 为 `search` 或 `play`，`title` 和 `artist` 为原话或被引用点歌中的字段，`actions=[]` 且 `remember=false`。不接受模型传入的地址、令牌、设备或平台。预演和搜索只读取曲目。实际投放前再次校验配置、取消状态和设备，写入不重试。详见 [播放器和点歌指南](docs/songloft.md)。

### 会话与超时

- 会话范围绑定配置目录、路由、主体和话题，并检查目录和授权摘要。关闭上下文时，最多保留 256 个会话各一批灯具。开启上下文时，最多保留 256 个线程各 3 轮问答和对应的引用。灯具读回期限 2 小时，写引用期限 10 分钟。预演切换会使旧指代失效。多实例不共享指代。
- 语音只接受已通过入口的空文本消息与同一轮的单段转写。授权记录用短时摘要关联，最多 256 条，120 秒过期。模型调用前只从绑定的网关上下文读取身份。见[语音说明](docs/voice.md)。
- 语义请求仅在 TCP 建连超时或被拒时再尝试一次。服务端响应、TLS、写入及读取阶段的失败不重发，HA 写操作不重试。

## 测试

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m ha_smart demo
```

模拟测试使用独立 SQLite 和虚拟数据。`demo` 对比上下文开启和关闭时重复指令的解析次数。播放器测试覆盖明确点名、歧义追问、音量纠正、设备状态、预演和去重。集成测试在本机回环上启动临时的模拟 WebSocket、HA REST 和模型端点，随用例关闭。缺少 websockets 时该项跳过。测试不需要注册真实家庭或模型账号。

可在安装了兼容 Hermes 和 OpenAI SDK 的 Python 环境中额外运行以下验证。它用临时配置目录加载真实插件管理器，送入两条私聊文本和一条模拟转写，验证省略 `context` 的旧配置下同一句话合计只解析 1 次。另生成 1 秒和 31 秒的静音 WAV，经过 Hermes 的时长判断和客户端构造逻辑，用模拟客户端核对短音频重试与长音频的配置隔离。全程不发送 Telegram 消息，不请求云端服务，不操作真实设备。

```bash
python tests/verify_hermes.py
```

## 提交前

检查 Git 暂存清单，排除运行配置、真实名称、网络地址、凭据、SQLite、日志和测试缓存。公共测试只用虚构家庭。涉及真实设备或外部服务的实验单独取得授权。

## 复合指令

模型返回 combined、steps 和 dependencies。每条依赖用前置步骤编号、后续步骤编号和 after 或 success 表示，编号从 1 开始。子项复用单项校验，不允许嵌套、写入短语缓存或在子项中引用历史。执行前绑定实体，家居和媒体分通道并发，同一通道串行。当前入口无法交互确认，两种依赖遇到失败都中断。测试见 tests/test_media.py。
