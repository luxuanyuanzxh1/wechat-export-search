# 微信导出检索 · WeChat Export Search

对已经导出的聊天文件建立本地 SQLite 索引。可以按关键词、时间或会话筛选，返回命中数量、时间、类型和匿名引用，方便定位原始导出里的记录。

程序使用 Python 3.10+ 标准库，适合 macOS 或 Linux。它只处理主动提供的本地导出文件，不连接微信客户端，不读取微信内部数据库，也不会向联系人发送消息。

## 离线试用

从仓库根目录运行。演示只使用 [examples](examples) 下的两份合成数据。

```sh
python3 wechat_readonly.py demo
python3 wechat_readonly.py conversations
printf '%s\n' '{"keyword":"项目会议","limit":5}' | python3 wechat_readonly.py query
python3 wechat_readonly.py report
```

在全新目录里执行 `demo` 会导入 7 条合成消息。重复执行会识别已有记录。搜索结果里的 `matched` 是命中总数，`returned` 是这次实际返回的条数，`raw_content_returned` 应为 `false`。

## 可接受的文件

| 格式参数 | 数据结构 | 示例 |
|---|---|---|
| `native-json` | 本项目定义的 `personal-wechat-export` 第 1 版，包含会话及消息数组 | [JSON 样例](examples/synthetic-native.json) |
| `chatlab-json` | ChatLab 0.0.2，平台标识为 `wechat` 或 `weixin` | 单个会话的 JSON 对象 |
| `chatlab-jsonl` | 同一版本的分行格式 | [JSONL 样例](examples/synthetic-chatlab.jsonl) |

对每个 ChatLab 会话指定一个稳定的 `--conversation-key`。它是本机自定的别名，同一会话后续导入时复用。请勿用联系人真名或账号。

## 从检查到导入

下面仍使用合成数据演示。实际使用时建议另建干净的工作副本，让演示与自己的数据分开。输入文件应位于 `inbox/` 中，单文件上限 32 MiB，消息数上限 100,000。

```sh
mkdir -p inbox
cp examples/synthetic-native.json inbox/sample.json
python3 wechat_readonly.py preflight inbox/sample.json --format native-json
```

`preflight` 只检查格式与覆盖范围。确认有权处理整份文件后，在本机交互式终端执行以下命令，按提示输入 `IMPORT` 才会写入索引。

```sh
python3 wechat_readonly.py import-local inbox/sample.json --format native-json --namespace demo
```

查询从标准输入接收 JSON。除 `keyword` 外，还可传 `conversation_ref`、`from_date`、`to_date`、`timezone_name` 和 `limit`。默认时区为 `Asia/Shanghai`，返回条数上限 100。

## 数据边界

**索引是明文。** 查询结果省略原始正文，但 `private/index.sqlite` 包含建立索引所需的原始内容。`inbox/`、`private/` 和数据库已加入 Git 忽略规则。不要把这些文件放进同步盘，也不要上传查询输出。查看原文请回到自己的原始导出文件。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

覆盖格式校验、导入确认、重复记录、日期边界、路径限制及输出隐私。测试使用临时目录与合成数据。
