# Personal Superagent

一个本地运行的个人 Agent。把会议记录放进收件箱，它会整理决定、待办和悬而未决的问题。你可以同时让它处理另一件事，稍后回到原任务追加要求。任务和回复保存在 SQLite，模型由 Ollama 提供。

首版实现受 DeepSeek Harness 团队的 [Super-agent 设计探索](https://mp.weixin.qq.com/s/zoS7GlReWPhfCjENGxXCdg) 启发，是独立的开源实现。

## 跑通第一次任务

需要 Python 3.10+ 和运行中的 Ollama。以下命令适用于 macOS 和 Linux。

```bash
git clone https://github.com/Zekk-creator/personal-superagent.git
cd personal-superagent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

打开第一个终端，运行服务。已有本地聊天模型时，用 `ollama list` 查看模型名，替换下面的 `qwen3:4b` 即可。全新安装可先运行 `ollama pull qwen3:4b`。

```bash
mkdir -p "$HOME/agent-inbox"
cp examples/inbox/周会.md "$HOME/agent-inbox/"
personal-agent serve --model qwen3:4b --inbox "$HOME/agent-inbox"
```

服务会打印一个形如 `inbox/3c8a0f9d12/周会.md` 的任务名。打开第二个终端，进入同一仓库后执行以下命令。状态变为 `done` 后，用实际任务名查看结果、继续追问。

```bash
source .venv/bin/activate
personal-agent list
personal-agent send "出门清单" "周六去参加读书会，帮我拟一份简短的行前清单。"
personal-agent show "出门清单"

# 把这里的值换成 list 输出的完整任务名
TASK='inbox/3c8a0f9d12/周会.md'
personal-agent show "$TASK"
personal-agent send "$TASK" "只列已经明确负责人的待办，用两行回答。"
```

示例笔记里，小林负责周三前发布报名表，小周负责整理读者反馈，小周的截止时间待定。可以用这三条事实核对回复。编辑同一个文件会触发新的整理，重复扫描相同内容会跳过。也可以主动把笔记附到自己命名的任务上：

```bash
personal-agent send "读书会" "提取已确认的安排和仍需决定的事项。" --file examples/inbox/周会.md
personal-agent send "读书会" "根据刚才的记录，起草一段群通知。"
personal-agent show "读书会"
```

## 一条消息如何变成结果

```mermaid
flowchart LR
    CLI[终端新指令或追问] --> Router[按任务名路由]
    Inbox[收件箱文件变化] --> Router
    Router --> DB[(SQLite 任务与事件)]
    DB --> Pool[Worker 池]
    Pool --> Model[Ollama]
    Model --> Pool
    Pool --> DB
    DB --> Show[查看任务与回复]
```

- **路由与并行**。一个任务名对应一条 Thread。CLI 按名字路由，收件箱按目录和文件名建立稳定的 Thread。Worker 按需领取任务，两项不同任务可以同时执行。模型服务的并发能力决定实际生成速度。
- **途中改方向**。每条新指令都会更新任务版本。若推理期间收到追问，Worker 交付时会检查版本，丢弃过期草稿，用新增要求重新处理。已经交付的回复保留在历史中。
- **上下文和工具**。每次推理提供最初的指令、最近 16 条事件，以及最多 12 份近期附件的名称和预览。长笔记通过 `read_note` 按名称和字符偏移分段读取，需要模型支持工具调用。工具只读取本任务已保存的附件快照，同名附件取最新版本。收件箱接收顶层 UTF-8 编码的 `.md` 和 `.txt` 常规文件，每份最多 64 KiB。
- **重启恢复**。指令入库后即可关闭提交它的终端。服务停止期间仍能用 CLI 排队；重新启动服务后继续执行，并扫描收件箱当前的文件版本。异常退出的 Worker 租约在 150 秒后可被回收。模型调用失败会退避重试，三次失败后保留错误供排查。

## 配置与排查

| 设置 | 用途 |
| --- | --- |
| `PERSONAL_AGENT_HOME` 或全局 `--home DIR` | 状态目录，默认 `~/.personal-agent`。服务和终端需要使用同一个目录。 |
| `PERSONAL_AGENT_MODEL` 或 `serve --model NAME` | Ollama 中已安装的聊天模型。 |
| `PERSONAL_AGENT_OLLAMA_URL` 或 `serve --host URL` | 默认模型端点为 `http://127.0.0.1:11434`。若设置远程地址，任务上下文将发送到该地址。 |
| `serve --workers N` | 同时执行的任务数，默认为 2。 |
| `serve --inbox DIR` | 监听已有的笔记目录。省略此项时仅处理终端任务。 |

`personal-agent list` 显示 `queued`、`running`、`done` 和 `failed`。`personal-agent show TASK` 显示完整对话和最近的错误。修复原因后，运行 `personal-agent retry TASK` 重试失败任务。Ctrl+C 会停止领取新任务，等待当前调用完成后退出。

个人笔记的快照和回复以明文保存在状态目录的 `tasks.sqlite3` 中。默认配置下，推理在本机进行。当前版本使用显式任务名和文件归属进行路由；跨平台消息接入、由模型判断任务是否偏航的 Watchdog 属于后续可扩展的部分。

## 开发

```bash
python -m unittest discover -s tests -v
```

测试使用临时数据库和本地模拟服务，可离线运行。覆盖并发领取、过期回复、Worker 租约回收、失败重试、文件去重、工具读取隔离和 Ollama 请求格式。

[MIT License](LICENSE)
