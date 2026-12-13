---
name: hermes-ha-smart-control
description: 安装、配置、升级和排查 Hermes HA Smart Control 插件，检查 OpenAI 短语音超时与重试、Home Assistant 静态目录、SQLite 命令学习、三轮上下文、Songloft 点歌和预演结果。仅用于插件维护，日常指令由网关直接处理。
license: MIT
---

# Hermes HA Smart Control 安装助手

先确认要操作的 Hermes 配置目录和实际运行网关的 Python 解释器。以下命令使用该解释器，在插件根目录执行。不要改动别的配置、内置 Home Assistant 插件或 Hermes 源码。

只做离线体验时运行 `demo` 即可。需要准备本地文件时再执行 `init`。若需要手动安装本 Skill，运行 `python -m ha_smart install-skill`，会复制到目标配置的 `skills/home-automation/hermes-ha-smart-control/SKILL.md`。这三个命令不连接 HA 或模型。`preview` 会访问两者。房间和实体都为空时，预演包含所有可索引的灯光和温控设备，建议先选择小范围。

## 安装和检查

1. 若本机没有源码，从 `https://github.com/zgfdada/hermes-ha-smart-control` 获取到目标配置的 `plugins/hermes-ha-smart-control`。目录非空时先检查来源和未提交修改，不覆盖。只想体验时，可克隆到任意独立目录并只执行 `python -m ha_smart demo`。
2. 确认 Python 3.11 或以上。运行 `python -m ha_smart demo`，检查第二次模拟解析次数为 0。用目标网关环境检查 `python -c "import websockets; print(websockets.__version__)"`。缺少依赖时按项目 requirements.txt 在该环境安装，不强行覆盖托管环境。
3. 默认执行 `python -m ha_smart init`。若用户希望一起设置家居语音和短语音重试，且目标网关已明确启用 OpenAI 转写，首次改用 `python -m ha_smart init --openai-voice`。先说明策略影响该配置的所有入站语音，云端转写失败不再转本地。已有文件时按下文升级。实际配置位置由命令输出确定，一般为目标 Hermes 配置目录下的 `ha-smart-control/config.toml`。填写 HA 根地址、支持 Responses API 的模型服务根地址和模型名。按用户授权设定私聊发送者、房间或实体，维持 `dry_run = true` 和明确的触发前缀。
4. 由用户在本机交互终端运行 `python -m ha_smart credentials`，或在网关及 CLI 环境中配置 `HA_SMART_TOKEN` 和 `HA_SMART_API_KEY`。不要要求用户把密钥贴进聊天，不打印凭据或整份环境。授权列表不能使用通配符。
5. 在插件根目录用 `hermes plugins doctor .` 检查运行时注册，确认 `post_gateway_admission` 和 `pre_llm_call` 两个钩子成功注册。用 `python -m ha_smart doctor` 检查本地配置和依赖。任一步骤失败都先修复再继续。若 Hermes 没有 `post_gateway_admission`，停止启用，说明需要兼容版本。不要改为鉴权前拦截。
6. 用户同意访问 HA 后执行 `python -m ha_smart sync` 和 `python -m ha_smart status`。说明未命中时模型会收到原话、授权范围内的名称和别名。确认外发范围后，以实际房间名执行 `python -m ha_smart preview "书房的灯开着吗"`，不使用真实开关动作验收。
7. 经授权执行 `hermes plugins enable hermes-ha-smart-control`，检查 `hermes plugins list` 和网关加载结果。如需中断已有服务，提前说明影响并取得确认。先通过已授权私聊发送带前缀的状态查询。只有在用户明确允许实控时才将 `dry_run` 改为 `false`。预演模式不学习，正式模式验证成功后才学习。

## 维护

- 升级 v0.4.0 无需迁移数据库。先用模拟灯组核对明确数量、仅作说明的设备和连续追问。旧词条若有误，确认影响后用 `forget` 清除。不要删除整个索引。
- 顶层 `context` 默认关闭。启用前说明同一私聊线程最近三轮插件问答会发给模型，学过的说法也会解析，携带非空历史时不学习。问答触发敏感过滤时清空该线程历史，配置、权限范围或目录版本变化及进程重启后历史失效。
- `[songloft]` 默认关闭。按插件根目录的 `docs/songloft.md` 配置单台音箱，只通过环境变量 `HA_SMART_SONGLOFT_TOKEN` 提供令牌。启用在线搜索前说明预演也可能外发歌名。先文字查歌，按需验证语音查歌。开启上下文后补充查歌条件仍只查歌。预演不验证真实播放。
- 已有配置只合并需要的项目。按 `docs/voice.md` 核对当前转写服务和私聊身份。顶层 `voice = true` 允许家居语音。`[short_voice]` 中 `enabled = true` 单独启用短语音策略。不要自行切换云端、复制其他配置的密钥、提交历史录音、叠加已有重试插件或把短语音超时写成全局 SDK 超时。
- 先用 `python -m ha_smart doctor` 检查 `[timeouts]` 和 `[short_voice]`。获准重新加载后查 `HA Smart STT registered`。测试优先运行 `python tests/verify_hermes.py`，核对短语音瞬时故障最多重试一次、长语音保留原超时、超时不重发设备操作。单独报告离线检查、网关注册和实际语音验证的结果。

- 新增或移动设备后使用 `sync`。需要空闲时定时同步，可在用户同意后安排每日运行一次该命令，或前台运行 `python -m ha_smart watch`，不重复设置。
- 用 `status` 对照同步时间和词条计数。忘记某条说法前，说明 `python -m ha_smart forget "原句"` 会删除该配置下所有用户的同名说法，原句不含触发前缀。
- 超时或部分成功时先核对状态，不重发上一条控制请求。排错区分未加载、用户范围、目录过期、模型协议、设备离线和读回失败。
- 更新前记录现有版本并备份配置、数据库。禁用使用 `hermes plugins disable hermes-ha-smart-control`。卸载后默认保留数据库与凭据，另行核对定时任务和手动复制的 Skill。报告验证到的阶段，区分模拟、预演、真实控制。
