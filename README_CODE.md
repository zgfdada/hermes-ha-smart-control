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
| `ha_smart/demo.py` | 完全离线的虚拟家庭与固定示例，仅供演示和测试 |
| `skills/hermes-ha-smart-control/` | 可独立发现的安装和维护 Skill |

## 约束

- 不在鉴权前控制设备。路由、身份和权限来自网关，不接受模型提供的授权信息。进入控制流程后出错时返回已处理的错误提示，避免同一操作再次交给普通模型。
- 解析模型只有短代号和明确的动作枚举。服务名由执行器选定。禁止执行模型提供的代码或 SQL。每轮都重新绑定授权目录，包括已经学过的说法。
- HA 在执行前提供实时快照。分组会递归展开到叶子，同一步去重，目标已达成时跳过写入。多步按顺序进行。所有操作确认后再学习，保存失败不重做设备操作。
- 超时控制采用取消标志和写前检查。`[timeouts]` 的 `gateway` 默认 20 秒。若 Hermes 提供 `_resolve_hook_callback_timeout` 且外层上限大于零，插件预留 1 秒返回结果。时间不足时不启动设备任务。CPU 密集工作与网络操作在工作线程内执行。
- `[short_voice]` 需要 Hermes 内部接口。注册时检查 `gateway.run_inbound_transcription.transcribe_one_clip`、时长探测与转写读取函数。启用后只包装进程内入口，按配置目录选择策略。`ContextVar` 在转写线程内限定 SDK 等待时间和重试次数，退出时复原。短语音使用同一时限，取消后中止重试并丢弃迟到的结果。不会改动配置文件、SDK 类或其他请求的配置。升级 Hermes 时需复验。识别到独立策略时避免叠加。
- 从插件扩展到新设备类型时，需同步更新目录投影、模型枚举、执行和读回校验、作用范围与权限测试。

## 模型接口与边界

- 解析器只看本轮原话和匿名目录。组的 `leaf_count` 为递归展开的去重叶节点数量。每个新写动作必须返回 `number`（用户明确指定的正整数，否则为 `null`）和 `background`（仅说明的实体代号数组）。仅温控多一个 `value`。如 `{"mode":"control","actions":[{"op":"off","ids":["e1"],"number":2,"background":["e2"]}],"remember":false}`。
- 执行器按动作核对总数和背景范围，再进行实时预检。背景、指代、异常和预演不参与学习。写入词库时去掉本句特有的校验字段，与旧模板保持同一结构。已学词条仍要重新绑定和检查状态。
- `members` 和 `explain` 用上轮灯具摘要和本次只读查询生成回复。`context` 额外携带 `ref`、`op`、`number`，可引用单个、整批或失败子集。失败子集只允许查询。三种模式和 `ack` 均要求空动作列表，不接受模型生成的回复正文。`ack` 的 `kind` 仅允许 `hello`、`thanks`、`noted`。普通对话由 `native` 交回，歧义用 `clarify`。
- 会话范围绑定配置目录、路由、主体和话题，并检查目录和授权摘要。一个进程最多保留 256 条灯具摘要，读回期限 2 小时，写引用期限 10 分钟。仅保留一批灯具，失败子集缩小范围后不恢复原大组的控制权限。预演切换会使旧指代失效。多实例不共享指代。
- 语音只接受已通过入口的空文本消息与同一轮的单段转写。授权记录用短时摘要关联，最多 256 条，120 秒过期。模型调用前只从绑定的网关上下文读取身份。见[语音说明](docs/voice.md)。
- 语义请求仅在 TCP 建连超时或被拒时再尝试一次。服务端响应、TLS、写入及读取阶段的失败不重发，HA 写操作不重试。

## 测试

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m ha_smart demo
```

模拟测试使用独立 SQLite 和虚拟数据。集成测试在本机回环上启动临时的模拟 WebSocket、HA REST 和模型端点，随用例关闭。缺少 websockets 时该项跳过。测试不需要注册真实家庭或模型账号。

可在安装了兼容 Hermes 和 OpenAI SDK 的 Python 环境中额外运行以下验证。它用临时配置目录加载真实插件管理器，送入两条私聊文本和一条模拟转写，验证同一句话只解析一次。另生成 1 秒和 31 秒的静音 WAV，经过 Hermes 的时长判断和客户端构造逻辑，用模拟客户端核对短音频重试与长音频的配置隔离。全程不发送 Telegram 消息，不请求云端服务，不操作真实设备。

```bash
python tests/verify_hermes.py
```

## 提交前

检查 Git 暂存清单，排除运行配置、真实名称、网络地址、凭据、SQLite、日志和测试缓存。公共测试只用虚构家庭。涉及真实设备或外部服务的实验单独取得授权。
