# Personal Superagent

一个本地运行的个人 Agent。你可以用一句中文记录多组力量训练、查看上一次卧推的重量、复盘一周的训练，也可以把会议笔记交给收件箱。不同任务独立推进，需要你拍板的问题集中在一张清单里。任务和训练日志保存在 SQLite，模型由 Ollama 提供。

首版实现受 DeepSeek Harness 团队的 [Super-agent 设计探索](https://mp.weixin.qq.com/s/zoS7GlReWPhfCjENGxXCdg) 启发，是独立的开源实现。

## 跑通第一次任务

需要 Python 3.10+。训练录入、草稿修改和查看历史可离线使用。生成复盘或处理会议笔记时需要启动 Ollama。以下命令适用于 macOS 和 Linux。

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

## 练完用一句话记下来

```bash
personal-agent workout draft '今天卧推 60 公斤，8、8、6；俯卧撑 12、10'
```

这是一个包含 2 个动作、5 组的预览。第 3 行是卧推 60 kg × 6。假设草稿编号为 1，如果想把这组改为 7 次，可直接改这一行并确认刚刚看到的版本。

```bash
personal-agent workout edit 1 3 --reps 7
personal-agent workout confirm 1 --revision 2
personal-agent workout history 卧推
```

每次预览的最后一行都会给出可复制的确认命令。关掉终端后，用 `personal-agent workout preview 1` 重新打开同一份草稿。修改负重用 `--kg 57.5`，改为自重用 `--bodyweight`。原始输入与逐组草稿保存在本机，确认时才整批进入训练历史和七日统计。重复或并发确认同一个草稿版本只会入库一次；修改后需要使用新预览上的版本号。

**支持的中文写法**

| 输入片段 | 解析结果 |
| --- | --- |
| `卧推60公斤8、8，最后一组降到55公斤6次` | 前两组各 60 kg × 8，第三组 55 kg × 6 |
| `卧推六十二点五公斤，三组每组八次` | 三组 62.5 kg × 8 |
| `然后做了俯卧撑十二、十` | 接上一个动作，记录两组自重俯卧撑 |
| `昨天自重深蹲 10、8` | 按设备本地日期归到昨天，记录两组自重深蹲 |

多个动作可用分号或换行分开。负重单位支持公斤、千克和 kg；俯卧撑、引体向上、卷腹、仰卧起坐、双杠臂屈伸和波比跳在省略负重时按自重记录，其他自重动作可明确写“自重”。`卧推60，8、8` 会提示补单位，整条输入留待修正。开头可写今天、昨天、前天或 ISO 日期，也可用 `--date YYYY-MM-DD` 补录。这个入口用本地规则解析力量训练短句；确认后，复盘模型沿用已有的训练历史查询工具读取正式记录。

## 回看训练日，复用上一次的动作

`workout day` 显示截至今天最近一个有记录的训练日。加日期可以查看指定日的动作数、组数、总次数，以及按录入顺序排列的每一组。交替做卧推和俯卧撑时，回看也保留这个顺序。

```bash
personal-agent workout day
personal-agent workout day 2026-12-08
personal-agent workout repeat 卧推
```

`repeat` 把上次卧推的每组重量和次数复制成今天的待确认草稿。预览会显示来源日期、新训练日期和草稿编号。比如上次做了 60 kg × 8、60 kg × 8、57.5 kg × 7，今天最后一组做到了 8 次，假设新草稿编号为 2：

```bash
personal-agent workout edit 2 3 --reps 8
personal-agent workout confirm 2 --revision 2
```

默认按动作名精确匹配，查找目标日期之前最近一次有该动作正式记录的日期。补录时可用 `--date` 指定目标日期，用 `--from` 选定来源日期；若要复制当天已经录入的组，也可显式选择当天。找不到来源会提示缺少哪个动作的记录。

```bash
personal-agent workout repeat 卧推 --from 2026-12-08 --date 2026-12-10
```

回看和复用都可以离线完成。复用只复制所选动作的正式记录，同一自然日内多次录入的该动作会一起复制。草稿确认后，新组才进入目标日期的历史和复盘统计。

### 这次多练或少练一组

在草稿预览里确认编号和版本后，用 `add-set` 追加一组，或用 `remove-set` 删除没做的那一组。比如草稿 2 有三组卧推，这次跳过第 2 行，最后多做一组 55 kg × 6：

```bash
personal-agent workout remove-set 2 2 --revision 1
personal-agent workout add-set 2 卧推 --kg 55 --reps 6 --revision 2
personal-agent workout confirm 2 --revision 3
```

剩余行沿用原来的编号，新行追加到末尾。自重动作可省略 `--kg`。删光的草稿可以重新添加训练组；确认时至少需要一组。同一版本的增删命令并发执行时，只有最先提交的修改生效。

## 健身复盘

训练日志按日期、动作、外部负重（kg）和每组次数保存。在同一重量下做了三组，就在一条命令里写三个次数。换重量时再记一条，自重动作省略 `--kg`。省略日期会使用运行设备的本地日期。记录和查看历史都可以离线使用。

以下是虚构的读数。要隔离演示数据，可在第一个终端执行 `export PERSONAL_AGENT_HOME="$(mktemp -d)"`，用 `echo "$PERSONAL_AGENT_HOME"` 查看目录，再在另一个终端将同名变量设为该目录。

```bash
personal-agent workout log 卧推 --date 2026-12-04 --kg 55 --reps 8 8
personal-agent workout log 卧推 --date 2026-12-08 --kg 60 --reps 8 8 6
personal-agent workout log 俯卧撑 --date 2026-12-08 --reps 12 10
personal-agent workout history 卧推 --end 2026-12-10
```

启动 Worker 后，提交复盘请求。`--end` 是七日窗口的最后一天。相同结束日期的追问会回到同一个任务。

```bash
personal-agent workout review --end 2026-12-10 '这七天记录了几天和几组？最近一次卧推每组做了几次？周末训练选周六还是周日，请加入待我决定。'
personal-agent show fitness/2026-12-10
personal-agent decisions list
# 使用 list 输出的实际编号
personal-agent decisions answer 1 '选周日'
personal-agent show fitness/2026-12-10
```

这个例子有记录的训练日为 2 天，共 7 组。最近一个卧推训练日是 12 月 8 日，重量为 60 kg，次数依次为 8、8、6。同一天做两次训练时，当前版本将它们归入同一训练日。待决定清单也支持普通任务，例如 `personal-agent send 读书会 --decisions '帮我整理安排，把需要确定的平台列入待决定。' --file examples/inbox/周会.md`。回答后，该问题从待处理列表移除，原任务进入队列。

### 模型实际看到的上下文

- **七日摘要**。SQLite 计算有记录的日期数、总组数、总次数和动作数，列出组数最多的 8 个动作。完整计数覆盖全部动作。记录为空的日子只能解释为缺少日志。
- **最近训练日**。请求点名一个动作时，程序查找截至复盘日期最近一个有记录的训练日，按录入顺序附上组数、重量和次数。每次最多匹配 3 个动作，每个动作内联前 12 组，同时给出该日实际总组数。
- **历史召回**。`get_exercise_history(exercise, offset, day)` 是健身任务的只读模型工具，按动作名读取截至复盘日期的历次记录，也可用可选的 `day` 精确查询指定日期，每页 20 组，由新到旧，使用 `next_offset` 翻页。请求同时点名动作和日期时，程序会预先调用同一个工具读取指定日。日期支持 `YYYY-MM-DD` 和“12月4日”等写法，省略年份时使用复盘结束日的年份，每次最多预取两个日期。每轮 Worker 启动时锁定可读记录的最大 ID，使摘要和工具查询使用同一批数据。普通任务没有训练日志工具。任务附件仍由 `read_note` 分段读取。
- **复盘展示**。Worker 选取需要查的训练记录、提取待确认事项。程序从 SQLite 的计数和原始组记录直接排出复盘正文，保留重量、次数和录入顺序。当前的健身复盘提供记录和决策清单。
- **决策交付**。健身任务和启用 `--decisions` 的任务会交付 `reply` 和 `pending_decisions` 两个字段。模型返回普通文字或不符合结构要求时，再通过 Ollama 的 JSON Schema 格式完成交付。只有版本仍然有效的回复才会与问题一起写入数据库。用户的答案和原任务的重新排队在同一笔事务中完成。
- **已有数据**。v0.2 在原数据库上增加训练、任务配置和决策表；从源码升级后重新运行 `python -m pip install .`，再重启 Worker。当前 CLI 支持力量和自重动作的按组记录。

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
- **重启恢复**。已入库的指令可以在服务重启后继续执行。调度器为每项活跃任务启动独立 Worker 进程。Worker 异常退出时，调度器按该任务的重试规则重新排队；调度器异常退出时，存活的 Worker 检测到父进程消失后释放任务。整机中断或释放失败时，其他调度器会在租约到期后恢复任务。默认租约为 150 秒，每次模型请求前续租。
- **交付一致性**。新指令更新任务版本，调度器回收旧版本的执行进程。写入回复前，数据库同时核对任务版本、租约和持有者。中断后模型服务可能再次收到同一任务的推理请求；每个有效版本只提交一次最终回复。同一事务写入回复、待确认问题和完成状态。
- **数据库与收件箱**。空队列轮询只读，多个服务抢同一任务时由 SQLite 写事务裁决。短时写锁解除后调度器继续派发。数据库升级与版本标记一起提交，失败会回滚。收件箱遇到临时文件读取错误时，会在下一轮重试同一版本的文件。

## 配置与排查

| 设置 | 用途 |
| --- | --- |
| `PERSONAL_AGENT_HOME` 或全局 `--home DIR` | 状态目录，默认 `~/.personal-agent`。服务和终端需要使用同一个目录。 |
| `PERSONAL_AGENT_MODEL` 或 `serve --model NAME` | Ollama 中已安装的聊天模型。 |
| `PERSONAL_AGENT_OLLAMA_URL` 或 `serve --host URL` | 默认模型端点为 `http://127.0.0.1:11434`。若设置远程地址，任务上下文将发送到该地址。 |
| `serve --workers N` | 同时执行的任务数，默认为 2。 |
| `serve --inbox DIR` | 监听已有的笔记目录。省略此项时仅处理终端任务。 |

`personal-agent list` 显示 `queued`、`running`、`done` 和 `failed`。`personal-agent show TASK` 显示完整对话和最近的错误。模型故障最多尝试三次，前两次失败分别等待 2 秒、4 秒。修复原因后可运行 `personal-agent retry TASK`。Ctrl+C 或 SIGTERM 会停止领取新任务，给正在执行的任务 5 秒交付时间。随后终止尚未交付的 Worker 并归还任务；如果数据库当时无法归还，重启后按租约回收。

## 备份、校验与恢复

备份可在服务运行时创建。SQLite 在线备份 API 会生成一个一致快照，目标写完、校验并同步到磁盘后才会显示完成。目标目录需事先创建，已存在的目标默认不会覆盖。

```bash
mkdir -p "$HOME/.personal-agent/backups"
personal-agent db backup "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
personal-agent db verify "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
personal-agent db restore "$HOME/.personal-agent/backups/before-upgrade.sqlite3"
```

`verify` 检查 SQLite 页完整性、外键关系、数据库版本和任务状态一致性，并报告任务、事件、训练组、草稿和待决定数量。恢复前会重新验证备份。它要求所有 Agent 服务停止，并检查当前没有运行中的任务，再使用进程锁和 SQLite 文件锁暂时禁止数据库访问。备份快照中尚未交付的任务会重新排队，恢复操作在同目录内准备并验证替换文件后再原子切换。

备份文件含任务对话、笔记快照和训练记录，会以当前账户专属权限创建。请将它存放在私有目录，并定期复制到另一台设备或独立存储介质。恢复前保留额外备份，以便返回当前状态。

个人笔记的快照和回复以明文保存在状态目录的 `tasks.sqlite3` 中。默认配置下，推理在本机进行。当前版本使用显式任务名和文件归属进行路由；跨平台消息接入、由模型判断任务是否偏航的 Watchdog 属于后续可扩展的部分。

## 开发

```bash
python -m unittest discover -s tests -v
```

测试使用临时数据库和本地模拟服务，可离线运行。覆盖并发领取、过期回复、Worker 租约回收、失败重试、文件去重、工具读取隔离、Ollama 请求格式，以及备份并发写入、校验和恢复。可用 `python -m unittest discover -s tests -v` 在升级后重跑所有验收。

以本地模拟模型执行常驻负载测试，并按秒数指定时长：

```bash
python3 scripts/soak_runtime.py --duration 3600 --rate 1 --sample 60
```

脚本会周期记录调度器和 Worker 进程树的 RSS、文件描述符数量，并核对每个任务最终交付一次和 SQLite 完整性。

[MIT License](LICENSE)
