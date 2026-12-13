# 开发说明

项目以 Python 3.11+ 和标准库为主。联网同步使用 websockets。仓库根目录是 Hermes 的用户插件目录，`python -m ha_smart` 是同一套代码的命令行入口。

| 文件 | 职责 |
| --- | --- |
| `plugin.yaml`、`__init__.py` | 注册 Hermes 的 `post_gateway_admission`，不改动 Hermes 源码 |
| `ha_smart/gateway.py` | 授权私聊、前缀、去重、取消、异常隔离和回复 |
| `ha_smart/config.py` | 解析当前配置、凭据、默认预演与设备范围 |
| `ha_smart/ha.py` | 使用 [WebSocket 注册表与状态](https://developers.home-assistant.io/docs/api/websocket/) 生成静态目录，使用 [REST](https://developers.home-assistant.io/docs/api/rest/) 调用服务和读回 |
| `ha_smart/store.py` | SQLite 表、版本、命令模板、多个别名及去重记录 |
| `ha_smart/model.py` | 为当前目录临时编号，一次非流式 Responses 请求，严格还原并检查 JSON |
| `ha_smart/plan.py` | 校验动作，展开组，核实权限与服务参数，顺序执行和状态确认 |
| `ha_smart/engine.py` | 统一预演、命中、解析、执行和学习流程 |
| `ha_smart/demo.py` | 完全离线的虚拟家庭与固定示例，仅供演示和测试 |
| `skills/hermes-ha-smart-control/` | 可独立发现的安装和维护 Skill |

## 约束

- 不在鉴权前控制设备。路由、身份和权限来自网关，不接受模型提供的授权信息。进入控制流程后出错时返回已处理的错误提示，避免同一操作再次交给普通模型。
- 解析模型只有短代号和明确的动作枚举。服务名由执行器选定。禁止执行模型提供的代码或 SQL。每轮都重新绑定授权目录，包括已经学过的说法。
- HA 在执行前提供实时快照。分组会递归展开到叶子，同一步去重，目标已达成时跳过写入。多步按顺序进行。所有操作确认后再学习，保存失败不重做设备操作。
- 超时控制采用取消标志和写前检查。默认内部时间预算 20 秒，建议网关回调预算留出余量。CPU 密集工作与网络操作在工作线程内执行。
- 从插件扩展到新设备类型时，需同步更新目录投影、模型枚举、执行和读回校验、作用范围与权限测试。

## 测试

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m ha_smart demo
```

模拟测试使用独立 SQLite 和虚拟数据。集成测试在本机回环上启动临时的模拟 WebSocket、HA REST 和模型端点，随用例关闭。缺少 websockets 时该项跳过。测试不需要注册真实家庭或模型账号。

可在安装了兼容 Hermes 的 Python 环境中额外运行以下验证。它用临时配置目录加载真实插件管理器，并用模拟设备处理两条私聊请求。这个验证会调用 Hermes 的测试期内部接口，升级时需复验。它不会向 Telegram 发送消息，也不等同于真实硬件测试。

```bash
python tests/verify_hermes.py
```

## 提交前

检查 Git 暂存清单，排除运行配置、真实名称、网络地址、凭据、SQLite、日志和测试缓存。公共测试只用虚构家庭。涉及真实设备或外部服务的实验单独取得授权。
