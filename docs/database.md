# SQLite 目录和词库

数据库默认位于 `~/.hermes/ha-smart-control/index.sqlite3`。多配置环境使用对应的 `HERMES_HOME`。每个家庭应使用独立的配置目录。服务账号对目录应有读写权限，其他用户无需访问。

## 表和用途

| 表 | 存放内容 | 查找方式 |
| --- | --- | --- |
| `meta` | 授权范围摘要、静态目录版本、最近同步的 Unix 秒数 | 固定一行 |
| `entities` | 实体 ID、显示名、房间及静态 JSON 描述 | 主键与房间名称索引 |
| `commands` | 已验证的动作模板、设备列表、目标参数、目录版本 | 同一版本和动作的摘要 |
| `phrases` | 输入说法、所属会话范围的摘要、对应模板 | 用户范围与原句联合主键 |
| `receipts` | 用户范围加消息 ID 的摘要、接收时间 | 防止同一条消息重复执行 |

例如“打开桌灯”和“把桌灯打开”需要各自首次核实。两句解析成相同的操作、相同顺序和实体后，两个说法指向同一模板。匹配忽略首尾空白、句末的感叹号和中文句号。问号、否定词和温度中的小数点都会保留，避免“关灯？”直接复用“关灯”的动作。

同一个用户在不同聊天和话题里的说法相互隔离。消息去重记录只保存摘要，在后续请求中清理 24 小时前的记录。没有消息 ID 时无法进行传输层去重。已达到目标状态的灯光不会再下发开关请求。

## 查看目录

优先在插件目录执行 `python -m ha_smart status`。需要详细核对时，可用只读模式打开数据库。查询结果可能含有私人名称，勿贴到公开 Issue。

```bash
sqlite3 -readonly "${HERMES_HOME:-$HOME/.hermes}/ha-smart-control/index.sqlite3"
```

```sql
SELECT datetime(synced,'unixepoch','localtime') AS last_sync FROM meta;
SELECT area, count(*) AS total FROM entities GROUP BY area;
SELECT name, json_extract(descriptor,'$.aliases') AS aliases
  FROM entities WHERE area='书房' ORDER BY name;
SELECT count(*) AS commands, sum(n) AS phrases
  FROM (SELECT command_id, count(*) AS n FROM phrases GROUP BY command_id);
PRAGMA quick_check;
PRAGMA foreign_key_check;
```

## 更新、遗忘和备份

1. 用 `python -m ha_smart sync` 刷新静态目录。更新在单个事务中完成，失败或空目录不覆盖原目录。只要目录版本未变，原来的词条仍可命中。目录变化后，旧模板不参与当前版本的匹配，成功验证的同一句话可以重新关联。
2. 在配置文件的 `[aliases]` 中为设备增加名字，随后同步。它与自动积累的整句话是两种不同的别名。
3. 用 `python -m ha_smart forget "打开桌灯"` 删除当前配置下所有用户的同名说法。没有说法引用的模板会一并移除。操作前确认影响范围。该命令不会控制 HA。
4. 备份用 SQLite 在线备份功能，在已受保护的目录中执行 `.backup 'ha-smart-backup.sqlite3'`。配置和密钥须单独妥善保管。恢复前先停用插件及自建定时任务，备份当前版本，核对所属家庭和范围后再恢复、同步和预演。

## 三轮问答和长期词库

v0.5.0 沿用原有表结构，升级无需迁移。转写后的文字与手动输入使用同一词库，不记录音频路径。顶层 `context` 控制的是解析时是否参考历史，`learn` 控制词库的读取和学习。

| 配置 | 命中有效词条后 |
| --- | --- |
| `context = true`，`learn = true` | 每条有效指令解析 1 次，模型可参考词条和同一授权私聊线程最近最多 3 轮问答 |
| `context = false`，`learn = true` | 跳过模型，核对授权和设备实时状态后再执行 |
| `learn = false` | 不读写词条，保留已有数据。是否带历史仍取决于 `context` |

新安装的 `init` 默认开启上下文。升级保留原设置，旧文件缺少 `context` 时按关闭处理。

例如先问“阅读灯开着吗”，再说“关掉书房阅读灯”。即使模型收到上一轮问答，只要本句独立明确、允许学习且实控模式已核实结果，第二句仍可写入词库。换成“关掉刚才那盏”就依赖历史，不能单独复用。含背景设备的说法、不可用或未知的查询结果、预演、[点歌和播放控制](songloft.md) 都不学习。

最近 3 轮问答只保存在网关进程内，整段对话不会写入 SQLite。触发敏感信息过滤时清空该线程历史，配置、权限范围或目录版本变化后旧历史失效。重启会清空历史、灯具追问记录及语音待匹配记录。Hermes 自己的会话记录另行管理。

数据库不保存当前开关、实际温度、在线状态或历史读数。温度上下限属于能力字段，指令中明确要求的目标温度属于操作参数。词库中的原话可能包含个人信息，请妥善保管数据库和备份。
